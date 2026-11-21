import { useQuery } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";

import { getCosts, type Costs } from "../api";

const PERIODS: { key: keyof Costs["recorded"]; label: string }[] = [
  { key: "week", label: "This week" },
  { key: "month", label: "This month" },
  { key: "year", label: "This year" },
];

// Services Waypoint uses that cost nothing, listed so nothing paid is missed.
const FREE = [
  "Nominatim (finding cities)",
  "Overpass (on-demand city data)",
  "Geofabrik (map downloads)",
  "Wikivoyage and Wikidata",
  "ExchangeRate-API (exchange rates)",
  "OSRM (walking routes, self-hosted)",
];

export function CostsSection() {
  const costs = useQuery({ queryKey: ["costs"], queryFn: getCosts });
  const c = costs.data;

  return (
    <section className="rounded-[24px] border border-line bg-card p-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h3 className="font-display text-2xl">Costs</h3>
          <p className="text-sm text-muted">Recorded by Waypoint, in US dollars (weeks start Monday, UTC).</p>
        </div>
        <button
          onClick={() => void costs.refetch()}
          className="inline-flex items-center gap-1.5 rounded-full border border-line px-3 py-1.5 text-sm text-ink-2 hover:border-ink/40"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${costs.isFetching ? "animate-spin" : ""}`} /> Refresh
        </button>
      </div>

      <div className="mt-4 grid gap-3 sm:grid-cols-3">
        {PERIODS.map(({ key, label }) => {
          const period = c?.recorded[key];
          return (
            <div key={key} className="rounded-2xl border border-line bg-paper/50 p-4">
              <p className="font-mono text-[10px] uppercase tracking-widest text-muted">{label}</p>
              <p className="font-display text-3xl tabular-nums">{period ? usd(period.total_usd) : "–"}</p>
              <ul className="mt-2 space-y-0.5 text-xs text-muted">
                {period && Object.keys(period.by_purpose).length === 0 && <li>Nothing spent.</li>}
                {Object.entries(period?.by_purpose ?? {}).map(([purpose, amount]) => (
                  <li key={purpose} className="flex justify-between gap-2">
                    <span>{purpose}</span>
                    <span className="font-mono tabular-nums">{usd(amount)}</span>
                  </li>
                ))}
              </ul>
            </div>
          );
        })}
      </div>

      <p className="mt-6 font-mono text-[11px] uppercase tracking-widest text-muted">Live from each service</p>
      <div className="mt-2 grid gap-3 md:grid-cols-3">
        <Service name="OpenRouter (models)" problem={c && !c.openrouter.available ? c.openrouter.problem : null}>
          {c?.openrouter.available && (
            <>
              <Meter
                used={(c.openrouter.limit_usd ?? 0) - (c.openrouter.remaining_usd ?? 0)}
                limit={c.openrouter.limit_usd}
                label={`${usd(c.openrouter.remaining_usd)} left of ${usd(c.openrouter.limit_usd)}`}
              />
              <dl className="mt-3 grid grid-cols-2 gap-x-3 gap-y-1 text-xs">
                <Row label="Today" value={usd(c.openrouter.today_usd)} />
                <Row label="This week" value={usd(c.openrouter.week_usd)} />
                <Row label="This month" value={usd(c.openrouter.month_usd)} />
                <Row label="Since the key began" value={usd(c.openrouter.total_usd)} />
              </dl>
            </>
          )}
        </Service>
        <Service name="Tavily (web search)" problem={c && !c.tavily.available ? c.tavily.problem : null}>
          {c?.tavily.available && (
            <>
              <Meter
                used={c.tavily.credits_used ?? 0}
                limit={c.tavily.credits_limit}
                label={`${c.tavily.credits_used ?? 0} of ${c.tavily.credits_limit ?? "?"} credits this month`}
              />
              <dl className="mt-3 grid grid-cols-2 gap-x-3 gap-y-1 text-xs">
                <Row label="Plan" value={c.tavily.plan ?? "–"} />
                <Row
                  label="Pay-as-you-go"
                  value={`${usd(c.tavily.paygo_used_usd)} of ${usd(c.tavily.paygo_limit_usd)}`}
                />
              </dl>
            </>
          )}
        </Service>
        <Service name="CARTO (map tiles)" problem={null}>
          {c && (
            <>
              <Meter
                used={c.map_tiles.requests_this_month}
                limit={c.map_tiles.limit}
                label={`${c.map_tiles.requests_this_month.toLocaleString()} of ${c.map_tiles.limit.toLocaleString()} requests this month`}
              />
              <p className="mt-3 text-xs text-muted">Free up to 1M a month; Waypoint stops at its own cap.</p>
            </>
          )}
        </Service>
      </div>

      <div className="mt-6 grid gap-4 sm:grid-cols-[1fr_1.2fr]">
        <div>
          <p className="font-mono text-[11px] uppercase tracking-widest text-muted">Free services</p>
          <ul className="mt-2 space-y-0.5 text-sm text-ink-2">
            {FREE.map((f) => (
              <li key={f}>{f}</li>
            ))}
          </ul>
        </div>
        <p className="self-end rounded-xl bg-paper px-3 py-2 text-xs text-muted">
          Waypoint's records and each service's own figures can differ: spend from before Waypoint recorded it,
          or from tools outside it, shows only in the service's figure.
        </p>
      </div>
      {costs.isError && <p className="mt-3 text-sm text-coral">{costs.error.message}</p>}
    </section>
  );
}

function Service({ name, problem, children }: { name: string; problem: string | null | undefined; children: React.ReactNode }) {
  return (
    <div className="rounded-2xl border border-line p-4">
      <p className="font-semibold">{name}</p>
      {problem ? <p className="mt-2 text-sm text-coral">Unavailable right now ({problem}).</p> : <div className="mt-2">{children}</div>}
    </div>
  );
}

function Meter({ used, limit, label }: { used: number; limit: number | null; label: string }) {
  const pct = limit ? Math.min(100, Math.round((used / limit) * 100)) : 0;
  return (
    <div>
      <div className="h-2 overflow-hidden rounded-full bg-paper-2" title={`${pct}% used`}>
        <div className={`h-full rounded-full ${pct >= 90 ? "bg-coral" : "bg-sea"}`} style={{ width: `${pct}%` }} />
      </div>
      <p className="mt-1.5 text-sm">{label}</p>
    </div>
  );
}

function Row({ label, value }: { label: string; value: string }) {
  return (
    <>
      <dt className="text-muted">{label}</dt>
      <dd className="text-right font-mono tabular-nums">{value}</dd>
    </>
  );
}

function usd(value: number | null | undefined): string {
  if (value === null || value === undefined) return "–";
  return value < 1 && value > 0 ? `$${value.toFixed(3)}` : `$${value.toFixed(2)}`;
}
