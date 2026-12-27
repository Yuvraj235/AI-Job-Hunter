from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session, sessionmaker

from job_hunter.config import Settings
from job_hunter.database import Base, build_engine
from job_hunter.models import Application, Approval, AppSetting, FollowUp, Job, StatusTransition
from job_hunter.permissions import (
    EXTERNAL_ACTIONS,
    OutboundAction,
    PermissionDenied,
    PermissionGuard,
    content_sha256,
)
from job_hunter.statuses import (
    ApplicationStatus,
    InvalidTransition,
    PipelineStatus,
    can_transition_pipeline,
    record_transition,
    transition_application,
    transition_job,
)

# These tests exercise the send and hand-off machinery; the verifier gate is tested in test_verifier.py.
pytestmark = pytest.mark.usefixtures("verifier_passes")


@pytest.fixture()
def session():
    engine = build_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)
    with factory() as db:
        yield db
    engine.dispose()


def _open_settings(**overrides) -> Settings:
    values = dict(
        _env_file=None,
        dry_run=False,
        auto_submit_enabled=True,
        email_send_enabled=True,
        contact_form_submit_enabled=True,
        follow_up_send_enabled=True,
        applications_per_day=2,
    )
    values.update(overrides)
    return Settings(**values)


def test_defaults_keep_every_outbound_control_off():
    settings = Settings(_env_file=None)
    assert settings.dry_run is True
    assert settings.auto_submit_enabled is False
    assert settings.email_send_enabled is False
    assert settings.contact_form_submit_enabled is False
    assert settings.follow_up_send_enabled is False
    assert settings.relocation_enabled is False
    assert settings.english_only is True
    assert settings.outbound_approval_required is True
    guard = PermissionGuard(settings)
    for action in EXTERNAL_ACTIONS:
        decision = guard.check(action)
        assert not decision.allowed
        assert any("DRY_RUN" in reason for reason in decision.reasons)
    assert guard.check(OutboundAction.RESEARCH).allowed
    assert guard.check(OutboundAction.DRAFT_PREPARATION).allowed
    assert guard.check(OutboundAction.FORM_PREFILL).allowed


def test_each_action_has_its_own_switch():
    guard = PermissionGuard(_open_settings(email_send_enabled=False, outbound_approval_required=False))
    assert not guard.check(OutboundAction.EMAIL_SEND).allowed
    assert not guard.check(OutboundAction.FOLLOW_UP_SEND).allowed  # needs email sending too
    assert guard.check(OutboundAction.APPLICATION_SUBMIT).allowed
    assert guard.check(OutboundAction.CONTACT_FORM_SUBMIT).allowed


def test_emergency_stop_in_database_blocks_everything(session):
    session.add(AppSetting(key="emergency_stop", value={"enabled": True}))
    session.commit()
    guard = PermissionGuard(_open_settings(outbound_approval_required=False), session)
    for action in OutboundAction:
        decision = guard.check(action)
        assert not decision.allowed
        assert "Emergency stop is active." in decision.reasons
    with pytest.raises(PermissionDenied):
        guard.require(OutboundAction.RESEARCH)


def test_approval_is_bound_to_exact_content_and_expires(session):
    guard = PermissionGuard(_open_settings(), session)
    # PermissionGuard also requires the approved packet to exist in an approved state.
    job = Job(fingerprint="approval-binding", source="test", title="AI Engineer", company="X")
    session.add(job)
    session.flush()
    for index in (1, 2, 3):
        session.add(Application(id=index, job_id=job.id, channel=f"local_email_draft_{index}", status="APPROVED"))
    session.commit()
    digest = content_sha256("subject", "body")
    assert not guard.check(OutboundAction.EMAIL_SEND, entity_type="application", entity_id=1, content_hash=digest).allowed
    session.add(Approval(entity_type="application", entity_id="1", action="email_send", content_sha256=digest))
    session.commit()
    assert guard.check(OutboundAction.EMAIL_SEND, entity_type="application", entity_id=1, content_hash=digest).allowed
    changed = content_sha256("subject", "edited body")
    assert not guard.check(OutboundAction.EMAIL_SEND, entity_type="application", entity_id=1, content_hash=changed).allowed
    # An approval for one action never authorises another.
    assert not guard.check(
        OutboundAction.APPLICATION_SUBMIT, entity_type="application", entity_id=1, content_hash=digest
    ).allowed
    session.add(
        Approval(entity_type="application", entity_id="2", action="email_send", content_sha256=digest,
                 expires_at=datetime.now(UTC) - timedelta(minutes=1))
    )
    session.commit()
    assert not guard.check(OutboundAction.EMAIL_SEND, entity_type="application", entity_id=2, content_hash=digest).allowed
    session.add(
        Approval(entity_type="application", entity_id="3", action="email_send", content_sha256="")
    )
    session.commit()
    assert not guard.check(
        OutboundAction.EMAIL_SEND, entity_type="application", entity_id=3, content_hash=digest
    ).allowed
    assert not guard.check(
        OutboundAction.EMAIL_SEND, entity_type="application", entity_id=1, content_hash=""
    ).allowed


