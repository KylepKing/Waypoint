"""Run evaluation arms over the dataset, check every plan, and summarize (spec: Evaluation harness).

    python -m eval.run_eval --arms baseline --limit 3
    python -m eval.run_eval --arms baseline,replay:eval/runs/mine --difficulty hard

Each run writes eval/results/<timestamp>/: results.jsonl (one line per arm and case, with every
violation), summary.json, summary.md (the comparison table) and report.html (its charts, from
eval/report.py). A case passes when the arm's answer is right: for a feasible request, a plan
with zero violations; for one marked expect_feasible: false, declaring it infeasible.

LLM arms cost money: --max-cost-usd (default $5) stops the run once the spend reaches it, and
--max-minutes (default 30) once it has run that long. --case-seconds (default 180) is the full
pipeline's time budget per case. Results are written after every case, so a run that is stopped
keeps what it finished. Run it under a name so it can really be stopped (stopping the docker client
alone can leave the container running, and spending):

    docker compose run --rm --name waypoint-eval dev python -m eval.run_eval ...
    docker stop waypoint-eval
"""

import argparse
import json
import statistics
import sys
import time as clock
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg

from eval.arms import Arm, ArmOutput, NotBuilt, WaypointArm, arm_named
from eval.checker import KINDS, Report, check
from eval.dataset import EvalCase, load
from eval.reference import Reference
from eval.report import write_report

RESULTS = Path(__file__).resolve().parent / "results"


@dataclass(frozen=True)
class CaseResult:
    arm: str
    case_id: str
    difficulty: str
    expect_feasible: bool
    output: ArmOutput
    report: Report | None  # None when there was no plan to check
    expect: str = "plan"  # plan | clarify | suggest (eval/dataset.py)

    @property
    def passed(self) -> bool:
        if self.expect in ("clarify", "suggest"):
            return self.output.mode == self.expect
        if not self.expect_feasible:
            return self.output.mode == "infeasible"
        return self.report is not None and self.report.passed

    def as_json(self) -> dict[str, Any]:
        out = self.output
        report = self.report
        return {
            "arm": self.arm,
            "case": self.case_id,
            "difficulty": self.difficulty,
            "expect_feasible": self.expect_feasible,
            "passed": self.passed,
            "mode": out.mode,
            "reason": out.reason,
            "fallbacks": list(out.fallbacks),
            "latency_seconds": round(out.latency_seconds, 3),
            "cost_usd": out.cost_usd,
            "tokens": out.tokens,
            "violations": [asdict(v) for v in report.violations] if report else [],
            "unverified": list(report.unverified) if report else [],
            "daily_travel_minutes": (
                {str(d): m for d, m in report.daily_travel_minutes.items()} if report else {}
            ),
            "plan": out.plan.model_dump(mode="json") if out.plan else None,
        }


@dataclass
class ArmSummary:
    arm: str
    results: list[CaseResult] = field(default_factory=list)
    skipped: str | None = None  # why the arm didn't run at all

    def as_json(self) -> dict[str, Any]:
        rs = self.results
        if self.skipped or not rs:
            return {"arm": self.arm, "cases": 0, "skipped": self.skipped}
        checked = [r.report for r in rs if r.report is not None]
        travel = [m for rep in checked for m in rep.daily_travel_minutes.values() if m is not None]
        latencies = sorted(r.output.latency_seconds for r in rs)
        by_difficulty = {
            d: _rate([r.passed for r in rs if r.difficulty == d])
            for d in ("easy", "medium", "hard")
            if any(r.difficulty == d for r in rs)
        }
        return {
            "arm": self.arm,
            "cases": len(rs),
            "pass_rate": _rate([r.passed for r in rs]),
            "pass_rate_by_difficulty": by_difficulty,
            # share of checked plans with at least one violation of each kind
            "violation_rates": {k: _rate([rep.count(k) > 0 for rep in checked]) for k in KINDS},
            "hallucinated_places": sum(rep.count("hallucinated") for rep in checked),
            "mean_daily_travel_minutes": round(statistics.fmean(travel), 1) if travel else None,
            "latency_p50_seconds": round(_percentile(latencies, 50), 2),
            "latency_p95_seconds": round(_percentile(latencies, 95), 2),
            "mean_cost_usd": round(statistics.fmean(r.output.cost_usd for r in rs), 4),
            "total_cost_usd": round(sum(r.output.cost_usd for r in rs), 4),
            "mean_tokens": round(statistics.fmean(r.output.tokens for r in rs)),
            "fallback_rate": _rate([r.output.mode in ("degraded", "basic") for r in rs]),
            # share of cases where each stage of the degradation ladder fell back
            "fallback_rate_by_stage": {
                stage: _rate([stage in r.output.fallbacks for r in rs])
                for stage in sorted({s for r in rs for s in r.output.fallbacks})
            },
            "failed_runs": sum(r.output.mode == "failed" for r in rs),
            "infeasible_cases_caught": _caught(rs),
            "mean_unverified_per_plan": (
                round(statistics.fmean(len(rep.unverified) for rep in checked), 1)
                if checked
                else None
            ),
        }


