import { useMutation, useQuery } from "@tanstack/react-query";
import {
  ArrowRight,
  Building2,
  Check,
  Feather,
  MessageCircleQuestion,
  Quote,
  Route,
  ScanText,
  ShieldCheck,
  Sparkles,
  Telescope,
  TrainFront,
  TriangleAlert,
  X,
  type LucideIcon,
} from "lucide-react";
import { useEffect, useRef, useState } from "react";

import { answerTrip, getTrip } from "../api";
import { SuggestionsPanel } from "../trip/SuggestionsPanel";
import { useTripEvents, type EventType, type TripEvent } from "../useTripEvents";

type StageKey = Exclude<EventType, "degraded" | "failed">;
type StageStatus = "pending" | "active" | "done" | "degraded" | "failed";

const STAGES: { key: StageKey; label: string; icon: LucideIcon; desc: string }[] = [
  { key: "parsed", label: "Read your request", icon: ScanText, desc: "Turning your words into constraints" },
  { key: "suggested", label: "Suggest cities", icon: Sparkles, desc: "Cities that fit the open nights" },
  { key: "building", label: "Map the city", icon: Building2, desc: "Gathering places, hours and descriptions" },
  { key: "retrieved", label: "Find places", icon: Telescope, desc: "Searching by meaning and location" },
  { key: "verified", label: "Check live", icon: ShieldCheck, desc: "Current hours and closures, on the web" },
  { key: "solved", label: "Plan the days", icon: Route, desc: "Stay area, daily routes and budget" },
  { key: "transfers", label: "Join the cities", icon: TrainFront, desc: "Travel between cities, estimated" },
  { key: "rendered", label: "Write it up", icon: Feather, desc: "The note that explains the plan" },
];
// Stages only some trips pass through: shown once they send an event.
const OPTIONAL: StageKey[] = ["building", "suggested", "transfers"];

interface Props {
  tripId: string;
  onOpen: () => void;
  onEdit: (request: string) => void; // back to the request screen with the trip's text
}

