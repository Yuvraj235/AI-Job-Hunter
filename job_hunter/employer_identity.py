"""Independent employer-identity verification, with expiry and revocation propagation.

Trust model
-----------
Everything a job source supplies about the employer is a **claim**: its ``company_url``, the
company name, an ATS link, and any page fetched from those. Claims are kept as research leads
and shown in evidence, but they never establish who the employer is.

Employer identity (an official domain or an ATS board) is established only by:

``user_confirmed``
    The local user explicitly confirmed the domain or board. Valid for
    ``IDENTITY_CONFIRMATION_TTL_DAYS`` (365) from the latest confirmation; confirming again
    renews it.
``trusted_configuration``
    An entry in the user's own board registry (``SOURCE_BOARDS_JSON`` or
    ``data/private/source_boards.json``) marked ``"identity_verified": true``. Valid only while
    the *current* registry still contains that entry with the flag (checked on every read, not
    only when the registry is synced) and for ``IDENTITY_REGISTRY_TTL_DAYS`` from the last sync
    that observed it. Removing the entry or clearing the flag revokes the link at the next sync
    (``record_trusted_configuration``) and makes it unusable immediately.
``linked_from_verified_domain``
    An ATS board linked from a page on an employer domain that is itself currently valid under
    one of the two bases above. Valid while that parent domain is valid and for
    ``IDENTITY_LINKED_BOARD_TTL_DAYS`` (90) from the last time research observed the link.

Keys and domains: ``employer_key`` keeps punctuation and word boundaries (``"A B"`` is not
``"AB"``); domains are public registrable domains under the full Public Suffix List (private
hosting suffixes included); IP literals, localhost, private and reserved names are refused.
See ``job_hunter.domains``.

Lifecycle: ``verified`` → ``expired`` (time) or ``revoked`` (user, registry sync, domain
replacement, or cascade from a revoked/expired parent domain). Rows are never deleted. A revoked
or expired link is re-verified only by the basis that may establish it again: the user (any
link), a registry sync (links the registry itself had revoked, or registry links that expired),
or research re-observing a board on a currently valid domain (derived links revoked by cascade
or expired). A link the user revoked is re-verified only by the user.

Every loss of trust is propagated: derived boards are revoked, stored application gates of the
company's jobs that had passed are reset to ``review``, and every packet that is not yet handed
to Gmail is withdrawn (approvals revoked) through the serialized dispatch state machine.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from job_hunter.config import get_settings
from job_hunter.domains import KEY_VERSION, board_slug_key, employer_key, host_of, is_ip_literal
from job_hunter.sources.ats import detect_ats_details
from job_hunter.vacancy import (
    IDENTITY_DERIVED_BASES,
    IDENTITY_ROOT_BASES,
    _usable_employer_domain,
    registrable_domain,
)

TRUST_MODEL_VERSION = "independent_identity_v2"
LOCAL_USER = "local_user"
REGISTRY_ACTOR = "board_registry"
CASCADE_ACTOR = "cascade"
#: Who may re-verify a link that is revoked or expired (see the module docstring).
_REVERIFY = {
    "user_confirmed": None,  # always
    "trusted_configuration": {REGISTRY_ACTOR, "expiry"},
    "linked_from_verified_domain": {CASCADE_ACTOR, "expiry"},
}


class IdentityError(ValueError):
    """A request to verify something that cannot be an employer's own domain or board."""


def company_key(name: str) -> str:
    """The collision-resistant employer key (``job_hunter.domains.employer_key``)."""
    return employer_key(name)


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _ttl(basis: str) -> timedelta:
    settings = get_settings()
    days = {
        "user_confirmed": settings.identity_confirmation_ttl_days,
        "trusted_configuration": settings.identity_registry_ttl_days,
        "linked_from_verified_domain": settings.identity_linked_board_ttl_days,
    }.get(basis, 0)
    return timedelta(days=days)


