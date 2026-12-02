"""Waypoint's transit service: public transport routes for every city, from one address.

    GET  /networks                  {"<city>": {"status", "detail", ...}} for every city
    GET  /networks/<city>           one city's network: queued, building, ready, no_feeds, failed
    POST /networks/<city>           {"lat": .., "lon": ..}: gather the city's timetables and serve
                                    them (202), unless they're ready and fresh or building
    GET  /<city>/route?from=lat,lon&to=lat,lon&arrive=<ISO 8601 UTC>
                                    the public transport route that leaves latest and still
                                    arrives by `arrive`, walking to and from stops included;
                                    {"route": null} when there's none

Each city's timetables (GTFS) come from the Mobility Database catalogue
(https://files.mobilitydatabase.org/feeds_v2.csv): the active, open feeds covering the city,
smallest areas first. MOTIS (https://github.com/motis-project/motis) imports them and runs one
server per city, inside the container. There is no street map: this server finds the stops near
each end itself and asks MOTIS for stop-to-stop routes, with the walks to and from the stops
estimated from distance. Feeds expire, so a network older than REFRESH_DAYS is rebuilt the next
time it's asked for, while the old one keeps serving.

This is the first, single-machine version (decision 13): one MOTIS process per city. A larger
deployment would run one MOTIS instance over many regions, with OpenStreetMap street routing.

Standard library only.
"""

import csv
import io
import itertools
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DATA = Path(os.environ.get("TRANSIT_DIR", "/data/transit"))
CATALOGUE_URL = os.environ.get(
    "TRANSIT_CATALOGUE_URL", "https://files.mobilitydatabase.org/feeds_v2.csv"
)
USER_AGENT = "Waypoint-transit/1.0 (self-hosted MOTIS)"
MAX_FEEDS = 6
MAX_SPAN_DEGREES = 5.0  # wider feeds are national or broken bounding boxes: skipped
MAX_FEED_BYTES = 300 * 1024 * 1024
CITY_RADIUS_KM = 15.0
REFRESH_DAYS = 7
RETRY_NO_FEEDS_DAYS = 30
RETRY_FAILED_DAYS = 1
CATALOGUE_DAYS = 1
NEAR_STOP_METERS = 800
STOPS_EACH_END = 3
WALK_METERS_PER_MINUTE = 80
WALK_DETOUR = 1.25
NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")
ports = itertools.count(5200)

networks: dict[str, dict[str, object]] = {}  # city -> status, detail, port, stops, feeds, ...
state = threading.Lock()
one_build = threading.Lock()


# --- feeds ---------------------------------------------------------------------------------------


def catalogue() -> list[dict[str, str]]:
    path = DATA / "catalogue.csv"
    fresh = path.exists() and time.time() - path.stat().st_mtime < CATALOGUE_DAYS * 86400
    if not fresh:
        DATA.mkdir(parents=True, exist_ok=True)
        download(CATALOGUE_URL, path)
    with path.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def select_feeds(rows: list[dict[str, str]], lat: float, lon: float) -> list[dict[str, str]]:
    """The open, active GTFS feeds whose area covers the city, smallest areas first."""
    dlat = CITY_RADIUS_KM / 111.0
    dlon = dlat / max(0.1, math.cos(math.radians(lat)))
    chosen = []
    for r in rows:
        if r.get("data_type") != "gtfs" or r.get("status", "") not in ("", "active"):
            continue
        if r.get("urls.authentication_type", "") not in ("", "0") or not r.get("urls.latest"):
            continue
        try:
            south, north, west, east = (
                float(r[f"location.bounding_box.{k}"])
                for k in ("minimum_latitude", "maximum_latitude", "minimum_longitude",
                          "maximum_longitude")
            )  # fmt: skip
        except (KeyError, ValueError):
            continue
        if north - south > MAX_SPAN_DEGREES or east - west > MAX_SPAN_DEGREES:
            continue
        if south > lat + dlat or north < lat - dlat or west > lon + dlon or east < lon - dlon:
            continue
        chosen.append(((north - south) * (east - west), r))
    chosen.sort(key=lambda ar: ar[0])
    return [r for _, r in chosen[:MAX_FEEDS]]


def tag(feed_id: str) -> str:
    """A MOTIS dataset tag for a feed (letters and digits only: `_` divides tags from ids)."""
    return "f" + re.sub(r"[^a-z0-9]", "", feed_id.lower())


