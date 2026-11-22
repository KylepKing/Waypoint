import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";

import { getMe, signOut, type Me } from "./api";
import { TopBar, type Screen } from "./components/TopBar";
import { PortalScreen } from "./screens/PortalScreen";
import { ProgressScreen } from "./screens/ProgressScreen";
import { RequestScreen } from "./screens/RequestScreen";
import { ResultScreen } from "./screens/ResultScreen";
import { SignInScreen } from "./screens/SignInScreen";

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
  // How far the open trip has got: planning once queued, the itinerary once opened.
  const [reached, setReached] = useState<Screen[]>(tripId ? ["progress"] : []);
  const queries = useQueryClient();
  const me = useQuery({ queryKey: ["me"], queryFn: getMe, retry: false });
  useEffect(() => {
    window.scrollTo(0, 0); // each screen starts at its top (braces: it returns a Promise)
  }, [screen]);

  const toRequest = () => {
    setTripInUrl(null);
    setScreen("request");
  };
  const signedIn = (account: Me) => {
    queries.setQueryData(["me"], account);
    setScreen(account.role === "admin" ? "portal" : "request");
  };
  const signedOut = async () => {
    await signOut();
    queries.setQueryData(["me"], null);
    queries.removeQueries({ queryKey: ["overview"] });
    toRequest();
  };

  let page;
  if (screen === "signin") {
    page = <SignInScreen onSignedIn={signedIn} />;
  } else if (screen === "portal") {
    // The server checks the role on every portal request; this only picks what to show.
    page = me.data?.role === "admin" ? <PortalScreen me={me.data} /> : <SignInScreen onSignedIn={signedIn} />;
  } else if (screen === "request" || tripId === null) {
    page = (
      <RequestScreen
        initial={request}
        onQueued={(trip, text) => {
          setRequest(text);
          setTripId(trip.trip_id);
          setTripInUrl(trip.trip_id);
          setReached(["progress"]);
          setScreen("progress");
        }}
      />
    );
  } else if (screen === "progress") {
    page = (
      <ProgressScreen
        key={tripId}
        tripId={tripId}
        onOpen={() => {
          setReached(["progress", "result"]);
          setScreen("result");
        }}
        onEdit={(text) => {
          setRequest(text);
          toRequest();
        }}
      />
    );
  } else {
    page = (
      <ResultScreen
        tripId={tripId}
        onEdit={(text) => {
          setRequest(text);
          toRequest();
        }}
      />
    );
  }

  return (
    <div className="min-h-screen">
      <TopBar
        screen={screen}
        open={["request", ...(tripId ? reached : [])]}
        onStep={(step) => {
          if (step !== "request") setTripInUrl(tripId);
          setScreen(step);
        }}
        me={me.data ?? null}
        onHome={toRequest}
        onSignIn={() => setScreen("signin")}
        onPortal={() => setScreen("portal")}
        onSignOut={() => void signedOut()}
      />
      {page}
    </div>
  );
}