def _domain(url_or_domain: str) -> str:
    return registrable_domain(str(url_or_domain or "").strip())


def _board_value(provider: str, slug: str) -> str:
    return f"{provider.casefold()}:{board_slug_key(slug)}"


def _audit(session: Session, event_type: str, company: str, details: dict[str, Any]) -> None:
    from job_hunter.models import AuditEvent

    session.add(
        AuditEvent(
            event_type=event_type,
            entity_type="employer",
            entity_id=hashlib.sha256(company_key(company).encode("utf-8")).hexdigest()[:32],
            details={"company": company[:300], "company_key": company_key(company)[:300],
                     "trust_model": TRUST_MODEL_VERSION, **details},
        )
    )


# ------------------------------------------------------------------------- registry
def registry_links(registry: dict[str, Any] | None) -> dict[tuple[str, str, str], dict[str, str]]:
    """``{(company_key, kind, value): {company, evidence_url}}`` for every registry entry the
    user marked ``"identity_verified": true`` (unmarked entries stay claims)."""
    links: dict[tuple[str, str, str], dict[str, str]] = {}
    for provider, entries in (registry or {}).items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("identity_verified") is not True:
                continue
            company, slug = str(entry.get("company") or ""), str(entry.get("slug") or "")
            key = company_key(company)
            if not key or not board_slug_key(slug):
                continue
            links[(key, "ats_board", _board_value(str(provider), slug))] = {
                "company": company, "evidence_url": "board registry",
            }
            company_url = str(entry.get("company_url") or "")
            domain = _domain(company_url)
            if _usable_employer_domain(domain):
                links[(key, "domain", domain)] = {"company": company, "evidence_url": company_url}
    return links


_REGISTRY_CACHE: dict[str, Any] = {}


def current_registry_links() -> set[tuple[str, str, str]]:
    """The links the user's registry establishes *now* (cached on the file's or variable's content)."""
    from job_hunter.sources.api_sources import load_user_board_registry

    registry = load_user_board_registry()
    signature = hashlib.sha256(json.dumps(registry, sort_keys=True, default=str).encode("utf-8")).hexdigest()
    if _REGISTRY_CACHE.get("signature") != signature:
        _REGISTRY_CACHE.clear()
        _REGISTRY_CACHE.update(signature=signature, links=set(registry_links(registry)))
    return set(_REGISTRY_CACHE["links"])


# ------------------------------------------------------------------------- validity
def _row_problem(row: Any, now: datetime, registry: set[tuple[str, str, str]]) -> str:
    """Why a stored link cannot be used right now ("" when it can)."""
    if row.status != "verified":
        return row.status
    if row.basis not in IDENTITY_ROOT_BASES | IDENTITY_DERIVED_BASES:
        return "unknown basis"
    expires = _aware(row.expires_at)
    if expires is None or expires <= now:
        return "expired"
    if row.basis == "trusted_configuration" and (row.company_key, row.kind, row.value) not in registry:
        return "no longer marked identity_verified in your board registry"
    return ""


