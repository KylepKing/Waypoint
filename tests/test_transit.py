"""Public transport (decision 13): the transit service picks a city's timetables and the route that
leaves latest yet arrives on time; the client turns its answers into suggestions, and is quiet when
the service isn't there."""

import importlib.util
import zipfile
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from backend.transfers.transit import TransitClient

_spec = importlib.util.spec_from_file_location(
    "transit_server", Path(__file__).parents[1] / "docker" / "transit" / "server.py"
)
assert _spec is not None and _spec.loader is not None
server: Any = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(server)

ROUTE = {
    "leave_at": "2031-03-12T18:26:00+00:00",
    "minutes": 41,
    "legs": [
        {"mode": "TRAM", "route": "12"},
        {"mode": "BUS", "route": "57"},
    ],
    "fare": {"amount": 2.5, "currency": "USD"},
    "sources": ["NORTA"],
}


def feed(
    fid: str, south: float, north: float, west: float, east: float, **kw: str
) -> dict[str, Any]:
    row = {
        "id": fid,
        "data_type": "gtfs",
        "status": "active",
        "urls.authentication_type": "0",
        "urls.latest": f"https://example.org/{fid}.zip",
        "location.bounding_box.minimum_latitude": str(south),
        "location.bounding_box.maximum_latitude": str(north),
        "location.bounding_box.minimum_longitude": str(west),
        "location.bounding_box.maximum_longitude": str(east),
    }
    return {**row, **kw}


def test_the_city_gets_its_own_open_feeds_smallest_first() -> None:
    rows = [
        feed("regional", 29.5, 30.5, -90.6, -89.6),
        feed("city", 29.9, 30.0, -90.2, -89.9),
        feed("national", 25.0, 49.0, -124.0, -67.0),  # too wide
        feed("elsewhere", 40.0, 41.0, -75.0, -73.0),
        feed("keyed", 29.9, 30.0, -90.2, -89.9, **{"urls.authentication_type": "1"}),
        feed("gone", 29.9, 30.0, -90.2, -89.9, status="deprecated"),
    ]
    assert [r["id"] for r in server.select_feeds(rows, 29.95, -90.07)] == ["city", "regional"]
    assert server.tag("ntd-60032") == "fntd60032"


def test_the_typical_fare_comes_from_the_feed(tmp_path: Path) -> None:
    path = tmp_path / "f.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(
            "fare_attributes.txt",
            "fare_id,price,currency_type\na,1.25,USD\nb,1.25,USD\nc,3.00,USD\n",
        )
    assert server.feed_fare(path) == {"amount": 1.25, "currency": "USD"}


def test_the_route_that_leaves_latest_and_still_arrives_wins() -> None:
    stops = [("f_a", 29.9584, -90.0644), ("f_b", 29.9244, -90.1307)]
    arrive = datetime(2031, 3, 12, 20, 0, tzinfo=UTC)

    def itinerary(start: datetime, minutes: int) -> dict[str, Any]:
        end = start + timedelta(minutes=minutes)
        return {
            "startTime": start.isoformat(),
            "endTime": end.isoformat(),
            "legs": [
                {"mode": "BUS", "routeShortName": "57", "duration": minutes * 60,
                 "from": {"name": "A"}, "to": {"name": "B"}},
            ],
        }  # fmt: skip

    def plan(start: str, end: str, by: datetime) -> list[dict[str, Any]]:
        return [
            itinerary(by - timedelta(minutes=70), 40),
            itinerary(by - timedelta(minutes=45), 40),  # the one to take
            itinerary(by - timedelta(minutes=30), 40),  # arrives too late
        ]

    fare = {"amount": 1.25, "currency": "USD"}
    route = server.best_route(plan, stops, (29.9584, -90.0644), (29.9244, -90.1307), arrive, fare)
    assert route is not None
    assert route["boardings"] == 1 and route["fare"] == fare
    assert datetime.fromisoformat(route["arrive_at"]) <= arrive
    far = (10.0, 10.0)  # no stop within walking distance
    assert server.best_route(plan, stops, far, (29.9244, -90.1307), arrive, fare) is None


def test_the_client_reads_a_route_and_stays_quiet_when_the_service_is_down() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/route"):
            assert request.url.params["arrive"].startswith("2031-03-12T20:00:00")
            return httpx.Response(200, json={"route": ROUTE})
        return httpx.Response(202, json={"status": "queued"})

    client = TransitClient("http://transit", httpx.Client(transport=httpx.MockTransport(answer)))
    client.ensure("new-orleans-us", 29.95, -90.07)
    route = client.route(
        "new-orleans-us", (29.95, -90.06), (29.92, -90.13), datetime(2031, 3, 12, 20, tzinfo=UTC)
    )
    assert route is not None
    assert (route.minutes, route.summary, route.fare, route.source) == (
        41,
        "Streetcar 12, then Bus 57",
        Decimal("2.5"),
        "NORTA",
    )

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    quiet = TransitClient("http://transit", httpx.Client(transport=httpx.MockTransport(down)))
    quiet.ensure("x", 0, 0)  # no exception
    assert quiet.route("x", (0, 0), (1, 1), datetime(2031, 3, 12, tzinfo=UTC)) is None
