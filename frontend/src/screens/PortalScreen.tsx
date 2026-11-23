import { useQuery } from "@tanstack/react-query";

import { getOverview, type Me } from "../api";
import { BuildsSection } from "../portal/BuildsSection";
import { CitiesSection } from "../portal/CitiesSection";
import { CostsSection } from "../portal/CostsSection";
import { DiskSection } from "../portal/DiskSection";
import { EvalsSection } from "../portal/EvalsSection";
import { HealthSection } from "../portal/HealthSection";
import { LeaderboardSection } from "../portal/LeaderboardSection";
import { TripsSection } from "../portal/TripsSection";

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
          <HealthSection />
          <LeaderboardSection />
          <CitiesSection />
          <BuildsSection />
          <TripsSection />
          <CostsSection />
          <EvalsSection />
          <DiskSection />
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
