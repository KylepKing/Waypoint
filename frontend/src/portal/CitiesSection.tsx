import { useQuery } from "@tanstack/react-query";
import { Search } from "lucide-react";
import { useMemo, useState } from "react";

import { getCities, type CityStat } from "../api";
import { countryName } from "./countries";

/** Every city in the database, grouped by country, with its data quality. Search by name, and
 * toggle countries on and off. */
export function CitiesSection() {
  const cities = useQuery({ queryKey: ["cities"], queryFn: getCities });
  const [search, setSearch] = useState("");
  const [hidden, setHidden] = useState<Set<string>>(new Set());

  const all = cities.data ?? [];
  const countries = useMemo(() => [...new Set(all.map((c) => c.country))].sort(byName), [all]);
  const term = search.trim().toLowerCase();
  const shown = all.filter(
    (c) =>
      !hidden.has(c.country) &&
      (!term || c.name.toLowerCase().includes(term) || countryName(c.country).toLowerCase().includes(term)),
  );
  const groups = countries
    .map((code) => ({ code, cities: shown.filter((c) => c.country === code) }))
    .filter((g) => g.cities.length > 0);

  const toggle = (code: string) =>
    setHidden((was) => {
      const next = new Set(was);
      if (next.has(code)) next.delete(code);
      else next.add(code);
      return next;
    });

  return (
    <section className="rounded-[24px] border border-line bg-card p-5">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h3 className="font-display text-2xl">Cities by country</h3>
          <p className="text-sm text-muted">
            {all.length} cities · {all.filter((c) => c.kind === "curated").length} curated,{" "}
            {all.filter((c) => c.kind === "on_demand").length} on-demand
          </p>
        </div>
        <label className="flex w-full items-center gap-2 rounded-full border border-line bg-paper px-3 py-1.5 sm:w-64">
          <Search className="h-4 w-4 text-muted" />
          <input
            id="portal-city-search"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search cities or countries"
            className="w-full bg-transparent text-sm focus:outline-none"
          />
        </label>
      </div>

      {countries.length > 1 && (
        <div className="mt-4 flex flex-wrap gap-1.5" aria-label="Countries">
          {countries.map((code) => (
            <button
              key={code}
              onClick={() => toggle(code)}
              aria-pressed={!hidden.has(code)}
              className={`rounded-full border px-2.5 py-1 text-xs transition ${
                hidden.has(code) ? "border-dashed border-line text-muted" : "border-ink bg-ink text-card"
              }`}
            >
              {countryName(code)}
            </button>
          ))}
        </div>
      )}

      <div className="mt-4 overflow-x-auto">
        <table className="w-full min-w-[720px] text-sm">
          <thead>
            <tr className="text-left font-mono text-[10px] uppercase tracking-wider text-muted">
              <th className="py-2 pr-3 font-normal">City</th>
              <th className="py-2 pr-3 font-normal">Kind</th>
              <th className="py-2 pr-3 text-right font-normal">Places</th>
              <th className="py-2 pr-3 font-normal">Opening hours</th>
              <th className="py-2 pr-3 font-normal">Wikivoyage</th>
              <th className="py-2 pr-3 font-normal">Walking</th>
              <th className="py-2 pr-3 text-right font-normal">Trips</th>
              <th className="py-2 font-normal">Snapshot</th>
            </tr>
          </thead>
          {groups.map((g) => (
            <tbody key={g.code}>
              <tr>
                <th colSpan={8} className="border-t border-line pb-1 pt-3 text-left font-semibold">
                  {countryName(g.code)}
                </th>
              </tr>
              {g.cities.map((c) => (
                <CityRow key={c.slug} city={c} />
              ))}
            </tbody>
          ))}
        </table>
        {all.length > 0 && groups.length === 0 && <p className="py-4 text-sm text-muted">No city matches.</p>}
        {cities.isError && <p className="py-4 text-sm text-coral">{cities.error.message}</p>}
      </div>
    </section>
  );
}

function CityRow({ city: c }: { city: CityStat }) {
  return (
    <tr className="border-t border-line/60">
      <td className="py-2 pr-3">{c.name}</td>
      <td className="py-2 pr-3">
        <span
          className={`rounded-full px-2 py-0.5 text-[11px] ${
            c.kind === "curated" ? "bg-moss-soft text-moss" : "bg-sun-soft text-[#8a5a12]"
          }`}
        >
          {c.kind === "curated" ? "curated" : "on-demand"}
        </span>
      </td>
      <td className="py-2 pr-3 text-right font-mono tabular-nums">{c.places.toLocaleString()}</td>
      <td className="py-2 pr-3">
        <Share part={c.with_hours} whole={c.places} />
      </td>
      <td className="py-2 pr-3">
        <Share part={c.with_wikivoyage} whole={c.places} />
      </td>
      <td className="py-2 pr-3 text-xs">{c.walking_routes ? "routed" : "estimated"}</td>
      <td className="py-2 pr-3 text-right font-mono tabular-nums">{c.trips_planned}</td>
      <td className="py-2 font-mono text-xs text-muted">{c.snapshot_date}</td>
    </tr>
  );
}

/** A share as a small meter with its percentage beside it. */
function Share({ part, whole }: { part: number; whole: number }) {
  const pct = whole ? Math.round((part / whole) * 100) : 0;
  return (
    <span className="flex items-center gap-2" title={`${part} of ${whole}`}>
      <span className="h-1.5 w-16 overflow-hidden rounded-full bg-paper-2">
        <span className="block h-full rounded-full bg-sea" style={{ width: `${pct}%` }} />
      </span>
      <span className="font-mono text-xs tabular-nums">{pct}%</span>
    </span>
  );
}

function byName(a: string, b: string): number {
  return countryName(a).localeCompare(countryName(b));
}