def test_daily_outbound_cap(session):
    guard = PermissionGuard(_open_settings(outbound_approval_required=False), session)
    assert guard.check(OutboundAction.APPLICATION_SUBMIT).allowed
    for index in range(2):
        record_transition(session, entity_type="application", entity_id=index, from_status="APPROVED",
                          to_status="SUBMITTED")
    session.commit()
    decision = guard.check(OutboundAction.APPLICATION_SUBMIT)
    assert not decision.allowed
    assert any("Daily outbound cap" in reason for reason in decision.reasons)


def test_follow_up_sends_count_toward_the_daily_outbound_cap(session):
    settings = _open_settings(applications_per_day=1, outbound_approval_required=False)
    guard = PermissionGuard(settings, session)
    job = Job(fingerprint="follow-up", source="test", title="AI Engineer", company="X")
    session.add(job)
    session.flush()
    application = Application(job_id=job.id, channel="official_application_url")
    session.add(application)
    session.flush()
    session.add(
        FollowUp(
            application_id=application.id,
            due_at=datetime.now(UTC),
            draft="Follow up",
            sent_at=datetime.now(UTC),
        )
    )
    session.commit()

    decision = guard.check(OutboundAction.FOLLOW_UP_SEND)
    assert not decision.allowed
    assert guard.external_actions_today() == 1
    assert any("Daily outbound cap" in reason for reason in decision.reasons)


def test_daily_limit_setting_bounds():
    with pytest.raises(ValueError):
        Settings(_env_file=None, applications_per_day=101)
    assert Settings(_env_file=None, applications_per_day=50, max_applications_per_day=30).effective_daily_application_limit == 30


def test_pipeline_transitions_are_recorded_and_submission_is_locked(session):
    job = Job(fingerprint="f", source="test", title="AI Engineer", company="X")
    session.add(job)
    session.flush()
    assert transition_job(session, job, PipelineStatus.ELIGIBLE, reason="evidence")
    assert transition_job(session, job, PipelineStatus.SUBMITTED, reason="sent")
    assert not can_transition_pipeline("SUBMITTED", "DISCOVERED")
    assert not transition_job(session, job, PipelineStatus.ELIGIBILITY_PENDING)
    with pytest.raises(InvalidTransition):
        transition_job(session, job, PipelineStatus.MATCHED, strict=True)
    assert transition_job(session, job, PipelineStatus.INTERVIEW)
    session.commit()
    rows = session.query(StatusTransition).filter_by(entity_type="job").all()
    assert [row.to_status for row in rows] == ["ELIGIBLE", "SUBMITTED", "INTERVIEW"]
    assert all(row.created_at for row in rows)


def test_application_status_machine_and_legacy_values(session):
    job = Job(fingerprint="g", source="test", title="AI Engineer", company="X")
    session.add(job)
    session.flush()
    application = Application(job_id=job.id, channel="official_application_url", status="prepared")
    session.add(application)
    session.flush()
    transition_application(session, application, ApplicationStatus.AWAITING_APPROVAL)
    with pytest.raises(InvalidTransition):
        transition_application(session, application, ApplicationStatus.SUBMITTED)  # needs approval first
    transition_application(session, application, ApplicationStatus.APPROVED)
    transition_application(session, application, ApplicationStatus.SUBMITTED)
    with pytest.raises(InvalidTransition):
        transition_application(session, application, ApplicationStatus.DRAFT_READY)


def test_duplicate_application_per_job_and_channel_is_rejected(session):
    from sqlalchemy.exc import IntegrityError

    job = Job(fingerprint="h", source="test", title="AI Engineer", company="X")
    session.add(job)
    session.flush()
    session.add(Application(job_id=job.id, channel="official_application_url"))
    session.commit()
    session.add(Application(job_id=job.id, channel="official_application_url"))
    with pytest.raises(IntegrityError):
        session.commit()
