"""API authentication and action-level authorization (P1 remediation of the third Codex review).

Threat model
------------
The API is published on loopback only (Docker maps ``127.0.0.1:8000``), but loopback binding is
**not** authentication: any local process, any container on the ``hunter`` network, and any web
page the user opens (directly, or through DNS rebinding) can reach a loopback port. Before this
module every route, including approval, sending, identity confirmation and the emergency stop,
was callable by all of them.

Mechanism (one local user)
--------------------------
``owner password``
    Set on the host with ``python -m job_hunter.auth set-password``; stored only as a salted
    scrypt hash in ``api_credentials``. ``POST /api/v1/auth/login`` is throttled: after
    ``API_LOGIN_MAX_FAILURES`` consecutive failures login is locked with exponential back-off
    (``python -m job_hunter.auth unlock`` clears it). Setting a new password revokes every
    session and ticket.
``owner session``
    A successful login returns a random bearer token, shown once and stored only as its
    SHA-256. It carries every scope, expires after ``API_SESSION_HOURS`` (12) and after
    ``API_SESSION_IDLE_MINUTES`` (30) without use, and is revoked by logout,
    ``revoke-sessions``, ``revoke-all`` or a password change.
``service token``
    ``python -m job_hunter.auth create-token --name n8n --scopes read,pipeline,safety:stop``
    mints a scoped, expiring bearer token for automation. A service token can never hold an
    owner-only scope (``OWNER_ONLY_SCOPES``): reviewing, approving, sending, confirming or
    revoking employer identity, lifting the emergency stop and administration always need an
    interactive owner session.
``ticket``
    A single-use, two-minute token for the only browser navigation that needs authorization
    (the Gmail connect link); it is valid for that one route and nothing else.

Credentials are accepted only in the ``Authorization: Bearer`` header (tickets excepted, see
above). No cookie authenticates anything, so a cross-site request cannot ride on ambient
credentials (CSRF); in addition :class:`HostOriginGuard` rejects unexpected ``Host`` headers
(DNS rebinding), unexpected ``Origin`` headers and cross-site browser requests.

Authorization is per route *and* action (``ROUTE_POLICY``). A route missing from the policy is
refused (fail closed) and the test-suite asserts every registered route is mapped.
Tokens, passwords and query strings are never logged (:class:`RedactQueryStrings`).
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import hmac
import logging
import secrets
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from job_hunter.config import Settings, get_settings
from job_hunter.database import get_session
from job_hunter.models import ApiCredential, ApiToken, AppSetting, AuditEvent

logger = logging.getLogger(__name__)

SCOPES: dict[str, str] = {
    "read": "Read operational data that is not the candidate's private data (jobs, stats, sources, safety).",
    "read_private": "Read the candidate's private data: profile, CV, packets, contacts, follow-ups, workbook.",
    "pipeline": "Run discovery, re-evaluation, rechecks, follow-up drafting, reply sync and dispatch recovery.",
    "form_assist": "Check a form-submission permission and record the form assistant's outcome.",
    "safety:stop": "Turn the emergency stop ON.",
    "review": "Review and edit packets, job outcomes and profile facts; create Gmail drafts; withdraw.",
    "approve": "Approve, or revoke the approval of, one exact packet.",
    "send": "Send an approved email; reconcile or resolve an uncertain send.",
    "identity": "Confirm or revoke an employer's domain or ATS board.",
    "safety:resume": "Turn the emergency stop OFF.",
    "admin": "Connect Gmail and other configuration.",
}
#: Scopes only an interactive owner session holds; a service token can never be granted them.
OWNER_ONLY_SCOPES = frozenset({"review", "approve", "send", "identity", "safety:resume", "admin"})
SERVICE_SCOPES = frozenset(SCOPES) - OWNER_ONLY_SCOPES

PUBLIC = "public"  # no credential (minimal health, login, OAuth browser hops validated in the route)
AUTHENTICATED = "authenticated"  # any valid session or service token (logout, whoami)
TICKET = "ticket"  # validated by the route itself with :func:`consume_ticket`

SESSION_PREFIX, SERVICE_PREFIX, TICKET_PREFIX = "jhs_", "jht_", "jhk_"
TICKET_LIFETIME = timedelta(minutes=2)
LAST_USED_RESOLUTION = timedelta(seconds=60)
MIN_PASSWORD_LENGTH = 12
_TRUTHY = {"1", "on", "t", "true", "y", "yes"}  # pydantic's truthy strings


def _emergency_stop_scope(request: Request) -> str:
    """Turning the stop ON needs ``safety:stop``; anything else (OFF, missing, repeated or
    ambiguous parameters) needs the owner-only ``safety:resume``."""
    values = request.query_params.getlist("enabled")
    if len(values) == 1 and values[0].strip().casefold() in _TRUTHY:
        return "safety:stop"
    return "safety:resume"


Policy = str | Callable[[Request], str]

#: Every API route → the scope it needs. Reviewed as code; unmapped routes are refused.
ROUTE_POLICY: dict[tuple[str, str], Policy] = {
    # Public: no data beyond liveness, the login exchange, and the Gmail OAuth browser hops
    # (the connect link carries a single-use ticket; the callback is bound to OAuth state).
    ("GET", "/api/v1/health"): PUBLIC,
    ("POST", "/api/v1/auth/login"): PUBLIC,
    ("GET", "/api/v1/gmail/connect"): TICKET,
    ("GET", "/api/v1/gmail/readonly/connect"): TICKET,
    ("GET", "/api/v1/gmail/callback"): PUBLIC,
    # Any valid credential.
    ("POST", "/api/v1/auth/logout"): AUTHENTICATED,
    ("GET", "/api/v1/auth/session"): AUTHENTICATED,
    # Operational reads.
    ("GET", "/api/v1/system/status"): "read",
    ("GET", "/api/v1/stats"): "read",
    ("GET", "/api/v1/jobs"): "read",
    ("GET", "/api/v1/agents"): "read",
    ("GET", "/api/v1/company-research"): "read",
    ("GET", "/api/v1/gmail/status"): "read",
    ("GET", "/api/v1/inbox/messages"): "read_private",
    ("GET", "/api/v1/inbox/naukri-leads"): "read_private",
    ("GET", "/api/v1/safety"): "read",
    ("GET", "/api/v1/permissions"): "read",
    ("GET", "/api/v1/sources/health"): "read",
    ("GET", "/api/v1/ats-boards"): "read",
    ("GET", "/api/v1/contact-forms"): "read",
    ("GET", "/api/v1/scheduler/status"): "read",
    ("GET", "/api/v1/llm/status"): "read",
    ("GET", "/api/v1/employers/identity"): "read",
    ("GET", "/api/v1/funnel"): "read",  # counts only, no private data
    # The candidate's private data (and third parties' personal data).
    ("GET", "/api/v1/jobs/{job_id}"): "read_private",
    ("POST", "/api/v1/jobs/{job_id}/interview-prep"): "read_private",
    ("GET", "/api/v1/profile"): "read_private",
    ("GET", "/api/v1/tasks"): "read_private",
    ("GET", "/api/v1/applications"): "read_private",
    ("GET", "/api/v1/applications/{application_id}"): "read_private",
    ("GET", "/api/v1/applications/{application_id}/cv"): "read_private",
    ("GET", "/api/v1/contacts"): "read_private",
    ("GET", "/api/v1/follow-ups"): "read_private",
    ("GET", "/api/v1/workbook"): "read_private",
    ("GET", "/api/v1/decisions"): "read_private",
    # Pipeline automation (never transmits anything outside the machine except permitted
    # public source fetches; sending is not reachable from these).
    ("POST", "/api/v1/scan"): "pipeline",
    ("POST", "/api/v1/scan/scheduled"): "pipeline",
    ("POST", "/api/v1/jobs/reevaluate"): "pipeline",
    ("POST", "/api/v1/jobs/{job_id}/recheck"): "pipeline",
    ("POST", "/api/v1/follow-ups/run"): "pipeline",
    ("POST", "/api/v1/gmail/sync-replies"): "pipeline",
    ("POST", "/api/v1/inbox/sync"): "pipeline",
    ("POST", "/api/v1/email-dispatches/recover"): "pipeline",
    ("POST", "/api/v1/application-attempts/recover"): "pipeline",
    # Form assistant.
    ("POST", "/api/v1/permissions/check"): "form_assist",
    ("POST", "/api/v1/applications/{application_id}/form-result"): "form_assist",
    # Owner-assisted attempts: the assistant reserves, hands off, releases and reports what it
    # saw. It can never record a submission; only the owner resolves an attempt.
    ("POST", "/api/v1/applications/{application_id}/attempts"): "form_assist",
    ("POST", "/api/v1/applications/{application_id}/attempts/handoff"): "form_assist",
    ("POST", "/api/v1/applications/{application_id}/attempts/release"): "form_assist",
    ("POST", "/api/v1/applications/{application_id}/attempts/outcome"): "form_assist",
    # Emergency stop: ON with safety:stop, OFF only with the owner's safety:resume.
    ("POST", "/api/v1/safety/emergency-stop"): _emergency_stop_scope,
    # Owner-only actions.
    ("POST", "/api/v1/profile/confirmed-facts"): "review",
    ("POST", "/api/v1/profile/import"): "review",
    ("POST", "/api/v1/applications/{application_id}/review"): "review",
    ("POST", "/api/v1/applications/{application_id}/gmail-draft"): "review",
    ("POST", "/api/v1/applications/{application_id}/withdraw"): "review",
    ("POST", "/api/v1/jobs/{job_id}/status"): "review",
    ("POST", "/api/v1/jobs/{job_id}/official-url"): "review",
    ("POST", "/api/v1/jobs/{job_id}/decision"): "review",
    ("POST", "/api/v1/applications/{application_id}/answers"): "review",
    ("POST", "/api/v1/applications/{application_id}/attempts/resolve"): "review",
    ("POST", "/api/v1/applications/{application_id}/approve"): "approve",
    ("POST", "/api/v1/applications/{application_id}/verify"): "review",
    ("GET", "/api/v1/applications/{application_id}/verifications"): "read_private",
    ("GET", "/api/v1/applications/{application_id}/view"): "read_private",
    ("POST", "/api/v1/verification/shadow-run"): "pipeline",
    ("GET", "/api/v1/health/agents"): "read",
    ("POST", "/api/v1/supervisor/run"): "pipeline",
    ("POST", "/api/v1/supervisor/workflow-error"): "pipeline",
    ("POST", "/api/v1/digest/daily"): "pipeline",
    ("GET", "/api/v1/verification/shadow-report"): "read",
    ("POST", "/api/v1/verification/shadow-review"): "review",
    ("POST", "/api/v1/applications/{application_id}/send-email"): "send",
    ("POST", "/api/v1/applications/{application_id}/reconcile-send"): "send",
    ("POST", "/api/v1/applications/{application_id}/resolve-send"): "send",
    ("POST", "/api/v1/employers/identity/confirm"): "identity",
    ("POST", "/api/v1/employers/identity/revoke"): "identity",
    ("POST", "/api/v1/gmail/connect-ticket"): "admin",
    ("POST", "/api/v1/gmail/readonly/connect-ticket"): "admin",
}


@dataclass(frozen=True)
class Principal:
    kind: str  # "session" | "service"
    token_id: int
    name: str
    scopes: frozenset[str]

    @property
    def actor(self) -> str:
        return "local_user" if self.kind == "session" else f"service:{self.name}"[:100]


# --------------------------------------------------------------------------- secrets
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**15, 8, 1


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P,
                            maxmem=64 * 1024 * 1024, dklen=32)
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, n, r, p, salt, expected = stored.split("$")
        if algorithm != "scrypt":
            return False
        digest = hashlib.scrypt(password.encode("utf-8"), salt=_unb64(salt), n=int(n), r=int(r), p=int(p),
                                maxmem=64 * 1024 * 1024, dklen=len(_unb64(expected)))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, _unb64(expected))


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _audit(session: Session, event_type: str, **details: Any) -> None:
    session.add(AuditEvent(event_type=event_type, entity_type="api_auth", entity_id=str(details.get("token_id", "")),
                           details={key: value for key, value in details.items() if value not in (None, "")}))


# --------------------------------------------------------------------- credential admin
def owner_credential(session: Session) -> ApiCredential | None:
    return session.scalar(select(ApiCredential).where(ApiCredential.kind == "owner_password"))


def set_owner_password(session: Session, password: str, *, actor: str = "cli") -> None:
    """Set (or reset) the owner password; every session and ticket is revoked."""
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"The password must have at least {MIN_PASSWORD_LENGTH} characters.")
    now = _now()
    credential = owner_credential(session)
    if credential is None:
        credential = ApiCredential(kind="owner_password", secret_hash=hash_password(password), created_at=now)
        session.add(credential)
    else:
        credential.secret_hash = hash_password(password)
    credential.failed_attempts, credential.locked_until, credential.updated_at = 0, None, now
    revoked = revoke_tokens(session, kinds=("session", "ticket"), reason="owner password changed", commit=False)
    _audit(session, "auth_owner_password_set", actor=actor, sessions_revoked=revoked)
    session.commit()


def create_service_token(
    session: Session, name: str, scopes: list[str] | set[str], *, days: int | None = None, actor: str = "cli"
) -> tuple[str, ApiToken]:
    """Mint a scoped service token. Returns the token (shown once) and its stored row."""
    wanted = {scope.strip() for scope in scopes if scope.strip()}
    if not wanted:
        raise ValueError("Give at least one scope.")
    unknown = wanted - set(SCOPES)
    if unknown:
        raise ValueError(f"Unknown scopes: {', '.join(sorted(unknown))}.")
    owner_only = wanted & OWNER_ONLY_SCOPES
    if owner_only:
        raise ValueError(
            f"Owner-only scopes cannot be given to a service token: {', '.join(sorted(owner_only))}."
        )
    name = (name or "").strip()[:100]
    if not name:
        raise ValueError("Give the token a name.")
    lifetime = timedelta(days=days or get_settings().api_service_token_days)
    token = SERVICE_PREFIX + secrets.token_urlsafe(32)
    now = _now()
    row = ApiToken(kind="service", name=name, token_sha256=token_digest(token), scopes=sorted(wanted),
                   created_by=actor, created_at=now, expires_at=now + lifetime, idle_timeout_seconds=0)
    session.add(row)
    session.flush()
    _audit(session, "auth_service_token_created", token_id=row.id, name=name, scopes=sorted(wanted), actor=actor,
           expires_at=row.expires_at.isoformat())
    session.commit()
    return token, row


def revoke_tokens(
    session: Session, *, kinds: tuple[str, ...] = ("session", "service", "ticket"), token_id: int | None = None,
    reason: str = "revoked", commit: bool = True,
) -> int:
    query = update(ApiToken).where(ApiToken.revoked_at.is_(None), ApiToken.kind.in_(kinds))
    if token_id is not None:
        query = query.where(ApiToken.id == token_id)
    result = session.execute(query.values(revoked_at=_now(), revoked_reason=reason[:300]))
    count = int(result.rowcount or 0)
    if count:
        _audit(session, "auth_tokens_revoked", token_id=token_id, kinds=list(kinds), count=count, reason=reason[:300])
    if commit:
        session.commit()
    return count


def unlock_login(session: Session, source: str | None = None) -> None:
    """Clear failed-login throttling: every source, or only ``source`` (host CLI)."""
    throttle = session.get(AppSetting, LOGIN_THROTTLE_KEY)
    if throttle is not None:
        table = dict(throttle.value or {})
        if source is None:
            table = {key: entry for key, entry in table.items() if entry.get("succeeded_at") and
                     not entry.get("failures")}
        else:
            table.pop(_source_key(source), None)
        throttle.value = table
    credential = owner_credential(session)
    if credential is not None and source is None:
        credential.failed_attempts, credential.locked_until = 0, None
    _audit(session, "auth_login_unlocked", source=source or "all")
    session.commit()


# --------------------------------------------------------------------- login throttling
#: ``app_settings`` key holding per-source failed-login state:
#: ``{source: {"failures", "locked_until", "last_failure_at", "succeeded_at"}}``.
LOGIN_THROTTLE_KEY = "auth_login_throttle"
#: At most this many sources with recent failures get their own bucket. Further unknown sources
#: share :data:`OVERFLOW_SOURCE`, so the table stays bounded. Sources that logged in successfully
#: always keep their own bucket.
MAX_THROTTLED_SOURCES = 64
OVERFLOW_SOURCE = "*overflow*"
#: Failures older than this (with no active lock) are forgotten.
FAILURE_MEMORY = timedelta(hours=24)
#: A source that logged in successfully within this period keeps its own bucket.
KNOWN_SOURCE_MEMORY = timedelta(days=30)
MAX_LOCK_SECONDS = 3600


def _source_key(source: str | None) -> str:
    value = str(source or "").strip().casefold()[:64]
    return value or "unknown"


def _parse_time(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _prune(table: dict[str, dict[str, Any]], now: datetime) -> dict[str, dict[str, Any]]:
    kept: dict[str, dict[str, Any]] = {}
    for key, entry in table.items():
        locked = _parse_time(entry.get("locked_until"))
        last_failure = _parse_time(entry.get("last_failure_at"))
        succeeded = _parse_time(entry.get("succeeded_at"))
        active_failures = bool(entry.get("failures")) and (
            (locked is not None and locked > now) or (last_failure is not None and now - last_failure < FAILURE_MEMORY)
        )
        known = succeeded is not None and now - succeeded < KNOWN_SOURCE_MEMORY
        if active_failures:
            kept[key] = dict(entry)
        elif known:
            kept[key] = {"succeeded_at": entry["succeeded_at"]}
    return kept


def _bucket(table: dict[str, dict[str, Any]], source: str) -> str:
    if source in table:
        return source
    failing = sum(1 for key, entry in table.items() if entry.get("failures") and key != OVERFLOW_SOURCE)
    return source if failing < MAX_THROTTLED_SOURCES else OVERFLOW_SOURCE


# ------------------------------------------------------------------------------ login
def login(session: Session, password: str, settings: Settings | None = None, *,
          source: str | None = "unknown") -> dict[str, Any]:
    """Exchange the owner password for a session token, throttled **per source**.

    ``source`` is the TCP peer address of the request. Each source has its own failure count
    and exponential lock-out: after ``API_LOGIN_MAX_FAILURES`` failures it waits 60 s, then
    120 s, and so on up to an hour. While locked, even the right password is refused from that
    source. A process that guesses or spams from one source therefore locks only itself, not
    the owner's dashboard. ``python -m job_hunter.auth unlock`` clears the state.
    """
    settings = settings or get_settings()
    source_key = _source_key(source)
    from job_hunter.email_dispatch import run_locked

    def work() -> dict[str, Any] | HTTPException:
        credential = owner_credential(session)
        now = _now()
        if credential is None:
            return HTTPException(
                status_code=503,
                detail="No owner password is set. On the host run: python -m job_hunter.auth set-password",
            )
        throttle = session.get(AppSetting, LOGIN_THROTTLE_KEY, with_for_update=True, populate_existing=True)
        if throttle is None:
            throttle = AppSetting(key=LOGIN_THROTTLE_KEY, value={})
            session.add(throttle)
        table = _prune(dict(throttle.value or {}), now)
        bucket = _bucket(table, source_key)
        entry = dict(table.get(bucket) or {})
        locked_until = _parse_time(entry.get("locked_until"))
        if locked_until and locked_until > now:
            throttle.value = table
            seconds = int((locked_until - now).total_seconds()) + 1
            return HTTPException(status_code=429, detail=f"Too many failed logins; try again in {seconds} s.",
                                 headers={"Retry-After": str(seconds)})
        if not verify_password(password, credential.secret_hash):
            entry["failures"] = int(entry.get("failures") or 0) + 1
            entry["last_failure_at"] = now.isoformat()
            over = entry["failures"] - settings.api_login_max_failures
            if over >= 0:
                entry["locked_until"] = (now + timedelta(seconds=min(MAX_LOCK_SECONDS, 60 * 2**min(over, 12)))).isoformat()
            table[bucket] = entry
            throttle.value = table
            credential.failed_attempts = int(credential.failed_attempts or 0) + 1  # total, for the audit trail
            _audit(session, "auth_login_failed", source=source_key, bucket=bucket, failures=entry["failures"],
                   locked=over >= 0 or None, total_failed_attempts=credential.failed_attempts)
            return HTTPException(status_code=401, detail="Invalid password.")
        # This source's failures are forgotten and it keeps its own bucket from now on. A shared
        # overflow bucket is never reset by one source's success.
        table[source_key if bucket == OVERFLOW_SOURCE else bucket] = {"succeeded_at": now.isoformat()}
        throttle.value = table
        credential.failed_attempts, credential.locked_until = 0, None
        token = SESSION_PREFIX + secrets.token_urlsafe(32)
        row = ApiToken(kind="session", name="owner login", token_sha256=token_digest(token), scopes=sorted(SCOPES),
                       created_by="owner_password", created_at=now,
                       expires_at=now + timedelta(hours=settings.api_session_hours),
                       idle_timeout_seconds=settings.api_session_idle_minutes * 60, last_used_at=now)
        session.add(row)
        session.flush()
        _audit(session, "auth_login_succeeded", token_id=row.id)
        return {"token": token, "token_type": "bearer", "expires_at": row.expires_at.isoformat(),
                "idle_timeout_seconds": row.idle_timeout_seconds, "scopes": sorted(SCOPES)}

    outcome = run_locked(session, work)
    if isinstance(outcome, HTTPException):
        raise outcome
    return outcome


def principal_for_token(session: Session, token: str, *, now: datetime | None = None) -> Principal | None:
    """The principal for a session or service bearer token, or None (unknown, revoked, expired,
    idle too long). Tickets are never principals."""
    if not token or len(token) > 200 or not token.startswith((SESSION_PREFIX, SERVICE_PREFIX)):
        return None
    row = session.scalar(select(ApiToken).where(ApiToken.token_sha256 == token_digest(token)))
    current = _aware(now) or _now()
    if row is None or row.kind not in {"session", "service"} or row.revoked_at is not None:
        return None
    if (_aware(row.expires_at) or current) <= current:
        return None
    last_used = _aware(row.last_used_at)
    if row.idle_timeout_seconds and last_used and current - last_used > timedelta(seconds=row.idle_timeout_seconds):
        return None
    if last_used is None or current - last_used >= LAST_USED_RESOLUTION:
        row.last_used_at = current
        session.commit()
    scopes = frozenset(str(scope) for scope in (row.scopes or []))
    if row.kind == "service":
        scopes &= SERVICE_SCOPES  # defence in depth: a tampered row still cannot act as the owner
    return Principal(kind=row.kind, token_id=row.id, name=row.name, scopes=scopes)


def issue_ticket(session: Session, principal: Principal, purpose: str) -> str:
    token = TICKET_PREFIX + secrets.token_urlsafe(32)
    now = _now()
    row = ApiToken(kind="ticket", name=purpose[:100], token_sha256=token_digest(token), scopes=[purpose],
                   created_by=f"{principal.kind}:{principal.token_id}", created_at=now,
                   expires_at=now + TICKET_LIFETIME)
    session.add(row)
    session.flush()
    _audit(session, "auth_ticket_issued", token_id=row.id, purpose=purpose)
    session.commit()
    return token


def consume_ticket(session: Session, token: str | None, purpose: str) -> bool:
    """Use a single-use ticket for ``purpose``. True only once, before it expires."""
    if not token or len(token) > 200 or not token.startswith(TICKET_PREFIX):
        return False
    now = _now()
    row = session.scalar(select(ApiToken).where(ApiToken.token_sha256 == token_digest(token)))
    if row is None or row.kind != "ticket" or purpose not in (row.scopes or []) or row.revoked_at is not None:
        return False
    if (_aware(row.expires_at) or now) <= now:
        return False
    result = session.execute(
        update(ApiToken).where(ApiToken.id == row.id, ApiToken.revoked_at.is_(None))
        .values(revoked_at=now, revoked_reason="used", last_used_at=now)
    )
    session.commit()
    return int(result.rowcount or 0) == 1


# ---------------------------------------------------------------------- authorization
def _bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    scheme, _, value = header.partition(" ")
    return value.strip() if scheme.casefold() == "bearer" else ""


def required_scope(request: Request) -> str | None:
    """The scope the matched route needs, or None when the route is not in the policy."""
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    method = "GET" if request.method == "HEAD" else request.method
    policy = ROUTE_POLICY.get((method, path)) if path else None
    if policy is None:
        return None
    return policy(request) if callable(policy) else policy


def authorize(request: Request, session: Session = Depends(get_session)) -> Principal | None:  # noqa: B008
    """App-wide dependency: authenticate the bearer credential and check the route's scope."""
    scope = required_scope(request)
    if scope is None:
        logger.warning("Refused a request to a route missing from the authorization policy.")
        raise HTTPException(status_code=403, detail="This route is not in the authorization policy.")
    if scope in {PUBLIC, TICKET}:
        return None
    challenge = {"WWW-Authenticate": "Bearer"}
    token = _bearer(request)
    if not token:
        raise HTTPException(status_code=401, detail="Authentication required.", headers=challenge)
    principal = principal_for_token(session, token)
    if principal is None:
        raise HTTPException(status_code=401, detail="Invalid, expired or revoked credential.", headers=challenge)
    if scope != AUTHENTICATED and scope not in principal.scopes:
        raise HTTPException(status_code=403, detail=f"This credential lacks the '{scope}' scope.")
    request.state.principal = principal
    return principal


