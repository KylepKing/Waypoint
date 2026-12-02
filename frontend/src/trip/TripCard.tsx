import { useMutation } from "@tanstack/react-query";
import { ArrowRight, Check, CircleAlert, Minus, Plus } from "lucide-react";
import { useRef, useState, type ReactNode } from "react";

import { createTrip, type TripAccepted, type TripCard as Card } from "../api";
import { addDays, localIso, plural, shortDate } from "./format";
import { PlanningDepth, usePlanningDepth } from "./PlanningDepth";
import { cityNights, MAX_CITIES, WhereField, type SuggestMore, type Where } from "./WhereField";

const MAX_NIGHTS = 21;
const MAX_TRAVELERS = 20;
const MAX_NOTES = 1000;
type Pace = "relaxed" | "balanced" | "packed";
const PACES: { value: Pace; label: string; stops: number }[] = [
  { value: "relaxed", label: "Relaxed", stops: 5 },
  { value: "balanced", label: "Balanced", stops: 8 },
  { value: "packed", label: "Packed", stops: 11 },
];
const PRESET_INTERESTS = [
  "Food",
  "Museums",
  "Old towns",
  "Nature",
  "Nightlife",
  "Art",
  "History",
  "Live music",
  "Shopping",
  "Slow pace",
];
const CURRENCIES = ["USD", "EUR", "GBP", "JPY", "CAD", "AUD", "NZD", "CHF", "MXN", "SEK", "NOK", "DKK", "SGD", "HKD", "THB", "INR", "BRL", "ZAR", "KRW", "CNY"];

interface Props {
  onQueued: (trip: TripAccepted, request: string) => void;
}

/** The trip card: where, when, who, budget and interests, then anything else in words. It sends
 * catalogue ids, never names, so only real places reach the planner. */
