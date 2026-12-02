import { useQuery } from "@tanstack/react-query";
import {
  BedDouble,
  BusFront,
  Car,
  CircleAlert,
  ExternalLink,
  Flag,
  Footprints,
  Moon,
  OctagonAlert,
  Pin,
  ShieldCheck,
  TriangleAlert,
  Utensils,
} from "lucide-react";
import { lazy, Suspense, useState } from "react";

import { getTrip, type Day, type Stop, type StopFlag, type TripTransfer, type TripView } from "../api";
import { LegTabs, legOf } from "../trip/LegTabs";
import { TransferCard } from "../trip/TransferCard";

// MapLibre is most of the bundle: loaded only when an itinerary is shown.
const TripMap = lazy(() => import("../map/TripMap").then((m) => ({ default: m.TripMap })));

// Flags are codes; this is where they become words (backend/harness/verify.py StopFlag).
const FLAG_TEXT: Record<StopFlag, string> = {
  may_be_closed: "Some sources say this may be closed. Check before you go.",
  hours_may_have_changed: "Its opening hours may have changed. Check before you go.",
  hours_unconfirmed:
    "We couldn't find its opening hours, so it's planned at hours typical for this kind of place. Check before you go.",
};

export function ResultScreen({ tripId, onEdit }: { tripId: string; onEdit: (request: string) => void }) {
  const trip = useQuery({ queryKey: ["trip", tripId, "result"], queryFn: () => getTrip(tripId) });
  const [dayIndex, setDayIndex] = useState(0);
  const [hot, setHot] = useState<number | null>(null); // the stop hovered, in the list or on the map
  if (trip.isPending) return <Centered>Loading your itinerary…</Centered>;
  if (trip.isError) return <Centered>{trip.error.message}</Centered>;
  const t = trip.data;
  if (t.outcome === "infeasible") return <Infeasible trip={t} onEdit={() => onEdit(t.request)} />;
  const day = t.mode === "basic" ? undefined : t.days[dayIndex];
  // A trip over several cities shows one city (leg) at a time; a one-city trip has one leg and
  // looks exactly as it always has.
  const legs = t.legs ?? [];
  const multi = legs.length > 1;
  const leg = day ? legOf(day) : 1;
  const shown = t.days.map((_, i) => i).filter((i) => !multi || legOf(t.days[i]) === leg);
  const arriving = multi ? (t.transfers ?? []).find((x) => x.to_sequence === leg) : undefined;
  // The travel shows on the day it happens: the day of that date, else the leg's first day.
  const travelDay = arriving
    ? (shown.find((i) => t.days[i].date === arriving.date) ?? shown[0])
    : undefined;
  return (
    <main className="topo flex min-h-[calc(100vh-64px)] flex-col lg:grid lg:grid-cols-[minmax(460px,640px)_1fr]">
      <div className="mx-auto w-full max-w-[680px] space-y-5 px-4 py-6 sm:px-6 lg:max-w-none">
        <Banners trip={t} />
        <Header trip={t} />
        {t.mode === "basic" ? (
          <p className="whitespace-pre-line rounded-2xl border border-dashed border-line bg-card p-5 text-sm leading-relaxed text-ink-2">
            {t.explanation}
          </p>
        ) : (
          <>
            {t.explanation && (
              <p className="rounded-2xl border border-line bg-card/80 p-4 text-[15px] leading-relaxed text-ink-2">
                {t.explanation}
              </p>
            )}
            {multi && (
              <LegTabs
                legs={legs}
                transfers={t.transfers ?? []}
                current={leg}
                onLeg={(sequence) => {
                  const first = t.days.findIndex((d) => legOf(d) === sequence);
                  if (first >= 0) setDayIndex(first);
                }}
              />
            )}
            <Days
              trip={t}
              index={dayIndex}
              shown={shown}
              transfer={arriving && travelDay === dayIndex ? arriving : undefined}
              onIndex={setDayIndex}
              hot={hot}
              onHot={setHot}
            />
          </>
        )}
        <Credits trip={t} />
      </div>
      {day && (
        <div className="order-first h-[320px] border-b border-line lg:sticky lg:top-16 lg:order-none lg:h-[calc(100vh-64px)] lg:border-b-0 lg:border-l">
          <Suspense fallback={<div className="h-full w-full bg-paper-2" />}>
            <TripMap day={day} hot={hot} onHot={setHot} />
          </Suspense>
        </div>
      )}
    </main>
  );
}

