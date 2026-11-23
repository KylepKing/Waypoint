import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, ChevronDown, Hammer, Search, X } from "lucide-react";
import { useEffect, useState } from "react";

import {
  getBuildEstimate,
  getBuildJob,
  getBuildJobs,
  getCatalogCountries,
  queueBuild,
  retryBuildCity,
  searchCatalog,
  type BuildJob,
  type BuildMode,
  type CatalogHit,
  type JobCity,
  type Projection,
} from "../api";
import { countryName } from "./countries";

const MAX_CITIES = 10;
// Countries always offered as filters, whatever the search shows.
const PINNED = ["US"];
// The stages backend/jobs/builds.py writes, in order.
const STAGES: Record<BuildMode, string[]> = {
  curated: ["entry", "download", "places", "aspects", "descriptions", "embeddings", "walking graph", "summary"],
  on_demand: ["build", "summary"],
};

/** Pick up to 10 cities from the world catalog and build them in parallel, then watch each one's
 * stages as they happen. Builds save straight to the database. */
export function BuildsSection() {
  return (
    <section className="rounded-[24px] border border-line bg-card p-5">
      <h3 className="font-display text-2xl">Build jobs</h3>
      <p className="text-sm text-muted">
        Pick up to {MAX_CITIES} cities. They build in parallel and save straight to the database.
      </p>
      <Picker />
      <Jobs />
    </section>
  );
}

