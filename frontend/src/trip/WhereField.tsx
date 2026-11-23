import { useMutation, useQuery } from "@tanstack/react-query";
import { Check, Minus, Plus, Sparkles, X } from "lucide-react";
import { useEffect, useState, type Dispatch, type SetStateAction } from "react";

import {
  getCountrySuggestions,
  getNotableCities,
  searchCountryCities,
  searchPlaces,
  type CityHit,
  type PlaceHit,
  type SuggestionView,
} from "../api";
import { Combobox, type Option } from "../components/Combobox";
import { duration, MODE_LABEL, plural, splitNights } from "./format";

export const MAX_CITIES = 5; // POST /trips refuses more

export interface CityEntry {
  city: CityHit;
  on: boolean; // ticked: part of the trip
  origin: "notable" | "added" | "suggested";
  nights: number | null; // set by the traveler; null shares the nights left evenly
  suggestion?: SuggestionView;
}

/** Nights for the ticked cities, in order. When Waypoint picks more while planning, at least a
 * night per city it must pick is kept back for them. */
export function cityNights(where: Where, totalNights: number, more: SuggestMore): number[] {
  const reserve = more.planner ? more.min : 0;
  return splitNights(
    Math.max(0, totalNights - reserve),
    where.entries.filter((e) => e.on).map((e) => e.nights),
  );
}

export interface Where {
  country: { code: string; name: string } | null;
  entries: CityEntry[];
}

export interface SuggestMore {
  min: number;
  max: number;
  planner: boolean; // let Waypoint pick more cities while planning (card.suggest_more)
}

interface Props {
  where: Where;
  setWhere: Dispatch<SetStateAction<Where>>;
  totalNights: number;
  interests: string[];
  suggestMore: SuggestMore;
  setSuggestMore: Dispatch<SetStateAction<SuggestMore>>;
  labelId: string;
}

/** The Where row of the trip card: one field for a country or a city, then the country's
 * notable cities as tags, a search for any other city in it, suggested cities, and the nights
 * in each ticked city. */
export function WhereField({ where, setWhere, totalNights, interests, suggestMore, setSuggestMore, labelId }: Props) {
  const code = where.country?.code ?? null;
  const notable = useQuery({
    queryKey: ["notable", code],
    queryFn: () => getNotableCities(code ?? ""),
    enabled: code !== null,
    staleTime: 5 * 60_000,
  });

  // The notable five lead the tags, unticked, unless the city picked in the field is one of them.
  useEffect(() => {
    const data = notable.data;
    if (!data) return;
    setWhere((w) => {
      if (w.country?.code !== data.country) return w;
      const have = new Map(w.entries.map((e) => [e.city.geonames_id, e]));
      const head = data.notable.map((city): CityEntry => {
        const known = have.get(city.geonames_id);
        return known ? { ...known, origin: "notable" } : { city, on: false, origin: "notable", nights: null };
      });
      const ids = new Set(head.map((e) => e.city.geonames_id));
      return { ...w, entries: [...head, ...w.entries.filter((e) => !ids.has(e.city.geonames_id))] };
    });
  }, [notable.data, where.country, setWhere]);

  if (!where.country) {
    return (
      <Combobox<PlaceHit>
        id="trip-where"
        label="Where: a country or a city"
        placeholder="Search a country or city"
        queryKey={["places"]}
        search={async (q) => (await searchPlaces(q)).map(placeOption)}
        emptyText="No country or city by that name"
        invalidText={(t) => `"${t}" isn't a country or city we know. Pick one from the list.`}
        onPick={(hit) => {
          if (hit.kind === "country") setWhere({ country: { code: hit.code, name: hit.name }, entries: [] });
          else
            setWhere({
              country: { code: hit.country, name: hit.country_name },
              entries: [{ city: hit, on: true, origin: "added", nights: null }],
            });
        }}
      />
    );
  }

  const country = where.country;
  const ticked = where.entries.filter((e) => e.on);
  const full = ticked.length >= MAX_CITIES;
  const toggle = (id: number) =>
    setWhere((w) => ({
      ...w,
      entries: w.entries.map((e) => (e.city.geonames_id === id ? { ...e, on: !e.on, nights: null } : e)),
    }));
  const main = where.entries.filter((e) => e.origin !== "suggested");
  const suggested = where.entries.filter((e) => e.origin === "suggested");

  return (
    <div className="min-w-0">
      <div className="flex flex-wrap items-center gap-2">
        <span className="inline-flex items-center gap-2 rounded-full bg-ink py-1.5 pl-3.5 pr-1.5 text-sm font-semibold text-card">
          {country.name}
          <button
            type="button"
            aria-label={`Change country (${country.name})`}
            onClick={() => {
              setWhere({ country: null, entries: [] });
              requestAnimationFrame(() => document.getElementById("trip-where")?.focus());
            }}
            className="grid h-5 w-5 place-items-center rounded-full bg-white/15 hover:bg-white/30 focus:outline-none focus-visible:ring-2 focus-visible:ring-coral"
          >
            <X className="h-3 w-3" aria-hidden="true" />
          </button>
        </span>
      </div>
      <p className="mb-1.5 mt-2.5 text-[12.5px] text-muted">
        {notable.isPending
          ? `Finding ${country.name}'s best-known cities…`
          : notable.isError
            ? "Couldn't load the best-known cities; + finds any city."
            : "Tap the cities you want; + finds any other."}
      </p>
      <div role="group" aria-labelledby={labelId} className="flex flex-wrap items-center gap-1.5">
        {main.map((e) => (
          <CityTag key={e.city.geonames_id} entry={e} disabled={full && !e.on} onToggle={toggle} />
        ))}
        <AddCity
          country={country}
          exclude={new Set(where.entries.map((e) => e.city.geonames_id))}
          disabled={full}
          onAdd={(city) =>
            setWhere((w) => ({ ...w, entries: [...w.entries, { city, on: true, origin: "added", nights: null }] }))
          }
        />
      </div>
      {full && <p className="mt-1.5 text-[12.5px] text-muted">{MAX_CITIES} cities is the most one trip can hold.</p>}

      {suggested.length > 0 && (
        <ul aria-label="Suggested cities" className="mt-3 space-y-2">
          {suggested.map((e) => (
            <li key={e.city.geonames_id} className="flex flex-wrap items-start gap-x-2.5 gap-y-1">
              <CityTag entry={e} disabled={full && !e.on} onToggle={toggle} />
              {e.suggestion && <SuggestionDetail s={e.suggestion} />}
            </li>
          ))}
        </ul>
      )}

      <SuggestControl
        country={country.code}
        where={where}
        setWhere={setWhere}
        totalNights={totalNights}
        interests={interests}
        suggestMore={suggestMore}
        setSuggestMore={setSuggestMore}
      />

      {ticked.length > 0 && (
        <NightsSplit
          ticked={ticked}
          nights={cityNights(where, totalNights, suggestMore)}
          totalNights={totalNights}
          setWhere={setWhere}
          planner={suggestMore.planner}
        />
      )}
    </div>
  );
}

