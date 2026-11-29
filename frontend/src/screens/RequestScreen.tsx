import { useMutation } from "@tanstack/react-query";
import {
  ArrowRight,
  BadgeInfo,
  Clock,
  Coffee,
  Compass,
  Footprints,
  Info,
  Music2,
  Users,
  Wallet,
  type LucideIcon,
} from "lucide-react";
import { useRef, useState } from "react";

import { createTrip, type TripAccepted } from "../api";
import { PlanningDepth, usePlanningDepth } from "../trip/PlanningDepth";
import { TripCard } from "../trip/TripCard";

const MAX_CHARS = 600;
const MIN_CHARS = 12;

// Any city works (cities Waypoint doesn't have yet are built on request), so the examples travel.
const EXAMPLES: { label: string; icon: LucideIcon; text: string }[] = [
  {
    label: "Jazz & Creole, 4 days",
    icon: Music2,
    text: "4 days in New Orleans for two in mid-October, under $1,800. Live jazz every night, great Creole food and one good museum. Somewhere quiet to sleep; we'd rather walk than drive.",
  },
  {
    label: "Slow long weekend",
    icon: Coffee,
    text: "A slow long weekend in Lisbon: coffee, bookshops, a viewpoint, nothing before 10am, €700 total for one person.",
  },
  {
    label: "With my parents",
    icon: Users,
    text: "Three days in Kyoto with my parents in April. Lots of sitting down, no late nights, gardens and temples. About ¥250,000 for three people.",
  },
];

const GUARANTEES: { title: string; detail: string; icon: LucideIcon; tone: string }[] = [
  {
    title: "Open when you arrive",
    detail: "Every stop is checked against that date's opening hours, and flagged when they're unconfirmed.",
    icon: Clock,
    tone: "bg-moss-soft text-moss",
  },
  {
    title: "Honest travel times",
    detail: "Walks come from a routing engine where we have one, and are labeled as estimates where we don't.",
    icon: Footprints,
    tone: "bg-sea-soft text-sea",
  },
  {
    title: "At or under budget",
    detail: "A solver packs the plan so the total never passes your cap, in your own currency.",
    icon: Wallet,
    tone: "bg-sun-soft text-[#8a5a12]",
  },
  {
    title: "Honest when it can't",
    detail: "If nothing fits, we name the constraint instead of inventing a plan.",
    icon: BadgeInfo,
    tone: "bg-coral-soft text-coral",
  },
];

interface Props {
  initial: string;
  onQueued: (trip: TripAccepted, request: string) => void;
}