export function TripCard({ onQueued }: Props) {
  const today = localIso(new Date());
  const [where, setWhere] = useState<Where>({ country: null, entries: [] });
  const [suggestMore, setSuggestMore] = useState<SuggestMore>({ min: 2, max: 3, planner: false });
  const [startDate, setStartDate] = useState(() => addDays(today, 28));
  const [nights, setNights] = useState(6);
  const [travelers, setTravelers] = useState(2);
  const [amount, setAmount] = useState("");
  const [currency, setCurrency] = useState("USD");
  const [per, setPer] = useState<"total" | "person">("total");
  const [interests, setInterests] = useState<string[]>([]);
  const [custom, setCustom] = useState<string[]>([]);
  const [draft, setDraft] = useState("");
  const [notes, setNotes] = useState("");
  const [pace, setPace] = useState<Pace | null>(null); // null: read from the notes
  const [rides, setRides] = useState(false);
  const [depth, setDepth] = usePlanningDepth();

  const ticked = where.entries.filter((e) => e.on);
  const split = cityNights(where, nights, suggestMore);
  const placed = split.reduce((n, x) => n + x, 0);
  const budget = amount.trim() === "" ? null : Number(amount);

  let problem: string | null = null;
  if (!where.country) problem = "Pick a country or city to start";
  else if (ticked.length === 0 && !suggestMore.planner) problem = "Tick at least one city, or let Waypoint pick";
  else if (!startDate || startDate < today) problem = "Pick a start date from today on";
  else if (nights < 1 || nights > MAX_NIGHTS) problem = `A trip is 1 to ${MAX_NIGHTS} nights`;
  else if (ticked.length > MAX_CITIES) problem = `A trip holds up to ${MAX_CITIES} cities`;
  else if (split.some((n) => n < 1)) problem = `${plural(nights, "night")} isn't enough for every city: add nights or untick one`;
  else if (placed + (suggestMore.planner ? suggestMore.min : 0) > nights)
    problem = `The cities' nights add up to more than the trip's ${nights}`;
  else if (!suggestMore.planner && placed !== nights)
    problem = `${placed} of ${plural(nights, "night")} placed: add the rest to a city, or let Waypoint pick`;
  else if (budget !== null && !(budget > 0)) problem = "The budget needs to be an amount above zero";

  const card = (): Card => ({
    country: where.country?.code ?? "",
    cities: ticked.map((e, i) => ({ geonames_id: e.city.geonames_id, nights: split[i] })),
    suggest_more: suggestMore.planner ? { min: suggestMore.min, max: suggestMore.max } : null,
    start_date: startDate,
    nights,
    travelers,
    budget_amount: budget,
    budget_currency: budget === null ? null : currency,
    budget_per: per,
    interests: interests.map((i) => i.toLowerCase()),
    notes: notes.trim(),
    pace,
    rides,
  });

  // One key per version of the card and planning depth, so a double click doesn't queue the same
  // trip twice, while switching depth then planning queues a fresh trip.
  const key = useRef({ text: "", value: crypto.randomUUID() });
  const submit = useMutation({
    mutationFn: ({ c, agent }: { c: Card; agent: boolean }) => {
      const text = JSON.stringify({ c, agent });
      if (key.current.text !== text) key.current = { text, value: crypto.randomUUID() };
      return createTrip("", key.current.value, c, agent);
    },
    onSuccess: (trip, { c }) => onQueued(trip, c.notes),
  });
  const ready = problem === null && !submit.isPending;

  const perDay =
    budget !== null && budget > 0 && nights > 0
      ? (per === "total" ? budget / Math.max(1, travelers) : budget) / nights
      : null;
  const toggleInterest = (name: string) =>
    setInterests((all) => (all.includes(name) ? all.filter((i) => i !== name) : [...all, name]));
  const addCustom = () => {
    const name = draft.trim().slice(0, 40);
    if (!name) return;
    if (![...PRESET_INTERESTS, ...custom].some((i) => i.toLowerCase() === name.toLowerCase())) setCustom((c) => [...c, name]);
    setInterests((all) => (all.some((i) => i.toLowerCase() === name.toLowerCase()) ? all : [...all, name]));
    setDraft("");
  };

  return (
    <form
      onSubmit={(e) => {
        e.preventDefault();
        if (ready) submit.mutate({ c: card(), agent: depth === "thorough" });
      }}
      className="relative mt-8 rounded-[28px] border border-line bg-card p-2 shadow-[0_20px_60px_-30px_rgba(19,33,60,.45)]"
    >
      <div className="space-y-3 rounded-[22px] border border-line/60 bg-paper/40 p-4 sm:p-5">
        <Row label="Where" labelId="trip-where-label">
          <WhereField
            where={where}
            setWhere={setWhere}
            totalNights={nights}
            interests={interests}
            suggestMore={suggestMore}
            setSuggestMore={setSuggestMore}
            labelId="trip-where-label"
          />
        </Row>

        <Row label="When" labelId="trip-when-label">
          <div className="flex flex-wrap items-center gap-2">
            <label htmlFor="trip-start" className="sr-only">
              Start date
            </label>
            <input
              id="trip-start"
              type="date"
              required
              min={today}
              value={startDate}
              onChange={(e) => setStartDate(e.target.value)}
              className={field}
            />
            <Stepper
              label="nights"
              value={nights}
              min={1}
              max={MAX_NIGHTS}
              onChange={setNights}
              format={(n) => plural(n, "night")}
            />
            {startDate && (
              <span className="text-[12.5px] text-muted">
                {shortDate(startDate)} → {shortDate(addDays(startDate, nights))}
              </span>
            )}
          </div>
        </Row>

        <Row label="Who" labelId="trip-who-label">
          <div className="flex items-center gap-2">
            <Stepper
              label="travelers"
              value={travelers}
              min={1}
              max={MAX_TRAVELERS}
              onChange={setTravelers}
              format={(n) => String(n)}
            />
            <span className="text-[12.5px] text-muted">{travelers === 1 ? "traveler" : "travelers"}</span>
          </div>
        </Row>

        <Row label="Budget" labelId="trip-budget-label">
          <div className="flex flex-wrap items-center gap-2">
            <label htmlFor="trip-budget" className="sr-only">
              Budget amount
            </label>
            <input
              id="trip-budget"
              type="number"
              inputMode="numeric"
              min={1}
              step="any"
              value={amount}
              placeholder="No limit"
              onChange={(e) => setAmount(e.target.value)}
              className={`${field} w-32 font-display text-lg`}
            />
            <label htmlFor="trip-currency" className="sr-only">
              Currency
            </label>
            <select id="trip-currency" value={currency} onChange={(e) => setCurrency(e.target.value)} className={field}>
              {CURRENCIES.map((c) => (
                <option key={c}>{c}</option>
              ))}
            </select>
            <div role="group" aria-label="Budget is for" className="inline-flex rounded-full border border-line bg-paper p-0.5">
              {(["total", "person"] as const).map((p) => (
                <button
                  key={p}
                  type="button"
                  aria-pressed={per === p}
                  onClick={() => setPer(p)}
                  className={`rounded-full px-3 py-1 text-xs focus:outline-none focus-visible:ring-2 focus-visible:ring-sea ${
                    per === p ? "bg-ink text-card" : "text-muted hover:text-ink"
                  }`}
                >
                  {p === "total" ? "Total" : "Per person"}
                </button>
              ))}
            </div>
          </div>
          <p className="mt-1.5 text-[12.5px] text-muted">
            {perDay !== null
              ? `About ${money(perDay, currency)} per person per day, hotel included`
              : "Leave it empty for no cap; the plan stays sensible either way."}
          </p>
        </Row>

        <Row label="Into" labelId="trip-into-label">
          <div role="group" aria-labelledby="trip-into-label" className="flex flex-wrap items-center gap-1.5">
            {[...PRESET_INTERESTS, ...custom].map((name) => {
              const on = interests.includes(name);
              return (
                <button
                  key={name}
                  type="button"
                  aria-pressed={on}
                  onClick={() => toggleInterest(name)}
                  className={`inline-flex items-center gap-1 rounded-full border px-2.5 py-1 text-[12.5px] focus:outline-none focus-visible:ring-2 focus-visible:ring-sea focus-visible:ring-offset-2 ${
                    on ? "border-ink bg-ink text-card" : "border-line bg-card text-ink-2 hover:border-ink-2"
                  }`}
                >
                  {on && <Check className="h-3 w-3" aria-hidden="true" />}
                  {name}
                </button>
              );
            })}
            <label htmlFor="trip-interest" className="sr-only">
              Add your own interest
            </label>
            <input
              id="trip-interest"
              value={draft}
              maxLength={40}
              placeholder="+ your own"
              onChange={(e) => setDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  e.preventDefault();
                  addCustom();
                }
              }}
              onBlur={addCustom}
              className="w-28 rounded-full border border-dashed border-line bg-transparent px-2.5 py-1 text-[12.5px] placeholder:text-muted focus:outline-none focus-visible:border-sea focus-visible:ring-2 focus-visible:ring-sea-soft"
            />
          </div>
        </Row>

        <Row label="Pace" labelId="trip-pace-label">
          <div role="group" aria-labelledby="trip-pace-label" className="flex flex-wrap items-center gap-1.5">
            {PACES.map((p) => {
              const on = pace === p.value;
              return (
                <button
                  key={p.value}
                  type="button"
                  aria-pressed={on}
                  onClick={() => setPace(on ? null : p.value)}
                  className={`rounded-full border px-2.5 py-1 text-[12.5px] focus:outline-none focus-visible:ring-2 focus-visible:ring-sea focus-visible:ring-offset-2 ${
                    on ? "border-ink bg-ink text-card" : "border-line bg-card text-ink-2 hover:border-ink-2"
                  }`}
                >
                  {p.label}
                </button>
              );
            })}
          </div>
          <p className="mt-1.5 text-[12.5px] text-muted">
            {pace
              ? `Up to ${PACES.find((p) => p.value === pace)?.stops} stops a day, meals included.`
              : "Not picked: read from your notes, else up to 8 stops a day."}
          </p>
        </Row>

        <Row label="Getting around" labelId="trip-rides-label" last>
          <label className="flex items-start gap-2 pt-1.5 text-[13px] text-ink-2">
            <input
              type="checkbox"
              aria-labelledby="trip-rides-label"
              checked={rides}
              onChange={(e) => setRides(e.target.checked)}
              className="mt-0.5 h-4 w-4 accent-[var(--color-ink)]"
            />
            <span>
              Happy to pay for taxis, rideshares or public transport
              <span className="block text-[12.5px] text-muted">
                {rides
                  ? "Walks over 15 minutes become a bus, train or ride, and the fares come out of the budget."
                  : "Off: you walk, and walks over 15 minutes show public transport and taxi options."}
              </span>
            </span>
          </label>
        </Row>

        <div>
          <label htmlFor="trip-notes" className="mb-1 flex justify-between font-mono text-[10px] uppercase tracking-[.12em] text-muted">
            <span>Anything else?</span>
            <span>
              {notes.length} / {MAX_NOTES}
            </span>
          </label>
          <textarea
            id="trip-notes"
            rows={2}
            maxLength={MAX_NOTES}
            value={notes}
            onChange={(e) => setNotes(e.target.value)}
            placeholder={'"My partner doesn\'t eat fish, we love quiet bars"'}
            className={`${field} w-full resize-none`}
          />
        </div>

        <PlanningDepth id="trip-depth" value={depth} onChange={setDepth} />
      </div>

      <div className="flex flex-col gap-3 px-3 pb-3 pt-3 sm:flex-row sm:items-center">
        <p role="status" className="flex items-center gap-2 text-xs text-muted">
          {problem ? (
            <>
              <CircleAlert className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              {problem}
            </>
          ) : (
            <>
              <Check className="h-3.5 w-3.5 shrink-0 text-moss" aria-hidden="true" />
              Ready: {ticked.map((e, i) => `${e.city.name} ${split[i]}`).join(" · ")}
              {suggestMore.planner ? `${ticked.length ? " + " : ""}${suggestMore.min}–${suggestMore.max} picked by Waypoint` : ""}
            </>
          )}
        </p>
        <button
          type="submit"
          disabled={!ready}
          className="group ml-auto inline-flex shrink-0 items-center justify-center gap-2 rounded-full bg-coral px-6 py-3.5 font-medium text-white shadow-[0_10px_30px_-10px_rgba(224,89,42,.8)] transition hover:bg-[#c94c21] focus:outline-none focus-visible:ring-2 focus-visible:ring-ink focus-visible:ring-offset-2 disabled:cursor-not-allowed disabled:opacity-40"
        >
          {submit.isPending ? "Sending…" : "Plan my trip"}
          <ArrowRight className="h-4 w-4 transition group-hover:translate-x-0.5" aria-hidden="true" />
        </button>
      </div>
      {submit.isError && (
        <p role="alert" className="mx-3 mb-3 rounded-xl bg-coral-soft px-3 py-2 text-sm text-coral">
          {submit.error.message}
        </p>
      )}
    </form>
  );
}