def run(
    arms: Sequence[Arm],
    cases: Sequence[EvalCase],
    reference: Reference,
    *,
    max_cost_usd: float = 5.0,
    max_seconds: float | None = None,
    case_seconds: float | None = None,
    out_dir: Path | None = None,
    progress: bool = True,
    on_spend: Callable[[float, dict[str, Any]], object] | None = None,
) -> list[ArmSummary]:
    """Every arm on every case, until the spend or time cap. With `out_dir`, each case's result is
    appended to results.jsonl as soon as it's checked."""
    summaries = []
    spent = 0.0
    started = clock.monotonic()
    lines = None
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        lines = (out_dir / "results.jsonl").open("w", encoding="utf-8")
    for arm in arms:
        summary = ArmSummary(arm.name)
        summaries.append(summary)
        _configure(arm, case_seconds, progress)
        for case in cases:
            if spent >= max_cost_usd:
                summary.skipped = summary.skipped or f"stopped: reached the ${max_cost_usd} cap"
                break
            if max_seconds is not None and clock.monotonic() - started >= max_seconds:
                summary.skipped = summary.skipped or f"stopped: ran {max_seconds / 60:.0f} minutes"
                break
            if progress:
                print(f"  {arm.name:<14} {case.id:<34} ...", file=sys.stderr, flush=True)
            case_started = clock.monotonic()
            try:
                output = arm.run(case)
            except NotBuilt as exc:
                summary.skipped = str(exc)
                break
            except Exception as exc:  # one broken case shouldn't end the run
                output = ArmOutput(None, "failed", 0.0, reason=f"{type(exc).__name__}: {exc}")
            spent += output.cost_usd
            if on_spend is not None and output.cost_usd > 0:  # the portal's costs (spend_log)
                on_spend(output.cost_usd, {"arm": arm.name, "case": case.id})
            report = check(output.plan, case.trip, reference) if output.plan else None
            result = CaseResult(
                arm.name,
                case.id,
                case.difficulty,
                case.expect_feasible,
                output,
                report,
                case.expect,
            )
            summary.results.append(result)
            if lines is not None:
                lines.write(json.dumps(result.as_json(), default=str) + "\n")
                lines.flush()
            if progress:
                verdict = "pass" if result.passed else "FAIL"
                kinds = ",".join(k for k in KINDS if report and report.count(k)) or output.mode
                took = clock.monotonic() - case_started
                print(
                    f"  {arm.name:<14} {case.id:<34} {verdict}  {kinds}"
                    f"  ({took:.0f}s, ${output.cost_usd:.3f}; run total ${spent:.3f})",
                    file=sys.stderr,
                    flush=True,
                )
    if lines is not None:
        lines.close()
    return summaries


def _configure(arm: Arm, case_seconds: float | None, progress: bool) -> None:
    """Give the full pipeline its per-case time budget and a progress printer."""
    if isinstance(arm, WaypointArm):
        if case_seconds is not None:
            arm.time_budget_seconds = case_seconds
        if progress:
            case_start = [clock.monotonic()]

            def show(stage: str, detail: str) -> None:
                if stage == "parsed":
                    case_start[0] = clock.monotonic()
                elapsed = clock.monotonic() - case_start[0]
                print(f"      {elapsed:5.0f}s {stage}: {detail[:100]}", file=sys.stderr, flush=True)

            arm.on_event = show


