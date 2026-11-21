import { useMutation } from "@tanstack/react-query";
import { KeyRound, LockKeyhole } from "lucide-react";
import { useState } from "react";

import { signIn, type Me } from "../api";

/** Email and password, then the authenticator app's code when the account has one. */
export function SignInScreen({ onSignedIn }: { onSignedIn: (me: Me) => void }) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [needCode, setNeedCode] = useState(false);
  const submit = useMutation({
    mutationFn: () => signIn(email.trim(), password, needCode ? code : undefined),
    onSuccess: (result) => {
      if (result === "code") setNeedCode(true);
      else onSignedIn(result);
    },
  });

  return (
    <main className="topo grid min-h-[calc(100vh-64px)] place-items-center px-4 py-12">
      <form
        onSubmit={(e) => {
          e.preventDefault();
          submit.mutate();
        }}
        className="w-full max-w-sm space-y-4 rounded-[24px] border border-line bg-card p-6 shadow-[0_20px_60px_-30px_rgba(19,33,60,.45)]"
      >
        <div>
          <p className="flex items-center gap-2 font-mono text-[11px] uppercase tracking-widest text-muted">
            <LockKeyhole className="h-3.5 w-3.5 text-coral" /> Waypoint account
          </p>
          <h2 className="mt-1 font-display text-3xl font-medium">Sign in</h2>
        </div>
        <label className="block text-sm">
          <span className="text-muted">Email</span>
          <input
            id="signin-email"
            type="email"
            autoComplete="username"
            required
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            className="mt-1 w-full rounded-xl border border-line bg-paper/40 px-3 py-2 focus:border-ink focus:outline-none"
          />
        </label>
        <label className="block text-sm">
          <span className="text-muted">Password</span>
          <input
            id="signin-password"
            type="password"
            autoComplete="current-password"
            required
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            className="mt-1 w-full rounded-xl border border-line bg-paper/40 px-3 py-2 focus:border-ink focus:outline-none"
          />
        </label>
        {needCode && (
          <label className="block text-sm">
            <span className="flex items-center gap-1.5 text-muted">
              <KeyRound className="h-3.5 w-3.5" /> Code from your authenticator app
            </span>
            <input
              id="signin-code"
              inputMode="numeric"
              autoComplete="one-time-code"
              autoFocus
              maxLength={6}
              value={code}
              onChange={(e) => setCode(e.target.value.replace(/\D/g, ""))}
              className="mt-1 w-full rounded-xl border border-line bg-paper/40 px-3 py-2 font-mono tracking-[.3em] focus:border-ink focus:outline-none"
            />
          </label>
        )}
        {submit.isError && (
          <p role="alert" className="rounded-xl bg-coral-soft px-3 py-2 text-sm text-coral">
            {submit.error.message === "wrong email, password or code"
              ? "That email, password or code isn't right."
              : submit.error.message}
          </p>
        )}
        <button
          type="submit"
          disabled={submit.isPending}
          className="w-full rounded-full bg-ink px-5 py-2.5 font-medium text-card hover:bg-ink-2 disabled:opacity-50"
        >
          {submit.isPending ? "Signing in…" : needCode ? "Verify and sign in" : "Sign in"}
        </button>
      </form>
    </main>
  );
}
