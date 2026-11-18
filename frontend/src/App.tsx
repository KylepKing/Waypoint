import { useState } from "react";

import type { TripAccepted } from "./api";
import { TopBar, type Screen } from "./components/TopBar";
import { RequestScreen } from "./screens/RequestScreen";

export function App() {
  const [trip, setTrip] = useState<TripAccepted | null>(null);
  const screen: Screen = trip ? "progress" : "request";

  return (
    <div className="min-h-screen">
      <TopBar screen={screen} onHome={() => setTrip(null)} />
      {trip === null ? (
        <RequestScreen onQueued={setTrip} />
      ) : (
        // The progress screen (live stage checklist from the event stream) comes in Phase 9.2.
        <main className="topo min-h-[calc(100vh-64px)] px-4 py-16 text-center">
          <p className="font-mono text-xs uppercase tracking-widest text-muted">Trip queued</p>
          <p className="mt-2 font-display text-3xl">{trip.trip_id}</p>
        </main>
      )}
    </div>
  );
}
