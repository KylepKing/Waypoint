from backend.solvers import stay_area
from tests.solvers.fixtures import MON, TUE, hotel, place, straight_line_matrix, trip


def test_tier1_prefers_the_hotel_nearest_the_valuable_stops() -> None:
    stops = [place(f"q{i}", 3000 + 50 * i, value=100) for i in range(5)]
    stops.append(place("far", -3000, value=0))
    near, far = hotel("near", 2900), hotel("far_hotel", -2900)
    ranking = stay_area.rank_by_centroid(trip(MON), [far, near], stops)
    assert [r.hotel.place_id for r in ranking] == ["near", "far_hotel"]


def test_tier2_overrules_tier1_when_real_walking_disagrees() -> None:
    # "riverside" sits beside the stops but no walk from it gets anywhere (think: no bridge);
    # "uptown" is further on paper, and actually reachable.
    stops = [place(f"s{i}", 1000 + 100 * i, value=80) for i in range(4)]
    riverside, uptown = hotel("riverside", 1000), hotel("uptown", 0)
    blocked = frozenset(frozenset({"riverside", s.place_id}) for s in stops)
    matrix = straight_line_matrix(riverside, uptown, *stops, blocked=blocked)
    spec = trip(MON, TUE)

    tier1 = stay_area.rank_by_centroid(spec, [riverside, uptown], stops)
    assert tier1[0].hotel.place_id == "riverside"
    choice = stay_area.choose(
        spec, [riverside, uptown], lambda h: stops, matrix, all_candidates=stops
    )
    assert choice.tier == 2 and choice.hotel.place_id == "uptown"
    assert {h for h, _ in choice.evaluated} == {"riverside", "uptown"}


def test_tier2_out_of_time_falls_back_to_tier1() -> None:
    stops = [place(f"s{i}", 100 * i) for i in range(30)]
    hotels = [hotel(f"h{i}", 200 * i) for i in range(3)]
    matrix = straight_line_matrix(*hotels, *stops)
    choice = stay_area.choose(
        trip(MON), hotels, lambda h: stops, matrix, all_candidates=stops, budget_seconds=0.0
    )
    assert choice.tier == 1 and choice.result is None


def test_single_hotel_needs_no_search() -> None:
    only = hotel()
    choice = stay_area.choose(
        trip(MON), [only], lambda h: [], straight_line_matrix(only), all_candidates=[]
    )
    assert choice.hotel.place_id == "hotel" and choice.tier == 1
