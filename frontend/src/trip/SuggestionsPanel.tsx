import { useMutation } from "@tanstack/react-query";
import { Check, ExternalLink, MapPinned, Minus, Plus, Sparkles } from "lucide-react";
import { useState } from "react";

import { answerTrip, searchCountryCities, type CityHit, type SuggestionView, type TripView } from "../api";
import { Combobox } from "../components/Combobox";
import { duration, MODE_LABEL, plural, splitNights } from "./format";
import { MODE_ICON } from "./TransferCard";

interface Choice {
  geonames_id: number;
  name: string;
  region: string | null;
  nights: number | null; // set by the traveler; null shares the open nights evenly
  suggestion?: SuggestionView;
}

interface Props {
  trip: TripView | undefined;
  loading: boolean;
  onAnswered: () => void;
  onEdit: () => void;
}

/** The trip stopped to ask which cities fill its open nights: suggestion cards to tap, a search
 * for any other city in the country, or "let Waypoint choose". The same trip carries on with the
 * choices. */
export function SuggestionsPanel({ trip, loading, onAnswered, onEdit }: Props) {
  const view = trip?.suggestions ?? null;
  const country = view?.country ?? trip?.card?.country ?? null;
  const [chosen, setChosen] = useState<Choice[]>([]);
  const [extra, setExtra] = useState<Choice[]>([]); // cities found with the search
  const send = useMutation({
    mutationFn: ({ choices, answer }: { choices: { geonames_id: number; nights: number }[]; answer: string }) =>
      answerTrip(trip?.id ?? "", answer, choices),
    onSuccess: onAnswered,
  });

  if (loading || !trip) {
    return <div className="rounded-[22px] border border-sun bg-sun-soft p-4 text-sm text-muted">Loading the suggestions…</div>;
  }
  const nightsLeft = view?.nights_left ?? 0;
  const min = view?.min ?? 1;
  const max = view?.max ?? 1;
  const nights = splitNights(nightsLeft, chosen.map((c) => c.nights));
  const total = nights.reduce((n, x) => n + x, 0);
  const isChosen = (id: number) => chosen.some((c) => c.geonames_id === id);
  const toggle = (c: Choice) =>
    setChosen((all) =>
      all.some((x) => x.geonames_id === c.geonames_id)
        ? all.filter((x) => x.geonames_id !== c.geonames_id)
        : [...all, { ...c, nights: null }],
    );
  const setNights = (id: number, n: number) =>
    setChosen((all) => all.map((c) => (c.geonames_id === id ? { ...c, nights: n } : c)));

  let problem: string | null = null;
  if (chosen.length === 0) problem = `Pick ${min === max ? min : `${min} to ${max}`} ${max === 1 ? "city" : "cities"}`;
  else if (chosen.length > max) problem = `At most ${max} here: untick one`;
  else if (nights.some((n) => n < 1)) problem = `${plural(nightsLeft, "night")} isn't enough for every city`;
  else if (total !== nightsLeft) problem = `${total} of ${plural(nightsLeft, "night")} placed`;

  const cards: Choice[] = [
    ...(view?.cities ?? []).map((s) => ({ geonames_id: s.geonames_id, name: s.name, region: s.region, nights: null, suggestion: s })),
    ...extra,
  ];
  const auto = () => {
    const top = (view?.cities ?? []).slice(0, Math.max(1, min));
    const split = splitNights(nightsLeft, top.map(() => null));
    send.mutate({
      answer: "Let Waypoint choose",
      choices: top.map((s, i) => ({ geonames_id: s.geonames_id, nights: split[i] })),
    });
  };

  return (
    <div className="rounded-[22px] border border-sun bg-sun-soft p-4">
      <p className="flex items-start gap-2 text-sm font-medium text-ink">
        <MapPinned className="mt-0.5 h-4 w-4 shrink-0 text-[#8a5a12]" aria-hidden="true" />
        {nightsLeft > 0
          ? `${plural(nightsLeft, "night")} left: choose ${min === max ? min : `${min}–${max}`} more ${max === 1 ? "city" : "cities"}.`
          : "Choose the cities for the rest of the trip."}
      </p>
      {trip.question && <p className="mt-1 pl-6 text-sm text-ink-2">{trip.question}</p>}

      {cards.length > 0 ? (
        <ul aria-label="Suggested cities" className="mt-3 grid gap-2 sm:grid-cols-2">
          {cards.map((c) => {
            const on = isChosen(c.geonames_id);
            const i = chosen.findIndex((x) => x.geonames_id === c.geonames_id);
            return (
              <li key={c.geonames_id} className={`flex flex-col rounded-2xl border-2 bg-card ${on ? "border-ink" : "border-line"}`}>
                <button
                  type="button"
                  aria-pressed={on}
                  onClick={() => toggle(c)}
                  className="flex-1 rounded-t-[14px] p-3 text-left focus:outline-none focus-visible:ring-2 focus-visible:ring-sea"
                >
                  <span className="flex items-start justify-between gap-2">
                    <span>
                      <span className="block font-semibold leading-tight">{c.name}</span>
                      {c.region && <span className="block text-xs text-muted">{c.region}</span>}
                    </span>
                    <span
                      className={`inline-flex shrink-0 items-center gap-1 rounded-full px-2 py-0.5 text-[11px] ${
                        on ? "bg-ink text-card" : "border border-line text-muted"
                      }`}
                    >
                      {on ? <Check className="h-3 w-3" aria-hidden="true" /> : <Plus className="h-3 w-3" aria-hidden="true" />}
                      {on ? "Chosen" : "Choose"}
                    </span>
                  </span>
                  {c.suggestion ? <Facts s={c.suggestion} /> : <span className="mt-1 block text-xs text-muted">Your pick</span>}
                </button>
                <div className="flex flex-wrap items-center justify-between gap-2 border-t border-dashed border-line px-3 py-1.5 text-xs">
                  {on ? (
                    <span className="inline-flex items-center gap-1">
                      <button
                        type="button"
                        aria-label={`One night fewer in ${c.name}`}
                        disabled={nights[i] <= 1}
                        onClick={() => setNights(c.geonames_id, nights[i] - 1)}
                        className={step}
                      >
                        <Minus className="h-3 w-3" aria-hidden="true" />
                      </button>
                      <span aria-live="polite" className="min-w-[5ch] text-center tabular-nums">
                        {plural(nights[i], "night")}
                      </span>
                      <button
                        type="button"
                        aria-label={`One night more in ${c.name}`}
                        disabled={nights[i] >= nightsLeft}
                        onClick={() => setNights(c.geonames_id, nights[i] + 1)}
                        className={step}
                      >
                        <Plus className="h-3 w-3" aria-hidden="true" />
                      </button>
                    </span>
                  ) : (
                    <span className="text-muted">
                      {c.suggestion ? `${plural(c.suggestion.nights, "night")} suggested` : ""}
                    </span>
                  )}
                  {c.suggestion?.sources[0] && (
                    <a
                      href={c.suggestion.sources[0]}
                      target="_blank"
                      rel="noreferrer"
                      className="inline-flex items-center gap-0.5 text-sea hover:underline"
                    >
                      source <ExternalLink className="h-3 w-3" aria-hidden="true" />
                    </a>
                  )}
                </div>
              </li>
            );
          })}
        </ul>
      ) : (
        <p className="mt-3 text-sm text-ink-2">No suggestions this time: search for a city below.</p>
      )}

      {country && (
        <div className="mt-3">
          <Combobox<CityHit>
            id="suggest-search"
            label="Search another city in the country"
            placeholder="Or search another city"
            className="max-w-sm"
            queryKey={["country-cities", country, "answer"]}
            search={async (q) =>
              (await searchCountryCities(country, q))
                .filter((c) => !cards.some((x) => x.geonames_id === c.geonames_id))
                .map((c) => ({ key: String(c.geonames_id), label: c.name, note: c.region ?? c.country_name, value: c }))
            }
            emptyText="No other city by that name"
            invalidText={(t) => `"${t}" isn't a city in this country we know. Pick one from the list.`}
            onPick={(city) => {
              const c: Choice = { geonames_id: city.geonames_id, name: city.name, region: city.region, nights: null };
              setExtra((all) => [...all, c]);
              setChosen((all) => [...all, c]);
            }}
          />
        </div>
      )}

      <div className="mt-3 flex flex-wrap items-center gap-2">
        <button
          type="button"
          disabled={problem !== null || send.isPending || !trip.id}
          onClick={() =>
            send.mutate({
              answer: "",
              choices: chosen.map((c, i) => ({ geonames_id: c.geonames_id, nights: nights[i] })),
            })
          }
          className="rounded-full bg-ink px-4 py-2 text-sm font-medium text-card hover:bg-ink-2 focus:outline-none focus-visible:ring-2 focus-visible:ring-sea focus-visible:ring-offset-2 disabled:opacity-40"
        >
          {send.isPending ? "Sending…" : "Plan with these"}
        </button>
        <button
          type="button"
          disabled={send.isPending || (view?.cities.length ?? 0) === 0}
          onClick={auto}
          className="inline-flex items-center gap-1 rounded-full border border-ink/30 bg-card px-4 py-2 text-sm text-ink hover:border-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-sea focus-visible:ring-offset-2 disabled:opacity-40"
        >
          <Sparkles className="h-3.5 w-3.5" aria-hidden="true" /> Let Waypoint choose
        </button>
        <span role="status" className="text-xs text-ink-2">
          {problem ?? `${chosen.map((c, i) => `${c.name} ${nights[i]}`).join(" · ")}`}
        </span>
      </div>
      {send.isError && (
        <p role="alert" className="mt-2 text-sm text-coral">
          {send.error.message}
        </p>
      )}
      <button type="button" onClick={onEdit} className="mt-2 text-xs text-muted underline hover:text-ink">
        Rewrite the whole request instead
      </button>
    </div>
  );
}