export function ProgressScreen({ tripId, onOpen, onEdit }: Props) {
  const [round, setRound] = useState(0); // answers given on this page
  const { events, end, connected } = useTripEvents(tripId, round);
  // The trip itself: its text now, its start time once the first stage arrives (the worker has
  // picked it up; fetched while queued, it has none, and the timer needs it), its outcome (question,
  // failure) once the stream ends.
  const current = end === null ? sinceLastQuestion(events) : events;
  const started = current.length > 0;
  const trip = useQuery({
    queryKey: ["trip", tripId, round, started, end?.status],
    queryFn: () => getTrip(tripId),
    // While it waits in line, check every few seconds for a planner picking it up.
    refetchInterval: (q) => (q.state.data?.status === "queued" ? 3000 : false),
  });
  // Waiting for a planner: no stage is running yet, so none is shown as running.
  const queued = trip.data?.status === "queued" && !started && end === null;
  const request = trip.data?.request ?? "";
  const edit = () => onEdit(request);
  const elapsed = useElapsed(trip.data?.started_at ?? null, trip.data?.finished_at ?? null);
  const waitingSince = trip.data?.clarifications.at(-1)?.at ?? trip.data?.created_at ?? null;
  const elapsedQueued = useElapsed(queued ? waitingSince : null, null);
  const stages = stageStatuses(current, end !== null || queued);
  const feed = useRef<HTMLDivElement>(null);
  useEffect(() => {
    feed.current?.scrollTo({ top: feed.current.scrollHeight }); // returns a Promise in new browsers
  }, [events.length]);

  return (
    <main className="topo min-h-[calc(100vh-64px)]">
      <section className="mx-auto max-w-[1180px] px-4 py-8 sm:px-6 lg:py-12">
        <div className="flex flex-wrap items-end justify-between gap-4">
          <div>
            <p className="font-mono text-[11px] uppercase tracking-widest text-muted">
              Trip <span className="text-ink">{tripId.slice(0, 8)}</span>
              {trip.data?.agent && <span className="text-sea"> · Thorough planning</span>}
            </p>
            <h2 className="mt-1 font-display text-4xl font-medium tracking-tight sm:text-5xl">
              {end?.outcome === "clarify" ? (
                "One question first."
              ) : end?.outcome === "suggest" ? (
                "Choose your cities."
              ) : queued ? (
                <>
                  Waiting for a planner<span className="animate-pulse">…</span>
                </>
              ) : end === null ? (
                <>
                  Plotting your route<span className="animate-pulse">…</span>
                </>
              ) : (
                "Route plotted."
              )}
            </h2>
          </div>
          <span className="rounded-full border border-line bg-card px-3 py-1.5 font-mono text-sm tabular-nums">
            {formatElapsed(elapsed)}
          </span>
        </div>

        {queued && (
          <p role="status" className="mt-4 rounded-xl bg-sun-soft px-3 py-2 text-sm text-[#8a5a12]">
            {elapsedQueued > 60
              ? "Still in line: every planner is busy or offline. Your trip starts as soon as one is free."
              : "Your trip is next in line; planning starts as soon as a planner picks it up."}
          </p>
        )}

        <div className="mt-6 flex gap-3 rounded-2xl border border-line bg-card/80 p-4">
          <Quote className="mt-0.5 h-5 w-5 shrink-0 text-coral" />
          <div className="min-w-0">
            <p className="font-display text-lg leading-snug text-ink-2">{request || "…"}</p>
            {trip.data?.clarifications.map((c) => (
              <p key={c.at} className="mt-2 text-sm text-ink-2">
                <span className="text-muted">{c.question}</span> <span className="font-medium">{c.answer}</span>
              </p>
            ))}
          </div>
        </div>

        <div className="mt-8 grid gap-6 lg:grid-cols-[1fr_1.05fr]">
          <ol className="relative rounded-[28px] border border-line bg-card p-5 sm:p-7">
            {stages.map(({ stage, status, summary }, i) => (
              <StageRow key={stage.key} stage={stage} status={status} summary={summary} last={i === stages.length - 1} />
            ))}
          </ol>

          <div className="flex flex-col gap-4">
            <div className="flex-1 rounded-[28px] border border-line bg-card p-5">
              <div className="mb-3 flex items-center justify-between">
                <h3 className="flex items-center gap-2 font-semibold">
                  <span className="relative flex h-2.5 w-2.5">
                    {end === null && (
                      <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-coral opacity-60" />
                    )}
                    <span className={`relative inline-flex h-2.5 w-2.5 rounded-full ${end ? "bg-moss" : "bg-coral"}`} />
                  </span>
                  Planner activity
                </h3>
                <span className="font-mono text-[11px] text-muted">{events.length} steps</span>
              </div>
              <div ref={feed} className="max-h-[330px] space-y-1.5 overflow-y-auto pr-1">
                {events.map((e) => (
                  <div key={e.seq} className="flex items-start gap-2.5 rounded-lg px-2 py-1.5 text-sm">
                    <span className={`mt-1 h-2 w-2 shrink-0 rounded-full ${dotFor(e.type)}`} />
                    <span className="min-w-0 flex-1 break-words text-ink-2">
                      {e.type === "parsed" ? parsedSummary(e.detail) : e.detail}
                    </span>
                    <span className="shrink-0 font-mono text-[10px] text-muted">
                      {new Date(e.at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" })}
                    </span>
                  </div>
                ))}
                {events.length === 0 && (
                  <p className="py-8 text-center text-sm text-muted">
                    {connected ? "Waiting for the planner to pick up your trip…" : "Connecting…"}
                  </p>
                )}
              </div>
            </div>

            {end !== null && (
              <Finished
                end={end}
                trip={trip.data}
                loading={trip.isFetching}
                onOpen={onOpen}
                onEdit={edit}
                onAnswered={() => setRound((r) => r + 1)}
              />
            )}
          </div>
        </div>
      </section>
    </main>
  );
}

function Finished({
  end,
  trip,
  loading,
  onOpen,
  onEdit,
  onAnswered,
}: {
  end: NonNullable<ReturnType<typeof useTripEvents>["end"]>;
  trip: Awaited<ReturnType<typeof getTrip>> | undefined;
  loading: boolean;
  onOpen: () => void;
  onEdit: () => void;
  onAnswered: () => void;
}) {
  if (end.outcome === "clarify") {
    return (
      <Question
        tripId={trip?.id}
        question={loading ? null : (trip?.question ?? null)}
        options={loading ? null : (trip?.question_options ?? null)}
        onAnswered={onAnswered}
        onEdit={onEdit}
      />
    );
  }
  if (end.outcome === "suggest") {
    return <SuggestionsPanel trip={trip} loading={loading} onAnswered={onAnswered} onEdit={onEdit} />;
  }
  if (end.status !== "done" || end.outcome === "unsupported_city") {
    return (
      <div className="rounded-[22px] border border-coral bg-coral-soft p-4">
        <p className="text-sm text-ink">
          <span className="font-semibold">We couldn't plan this trip.</span>{" "}
          {trip?.failure_reason ?? (end.status === "gone" ? "The trip no longer exists." : "")}
        </p>
        <button onClick={onEdit} className="mt-3 rounded-full bg-ink px-4 py-2 text-sm font-medium text-card hover:bg-ink-2">
          Try again
        </button>
      </div>
    );
  }
  const note =
    end.outcome === "infeasible"
      ? "Nothing fits every constraint; see what's in the way."
      : end.mode === "basic"
        ? "A basic plan: the full pipeline couldn't finish."
        : end.mode === "degraded"
          ? "Some steps were skipped; the itinerary says which."
          : "Every stop is checked against its opening hours.";
  return (
    <div className="flex items-center justify-between gap-3 rounded-[22px] border border-ink bg-ink/95 p-4 text-card">
      <p className="text-sm">
        <span className="font-semibold">{end.outcome === "infeasible" ? "Done." : "Plan ready."}</span>{" "}
        <span className="text-card/70">{note}</span>
      </p>
      <button
        onClick={onOpen}
        className="inline-flex shrink-0 items-center gap-2 rounded-full bg-coral px-4 py-2 text-sm font-medium text-white hover:bg-[#c94c21]"
      >
        Open itinerary <ArrowRight className="h-4 w-4" />
      </button>
    </div>
  );
}

/** The planner's question, answered right here: the same trip carries on with the answer. */
function Question({
  tripId,
  question,
  options,
  onAnswered,
  onEdit,
}: {
  tripId: string | undefined;
  question: string | null;
  options: QuestionOptions | null;
  onAnswered: () => void;
  onEdit: () => void;
}) {
  if (options) {
    return <Preferences tripId={tripId} question={question} options={options} onAnswered={onAnswered} onEdit={onEdit} />;
  }
  return <FreeAnswer tripId={tripId} question={question} onAnswered={onAnswered} onEdit={onEdit} />;
}

type QuestionOptions = NonNullable<Awaited<ReturnType<typeof getTrip>>["question_options"]>;

const SURPRISE = "No particular preferences, surprise me.";

/** The planner's questions before planning, each a section of chips when asked: what the traveler
 * likes (activities, food), nights out (how many, until when) and free time, plus words. The answer
 * goes back as one line of text, e.g. "Activities: Live music. Going out: Two nights, until
 * Midnight. Free time: Late afternoons. No spicy food." */
function Preferences({
  tripId,
  question,
  options,
  onAnswered,
  onEdit,
}: {
  tripId: string | undefined;
  question: string | null;
  options: QuestionOptions;
  onAnswered: () => void;
  onEdit: () => void;
}) {
  const [activities, setActivities] = useState<string[]>([]);
  const [food, setFood] = useState<string[]>([]);
  const [nights, setNights] = useState<string[]>([]);
  const [until, setUntil] = useState<string[]>([]);
  const [free, setFree] = useState<string[]>([]);
  const [extra, setExtra] = useState("");
  const send = useMutation({
    mutationFn: (answer: string) => answerTrip(tripId ?? "", answer),
    onSuccess: onAnswered,
  });
  const compose = () => {
    const parts: string[] = [];
    if (activities.length) parts.push(`Activities: ${activities.join(", ")}.`);
    if (food.length) parts.push(`Food: ${food.join(", ")}.`);
    if (nights.length || until.length)
      parts.push(`Going out: ${[...nights, ...until.map((u) => `until ${u}`)].join(", ")}.`);
    if (free.length) parts.push(`Free time: ${free.join(", ")}.`);
    const words = extra.trim();
    if (words) parts.push(/[.!?]$/.test(words) ? words : `${words}.`);
    return parts.join(" ");
  };
  const canSend = tripId !== undefined && !send.isPending;
  const picked = [activities, food, nights, until, free].some((p) => p.length > 0);
  const ready = canSend && (picked || extra.trim() !== "");
  return (
    <form
      className="rounded-[22px] border border-sun bg-sun-soft p-4"
      onSubmit={(e) => {
        e.preventDefault();
        if (ready) send.mutate(compose());
      }}
    >
      <p className="flex items-start gap-2 text-sm font-medium text-ink">
        <MessageCircleQuestion className="mt-0.5 h-4 w-4 shrink-0 text-[#8a5a12]" aria-hidden="true" />
        {question ?? "…"}
      </p>
      <ChipGroup id="answer-activities" label="Activities" options={options.activities ?? []} picked={activities} setPicked={setActivities} />
      <ChipGroup id="answer-food" label="Food" options={options.food ?? []} picked={food} setPicked={setFood} />
      <ChipGroup id="answer-nights" label="Nights out" options={options.nights ?? []} picked={nights} setPicked={setNights} single />
      <ChipGroup id="answer-until" label="Until" options={options.until ?? []} picked={until} setPicked={setUntil} single />
      <ChipGroup id="answer-free" label="Keep free" options={options.free ?? []} picked={free} setPicked={setFree} />
      <label htmlFor="trip-answer" className="mt-3 block font-mono text-[10px] uppercase tracking-[.12em] text-muted">
        Anything else?
      </label>
      <input
        id="trip-answer"
        value={extra}
        maxLength={1000}
        onChange={(e) => setExtra(e.target.value)}
        placeholder="e.g. 'no seafood', 'wheelchair friendly'"
        className="mt-1 w-full rounded-full border border-line bg-card px-4 py-2 text-sm focus:border-ink focus:outline-none focus-visible:ring-2 focus-visible:ring-sea"
      />
      <div className="mt-3 flex flex-wrap items-center gap-2">
        <button
          type="submit"
          disabled={!ready}
          className="rounded-full bg-ink px-4 py-2 text-sm font-medium text-card hover:bg-ink-2 focus:outline-none focus-visible:ring-2 focus-visible:ring-sea focus-visible:ring-offset-2 disabled:opacity-40"
        >
          {send.isPending ? "Sending…" : "Send answer"}
        </button>
        <button
          type="button"
          disabled={!canSend}
          onClick={() => send.mutate(SURPRISE)}
          className="inline-flex items-center gap-1.5 rounded-full border border-line bg-card px-4 py-2 text-sm text-ink-2 hover:border-ink-2 focus:outline-none focus-visible:ring-2 focus-visible:ring-sea focus-visible:ring-offset-2 disabled:opacity-40"
        >
          <Sparkles className="h-3.5 w-3.5" aria-hidden="true" />
          {options.activities ? "Surprise me" : "No preference"}
        </button>
      </div>
      {send.isError && (
        <p role="alert" className="mt-2 text-sm text-coral">
          {send.error.message}
        </p>
      )}
      <button type="button" onClick={onEdit} className="mt-2 text-xs text-muted underline hover:text-ink">
        Rewrite the whole request instead
      </button>
    </form>
  );
}

function ChipGroup({
  id,
  label,
  options,
  picked,
  setPicked,
  single = false,
}: {
  id: string;
  label: string;
  options: string[];
  picked: string[];
  setPicked: (f: (all: string[]) => string[]) => void;
  single?: boolean; // one choice at most: picking another replaces it
}) {
  if (options.length === 0) return null;
  return (
    <div className="mt-3">
      <span id={id} className="font-mono text-[10px] uppercase tracking-[.12em] text-muted">
        {label}
      </span>
      <div role="group" aria-labelledby={id} className="mt-1 flex flex-wrap gap-1.5">
        {options.map((name) => {
          const on = picked.includes(name);
          return (
            <button
              key={name}
              type="button"
              aria-pressed={on}
              onClick={() =>
                setPicked((all) => (all.includes(name) ? all.filter((x) => x !== name) : single ? [name] : [...all, name]))
              }
              className={`inline-flex items-center gap-1 rounded-full border px-2.5 py-1 text-[12.5px] focus:outline-none focus-visible:ring-2 focus-visible:ring-sea focus-visible:ring-offset-2 ${
                on ? "border-ink bg-ink text-card" : "border-line bg-card text-ink-2 hover:border-ink-2"
              }`}
            >
              {on && <Check className="h-3 w-3" aria-hidden="true" />}
              {name}
            </button>
          );
        })}
      </div>
    </div>
  );
}

/** A question answered in words. */
function FreeAnswer({
  tripId,
  question,
  onAnswered,
  onEdit,
}: {
  tripId: string | undefined;
  question: string | null;
  onAnswered: () => void;
  onEdit: () => void;
}) {
  const [answer, setAnswer] = useState("");
  const send = useMutation({
    mutationFn: () => answerTrip(tripId ?? "", answer.trim()),
    onSuccess: onAnswered,
  });
  const ready = answer.trim() !== "" && tripId !== undefined && !send.isPending;
  return (
    <form
      className="rounded-[22px] border border-sun bg-sun-soft p-4"
      onSubmit={(e) => {
        e.preventDefault();
        if (ready) send.mutate();
      }}
    >
      <label htmlFor="trip-answer" className="flex items-start gap-2 text-sm font-medium text-ink">
        <MessageCircleQuestion className="mt-0.5 h-4 w-4 shrink-0 text-[#8a5a12]" />
        {question ?? "…"}
      </label>
      <div className="mt-3 flex flex-wrap gap-2">
        <input
          id="trip-answer"
          autoFocus
          value={answer}
          maxLength={1000}
          onChange={(e) => setAnswer(e.target.value)}
          placeholder="Type your answer"
          className="min-w-0 flex-1 rounded-full border border-line bg-card px-4 py-2 text-sm focus:border-ink focus:outline-none"
        />
        <button
          type="submit"
          disabled={!ready}
          className="rounded-full bg-ink px-4 py-2 text-sm font-medium text-card hover:bg-ink-2 disabled:opacity-40"
        >
          {send.isPending ? "Sending…" : "Send answer"}
        </button>
      </div>
      {send.isError && (
        <p role="alert" className="mt-2 text-sm text-coral">
          {send.error.message}
        </p>
      )}
      <button type="button" onClick={onEdit} className="mt-2 text-xs text-muted underline hover:text-ink">
        Rewrite the whole request instead
      </button>
    </form>
  );
}

/** A trip planned again after an answer starts its stages over: only what came after the question
 * (or the cities suggested for the traveler to choose from). */
function sinceLastQuestion(events: TripEvent[]): TripEvent[] {
  const asked = events
    .map((e) => (e.type === "parsed" && e.detail.startsWith("needs clarification")) || e.type === "suggested")
    .lastIndexOf(true);
  return events.slice(asked + 1);
}

function StageRow({
  stage,
  status,
  summary,
  last,
}: {
  stage: (typeof STAGES)[number];
  status: StageStatus;
  summary: string | undefined;
  last: boolean;
}) {
  const Icon =
    status === "done" ? Check : status === "failed" ? X : status === "degraded" ? TriangleAlert : stage.icon;
  const node = {
    pending: "border-line bg-paper text-muted",
    active: "border-coral bg-coral text-white",
    done: "border-ink bg-ink text-card",
    degraded: "border-sun bg-sun text-white",
    failed: "border-coral bg-coral-soft text-coral",
  }[status];
  const badge = {
    pending: "bg-paper text-muted",
    active: "bg-coral-soft text-coral",
    done: "bg-moss-soft text-moss",
    degraded: "bg-sun-soft text-[#8a5a12]",
    failed: "bg-coral-soft text-coral",
  }[status];
  return (
    <li className="relative flex gap-4 pb-7 last:pb-0">
      {!last && (
        <div
          className={`absolute bottom-1 left-[19px] top-11 w-0.5 ${
            status === "done" || status === "degraded" ? "bg-ink" : "border-l-2 border-dotted border-line"
          }`}
        />
      )}
      <div className={`relative z-10 grid h-10 w-10 shrink-0 place-items-center rounded-full border-2 transition-all duration-300 ${node}`}>
        {status === "active" && <span className="absolute inset-0 animate-ping rounded-full bg-coral opacity-40" />}
        <Icon className="relative h-[18px] w-[18px]" />
      </div>
      <div className="min-w-0 flex-1 pt-1">
        <div className="flex items-center gap-2">
          <h3 className={`font-semibold ${status === "pending" ? "text-muted" : "text-ink"}`}>{stage.label}</h3>
          <span className={`rounded-full px-2 py-0.5 font-mono text-[10px] uppercase tracking-wider ${badge}`}>
            {status === "active" ? "running" : status}
          </span>
        </div>
        <p className="mt-0.5 break-words text-sm text-muted">{summary ?? stage.desc}</p>
      </div>
    </li>
  );
}

/** Each stage's status and latest detail. A stage is done once it has sent an event; the first
 * stage without one is running (until the trip ends). "Map the city" shows only when a city is
 * being built. A degradation marks the stage it came after; a failure, the stage that was running. */
function stageStatuses(events: TripEvent[], ended: boolean) {
  const seen = new Set(events.map((e) => e.type));
  const shown = STAGES.filter((s) => !OPTIONAL.includes(s.key) || seen.has(s.key));
  const latest = new Map<StageKey, string>();
  const troubled = new Map<StageKey, StageStatus>();
  let current: StageKey | null = null;
  let failed = false;
  for (const e of events) {
    if (e.type === "degraded" || e.type === "failed") {
      if (e.type === "failed") failed = true;
      if (current) troubled.set(current, e.type === "failed" ? "failed" : "degraded");
      continue;
    }
    latest.set(e.type, e.type === "parsed" ? parsedSummary(e.detail) : e.detail);
    current = e.type;
  }
  let runningGiven = false;
  return shown.map((stage) => {
    let status: StageStatus = troubled.get(stage.key) ?? (latest.has(stage.key) ? "done" : "pending");
    if (status === "pending" && !runningGiven && !ended && !failed) {
      status = "active";
      runningGiven = true;
    }
    return { stage, status, summary: latest.get(stage.key) };
  });
}

function dotFor(type: EventType): string {
  return type === "degraded"
    ? "bg-sun"
    : type === "failed"
      ? "bg-coral"
      : type === "building" || type === "suggested" || type === "transfers"
        ? "bg-sea"
        : "bg-ink";
}

/** Seconds since the worker started the trip, until it finished (0 while it's still queued). */
function useElapsed(startedAt: string | null, finishedAt: string | null): number {
  const [now, setNow] = useState(Date.now());
  const running = startedAt !== null && finishedAt === null;
  useEffect(() => {
    if (!running) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [running]);
  if (startedAt === null) return 0;
  const until = finishedAt === null ? now : Date.parse(finishedAt);
  return Math.max(0, Math.floor((until - Date.parse(startedAt)) / 1000));
}

/** The parse stage reports the constraints as JSON: "Lisbon · 3 nights from Jun 4" reads better. */
function parsedSummary(detail: string): string {
  try {
    const c = JSON.parse(detail) as { city?: string; nights?: number; start_date?: string };
    const when = c.start_date
      ? ` from ${new Date(`${c.start_date}T12:00:00`).toLocaleDateString([], { month: "short", day: "numeric" })}`
      : "";
    const nights = c.nights ? ` · ${c.nights} night${c.nights === 1 ? "" : "s"}${when}` : "";
    return c.city ? `${c.city}${nights}` : detail;
  } catch {
    return detail; // a question or a note, not constraints
  }
}

function formatElapsed(seconds: number): string {
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}
