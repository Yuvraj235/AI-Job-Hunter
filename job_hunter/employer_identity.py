"""Independent employer-identity verification (P0 remediation after the second Codex review).

Trust model
-----------
Everything a job source supplies about the employer is a **claim**: its ``company_url``, the
company name, an ATS link, and any page fetched from those (company research only ever reads
the URL the source supplied). Claims are kept as research leads and shown in evidence, but they
never establish who the employer is, so they can never make a page "the employer's own".

Employer identity (an official domain or an ATS board) is established only by:

``user_confirmed``
    The local user explicitly confirmed the domain or board (API ``/employers/identity`` or a
    confirmed employer application URL).
``trusted_configuration``
    An entry in the user's own board registry (``SOURCE_BOARDS_JSON`` or
    ``data/private/source_boards.json``) explicitly marked ``"identity_verified": true``.
    Boards discovered at runtime are merged into the same source list but are never trusted.
``linked_from_verified_domain``
    An ATS board linked from a page on an employer domain that is *already* verified by one of
    the two bases above (the link is evidence published by the verified employer).

Verified links are stored company-wide in ``employer_identity_links``; revocation is recorded,
never deleted, and cascades to boards derived from a revoked domain. A revoked link can only be
re-verified by an explicit user confirmation. The orchestrator attaches a read-only snapshot to
each job dict as ``job["employer_identity"]``; ``vacancy.verified_identity`` re-validates it and
is the only reader of identity in policy code.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from job_hunter.sources.ats import detect_ats_details
from job_hunter.vacancy import (
    IDENTITY_DERIVED_BASES,
    IDENTITY_ROOT_BASES,
    _usable_employer_domain,
    registrable_domain,
)

TRUST_MODEL_VERSION = "independent_identity_v1"
LOCAL_USER = "local_user"


class IdentityError(ValueError):
    """A request to verify something that cannot be an employer's own domain or board."""


def company_key(name: str) -> str:
    return re.sub(r"\W+", "", (name or "").casefold())


def _domain(url_or_domain: str) -> str:
    value = str(url_or_domain or "").strip()
    if not value:
        return ""
    return registrable_domain(value if "://" in value else value.split("/", 1)[0])


def _board_value(provider: str, slug: str) -> str:
    return f"{provider.casefold()}:{re.sub(r'[^a-z0-9]', '', slug.casefold())}"


def _audit(session: Session, event_type: str, company: str, details: dict[str, Any]) -> None:
    from job_hunter.models import AuditEvent

    session.add(
        AuditEvent(
            event_type=event_type,
            entity_type="employer",
            entity_id=company_key(company)[:100],
            details={"company": company[:300], "trust_model": TRUST_MODEL_VERSION, **details},
        )
    )


def identity_snapshot(session: Session | None, company: str) -> dict[str, Any]:
    """The verified identity for ``company`` as stored, for ``job["employer_identity"]``."""
    key = company_key(company)
    snapshot: dict[str, Any] = {
        "company_key": key, "status": "unverified", "domains": [], "boards": [], "trust_model": TRUST_MODEL_VERSION,
    }
    if session is None or not key:
        return snapshot
    from job_hunter.models import EmployerIdentityLink

    rows = session.scalars(
        select(EmployerIdentityLink).where(
            EmployerIdentityLink.company_key == key, EmployerIdentityLink.status == "verified"
        )
    ).all()
    domain_rows = {
        row.id: row for row in rows if row.kind == "domain" and row.basis in IDENTITY_ROOT_BASES
    }
    snapshot["domains"] = [
        {
            "domain": row.value, "basis": row.basis, "evidence_url": row.evidence_url,
            "verified_by": row.verified_by, "verified_at": row.verified_at.isoformat() if row.verified_at else "",
        }
        for row in domain_rows.values()
    ]
    for row in rows:
        if row.kind != "ats_board":
            continue
        if row.basis in IDENTITY_DERIVED_BASES and row.parent_id not in domain_rows:
            continue  # derived from a domain that is no longer verified
        if row.basis not in IDENTITY_ROOT_BASES | IDENTITY_DERIVED_BASES:
            continue
        provider, _, slug = row.value.partition(":")
        snapshot["boards"].append(
            {
                "provider": provider, "slug": slug, "basis": row.basis, "evidence_url": row.evidence_url,
                "verified_by": row.verified_by, "verified_at": row.verified_at.isoformat() if row.verified_at else "",
            }
        )
    if snapshot["domains"] or snapshot["boards"]:
        snapshot["status"] = "verified"
    return snapshot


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
):
    from job_hunter.models import EmployerIdentityLink

    key = company_key(company)
    row = session.scalar(
        select(EmployerIdentityLink).where(
            EmployerIdentityLink.company_key == key,
            EmployerIdentityLink.kind == kind,
            EmployerIdentityLink.value == value,
        )
    )
    now = datetime.now(UTC)
    if row is not None:
        if row.status == "revoked" and basis != "user_confirmed":
            return None  # Only the user may re-verify something that was revoked.
        if row.status == "verified" and row.basis in IDENTITY_ROOT_BASES and basis not in IDENTITY_ROOT_BASES:
            return row  # Never downgrade an independent root basis to a derived one.
        if row.status == "verified" and row.basis == basis and row.evidence_url == evidence_url:
            return row
        previous = {"status": row.status, "basis": row.basis}
        row.status, row.basis, row.evidence_url, row.verified_by = "verified", basis, evidence_url[:1000], verified_by
        row.parent_id, row.verified_at, row.revoked_at, row.note = parent_id, now, None, note[:2000]
    else:
        previous = {}
        row = EmployerIdentityLink(
            company_key=key, company=company[:300], kind=kind, value=value, status="verified", basis=basis,
            evidence_url=evidence_url[:1000], verified_by=verified_by, parent_id=parent_id, note=note[:2000],
            verified_at=now, created_at=now,
        )
        session.add(row)
    session.flush()
    _audit(session, "employer_identity_verified", company, {
        "kind": kind, "value": value, "basis": basis, "evidence_url": evidence_url[:500],
        "verified_by": verified_by, "previous": previous,
    })
    return row