const step =
  "grid h-6 w-6 place-items-center rounded-full border border-line bg-paper hover:border-ink-2 focus:outline-none focus-visible:ring-2 focus-visible:ring-sea disabled:opacity-40";

/** Why a suggestion fits, and the trip there from the nearest chosen city. */
function Facts({ s }: { s: SuggestionView }) {
  const Icon = s.travel ? MODE_ICON[s.travel.mode] : null;
  return (
    <span className="mt-1.5 block space-y-1 text-xs leading-snug text-ink-2">
      {s.reasons && <span className="block">{s.reasons}</span>}
      {(s.day_trip_from || s.travel) && (
        <span className="flex items-center gap-1 text-muted">
          {Icon && <Icon className="h-3.5 w-3.5 shrink-0 text-sea" aria-hidden="true" />}
          {s.day_trip_from
            ? `Day trip from ${s.day_trip_from}`
            : s.travel &&
              `${MODE_LABEL[s.travel.mode]} about ${duration(s.travel.minutes)} from ${s.travel.from_name}${
                s.travel.price ? `, about ${s.travel.price.text}` : ""
              } (estimated)`}
        </span>
      )}
      {(s.matched.length > 0 || s.loaded) && (
        <span className="flex flex-wrap gap-1">
          {s.matched.map((m) => (
            <span key={m} className="rounded-md bg-sea-soft px-1.5 py-0.5 text-[11px] text-sea">
              {m}
            </span>
          ))}
          {s.loaded && (
            <span className="rounded-md bg-moss-soft px-1.5 py-0.5 text-[11px] text-moss">mapped already: plans fastest</span>
          )}
        </span>
      )}
    </span>
  );
}