function Banners({ trip }: { trip: TripView }) {
  return (
    <>
      {trip.mode === "basic" && (
        <Banner tone="coral" icon={CircleAlert} title="Basic mode">
          The full planner couldn't finish, so this is a basic AI-written itinerary. Opening hours, travel times
          and prices haven't been checked; please double-check before you go.
        </Banner>
      )}
      {trip.mode === "degraded" && (
        <Banner tone="sun" icon={TriangleAlert} title="Some steps were skipped">
          {trip.failure_reason ?? "Part of the planning ran in a reduced way."} Routes and budget are still fully
          solved.
        </Banner>
      )}
      {trip.walking_times === "estimated" && (
        <Banner tone="sea" icon={Footprints} title="Walking times are estimates">
          {trip.fallbacks.includes("travel_times")
            ? "The routing service was unavailable, so walks are estimated from distance."
            : "We don't have walking routes for this city yet, so walks are estimated from distance."}
        </Banner>
      )}
    </>
  );
}

function Header({ trip }: { trip: TripView }) {
  const c = trip.constraints;
  const stops = trip.days.reduce((n, d) => n + d.stops.length, 0);
  const walking = trip.days.reduce((n, d) => n + dayWalk(d), 0);
  const badge = { full: "bg-moss text-white", degraded: "bg-sun text-ink", basic: "bg-coral text-white" }[trip.mode];
  return (
    <article className="overflow-hidden rounded-[26px] border border-line bg-card shadow-[0_18px_50px_-30px_rgba(19,33,60,.5)]">
      <div className="relative bg-ink px-5 pb-5 pt-4 text-card">
        <div className="relative flex items-center justify-between font-mono text-[10px] uppercase tracking-[.2em] text-card/60">
          <span>
            Itinerary · {trip.id.slice(0, 8)}
            {trip.agent && " · Thorough planning"}
          </span>
          <span className={`rounded-full px-2 py-0.5 tracking-widest ${badge}`}>{trip.mode}</span>
        </div>
        <h2 className="relative mt-3 font-display text-[30px] font-medium leading-tight">
          {(trip.legs?.length ?? 0) > 1
            ? (trip.legs ?? []).map((l) => l.name).join(" → ")
            : (trip.city?.name ?? "Your trip")}
        </h2>
        {c && (
          <p className="relative text-sm text-card/70">
            {formatDate(c.start_date)} · {c.nights} night{c.nights === 1 ? "" : "s"} · {c.travelers} traveler
            {c.travelers === 1 ? "" : "s"}
          </p>
        )}
      </div>
      {trip.mode !== "basic" && (
        <div className="grid grid-cols-3 divide-x divide-line/80 px-2 py-4 text-center">
          <Stat label="Budget" value={c?.budget?.display ?? "—"} note={c?.budget?.home?.display ?? (c?.budget ? "cap" : "none set")} />
          <Stat label="Stops" value={String(stops)} note={`over ${trip.days.length} days`} />
          <Stat
            label="Walking"
            value={`${Math.round(walking / Math.max(1, trip.days.length))}m`}
            note={trip.walking_times === "estimated" ? "a day · estimated" : "a day"}
          />
        </div>
      )}
    </article>
  );
}

interface DaysProps {
  trip: TripView;
  index: number;
  shown: number[]; // indexes of the days to offer (the current leg's, or all of them)
  transfer: TripTransfer | undefined; // travel into this city, on the selected day
  onIndex: (index: number) => void;
  hot: number | null;
  onHot: (sequence: number | null) => void;
}

