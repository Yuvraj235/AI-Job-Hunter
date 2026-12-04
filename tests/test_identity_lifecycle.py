"""P1: employer identity trust expires, is revoked and never silently outlives its basis.

Covers registry removal, the ``identity_verified`` flag turning false, expired confirmations and
their renewal, domain replacement, and the propagation of every loss of trust to derived ATS
boards, stored application gates and prepared or approved packets.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from job_hunter import email_dispatch, employer_identity, models  # noqa: F401 - registers every table
from job_hunter.config import Settings
from job_hunter.database import Base, build_engine
from job_hunter.employer_identity import (
    confirm_employer_board,
    confirm_employer_domain,
    expire_identity_links,
    identity_snapshot,
    record_linked_boards,
    record_trusted_configuration,
    registry_links,
    revoke_employer_link,
)
from job_hunter.models import Application, Approval, AuditEvent, EmployerIdentityLink, Job
from job_hunter.permissions import active_approval_count
from job_hunter.vacancy import employer_domains, verified_identity
from tests.p0_fixtures import ready_job

PASSING_GATES = {"decision": "pass", "reasons": [], "checks": {}}


class Registry:
    """The user's board registry *as it is now* (what ``current_registry_links`` reads)."""

    def __init__(self):
        self.entries: dict = {}

    def set(self, entries: dict) -> dict:
        self.entries = entries
        return entries

    def links(self) -> set:
        return set(registry_links(self.entries))


@pytest.fixture()
def world(tmp_path, monkeypatch):
    engine = build_engine(f"sqlite:///{tmp_path / 'identity.db'}")
    Base.metadata.create_all(engine)
    settings = Settings(_env_file=None, private_data_dir=tmp_path)
    for module in (employer_identity, email_dispatch):
        monkeypatch.setattr(module, "get_settings", lambda: settings)
    registry = Registry()
    monkeypatch.setattr(employer_identity, "current_registry_links", registry.links)
    with sessionmaker(bind=engine, class_=Session, expire_on_commit=False)() as session:
        yield session, registry
    engine.dispose()


def _job_with_packets(session: Session, company: str = "Acme") -> tuple[Job, Application, Application]:
    job = Job(fingerprint=f"fp-{company}", source="greenhouse", title="AI Engineer", company=company,
              eligibility_status="ELIGIBLE_CONFIRMED", score=90, pipeline_status="AWAITING_APPROVAL",
              metadata_json={"application_gates": dict(PASSING_GATES)})
    session.add(job)
    session.flush()
    approved = Application(job_id=job.id, channel="local_email_draft", status="APPROVED", subject="Hi",
                           body="Body", recipient="careers@acme.ai")
    prepared = Application(job_id=job.id, channel="official_application_url", status="AWAITING_APPROVAL")
    sent = Application(job_id=job.id, channel="speculative_email", status="SENT", subject="Earlier",
                       body="Body", recipient="hr@acme.ai", sent_at=datetime.now(UTC))
    session.add_all([approved, prepared, sent])
    session.flush()
    session.add(Approval(entity_type="application", entity_id=str(approved.id), action="email_send",
                         decision="approved", content_sha256="h"))
    session.commit()
    return job, approved, prepared


def _links(session: Session, company_key: str = "acme") -> dict[str, EmployerIdentityLink]:
    rows = session.scalars(select(EmployerIdentityLink).where(EmployerIdentityLink.company_key == company_key)).all()
    return {row.value: row for row in rows}


def _assert_trust_loss_propagated(session: Session, job: Job, approved: Application, prepared: Application):
    session.expire_all()
    job = session.get(Job, job.id)
    assert job.metadata_json["application_gates"]["decision"] == "review"
    assert "Re-evaluation required" in " ".join(job.metadata_json["application_gates"]["reasons"])
    assert job.metadata_json["identity_revalidation_required"]["reason"]
    for packet in (session.get(Application, approved.id), session.get(Application, prepared.id)):
        assert packet.status == "DISMISSED" and packet.result.get("send_blocked") is True
    assert active_approval_count(session, "application", approved.id) == 0
    # A packet already sent is never reported as withdrawn or prevented.
    sent = session.scalar(select(Application).where(Application.status == "SENT"))
    assert sent is not None and sent.sent_at is not None