def config_yaml(datasets: dict[str, str]) -> str:
    lines = [
        "server:",
        "  host: 127.0.0.1",
        "  port: 8080",
        "timetable:",
        "  first_day: TODAY",
        "  num_days: 90",
        "  railviz: false",
        "  with_shapes: false",
        "  datasets:",
    ]
    for name, path in datasets.items():
        lines += [f"    {name}:", f"      path: {path}"]
    return "\n".join(lines) + "\n"


def feed_stops(path: Path, name: str) -> list[tuple[str, float, float]]:
    """(MOTIS stop id, lat, lon) for each boarding stop of a feed."""
    out = []
    with zipfile.ZipFile(path) as z, z.open("stops.txt") as f:
        for s in csv.DictReader(io.TextIOWrapper(f, "utf-8-sig")):
            if s.get("location_type", "") not in ("", "0"):
                continue
            try:
                out.append((f"{name}_{s['stop_id']}", float(s["stop_lat"]), float(s["stop_lon"])))
            except (KeyError, ValueError):
                continue
    return out


def feed_fare(path: Path) -> dict[str, object] | None:
    """The feed's most common single fare (GTFS fare_attributes), as a typical ride's price."""
    try:
        with zipfile.ZipFile(path) as z, z.open("fare_attributes.txt") as f:
            fares = [
                (round(float(r["price"]), 2), r["currency_type"].upper())
                for r in csv.DictReader(io.TextIOWrapper(f, "utf-8-sig"))
                if r.get("price") and r.get("currency_type")
            ]
    except (KeyError, ValueError, zipfile.BadZipFile):
        return None
    fares = [x for x in fares if x[0] > 0]
    if not fares:
        return None
    (amount, currency), _ = max(
        ((x, fares.count(x)) for x in set(fares)), key=lambda xc: (xc[1], -xc[0][0])
    )
    return {"amount": amount, "currency": currency}


# --- building and serving ------------------------------------------------------------------------


def set_status(city: str, status: str, detail: str, **extra: object) -> None:
    with state:
        networks.setdefault(city, {}).update(status=status, detail=detail, **extra)


def build(city: str, lat: float, lon: float) -> None:
    """Gather the city's feeds, import them into a new version, then serve it in place of the
    old one (which keeps answering until then)."""
    with one_build:
        home = DATA / city
        version = home / datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        try:
            set_status(city, "building", "reading the timetable catalogue")
            feeds = select_feeds(catalogue(), lat, lon)
            (version / "feeds").mkdir(parents=True, exist_ok=True)
            datasets, kept = {}, []
            for r in feeds:
                set_status(city, "building", f"downloading {r.get('provider', r['id'])}")
                path = version / "feeds" / f"{tag(r['id'])}.zip"
                try:
                    download(r["urls.latest"], path, MAX_FEED_BYTES)
                    zipfile.ZipFile(path).close()
                except (OSError, zipfile.BadZipFile):
                    path.unlink(missing_ok=True)
                    continue
                datasets[tag(r["id"])] = str(path)
                kept.append({"id": r["id"], "provider": r.get("provider", ""),
                             "license": r.get("urls.license", "")})  # fmt: skip
            meta = {"lat": lat, "lon": lon, "feeds": kept,
                    "built_at": datetime.now(UTC).isoformat(timespec="seconds")}  # fmt: skip
            if not datasets:
                shutil.rmtree(version, ignore_errors=True)
                home.mkdir(parents=True, exist_ok=True)
                (home / "no_feeds.json").write_text(json.dumps(meta))
                if networks.get(city, {}).get("port") is None:
                    set_status(city, "no_feeds", "no open timetables cover this city", **meta)
                return
            (version / "config.yml").write_text(config_yaml(datasets))
            set_status(city, "building", f"importing {len(datasets)} timetables")
            done = subprocess.run(
                ["motis", "import"], cwd=version, capture_output=True, text=True, check=False
            )
            if done.returncode != 0:
                tail = (done.stdout + done.stderr).strip().splitlines()[-4:]
                raise RuntimeError("motis import failed: " + " | ".join(tail))
            (version / "meta.json").write_text(json.dumps(meta))
            (home / "current").write_text(version.name)
            (home / "no_feeds.json").unlink(missing_ok=True)
        except Exception as exc:  # reported; an old one keeps serving
            shutil.rmtree(version, ignore_errors=True)
            if networks.get(city, {}).get("port") is None:
                set_status(city, "failed", str(exc)[:300], failed_at=datetime.now(UTC).isoformat())
            else:
                set_status(city, "ready", f"refresh failed, still serving: {str(exc)[:200]}")
            return
    serve(city)


