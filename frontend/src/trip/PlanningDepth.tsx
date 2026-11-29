import { Check } from "lucide-react";
import { useState } from "react";

export type Depth = "standard" | "thorough";

const STORAGE_KEY = "waypoint.planningDepth";

const OPTIONS: { value: Depth; title: string; detail: string; price: string; later?: string }[] = [
  {
    value: "standard",
    title: "Standard",
    detail: "Searches each of your interests, plus food and places to stay.",
    price: "Free.",
  },
  {
    value: "thorough",
    title: "Thorough",
    detail: "An AI agent plans the searches and adapts to unusual requests.",
    price: "Free during the beta.",
    later: "It will be part of a paid plan later.",
  },
];

function readDepth(): Depth {
  try {
    return localStorage.getItem(STORAGE_KEY) === "thorough" ? "thorough" : "standard";
  } catch {
    return "standard";
  }
}

/** The traveler's planning depth, remembered between visits where the browser allows it. */
export function usePlanningDepth(): [Depth, (d: Depth) => void] {
  const [depth, setDepth] = useState<Depth>(readDepth);
  const set = (d: Depth) => {
    setDepth(d);
    try {
      localStorage.setItem(STORAGE_KEY, d);
    } catch {
      // Storage blocked: the choice still holds for this page.
    }
  };
  return [depth, set];
}

/** Standard or Thorough planning: two radio options, with what each costs in plain view. */
export function PlanningDepth({ id, value, onChange }: { id: string; value: Depth; onChange: (d: Depth) => void }) {
  return (
    <fieldset>
      <legend id={`${id}-label`} className="mb-1.5 font-mono text-[10px] uppercase tracking-[.12em] text-muted">
        Planning
      </legend>
      <div className="grid gap-2 sm:grid-cols-2">
        {OPTIONS.map((o) => {
          const on = value === o.value;
          return (
            <label
              key={o.value}
              className={`relative flex cursor-pointer gap-2.5 rounded-2xl border p-3 text-left transition has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-sea has-[:focus-visible]:ring-offset-2 ${
                on ? "border-ink bg-card" : "border-line bg-paper/60 hover:border-ink-2"
              }`}
            >
              <input
                type="radio"
                name={id}
                value={o.value}
                checked={on}
                onChange={() => onChange(o.value)}
                className="sr-only"
              />
              <span
                aria-hidden="true"
                className={`mt-0.5 grid h-4 w-4 shrink-0 place-items-center rounded-full border ${
                  on ? "border-ink bg-ink text-card" : "border-line bg-card"
                }`}
              >
                {on && <Check className="h-2.5 w-2.5" strokeWidth={3} />}
              </span>
              <span className="min-w-0 text-[12.5px] leading-snug">
                <span className="block text-sm font-semibold text-ink">{o.title}</span>
                <span className="block text-ink-2">{o.detail}</span>
                <span className="mt-1 block text-ink-2">
                  <span className="font-medium">{o.price}</span>
                  {o.later && <span className="block text-[#8a5a12]">{o.later}</span>}
                </span>
              </span>
            </label>
          );
        })}
      </div>
    </fieldset>
  );
}
