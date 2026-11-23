import { useQuery } from "@tanstack/react-query";
import { AlertTriangle, CheckCircle2, RefreshCw, XCircle } from "lucide-react";

import { duration, getHealth, type CheckState } from "./opsApi";

const LOOK: Record<CheckState, { icon: typeof CheckCircle2; label: string; tone: string }> = {
  ok: { icon: CheckCircle2, label: "OK", tone: "text-moss" },
  warn: { icon: AlertTriangle, label: "Warning", tone: "text-sun" },
  down: { icon: XCircle, label: "Down", tone: "text-coral" },
};

/** Is everything Waypoint needs answering? Each check carries an icon and a word, never color alone. */
export function HealthSection() {
  const health = useQuery({ queryKey: ["health"], queryFn: getHealth, refetchInterval: 30_000 });
  const checks = health.data?.checks ?? [];
  const worst = checks.some((c) => c.state === "down") ? "down" : checks.some((c) => c.state === "warn") ? "warn" : "ok";

  return (
    <section className="rounded-[24px] border border-line bg-card p-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h3 className="font-display text-2xl">Health</h3>
          <p className="text-sm text-muted">
            {health.data
              ? `${worst === "ok" ? "Everything answers" : worst === "warn" ? "Something needs a look" : "Something is down"} · checked ${new Date(health.data.checked_at).toLocaleTimeString()}`
              : "Checking…"}
          </p>
        </div>
        <button
          onClick={() => void health.refetch()}
          disabled={health.isFetching}
          className="flex items-center gap-1.5 rounded-full border border-line px-3 py-1 text-sm hover:border-ink disabled:opacity-50"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${health.isFetching ? "animate-spin" : ""}`} /> Refresh
        </button>
      </div>

      <ul className="mt-4 grid gap-2 sm:grid-cols-2">
        {checks.map((c) => {
          const look = LOOK[c.state];
          const Icon = look.icon;
          return (
            <li key={c.name} className="flex items-start gap-2.5 rounded-xl border border-line px-3 py-2 text-sm">
              <Icon className={`mt-0.5 h-4 w-4 shrink-0 ${look.tone}`} aria-hidden />
              <span className="min-w-0 flex-1">
                <span className="font-semibold">{c.name}</span>{" "}
                <span className={`text-xs ${look.tone}`}>{look.label}</span>
                <span className="block break-words text-xs text-muted">{c.detail}</span>
              </span>
              {c.ms !== null && <span className="font-mono text-[11px] tabular-nums text-muted">{c.ms} ms</span>}
            </li>
          );
        })}
      </ul>

      {health.data && (
        <div className="mt-4 overflow-x-auto">
          <table className="w-full text-sm">
            <caption className="mb-1 text-left font-mono text-[11px] uppercase tracking-widest text-muted">
              Job queues · {health.data.workers_alive} worker{health.data.workers_alive === 1 ? "" : "s"} alive
            </caption>
            <thead className="text-left text-xs text-muted">
              <tr>
                <th className="py-1 font-normal">Queue</th>
                <th className="py-1 text-right font-normal">Waiting</th>
                <th className="py-1 text-right font-normal">Running</th>
                <th className="py-1 text-right font-normal">Stalled</th>
                <th className="py-1 text-right font-normal">Oldest wait</th>
              </tr>
            </thead>
            <tbody className="font-mono text-xs tabular-nums">
              {health.data.queues.map((q) => (
                <tr key={q.name} className="border-t border-line/60">
                  <td className="py-1.5 font-sans text-sm">{q.name}</td>
                  <td className="py-1.5 text-right">{q.waiting}</td>
                  <td className="py-1.5 text-right">{q.running}</td>
                  <td className={`py-1.5 text-right ${q.stalled ? "text-coral" : ""}`}>{q.stalled}</td>
                  <td className="py-1.5 text-right">{duration(q.oldest_wait_seconds)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <p className="mt-2 text-xs text-muted">
            Stalled: held by a worker that stopped, so it never finishes on its own. Circuit breakers live inside each
            worker and aren't shown.
          </p>
        </div>
      )}
      {health.isError && <p className="mt-3 text-sm text-coral">{health.error.message}</p>}
    </section>
  );
}