def serve(city: str) -> None:
    """Start MOTIS on the city's current version, then retire the previous server."""
    home = DATA / city
    version = home / (home / "current").read_text().strip()
    meta = json.loads((version / "meta.json").read_text())
    config = version / "data" / "config.yml"
    port = next(ports)
    config.write_text(re.sub(r"(?m)^(\s*port:\s*)\d+", rf"\g<1>{port}", config.read_text()))
    process = subprocess.Popen(
        ["motis", "server"], cwd=version, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    for _ in range(120):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/v1/health", timeout=2)
            break
        except urllib.error.HTTPError:
            break  # it answered
        except OSError:
            time.sleep(1)
    else:
        process.kill()
        set_status(city, "failed", "MOTIS didn't start")
        return
    stops: list[tuple[str, float, float]] = []
    fare = None
    for path in sorted((version / "feeds").glob("*.zip")):
        stops += feed_stops(path, path.stem)
        fare = fare or feed_fare(path)
    with state:
        old = networks.get(city, {}).get("process")
        networks[city] = {
            "status": "ready",
            "detail": f"{len(meta['feeds'])} timetables, {len(stops)} stops",
            "port": port,
            "process": process,
            "stops": stops,
            "fare": fare,
            **meta,
        }
    if isinstance(old, subprocess.Popen):
        old.terminate()
    for other in home.iterdir():  # earlier versions
        if other.is_dir() and other.name != version.name:
            shutil.rmtree(other, ignore_errors=True)


def wanted(city: str) -> bool:
    """Whether a POST should start a build: nothing ready and fresh, nothing building."""
    with state:
        current = networks.get(city, {})
    status = current.get("status")
    if status in ("queued", "building"):
        return False
    if status == "failed" and current.get("failed_at"):
        failed = datetime.fromisoformat(str(current["failed_at"]))
        return datetime.now(UTC) - failed > timedelta(days=RETRY_FAILED_DAYS)
    if status in ("ready", "no_feeds"):
        days = RETRY_NO_FEEDS_DAYS if status == "no_feeds" else REFRESH_DAYS
        built = datetime.fromisoformat(str(current.get("built_at")))
        return datetime.now(UTC) - built > timedelta(days=days)
    return True


# --- routes --------------------------------------------------------------------------------------


def meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    h = (
        math.sin((p2 - p1) / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    )
    return 6_371_000 * 2 * math.asin(math.sqrt(h))


def walk_minutes(m: float) -> int:
    return math.ceil(m * WALK_DETOUR / WALK_METERS_PER_MINUTE)


def near_stops(
    stops: list[tuple[str, float, float]], lat: float, lon: float
) -> list[tuple[str, int]]:
    """The closest few stops within walking distance, with the minutes to walk there."""
    found = sorted(
        (d, sid)
        for sid, slat, slon in stops
        if (d := meters(lat, lon, slat, slon)) <= NEAR_STOP_METERS
    )
    return [(sid, walk_minutes(d)) for d, sid in found[:STOPS_EACH_END]]


def best_route(
    plan: "Plan", stops: list[tuple[str, float, float]], a: tuple[float, float],
    b: tuple[float, float], arrive: datetime, fare: dict[str, object] | None,
) -> dict[str, object] | None:  # fmt: skip
    """The route that leaves `a` latest and still reaches `b` by `arrive`."""
    best: tuple[datetime, dict[str, object]] | None = None
    for start, walk_in in near_stops(stops, *a):
        for end, walk_out in near_stops(stops, *b):
            if start == end:
                continue
            by = arrive - timedelta(minutes=walk_out)
            for it in plan(start, end, by):
                legs = [leg for leg in it["legs"] if leg["mode"] != "WALK"]
                ends = parse_time(it["endTime"])
                if not legs or ends > by:
                    continue
                leave = parse_time(it["startTime"]) - timedelta(minutes=walk_in)
                if best is None or leave > best[0]:
                    best = (leave, describe(it, legs, walk_in, walk_out, leave, ends, fare))
    return None if best is None else best[1]


def describe(
    it: dict, legs: list[dict], walk_in: int, walk_out: int, leave: datetime, ends: datetime,
    fare: dict[str, object] | None,
) -> dict[str, object]:  # fmt: skip
    arrive = ends + timedelta(minutes=walk_out)
    priced = None
    if fare is not None:
        each = float(fare["amount"])  # type: ignore[arg-type]
        priced = {"amount": round(each * len(legs), 2), "currency": fare["currency"]}
    return {
        "leave_at": leave.isoformat(),
        "arrive_at": arrive.isoformat(),
        "minutes": round((arrive - leave).total_seconds() / 60),
        "walk_minutes": walk_in + walk_out,
        "boardings": len(legs),
        "fare": priced,  # a typical fare per boarding: an estimate
        "legs": [
            {
                "mode": leg["mode"],
                "route": leg.get("routeShortName") or leg.get("routeLongName") or "",
                "agency": leg.get("agencyName") or "",
                "headsign": leg.get("headsign") or "",
                "from": leg["from"]["name"],
                "to": leg["to"]["name"],
                "minutes": round(leg["duration"] / 60),
            }
            for leg in legs
        ],
    }


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class Plan:
    """MOTIS stop-to-stop itineraries arriving by a time, from one city's server."""

    def __init__(self, port: int):
        self.port = port

    def __call__(self, start: str, end: str, by: datetime) -> list[dict]:
        query = urllib.parse.urlencode({
            "fromPlace": start, "toPlace": end, "arriveBy": "true", "numItineraries": 3,
            "detailedLegs": "false", "time": by.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        })  # fmt: skip
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}/api/v6/plan?{query}", timeout=20
            ) as r:
                return list(json.load(r).get("itineraries", []))
        except (OSError, ValueError):
            return []


