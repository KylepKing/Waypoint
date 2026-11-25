import { Footprints, Info } from "lucide-react";
import { Fragment, useRef } from "react";

import type { Day, TripLeg, TripTransfer } from "../api";
import { addDays, plural, shortDate } from "./format";
import { TransferHop } from "./TransferCard";

/** The leg (city) a day belongs to; days from before legs existed are all the first. */
export function legOf(day: Day): number {
  return day.leg_sequence ?? 1;
}

interface Props {
  legs: TripLeg[];
  transfers: TripTransfer[];
  current: number; // the leg sequence shown
  onLeg: (sequence: number) => void;
}

/** One tab per city of a multi-city trip, with the travel between them, and a line about the
 * city shown: its dates, nights and share of the budget. */
export function LegTabs({ legs, transfers, current, onLeg }: Props) {
  const tabs = useRef<(HTMLButtonElement | null)[]>([]);
  const index = Math.max(0, legs.findIndex((l) => l.sequence === current));
  const leg = legs[index];
  const go = (i: number) => {
    const next = legs[(i + legs.length) % legs.length];
    onLeg(next.sequence);
    tabs.current[(i + legs.length) % legs.length]?.focus();
  };
  return (
    <div className="space-y-2">
      <div
        role="tablist"
        aria-label="Cities on this trip"
        className="-mx-1 flex items-stretch overflow-x-auto px-1 pb-1"
        onKeyDown={(e) => {
          if (e.key === "ArrowRight") go(index + 1);
          else if (e.key === "ArrowLeft") go(index - 1);
          else if (e.key === "Home") go(0);
          else if (e.key === "End") go(legs.length - 1);
          else return;
          e.preventDefault();
        }}
      >
        {legs.map((l, i) => {
          const selected = l.sequence === current;
          const hop = transfers.find((t) => t.from_sequence === l.sequence);
          return (
            <Fragment key={l.sequence}>
              <button
                ref={(el) => {
                  tabs.current[i] = el;
                }}
                role="tab"
                aria-selected={selected}
                tabIndex={selected ? 0 : -1}
                onClick={() => onLeg(l.sequence)}
                className={`min-w-[120px] shrink-0 rounded-2xl border-2 px-3 py-2 text-left transition focus:outline-none focus-visible:ring-2 focus-visible:ring-sea focus-visible:ring-offset-2 ${
                  selected ? "border-ink bg-ink text-card" : "border-line bg-card hover:border-ink/40"
                }`}
              >
                <span className={`block font-mono text-[10px] uppercase tracking-widest ${selected ? "text-card/70" : "text-muted"}`}>
                  City {i + 1} of {legs.length}
                </span>
                <span className="block font-display text-lg leading-tight">{l.name}</span>
                <span className={`block text-[11px] ${selected ? "text-card/80" : "text-muted"}`}>
                  {shortDate(l.start_date)} · {plural(l.nights, "night")}
                </span>
              </button>
              {hop && i < legs.length - 1 && <TransferHop transfer={hop} />}
            </Fragment>
          );
        })}
      </div>
      {leg && (
        <p className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[13px] text-ink-2">
          <span>
            <span className="font-semibold">{leg.name}</span> · {shortDate(leg.start_date)} –{" "}
            {shortDate(addDays(leg.start_date, leg.nights))}
          </span>
          {leg.budget && <span className="text-muted">{leg.budget.text} of the budget</span>}
          {leg.walking_times === "estimated" && (
            <span className="inline-flex items-center gap-1 text-sea">
              <Footprints className="h-3.5 w-3.5" aria-hidden="true" /> walks estimated here
            </span>
          )}
          {leg.mode !== "full" && (
            <span className="rounded-md bg-sun-soft px-1.5 py-0.5 text-[11px] text-[#6d4508]">{leg.mode} plan</span>
          )}
          {leg.note && (
            <span className="inline-flex basis-full items-start gap-1 text-muted">
              <Info className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" /> {leg.note}
            </span>
          )}
        </p>
      )}
    </div>
  );
}
