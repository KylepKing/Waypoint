"""Waypoint's router service (decision 12, part 5b): builds walking graphs and serves them all.

    GET  /graphs                    {"<graph>": {"status": ..., "detail": ...}} for every graph
    GET  /graphs/<graph>            one graph's status: building, ready or failed
    POST /graphs/<graph>            build it from data/raw/<graph>.osm.pbf (202), unless it's
                                    already ready or building
    GET  /<graph>/<osrm request>    that graph's OSRM API, e.g. /louisiana-latest/table/v1/foot/...

Every finished graph in data/osrm/ is served at start-up by its own osrm-routed, memory-mapped
(`--mmap`) so an idle region costs disk, not memory. Builds run one at a time: building a large
region's graph takes several GB of memory. Standard library only; runs in the osrm-backend image.
"""

import itertools
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

RAW = Path(os.environ.get("RAW_DIR", "/data/raw"))
OSRM = Path(os.environ.get("OSRM_DIR", "/data/osrm"))
PROFILE = os.environ.get("OSRM_PROFILE_FILE", "/opt/foot.lua")
MAX_TABLE = os.environ.get("OSRM_MAX_TABLE_SIZE", "1000")
ports = itertools.count(5100)  # one osrm-routed per graph, inside the container
NAME = re.compile(r"^[a-z0-9][a-z0-9._-]*$")

graphs: dict[str, dict[str, object]] = {}  # name -> {"status", "detail", "port"}
state = threading.Lock()
one_build = threading.Lock()


def finished(name: str) -> bool:
    # .ready is written after the last step; .mldgr alone marks graphs built by osrm-prepare.
    return (OSRM / f"{name}.osrm.ready").exists() or (OSRM / f"{name}.osrm.mldgr").exists()


def serve(name: str) -> None:
    """Start osrm-routed for a finished graph and wait until it answers."""
    with state:
        port = next(ports)
        graphs[name] = {"status": "starting", "detail": "starting the router", "port": port}
    subprocess.Popen(
        ["osrm-routed", "--algorithm", "mld", "--mmap", "--max-table-size", MAX_TABLE,
         "--ip", "127.0.0.1", "--port", str(port), str(OSRM / f"{name}.osrm")]
    )  # fmt: skip
    for _ in range(120):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/nearest/v1/foot/0,0", timeout=2)
            break
        except urllib.error.HTTPError:
            break  # it answered
        except OSError:
            time.sleep(1)
    else:
        set_status(name, "failed", "the router didn't start")
        return
    set_status(name, "ready", f"serving {name}")


def set_status(name: str, status: str, detail: str) -> None:
    with state:
        graphs.setdefault(name, {}).update(status=status, detail=detail)


def build(name: str) -> None:
    """Extract, partition and customize the graph, as docker/osrm/prepare.sh does, then serve it."""
    with one_build:
        source = RAW / f"{name}.osm.pbf"
        if not source.exists():
            set_status(name, "failed", f"no extract data/raw/{source.name}")
            return
        OSRM.mkdir(parents=True, exist_ok=True)
        link = OSRM / source.name  # osrm-extract writes next to its input; data/raw is read-only
        link.unlink(missing_ok=True)
        link.symlink_to(source)
        base = str(OSRM / f"{name}.osrm")
        steps = [
            ("extracting the walkable ways", ["osrm-extract", "-p", PROFILE, str(link)]),
            ("partitioning", ["osrm-partition", base]),
            ("customizing", ["osrm-customize", base]),
        ]
        try:
            for detail, command in steps:
                set_status(name, "building", detail)
                done = subprocess.run(command, capture_output=True, text=True, check=False)
                if done.returncode != 0:
                    tail = (done.stdout + done.stderr).strip().splitlines()[-6:]
                    set_status(name, "failed", f"{command[0]} failed: " + " | ".join(tail))
                    return
        finally:
            link.unlink(missing_ok=True)
        (OSRM / f"{name}.osrm.ready").write_text(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    serve(name)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        parts = self.path.split("/", 2)
        if self.path == "/graphs":
            with state:
                body = {
                    n: {"status": g["status"], "detail": g["detail"]} for n, g in graphs.items()
                }
            return self.reply(200, body)
        if self.path.startswith("/graphs/"):
            with state:
                g = graphs.get(self.path[len("/graphs/") :])
                body = {"status": g["status"], "detail": g["detail"]} if g else None
            return self.reply(200, body) if body else self.reply(404, {"status": "unknown"})
        if len(parts) == 3:
            with state:
                g = graphs.get(parts[1])
                port = g.get("port") if g and g["status"] == "ready" else None
            if port is None:
                return self.reply(404, {"code": "NoGraph", "message": f"no router for {parts[1]}"})
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/{parts[2]}", timeout=60) as r:
                    return self.relay(r.status, r.read())
            except urllib.error.HTTPError as exc:
                return self.relay(exc.code, exc.read())
        self.reply(404, {"code": "NotFound"})

    def do_POST(self) -> None:
        name = self.path[len("/graphs/") :] if self.path.startswith("/graphs/") else ""
        if not NAME.match(name):
            return self.reply(400, {"status": "bad name"})
        with state:
            current = graphs.get(name, {}).get("status")
            if current in ("ready", "building", "starting", "queued"):
                return self.reply(200, {"status": current, "detail": graphs[name]["detail"]})
            graphs[name] = {"status": "queued", "detail": "waiting for another graph to build"}
        threading.Thread(target=build, args=(name,), daemon=True).start()
        self.reply(202, {"status": "queued"})

    def reply(self, code: int, body: object) -> None:
        self.relay(code, json.dumps(body).encode())

    def relay(self, code: int, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        if not self.path.startswith("/graphs"):
            return  # routing requests are many; log only graph management
        super().log_message(format, *args)


def main() -> None:
    for path in sorted(OSRM.glob("*.osrm.mldgr")):
        name = path.name.removesuffix(".osrm.mldgr")
        if finished(name):
            threading.Thread(target=serve, args=(name,), daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()


if __name__ == "__main__":
    main()