function Picker() {
  const queryClient = useQueryClient();
  const [search, setSearch] = useState("");
  const [term, setTerm] = useState("");
  const [country, setCountry] = useState<string | null>(null);
  const [picked, setPicked] = useState<CatalogHit[]>([]);
  const [mode, setMode] = useState<BuildMode>("curated");
  const [llm, setLlm] = useState(false);

  useEffect(() => {
    const wait = setTimeout(() => setTerm(search.trim()), 250);
    return () => clearTimeout(wait);
  }, [search]);

  const hits = useQuery({ queryKey: ["catalog", term, country], queryFn: () => searchCatalog(term, country) });
  // Countries to toggle: the pinned ones, the one chosen, then the ones in this search's results.
  // Any other country is a search away (CountryFinder).
  const inResults = [...new Set((hits.data ?? []).map((h) => h.country))].sort(
    (a, b) => countryName(a).localeCompare(countryName(b)),
  );
  const countries = [...new Set([...PINNED, ...(country ? [country] : []), ...inResults])];
  const estimate = useQuery({
    queryKey: ["build-estimate", Math.max(picked.length, 1), llm],
    queryFn: () => getBuildEstimate(Math.max(picked.length, 1), llm),
  });
  const queue = useMutation({
    mutationFn: () =>
      queueBuild(
        picked.map((p) => p.geonames_id),
        mode,
        llm,
      ),
    onSuccess: () => {
      setPicked([]);
      void queryClient.invalidateQueries({ queryKey: ["build-jobs"] });
      void queryClient.invalidateQueries({ queryKey: ["catalog"] });
    },
  });

  const isPicked = (h: CatalogHit) => picked.some((p) => p.geonames_id === h.geonames_id);
  const toggle = (h: CatalogHit) =>
    setPicked((was) => (isPicked(h) ? was.filter((p) => p.geonames_id !== h.geonames_id) : [...was, h]));

  return (
    <div className="mt-4 grid gap-5 lg:grid-cols-[1.2fr_1fr]">
      <div>
        <label className="flex items-center gap-2 rounded-full border border-line bg-paper px-3 py-1.5">
          <Search className="h-4 w-4 text-muted" />
          <input
            id="portal-build-search"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search the world's cities"
            className="w-full bg-transparent text-sm focus:outline-none"
          />
        </label>
        {countries.length > 0 && (
          <div className="mt-3 flex flex-wrap items-center gap-1.5" aria-label="Country">
            <CountryFinder onPick={setCountry} />
            {countries.map((code) => (
              <button
                key={code}
                onClick={() => setCountry(country === code ? null : code)}
                aria-pressed={country === code}
                className={`rounded-full border px-2.5 py-1 text-xs transition ${
                  country === code ? "border-ink bg-ink text-card" : "border-line text-ink-2 hover:border-ink"
                }`}
              >
                {countryName(code)}
              </button>
            ))}
          </div>
        )}
        <ul className="mt-3 max-h-80 divide-y divide-line/60 overflow-y-auto rounded-2xl border border-line">
          {(hits.data ?? []).map((h) => {
            const on = isPicked(h);
            const full = !on && picked.length >= MAX_CITIES;
            return (
              <li key={h.geonames_id}>
                <button
                  onClick={() => toggle(h)}
                  disabled={h.loaded || full}
                  className="flex w-full items-center gap-3 px-3 py-2 text-left text-sm transition hover:bg-paper disabled:cursor-not-allowed disabled:opacity-50"
                >
                  <span
                    className={`grid h-4 w-4 shrink-0 place-items-center rounded border ${
                      on ? "border-ink bg-ink text-card" : "border-line"
                    }`}
                  >
                    {on && <Check className="h-3 w-3" />}
                  </span>
                  <span className="min-w-0 flex-1 truncate">
                    {h.name}
                    <span className="text-muted">
                      {h.region ? `, ${h.region}` : ""} · {countryName(h.country)}
                    </span>
                  </span>
                  {h.loaded ? (
                    <span className="text-xs text-muted">loaded</span>
                  ) : (
                    <span className="font-mono text-xs tabular-nums text-muted">
                      {h.population.toLocaleString()}
                    </span>
                  )}
                </button>
              </li>
            );
          })}
          {hits.data?.length === 0 && <li className="px-3 py-3 text-sm text-muted">No city matches.</li>}
          {hits.isError && <li className="px-3 py-3 text-sm text-coral">{hits.error.message}</li>}
        </ul>
      </div>

      <div className="space-y-4">
        <div>
          <p className="font-mono text-[10px] uppercase tracking-widest text-muted">
            Selected · {picked.length} of {MAX_CITIES}
          </p>
          <div className="mt-2 flex min-h-8 flex-wrap gap-1.5">
            {picked.length === 0 && <span className="text-sm text-muted">Pick cities from the list.</span>}
            {picked.map((p) => (
              <button
                key={p.geonames_id}
                onClick={() => toggle(p)}
                className="flex items-center gap-1 rounded-full bg-paper px-2.5 py-1 text-xs hover:bg-paper-2"
                aria-label={`Remove ${p.name}`}
              >
                {p.name} <X className="h-3 w-3" />
              </button>
            ))}
          </div>
        </div>

        <div className="grid grid-cols-2 gap-2" role="radiogroup" aria-label="Build mode">
          {(["curated", "on_demand"] as const).map((m) => (
            <ModeCard
              key={m}
              mode={m}
              chosen={mode === m}
              onChoose={() => setMode(m)}
              projection={estimate.data?.[m]}
              other={estimate.data?.[m === "curated" ? "on_demand" : "curated"]}
            />
          ))}
        </div>

        <label className={`flex items-center gap-2 text-sm ${mode === "curated" ? "" : "opacity-50"}`}>
          <input
            type="checkbox"
            checked={llm}
            disabled={mode !== "curated"}
            onChange={(e) => setLlm(e.target.checked)}
          />
          Rewrite descriptions with the model
        </label>
        {estimate.data && (
          <p className="text-xs text-muted">
            {estimate.data.concurrency} cities build at once; the rest wait their turn.
          </p>
        )}

        <button
          onClick={() => queue.mutate()}
          disabled={picked.length === 0 || queue.isPending}
          className="flex w-full items-center justify-center gap-2 rounded-full bg-ink px-4 py-2.5 text-sm font-semibold text-card transition hover:opacity-90 disabled:opacity-40"
        >
          <Hammer className="h-4 w-4" />
          {queue.isPending ? "Queueing…" : `Queue build${picked.length > 1 ? ` of ${picked.length} cities` : ""}`}
        </button>
        {queue.isError && (
          <p role="alert" className="rounded-xl bg-coral-soft px-3 py-2 text-sm text-coral">
            {queue.error.message}
          </p>
        )}
      </div>
    </div>
  );
}

/** A small search over every country in the catalog; picking one filters the city list to it. */
function CountryFinder({ onPick }: { onPick: (code: string) => void }) {
  const all = useQuery({ queryKey: ["catalog-countries"], queryFn: getCatalogCountries, staleTime: Infinity });
  const [text, setText] = useState("");
  const term = text.trim().toLowerCase();
  const matches = term
    ? (all.data ?? [])
        .filter((c) => countryName(c.country).toLowerCase().includes(term) || c.country.toLowerCase() === term)
        .slice(0, 8)
    : [];
  const pick = (code: string) => {
    onPick(code);
    setText("");
  };
  return (
    <div className="relative">
      <label className="flex items-center gap-1 rounded-full border border-line bg-paper px-2.5 py-1">
        <Search className="h-3 w-3 text-muted" />
        <input
          id="portal-country-search"
          value={text}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && matches[0]) pick(matches[0].country);
            if (e.key === "Escape") setText("");
          }}
          placeholder="Find a country"
          aria-label="Find a country"
          className="w-28 bg-transparent text-xs focus:outline-none"
        />
      </label>
      {term && (
        <ul className="absolute left-0 top-full z-10 mt-1 w-60 overflow-hidden rounded-xl border border-line bg-card shadow-lg">
          {matches.map((c) => (
            <li key={c.country}>
              <button
                onClick={() => pick(c.country)}
                className="flex w-full justify-between gap-2 px-3 py-1.5 text-left text-xs hover:bg-paper"
              >
                <span>{countryName(c.country)}</span>
                <span className="font-mono tabular-nums text-muted">{c.cities.toLocaleString()} cities</span>
              </button>
            </li>
          ))}
          {all.data && matches.length === 0 && <li className="px-3 py-1.5 text-xs text-muted">No country matches.</li>}
        </ul>
      )}
    </div>
  );
}