def write(summaries: list[ArmSummary], out_dir: Path, *, results_written: bool = False) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    if not results_written:  # run() already appended them as it went
        with (out_dir / "results.jsonl").open("w", encoding="utf-8") as f:
            for summary in summaries:
                for result in summary.results:
                    f.write(json.dumps(result.as_json(), default=str) + "\n")
    data = [s.as_json() for s in summaries]
    (out_dir / "summary.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
    (out_dir / "summary.md").write_text(markdown_table(data), encoding="utf-8")
    write_report(out_dir)  # report.html: the charts
    return out_dir


def markdown_table(data: list[dict[str, Any]]) -> str:
    rows: list[tuple[str, Callable[[dict[str, Any]], object]]] = [
        ("Cases", lambda s: s["cases"]),
        ("**Final pass rate**", lambda s: _pct(s["pass_rate"])),
        (
            "Pass rate: easy / medium / hard",
            lambda s: " / ".join(
                _pct(s["pass_rate_by_difficulty"].get(d)) for d in ("easy", "medium", "hard")
            ),
        ),
        *[
            (f"Plans with {k} violations", lambda s, k=k: _pct(s["violation_rates"][k]))
            for k in KINDS
        ],
        ("Hallucinated places (total)", lambda s: s["hallucinated_places"]),
        ("Infeasible requests caught", lambda s: s["infeasible_cases_caught"]),
        ("Mean daily travel (min)", lambda s: s["mean_daily_travel_minutes"]),
        (
            "Latency p50 / p95 (s)",
            lambda s: f"{s['latency_p50_seconds']} / {s['latency_p95_seconds']}",
        ),
        ("Cost per plan (USD)", lambda s: f"${s['mean_cost_usd']:.4f}"),
        ("Fallback rate", lambda s: _pct(s["fallback_rate"])),
        (
            "Fallbacks by stage",
            lambda s: (
                ", ".join(f"{k} {_pct(v)}" for k, v in s["fallback_rate_by_stage"].items()) or "-"
            ),
        ),
        ("Failed runs", lambda s: s["failed_runs"]),
    ]
    ran = [s for s in data if not s.get("skipped") and s["cases"]]
    lines = []
    if ran:
        lines.append("| Metric | " + " | ".join(s["arm"] for s in ran) + " |")
        lines.append("|---|" + "---|" * len(ran))
        for label, get in rows:
            lines.append(f"| {label} | " + " | ".join(str(get(s)) for s in ran) + " |")
    for s in data:
        if s.get("skipped"):
            lines.append(f"\n_{s['arm']}: {s['skipped']}_")
    return "\n".join(lines) + "\n"


def reference_connection() -> psycopg.Connection[Any]:
    """The checker's connection: autocommit, so the walking times it fills in (and the spend it
    records) are written at once. Held in a transaction, those rows stayed locked and the planner,
    on its own connection, waited on them forever when a later case needed the same pairs."""
    from backend.db.session import sync_database_url

    return psycopg.connect(sync_database_url(), autocommit=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--arms", default="baseline", help="comma-separated (see eval/arms.py)")
    parser.add_argument("--difficulty", choices=["easy", "medium", "hard"])
    parser.add_argument("--city", help="only cases for this city slug")
    parser.add_argument("--case", action="append", help="only these case ids (repeatable)")
    parser.add_argument("--limit", type=int, help="at most this many cases")
    parser.add_argument("--max-cost-usd", type=float, default=5.0)
    parser.add_argument("--max-minutes", type=float, default=30, help="stop starting cases after")
    parser.add_argument(
        "--case-seconds", type=float, default=180, help="the full pipeline's time budget per case"
    )
    parser.add_argument("--out", type=Path, help="results directory (default: a new timestamp)")
    parser.add_argument("--fail-under", type=float, help="exit 1 if any arm's pass rate is below")
    args = parser.parse_args(argv)

    cases = [
        c
        for c in load()
        if (args.difficulty is None or c.difficulty == args.difficulty)
        and (args.city is None or c.trip.city == args.city)
        and (not args.case or c.id in args.case)
    ][: args.limit]
    arms = [arm_named(a.strip()) for a in args.arms.split(",") if a.strip()]
    out = args.out or RESULTS / datetime.now(UTC).strftime("%Y%m%d-%H%M%S")

    from eval.reference import DbReference

    started = clock.monotonic()
    with reference_connection() as conn:
        summaries = run(
            arms,
            cases,
            DbReference(conn),
            max_cost_usd=args.max_cost_usd,
            max_seconds=args.max_minutes * 60,
            case_seconds=args.case_seconds,
            out_dir=out,
            on_spend=lambda cost, detail: _record(conn, cost, detail),
        )
    write(summaries, out, results_written=True)
    print((out / "summary.md").read_text(encoding="utf-8"))
    print(f"{len(cases)} cases in {clock.monotonic() - started:.0f}s -> {out}")

    if args.fail_under is not None:
        rates = [s.as_json().get("pass_rate") for s in summaries if not s.skipped]
        if any(r is not None and r < args.fail_under for r in rates):
            return 1
    return 0


def _record(conn: Any, cost: float, detail: dict[str, Any]) -> None:
    from backend import spend

    spend.record(conn, service="openrouter", purpose="evaluation", cost_usd=cost, detail=detail)
    conn.commit()


def _rate(flags: Sequence[bool]) -> float | None:
    return round(sum(flags) / len(flags), 3) if flags else None


def _pct(rate: float | None) -> str:
    return "-" if rate is None else f"{rate * 100:.0f}%"


def _percentile(values: Sequence[float], p: int) -> float:
    if not values:
        return 0.0
    k = (len(values) - 1) * p / 100
    lo = int(k)
    hi = min(lo + 1, len(values) - 1)
    return values[lo] + (values[hi] - values[lo]) * (k - lo)


def _caught(results: Sequence[CaseResult]) -> str:
    expected = [r for r in results if not r.expect_feasible]
    return f"{sum(r.passed for r in expected)} of {len(expected)}" if expected else "-"


if __name__ == "__main__":
    sys.exit(main())
