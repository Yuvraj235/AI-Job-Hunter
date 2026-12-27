"""The dashboard's packet view route: one real packet, end to end, on a temporary database.

It shows the tailored CV and letter, the second reviewer, the ATS check, the verifier and interview
prep; it reads only owner files inside the private folder, and it fetches, writes and sends nothing.
"""

from __future__ import annotations

import json

import httpx

from job_hunter.config import get_settings
from job_hunter.models import Application, AuditEvent, TailoredCV, VerificationRecord
from tests.test_orchestration_api import _mock_fetch, _scan
from tests.test_phase_b_api import _owner, _service, world  # noqa: F401 - pytest fixture


def _packet_id(world) -> int:  # noqa: F811
    with world.factory() as session:
        return session.query(Application).filter(Application.channel == "official_application_url").one().id


def test_a_prepared_packet_shows_cv_letter_review_ats_and_steps(world, monkeypatch):  # noqa: F811
    _scan(world)
    application_id = _packet_id(world)

    def no_network(*_args, **_kwargs):
        raise AssertionError("The packet view must not fetch anything")

    monkeypatch.setattr(httpx.AsyncClient, "send", no_network)
    owner = _owner(world)  # signing in is audited; reading the view is not
    with world.factory() as session:
        events_before = session.query(AuditEvent).count()
    response = world.client.get(f"/api/v1/applications/{application_id}/view", headers=owner)
    assert response.status_code == 200, response.text
    view = response.json()

    assert view["job"]["company"] == "Example AI" and view["job"]["score"] > 0
    cv, letter = view["documents"]["cv"], view["documents"]["letter"]
    assert cv["available"] and cv["truth_check_passed"] and "Test Candidate" in cv["markdown"]
    assert letter["kind"] == "cover_letter" and letter["text"]
    assert view["review"]["verdict"] in {"pass", "pass_with_notes", "hold"}
    assert view["ats"]["status"] in {"pass", "fail", "unavailable"}
    assert set(view["experience"]) == {"prominent", "lower_down", "left_out", "coverage"}
    assert view["verification"] is None and view["interview_prep"] is None

    steps = {step["key"]: step["state"] for step in view["steps"]}
    assert list(steps) == ["found", "fit", "tailored", "review", "ats", "verified", "approved", "submitted",
                           "interview"]
    assert steps["found"] == steps["fit"] == steps["tailored"] == "done"
    assert steps["verified"] == steps["approved"] == steps["submitted"] == "waiting"
    assert view["steps_done"] == sum(1 for state in steps.values() if state == "done")
    with world.factory() as session:  # reading the view records nothing
        assert session.query(AuditEvent).count() == events_before

    listed = world.client.get("/api/v1/applications", headers=_owner(world)).json()
    assert next(row for row in listed if row["id"] == application_id)["score"] == view["job"]["score"]


def test_the_view_shows_the_latest_verifier_record_and_the_interview_pack(world, monkeypatch):  # noqa: F811
    _scan(world)
    _mock_fetch(monkeypatch)
    application_id = _packet_id(world)
    owner = _owner(world)
    assert world.client.post(f"/api/v1/applications/{application_id}/verify", json={"mode": "shadow"},
                             headers=owner).status_code == 200
    with world.factory() as session:
        job_id = session.get(Application, application_id).job_id
    assert world.client.post(f"/api/v1/jobs/{job_id}/interview-prep", headers=owner).status_code == 200

    view = world.client.get(f"/api/v1/applications/{application_id}/view", headers=owner).json()
    with world.factory() as session:
        latest = session.query(VerificationRecord).order_by(VerificationRecord.id.desc()).first()
    assert view["verification"]["id"] == latest.id and view["verification"]["mode"] == "shadow"
    assert "india_eligibility" in view["verification"]["checks"]
    verified = next(step for step in view["steps"] if step["key"] == "verified")
    assert verified["state"] == {"pass": "done"}.get(latest.verdict, "blocked") and "shadow" in verified["detail"]
    prep = view["interview_prep"]
    assert prep and prep["questions"] > 0 and prep["markdown"].startswith("#")


def test_the_view_never_reads_files_outside_the_private_folder(world, tmp_path):  # noqa: F811
    _scan(world)
    application_id = _packet_id(world)
    outside = tmp_path.parent / "outside-secret.md"
    outside.write_text("SECRET OUTSIDE THE PRIVATE FOLDER")
    with world.factory() as session:
        application = session.get(Application, application_id)
        session.get(TailoredCV, application.tailored_cv_id).markdown_path = "../outside-secret.md"
        session.commit()
        job_id = application.job_id
    prep_dir = get_settings().private_data_dir / "interview_prep" / f"job_{job_id}"
    prep_dir.mkdir(parents=True)
    (prep_dir / "prep.json").symlink_to(outside)  # a link out of the folder is not followed either
    try:
        view = world.client.get(f"/api/v1/applications/{application_id}/view", headers=_owner(world)).json()
    finally:
        outside.unlink()
    assert view["documents"]["cv"]["markdown"] == "" and not view["documents"]["cv"]["available"]
    assert view["interview_prep"] is None
    assert "SECRET" not in json.dumps(view)


def test_the_view_is_private(world):  # noqa: F811
    _scan(world)
    application_id = _packet_id(world)
    path = f"/api/v1/applications/{application_id}/view"
    assert world.client.get(path).status_code == 401
    assert world.client.get(path, headers=_service(world, ["read"], "reader")).status_code == 403
    assert world.client.get(path, headers=_service(world, ["read_private"], "private")).status_code == 200
    assert world.client.get("/api/v1/applications/99999/view", headers=_owner(world)).status_code == 404