function ModeCard({
  mode,
  chosen,
  onChoose,
  projection: p,
  other,
}: {
  mode: BuildMode;
  chosen: boolean;
  onChoose: () => void;
  projection: Projection | undefined;
  other: Projection | undefined;
}) {
  const extra = p && other ? p.cost_usd[1] - other.cost_usd[1] : 0;
  return (
    <button
      role="radio"
      aria-checked={chosen}
      onClick={onChoose}
      className={`rounded-2xl border p-3 text-left transition ${
        chosen ? "border-ink bg-paper" : "border-line hover:border-ink-2"
      }`}
    >
      <p className="font-semibold">{mode === "curated" ? "Curated" : "On-demand"}</p>
      {p ? (
        <dl className="mt-1 space-y-0.5 text-xs">
          <Row label="Cost" value={range(p.cost_usd, (n) => `$${n.toFixed(2)}`)} />
          <Row label="Time" value={range(p.minutes, (n) => `${n} min`)} />
          <Row label="Disk" value={range(p.disk_gb, (n) => `${n} GB`)} />
          {extra > 0 && <p className="pt-1 text-[11px] text-[#8a5a12]">up to ${extra.toFixed(2)} more</p>}
          <ul className="pt-1 text-[11px] leading-snug text-muted">
            {p.notes.map((n) => (
              <li key={n}>{n}</li>
            ))}
          </ul>
        </dl>
      ) : (
        <p className="mt-1 text-xs text-muted">…</p>
      )}
    </button>
  );
}

function Row({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex justify-between gap-2">
      <dt className="text-muted">{label}</dt>
      <dd className="font-mono tabular-nums">{value}</dd>
    </div>
  );
}

function range([low, high]: [number, number], show: (n: number) => string): string {
  return low === high ? show(low) : `${show(low)}–${show(high)}`;
}

function active(job: BuildJob): boolean {
  return job.cities.some((c) => c.status === "queued" || c.status === "running");
}

function Jobs() {
  const jobs = useQuery({
    queryKey: ["build-jobs"],
    queryFn: getBuildJobs,
    refetchInterval: (q) => (q.state.data?.some(active) ? 3000 : false),
  });
  const [open, setOpen] = useState<string | null>(null);
  // When builds finish, the cities above (and the catalog's "loaded" marks) have changed.
  const queryClient = useQueryClient();
  const running = jobs.data?.some(active) ?? false;
  const [wasRunning, setWasRunning] = useState(false);
  useEffect(() => {
    if (wasRunning && !running) {
      for (const key of ["cities", "overview", "catalog"]) void queryClient.invalidateQueries({ queryKey: [key] });
    }
    setWasRunning(running);
  }, [running, wasRunning, queryClient]);
  if (!jobs.data?.length) return null;
  return (
    <div className="mt-6">
      <p className="font-mono text-[10px] uppercase tracking-widest text-muted">Recent jobs</p>
      <div className="mt-2 space-y-2">
        {jobs.data.map((job) => (
          <JobCard key={job.id} job={job} open={open === job.id} onToggle={() => setOpen(open === job.id ? null : job.id)} />
        ))}
      </div>
    </div>
  );
}