def identity_snapshot(
    session: Session | None,
    company: str,
    *,
    now: datetime | None = None,
    registry: set[tuple[str, str, str]] | None = None,
) -> dict[str, Any]:
    """The identity usable for ``company`` *now*, for ``job["employer_identity"]``.

    Expired links, registry links whose entry is gone, and boards derived from a domain that is
    no longer usable are excluded (and listed under ``stale``), even before any sweep or sync
    records the change.
    """
    key = company_key(company)
    snapshot: dict[str, Any] = {
        "company_key": key, "status": "unverified", "domains": [], "boards": [], "stale": [],
        "trust_model": TRUST_MODEL_VERSION, "key_version": KEY_VERSION,
    }
    if session is None or not key:
        return snapshot
    from job_hunter.models import EmployerIdentityLink

    current = _aware(now) or _now()
    rows = session.scalars(
        select(EmployerIdentityLink).where(
            EmployerIdentityLink.company_key == key, EmployerIdentityLink.status == "verified"
        )
    ).all()
    if not rows:
        return snapshot
    registry = current_registry_links() if registry is None else registry

    def entry(row: Any) -> dict[str, Any]:
        return {
            "basis": row.basis, "evidence_url": row.evidence_url, "verified_by": row.verified_by,
            "verified_at": _aware(row.verified_at).isoformat() if row.verified_at else "",
            "expires_at": _aware(row.expires_at).isoformat() if row.expires_at else "",
        }

    valid_domains: dict[int, Any] = {}
    for row in rows:
        if row.kind != "domain":
            continue
        problem = _row_problem(row, current, registry) or ("" if row.basis in IDENTITY_ROOT_BASES else "not a root basis")
        if problem:
            snapshot["stale"].append({"kind": row.kind, "value": row.value, "problem": problem})
            continue
        valid_domains[row.id] = row
        snapshot["domains"].append({"domain": row.value, **entry(row)})
    for row in rows:
        if row.kind != "ats_board":
            continue
        problem = _row_problem(row, current, registry)
        if not problem and row.basis in IDENTITY_DERIVED_BASES and row.parent_id not in valid_domains:
            problem = "its parent domain is no longer verified"
        if problem:
            snapshot["stale"].append({"kind": row.kind, "value": row.value, "problem": problem})
            continue
        provider, _, slug = row.value.partition(":")
        snapshot["boards"].append({"provider": provider, "slug": slug, **entry(row)})
    if snapshot["domains"] or snapshot["boards"]:
        snapshot["status"] = "verified"
    return snapshot


# --------------------------------------------------------------------------- writes
def _upsert(
    session: Session,
    *,
    company: str,
    kind: str,
    value: str,
    basis: str,
    evidence_url: str,
    verified_by: str,
    parent_id: int | None = None,
    note: str = "",
    now: datetime | None = None,
):
    """Verify or renew one link. Returns the row, or None when this basis may not (re)verify it."""
    from job_hunter.models import EmployerIdentityLink

    key = company_key(company)
    current = _aware(now) or _now()
    expires = current + _ttl(basis)
    row = session.scalar(
        select(EmployerIdentityLink).where(
            EmployerIdentityLink.company_key == key,
            EmployerIdentityLink.kind == kind,
            EmployerIdentityLink.value == value,
        )
    )
    if row is not None:
        if row.status in {"revoked", "expired"}:
            allowed = _REVERIFY.get(basis)
            if allowed is not None and (row.revoked_by or "") not in allowed:
                return None  # e.g. the user revoked it: only the user may verify it again
        elif row.basis == "user_confirmed" and basis != "user_confirmed":
            return row  # the user's own confirmation is never replaced (or renewed) by automation
        elif row.basis in IDENTITY_ROOT_BASES and basis not in IDENTITY_ROOT_BASES:
            return row  # never downgrade an independent root basis to a derived one
        elif row.basis == basis:
            row.last_observed_at, row.expires_at = current, expires
            if basis == "user_confirmed":
                row.verified_at, row.verified_by = current, verified_by
            if evidence_url and row.evidence_url != evidence_url[:1000]:
                row.evidence_url = evidence_url[:1000]
            if parent_id is not None:
                row.parent_id = parent_id
            session.flush()
            _audit(session, "employer_identity_renewed", company, {
                "kind": kind, "value": value, "basis": basis, "expires_at": expires.isoformat(),
            })
            return row
        previous = {"status": row.status, "basis": row.basis, "revoked_by": row.revoked_by}
        row.status, row.basis, row.evidence_url, row.verified_by = "verified", basis, evidence_url[:1000], verified_by
        row.parent_id, row.verified_at, row.last_observed_at, row.expires_at = parent_id, current, current, expires
        row.revoked_at, row.revoked_by, row.revoked_reason = None, "", ""
        row.note = note[:2000] or row.note
        row.key_version = KEY_VERSION
    else:
        previous = {}
        row = EmployerIdentityLink(
            company_key=key, company=company[:300], kind=kind, value=value, status="verified", basis=basis,
            evidence_url=evidence_url[:1000], verified_by=verified_by, parent_id=parent_id, note=note[:2000],
            verified_at=current, last_observed_at=current, expires_at=expires, created_at=current,
            key_version=KEY_VERSION,
        )
        session.add(row)
    session.flush()
    _audit(session, "employer_identity_verified", company, {
        "kind": kind, "value": value, "basis": basis, "evidence_url": evidence_url[:500],
        "verified_by": verified_by, "expires_at": expires.isoformat(), "previous": previous,
    })
    return row


