import { useState } from "react";

import { TopBar, type Screen } from "./components/TopBar";
import { ProgressScreen } from "./screens/ProgressScreen";
import { RequestScreen } from "./screens/RequestScreen";

// The trip being followed lives in the URL (?trip=<id>), so a reload or a shared link resumes it.
function tripInUrl(): string | null {
  return new URLSearchParams(window.location.search).get("trip");
}

function setTripInUrl(tripId: string | null) {
  const url = new URL(window.location.href);
  if (tripId) url.searchParams.set("trip", tripId);
  else url.searchParams.delete("trip");
  window.history.replaceState(null, "", url);
}

export function App() {
  const [tripId, setTripId] = useState<string | null>(tripInUrl);
  const [screen, setScreen] = useState<Screen>(tripId ? "progress" : "request");
  const [request, setRequest] = useState("");

  const toRequest = () => {
    setTripInUrl(null);
    setScreen("request");
  };

  return (
    <div className="min-h-screen">
      <TopBar screen={screen} onHome={toRequest} />
      {screen === "request" || tripId === null ? (
        <RequestScreen
          initial={request}
          onQueued={(trip, text) => {
            setRequest(text);
            setTripId(trip.trip_id);
            setTripInUrl(trip.trip_id);
            setScreen("progress");
          }}
        />
      ) : screen === "progress" ? (
        <ProgressScreen
          key={tripId}
          tripId={tripId}
          onOpen={() => setScreen("result")}
          onEdit={(text) => {
            setRequest(text);
            toRequest();
          }}
        />
      ) : (
        // The itinerary screen comes in Phase 9.3.
        <main className="topo min-h-[calc(100vh-64px)] px-4 py-16 text-center">
          <p className="font-mono text-xs uppercase tracking-widest text-muted">Itinerary</p>
          <p className="mt-2 font-display text-3xl">{tripId}</p>
        </main>
      )}
    </div>
  );
}