# ------------------------------------------------------------------------------- registry
@pytest.mark.parametrize("change", ["removed", "flag_false", "flag_missing", "company_renamed"])
def test_registry_change_revokes_stored_links_and_propagates(world, change):
    session, registry = world
    entry = {"company": "Acme", "slug": "acme", "company_url": "https://acme.ai", "identity_verified": True}
    record_trusted_configuration(session, registry.set({"greenhouse": [entry]}))
    record_linked_boards(session, "Acme", [{"provider": "lever", "slug": "acme-jobs",
                                            "evidence_url": "https://acme.ai/careers"}])
    session.commit()
    snapshot = identity_snapshot(session, "Acme")
    assert {d["domain"] for d in snapshot["domains"]} == {"acme.ai"}
    assert {b["slug"] for b in snapshot["boards"]} == {"acme", "acme-jobs"}
    job, approved, prepared = _job_with_packets(session)

    changed = {
        "removed": {},
        "flag_false": {"greenhouse": [{**entry, "identity_verified": False}]},
        "flag_missing": {"greenhouse": [{key: value for key, value in entry.items() if key != "identity_verified"}]},
        "company_renamed": {"greenhouse": [{**entry, "company": "Acme Labs"}]},
    }[change]
    registry.set(changed)
    # Stale trust is never used, even before the next sync records it.
    before_sync = identity_snapshot(session, "Acme")
    assert before_sync["status"] == "unverified"
    assert {item["problem"] for item in before_sync["stale"]} >= {"no longer marked identity_verified in your board registry"}

    record_trusted_configuration(session, changed)
    session.commit()
    links = _links(session)
    assert links["acme.ai"].status == "revoked" and links["acme.ai"].revoked_by == "board_registry"
    assert links["greenhouse:acme"].status == "revoked" and links["greenhouse:acme"].revoked_by == "board_registry"
    assert links["lever:acme-jobs"].status == "revoked" and links["lever:acme-jobs"].revoked_by == "cascade"
    _assert_trust_loss_propagated(session, job, approved, prepared)
    events = {event.event_type for event in session.scalars(select(AuditEvent))}
    assert {"employer_identity_revoked", "employer_identity_loss_propagated", "application_withdrawn"} <= events


def test_registry_can_restore_its_own_revocation_but_never_a_users(world):
    session, registry = world
    entry = {"company": "Acme", "slug": "acme", "company_url": "https://acme.ai", "identity_verified": True}
    record_trusted_configuration(session, registry.set({"greenhouse": [entry]}))
    record_trusted_configuration(session, registry.set({}))
    assert _links(session)["acme.ai"].status == "revoked"
    record_trusted_configuration(session, registry.set({"greenhouse": [entry]}))  # re-added by the user
    assert _links(session)["acme.ai"].status == "verified"

    revoke_employer_link(session, "Acme", "domain", "https://www.acme.ai/", reason="Not their domain")
    record_trusted_configuration(session, registry.set({"greenhouse": [entry]}))
    row = _links(session)["acme.ai"]
    assert row.status == "revoked" and row.revoked_by == "local_user"  # automation cannot undo the user
    assert identity_snapshot(session, "Acme")["domains"] == []
    confirm_employer_domain(session, "Acme", "acme.ai")  # only the user can
    row = _links(session)["acme.ai"]
    assert row.status == "verified" and row.basis == "user_confirmed"


def test_registry_never_replaces_or_renews_a_user_confirmation(world):
    session, registry = world
    confirm_employer_domain(session, "Acme", "acme.ai")
    expires = _links(session)["acme.ai"].expires_at
    entry = {"company": "Acme", "slug": "acme", "company_url": "https://acme.ai", "identity_verified": True}
    record_trusted_configuration(session, registry.set({"greenhouse": [entry]}))
    row = _links(session)["acme.ai"]
    assert row.basis == "user_confirmed" and row.expires_at == expires
    # Removing it from the registry does not revoke what the user confirmed.
    record_trusted_configuration(session, registry.set({}))
    assert _links(session)["acme.ai"].status == "verified"


# --------------------------------------------------------------------------------- expiry
def test_every_link_has_an_explicit_expiry_by_basis(world):
    session, registry = world
    confirm_employer_domain(session, "Acme", "acme.ai")
    confirm_employer_board(session, "Acme", "https://boards.greenhouse.io/acme")
    record_linked_boards(session, "Acme", [{"provider": "lever", "slug": "acme", "evidence_url": "https://acme.ai/jobs"}])
    record_trusted_configuration(session, registry.set({"ashby": [
        {"company": "Beta", "slug": "beta", "company_url": "https://beta.io", "identity_verified": True}]}))
    rows = session.scalars(select(EmployerIdentityLink)).all()
    days = {(row.company_key, row.value): round((row.expires_at - row.verified_at) / timedelta(days=1)) for row in rows}
    assert days == {
        ("acme", "acme.ai"): 365, ("acme", "greenhouse:acme"): 365, ("acme", "lever:acme"): 90,
        ("beta", "beta.io"): 365, ("beta", "ashby:beta"): 365,
    }
    assert all(row.expires_at is not None for row in rows)


def test_an_expired_confirmation_is_not_trusted_and_the_sweep_propagates(world):
    session, _registry = world
    confirm_employer_domain(session, "Acme", "acme.ai")
    record_linked_boards(session, "Acme", [{"provider": "lever", "slug": "acme", "evidence_url": "https://acme.ai/jobs"}])
    session.commit()
    job, approved, prepared = _job_with_packets(session)
    later = datetime.now(UTC) + timedelta(days=366)
    stale = identity_snapshot(session, "Acme", now=later)
    assert stale["status"] == "unverified"
    assert {(item["value"], item["problem"]) for item in stale["stale"]} == {
        ("acme.ai", "expired"), ("lever:acme", "expired")}
    assert expire_identity_links(session, now=later) == 2
    session.commit()
    links = _links(session)
    assert links["acme.ai"].status == "expired" and links["acme.ai"].revoked_by == "expiry"
    assert links["lever:acme"].status in {"expired", "revoked"}
    _assert_trust_loss_propagated(session, job, approved, prepared)
    assert expire_identity_links(session, now=later) == 0  # idempotent


