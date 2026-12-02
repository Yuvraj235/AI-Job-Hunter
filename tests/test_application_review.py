from sqlalchemy.orm import Session, sessionmaker

from job_hunter.api import review_application
from job_hunter.database import Base, build_engine
from job_hunter.models import Application, AuditEvent, Job
from job_hunter.schemas import ApplicationReviewRequest


def test_review_decision_is_audited_without_authorizing_submission():
    engine = build_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)
    with session_factory() as session:
        job = Job(
            fingerprint="review-test-job",
            source="jobicy",
            title="ML Engineer",
            company="Example AI",
        )
        session.add(job)
        session.flush()
        application = Application(
            job_id=job.id,
            channel="official_application_url",
            status="prepared",
            application_url="https://example.com/careers/role",
        )
        session.add(application)
        session.commit()

        response = review_application(
            application.id,
            ApplicationReviewRequest(decision="reviewed"),
            session,
        )

        session.refresh(application)
        audit = session.query(AuditEvent).one()
        assert response["human_review"]["decision"] == "reviewed"
        assert response["human_review"]["content_sha256"]
        assert "local review only" in response["human_review"]["scope"]
        assert application.status == "prepared"
        assert application.authorized_at is None
        assert application.submitted_at is None
        assert audit.event_type == "application_packet_reviewed"
        assert audit.details == {"decision": "reviewed", "scope": "local_review_only"}

    engine.dispose()