function Days({ trip, index, shown, transfer, onIndex: setIndex, hot, onHot }: DaysProps) {
  const day = trip.days[index];
  if (!day) return null;
  const must = new Set((trip.constraints?.must_include ?? []).map((n) => n.toLowerCase()));
  return (
    <section className="space-y-4">
      <div className="-mx-1 flex gap-2 overflow-x-auto px-1 pb-1">
        {shown.map((i) => [trip.days[i], i] as const).map(([d, i]) => (
          <button
            key={d.date}
            onClick={() => setIndex(i)}
            className={`min-w-[112px] shrink-0 rounded-2xl border px-3 py-2.5 text-left transition ${
              i === index
                ? "border-coral bg-coral text-white shadow-[0_10px_24px_-12px_rgba(224,89,42,.9)]"
                : "border-line bg-card hover:border-ink/40"
            }`}
          >
            <p className={`font-mono text-[10px] uppercase tracking-widest ${i === index ? "text-white/75" : "text-muted"}`}>
              Day {i + 1} · {weekday(d.date)}
            </p>
            <p className="font-display text-lg leading-tight">{formatDate(d.date)}</p>
            <p className={`mt-0.5 text-[11px] ${i === index ? "text-white/80" : "text-muted"}`}>
              {d.stops.length} stops · {dayWalk(d)}m walking
            </p>
          </button>
        ))}
      </div>

      {transfer && <TransferCard transfer={transfer} />}

      <ol>
        {day.hotel && (
          <li className="flex items-center gap-3 pb-2">
            <span className="grid h-8 w-8 place-items-center rounded-lg bg-coral-soft text-coral">
              <BedDouble className="h-4 w-4" />
            </span>
            <span className="text-sm text-muted">
              Leave <span className="font-medium text-ink">{day.hotel.name}</span>
              {day.hotel_price_per_night && <> · {day.hotel_price_per_night.text} a night</>}
            </span>
          </li>
        )}
        {day.stops.map((stop) => (
          <StopRow
            key={stop.sequence}
            stop={stop}
            estimated={trip.walking_times === "estimated"}
            mustInclude={must.has(stop.place.name.toLowerCase())}
            hot={hot === stop.sequence}
            onHot={onHot}
          />
        ))}
        <li className="flex items-center gap-3 pt-1">
          <span className="grid h-8 w-8 place-items-center rounded-lg bg-coral-soft text-coral">
            <Moon className="h-4 w-4" />
          </span>
          <span className="text-sm text-muted">Back at base for the night</span>
        </li>
      </ol>
    </section>
  );
}

interface StopProps {
  stop: Stop;
  estimated: boolean;
  mustInclude: boolean;
  hot: boolean;
  onHot: (sequence: number | null) => void;
}