def current_principal(request: Request) -> Principal | None:
    return getattr(request.state, "principal", None)


class LoginRequest(BaseModel):
    password: str = Field(min_length=1, max_length=1024)


def client_source(request: Request) -> str:
    """The request's TCP peer address. The API runs with ``--no-proxy-headers``, so a client
    cannot choose it with ``X-Forwarded-For``."""
    return request.client.host if request.client else "unknown"


def login_route(payload: LoginRequest, request: Request, session: Session = Depends(get_session)):  # noqa: B008
    """Exchange the owner password for a bearer session token (returned once)."""
    return login(session, payload.password, source=client_source(request))


def logout_route(request: Request, session: Session = Depends(get_session)):  # noqa: B008
    principal = current_principal(request)
    if principal is None or principal.kind != "session":
        raise HTTPException(status_code=400, detail="Only a login session can log out; revoke service tokens with the CLI.")
    revoke_tokens(session, kinds=("session",), token_id=principal.token_id, reason="logout")
    return {"logged_out": True}


def session_route(request: Request):
    principal = current_principal(request)
    if principal is None:
        raise HTTPException(status_code=401, detail="Authentication required.")
    return {"kind": principal.kind, "name": principal.name, "scopes": sorted(principal.scopes)}


def register_routes(app) -> None:
    """Add the login, logout and whoami routes directly to ``app`` (covered by ``ROUTE_POLICY``)."""
    app.post("/api/v1/auth/login")(login_route)
    app.post("/api/v1/auth/logout")(logout_route)
    app.get("/api/v1/auth/session")(session_route)


