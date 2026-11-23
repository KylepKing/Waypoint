import { Bus, Car, Plane, Ship, TrainFront, type LucideIcon } from "lucide-react";

import type { TransferMode, TripTransfer } from "../api";
import { duration, MODE_LABEL, shortDate } from "./format";

export const MODE_ICON: Record<TransferMode, LucideIcon> = {
  rail: TrainFront,
  bus: Bus,
  car: Car,
  ferry: Ship,
  flight: Plane,
};

/** The travel between two cities of the trip: how, when (local clock times at each end), how
 * long and roughly what it costs. Every figure is a distance-based estimate, and says so. */
export function TransferCard({ transfer: t }: { transfer: TripTransfer }) {
  const Icon = MODE_ICON[t.mode];
  return (
    <section
      aria-label={`Travel from ${t.from_name} to ${t.to_name}`}
      className="flex gap-3 rounded-2xl border border-dashed border-sea/50 bg-sea-soft/60 p-3.5"
    >
      <span className="grid h-10 w-10 shrink-0 place-items-center rounded-xl bg-sea text-white">
        <Icon className="h-5 w-5" aria-hidden="true" />
      </span>
      <div className="min-w-0 flex-1">
        <p className="flex flex-wrap items-center gap-x-2 font-mono text-[11px] uppercase tracking-widest text-sea">
          <span>
            {MODE_LABEL[t.mode]} · {shortDate(t.date)}
          </span>
          {t.estimated && (
            <span className="rounded-md border border-sea/40 bg-card px-1.5 py-0.5 text-[10px] tracking-wider">estimated</span>
          )}
        </p>
        <p className="mt-0.5 font-semibold leading-snug">
          {t.from_name} → {t.to_name}
        </p>
        <p className="mt-0.5 text-sm text-ink-2">
          Leave <span className="font-mono">{t.depart.slice(0, 5)}</span>, arrive{" "}
          <span className="font-mono">{t.arrive.slice(0, 5)}</span> local time · about {duration(t.minutes)} door to door
          {t.price && <> · about {t.price.text} per traveler</>}
        </p>
        {t.estimated && (
          <p className="mt-1 text-xs text-muted">
            Estimated from the {Math.round(t.distance_km)} km between the cities, not a timetable: check times and fares
            before you book.
          </p>
        )}
      </div>
    </section>
  );
}

/** A compact form for the leg tabs: an icon and a duration. */
export function TransferHop({ transfer: t }: { transfer: TripTransfer }) {
  const Icon = MODE_ICON[t.mode];
  return (
    <span className="flex shrink-0 flex-col items-center justify-center px-1 font-mono text-[10px] text-muted">
      <Icon className="h-3.5 w-3.5 text-sea" aria-hidden="true" />
      <span>
        <span className="sr-only">{MODE_LABEL[t.mode]}, about </span>
        {duration(t.minutes)}
      </span>
    </span>
  );
}
