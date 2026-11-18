// The backend's trip API (backend/api/trips.py), reached through /api (see vite.config.ts).

export type TripStatus = "queued" | "running" | "done" | "failed";

export interface TripAccepted {
  trip_id: string;
  status: TripStatus;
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