const field =
  "rounded-xl border border-line bg-paper px-3 py-2 text-sm text-ink placeholder:text-muted focus:outline-none focus-visible:border-sea focus-visible:ring-3 focus-visible:ring-sea-soft";

function Row({ label, labelId, last, children }: { label: string; labelId: string; last?: boolean; children: ReactNode }) {
  return (
    <div
      className={`grid gap-1.5 sm:grid-cols-[76px_minmax(0,1fr)] sm:gap-3 ${last ? "" : "border-b border-dashed border-line pb-3"}`}
    >
      <span id={labelId} className="font-mono text-[10px] uppercase tracking-[.12em] text-muted sm:pt-2.5">
        {label}
      </span>
      <div className="min-w-0">{children}</div>
    </div>
  );
}

function Stepper({
  label,
  value,
  min,
  max,
  onChange,
  format,
}: {
  label: string;
  value: number;
  min: number;
  max: number;
  onChange: (n: number) => void;
  format: (n: number) => string;
}) {
  const button =
    "grid h-7 w-7 place-items-center rounded-full border border-line bg-card hover:border-ink-2 focus:outline-none focus-visible:ring-2 focus-visible:ring-sea disabled:opacity-40";
  return (
    <span className="inline-flex items-center gap-2 rounded-full border border-line bg-paper p-0.5">
      <button type="button" aria-label={`Fewer ${label}`} disabled={value <= min} onClick={() => onChange(value - 1)} className={button}>
        <Minus className="h-3.5 w-3.5" aria-hidden="true" />
      </button>
      <span aria-live="polite" className="min-w-[3.5ch] text-center text-sm font-semibold tabular-nums">
        {format(value)}
      </span>
      <button type="button" aria-label={`More ${label}`} disabled={value >= max} onClick={() => onChange(value + 1)} className={button}>
        <Plus className="h-3.5 w-3.5" aria-hidden="true" />
      </button>
    </span>
  );
}

function money(amount: number, currency: string): string {
  try {
    return new Intl.NumberFormat([], { style: "currency", currency, maximumFractionDigits: 0 }).format(amount);
  } catch {
    return `${Math.round(amount)} ${currency}`;
  }
}
