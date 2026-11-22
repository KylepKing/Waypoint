import { LayoutDashboard, LogIn, LogOut } from "lucide-react";

import type { Me } from "../api";

export type Screen = "request" | "progress" | "result" | "signin" | "portal";

const CRUMBS: { key: Screen; label: string }[] = [
  { key: "request", label: "Request" },
  { key: "progress", label: "Planning" },
  { key: "result", label: "Itinerary" },
];

interface Props {
  screen: Screen;
  // Steps that can be opened from here: the request always; the open trip's planning and
  // itinerary once reached, so leaving for the portal never loses a trip in progress.
  open: Screen[];
  onStep: (screen: Screen) => void;
  me: Me | null;
  onHome: () => void;
  onSignIn: () => void;
  onPortal: () => void;
  onSignOut: () => void;
}

export function TopBar({ screen, open, onStep, me, onHome, onSignIn, onPortal, onSignOut }: Props) {
  const current = CRUMBS.findIndex((c) => c.key === screen);
  return (
    <header className="sticky top-0 z-40 border-b border-line/70 bg-paper/85 backdrop-blur">
      <div className="mx-auto flex h-16 max-w-[1440px] items-center gap-4 px-4 sm:px-6">
        <button onClick={onHome} className="group flex items-center gap-2.5">
          <span className="relative grid h-9 w-9 place-items-center rounded-xl bg-ink text-card shadow-sm">
            <svg viewBox="0 0 24 24" className="h-5 w-5" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round">
              <circle cx="6" cy="18" r="2.2" fill="currentColor" stroke="none" />
              <path d="M8 16.5c3-1.5 2-6 5.5-7.2" strokeDasharray="2 2.6" />
              <path d="M18 3.5c-2.3 0-4 1.8-4 4 0 3 4 6.5 4 6.5s4-3.5 4-6.5c0-2.2-1.7-4-4-4Z" fill="#E0592A" stroke="#E0592A" />
              <circle cx="18" cy="7.5" r="1.3" fill="#FFFCF6" stroke="none" />
            </svg>
          </span>
          <span className="font-display text-[22px] font-semibold tracking-tight">Waypoint</span>
        </button>

        <nav className="mx-auto hidden items-center gap-1 md:flex" aria-label="Progress">
          {CRUMBS.map((c, i) => (
            <div key={c.key} className="flex items-center gap-1">
              <button
                type="button"
                onClick={() => onStep(c.key)}
                disabled={i === current || !open.includes(c.key)}
                aria-current={i === current ? "step" : undefined}
                className={`flex items-center gap-2 rounded-full px-3 py-1.5 text-sm transition enabled:hover:bg-paper-2 disabled:cursor-default ${
                  i === current ? "bg-ink text-card" : i < current || open.includes(c.key) ? "text-ink" : "text-muted"
                }`}
              >
                <span
                  className={`grid h-4 w-4 place-items-center rounded-full border-2 ${
                    i === current ? "border-coral bg-coral" : i < current ? "border-ink bg-ink" : "border-muted/50"
                  }`}
                />
                {c.label}
              </button>
              {i < CRUMBS.length - 1 && (
                <svg width="34" height="8" className="text-line">
                  <line x1="2" y1="4" x2="32" y2="4" stroke="currentColor" strokeWidth="2" strokeDasharray="2 4" strokeLinecap="round" />
                </svg>
              )}
            </div>
          ))}
        </nav>

        <div className="ml-auto flex items-center gap-2 md:ml-0">
          {me?.role === "admin" && (
            <button
              onClick={onPortal}
              className={`inline-flex items-center gap-1.5 rounded-full px-3 py-1.5 text-sm transition ${
                screen === "portal" ? "bg-ink text-card" : "border border-line bg-card text-ink-2 hover:border-ink/40"
              }`}
            >
              <LayoutDashboard className="h-4 w-4" /> Dev portal
            </button>
          )}
          {me ? (
            <button onClick={onSignOut} className="inline-flex items-center gap-1.5 px-2 py-1.5 text-sm text-muted hover:text-coral">
              <LogOut className="h-4 w-4" /> Sign out
            </button>
          ) : (
            <button onClick={onSignIn} className="inline-flex items-center gap-1.5 px-2 py-1.5 text-sm text-muted hover:text-ink">
              <LogIn className="h-4 w-4" /> Sign in
            </button>
          )}
        </div>
      </div>
    </header>
  );
}