function JobCard({ job: listed, open, onToggle }: { job: BuildJob; open: boolean; onToggle: () => void }) {
  // Open: the job with every stage's detail, refreshed while it runs.
  const detail = useQuery({
    queryKey: ["build-job", listed.id],
    queryFn: () => getBuildJob(listed.id),
    enabled: open,
    refetchInterval: (q) => (q.state.data && active(q.state.data) ? 2000 : false),
  });
  const job = open && detail.data ? detail.data : listed;
  const done = job.cities.filter((c) => c.status === "done").length;
  const failed = job.cities.filter((c) => c.status === "failed").length;
  return (
    <div className="rounded-2xl border border-line">
      <button onClick={onToggle} aria-expanded={open} className="flex w-full items-center gap-3 px-3 py-2.5 text-left">
        <ChevronDown className={`h-4 w-4 shrink-0 text-muted transition ${open ? "" : "-rotate-90"}`} />
        <span className="min-w-0 flex-1">
          <span className="font-semibold">
            {job.cities.length} {job.cities.length === 1 ? "city" : "cities"},{" "}
            {job.mode === "curated" ? "curated" : "on-demand"}
            {job.llm_descriptions ? ", model descriptions" : ""}
          </span>
          <span className="block truncate text-xs text-muted">
            {new Date(job.created_at).toLocaleString()} · {job.cities.map((c) => c.name).join(", ")}
          </span>
        </span>
        <span className="font-mono text-xs tabular-nums text-muted">
          {done}/{job.cities.length} done{failed ? ` · ${failed} failed` : ""}
        </span>
      </button>
      <ul className="divide-y divide-line/60 border-t border-line">
        {job.cities.map((c) => (
          <CityProgress key={c.id} city={c} mode={job.mode} events={open ? job.events.filter((e) => e.job_city_id === c.id) : []} />
        ))}
      </ul>
    </div>
  );
}

function CityProgress({ city: c, mode, events }: { city: JobCity; mode: BuildMode; events: BuildJob["events"] }) {
  const stages = STAGES[mode];
  const reached = c.status === "done" ? stages.length : Math.max(0, stages.indexOf(c.stage ?? ""));
  const latest = new Map(events.map((e) => [e.stage, e.detail]));
  return (
    <li className="px-3 py-2.5 text-sm">
      <div className="flex items-center gap-3">
        <span className="min-w-0 flex-1 truncate">
          {c.name} <span className="text-muted">· {countryName(c.country)}</span>
        </span>
        <StatusPill status={c.status} stage={c.stage} />
      </div>
      <div className="mt-2 flex gap-1" aria-label={`${c.name}: stage ${reached} of ${stages.length}`}>
        {stages.map((s, i) => (
          <span
            key={s}
            title={s}
            className={`h-1.5 flex-1 rounded-full ${
              i < reached
                ? "bg-moss"
                : i === reached && c.status === "running"
                  ? "animate-pulse bg-sea"
                  : i === reached && c.status === "failed"
                    ? "bg-coral"
                    : "bg-paper-2"
            }`}
          />
        ))}
      </div>
      {c.status === "done" && c.summary.places !== undefined && (
        <p className="mt-1.5 text-xs text-muted">
          {c.slug} · {c.summary.places.toLocaleString()} places, {c.summary.with_hours?.toLocaleString()} with hours,{" "}
          {c.summary.with_wikivoyage?.toLocaleString()} from Wikivoyage ·{" "}
          {c.summary.walking_routes ? "walking routes" : "walking times estimated"}
        </p>
      )}
      {c.status === "failed" && c.error && (
        <pre className="mt-1.5 max-h-32 overflow-auto whitespace-pre-wrap rounded-lg bg-coral-soft px-2 py-1 font-mono text-[11px] text-coral">
          {c.error}
        </pre>
      )}
      {c.status === "failed" && <RetryButton city={c} />}
      {events.length > 0 && (
        <ol className="mt-2 space-y-0.5 font-mono text-[11px]">
          {stages
            .filter((s) => latest.has(s))
            .map((s) => (
              <li key={s} className="flex gap-2">
                <span className="w-24 shrink-0 text-muted">{s}</span>
                <span className="min-w-0 break-words text-ink-2">{latest.get(s)}</span>
              </li>
            ))}
        </ol>
      )}
    </li>
  );
}

/** Builds a failed city again, in the same job with its options. */
function RetryButton({ city }: { city: JobCity }) {
  const queryClient = useQueryClient();
  const retry = useMutation({
    mutationFn: () => retryBuildCity(city.id),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["build-jobs"] });
      void queryClient.invalidateQueries({ queryKey: ["build-job"] });
    },
  });
  return (
    <div className="mt-1.5 flex items-center gap-2">
      <button
        onClick={() => retry.mutate()}
        disabled={retry.isPending}
        className="rounded-full border border-line px-3 py-1 text-xs font-semibold hover:border-ink disabled:opacity-50"
      >
        {retry.isPending ? "Queuing…" : `Retry ${city.name}`}
      </button>
      {retry.isError && <span className="text-xs text-coral">{retry.error.message}</span>}
    </div>
  );
}

function StatusPill({ status, stage }: { status: JobCity["status"]; stage: string | null }) {
  const look = {
    queued: "bg-paper-2 text-ink-2",
    running: "bg-sea-soft text-sea",
    done: "bg-moss-soft text-moss",
    failed: "bg-coral-soft text-coral",
  }[status];
  const label = status === "running" && stage ? stage : status;
  return <span className={`shrink-0 rounded-full px-2 py-0.5 text-[11px] ${look}`}>{label}</span>;
}
