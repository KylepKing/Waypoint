import { useQuery } from "@tanstack/react-query";
import { ExternalLink } from "lucide-react";

import { evalReportUrl, getEvalRuns } from "./opsApi";

const pct = (n: number | null) => (n === null ? "–" : `${Math.round(n * 100)}%`);

/** Evaluation runs found in eval/results, newest first, each arm's headline numbers and its report. */
export function EvalsSection() {
  const runs = useQuery({ queryKey: ["eval-runs"], queryFn: getEvalRuns });

  return (
    <section className="rounded-[24px] border border-line bg-card p-5">
      <h3 className="font-display text-2xl">Evaluation runs</h3>
      <p className="text-sm text-muted">From eval/results. Each run's report opens in a new tab.</p>
      {runs.data?.length === 0 && (
        <p className="mt-4 rounded-xl border border-dashed border-line p-4 text-sm text-muted">
          No runs yet. <code className="font-mono text-xs">python -m eval.run_eval</code> writes one to eval/results.
        </p>
      )}
      <ul className="mt-4 space-y-3">
        {runs.data?.map((r) => (
          <li key={r.name} className="rounded-2xl border border-line p-3">
            <div className="flex flex-wrap items-center gap-3">
              <span className="min-w-0 flex-1">
                <span className="font-semibold">{r.name}</span>
                <span className="block text-xs text-muted">{new Date(r.finished_at).toLocaleString()}</span>
              </span>
              {r.has_report ? (
                <a
                  href={evalReportUrl(r.name)}
                  target="_blank"
                  rel="noreferrer"
                  className="flex items-center gap-1 rounded-full border border-line px-3 py-1 text-xs font-semibold hover:border-ink"
                >
                  Report <ExternalLink className="h-3 w-3" />
                </a>
              ) : (
                <span className="text-xs text-muted">no report</span>
              )}
            </div>
            <div className="mt-2 overflow-x-auto">
              <table className="w-full text-xs">
                <thead className="text-left text-muted">
                  <tr>
                    <th className="font-normal">Arm</th>
                    <th className="text-right font-normal">Cases</th>
                    <th className="text-right font-normal">Pass rate</th>
                    <th className="text-right font-normal">Fallbacks</th>
                    <th className="text-right font-normal">Median time</th>
                    <th className="text-right font-normal">Cost</th>
                  </tr>
                </thead>
                <tbody className="font-mono tabular-nums">
                  {r.arms.map((a) => (
                    <tr key={a.arm} className="border-t border-line/60">
                      <td className="py-1 font-sans">{a.arm}</td>
                      <td className="py-1 text-right">{a.cases}</td>
                      <td className="py-1 text-right">{pct(a.pass_rate)}</td>
                      <td className="py-1 text-right">{pct(a.fallback_rate)}</td>
                      <td className="py-1 text-right">
                        {a.latency_p50_seconds === null ? "–" : `${a.latency_p50_seconds.toFixed(0)} s`}
                      </td>
                      <td className="py-1 text-right">
                        {a.total_cost_usd === null ? "–" : `$${a.total_cost_usd.toFixed(2)}`}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </li>
        ))}
      </ul>
      {runs.isError && <p className="mt-3 text-sm text-coral">{runs.error.message}</p>}
    </section>
  );
}