def confirm_employer_domain(
    session: Session, company: str, url_or_domain: str, *, actor: str = LOCAL_USER, note: str = ""
):
    """Record the local user's explicit confirmation that ``url_or_domain`` is ``company``'s own."""
    if actor != LOCAL_USER:
        raise IdentityError("Only the local user can confirm an employer's identity.")
    if not company_key(company):
        raise IdentityError("A company name is required.")
    domain = _domain(url_or_domain)
    if not _usable_employer_domain(domain) or detect_ats_details(str(url_or_domain or "")):
        raise IdentityError("Shared, ATS, hosting, social and job-board domains cannot be an employer's own domain.")
    evidence = str(url_or_domain if "://" in str(url_or_domain) else f"https://{domain}/")
    return _upsert(session, company=company, kind="domain", value=domain, basis="user_confirmed",
                   evidence_url=evidence, verified_by=actor, note=note)


def confirm_employer_board(session: Session, company: str, url: str, *, actor: str = LOCAL_USER, note: str = ""):
    """Record the local user's explicit confirmation that an ATS board is ``company``'s own."""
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
    """Verify domains and boards from the user's own board registry entries marked
    ``"identity_verified": true``. Unmarked entries and discovered boards stay claims."""
    recorded = 0
    for provider, entries in (registry or {}).items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("identity_verified") is not True:
                continue
            company, slug = str(entry.get("company") or ""), str(entry.get("slug") or "")
            if not company_key(company) or not slug:
                continue
            if _upsert(session, company=company, kind="ats_board", value=_board_value(str(provider), slug),
                       basis="trusted_configuration", evidence_url="board registry", verified_by="board_registry"):
                recorded += 1
            domain = _domain(str(entry.get("company_url") or ""))
            if _usable_employer_domain(domain) and _upsert(
                session, company=company, kind="domain", value=domain, basis="trusted_configuration",
                evidence_url=str(entry.get("company_url") or ""), verified_by="board_registry",
            ):
                recorded += 1
    return recorded


def record_linked_boards(session: Session, company: str, boards: list[dict[str, Any]]) -> list[str]:
    """Verify ATS boards found as links on pages of an *already verified* employer domain.

    A link found on a page that is not on a verified domain (for example research of the job
    source's claimed company URL) is ignored: it stays a claim.
    """
    from job_hunter.models import EmployerIdentityLink

    key = company_key(company)
    domain_rows = {
        row.value: row
        for row in session.scalars(
            select(EmployerIdentityLink).where(
                EmployerIdentityLink.company_key == key,
                EmployerIdentityLink.kind == "domain",
                EmployerIdentityLink.status == "verified",
            )
        ).all()
        if row.basis in IDENTITY_ROOT_BASES
    }
    recorded: list[str] = []
    for board in boards or []:
        if not isinstance(board, dict):
            continue
        evidence_url = str(board.get("evidence_url") or "")
        parent = domain_rows.get(_domain(evidence_url))
        provider, slug = str(board.get("provider") or ""), str(board.get("slug") or "")
        if parent is None or not provider or not slug:
            continue
        row = _upsert(session, company=company, kind="ats_board", value=_board_value(provider, slug),
                      basis="linked_from_verified_domain", evidence_url=evidence_url,
                      verified_by="company_research", parent_id=parent.id)
        if row is not None:
            recorded.append(row.value)
    return recorded


def revoke_employer_link(
    session: Session, company: str, kind: str, value: str, *, actor: str = LOCAL_USER, reason: str = ""
) -> int:
    """Revoke a verified domain or board (and every board derived from a revoked domain)."""
    from job_hunter.models import EmployerIdentityLink

    key = company_key(company)
    if kind == "domain":
        value = _domain(value)
    elif kind == "ats_board" and "://" in value:
        details = detect_ats_details(value)
        value = _board_value(details["provider"], details["slug"]) if details else value
    row = session.scalar(
        select(EmployerIdentityLink).where(
            EmployerIdentityLink.company_key == key, EmployerIdentityLink.kind == kind, EmployerIdentityLink.value == value
        )
    )
    if row is None or row.status == "revoked":
        return 0
    now = datetime.now(UTC)
    revoked = [row]
    if kind == "domain":
        revoked += session.scalars(
            select(EmployerIdentityLink).where(
                EmployerIdentityLink.parent_id == row.id, EmployerIdentityLink.status == "verified"
            )
        ).all()
    for item in revoked:
        item.status, item.revoked_at = "revoked", now
        _audit(session, "employer_identity_revoked", company, {
            "kind": item.kind, "value": item.value, "basis": item.basis, "actor": actor, "reason": reason[:500],
        })
    session.flush()
    return len(revoked)
