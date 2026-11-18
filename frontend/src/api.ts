// The backend's trip API (backend/api/trips.py), reached through /api (see vite.config.ts).

export type TripStatus = "queued" | "running" | "done" | "failed";

export interface TripAccepted {
  trip_id: string;
  status: TripStatus;
}

/** The parts of GET /trips/{id} the screens read so far (backend/api/schemas.py TripView). */
export interface TripView {
  id: string;
  status: TripStatus;
  request: string;
  started_at: string | null;
  finished_at: string | null;
  outcome: "planned" | "infeasible" | "clarify" | "unsupported_city" | null;
  mode: "full" | "degraded" | "basic";
  failure_reason: string | null;
  question: string | null;
  explanation: string | null;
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