def _public_domain_or_error(url_or_domain: str) -> str:
    raw = str(url_or_domain or "").strip()
    domain = _domain(raw)
    if not domain:
        if is_ip_literal(host_of(raw)):
            raise IdentityError("An IP address cannot be an employer's domain.")
        raise IdentityError(
            "Not a public domain: localhost, single-label, private, reserved and unknown-suffix names "
            "and public suffixes themselves are refused."
        )
    return domain


def confirm_employer_domain(
    session: Session, company: str, url_or_domain: str, *, actor: str = LOCAL_USER, note: str = "",
    replace: bool = False,
):
    """Record (or renew) the local user's explicit confirmation that ``url_or_domain`` is
    ``company``'s own. ``replace=True`` revokes every other domain verified for the company
    (and the boards derived from it) and propagates that loss of trust."""
    if actor != LOCAL_USER:
        raise IdentityError("Only the local user can confirm an employer's identity.")
    if not company_key(company):
        raise IdentityError("A company name is required.")
    domain = _public_domain_or_error(url_or_domain)
    if not _usable_employer_domain(domain) or detect_ats_details(str(url_or_domain or "")):
        raise IdentityError(
            "Shared, ATS, hosting-platform, webmail, social and job-board domains cannot be an employer's own domain."
        )
    evidence = str(url_or_domain if "://" in str(url_or_domain) else f"https://{domain}/")
    row = _upsert(session, company=company, kind="domain", value=domain, basis="user_confirmed",
                  evidence_url=evidence, verified_by=actor, note=note)
    if replace:
        from job_hunter.models import EmployerIdentityLink

        others = session.scalars(
            select(EmployerIdentityLink).where(
                EmployerIdentityLink.company_key == company_key(company), EmployerIdentityLink.kind == "domain",
                EmployerIdentityLink.status == "verified", EmployerIdentityLink.value != domain,
            )
        ).all()
        if others:
            _revoke_rows(session, company, others, revoked_by=actor, reason=f"Replaced by {domain}.")
            propagate_identity_loss(session, company, f"The employer's domain was replaced by {domain}.")
    return row


def confirm_employer_board(session: Session, company: str, url: str, *, actor: str = LOCAL_USER, note: str = ""):
    """Record (or renew) the local user's explicit confirmation that an ATS board is ``company``'s own."""
    if actor != LOCAL_USER:
        raise IdentityError("Only the local user can confirm an employer's identity.")
    if not company_key(company):
        raise IdentityError("A company name is required.")
    details = detect_ats_details(str(url or ""))
    if not details:
        raise IdentityError("Not a recognised ATS board URL.")
    return _upsert(session, company=company, kind="ats_board", value=_board_value(details["provider"], details["slug"]),
                   basis="user_confirmed", evidence_url=str(url), verified_by=actor, note=note)


