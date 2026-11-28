"""The checker on a multi-city plan (decision 13): each day's places in that day's city, with that
day's hotel; nothing before the traveler arrives on a transfer day; transfers in the budget. And
how the runner scores cases that expect a question or suggestions instead of a plan."""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field

from eval.arms import ArmOutput
from eval.checker import check
from eval.plan import Plan, PlannedDay, PlannedHotel, PlannedTransfer, TripLeg, TripRequest
from eval.reference import PlaceFacts, match_names
from eval.run_eval import CaseResult
from tests.eval.fake_city import ALL_DAY, MON, TUE, facts, stop, t

MUSEUM = facts("Harbour Museum", ALL_DAY, price=1500)
HARBOUR_INN = facts("Quayside Inn", price=10000, category="hotel")
FORT = facts("Hill Fort", ALL_DAY, price=500)
LODGE = facts("Hill Lodge", price=8000, category="hotel")


@dataclass
class TwoCities:
    cities: dict[str, list[PlaceFacts]]
    prefetched: list[uuid.UUID] = field(default_factory=list)

    def place(self, city: str, place_id: uuid.UUID) -> PlaceFacts | None:
        return next((p for p in self.cities.get(city, []) if p.id == place_id), None)

    def places_named(self, city: str, name: str) -> list[PlaceFacts]:
        return match_names(name, self.cities.get(city, []))

    def travel_minutes(self, origin: uuid.UUID, dest: uuid.UUID, mode: str) -> float | None:
        return 10.0

    def prefetch(self, place_ids: Sequence[uuid.UUID], mode: str) -> None:
        self.prefetched.extend(place_ids)


REFERENCE = TwoCities({"harbour": [MUSEUM, HARBOUR_INN], "hill": [FORT, LODGE]})
TRIP = TripRequest(
    city="harbour",
    travelers=2,
    budget_cents=50000,
    start_date=MON,
    nights=2,
    legs=[TripLeg(city="harbour", nights=1), TripLeg(city="hill", nights=1)],
)


def two_city_plan(fort_at: str = "15:00", transfer_cents: int | None = 2000) -> Plan:
    return Plan(
        days=[
            PlannedDay(
                date=MON,
                hotel=PlannedHotel(name="Quayside Inn"),
                stops=[stop("Harbour Museum", "10:00", "11:00")],
            ),
            PlannedDay(
                date=TUE,
                hotel=PlannedHotel(name="Hill Lodge"),
                stops=[stop("Hill Fort", fort_at, "16:00")],
            ),
        ],
        transfers=[
            PlannedTransfer(
                from_city="harbour",
                to_city="hill",
                date=TUE,
                arrive=t("13:00"),
                cost_cents=transfer_cents,
            )
        ],
    )


def test_each_day_is_checked_in_its_own_city_with_its_own_hotel() -> None:
    report = check(two_city_plan(), TRIP, REFERENCE)
    assert report.passed, report.violations
    # A night at each hotel, both stops for two, and the transfer for two.
    assert report.cost_cents == 10000 + 8000 + 2 * (1500 + 500) + 2 * 2000
    assert TRIP.city_on(TUE) == "hill" and TRIP.cities == ["harbour", "hill"]


def test_a_place_from_the_other_city_is_hallucinated_on_that_day() -> None:
    wrong = two_city_plan()
    wrong.days[0].stops = [stop("Hill Fort", "10:00", "11:00")]  # Monday is in harbour
    assert check(wrong, TRIP, REFERENCE).count("hallucinated") == 1


def test_nothing_before_the_traveler_arrives() -> None:
    report = check(two_city_plan(fort_at="12:00"), TRIP, REFERENCE)
    assert [v.kind for v in report.violations] == ["travel"]
    assert "before arriving from harbour at 13:00" in report.violations[0].detail


def test_an_unknown_transfer_cost_is_unverified() -> None:
    report = check(two_city_plan(transfer_cents=None), TRIP, REFERENCE)
    assert report.passed and report.cost_cents is None
    assert any("transfer harbour -> hill" in u for u in report.unverified)


def test_cases_expecting_a_question_or_suggestions_pass_only_on_that() -> None:
    def result(mode: str, expect: str) -> CaseResult:
        out = ArmOutput(None, mode, 1.0)  # type: ignore[arg-type]
        return CaseResult("waypoint", "c", "easy", True, out, None, expect)

    assert result("clarify", "clarify").passed
    assert result("suggest", "suggest").passed
    assert not result("failed", "clarify").passed
    assert not result("suggest", "clarify").passed
