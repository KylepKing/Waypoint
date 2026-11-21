import { useQuery } from "@tanstack/react-query";
import { Hammer, Receipt, type LucideIcon } from "lucide-react";

import { getOverview, type Me } from "../api";
import { CitiesSection } from "../portal/CitiesSection";
import { LeaderboardSection } from "../portal/LeaderboardSection";

// Sections still to come (decision 12): each arrives with its part.
const COMING: { title: string; detail: string; icon: LucideIcon; part: number }[] = [
  {
    title: "Costs",
    detail: "Spend this week, month and year by service, with live key balances.",
    icon: Receipt,
    part: 3,
  },
  {
    title: "Build jobs",
    detail: "Pick up to 10 cities and build them in parallel, with live progress.",
    icon: Hammer,
    part: 5,
  },
];

export function PortalScreen({ me }: { me: Me }) {
  const overview = useQuery({ queryKey: ["overview"], queryFn: getOverview });
  const cities = overview.data?.cities ?? {};
  return (
    <main className="topo min-h-[calc(100vh-64px)]">
      <section className="mx-auto max-w-[1080px] px-4 py-8 sm:px-6 lg:py-12">
        <p className="font-mono text-[11px] uppercase tracking-widest text-muted">Dev portal · {me.email}</p>
        <h2 className="mt-1 font-display text-4xl font-medium tracking-tight">Waypoint, behind the scenes</h2>

        <div className="mt-6 grid gap-3 sm:grid-cols-3">
          <Stat label="Curated cities" value={cities.curated} />
          <Stat label="On-demand cities" value={cities.on_demand} />
          <Stat label="Trips planned" value={overview.data?.trips_planned} />
        </div>
        {overview.isError && (
          <p role="alert" className="mt-3 rounded-xl bg-coral-soft px-3 py-2 text-sm text-coral">
            {overview.error.message}
          </p>
        )}

        <div className="mt-8 space-y-6">
          <LeaderboardSection />
          <CitiesSection />
        </div>

        <div className="mt-8 grid gap-3 sm:grid-cols-2">
          {COMING.map(({ title, detail, icon: Icon, part }) => (
            <div key={title} className="flex gap-3 rounded-2xl border border-dashed border-line bg-card/60 p-4">
              <span className="grid h-9 w-9 shrink-0 place-items-center rounded-xl bg-paper text-ink-2">
                <Icon className="h-[18px] w-[18px]" />
              </span>
              <div>
                <p className="font-semibold">{title}</p>
                <p className="text-sm text-muted">{detail}</p>
                <p className="mt-1 font-mono text-[11px] uppercase tracking-wider text-muted">Coming in part {part}</p>
              </div>
            </div>
          ))}
        </div>
      </section>
    </main>
  );
}

function Stat({ label, value }: { label: string; value: number | undefined }) {
  return (
    <div className="rounded-2xl border border-line bg-card p-4">
      <p className="font-mono text-[10px] uppercase tracking-widest text-muted">{label}</p>
      <p className="font-display text-3xl">{value ?? "–"}</p>
    </div>
  );
}