function placeOption(hit: PlaceHit): Option<PlaceHit> {
  return hit.kind === "country"
    ? { key: `country-${hit.code}`, label: hit.name, note: "country", value: hit }
    : {
        key: `city-${hit.geonames_id}`,
        label: hit.name,
        note: `city · ${hit.region ? `${hit.region}, ` : ""}${hit.country_name}`,
        value: hit,
      };
}

function CityTag({ entry, disabled, onToggle }: { entry: CityEntry; disabled: boolean; onToggle: (id: number) => void }) {
  return (
    <button
      type="button"
      aria-pressed={entry.on}
      aria-disabled={disabled || undefined}
      title={disabled ? `Untick a city first: a trip holds up to ${MAX_CITIES}` : undefined}
      onClick={() => !disabled && onToggle(entry.city.geonames_id)}
      className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-[13px] transition focus:outline-none focus-visible:ring-2 focus-visible:ring-sea focus-visible:ring-offset-2 ${
        entry.on ? "border-ink bg-ink text-card" : "border-line bg-card text-ink-2 hover:border-ink-2"
      } ${disabled ? "cursor-not-allowed opacity-50" : ""}`}
    >
      {entry.on ? <Check className="h-3.5 w-3.5" aria-hidden="true" /> : <Plus className="h-3.5 w-3.5" aria-hidden="true" />}
      {entry.city.name}
      {entry.origin !== "notable" && (
        <span className="font-mono text-[9.5px] uppercase tracking-wider opacity-75">{entry.origin}</span>
      )}
    </button>
  );
}

function SuggestionDetail({ s }: { s: SuggestionView }) {
  const travel = s.day_trip_from
    ? `day trip from ${s.day_trip_from}`
    : s.travel
      ? `${MODE_LABEL[s.travel.mode].toLowerCase()} ${duration(s.travel.minutes)} from ${s.travel.from_name}`
      : null;
  return (
    <p className="min-w-0 flex-1 basis-56 pt-1 text-[12.5px] leading-snug text-ink-2">
      <span className="font-medium">{plural(s.nights, "night")}</span>
      {travel && <> · {travel}</>}
      {s.travel?.price && <> · about {s.travel.price.text} (estimated)</>}
      {s.reasons && <span className="block text-muted">{s.reasons}</span>}
      {s.matched.length > 0 && <span className="block text-sea">Matches: {s.matched.join(", ")}</span>}
    </p>
  );
}

function AddCity({
  country,
  exclude,
  disabled,
  onAdd,
}: {
  country: { code: string; name: string };
  exclude: Set<number>;
  disabled: boolean;
  onAdd: (city: CityHit) => void;
}) {
  const [open, setOpen] = useState(false);
  const close = () => {
    setOpen(false);
    requestAnimationFrame(() => document.getElementById("trip-add-city")?.focus());
  };
  if (!open) {
    return (
      <button
        id="trip-add-city"
        type="button"
        disabled={disabled}
        onClick={() => setOpen(true)}
        className="inline-flex items-center gap-1 rounded-full border border-dashed border-line px-3 py-1 text-[13px] text-muted hover:border-ink-2 hover:text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-sea focus-visible:ring-offset-2 disabled:cursor-not-allowed disabled:opacity-50"
      >
        <Plus className="h-3.5 w-3.5" aria-hidden="true" /> Add a city
      </button>
    );
  }
  return (
    <Combobox<CityHit>
      id="trip-add-search"
      label={`Add a city in ${country.name}`}
      placeholder={`Search cities in ${country.name}`}
      className="w-full max-w-[280px]"
      autoFocus
      queryKey={["country-cities", country.code, [...exclude].join(",")]}
      search={async (q) =>
        (await searchCountryCities(country.code, q))
          .filter((c) => !exclude.has(c.geonames_id))
          .map((c) => ({ key: String(c.geonames_id), label: c.name, note: c.region ?? country.name, value: c }))
      }
      emptyText={`No other city in ${country.name} by that name`}
      invalidText={(t) => `"${t}" isn't a city in ${country.name} we know. Pick one from the list.`}
      onEscape={close}
      onPick={(city) => {
        onAdd(city);
        close();
      }}
    />
  );
}

