"""Public transport inside a city, from Waypoint's transit service (docker/transit): MOTIS over
each city's open GTFS timetables. Like rides, a suggestion for a long walk, never a booking.

The service is best-effort: when it's off, still gathering a city's timetables, has none for the
city, or finds no route, there's simply no transit option and the plan offers a taxi instead.

First version (decision 13): one self-hosted MOTIS process per city, with walks to and from the
stops estimated from distance. A larger deployment would move to one MOTIS over many regions with
OpenStreetMap street routing (docs/decisions: transit).
"""

import logging
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

import httpx

logger = logging.getLogger(__name__)

ENSURE_TIMEOUT_SECONDS = 3.0
ROUTE_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True)
class TransitRoute:
    leave_at: datetime  # when to set off from the previous stop (aware)
    minutes: int  # door to door, walks to and from the stops included
    summary: str  # "Streetcar 12, then Bus 57"
    fare: Decimal | None  # a typical fare per boarding, for the whole route, per traveler
    fare_currency: str | None
    source: str  # the timetables' publishers, for attribution


class TransitClient:
    def __init__(self, base_url: str, client: httpx.Client | None = None):
        self.base = base_url.rstrip("/")
        self.http = client or httpx.Client()

    def ensure(self, city: str, lat: float, lon: float) -> None:
        """Ask the service to gather the city's timetables, if it hasn't. Doesn't wait."""
        try:
            self.http.post(
                f"{self.base}/networks/{city}",
                json={"lat": lat, "lon": lon},
                timeout=ENSURE_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            logger.info("transit service unavailable: %s", exc)

    def route(
        self, city: str, start: tuple[float, float], end: tuple[float, float], arrive: datetime
    ) -> TransitRoute | None:
        """The route that leaves latest and still arrives by `arrive` (aware), or None."""
        try:
            response = self.http.get(
                f"{self.base}/{city}/route",
                params={
                    "from": f"{start[0]:.6f},{start[1]:.6f}",
                    "to": f"{end[0]:.6f},{end[1]:.6f}",
                    "arrive": arrive.isoformat(),
                },
                timeout=ROUTE_TIMEOUT_SECONDS,
            )
            if response.status_code != 200:
                return None
            data = response.json().get("route")
        except (httpx.HTTPError, ValueError) as exc:
            logger.info("transit route failed: %s", exc)
            return None
        return None if not data else parse_route(data)


MODES = {"TRAM": "Streetcar", "BUS": "Bus", "SUBWAY": "Metro", "RAIL": "Train", "FERRY": "Ferry"}


def parse_route(data: dict) -> TransitRoute:  # type: ignore[type-arg]
    rides = [
        f"{MODES.get(leg['mode'], leg['mode'].title().replace('_', ' '))} {leg['route']}".strip()
        for leg in data["legs"]
    ]
    fare = data.get("fare")
    return TransitRoute(
        leave_at=datetime.fromisoformat(data["leave_at"]),
        minutes=int(data["minutes"]),
        summary=", then ".join(rides),
        fare=None if not fare else Decimal(str(fare["amount"])),
        fare_currency=None if not fare else str(fare["currency"]),
        source=", ".join(data.get("sources") or []),
    )
