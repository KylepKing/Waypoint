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
  // How the traveler gets here: on foot, or a ride (taxi or rideshare) the plan pays for.
  // Optional for a backend from before rides.
  travel_mode?: "walk" | "ride" | "transit";
  // A walk over 15 minutes, or a planned ride: the ride's estimated time and fare (per car).
  ride?: { minutes: number; price: Money | null } | null;
  // Public transport there, from the city's timetables: taken, or offered for a long walk.
  transit?: {
    minutes: number; // door to door
    leave_at: string | null; // "HH:MM:SS", local
    summary: string; // "Streetcar 12, then Bus 57"
    fare: Money | null; // a typical fare per traveler: an estimate
    source: string | null; // the timetables' publishers
  } | null;
}

export interface Day {
  date: string; // YYYY-MM-DD
  hotel: Place | null;
  stops: Stop[];
  hotel_price_per_night: Money | null;
  leg_sequence?: number; // which leg (city) the day is in; absent on trips planned before legs
}

// --- multi-city trips (decision 13) ---

/** A city from the catalogue, as the public search and suggestion endpoints return it. */
export interface CityHit {
  geonames_id: number;
  name: string;
  region: string | null;
  country: string; // ISO 3166-1 alpha-2
  country_name: string;
  population: number;
}

export type PlaceHit = { kind: "country"; code: string; name: string } | ({ kind: "city" } & CityHit);

export type TransferMode = "rail" | "bus" | "car" | "ferry" | "flight";

export interface SuggestionView {
  geonames_id: number;
  name: string;
  region: string | null;
  reasons: string;
  nights: number;
  travel: { mode: TransferMode; minutes: number; from_name: string; price: Money | null } | null;
  day_trip_from: string | null;
  loaded: boolean; // Waypoint already has the city mapped
  matched: string[]; // the traveler's interests it matched
  sources: string[];
}

export interface SuggestionsView {
  nights_left: number;
  min: number;
  max: number;
  cities: SuggestionView[];
  country?: string; // assumed: the trip's country, for searching another city
}

export interface TripLeg {
  sequence: number;
  name: string;
  city: { slug: string; name: string; currency: string; snapshot_date: string } | null;
  start_date: string;
  nights: number;
  mode: "full" | "degraded" | "basic";
  walking_times: "real" | "estimated" | null;
  fallbacks: string[];
  budget: Money | null;
  note: string | null;
}

export interface TripTransfer {
  from_sequence: number;
  to_sequence: number;
  date: string;
  mode: TransferMode;
  depart: string; // "HH:MM:SS", local at the origin
  arrive: string; // "HH:MM:SS", local at the destination
  minutes: number;
  distance_km: number;
  price: Money | null; // per traveler
  estimated: boolean;
  from_name: string;
  to_name: string;
}

/** The trip card the home page sends (POST /trips `card`). */
export interface TripCard {
  country: string;
  cities: { geonames_id: number; nights: number | null }[];
  suggest_more: { min: number; max: number } | null;
  start_date: string;
  nights: number;
  travelers: number;
  budget_amount: number | null;
  budget_currency: string | null;
  budget_per: "total" | "person";
  interests: string[];
  notes: string;
  pace?: "relaxed" | "balanced" | "packed" | null; // null: read from the notes, else balanced
  rides?: boolean; // willing to pay for taxis or rideshares, out of the budget
}

export function searchPlaces(q: string): Promise<PlaceHit[]> {
  return getJson(`/api/places/search?${new URLSearchParams({ q, limit: "8" })}`);
}

export function getNotableCities(country: string): Promise<{ country: string; name: string; notable: CityHit[] }> {
  return getJson(`/api/countries/${encodeURIComponent(country)}/cities?notable=5`);
}

export function searchCountryCities(country: string, q: string): Promise<CityHit[]> {
  return getJson(`/api/countries/${encodeURIComponent(country)}/cities/search?${new URLSearchParams({ q, limit: "10" })}`);
}

export function getCountrySuggestions(
  country: string,
  options: { fixed: number[]; interests: string[]; nights: number; min: number; max: number },
): Promise<SuggestionsView> {
  const params = new URLSearchParams({
    fixed: options.fixed.join(","),
    interests: options.interests.join(","),
    nights: String(options.nights),
    min: String(options.min),
    max: String(options.max),
  });
  return getJson(`/api/countries/${encodeURIComponent(country)}/suggestions?${params}`);
}