function StopRow({ stop, estimated, mustInclude, hot, onHot }: StopProps) {
  const { place } = stop;
  return (
    <li>
      {stop.travel_minutes_from_previous !== null && (
        <div className="flex gap-3 py-1">
          <div className="flex w-8 justify-center">
            <div className="h-8 border-l-2 border-dotted border-line" />
          </div>
          {stop.travel_mode === "transit" && stop.transit ? (
            <span className="flex flex-col self-center font-mono text-[11px] text-muted">
              <span className="inline-flex items-center gap-1">
                <BusFront className="h-3 w-3" />≈ {stop.transit.minutes} min by {stop.transit.summary}
                {stop.transit.leave_at && <> · leave {clock(stop.transit.leave_at)}</>}
                {stop.transit.fare && <> · about {stop.transit.fare.text}</>}
              </span>
              <TransitSource source={stop.transit.source} />
            </span>
          ) : stop.travel_mode === "ride" ? (
            <span className="inline-flex items-center gap-1 self-center font-mono text-[11px] text-muted">
              <Car className="h-3 w-3" />≈ {stop.travel_minutes_from_previous} min by taxi or rideshare
              {stop.ride?.price && <> · about {stop.ride.price.text}</>}
            </span>
          ) : (
            <span className="flex flex-col self-center font-mono text-[11px] text-muted">
              <span className="inline-flex items-center gap-1">
                <Footprints className="h-3 w-3" />
                {estimated ? "≈ " : ""}
                {stop.travel_minutes_from_previous} min walk
              </span>
              {stop.transit && (
                <span className="inline-flex items-center gap-1">
                  <BusFront className="h-3 w-3" />
                  or ≈ {stop.transit.minutes} min by {stop.transit.summary}
                  {stop.transit.leave_at && <> (leave {clock(stop.transit.leave_at)})</>}
                </span>
              )}
              {stop.transit && <TransitSource source={stop.transit.source} />}
              {stop.ride && (
                <span className="inline-flex items-center gap-1">
                  <Car className="h-3 w-3" />
                  or ≈ {stop.ride.minutes} min by taxi
                  {stop.ride.price && <> (about {stop.ride.price.text})</>}
                </span>
              )}
            </span>
          )}
        </div>
      )}
      <div className="flex gap-3" onMouseEnter={() => onHot(stop.sequence)} onMouseLeave={() => onHot(null)}>
        <div className="flex w-8 flex-col items-center">
          <span
            className={`grid h-8 w-8 shrink-0 place-items-center rounded-full font-mono text-xs font-semibold text-card transition ${
              hot ? "scale-110 bg-coral" : "bg-ink"
            }`}
          >
            {stop.sequence}
          </span>
        </div>
        <div className={`mb-1 flex-1 rounded-2xl border bg-card p-3.5 transition ${hot ? "border-coral shadow-lg" : "border-line"}`}>
          <div className="flex items-start gap-3">
            <div className="min-w-0 flex-1">
              <p className="font-mono text-[11px] text-muted">
                <span className="font-semibold text-ink">{clock(stop.arrival)}</span> – {clock(stop.departure)} ·{" "}
                {stop.meal ?? place.category}
              </p>
              <p className="mt-0.5 font-semibold leading-snug">{place.name}</p>
              {place.description && (
                <p className="mt-1 text-sm leading-relaxed text-ink-2/80">
                  {place.description}
                  {place.description_source === "wikivoyage" && place.description_source_url && (
                    <>
                      {" "}
                      <a
                        href={place.description_source_url}
                        target="_blank"
                        rel="noreferrer"
                        className="whitespace-nowrap text-xs text-sea hover:underline"
                      >
                        Wikivoyage (CC BY-SA)
                      </a>
                    </>
                  )}
                </p>
              )}
            </div>
            <div className="flex flex-col items-end gap-1.5">
              {stop.meal && (
                <span className="grid h-9 w-9 place-items-center rounded-xl bg-paper text-ink-2">
                  <Utensils className="h-4 w-4" />
                </span>
              )}
              {stop.price && <span className="font-mono text-xs">{stop.price.text}</span>}
            </div>
          </div>
          <div className="mt-2.5 flex flex-wrap gap-1.5">
            {mustInclude && (
              <span className="inline-flex items-center gap-1 rounded-md bg-coral px-2 py-0.5 text-[11px] font-medium text-white">
                <Pin className="h-3 w-3" /> must-include
              </span>
            )}
            {stop.reasons.map((r) => (
              <span key={r} className="rounded-md bg-sea-soft px-2 py-0.5 text-[11px] text-sea">
                {r}
              </span>
            ))}
            {stop.verified && !stop.flag && (
              <span className="inline-flex items-center gap-1 rounded-md bg-moss-soft px-2 py-0.5 text-[11px] text-moss">
                <ShieldCheck className="h-3 w-3" /> checked live
              </span>
            )}
          </div>
          {stop.flag && (
            <div className="mt-2 rounded-lg bg-sun-soft px-2.5 py-1.5 text-xs text-[#6d4508]">
              <p className="flex items-start gap-1.5">
                <Flag className="mt-0.5 h-3 w-3 shrink-0" />
                {FLAG_TEXT[stop.flag]}
              </p>
              {stop.flag_sources.length > 0 && (
                <p className="mt-1 flex flex-wrap gap-x-3 pl-[18px]">
                  {stop.flag_sources.map((url) => (
                    <a key={url} href={url} target="_blank" rel="noreferrer" className="inline-flex items-center gap-0.5 hover:underline">
                      {hostOf(url)} <ExternalLink className="h-3 w-3" />
                    </a>
                  ))}
                </p>
              )}
            </div>
          )}
        </div>
      </div>
    </li>
  );
}

