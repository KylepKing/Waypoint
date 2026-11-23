import { useQuery } from "@tanstack/react-query";
import { ChevronDown } from "lucide-react";
import { useState } from "react";

import { duration, getRecentTrips, getTripDetail, type TripDetail, type TripRow } from "./opsApi";

/** The latest trips, to debug a bad plan: open one for its stages and model calls. */
export function TripsSection() {
  const trips = useQuery({ queryKey: ["recent-trips"], queryFn: getRecentTrips, refetchInterval: 15_000 });
  const [open, setOpen] = useState<string | null>(null);

  return (
    <section className="rounded-[24px] border border-line bg-card p-5">
      <h3 className="font-display text-2xl">Recent trips</h3>
      <p className="text-sm text-muted">The last 30: request, city, outcome, fallbacks, cost and time.</p>
      {trips.data?.length === 0 && (
        <p className="mt-4 rounded-xl border border-dashed border-line p-4 text-sm text-muted">No trips yet.</p>
      )}
      <ul className="mt-4 divide-y divide-line/60 rounded-2xl border border-line">
        {trips.data?.map((t) => (
          <li key={t.id}>
            <button
              onClick={() => setOpen(open === t.id ? null : t.id)}
              aria-expanded={open === t.id}
              className="flex w-full items-center gap-3 px-3 py-2.5 text-left text-sm"
            >
              <ChevronDown className={`h-4 w-4 shrink-0 text-muted transition ${open === t.id ? "" : "-rotate-90"}`} />
              <span className="min-w-0 flex-1">
                <span className="block truncate">{t.request}</span>
                <span className="block truncate text-xs text-muted">
                  {new Date(t.created_at).toLocaleString()} · {t.city ?? "no city"} · {t.mode}
                  {t.fallbacks.length ? ` · ${t.fallbacks.length} fallback${t.fallbacks.length === 1 ? "" : "s"}` : ""}
                </span>
              </span>
              <Outcome trip={t} />
              <span className="hidden w-40 shrink-0 whitespace-nowrap text-right font-mono text-xs tabular-nums text-muted sm:block">
                ${t.cost_usd.toFixed(4)} · {duration(t.seconds)}
              </span>
            </button>
            {open === t.id && <Detail id={t.id} />}
          </li>
        ))}
      </ul>
      {trips.isError && <p className="mt-3 text-sm text-coral">{trips.error.message}</p>}
    </section>
  );
}

function Outcome({ trip: t }: { trip: TripRow }) {
  const [label, look] = t.stuck
    ? ["stuck", "bg-coral-soft text-coral"]
    : t.status === "failed"
      ? ["failed", "bg-coral-soft text-coral"]
      : t.status !== "done"
        ? [t.status, "bg-sea-soft text-sea"]
        : t.outcome === "planned"
          ? ["planned", "bg-moss-soft text-moss"]
          : [(t.outcome ?? "done").replace("_", " "), "bg-sun-soft text-ink-2"];
  return (
    <span className={`shrink-0 rounded-full px-2 py-0.5 text-[11px] ${look}`} title={t.stuck ? "No live worker holds this trip's job" : undefined}>
      {label}
    </span>
  );
}

function Detail({ id }: { id: string }) {
  const detail = useQuery({ queryKey: ["trip-detail", id], queryFn: () => getTripDetail(id) });
  const d = detail.data;
  if (!d) return <p className="px-10 pb-3 text-xs text-muted">{detail.isError ? detail.error.message : "Loading…"}</p>;
  const start = d.stages.length ? new Date(d.stages[0].at).getTime() : 0;
  return (
    <div className="space-y-3 px-3 pb-3 sm:pl-10">
      <p className="font-mono text-[11px] text-muted">{d.trip.id}</p>
      <p className="whitespace-pre-wrap rounded-lg bg-paper px-3 py-2 text-sm">{d.trip.request}</p>
      {d.failure_reason && <p className="rounded-lg bg-coral-soft px-3 py-2 text-xs text-coral">{d.failure_reason}</p>}
      {d.question && <p className="text-xs text-ink-2">Asked: {d.question}</p>}
      {d.stages.length > 0 && (
        <ol className="space-y-0.5 font-mono text-[11px]">
          {d.stages.map((s, i) => (
            <li key={i} className="flex gap-2">
              <span className="w-12 shrink-0 text-right tabular-nums text-muted">
                +{Math.round((new Date(s.at).getTime() - start) / 1000)}s
              </span>
              <span className={`w-20 shrink-0 ${s.stage === "degraded" ? "text-coral" : "text-muted"}`}>{s.stage}</span>
              <span className="min-w-0 break-words text-ink-2">{s.detail}</span>
            </li>
          ))}
        </ol>
      )}
      {d.calls.length > 0 && <Calls calls={d.calls} />}
    </div>
  );
}

function Calls({ calls }: { calls: TripDetail["calls"] }) {
  // One row per purpose: a trip makes dozens of extract calls.
  const byPurpose = new Map<string, { n: number; cost: number; seconds: number; tokens: number; model: string }>();
  for (const c of calls) {
    const row = byPurpose.get(c.purpose) ?? { n: 0, cost: 0, seconds: 0, tokens: 0, model: c.model };
    row.n += 1;
    row.cost += c.cost_usd;
    row.seconds += c.seconds;
    row.tokens += c.prompt_tokens + c.completion_tokens;
    byPurpose.set(c.purpose, row);
  }
  return (
    <table className="w-full text-xs">
      <thead className="text-left text-muted">
        <tr>
          <th className="font-normal">Model calls</th>
          <th className="text-right font-normal">Calls</th>
          <th className="text-right font-normal">Tokens</th>
          <th className="text-right font-normal">Time</th>
          <th className="text-right font-normal">Cost</th>
        </tr>
      </thead>
      <tbody className="font-mono tabular-nums">
        {[...byPurpose].map(([purpose, r]) => (
          <tr key={purpose} className="border-t border-line/60">
            <td className="py-1 font-sans" title={r.model}>
              {purpose}
            </td>
            <td className="py-1 text-right">{r.n}</td>
            <td className="py-1 text-right">{r.tokens.toLocaleString()}</td>
            <td className="py-1 text-right">{r.seconds.toFixed(1)} s</td>
            <td className="py-1 text-right">${r.cost.toFixed(4)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