# --- HTTP ----------------------------------------------------------------------------------------


def download(url: str, path: Path, limit: int | None = None) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    part = path.with_suffix(path.suffix + ".part")
    with urllib.request.urlopen(request, timeout=120) as r, part.open("wb") as out:
        size = 0
        while chunk := r.read(1 << 20):
            size += len(chunk)
            if limit is not None and size > limit:
                raise OSError(f"{url} is larger than {limit} bytes")
            out.write(chunk)
    part.replace(path)


def public(city: str) -> dict[str, object]:
    with state:
        n = dict(networks.get(city, {}))
    return {k: v for k, v in n.items() if k not in ("process", "stops", "port")}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        url = urllib.parse.urlsplit(self.path)
        if url.path == "/networks":
            with state:
                cities = list(networks)
            return self.reply(200, {c: public(c) for c in cities})
        if url.path.startswith("/networks/"):
            body = public(url.path[len("/networks/") :])
            return self.reply(200, body) if body else self.reply(404, {"status": "unknown"})
        parts = url.path.strip("/").split("/")
        if len(parts) == 2 and parts[1] == "route":
            with state:
                n = networks.get(parts[0], {})
                port, stops, fare = n.get("port"), n.get("stops"), n.get("fare")
            if port is None:  # a refresh keeps the old network serving
                missing = {"code": "NoNetwork", "message": f"no transit for {parts[0]}"}
                return self.reply(404, missing)
            q = urllib.parse.parse_qs(url.query)
            try:
                a = tuple(float(x) for x in q["from"][0].split(","))
                b = tuple(float(x) for x in q["to"][0].split(","))
                arrive = parse_time(q["arrive"][0])
                assert len(a) == 2 and len(b) == 2 and arrive.tzinfo is not None
            except (KeyError, ValueError, AssertionError):
                return self.reply(400, {"code": "BadRequest", "message": "from, to and arrive"})
            route = best_route(Plan(int(port)), stops, a, b, arrive, fare)  # type: ignore[arg-type]
            if route is not None:
                route["sources"] = [f["provider"] for f in n.get("feeds", [])]  # type: ignore[union-attr]
            return self.reply(200, {"route": route})
        self.reply(404, {"code": "NotFound"})

    def do_POST(self) -> None:
        city = self.path[len("/networks/") :] if self.path.startswith("/networks/") else ""
        if not NAME.match(city):
            return self.reply(400, {"status": "bad name"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            lat, lon = float(body["lat"]), float(body["lon"])
        except (KeyError, ValueError, TypeError):
            return self.reply(400, {"status": "lat and lon are needed"})
        if not wanted(city):
            return self.reply(200, public(city))
        with state:
            if networks.get(city, {}).get("port") is None:
                networks[city] = {"status": "queued", "detail": "waiting for another city"}
        threading.Thread(target=build, args=(city, lat, lon), daemon=True).start()
        self.reply(202, {"status": "queued"})

    def reply(self, code: int, body: object) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: object) -> None:
        if "/route" in self.path:
            return  # routes are many; log only network management
        super().log_message(format, *args)


def main() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    for home in sorted(p for p in DATA.iterdir() if p.is_dir()):
        if (home / "current").exists():
            threading.Thread(target=serve, args=(home.name,), daemon=True).start()
        elif (home / "no_feeds.json").exists():
            meta = json.loads((home / "no_feeds.json").read_text())
            set_status(home.name, "no_feeds", "no open timetables cover this city", **meta)
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()


if __name__ == "__main__":
    main()