export function RequestScreen({ initial, onQueued }: Props) {
  const [request, setRequest] = useState(initial);
  // The trip card is the way in; the free-text box stays one tap away (and opens by itself when
  // coming back to edit a trip that was written in words).
  const [words, setWords] = useState(initial.trim() !== "");
  const [depth, setDepth] = usePlanningDepth();
  // One key per version of the text and planning depth, so a double click doesn't queue the same
  // trip twice, while switching depth then planning queues a fresh trip.
  const key = useRef({ text: "", value: crypto.randomUUID() });
  const submit = useMutation({
    mutationFn: ({ text, agent }: { text: string; agent: boolean }) => {
      const version = JSON.stringify({ text, agent });
      if (key.current.text !== version) key.current = { text: version, value: crypto.randomUUID() };
      return createTrip(text, key.current.value, undefined, agent);
    },
    onSuccess: (trip, { text }) => onQueued(trip, text),
  });
  const ready = request.trim().length >= MIN_CHARS && !submit.isPending;

  return (
    <main className="topo relative">
      <section className="mx-auto grid max-w-[1280px] gap-10 px-4 pb-16 pt-10 sm:px-6 lg:grid-cols-[1.1fr_.9fr] lg:pt-16">
        <div>
          <p className="mb-5 inline-flex items-center gap-2 rounded-full border border-line bg-card/80 px-3 py-1 font-mono text-[11px] uppercase tracking-[.18em] text-muted">
            <Compass className="h-3.5 w-3.5 text-coral" /> Agentic trip planner
          </p>
          <h1 className="font-display text-[44px] font-medium leading-[1.02] tracking-tight sm:text-6xl">
            Tell us the trip.
            <br />
            <span className="italic text-coral">We'll plot the route.</span>
          </h1>
          <p className="mt-5 max-w-xl text-lg leading-relaxed text-ink-2/80">
            {words
              ? "Describe it the way you'd text a friend, for any city."
              : "Pick a country and the cities you want, for one city or several."}{" "}
            Waypoint turns it into a day-by-day plan where every stop is open when you arrive and the total lands
            under your budget.
          </p>

          {!words ? (
            <>
              <TripCard onQueued={onQueued} />
              <button
                type="button"
                onClick={() => setWords(true)}
                className="mt-3 text-sm text-muted underline hover:text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-sea"
              >
                Write it in words instead
              </button>
            </>
          ) : (
          <>
          <form
            onSubmit={(e) => {
              e.preventDefault();
              if (ready) submit.mutate({ text: request.trim(), agent: depth === "thorough" });
            }}
            className="relative mt-8 rounded-[28px] border border-line bg-card p-2 shadow-[0_20px_60px_-30px_rgba(19,33,60,.45)]"
          >
            <div className="rounded-[22px] border border-line/60 bg-paper/40 p-4 sm:p-5">
              <label
                htmlFor="req"
                className="mb-2 flex items-center justify-between font-mono text-[11px] uppercase tracking-widest text-muted"
              >
                <span>Your trip, in plain words</span>
                <span>
                  {request.length} / {MAX_CHARS}
                </span>
              </label>
              <textarea
                id="req"
                value={request}
                onChange={(e) => setRequest(e.target.value)}
                maxLength={MAX_CHARS}
                rows={4}
                className="w-full resize-none bg-transparent font-display text-xl leading-snug text-ink placeholder:text-muted/60 focus:outline-none"
                placeholder="3 days in Lisbon for two, under €900, fado and seafood…"
              />
              <div className="mt-3 flex flex-wrap gap-2">
                {EXAMPLES.map(({ label, icon: Icon, text }) => (
                  <button
                    key={label}
                    type="button"
                    onClick={() => setRequest(text)}
                    className="inline-flex items-center gap-1.5 rounded-full border border-line bg-card px-3 py-1 text-xs text-ink-2 transition hover:border-coral hover:text-coral"
                  >
                    <Icon className="h-3.5 w-3.5" />
                    {label}
                  </button>
                ))}
              </div>
              <div className="mt-4 border-t border-dashed border-line pt-3">
                <PlanningDepth id="req-depth" value={depth} onChange={setDepth} />
              </div>
            </div>

            <div className="flex flex-col gap-3 px-3 pb-3 pt-3 sm:flex-row sm:items-center">
              <p className="flex items-center gap-2 text-xs text-muted">
                <Info className="h-3.5 w-3.5 shrink-0" />
                Planning takes a minute or so; a city we haven't mapped yet takes a few more. You'll watch
                each step happen.
              </p>
              <button
                type="submit"
                disabled={!ready}
                className="group ml-auto inline-flex shrink-0 items-center justify-center gap-2 rounded-full bg-coral px-6 py-3.5 font-medium text-white shadow-[0_10px_30px_-10px_rgba(224,89,42,.8)] transition hover:bg-[#c94c21] disabled:cursor-not-allowed disabled:opacity-40"
              >
                {submit.isPending ? "Sending…" : "Plot my trip"}
                <ArrowRight className="h-4 w-4 transition group-hover:translate-x-0.5" />
              </button>
            </div>
            {submit.isError && (
              <p role="alert" className="mx-3 mb-3 rounded-xl bg-coral-soft px-3 py-2 text-sm text-coral">
                {submit.error.message}
              </p>
            )}
          </form>
          <button
            type="button"
            onClick={() => setWords(false)}
            className="mt-3 text-sm text-muted underline hover:text-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-sea"
          >
            Use the trip card instead
          </button>
          </>
          )}

          <ul className="mt-8 grid gap-3 sm:grid-cols-2">
            {GUARANTEES.map(({ title, detail, icon: Icon, tone }) => (
              <li key={title} className="flex items-start gap-3 rounded-2xl border border-line/70 bg-card/60 p-3.5">
                <span className={`grid h-8 w-8 shrink-0 place-items-center rounded-lg ${tone}`}>
                  <Icon className="h-[18px] w-[18px]" />
                </span>
                <span>
                  <span className="block text-sm font-semibold">{title}</span>
                  <span className="block text-xs leading-relaxed text-muted">{detail}</span>
                </span>
              </li>
            ))}
          </ul>
        </div>

        <HowItWorks />
      </section>

      <footer className="border-t border-line/70 py-6 text-center text-xs text-muted">
        Map data © OpenStreetMap contributors (ODbL) · Descriptions from Wikivoyage (CC BY-SA)
      </footer>
    </main>
  );
}

