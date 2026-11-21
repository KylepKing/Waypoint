"""Create or reset a dev-portal account, from the machine running Waypoint (decision 12).

    docker compose run --rm dev python -m backend.admin create-user --email you@example.com --admin
    docker compose run --rm dev python -m backend.admin reset-password --email you@example.com

The password is asked for twice and never shown or echoed, so it doesn't pass through a chat, a file
or shell history. Admins also set up a second factor: the command prints a secret for an
authenticator app (and an otpauth:// link apps can import), then asks for a code from the app to
confirm it works before saving anything.
"""

import argparse
import getpass
import sys

import psycopg

from backend import accounts
from backend.db.session import sync_database_url


def ask_password() -> str:
    while True:
        first = getpass.getpass(
            f"New password (at least {accounts.MIN_PASSWORD_LENGTH} characters): "
        )
        if len(first) < accounts.MIN_PASSWORD_LENGTH:
            print("Too short.")
            continue
        if getpass.getpass("Again: ") != first:
            print("They don't match.")
            continue
        return first


def set_up_second_factor(email: str) -> str:
    secret = accounts.new_totp_secret()
    print("\nTwo-step sign-in: add this account to an authenticator app.")
    print(f"  Secret (type it in):  {secret}")
    print(f"  Or import this link:  {accounts.totp_uri(secret, email)}")
    for _ in range(3):
        if accounts.totp_ok(secret, input("Code the app shows now: ")):
            return secret
        print("That code doesn't match; check the app's clock and try again.")
    raise SystemExit("Not saved: the app's codes didn't match.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create-user", help="a new account")
    create.add_argument("--email", required=True)
    create.add_argument("--admin", action="store_true", help="give it the admin role")
    reset = sub.add_parser(
        "reset-password", help="a new password (and second factor) for an account"
    )
    reset.add_argument("--email", required=True)
    args = parser.parse_args(argv)
    email = args.email.strip().lower()

    with psycopg.connect(sync_database_url()) as conn:
        existing = conn.execute("SELECT id, role FROM users WHERE email = %s", (email,)).fetchone()
        if args.command == "create-user":
            if existing is not None:
                print(f"{email} already has an account; use reset-password.", file=sys.stderr)
                return 1
            if not args.admin:
                print("Only admin accounts exist so far; pass --admin.", file=sys.stderr)
                return 1
            password_hash = accounts.hash_password(ask_password())
            secret = set_up_second_factor(email)
            row = conn.execute(
                "INSERT INTO users (email, password_hash, role, totp_secret)"
                " VALUES (%s, %s, 'admin', %s) RETURNING id",
                (email, password_hash, secret),
            ).fetchone()
            assert row is not None
            conn.execute(
                "INSERT INTO audit_log (user_id, action) VALUES (%s, 'account_created')", (row[0],)
            )
            print(f"\nCreated admin {email}. Sign in at the Waypoint site, then open Dev portal.")
        else:
            if existing is None:
                print(f"No account for {email}.", file=sys.stderr)
                return 1
            password_hash = accounts.hash_password(ask_password())
            new_secret = set_up_second_factor(email) if existing[1] == "admin" else None
            conn.execute(
                "UPDATE users SET password_hash = %s, totp_secret = %s WHERE id = %s",
                (password_hash, new_secret, existing[0]),
            )
            # Signed-in browsers must sign in again with the new password.
            conn.execute("DELETE FROM sessions WHERE user_id = %s", (existing[0],))
            conn.execute(
                "INSERT INTO audit_log (user_id, action) VALUES (%s, 'password_reset')",
                (existing[0],),
            )
            print(f"\nReset {email}. Every browser signed in to it has been signed out.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