def test_renewal_extends_trust_and_restores_derived_boards(world):
    session, _registry = world
    confirm_employer_domain(session, "Acme", "acme.ai")
    record_linked_boards(session, "Acme", [{"provider": "lever", "slug": "acme", "evidence_url": "https://acme.ai/jobs"}])
    row = _links(session)["acme.ai"]
    row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    session.commit()
    expire_identity_links(session)
    assert identity_snapshot(session, "Acme")["status"] == "unverified"
    confirm_employer_domain(session, "Acme", "acme.ai")  # the user renews
    row = _links(session)["acme.ai"]
    assert row.status == "verified" and row.expires_at > datetime.now(UTC) + timedelta(days=364)
    # A board revoked only because its parent lapsed may be linked again from the renewed domain.
    assert record_linked_boards(session, "Acme", [{"provider": "lever", "slug": "acme",
                                                   "evidence_url": "https://acme.ai/jobs"}]) == ["lever:acme"]
    # Renewing a live confirmation moves its expiry forward.
    row.expires_at = datetime.now(UTC) + timedelta(days=1)
    session.commit()
    confirm_employer_domain(session, "Acme", "acme.ai")
    assert _links(session)["acme.ai"].expires_at > datetime.now(UTC) + timedelta(days=364)


def test_snapshots_carry_expiry_that_vacancy_checks_enforce(world):
    session, _registry = world
    confirm_employer_domain(session, "Acme", "acme.ai")
    snapshot = identity_snapshot(session, "Acme")
    assert snapshot["trust_model"] == "independent_identity_v2" and snapshot["domains"][0]["expires_at"]
    job = ready_job(company="Acme", employer_identity=snapshot)
    assert employer_domains(job) == {"acme.ai"}
    snapshot["domains"][0]["expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    assert verified_identity(ready_job(company="Acme", employer_identity=snapshot))["status"] == "unverified"


# ------------------------------------------------------------------ replacement and revocation
def test_domain_replacement_revokes_the_old_domain_and_everything_derived(world):
    session, _registry = world
    confirm_employer_domain(session, "Acme", "acme.ai")
    record_linked_boards(session, "Acme", [{"provider": "lever", "slug": "acme", "evidence_url": "https://acme.ai/jobs"}])
    confirm_employer_domain(session, "Acme", "acme-labs.com")  # without replace: both stay
    assert {d["domain"] for d in identity_snapshot(session, "Acme")["domains"]} == {"acme.ai", "acme-labs.com"}
    session.commit()
    job, approved, prepared = _job_with_packets(session)

    confirm_employer_domain(session, "Acme", "https://acme.com", replace=True)
    session.commit()
    snapshot = identity_snapshot(session, "Acme")
    assert [d["domain"] for d in snapshot["domains"]] == ["acme.com"] and snapshot["boards"] == []
    links = _links(session)
    assert links["acme.ai"].revoked_by == "local_user" and "Replaced by acme.com" in links["acme.ai"].revoked_reason
    assert links["acme-labs.com"].status == "revoked"
    assert links["lever:acme"].status == "revoked" and links["lever:acme"].revoked_by == "cascade"
    _assert_trust_loss_propagated(session, job, approved, prepared)


@pytest.mark.parametrize("kind,value", [
    ("ats_board", "https://boards.greenhouse.io/ACME/jobs/1"),
    ("ats_board", "greenhouse:Acme"),
    ("domain", "https://careers.acme.ai/"),
])
def test_user_revocation_propagates_to_boards_gates_and_packets(world, kind, value):
    session, _registry = world
    confirm_employer_domain(session, "Acme", "acme.ai")
    confirm_employer_board(session, "Acme", "https://boards.greenhouse.io/acme")
    session.commit()
    job, approved, prepared = _job_with_packets(session)
    assert revoke_employer_link(session, "Acme", kind, value, reason="Wrong company") >= 1
    session.commit()
    revoked = "greenhouse:acme" if kind == "ats_board" else "acme.ai"
    assert _links(session)[revoked].status == "revoked"
    _assert_trust_loss_propagated(session, job, approved, prepared)


def test_revocation_only_touches_the_same_employer(world):
    session, _registry = world
    confirm_employer_domain(session, "A B", "ab-group.com")
    confirm_employer_domain(session, "AB", "ab.com")
    session.commit()
    job, approved, _prepared = _job_with_packets(session, company="AB")
    revoke_employer_link(session, "A B", "domain", "ab-group.com")
    session.commit()
    session.expire_all()
    assert identity_snapshot(session, "AB")["status"] == "verified"
    assert session.get(Job, job.id).metadata_json["application_gates"]["decision"] == "pass"
    assert session.get(Application, approved.id).status == "APPROVED"