function SuggestControl({
  country,
  where,
  setWhere,
  totalNights,
  interests,
  suggestMore,
  setSuggestMore,
}: {
  country: string;
  where: Where;
  setWhere: Dispatch<SetStateAction<Where>>;
  totalNights: number;
  interests: string[];
  suggestMore: SuggestMore;
  setSuggestMore: Dispatch<SetStateAction<SuggestMore>>;
}) {
  const ticked = where.entries.filter((e) => e.on);
  // Nights the traveler hasn't pinned to a city are open to suggestions.
  const open = totalNights - ticked.reduce((n, e) => n + (e.nights ?? 0), 0);
  const suggest = useMutation({
    mutationFn: () =>
      getCountrySuggestions(country, {
        fixed: ticked.map((e) => e.city.geonames_id),
        interests,
        nights: open,
        min: suggestMore.min,
        max: suggestMore.max,
      }),
    onSuccess: (result) =>
      setWhere((w) => {
        // Earlier suggestions nobody ticked make way for the new ones.
        const kept = w.entries.filter((e) => e.origin !== "suggested" || e.on);
        const have = new Set(kept.map((e) => e.city.geonames_id));
        const fresh = result.cities
          .filter((s) => !have.has(s.geonames_id))
          .map(
            (s): CityEntry => ({
              city: {
                geonames_id: s.geonames_id,
                name: s.name,
                region: s.region,
                country,
                country_name: w.country?.name ?? country,
                population: 0,
              },
              on: false,
              origin: "suggested",
              nights: null,
              suggestion: s,
            }),
          );
        return { ...w, entries: [...kept, ...fresh] };
      }),
  });
  const range = [1, 2, 3, 4];
  const select =
    "rounded-lg border border-line bg-paper px-1.5 py-0.5 text-[12.5px] focus:outline-none focus-visible:ring-2 focus-visible:ring-sea";
  return (
    <div className="mt-3 rounded-xl border border-dashed border-line px-3 py-2.5 text-[12.5px]">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-muted">Not sure which others?</span>
        <span className="inline-flex items-center gap-1">
          <label htmlFor="suggest-min">Suggest</label>
          <select
            id="suggest-min"
            value={suggestMore.min}
            className={select}
            onChange={(e) => {
              const min = Number(e.target.value);
              setSuggestMore((s) => ({ ...s, min, max: Math.max(s.max, min) }));
            }}
          >
            {range.map((n) => (
              <option key={n}>{n}</option>
            ))}
          </select>
          <label htmlFor="suggest-max">to</label>
          <select
            id="suggest-max"
            value={suggestMore.max}
            className={select}
            onChange={(e) => {
              const max = Number(e.target.value);
              setSuggestMore((s) => ({ ...s, max, min: Math.min(s.min, max) }));
            }}
          >
            {range.map((n) => (
              <option key={n}>{n}</option>
            ))}
          </select>
          <span>more</span>
        </span>
        <button
          type="button"
          disabled={open < 1 || suggest.isPending}
          onClick={() => suggest.mutate()}
          className="inline-flex items-center gap-1 rounded-full bg-sea px-3 py-1 font-medium text-white hover:bg-[#155a69] focus:outline-none focus-visible:ring-2 focus-visible:ring-ink focus-visible:ring-offset-2 disabled:opacity-40"
        >
          <Sparkles className="h-3.5 w-3.5" aria-hidden="true" />
          {suggest.isPending ? "Suggesting…" : "Suggest"}
        </button>
        <button
          type="button"
          aria-pressed={suggestMore.planner}
          onClick={() => setSuggestMore((s) => ({ ...s, planner: !s.planner }))}
          className={`inline-flex items-center gap-1 rounded-full border px-3 py-1 focus:outline-none focus-visible:ring-2 focus-visible:ring-sea focus-visible:ring-offset-2 ${
            suggestMore.planner ? "border-ink bg-ink text-card" : "border-line bg-card text-ink-2 hover:border-ink-2"
          }`}
        >
          {suggestMore.planner ? <Check className="h-3.5 w-3.5" aria-hidden="true" /> : null}
          Let Waypoint pick while planning
        </button>
      </div>
      <p aria-live="polite" className="mt-1 text-muted">
        {suggest.isError
          ? `Suggestions are unavailable right now (${suggest.error.message}).`
          : suggest.isSuccess && suggest.data.cities.length === 0
            ? "No more cities to suggest for this trip."
            : open < 1
              ? "Every night is set to a city: free some up to get suggestions."
              : suggestMore.planner
                ? `Waypoint will suggest ${suggestMore.min}–${suggestMore.max} more cities for you to choose from while planning.`
                : null}
      </p>
    </div>
  );
}