function HowItWorks() {
  const steps: [number, number, string, string, boolean][] = [
    [40, 390, "Parse", "words → constraints", false],
    [170, 285, "Retrieve", "meaning + location search", false],
    [300, 200, "Verify", "live hours & closures", true],
    [220, 95, "Solve", "routes · stay area · budget", true],
  ];
  return (
    <aside className="relative hidden lg:block">
      <div className="grain sticky top-24 overflow-hidden rounded-[32px] border border-line bg-ink p-8 text-card shadow-2xl">
        <div
          className="absolute inset-0 opacity-[.12]"
          style={{ backgroundImage: "repeating-radial-gradient(ellipse at 70% 30%, transparent 0 18px, #fff 18px 19px)" }}
        />
        <div className="relative">
          <p className="font-mono text-[11px] uppercase tracking-widest text-card/60">How a plan gets made</p>
          <svg viewBox="0 0 420 430" className="mt-4 w-full">
            <path
              d="M40 390 C 120 380, 90 300, 170 285 S 330 270, 300 200 S 150 140, 220 95 S 360 60, 380 40"
              fill="none"
              stroke="#FFFCF6"
              strokeOpacity=".35"
              strokeWidth="2.5"
              strokeDasharray="6 8"
              className="march"
              strokeLinecap="round"
            />
            <g fontFamily="Instrument Sans" fontSize="13">
              {steps.map(([x, y, title, sub, left]) => (
                <g key={title} transform={`translate(${x} ${y})`}>
                  <circle r="9" fill="#FFFCF6" />
                  <circle r="4" fill="#13213C" />
                  <text x={left ? -18 : 18} y="4" fill="#FFFCF6" textAnchor={left ? "end" : "start"}>
                    {title}
                  </text>
                  <text
                    x={left ? -18 : 18}
                    y="20"
                    fill="#FFFCF6"
                    fillOpacity=".55"
                    fontSize="11"
                    textAnchor={left ? "end" : "start"}
                  >
                    {sub}
                  </text>
                </g>
              ))}
              <g transform="translate(380 40)">
                <path d="M0 -26c-7 0-12 5.4-12 12 0 9 12 19 12 19s12-10 12-19c0-6.6-5-12-12-12Z" fill="#E0592A" />
                <circle cy="-14" r="4" fill="#FFFCF6" />
                <text x="-20" y="-10" fill="#FFFCF6" textAnchor="end" fontWeight="600">
                  Your itinerary
                </text>
              </g>
            </g>
          </svg>
          <p className="mt-5 rounded-xl bg-card/10 p-3 text-xs leading-relaxed text-card/70">
            <span className="font-semibold text-card">Language model</span> for understanding you and explaining
            the plan. <span className="font-semibold text-card">Constraint solvers</span> for the scheduling math.
            Neither does the other's job.
          </p>
        </div>
      </div>
    </aside>
  );
}
