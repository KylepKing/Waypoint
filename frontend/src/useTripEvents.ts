import { useEffect, useState } from "react";

// The trip's progress stream (backend/api/events.py): one named event per stage the worker
// passes, then `end`. A stage can send several (verification and solving repeat when the agent
// re-solves). EventSource reconnects by itself, resuming after the last id it saw.

export const EVENT_TYPES = [
  "parsed",
  "building",
  "retrieved",
  "verified",
  "solved",
  "rendered",
  "suggested", // multi-city: cities were suggested for the open slots ("4 cities suggested")
  "transfers", // multi-city: travel between two legs ("Tokyo → Kyoto: rail, about 2 h 15, estimated")
  "degraded",
  "failed",
] as const;
export type EventType = (typeof EVENT_TYPES)[number];

export interface TripEvent {
  seq: number;
  type: EventType;
  detail: string;
  at: string;
}

export interface TripEnd {
  status: "done" | "failed" | "gone";
  outcome: "planned" | "infeasible" | "clarify" | "suggest" | "unsupported_city" | null;
  mode: "full" | "degraded" | "basic" | null;
}

/** `round` goes up each time the traveler answers a question: the stream ended there, and the
 * same trip is planned again. */
export function useTripEvents(tripId: string, round = 0) {
  const [events, setEvents] = useState<TripEvent[]>([]);
  const [end, setEnd] = useState<TripEnd | null>(null);
  const [connected, setConnected] = useState(false);

  useEffect(() => {
    setEvents([]);
    setEnd(null);
    const source = new EventSource(`/api/trips/${tripId}/events`);
    source.onopen = () => setConnected(true);
    source.onerror = () => setConnected(false); // the browser retries on its own
    const onEvent = (message: MessageEvent<string>) => {
      const event = JSON.parse(message.data) as TripEvent;
      setEvents((seen) => (seen.some((e) => e.seq === event.seq) ? seen : [...seen, event]));
    };
    for (const type of EVENT_TYPES) source.addEventListener(type, onEvent);
    source.addEventListener("end", (message: MessageEvent<string>) => {
      setEnd(JSON.parse(message.data) as TripEnd);
      source.close();
    });
    return () => source.close();
  }, [tripId, round]);

  return { events, end, connected };
}