function Infeasible({ trip, onEdit }: { trip: TripView; onEdit: () => void }) {
  return (
    <main className="topo min-h-[calc(100vh-64px)] px-4 py-12 sm:px-6">
      <div className="mx-auto max-w-2xl rounded-[28px] border border-line bg-card p-7 shadow-xl sm:p-9">
        <span className="inline-flex items-center gap-2 rounded-full bg-coral-soft px-3 py-1 font-mono text-[11px] uppercase tracking-widest text-coral">
          <OctagonAlert className="h-3.5 w-3.5" /> No feasible plan
        </span>
        <h2 className="mt-4 font-display text-4xl font-medium tracking-tight">We couldn't fit every constraint.</h2>
        <p className="mt-3 text-lg text-ink-2/80">Rather than invent a plan, here's what's in the way.</p>
        {trip.binding_constraint && (
          <div className="mt-6 rounded-2xl border border-line bg-paper/60 p-5">
            <p className="font-mono text-[11px] uppercase tracking-widest text-muted">Binding constraint</p>
            <p className="mt-1 font-display text-2xl">{trip.binding_constraint}</p>
          </div>
        )}
        {trip.explanation && <p className="mt-5 leading-relaxed text-ink-2">{trip.explanation}</p>}
        <button onClick={onEdit} className="mt-6 rounded-full bg-ink px-5 py-2.5 text-sm font-medium text-card hover:bg-ink-2">
          Change my request
        </button>
      </div>
    </main>
  );
}

function Credits({ trip }: { trip: TripView }) {
  return (
    <footer className="space-y-1 pt-2 text-center text-xs text-muted">
      {trip.rates && (
        <p>
          Prices converted at {formatDate(trip.rates.rate_date)} rates ·{" "}
          <a href={trip.rates.attribution_url} target="_blank" rel="noreferrer" className="underline">
            {trip.rates.attribution}
          </a>
        </p>
      )}
      <p>
        Map data © OpenStreetMap contributors (ODbL)
        {trip.city ? ` · city data from ${formatDate(trip.city.snapshot_date)}` : ""}
      </p>
    </footer>
  );
}

function Banner({
  tone,
  icon: Icon,
  title,
  children,
}: {
  tone: "coral" | "sun" | "sea";
  icon: typeof CircleAlert;
  title: string;
  children: React.ReactNode;
}) {
  const style = {
    coral: "border-coral/40 bg-coral-soft text-[#8f2f0d]",
    sun: "border-sun/50 bg-sun-soft text-[#6d4508]",
    sea: "border-sea/30 bg-sea-soft text-sea",
  }[tone];
  return (
    <div className={`flex gap-3 rounded-2xl border p-4 ${style}`}>
      <Icon className="mt-0.5 h-5 w-5 shrink-0" />
      <div className="text-sm">
        <p className="font-semibold">{title}</p>
        <p className="opacity-85">{children}</p>
      </div>
    </div>
  );
}

function Stat({ label, value, note }: { label: string; value: string; note: string }) {
  return (
    <div>
      <p className="font-mono text-[10px] uppercase tracking-widest text-muted">{label}</p>
      <p className="font-display text-2xl">{value}</p>
      <p className="text-[11px] text-muted">{note}</p>
    </div>
  );
}

function Centered({ children }: { children: React.ReactNode }) {
  return <main className="topo grid min-h-[calc(100vh-64px)] place-items-center px-4 text-muted">{children}</main>;
}

/** Credit for the timetables a transit suggestion comes from (open data licences ask for it). */
function TransitSource({ source }: { source: string | null }) {
  if (!source) return null;
  return <span className="text-[10px] text-muted/80">Timetables: {source}</span>;
}

function dayWalk(day: Day): number {
  return day.stops.reduce(
    (n, s) => n + (s.travel_mode && s.travel_mode !== "walk" ? 0 : (s.travel_minutes_from_previous ?? 0)),
    0,
  );
}

function clock(t: string): string {
  return t.slice(0, 5);
}

function formatDate(iso: string): string {
  return new Date(`${iso.slice(0, 10)}T12:00:00`).toLocaleDateString([], { month: "short", day: "numeric" });
}

function weekday(iso: string): string {
  return new Date(`${iso}T12:00:00`).toLocaleDateString([], { weekday: "short" });
}

function hostOf(url: string): string {
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return url;
  }
}
