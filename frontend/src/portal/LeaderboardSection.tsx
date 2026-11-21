import { useQuery } from "@tanstack/react-query";
import { useState } from "react";

import { getLeaderboard, type Period } from "../api";
import { countryName } from "./countries";

const PERIODS: { key: Period; label: string }[] = [
  { key: "7d", label: "7 days" },
  { key: "30d", label: "30 days" },
  { key: "all", label: "All time" },
];

/** The most-planned cities, as bars with their counts; beside them, what travelers asked for that
 * Waypoint couldn't plan well. One measure, one hue: no legend needed. */
export function LeaderboardSection() {
  const [period, setPeriod] = useState<Period>("30d");
  const board = useQuery({ queryKey: ["leaderboard", period], queryFn: () => getLeaderboard(period) });
  const leaders = board.data?.leaders ?? [];
  const peak = Math.max(1, ...leaders.map((l) => l.trips));

  return (
    <section className="rounded-[24px] border border-line bg-card p-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h3 className="font-display text-2xl">Most-planned cities</h3>
          <p className="text-sm text-muted">
            {board.data ? `${board.data.trips_planned} trips planned` : "…"} ·{" "}
            {PERIODS.find((p) => p.key === period)?.label.toLowerCase()}
          </p>
        </div>
        <div className="flex rounded-full border border-line bg-paper p-1" role="tablist" aria-label="Period">
          {PERIODS.map((p) => (
            <button
              key={p.key}
              role="tab"
              aria-selected={period === p.key}
              onClick={() => setPeriod(p.key)}
              className={`rounded-full px-3 py-1 text-sm transition ${
                period === p.key ? "bg-ink text-card" : "text-muted hover:text-ink"
              }`}
            >
              {p.label}
            </button>
          ))}
        </div>
      </div>

      <div className="mt-5 grid gap-6 lg:grid-cols-[1.4fr_1fr]">
        <div>
          {leaders.length === 0 ? (
            <p className="rounded-xl border border-dashed border-line p-4 text-sm text-muted">
              No trips planned in this period yet. Cities appear here as travelers plan trips.
            </p>
          ) : (
            <ol className="space-y-2">
              {leaders.map((l, i) => (
                <li key={l.slug} className="grid grid-cols-[1.5rem_minmax(0,9rem)_1fr] items-center gap-3 text-sm">
                  <span className="font-mono text-xs text-muted">{i + 1}</span>
                  <span className="truncate" title={`${l.name}, ${countryName(l.country)}`}>
                    {l.name} <span className="text-muted">· {l.country}</span>
                  </span>
                  <span className="flex items-center gap-2">
                    <span
                      className="h-3 rounded-r-[4px] bg-sea"
                      style={{ width: `${Math.max(4, (l.trips / peak) * 100)}%` }}
                      title={`${l.trips} trips`}
                    />
                    <span className="font-mono text-xs tabular-nums">{l.trips}</span>
                  </span>
                </li>
              ))}
            </ol>
          )}
        </div>

        <div>
          <p className="font-mono text-[11px] uppercase tracking-widest text-muted">Asked for, not planned well</p>
          <p className="mt-1 text-xs text-muted">Unsupported, failed or basic-mode requests: candidates to build next.</p>
          {(board.data?.unmet ?? []).length === 0 ? (
            <p className="mt-3 text-sm text-muted">None in this period.</p>
          ) : (
            <ul className="mt-3 space-y-1.5 text-sm">
              {board.data?.unmet.map((u) => (
                <li key={u.city} className="flex justify-between gap-3">
                  <span className="truncate">{u.city}</span>
                  <span className="font-mono text-xs tabular-nums text-muted">
                    {u.requests} request{u.requests === 1 ? "" : "s"}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>
      {board.isError && <p className="mt-3 text-sm text-coral">{board.error.message}</p>}
    </section>
  );
}
