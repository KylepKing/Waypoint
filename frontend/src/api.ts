// The backend's trip API (backend/api/trips.py), reached through /api (see vite.config.ts).

export type TripStatus = "queued" | "running" | "done" | "failed";

export interface TripAccepted {
  trip_id: string;
  status: TripStatus;
}

// GET /trips/{id}, as backend/api/schemas.py TripView describes it.

export interface Money {
  amount_minor: number;
  currency: string;
  display: string; // "€24.00"
  home: { amount_minor: number; currency: string; display: string } | null;
  text: string; // "€24.00 (≈ $26)"
}

export interface Place {
  id: string;
  name: string;
  category: "hotel" | "attraction" | "restaurant" | "venue";
  lat: number;
  lon: number;
  description: string | null;
  description_source: "wikivoyage" | "osm" | null;
  description_source_url: string | null; // Wikivoyage is CC BY-SA: link it wherever the text shows
}

export type StopFlag = "may_be_closed" | "hours_may_have_changed" | "hours_unconfirmed";

export interface Stop {
  sequence: number;
  place: Place;
  arrival: string; // "HH:MM:SS", local to the city
  departure: string;
  travel_minutes_from_previous: number | null;
  meal: string | null;
  verified: boolean;
  flag: StopFlag | null;
  flag_sources: string[];
  reasons: string[];
  price: Money | null;
}

export interface Day {
  date: string; // YYYY-MM-DD
  hotel: Place | null;
  stops: Stop[];
  hotel_price_per_night: Money | null;
}

export interface TripView {
  id: string;
  status: TripStatus;
  request: string;
  started_at: string | null;
  finished_at: string | null;
  outcome: "planned" | "infeasible" | "clarify" | "unsupported_city" | null;
  mode: "full" | "degraded" | "basic";
  failure_reason: string | null;
  walking_times: "real" | "estimated" | null;
  rates: { rate_date: string; attribution: string; attribution_url: string } | null;
  fallbacks: string[];
  question: string | null;
  explanation: string | null;
  binding_constraint: string | null;
  city: { slug: string; name: string; currency: string; snapshot_date: string } | null;
  constraints: {
    start_date: string;
    nights: number;
    travelers: number;
    budget: Money | null;
    interests: string[];
    must_include: string[];
  } | null;
  days: Day[];
}

export async function getTrip(tripId: string): Promise<TripView> {
  const response = await fetch(`/api/trips/${tripId}`);
  if (!response.ok) throw new ApiError(response.status, await errorText(response));
  return (await response.json()) as TripView;
}

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

/** Queue a trip. A repeat with the same `idempotencyKey` returns the trip already queued. */
export async function createTrip(request: string, idempotencyKey: string): Promise<TripAccepted> {
  const response = await fetch("/api/trips", {
    method: "POST",
    headers: { "Content-Type": "application/json", "Idempotency-Key": idempotencyKey },
    body: JSON.stringify({ request }),
  });
  if (!response.ok) {
    throw new ApiError(response.status, await errorText(response));
  }
  return (await response.json()) as TripAccepted;
}

async function errorText(response: Response): Promise<string> {
  try {
    const body = (await response.json()) as { detail?: unknown };
    if (typeof body.detail === "string") return body.detail;
  } catch {
    // not JSON
  }
  return response.status >= 500
    ? "The planner is unavailable right now. Please try again in a minute."
    : `Something went wrong (${response.status}).`;
}