# ------------------------------------------------------------------ Host/Origin guard
BROWSER_NAVIGATION_PATHS = frozenset({"/api/v1/gmail/connect", "/api/v1/gmail/readonly/connect", "/api/v1/gmail/callback"})


def _host_name(value: str) -> str:
    value = value.strip().casefold()
    if value.startswith("["):
        return value[1:].partition("]")[0]
    if value.count(":") == 1:
        return value.partition(":")[0]
    return value


class HostOriginGuard:
    """ASGI middleware against DNS rebinding and cross-site browser requests.

    * ``Host`` must be one of ``API_ALLOWED_HOSTS`` (a rebinding page arrives with its own
      host name, never ``localhost``);
    * an ``Origin`` header must be one of ``API_ALLOWED_ORIGINS`` (none by default: browsers
      never call the API from JavaScript);
    * a browser request marked ``Sec-Fetch-Site: cross-site`` is refused, except a top-level
      GET navigation to the two Gmail OAuth hops; a state-changing browser request must be
      same-origin.
    """

    def __init__(self, app, settings_fn: Callable[[], Settings] | None = None):
        self.app = app
        self.settings_fn = settings_fn

    def problem(self, scope: dict[str, Any]) -> tuple[int, str] | None:
        settings = (self.settings_fn or get_settings)()  # resolved per request
        headers: dict[str, list[str]] = {}
        for raw_name, raw_value in scope.get("headers") or []:
            headers.setdefault(raw_name.decode("latin-1").casefold(), []).append(raw_value.decode("latin-1"))
        hosts = headers.get("host") or []
        if len(hosts) != 1 or _host_name(hosts[0]) not in settings.allowed_hosts:
            return 400, "Invalid Host header."
        origins = headers.get("origin") or []
        if len(origins) > 1 or (origins and origins[0].strip().rstrip("/").casefold() not in settings.allowed_origins):
            return 403, "Cross-origin requests are not allowed."
        site = ((headers.get("sec-fetch-site") or [""])[-1]).strip().casefold()
        mode = ((headers.get("sec-fetch-mode") or [""])[-1]).strip().casefold()
        method = str(scope.get("method") or "GET").upper()
        path = str(scope.get("path") or "")
        navigation = method in {"GET", "HEAD"} and mode == "navigate" and path in BROWSER_NAVIGATION_PATHS
        if site == "cross-site" and not navigation:
            return 403, "Cross-site requests are not allowed."
        if method not in {"GET", "HEAD", "OPTIONS"} and site not in {"", "same-origin", "none"}:
            return 403, "State-changing browser requests must be same-origin."
        return None

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            problem = self.problem(scope)
            if problem is not None:
                response = JSONResponse({"detail": problem[1]}, status_code=problem[0])
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


