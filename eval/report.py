# ruff: noqa: E501, RUF001  (HTML and SVG templates run long; an en dash marks a missing value)
"""Charts for an evaluation run: report.html next to its summary.json (spec: Phase 10, "tables and
charts"). Self-contained (inline SVG, CSS and a few lines of JS): opens in any browser, offline.

    python -m eval.report eval/results/<run>

The runner writes it with every run. Charts, one measure each (never two scales on one chart):
pass rate by difficulty, plans with each kind of violation, cost per plan, and median latency.
Every bar carries its value as text and the summary table is included, so nothing rests on color.

Colors: the dataviz skill's validated categorical palette (light and dark steps of the same hues),
one fixed slot per arm, so an arm keeps its color across every chart and run.
"""

import argparse
import html
import json
from pathlib import Path
from typing import Any

# Fixed slots: an arm's color never depends on which arms ran.
ARM_SLOTS = {"baseline": 0, "baseline_rag": 1, "waypoint": 2}
LIGHT = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4", "#008300", "#6250d6", "#e34948"]
DARK = ["#3987e5", "#d95926", "#199e70", "#c98500", "#d55181", "#0ca30c", "#9085e9", "#e66767"]
KIND_LABELS = {
    "hallucinated": "Made-up places",
    "hours": "Closed at visit",
    "travel": "Not enough travel time",
    "budget": "Over budget",
    "constraint": "Ignored the request",
}


def slots(arms: list[str]) -> dict[str, int]:
    """Known arms always have their slot; others (replay:...) take the slots after them, in order,
    so a color always means the same arm across reports."""
    free = iter(range(len(ARM_SLOTS), len(LIGHT)))
    return {a: ARM_SLOTS[a] if a in ARM_SLOTS else next(free) for a in arms}