def record_trusted_configuration(session: Session, registry: dict[str, Any]) -> int:
    """Synchronize registry-based identity with the user's registry *as it is now*.

    Entries marked ``"identity_verified": true`` are verified or renewed; every stored
    ``trusted_configuration`` link whose entry was removed or whose flag is no longer true is
    revoked (``revoked_by="board_registry"``) and the loss of trust is propagated. Returns the
    number of links verified, renewed or revoked.
    """
    from job_hunter.models import EmployerIdentityLink

    desired = registry_links(registry)
    changed = 0
    for (_key, kind, value), info in desired.items():
        if _upsert(session, company=info["company"], kind=kind, value=value, basis="trusted_configuration",
                   evidence_url=info["evidence_url"], verified_by=REGISTRY_ACTOR):
            changed += 1
    stale = [
        row for row in session.scalars(
            select(EmployerIdentityLink).where(
                EmployerIdentityLink.basis == "trusted_configuration", EmployerIdentityLink.status == "verified"
            )
        ).all()
        if (row.company_key, row.kind, row.value) not in desired
    ]
    companies: dict[str, str] = {}
    for row in stale:
        _revoke_rows(session, row.company, [row], revoked_by=REGISTRY_ACTOR,
                     reason="Removed from the board registry, or no longer marked identity_verified.")
        companies[row.company_key] = row.company
        changed += 1
    for company in companies.values():
        propagate_identity_loss(session, company, "A board-registry identity entry was removed or unflagged.")
    return changed


def record_linked_boards(session: Session, company: str, boards: list[dict[str, Any]]) -> list[str]:
    """Verify (or renew) ATS boards found as links on pages of a *currently valid* employer
    domain. A link on any other page stays a claim."""
    from job_hunter.models import EmployerIdentityLink

    snapshot = identity_snapshot(session, company)
    valid = {entry["domain"] for entry in snapshot["domains"]}
    key = company_key(company)
    domain_rows = {
        row.value: row
        for row in session.scalars(
            select(EmployerIdentityLink).where(
                EmployerIdentityLink.company_key == key, EmployerIdentityLink.kind == "domain",
                EmployerIdentityLink.status == "verified",
            )
        ).all()
        if row.value in valid
    }
    recorded: list[str] = []
    for board in boards or []:
        if not isinstance(board, dict):
            continue
        evidence_url = str(board.get("evidence_url") or "")
        parent = domain_rows.get(_domain(evidence_url))
        provider, slug = str(board.get("provider") or ""), str(board.get("slug") or "")
        if parent is None or not provider or not board_slug_key(slug):
            continue
        row = _upsert(session, company=company, kind="ats_board", value=_board_value(provider, slug),
                      basis="linked_from_verified_domain", evidence_url=evidence_url,
                      verified_by="company_research", parent_id=parent.id)
        if row is not None:
            recorded.append(row.value)
    return recorded


def _revoke_rows(session: Session, company: str, rows: list[Any], *, revoked_by: str, reason: str,
                 status: str = "revoked") -> int:
    """Revoke (or expire) rows and, for domains, every board derived from them."""
    from job_hunter.models import EmployerIdentityLink

    now = _now()
    count = 0
    queue: list[tuple[Any, str, str, str]] = [(row, revoked_by, reason, status) for row in rows]
    while queue:
        row, by, why, new_status = queue.pop(0)
        if row.status != "verified":
            continue
        row.status, row.revoked_at, row.revoked_by, row.revoked_reason = new_status, now, by[:100], why[:2000]
        count += 1
        _audit(session, f"employer_identity_{new_status}", company, {
            "kind": row.kind, "value": row.value, "basis": row.basis, "actor": by, "reason": why[:500],
        })
        if row.kind == "domain":
            children = session.scalars(
                select(EmployerIdentityLink).where(
                    EmployerIdentityLink.parent_id == row.id, EmployerIdentityLink.status == "verified"
                )
            ).all()
            queue.extend(
                (child, CASCADE_ACTOR, f"Derived from {row.value}, which is no longer verified.", "revoked")
                for child in children
            )
    session.flush()
    return count