# ------------------------------------------------------------------------- log redaction
class RedactQueryStrings(logging.Filter):
    """Drop query strings (OAuth codes, tickets) from access-log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                (arg.partition("?")[0] + "?[redacted]") if isinstance(arg, str) and arg.startswith("/") and "?" in arg
                else arg
                for arg in record.args
            )
        return True


def install_log_redaction() -> None:
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(item, RedactQueryStrings) for item in access.filters):
        access.addFilter(RedactQueryStrings())


# ------------------------------------------------------------------------------- CLI
def _read_new_password(from_stdin: bool) -> str:
    if from_stdin:
        return sys.stdin.readline().rstrip("\n")
    first = getpass.getpass("New owner password: ")
    second = getpass.getpass("Repeat it: ")
    if first != second:
        raise SystemExit("The passwords differ; nothing changed.")
    return first


def main(argv: list[str] | None = None, session_factory: Callable[[], Session] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m job_hunter.auth", description="Manage API credentials.")
    commands = parser.add_subparsers(dest="command", required=True)
    password = commands.add_parser("set-password", help="Set or reset the owner password (revokes sessions).")
    password.add_argument("--stdin", action="store_true", help="Read the password from one line of stdin.")
    token = commands.add_parser("create-token", help="Create a scoped service token (printed once).")
    token.add_argument("--name", required=True)
    token.add_argument("--scopes", required=True, help=f"Comma-separated: {', '.join(sorted(SERVICE_SCOPES))}.")
    token.add_argument("--days", type=int, default=None)
    commands.add_parser("list-tokens", help="List credentials (never their secrets).")
    revoke = commands.add_parser("revoke-token", help="Revoke one token by ID.")
    revoke.add_argument("token_id", type=int)
    commands.add_parser("revoke-sessions", help="Log out every owner session and cancel tickets.")
    commands.add_parser("revoke-all", help="Revoke every session, ticket and service token.")
    unlock = commands.add_parser("unlock", help="Clear failed-login throttling (all sources, or one).")
    unlock.add_argument("--source", default=None, help="Only this client address (as shown in the audit log).")
    args = parser.parse_args(argv)

    if session_factory is None:
        from job_hunter.database import SessionLocal, require_current_schema

        require_current_schema()
        session_factory = SessionLocal
    with session_factory() as session:
        if args.command == "set-password":
            try:
                set_owner_password(session, _read_new_password(args.stdin))
            except ValueError as exc:
                print(exc, file=sys.stderr)
                return 2
            print("Owner password set; every existing session was revoked.")
        elif args.command == "create-token":
            try:
                secret, row = create_service_token(session, args.name, args.scopes.split(","), days=args.days)
            except ValueError as exc:
                print(exc, file=sys.stderr)
                return 2
            print(f"Token {row.id} ({row.name}; scopes {', '.join(row.scopes)}; expires {row.expires_at:%Y-%m-%d}).")
            print("Store it now; it is not shown again:")
            print(secret)
        elif args.command == "list-tokens":
            for row in session.scalars(select(ApiToken).order_by(ApiToken.id)).all():
                state = f"revoked ({row.revoked_reason})" if row.revoked_at else (
                    "expired" if (_aware(row.expires_at) or _now()) <= _now() else "active")
                print(f"{row.id}\t{row.kind}\t{row.name}\t{','.join(row.scopes or [])}\t{state}\t"
                      f"expires {row.expires_at:%Y-%m-%d %H:%M}")
        elif args.command == "revoke-token":
            print(f"Revoked {revoke_tokens(session, token_id=args.token_id, reason='revoked with the CLI')} token(s).")
        elif args.command == "revoke-sessions":
            print(f"Revoked {revoke_tokens(session, kinds=('session', 'ticket'), reason='revoke-sessions')} credential(s).")
        elif args.command == "revoke-all":
            print(f"Revoked {revoke_tokens(session, reason='revoke-all')} credential(s).")
        elif args.command == "unlock":
            unlock_login(session, args.source)
            print(f"Login throttling cleared for {args.source or 'every source'}.")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
