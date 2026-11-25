// Small text helpers shared by the trip card, the suggestions panel and the itinerary.

import type { TransferMode } from "../api";

/** Lower case without accents, for matching names: "São Paulo" and "sao paulo" are the same. */
export function fold(text: string): string {
  return text.normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase().trim();
}

/** 165 -> "2 h 45", 40 -> "40 min". */
export function duration(minutes: number): string {
  if (minutes < 60) return `${minutes} min`;
  const h = Math.floor(minutes / 60);
  const m = minutes % 60;
  return m === 0 ? `${h} h` : `${h} h ${String(m).padStart(2, "0")}`;
}

export const MODE_LABEL: Record<TransferMode, string> = {
  rail: "Train",
  bus: "Bus",
  car: "Car",
  ferry: "Ferry",
  flight: "Flight",
};

export function plural(n: number, word: string): string {
  return `${n} ${word}${n === 1 ? "" : "s"}`;
}

export function shortDate(iso: string): string {
  return new Date(`${iso.slice(0, 10)}T12:00:00`).toLocaleDateString([], { month: "short", day: "numeric" });
}

/** The ISO date `days` after `iso`. */
export function addDays(iso: string, days: number): string {
  const d = new Date(`${iso.slice(0, 10)}T12:00:00`);
  d.setDate(d.getDate() + days);
  return localIso(d);
}

export function localIso(d: Date): string {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

/** Nights for each ticked city: ones the traveler set stay; the rest share what's left evenly,
 * earlier cities taking the odd night. A city can come out with 0 when too few nights remain;
 * the card shows that as a problem rather than hiding it. */
export function splitNights(total: number, chosen: (number | null)[]): number[] {
  const fixed = chosen.reduce<number>((n, c) => n + (c ?? 0), 0);
  const auto = chosen.filter((c) => c === null).length;
  const left = Math.max(0, total - fixed);
  const base = auto ? Math.floor(left / auto) : 0;
  let extra = auto ? left % auto : 0;
  return chosen.map((c) => {
    if (c !== null) return c;
    const n = base + (extra > 0 ? 1 : 0);
    extra -= 1;
    return n;
  });
}
