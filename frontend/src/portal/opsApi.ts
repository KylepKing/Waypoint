// The dev portal's operations pages (decision 12, part 6): health, recent trips, evaluation runs,
// disk. Shapes match backend/api/ops.py.
import { getJson } from "../api";

export type CheckState = "ok" | "warn" | "down";

export interface HealthCheck {
  name: string;
  state: CheckState;
  detail: string;
  ms: number | null;
}

export interface QueueStat {
  name: string;
  waiting: number;
  running: number;
  stalled: number;
  oldest_wait_seconds: number | null;
}

export interface Health {
  checked_at: string;
  checks: HealthCheck[];
  queues: QueueStat[];
  workers_alive: number;
}

export interface TripRow {
  id: string;
  created_at: string;
  request: string;
  city: string | null;
  status: "queued" | "running" | "done" | "failed";
  outcome: string | null;
  mode: string;
  fallbacks: string[];
  cost_usd: number;
  seconds: number | null;
  stuck: boolean;
}

export interface TripDetail {
  trip: TripRow;
  failure_reason: string | null;
  question: string | null;
  stages: { at: string; stage: string; detail: string | null }[];
  calls: {
    purpose: string;
    model: string;
    prompt_tokens: number;
    completion_tokens: number;
    cost_usd: number;
    seconds: number;
  }[];
}

export interface EvalRun {
  name: string;
  finished_at: string;
  has_report: boolean;
  arms: {
    arm: string;
    cases: number;
    pass_rate: number | null;
    total_cost_usd: number | null;
    latency_p50_seconds: number | null;
    fallback_rate: number | null;
  }[];
}

export interface DiskItem {
  name: string;
  bytes: number;
}

export interface Disk {
  extracts: DiskItem[];
  graphs: DiskItem[];
  database_bytes: number;
  free_bytes: number | null;
  total_bytes: number | null;
}

export const getHealth = () => getJson<Health>("/api/admin/health");
export const getRecentTrips = () => getJson<TripRow[]>("/api/admin/trips?limit=30");
export const getTripDetail = (id: string) => getJson<TripDetail>(`/api/admin/trips/${id}`);
export const getEvalRuns = () => getJson<EvalRun[]>("/api/admin/evals");
export const getDisk = () => getJson<Disk>("/api/admin/disk");
export const evalReportUrl = (run: string) => `/api/admin/evals/${encodeURIComponent(run)}/report`;

export function bytes(n: number): string {
  if (n < 1024 ** 2) return `${Math.round(n / 1024)} KB`;
  if (n < 1024 ** 3) return `${Math.round(n / 1024 ** 2)} MB`;
  return `${(n / 1024 ** 3).toFixed(1)} GB`;
}

export function duration(seconds: number | null): string {
  if (seconds === null) return "–";
  if (seconds < 60) return `${seconds} s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} min ${seconds % 60} s`;
  return `${Math.floor(seconds / 3600)} h ${Math.floor((seconds % 3600) / 60)} min`;
}