export interface TripView {
  id: string;
  status: TripStatus;
  request: string;
  clarifications: { question: string; answer: string; at: string }[];
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  outcome: "planned" | "infeasible" | "clarify" | "suggest" | "unsupported_city" | null;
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
  // Multi-city (decision 13). Optional so a backend from before legs still renders as one city.
  legs?: TripLeg[];
  transfers?: TripTransfer[];
  suggestions?: SuggestionsView | null;
  card?: TripCard | null; // assumed: the card the trip was made from, when it had one
  // Thorough planning: an AI agent chose the searches. Optional for a backend from before it.
  agent?: boolean;
  // Set when the trip stopped ("clarify") to ask what the traveler likes: chips to pick from.
  // Sections: activities, food (what they like); nights, until (nights out); free (free time).
  question_options?: Partial<Record<"activities" | "food" | "nights" | "until" | "free", string[]>> | null;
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

/** Queue a trip. A repeat with the same `idempotencyKey` returns the trip already queued.
 * `agent` picks Thorough planning (an AI agent decides the searches); Standard otherwise. */
export async function createTrip(
  request: string,
  idempotencyKey: string,
  card?: TripCard,
  agent = false,
): Promise<TripAccepted> {
  const body = card ? { request: request || undefined, card, agent } : { request, agent };
  const response = await fetch("/api/trips", {
    method: "POST",
    headers: { "Content-Type": "application/json", "Idempotency-Key": idempotencyKey },
    body: JSON.stringify(body),
  });
  if (!response.ok) {
    throw new ApiError(response.status, await errorText(response));
  }
  return (await response.json()) as TripAccepted;
}

/** Answer the question a trip stopped at: the same trip is planned again with the answer. */
export async function answerTrip(
  tripId: string,
  answer: string,
  choices?: { geonames_id: number; nights: number }[],
): Promise<TripAccepted> {
  const response = await fetch(`/api/trips/${tripId}/answer`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(choices ? { answer: answer || undefined, choices } : { answer }),
  });
  if (!response.ok) throw new ApiError(response.status, await errorText(response));
  return (await response.json()) as TripAccepted;
}

export async function errorText(response: Response): Promise<string> {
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

// --- accounts and the dev portal (backend/api/auth.py) ---------------------------------------------

export interface Me {
  email: string;
  role: "admin";
}

/** Who is signed in, or null. */
export async function getMe(): Promise<Me | null> {
  const response = await fetch("/api/auth/me");
  if (response.status === 401) return null;
  if (!response.ok) throw new ApiError(response.status, await errorText(response));
  return (await response.json()) as Me;
}

/** Signs in. Resolves "code" when the password was right and the authenticator code is needed. */
export async function signIn(email: string, password: string, code?: string): Promise<Me | "code"> {
  const response = await fetch("/api/auth/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ email, password, code: code || null }),
  });
  if (response.ok) return (await response.json()) as Me;
  const message = await errorText(response);
  if (response.status === 401 && message === "code required") return "code";
  throw new ApiError(response.status, message);
}

export async function signOut(): Promise<void> {
  await fetch("/api/auth/logout", { method: "POST", headers: { "X-CSRF-Token": csrfToken() } });
}

export interface Overview {
  cities: Record<string, number>; // curated | on_demand -> how many
  trips_planned: number;
}

export async function getOverview(): Promise<Overview> {
  const response = await fetch("/api/admin/overview");
  if (!response.ok) throw new ApiError(response.status, await errorText(response));
  return (await response.json()) as Overview;
}

/** The readable CSRF cookie, repeated in a header on writes made while signed in. */
export function csrfToken(): string {
  const match = document.cookie.match(/(?:^|;\s*)waypoint_csrf=([^;]+)/);
  return match ? decodeURIComponent(match[1]) : "";
}

export interface CityStat {
  slug: string;
  name: string;
  country: string; // ISO 3166-1 alpha-2
  kind: "curated" | "on_demand";
  snapshot_date: string;
  walking_routes: boolean;
  places: number;
  with_hours: number;
  with_wikivoyage: number;
  embedded: number;
  trips_planned: number;
  last_planned_at: string | null;
}

export type Period = "7d" | "30d" | "all";

export interface Leaderboard {
  period: Period;
  trips_planned: number;
  leaders: { slug: string; name: string; country: string; trips: number }[];
  unmet: { city: string; requests: number; latest: string }[];
}

