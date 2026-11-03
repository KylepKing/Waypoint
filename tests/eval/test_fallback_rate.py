from eval.fallback_rate import FinishedTrip, report, table


def test_rates_count_each_stage_once_per_trip() -> None:
    trips = [
        FinishedTrip("done", "full", ()),
        FinishedTrip("done", "full", ("relaxed",)),
        FinishedTrip("done", "degraded", ("agent", "routing", "agent")),
        FinishedTrip("done", "basic", ("basic",)),
        FinishedTrip("failed", "full", ("basic",)),
    ]
    r = report(trips)
    assert (r.trips, r.failed) == (5, 1)
    assert r.by_mode == {"full": 2, "degraded": 1, "basic": 1}
    assert r.by_stage == {"basic": 2, "relaxed": 1, "agent": 1, "routing": 1}
    rendered = table(r)
    assert "| fell back: basic | 2 | 40% |" in rendered
    assert "| failed | 1 | 20% |" in rendered
    assert "| **total** | **5** | |" in rendered


def test_no_trips_reports_zero_rates() -> None:
    r = report([])
    assert r.rate(0) == 0.0 and r.by_stage == {}