function NightsSplit({
  ticked,
  nights,
  totalNights,
  setWhere,
  planner,
}: {
  ticked: CityEntry[];
  nights: number[];
  totalNights: number;
  setWhere: Dispatch<SetStateAction<Where>>;
  planner: boolean;
}) {
  const set = (id: number, n: number) =>
    setWhere((w) => ({ ...w, entries: w.entries.map((e) => (e.city.geonames_id === id ? { ...e, nights: n } : e)) }));
  const manual = ticked.some((e) => e.nights !== null);
  const stepper =
    "grid h-6 w-6 place-items-center rounded-full border border-line bg-card hover:border-ink-2 focus:outline-none focus-visible:ring-2 focus-visible:ring-sea disabled:opacity-40";
  return (
    <div className="mt-3">
      <p className="text-[12.5px] text-muted">
        {plural(totalNights, "night")}
        {planner ? ", some left for Waypoint's picks" : ""}:
        {manual && (
          <button
            type="button"
            onClick={() => setWhere((w) => ({ ...w, entries: w.entries.map((e) => ({ ...e, nights: null })) }))}
            className="ml-2 underline hover:text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-sea"
          >
            split evenly
          </button>
        )}
      </p>
      <ul className="mt-1.5 flex flex-wrap gap-x-4 gap-y-1.5">
        {ticked.map((e, i) => (
          <li key={e.city.geonames_id} className="flex items-center gap-1.5 text-[13px]">
            <span className="font-semibold">{e.city.name}</span>
            <span className="inline-flex items-center gap-1 rounded-full border border-line bg-paper p-0.5">
              <button
                type="button"
                aria-label={`One night fewer in ${e.city.name}`}
                disabled={nights[i] <= 1}
                onClick={() => set(e.city.geonames_id, nights[i] - 1)}
                className={stepper}
              >
                <Minus className="h-3 w-3" aria-hidden="true" />
              </button>
              <span aria-live="polite" className={`w-5 text-center tabular-nums ${nights[i] < 1 ? "text-[#b8441b]" : ""}`}>
                {nights[i]}
              </span>
              <button
                type="button"
                aria-label={`One night more in ${e.city.name}`}
                disabled={nights[i] >= totalNights}
                onClick={() => set(e.city.geonames_id, nights[i] + 1)}
                className={stepper}
              >
                <Plus className="h-3 w-3" aria-hidden="true" />
              </button>
            </span>
            {e.nights === null && <span className="text-[11px] text-muted">auto</span>}
          </li>
        ))}
      </ul>
    </div>
  );
}