export async function getCities(): Promise<CityStat[]> {
  const response = await fetch("/api/admin/cities");
  if (!response.ok) throw new ApiError(response.status, await errorText(response));
  return (await response.json()) as CityStat[];
}

export async function getLeaderboard(period: Period): Promise<Leaderboard> {
  const response = await fetch(`/api/admin/leaderboard?period=${period}`);
  if (!response.ok) throw new ApiError(response.status, await errorText(response));
  return (await response.json()) as Leaderboard;
}

export interface Costs {
  recorded: Record<"week" | "month" | "year", { total_usd: number; by_purpose: Record<string, number> }>;
  openrouter: {
    available: boolean;
    problem: string | null;
    today_usd: number | null;
    week_usd: number | null;
    month_usd: number | null;
    total_usd: number | null;
    limit_usd: number | null;
    remaining_usd: number | null;
  };
  tavily: {
    available: boolean;
    problem: string | null;
    plan: string | null;
    credits_used: number | null;
    credits_limit: number | null;
    paygo_used_usd: number | null;
    paygo_limit_usd: number | null;
  };
  map_tiles: { requests_this_month: number; limit: number };
}

export async function getCosts(): Promise<Costs> {
  const response = await fetch("/api/admin/costs");
  if (!response.ok) throw new ApiError(response.status, await errorText(response));
  return (await response.json()) as Costs;
}

// --- build jobs (decision 12, part 5) ---

export interface CatalogHit {
  geonames_id: number;
  name: string;
  region: string | null;
  country: string;
  population: number;
  entry: string | null;
  loaded: boolean;
}

export type BuildMode = "curated" | "on_demand";

export interface Projection {
  cost_usd: [number, number];
  minutes: [number, number];
  disk_gb: [number, number];
  notes: string[];
}

export interface BuildEstimate {
  cities: number;
  concurrency: number;
  curated: Projection;
  on_demand: Projection;
}

export interface JobCity {
  id: string;
  geonames_id: number;
  name: string;
  country: string;
  slug: string | null;
  status: TripStatus;
  stage: string | null;
  error: string | null;
  summary: { places?: number; with_hours?: number; with_wikivoyage?: number; walking_routes?: boolean };
  started_at: string | null;
  finished_at: string | null;
}

export interface BuildEvent {
  job_city_id: string;
  at: string;
  stage: string;
  detail: string;
}

export interface BuildJob {
  id: string;
  created_at: string;
  created_by: string | null;
  mode: BuildMode;
  llm_descriptions: boolean;
  cities: JobCity[];
  events: BuildEvent[];
}

export async function getJson<T>(url: string): Promise<T> {
  const response = await fetch(url);
  if (!response.ok) throw new ApiError(response.status, await errorText(response));
  return (await response.json()) as T;
}

export function searchCatalog(q: string, country: string | null): Promise<CatalogHit[]> {
  const params = new URLSearchParams({ q, limit: "30" });
  if (country) params.set("country", country);
  return getJson(`/api/admin/catalog?${params}`);
}

export function getBuildEstimate(cities: number, llmDescriptions: boolean): Promise<BuildEstimate> {
  return getJson(`/api/admin/builds/estimate?cities=${cities}&llm_descriptions=${llmDescriptions}`);
}

export function getBuildJobs(): Promise<BuildJob[]> {
  return getJson("/api/admin/builds");
}

export function getBuildJob(id: string): Promise<BuildJob> {
  return getJson(`/api/admin/builds/${id}`);
}

export async function queueBuild(geonamesIds: number[], mode: BuildMode, llmDescriptions: boolean): Promise<BuildJob> {
  const response = await fetch("/api/admin/builds", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": csrfToken() },
    body: JSON.stringify({ geonames_ids: geonamesIds, mode, llm_descriptions: llmDescriptions }),
  });
  if (!response.ok) throw new ApiError(response.status, await errorText(response));
  return (await response.json()) as BuildJob;
}

export interface CatalogCountry {
  country: string;
  cities: number;
}

export function getCatalogCountries(): Promise<CatalogCountry[]> {
  return getJson("/api/admin/catalog/countries");
}

export async function retryBuildCity(jobCityId: string): Promise<BuildJob> {
  const response = await fetch(`/api/admin/builds/cities/${jobCityId}/retry`, {
    method: "POST",
    headers: { "X-CSRF-Token": csrfToken() },
  });
  if (!response.ok) throw new ApiError(response.status, await errorText(response));
  return (await response.json()) as BuildJob;
}
