"""Sign-in for the dev portal (decision 12, part 1).

    POST /auth/login    email, password, and the authenticator code when the account has one
    POST /auth/logout   ends this browser's session (needs the CSRF header)
    GET  /auth/me       who is signed in, or 401
    GET  /admin/overview  the portal's first data, admins only

The session lives in an HTTP-only cookie (Secure when COOKIE_SECURE is on, as it must be once
hosted). Writes made with that cookie also need the X-CSRF-Token header to match the readable
waypoint_csrf cookie, so another site can't make a signed-in browser act. Failed sign-ins are
counted per email and per address, and stop being accepted for a while past a limit. Every sign-in,
failure and sign-out goes in the audit log.

Admins must have the second factor set up; `require_admin` refuses one that doesn't.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend import accounts
from backend.config import get_settings
from backend.db.session import get_session

router = APIRouter()
Session = Annotated[AsyncSession, Depends(get_session)]

SESSION_COOKIE = "waypoint_session"
CSRF_COOKIE = "waypoint_csrf"
FAILURE_WINDOW = timedelta(minutes=15)
MAX_FAILURES_PER_EMAIL = 5
MAX_FAILURES_PER_ADDRESS = 20


class LoginBody(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=1024)
    code: str | None = Field(default=None, max_length=16)  # the authenticator app's six digits


class Me(BaseModel):
    email: str
    role: str


@dataclass(frozen=True)
class SignedIn:
    user_id: uuid.UUID
    email: str
    role: str
    has_second_factor: bool
    session_hash: str


async def current_user(
    session: Session, waypoint_session: Annotated[str | None, Cookie()] = None
) -> SignedIn:
    if not waypoint_session:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "not signed in")
    row = (
        await session.execute(
            text(
                "SELECT u.id, u.email, u.role, u.totp_secret IS NOT NULL AS has_code, s.token_hash"
                " FROM sessions s JOIN users u ON u.id = s.user_id"
                " WHERE s.token_hash = :hash AND s.expires_at > now()"
            ),
            {"hash": accounts.token_hash(waypoint_session)},
        )
    ).first()
    if row is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "not signed in")
    return SignedIn(row.id, row.email, row.role, row.has_code, row.token_hash)


async def require_admin(user: Annotated[SignedIn, Depends(current_user)]) -> SignedIn:
    if user.role != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "admins only")
    if not user.has_second_factor:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "set up two-step sign-in first")
    return user


def check_csrf(
    waypoint_csrf: Annotated[str | None, Cookie()] = None,
    x_csrf_token: Annotated[str | None, Header()] = None,
) -> None:
    """For writes made with the session cookie: the header must repeat the CSRF cookie."""
    if not accounts.same_token(waypoint_csrf, x_csrf_token):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "missing or wrong CSRF token")


@router.post("/auth/login")
async def login(body: LoginBody, request: Request, response: Response, session: Session) -> Me:
    email = body.email.strip().lower()
    address = request.client.host if request.client else "unknown"
    since = datetime.now(UTC) - FAILURE_WINDOW
    counts = (
        await session.execute(
            text(
                "SELECT count(*) FILTER (WHERE email = :email) AS by_email,"
                " count(*) FILTER (WHERE ip = :ip) AS by_ip"
                " FROM sign_in_failures WHERE at > :since"
            ),
            {"email": email, "ip": address, "since": since},
        )
    ).one()
    if counts.by_email >= MAX_FAILURES_PER_EMAIL or counts.by_ip >= MAX_FAILURES_PER_ADDRESS:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "too many failed sign-ins; try again in 15 minutes",
        )
    user = (
        await session.execute(
            text("SELECT id, email, role, password_hash, totp_secret FROM users WHERE email = :e"),
            {"e": email},
        )
    ).first()
    password_ok = accounts.verify_password(user.password_hash if user else None, body.password)
    if user is not None and password_ok and user.totp_secret and not body.code:
        # Right password; ask for the code. Not counted as a failure.
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "code required")
    code_ok = user is not None and (
        not user.totp_secret or accounts.totp_ok(user.totp_secret, body.code)
    )
    if user is None or not password_ok or not code_ok:
        await session.execute(
            text("INSERT INTO sign_in_failures (email, ip) VALUES (:email, :ip)"),
            {"email": email, "ip": address},
        )
        await _audit(
            session, user.id if user else None, "sign_in_failed", {"email": email, "ip": address}
        )
        await session.commit()
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "wrong email, password or code")

    token, token_hash = accounts.new_session_token()
    hours = get_settings().session_hours
    await session.execute(
        text(
            "INSERT INTO sessions (token_hash, user_id, expires_at)"
            " VALUES (:hash, :user, now() + make_interval(hours => :hours))"
        ),
        {"hash": token_hash, "user": user.id, "hours": hours},
    )
    await session.execute(
        text("UPDATE users SET last_sign_in_at = now() WHERE id = :id"), {"id": user.id}
    )
    await session.execute(
        text("DELETE FROM sign_in_failures WHERE at < :old"),
        {"old": datetime.now(UTC) - timedelta(days=1)},
    )
    await _audit(session, user.id, "signed_in", {"ip": address})
    await session.commit()
    _set_cookies(response, token, hours)
    return Me(email=user.email, role=user.role)


@router.post("/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    user: Annotated[SignedIn, Depends(current_user)],
    _: Annotated[None, Depends(check_csrf)],
    session: Session,
) -> Response:
    await session.execute(
        text("DELETE FROM sessions WHERE token_hash = :hash"), {"hash": user.session_hash}
    )
    await _audit(session, user.user_id, "signed_out", {})
    await session.commit()
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")
    return response


@router.get("/auth/me")
async def me(user: Annotated[SignedIn, Depends(current_user)]) -> Me:
    return Me(email=user.email, role=user.role)


class Overview(BaseModel):
    """The portal shell's first numbers; its sections arrive with decision 12's later parts."""

    cities: dict[str, int]  # kind -> how many
    trips_planned: int


@router.get("/admin/overview")
async def overview(_: Annotated[SignedIn, Depends(require_admin)], session: Session) -> Overview:
    kinds = (await session.execute(text("SELECT kind, count(*) FROM cities GROUP BY kind"))).all()
    trips = await session.scalar(text("SELECT count(*) FROM trips WHERE outcome = 'planned'"))
    return Overview(cities={k: n for k, n in kinds}, trips_planned=trips or 0)


def _set_cookies(response: Response, token: str, hours: int) -> None:
    secure = get_settings().cookie_secure
    age = hours * 3600
    response.set_cookie(
        SESSION_COOKIE, token, max_age=age, httponly=True, secure=secure, samesite="lax", path="/"
    )
    # Readable by the page (not HttpOnly), which repeats it in X-CSRF-Token on writes.
    response.set_cookie(
        CSRF_COOKIE,
        accounts.new_csrf_token(),
        max_age=age,
        httponly=False,
        secure=secure,
        samesite="lax",
        path="/",
    )


async def _audit(
    session: AsyncSession, user_id: uuid.UUID | None, action: str, detail: dict[str, Any]
) -> None:
    import json

    await session.execute(
        text(
            "INSERT INTO audit_log (user_id, action, detail)"
            " VALUES (:user, :action, CAST(:detail AS jsonb))"
        ),
        {"user": user_id, "action": action, "detail": json.dumps(detail)},
    )