def grouped_bars(
    title: str,
    groups: list[str],
    arms: list[str],
    value: Any,  # (arm, group) -> float | None
    *,
    percent: bool,
    fmt: Any = None,
) -> str:
    """One chart: a cluster of bars per group, one bar per arm, values printed above the bars."""
    width, height, left, bottom, top = 640, 260, 44, 40, 24
    plot_w, plot_h = width - left - 12, height - bottom - top
    values = [value(a, g) for g in groups for a in arms]
    peak = 1.0 if percent else max([v for v in values if v is not None] or [1.0]) * 1.15 or 1.0
    cluster = plot_w / max(1, len(groups))
    bar = min(36.0, (cluster - 18) / max(1, len(arms)) - 2)
    show = fmt or (lambda v: f"{v * 100:.0f}%" if percent else f"{v:g}")
    parts = [f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{html.escape(title)}">']
    for tick in (0, 0.5, 1.0):  # recessive grid
        y = top + plot_h * (1 - tick)
        label = show(tick * peak) if percent or tick else "0"
        parts.append(
            f'<line class="grid" x1="{left}" x2="{width - 12}" y1="{y:.1f}" y2="{y:.1f}"/>'
        )
        parts.append(
            f'<text class="axis" x="{left - 6}" y="{y + 4:.1f}" text-anchor="end">{label}</text>'
        )
    for gi, group in enumerate(groups):
        x0 = left + gi * cluster + (cluster - len(arms) * (bar + 2)) / 2
        for ai, arm in enumerate(arms):
            v = value(arm, group)
            x = x0 + ai * (bar + 2)
            if v is None:
                parts.append(
                    f'<text class="na" x="{x + bar / 2:.1f}" y="{top + plot_h - 4:.1f}" text-anchor="middle">–</text>'
                )
                continue
            h = max(0.0, plot_h * v / peak)
            y = top + plot_h - h
            tip = html.escape(f"{arm} · {group}: {show(v)}")
            # Rounded top only (the data end), square at the baseline.
            r = min(4.0, h / 2, bar / 2)
            path = (f"M{x:.1f},{top + plot_h:.1f} V{y + r:.1f} Q{x:.1f},{y:.1f} {x + r:.1f},{y:.1f}"
                    f" H{x + bar - r:.1f} Q{x + bar:.1f},{y:.1f} {x + bar:.1f},{y + r:.1f}"
                    f" V{top + plot_h:.1f} Z")  # fmt: skip
            parts.append(f'<path class="s{slots(arms)[arm]}" d="{path}" data-tip="{tip}"/>')
            parts.append(
                f'<text class="value" x="{x + bar / 2:.1f}" y="{y - 5:.1f}" text-anchor="middle">{show(v)}</text>'
            )
        if len(groups) > 1:
            parts.append(
                f'<text class="axis" x="{left + gi * cluster + cluster / 2:.1f}" y="{height - bottom + 18}" text-anchor="middle">{html.escape(group)}</text>'
            )
    parts.append("</svg>")
    return f"<figure><figcaption>{html.escape(title)}</figcaption>{''.join(parts)}</figure>"


def render(summary: list[dict[str, Any]], table_md: str, run_name: str) -> str:
    ran = [s for s in summary if s.get("cases") and not s.get("skipped")]
    arms = [s["arm"] for s in ran]
    by = {s["arm"]: s for s in ran}
    slot = slots(arms)
    difficulty = ["easy", "medium", "hard"]
    charts = [
        grouped_bars(
            "Pass rate by difficulty (zero violations, or infeasible correctly declined)",
            ["all", *difficulty],
            arms,
            lambda a, g: (
                by[a]["pass_rate"] if g == "all" else by[a]["pass_rate_by_difficulty"].get(g)
            ),
            percent=True,
        ),
        grouped_bars(
            "Plans with at least one violation, by kind (lower is better)",
            list(KIND_LABELS.values()),
            arms,
            lambda a, g: by[a]["violation_rates"].get(
                next(k for k, v in KIND_LABELS.items() if v == g)
            ),
            percent=True,
        ),
        grouped_bars(
            "Cost per plan (USD)",
            ["cost"],
            arms,
            lambda a, g: by[a]["mean_cost_usd"],
            percent=False,
            fmt=lambda v: f"${v:.3f}",
        ),
        grouped_bars(
            "Median time to a plan (seconds)",
            ["latency"],
            arms,
            lambda a, g: by[a]["latency_p50_seconds"],
            percent=False,
            fmt=lambda v: f"{v:.1f}s",
        ),
    ]
    legend = "".join(
        f'<span class="key"><span class="swatch s{slot[a]}"></span>{html.escape(a)}'
        f' <span class="muted">({by[a]["cases"]} cases)</span></span>'
        for a in arms
    )
    skipped = "".join(
        f"<p class='muted'>{html.escape(s['arm'])}: {html.escape(str(s['skipped']))}</p>"
        for s in summary
        if s.get("skipped")
    )
    series_css = "\n".join(
        f".s{i} {{ fill: var(--s{i}); background: var(--s{i}); }}" for i in range(len(LIGHT))
    )
    light_vars = " ".join(f"--s{i}: {c};" for i, c in enumerate(LIGHT))
    dark_vars = " ".join(f"--s{i}: {c};" for i, c in enumerate(DARK))
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Waypoint evaluation · {html.escape(run_name)}</title>
<style>
:root {{ --surface: #fcfcfb; --text: #1f1f1d; --muted: #6b6a63; --grid: #e6e5df; {light_vars} }}
@media (prefers-color-scheme: dark) {{
  :root {{ --surface: #1a1a19; --text: #f0efec; --muted: #a9a89e; --grid: #2e2e2c; {dark_vars} }}
}}
body {{ margin: 0; background: var(--surface); color: var(--text);
  font: 14px/1.5 system-ui, sans-serif; }}
main {{ max-width: 720px; margin: 0 auto; padding: 24px 16px 48px; }}
h1 {{ font-size: 22px; margin: 0 0 4px; }}
.muted {{ color: var(--muted); }}
.legend {{ display: flex; flex-wrap: wrap; gap: 16px; margin: 16px 0 8px; }}
.key {{ display: inline-flex; align-items: center; gap: 6px; }}
.swatch {{ width: 12px; height: 12px; border-radius: 3px; display: inline-block; }}
figure {{ margin: 24px 0; }}
figcaption {{ font-weight: 600; margin-bottom: 6px; }}
svg {{ width: 100%; height: auto; overflow: visible; }}
svg text {{ font: 11px system-ui, sans-serif; fill: var(--muted); }}
svg text.value {{ fill: var(--text); font-weight: 600; }}
svg .grid {{ stroke: var(--grid); stroke-width: 1; }}
svg path {{ stroke: var(--surface); stroke-width: 1; }}
svg path:hover {{ opacity: .85; }}
{series_css}
table {{ border-collapse: collapse; width: 100%; font-size: 13px; }}
th, td {{ text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--grid); }}
#tip {{ position: fixed; pointer-events: none; background: var(--text); color: var(--surface);
  padding: 4px 8px; border-radius: 6px; font-size: 12px; display: none; }}
</style></head>
<body><main>
<h1>Waypoint evaluation</h1>
<p class="muted">Run {html.escape(run_name)}. Each arm planned the same cases; one checker scored them all.</p>
<div class="legend">{legend}</div>
{skipped}
{"".join(charts)}
<h2>All measures</h2>
{markdown_to_table(table_md)}
</main>
<div id="tip"></div>
<script>
const tip = document.getElementById("tip");
document.querySelectorAll("[data-tip]").forEach((el) => {{
  el.addEventListener("mousemove", (e) => {{
    tip.textContent = el.dataset.tip; tip.style.display = "block";
    tip.style.left = e.clientX + 12 + "px"; tip.style.top = e.clientY + 12 + "px";
  }});
  el.addEventListener("mouseleave", () => (tip.style.display = "none"));
}});
</script>
</body></html>
"""


def markdown_to_table(md: str) -> str:
    """The runner's summary.md table as HTML (the table view of the charts)."""
    rows = [
        line for line in md.splitlines() if line.startswith("|") and not line.startswith("|---")
    ]
    if not rows:
        return ""

    def cells(line: str) -> list[str]:
        return [html.escape(c.strip().strip("*")) for c in line.strip("|").split("|")]

    head, *body = rows
    out = ["<table><thead><tr>", *(f"<th>{c}</th>" for c in cells(head)), "</tr></thead><tbody>"]
    for line in body:
        out += ["<tr>", *(f"<td>{c}</td>" for c in cells(line)), "</tr>"]
    out.append("</tbody></table>")
    return "".join(out)


def write_report(run_dir: Path) -> Path:
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    table = (run_dir / "summary.md").read_text(encoding="utf-8")
    out = run_dir / "report.html"
    out.write_text(render(summary, table, run_dir.name), encoding="utf-8")
    return out


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("run", type=Path, help="an eval/results/<run> directory")
    print(write_report(parser.parse_args(argv).run))


if __name__ == "__main__":
    main()