def revoke_employer_link(
    session: Session, company: str, kind: str, value: str, *, actor: str = LOCAL_USER, reason: str = ""
) -> int:
    """Revoke a verified domain or board (and every board derived from a revoked domain), then
    propagate the loss of trust to the company's jobs and packets."""
    from job_hunter.models import EmployerIdentityLink

    key = company_key(company)
    if kind == "domain":
        value = _domain(value)
    elif kind == "ats_board" and "://" in value:
        details = detect_ats_details(value)
        value = _board_value(details["provider"], details["slug"]) if details else value
    elif kind == "ats_board" and ":" in value:
        provider, _, slug = value.partition(":")
        value = _board_value(provider, slug)
    row = session.scalar(
        select(EmployerIdentityLink).where(
            EmployerIdentityLink.company_key == key, EmployerIdentityLink.kind == kind, EmployerIdentityLink.value == value
        )
    )
    if row is None or row.status != "verified":
        return 0
    revoked = _revoke_rows(session, company, [row], revoked_by=actor, reason=reason or "Revoked.")
    propagate_identity_loss(session, company, f"Employer identity revoked ({kind} {value}).")
    return revoked


def expire_identity_links(session: Session, *, now: datetime | None = None) -> int:
    """Record links whose time ran out as ``expired`` (reads already ignore them) and propagate."""
    from job_hunter.models import EmployerIdentityLink

    current = _aware(now) or _now()
    rows = [
        row for row in session.scalars(
            select(EmployerIdentityLink).where(EmployerIdentityLink.status == "verified")
        ).all()
        if (_aware(row.expires_at) or current) <= current
    ]
    companies: dict[str, str] = {}
    for row in rows:
        if row.status != "verified":
            continue  # already expired as a child of an earlier row
        _revoke_rows(session, row.company, [row], revoked_by="expiry", reason="The verification expired.",
                     status="expired")
        companies[row.company_key] = row.company
    for company in companies.values():
        propagate_identity_loss(session, company, "An employer identity verification expired.")
    return len(rows)


# ---------------------------------------------------------------------- propagation
def propagate_identity_loss(session: Session, company: str, reason: str) -> dict[str, int]:
    """Make every decision that relied on the lost identity re-evaluate.

    * Stored application gates of the company's jobs that had passed become ``review``.
    * Every packet that has not been handed to Gmail is withdrawn and its approvals revoked
      (serialized with send reservation and dispatch; an email already handed over is only
      recorded, never reported as prevented).
    The next pipeline run re-derives every gate from the identity that remains.
    """
    from job_hunter.email_dispatch import withdraw_application
    from job_hunter.models import Job

    key = company_key(company)
    session.flush()
    jobs = [job for job in session.scalars(select(Job)).all() if company_key(job.company) == key]
    withdrawable = {
        "DRAFT_READY", "AWAITING_APPROVAL", "APPROVED", "MANUAL_ACTION_REQUIRED", "prepared", "draft_only",
        "SENDING", "SEND_UNCERTAIN",
    }
    now = _now().isoformat()
    counts = {"jobs": 0, "packets_withdrawn": 0}
    targets: list[int] = []
    for job in jobs:
        metadata = dict(job.metadata_json or {})
        gates = metadata.get("application_gates")
        if isinstance(gates, dict) and gates.get("decision") == "pass":
            metadata["application_gates"] = {
                **gates, "decision": "review",
                "reasons": [*list(gates.get("reasons") or []), f"Re-evaluation required: {reason}"],
            }
        metadata["identity_revalidation_required"] = {"reason": reason[:500], "at": now}
        job.metadata_json = metadata
        counts["jobs"] += 1
        targets.extend(application.id for application in job.applications if application.status in withdrawable)
    _audit(session, "employer_identity_loss_propagated", company, {"reason": reason[:500], "jobs": counts["jobs"],
                                                                    "packets": len(targets)})
    for application_id in targets:
        outcome = withdraw_application(session, application_id, reason=f"Employer identity no longer verified: {reason}"[:1000],
                                       actor="identity_revocation", only_if_status=withdrawable)
        if not outcome.get("refused"):
            counts["packets_withdrawn"] += 1
    return counts
