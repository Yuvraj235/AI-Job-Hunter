"""P1: migrations 04/05/06 keep security and audit history through rollback and re-upgrade.

Every test runs Alembic against its own temporary SQLite file (never the live database):
upgrade, insert history, downgrade, check that nothing was deleted, re-upgrade, check that
everything is back. Also covers the refusal cases, the schema constraints, the schema guard the
API applies at startup, the verified pre-migration backup and the opt-in container entrypoint.
"""

from __future__ import annotations

import os
import sqlite3
import stat
import subprocess
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine

from job_hunter.config import Settings, get_settings
from job_hunter.database import SCHEMA_HEAD, SchemaMismatch, require_current_schema, schema_revision
from job_hunter.db_backup import BackupError, backup_database

ROOT = Path(__file__).resolve().parents[1]
NOW = "2026-12-04 10:00:00.000000"


@pytest.fixture()
def alembic_db(tmp_path, monkeypatch):
    db = tmp_path / "migration.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db}")
    get_settings.cache_clear()
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    yield config, db
    get_settings.cache_clear()


def _connect(db: Path) -> sqlite3.Connection:
    con = sqlite3.connect(db)
    con.execute("PRAGMA foreign_keys = ON")
    return con


def _insert(con: sqlite3.Connection, table: str, **values) -> int:
    """Insert a row, filling NOT NULL columns without a default with neutral values."""
    for _cid, name, kind, notnull, default, pk in con.execute(f'PRAGMA table_info("{table}")'):
        if name in values or pk or not notnull or default is not None:
            continue
        kind = (kind or "").upper()
        values[name] = (NOW if "DATE" in kind or "TIME" in kind else 0 if any(t in kind for t in ("INT", "BOOL", "FLOAT", "NUM"))
                        else "{}" if "JSON" in kind else "x")
    columns = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    cursor = con.execute(f'INSERT INTO "{table}" ({columns}) VALUES ({marks})', tuple(values.values()))
    return int(cursor.lastrowid)


def _tables(db: Path) -> set[str]:
    with sqlite3.connect(db) as con:
        return {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _rows(db: Path, table: str, order: str = "id") -> list[tuple]:
    with sqlite3.connect(db) as con:
        return con.execute(f'SELECT * FROM "{table}" ORDER BY {order}').fetchall()


def _revision(db: Path) -> str:
    with sqlite3.connect(db) as con:
        return con.execute("SELECT version_num FROM alembic_version").fetchone()[0]


def _security_history(db: Path) -> dict[str, int]:
    """Identity links (a root domain and a board derived from it) and a dispatched send."""
    with _connect(db) as con:
        job = _insert(con, "jobs", fingerprint="fp-1", title="AI Engineer", company="Acme")
        application = _insert(con, "applications", job_id=job, channel="local_email_draft", status="SENT")
        domain = _insert(con, "employer_identity_links", company_key="acme", company="Acme", kind="domain",
                         value="acme.ai", status="verified", basis="user_confirmed", verified_at=NOW,
                         expires_at="2027-12-04 10:00:00.000000", created_at=NOW)
        _insert(con, "employer_identity_links", company_key="acme", company="Acme", kind="ats_board",
                value="lever:acme", status="revoked", basis="linked_from_verified_domain", parent_id=domain,
                verified_at=NOW, expires_at="2027-03-04 10:00:00.000000", created_at=NOW, revoked_by="cascade")
        _insert(con, "email_dispatches", application_id=application, attempt=1, state="dispatched",
                reservation_token="tok-1", rfc822_sha256="a" * 64, provider_message_id="m-1",
                reserved_at=NOW, lease_expires_at=NOW)
    return {"job": job, "application": application, "domain": domain}


# ----------------------------------------------------------------------------- head and guard
def test_the_code_schema_head_is_the_alembic_head(alembic_db):
    config, _db = alembic_db
    assert ScriptDirectory.from_config(config).get_current_head() == SCHEMA_HEAD


def test_the_api_refuses_a_schema_that_is_not_the_head(alembic_db):
    config, db = alembic_db
    engine = create_engine(f"sqlite:///{db}")
    assert schema_revision(engine) == (False, None, True)
    require_current_schema(engine)  # an empty database is created and stamped by init_db
    command.upgrade(config, "20261204_04")
    with pytest.raises(SchemaMismatch, match="20261204_04"):
        require_current_schema(engine)
    command.upgrade(config, "head")
    require_current_schema(engine)
    engine.dispose()


# ------------------------------------------------------------------------- 04: archive/restore
def test_04_rollback_archives_history_and_re_upgrade_restores_it(alembic_db):
    config, db = alembic_db
    command.upgrade(config, "20261204_04")
    _security_history(db)
    links, dispatches = _rows(db, "employer_identity_links"), _rows(db, "email_dispatches")

    command.downgrade(config, "20261202_03")
    tables = _tables(db)
    assert {"employer_identity_links", "email_dispatches"}.isdisjoint(tables)
    assert _rows(db, "archived_20261204_04_employer_identity_links") == links
    assert _rows(db, "archived_20261204_04_email_dispatches") == dispatches

    command.upgrade(config, "20261204_04")
    assert _rows(db, "employer_identity_links") == links
    assert _rows(db, "email_dispatches") == dispatches
    assert not {name for name in _tables(db) if name.startswith("archived_20261204_04")}


@pytest.mark.parametrize("state", ["reserved", "dispatching", "uncertain"])
def test_04_rollback_refuses_while_a_send_is_unresolved(alembic_db, state):
    config, db = alembic_db
    command.upgrade(config, "20261204_04")
    ids = _security_history(db)
    with _connect(db) as con:
        other = _insert(con, "applications", job_id=ids["job"], channel="speculative_email", status="SENDING")
        _insert(con, "email_dispatches", application_id=other, attempt=1, state=state, reservation_token="tok-2",
                reserved_at=NOW, lease_expires_at=NOW)
    with pytest.raises(RuntimeError, match="Refusing to downgrade"):
        command.downgrade(config, "20261202_03")
    assert _revision(db) == "20261204_04"
    assert {"employer_identity_links", "email_dispatches"} <= _tables(db)


def test_04_rollback_refuses_while_a_packet_is_sending(alembic_db):
    config, db = alembic_db
    command.upgrade(config, "20261204_04")
    ids = _security_history(db)
    with _connect(db) as con:
        _insert(con, "applications", job_id=ids["job"], channel="speculative_email", status="SEND_UNCERTAIN")
    with pytest.raises(RuntimeError, match="unresolved send"):
        command.downgrade(config, "20261202_03")
    assert _revision(db) == "20261204_04"


def test_04_constraints_protect_identity_and_dispatch_history(alembic_db):
    config, db = alembic_db
    command.upgrade(config, "20261204_04")
    ids = _security_history(db)
    con = _connect(db)
    bad_rows = [
        ("email_dispatches", {"application_id": ids["application"], "attempt": 2, "state": "bogus",
                              "reservation_token": "t3", "reserved_at": NOW, "lease_expires_at": NOW}),
        ("email_dispatches", {"application_id": ids["application"], "attempt": 0, "state": "failed",
                              "reservation_token": "t4", "reserved_at": NOW, "lease_expires_at": NOW}),
        ("email_dispatches", {"application_id": ids["application"], "attempt": 3, "state": "dispatched",
                              "reservation_token": "t5", "reserved_at": NOW, "lease_expires_at": NOW}),
        ("email_dispatches", {"application_id": 999, "attempt": 1, "state": "failed",
                              "reservation_token": "t6", "reserved_at": NOW, "lease_expires_at": NOW}),
        ("employer_identity_links", {"company_key": "acme", "kind": "domain", "value": "x.ai", "status": "maybe",
                                     "basis": "user_confirmed", "verified_at": NOW, "expires_at": NOW, "created_at": NOW}),
        ("employer_identity_links", {"company_key": "acme", "kind": "ats_board", "value": "ashby:acme",
                                     "status": "verified", "basis": "linked_from_verified_domain",
                                     "verified_at": NOW, "expires_at": NOW, "created_at": NOW}),
        ("employer_identity_links", {"company_key": "acme", "kind": "email", "value": "x", "status": "verified",
                                     "basis": "user_confirmed", "verified_at": NOW, "expires_at": NOW, "created_at": NOW}),
        ("employer_identity_links", {"company_key": "acme", "kind": "ats_board", "value": "x:y", "status": "verified",
                                     "basis": "linked_from_verified_domain", "parent_id": 999,
                                     "verified_at": NOW, "expires_at": NOW, "created_at": NOW}),
    ]
    for table, values in bad_rows:
        with pytest.raises(sqlite3.IntegrityError):
            _insert(con, table, **values)
    # One active (reserved/dispatching/uncertain/dispatched) dispatch per packet; history may be long.
    other = _insert(con, "applications", job_id=ids["job"], channel="speculative_email", status="SEND_UNCERTAIN")
    _insert(con, "email_dispatches", application_id=other, attempt=1, state="failed",
            reservation_token="t6b", reserved_at=NOW, lease_expires_at=NOW)
    _insert(con, "email_dispatches", application_id=other, attempt=2, state="uncertain",
            reservation_token="t7", reserved_at=NOW, lease_expires_at=NOW)
    for application_id, attempt in ((other, 3), (ids["application"], 2)):
        with pytest.raises(sqlite3.IntegrityError):
            _insert(con, "email_dispatches", application_id=application_id, attempt=attempt, state="reserved",
                    reservation_token=f"t8-{application_id}", reserved_at=NOW, lease_expires_at=NOW)
    # Send history and verified parents cannot be deleted out from under their records.
    with pytest.raises(sqlite3.IntegrityError):
        con.execute("DELETE FROM applications WHERE id = ?", (ids["application"],))
    with pytest.raises(sqlite3.IntegrityError):
        con.execute("DELETE FROM employer_identity_links WHERE id = ?", (ids["domain"],))
    con.close()


# ------------------------------------------------------------------- 05: rekey + auth archive
def _legacy_company_rows(db: Path) -> None:
    with _connect(db) as con:
        _insert(con, "company_research", company="A B", company_key="ab", domain="ab.example")
        _insert(con, "company_research", company="A.C", company_key="ac", domain="ac.example")
        # Different legacy keys that become the same new key with the same e-mail: kept apart.
        _insert(con, "contacts", company="ＡＣＭＥ", company_key="ａｃｍｅ", email="hr@acme.ai")
        _insert(con, "contacts", company="Acme", company_key="acme", email="hr@acme.ai")
        _insert(con, "contacts", company="Acme", company_key="acme", email="jobs@acme.ai")
        _insert(con, "contact_forms", company="Acme Inc.", company_key="acmeinc", url="https://acme.ai/contact")
        _insert(con, "ats_boards", company="A B", company_key="ab", provider="greenhouse", slug="ab")


def _key_rows(db: Path, table: str) -> list[tuple]:
    with sqlite3.connect(db) as con:
        return con.execute(f"SELECT id, company, company_key FROM {table} ORDER BY id").fetchall()


def test_05_rekeys_without_merging_and_rolls_back_exactly(alembic_db):
    config, db = alembic_db
    command.upgrade(config, "20261204_04")
    _legacy_company_rows(db)
    legacy = {table: _key_rows(db, table) for table in ("company_research", "contacts", "contact_forms", "ats_boards")}

    command.upgrade(config, "20261205_05")
    new = {table: {row[0]: row[2] for row in _key_rows(db, table)} for table in legacy}
    assert new["company_research"] == {1: "a b", 2: "a.c"}
    assert new["contacts"] == {1: "acme", 2: "acme#contacts-2", 3: "acme"}  # collision kept apart, not merged
    assert new["contact_forms"] == {1: "acme inc."}
    assert new["ats_boards"] == {1: "a b"}
    assert sum(len(rows) for rows in legacy.values()) == sum(len(rows) for rows in new.values())

    command.downgrade(config, "20261204_04")
    assert {table: _key_rows(db, table) for table in legacy} == legacy
    assert "company_key_migration_20261205_05" not in _tables(db)

    command.upgrade(config, "20261205_05")
    assert {table: {row[0]: row[2] for row in _key_rows(db, table)} for table in legacy} == new


def test_05_rollback_archives_credentials_and_restore_revokes_sessions(alembic_db):
    config, db = alembic_db
    command.upgrade(config, "head")
    with _connect(db) as con:
        _insert(con, "api_credentials", kind="owner_password", secret_hash="scrypt$...", created_at=NOW, updated_at=NOW)
        for kind, digest in (("session", "1" * 64), ("ticket", "2" * 64), ("service", "3" * 64)):
            _insert(con, "api_tokens", kind=kind, name=kind, token_sha256=digest, scopes='["read"]',
                    created_at=NOW, expires_at="2099-01-01 00:00:00.000000")
    credentials, tokens = _rows(db, "api_credentials"), _rows(db, "api_tokens")

    command.downgrade(config, "20261204_04")
    assert {"api_credentials", "api_tokens"}.isdisjoint(_tables(db))
    assert _rows(db, "archived_20261205_05_api_credentials") == credentials
    assert _rows(db, "archived_20261205_05_api_tokens") == tokens

    command.upgrade(config, "head")
    assert _rows(db, "api_credentials") == credentials
    with sqlite3.connect(db) as con:
        state = dict(con.execute("SELECT kind, revoked_reason FROM api_tokens").fetchall())
    # A rollback can never revive a login: restored sessions and tickets are revoked.
    assert state == {"session": "restored from archive", "ticket": "restored from archive", "service": ""}


def test_full_rollback_to_phase2_and_back_preserves_all_history(alembic_db):
    config, db = alembic_db
    command.upgrade(config, "20261204_04")
    _security_history(db)
    _legacy_company_rows(db)
    command.upgrade(config, "head")
    with _connect(db) as con:
        _insert(con, "api_tokens", kind="service", name="n8n", token_sha256="4" * 64, scopes='["read"]',
                created_at=NOW, expires_at="2099-01-01 00:00:00.000000")
        _handoff_evidence(con)
    snapshot = {table: _rows(db, table) for table in ("employer_identity_links", "email_dispatches", "api_tokens",
                                                       "contacts", "company_research", "email_dispatch_events")}
    command.downgrade(config, "20261202_03")
    archived = {name for name in _tables(db) if name.startswith("archived_")}
    assert archived == {"archived_20261204_04_employer_identity_links", "archived_20261204_04_email_dispatches",
                        "archived_20261205_05_api_credentials", "archived_20261205_05_api_tokens",
                        "archived_20261206_06_email_dispatch_events",
                        "archived_20261207_07_posting_claims", "archived_20261207_07_application_attempts",
                        "archived_20261207_07_application_attempt_events",
                        "archived_20261214_08_verification_records", "archived_20261214_08_inbox_messages"}
    command.upgrade(config, "head")
    assert {table: _rows(db, table) for table in snapshot} == snapshot
    assert _revision(db) == SCHEMA_HEAD


def _handoff_evidence(con: sqlite3.Connection) -> None:
    dispatch_id, application_id = con.execute("SELECT id, application_id FROM email_dispatches ORDER BY id").fetchone()
    for kind in ("handoff", "outcome"):
        _insert(con, "email_dispatch_events", dispatch_id=dispatch_id, application_id=application_id, kind=kind,
                rfc822_sha256="a" * 64, details='{"provider": "gmail"}', created_at=NOW)


def _triggers(db: Path) -> set[str]:
    with sqlite3.connect(db) as con:
        return {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}


def test_06_adds_append_only_evidence_and_rollback_archives_it(alembic_db):
    config, db = alembic_db
    command.upgrade(config, "20261205_05")
    _security_history(db)
    before = {table: _rows(db, table) for table in ("email_dispatches", "applications", "employer_identity_links")}
    command.upgrade(config, "20261206_06")
    # Additive: no existing row or column changed.
    assert {table: _rows(db, table) for table in before} == before
    assert {"email_dispatch_events_no_update", "email_dispatch_events_no_delete"} <= _triggers(db)
    with _connect(db) as con:
        _handoff_evidence(con)
    evidence = _rows(db, "email_dispatch_events")
    with _connect(db) as con:
        for statement in ("UPDATE email_dispatch_events SET kind = 'outcome'", "DELETE FROM email_dispatch_events"):
            with pytest.raises(sqlite3.DatabaseError, match="append-only"):
                con.execute(statement)
        dispatch_id = con.execute("SELECT MIN(id) FROM email_dispatches").fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError):  # a second hand-off record for one dispatch
            _insert(con, "email_dispatch_events", dispatch_id=dispatch_id, application_id=1, kind="handoff",
                    created_at=NOW)
        with pytest.raises(sqlite3.IntegrityError):  # unknown evidence kind
            _insert(con, "email_dispatch_events", dispatch_id=dispatch_id, application_id=1, kind="guess",
                    created_at=NOW)
        with pytest.raises(sqlite3.IntegrityError):  # evidence cannot outlive or orphan its dispatch
            con.execute("DELETE FROM email_dispatches WHERE id = ?", (dispatch_id,))

    command.downgrade(config, "20261205_05")
    assert "email_dispatch_events" not in _tables(db)
    assert _rows(db, "archived_20261206_06_email_dispatch_events") == evidence
    with _connect(db) as con, pytest.raises(sqlite3.DatabaseError, match="append-only"):
        con.execute("DELETE FROM archived_20261206_06_email_dispatch_events")  # the archive stays protected

    command.upgrade(config, "20261206_06")
    assert _rows(db, "email_dispatch_events") == evidence
    assert "archived_20261206_06_email_dispatch_events" not in _tables(db)
    assert {"email_dispatch_events_no_update", "email_dispatch_events_no_delete"} <= _triggers(db)


@pytest.mark.parametrize("state", ["reserved", "dispatching", "uncertain"])
def test_06_rollback_refuses_while_a_send_is_unresolved(alembic_db, state):
    config, db = alembic_db
    command.upgrade(config, "head")
    ids = _security_history(db)
    with _connect(db) as con:
        other = _insert(con, "applications", job_id=ids["job"], channel="speculative_email", status="SENDING")
        _insert(con, "email_dispatches", application_id=other, attempt=1, state=state, reservation_token="tok-2",
                reserved_at=NOW, lease_expires_at=NOW)
    with pytest.raises(RuntimeError, match="treat an interrupted hand-off as not sent"):
        command.downgrade(config, "20261205_05")
    # 07 (no application attempts) rolled back into its archives first; 06 refused and kept everything.
    assert _revision(db) == "20261206_06" and "email_dispatch_events" in _tables(db)
    command.upgrade(config, "head")
    assert _revision(db) == SCHEMA_HEAD


def test_06_refuses_when_the_table_and_its_archive_both_exist(alembic_db):
    config, db = alembic_db
    command.upgrade(config, "head")
    command.downgrade(config, "20261205_05")
    with _connect(db) as con:
        con.execute("CREATE TABLE email_dispatch_events (id INTEGER PRIMARY KEY)")
    with pytest.raises(RuntimeError, match="resolve this by hand"):
        command.upgrade(config, "head")
    assert _revision(db) == "20261205_05"


def test_an_interrupted_dispatch_left_by_older_code_is_uncertain_after_upgrade(alembic_db, tmp_path):
    """08fc5e6 recovered a ``dispatching`` row without a marker as "not sent". After this
    upgrade, the same row (no hand-off record, no marker) is never returned to approval."""
    from datetime import UTC, datetime, timedelta

    from sqlalchemy.orm import Session

    import job_hunter.models  # noqa: F401 - mappers
    from job_hunter.database import build_engine
    from job_hunter.email_dispatch import recover_stale_dispatches

    config, db = alembic_db
    command.upgrade(config, "20261205_05")
    ids = _security_history(db)
    with _connect(db) as con:
        sending = _insert(con, "applications", job_id=ids["job"], channel="speculative_email", status="SENDING")
        _insert(con, "email_dispatches", application_id=sending, attempt=1, state="dispatching",
                reservation_token="legacy", rfc822_sha256="b" * 64, reserved_at=NOW, lease_expires_at=NOW)
    command.upgrade(config, "head")
    engine = build_engine(f"sqlite:///{db}")
    settings = Settings(_env_file=None, private_data_dir=tmp_path / "private", database_url=f"sqlite:///{db}")
    with Session(engine) as session:
        counts = recover_stale_dispatches(session, now=datetime.now(UTC) + timedelta(days=1), settings=settings)
    engine.dispose()
    assert counts == {"expired_not_sent": 0, "uncertain": 1}
    with sqlite3.connect(db) as con:
        assert con.execute("SELECT status FROM applications WHERE id = ?", (sending,)).fetchone()[0] == "SEND_UNCERTAIN"
        assert con.execute("SELECT state FROM email_dispatches WHERE reservation_token = 'legacy'").fetchone()[0] == (
            "uncertain")


def _documented_rehearsal() -> list[str]:
    """The alembic lines of the "Rehearse the rollback on a copy (tested)" block, as written."""
    text = (ROOT / "docs" / "DEPLOYMENT.md").read_text(encoding="utf-8")
    section = text.split("### Rehearse the rollback on a copy (tested)", 1)[1]
    block = section.split("```bash", 1)[1].split("```", 1)[0]
    return [line.strip() for line in block.splitlines() if ".venv/bin/alembic" in line]


def test_the_documented_rollback_rehearsal_runs_as_written(alembic_db, tmp_path):
    config, db = alembic_db
    command.upgrade(config, "20261205_05")  # a backup taken before this release
    _security_history(db)
    lines = _documented_rehearsal()
    assert [line.split("alembic ", 1)[1] for line in lines] == [
        "upgrade head", "current", "downgrade 20261205_05", "current", "upgrade head"]
    revisions = []
    for line in lines:
        assert line.startswith("DATABASE_URL=sqlite:////tmp/rollback-rehearsal.sqlite3 .venv/bin/alembic ")
        args = line.split(".venv/bin/alembic ", 1)[1].split()
        env = {**os.environ, "DATABASE_URL": f"sqlite:///{db}"}
        result = subprocess.run([str(ROOT / ".venv" / "bin" / "alembic"), *args], cwd=ROOT, env=env,
                                capture_output=True, text=True, timeout=120)
        assert result.returncode == 0, result.stderr
        if args == ["upgrade", "head"] and len(revisions) == 0:
            with _connect(db) as con:
                _handoff_evidence(con)  # evidence written while this release ran
            evidence = _rows(db, "email_dispatch_events")
        if args == ["current"]:
            revisions.append(result.stdout.split()[0] if result.stdout.split() else "")
        if args == ["downgrade", "20261205_05"]:
            assert _rows(db, "archived_20261206_06_email_dispatch_events") == evidence
    assert revisions == [SCHEMA_HEAD, "20261205_05"]
    assert _revision(db) == SCHEMA_HEAD and _rows(db, "email_dispatch_events") == evidence


def test_the_rollback_guide_never_starts_code_without_authentication():
    text = (ROOT / "docs" / "DEPLOYMENT.md").read_text(encoding="utf-8")
    assert "Start the code version that matches the backup's revision" not in text
    assert "inside a one-off container with the old code" not in text
    assert "Never start the API of code without authentication" in text
    assert "--no-deps" in text and "Stop conditions" in text


def test_05_refuses_a_pre_release_draft_of_04(alembic_db):
    config, db = alembic_db
    command.upgrade(config, "20261204_04")
    with sqlite3.connect(db) as con:
        con.execute("ALTER TABLE employer_identity_links DROP COLUMN expires_at")
    with pytest.raises(RuntimeError, match="pre-release draft"):
        command.upgrade(config, "head")
    assert _revision(db) == "20261204_04"
    assert "api_tokens" not in _tables(db)


# --------------------------------------------------------------------- backup and entrypoint
def test_verified_backup_copies_everything_and_never_overwrites(alembic_db, tmp_path, monkeypatch):
    config, db = alembic_db
    command.upgrade(config, "head")
    _security_history(db)
    settings = Settings(_env_file=None, private_data_dir=tmp_path / "private", database_url=f"sqlite:///{db}")
    monkeypatch.setattr("job_hunter.db_backup.get_settings", lambda: settings)
    path = backup_database()
    assert path is not None and path.parent == tmp_path / "private" / "backups"
    assert SCHEMA_HEAD in path.name and stat.S_IMODE(path.stat().st_mode) == 0o600
    for table in ("employer_identity_links", "email_dispatches", "alembic_version"):
        assert _rows(path, table, "1") == _rows(db, table, "1")
    assert backup_database(url=f"sqlite:///{tmp_path / 'missing.sqlite3'}") is None
    with pytest.raises(BackupError):
        backup_database(url="sqlite:///:memory:")
    with pytest.raises(BackupError):
        backup_database(url="postgresql://localhost/x")


def _entrypoint(tmp_path: Path, run_migrations: str | None, backup_status: int = 0) -> tuple[int, list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "calls.log"
    for name, status in (("python", backup_status), ("alembic", 0)):
        script = bin_dir / name
        script.write_text(f'#!/bin/sh\necho "{name} $*" >> "{log}"\nexit {status}\n')
        script.chmod(0o755)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "PRIVATE_DATA_DIR": str(tmp_path / "private")}
    if run_migrations is not None:
        env["RUN_MIGRATIONS"] = run_migrations
    result = subprocess.run(["/bin/sh", str(ROOT / "scripts" / "container-entrypoint.sh"), "echo", "started"],
                            env=env, capture_output=True, text=True, check=False)
    calls = log.read_text().splitlines() if log.exists() else []
    if result.returncode == 0:
        assert result.stdout.strip() == "started"
    return result.returncode, calls


def test_the_entrypoint_never_migrates_implicitly(tmp_path):
    assert os.access(ROOT / "scripts" / "container-entrypoint.sh", os.X_OK)
    assert _entrypoint(tmp_path, None) == (0, [])
    assert _entrypoint(tmp_path, "0") == (0, [])
    assert _entrypoint(tmp_path, "yes") == (0, [])  # only the exact opt-in value migrates


def test_the_entrypoint_migrates_only_after_a_verified_backup(tmp_path):
    assert _entrypoint(tmp_path, "1") == (0, ["python -m job_hunter.db_backup", "alembic upgrade head"])
    (tmp_path / "calls.log").unlink()
    status, calls = _entrypoint(tmp_path, "1", backup_status=1)
    assert status != 0 and calls == ["python -m job_hunter.db_backup"]  # no backup, no migration


# ----------------------------------------------------------- 07: posting claims and the attempt ledger
PHASE_B_TABLES = ("posting_claims", "application_attempts", "application_attempt_events")


def _attempt_history(db: Path, state: str = "submitted", ids: dict[str, int] | None = None, *,
                     claim_released: bool = False, token: str = "att-1") -> dict[str, int]:
    """An owner-assisted attempt in ``state`` with its posting claim and append-only evidence."""
    ids = ids or _security_history(db)
    handed = state in {"handed_off", "awaiting_owner_confirmation", "uncertain", "submitted", "not_submitted"}
    with _connect(db) as con:
        channel = "official_application_url" if token == "att-1" else f"official_application_url_{token}"
        packet = _insert(con, "applications", job_id=ids["job"], channel=channel,
                         status="SUBMITTED" if state == "submitted" else "APPROVED")
        _insert(con, "posting_claims", posting_key=f"ats:greenhouse:acme:{token}", application_id=packet,
                job_id=ids["job"], created_at=NOW, released_at=NOW if claim_released else None,
                release_reason="Withdrawn." if claim_released else "")
        attempt = _insert(con, "application_attempts", application_id=packet, job_id=ids["job"], state=state,
                          reservation_token=token, posting_key=f"ats:greenhouse:acme:{token}",
                          content_sha256="b" * 64, reserved_at=NOW, lease_expires_at=NOW,
                          handed_off_at=NOW if handed else None)
        for kind in ("reservation", "handoff") if handed else ("reservation",):
            _insert(con, "application_attempt_events", attempt_id=attempt, application_id=packet, kind=kind,
                    details='{"content_sha256": "bbbb"}', created_at=NOW)
    return {**ids, "packet": packet, "attempt": attempt}


def test_07_is_additive_and_protects_the_attempt_evidence(alembic_db):
    config, db = alembic_db
    command.upgrade(config, "20261206_06")
    base = _security_history(db)
    before = {table: _rows(db, table) for table in ("email_dispatches", "applications", "employer_identity_links")}
    command.upgrade(config, "20261207_07")
    assert {table: _rows(db, table) for table in before} == before
    assert {"application_attempt_events_no_update", "application_attempt_events_no_delete"} <= _triggers(db)
    ids = _attempt_history(db, ids=base)
    with _connect(db) as con:
        for statement in ("UPDATE application_attempt_events SET kind = 'outcome'",
                          "DELETE FROM application_attempt_events"):
            with pytest.raises(sqlite3.DatabaseError, match="append-only"):
                con.execute(statement)
        with pytest.raises(sqlite3.IntegrityError):  # a second hand-off record for one attempt
            _insert(con, "application_attempt_events", attempt_id=ids["attempt"], application_id=ids["packet"],
                    kind="handoff", created_at=NOW)
        with pytest.raises(sqlite3.IntegrityError):  # a second active claim on the same posting
            _insert(con, "posting_claims", posting_key="ats:greenhouse:acme:att-1", application_id=ids["application"],
                    job_id=ids["job"], created_at=NOW)
        with pytest.raises(sqlite3.IntegrityError):  # a hand-off state without a recorded hand-off time
            _insert(con, "application_attempts", application_id=ids["application"], job_id=ids["job"],
                    state="handed_off", reservation_token="att-2", reserved_at=NOW, lease_expires_at=NOW)
        with pytest.raises(sqlite3.IntegrityError):  # an attempt cannot be deleted from under its evidence
            con.execute("DELETE FROM application_attempts WHERE id = ?", (ids["attempt"],))
    with _connect(db) as con:
        _insert(con, "application_attempts", application_id=ids["packet"], job_id=ids["job"], attempt=2,
                state="reserved", reservation_token="att-3", posting_key="ats:greenhouse:acme:att-1",
                reserved_at=NOW, lease_expires_at=NOW)
        with pytest.raises(sqlite3.IntegrityError):  # one active attempt per posting
            _insert(con, "application_attempts", application_id=ids["application"], job_id=ids["job"],
                    state="reserved", reservation_token="att-4", posting_key="ats:greenhouse:acme:att-1",
                    reserved_at=NOW, lease_expires_at=NOW)


def _assert_unchanged_after_refusal(config, db: Path, match: str) -> None:
    history = {table: _rows(db, table) for table in PHASE_B_TABLES}
    with pytest.raises(RuntimeError, match=match) as refused:
        command.downgrade(config, "20261206_06")
    assert "Nothing was changed" in str(refused.value) and "Rolling back Phase B" in str(refused.value)
    assert _revision(db) == "20261207_07" and set(PHASE_B_TABLES) <= _tables(db)
    assert {table: _rows(db, table) for table in PHASE_B_TABLES} == history  # all audit history intact
    assert not {name for name in _tables(db) if name.startswith("archived_20261207_07_")}


@pytest.mark.parametrize("state", ["reserved", "handed_off", "awaiting_owner_confirmation", "uncertain",
                                   "submitted", "not_submitted"])
def test_07_rollback_refuses_while_an_attempt_needs_enforcement(alembic_db, state):
    """Open attempts and every attempt that was ever handed to the owner (including the completed
    ``submitted`` and ``not_submitted`` ones) would lose their duplicate prevention under older code."""
    config, db = alembic_db
    command.upgrade(config, "20261207_07")
    _attempt_history(db, state, claim_released=True)  # the attempt alone must be enough to refuse
    _assert_unchanged_after_refusal(config, db, f"application attempt.*1 {state}")


def test_07_rollback_refuses_while_a_posting_claim_is_active(alembic_db):
    config, db = alembic_db
    command.upgrade(config, "20261207_07")
    _attempt_history(db, "cancelled")  # a harmless attempt, but its packet still owns the posting
    _assert_unchanged_after_refusal(config, db, "1 active posting claim")


def test_07_rollback_refuses_a_mixed_ledger_and_names_every_reason(alembic_db):
    config, db = alembic_db
    command.upgrade(config, "20261207_07")
    ids = _attempt_history(db, "submitted", claim_released=True, token="att-1")
    _attempt_history(db, "uncertain", ids, token="att-2")
    _attempt_history(db, "expired", ids, claim_released=True, token="att-3")
    _assert_unchanged_after_refusal(config, db, r"1 submitted, 1 uncertain.*1 active posting claim")


def test_07_rollback_archives_a_ledger_with_nothing_to_enforce_and_re_upgrade_restores_it(alembic_db):
    """Attempts closed before any hand-off and released claims: nothing for older code to enforce."""
    config, db = alembic_db
    command.upgrade(config, "20261207_07")
    ids = _attempt_history(db, "cancelled", claim_released=True, token="att-1")
    _attempt_history(db, "expired", ids, claim_released=True, token="att-2")
    history = {table: _rows(db, table) for table in PHASE_B_TABLES}
    command.downgrade(config, "20261206_06")
    assert _revision(db) == "20261206_06"
    assert not set(PHASE_B_TABLES) & _tables(db)
    assert {table: _rows(db, f"archived_20261207_07_{table}") for table in PHASE_B_TABLES} == history
    with _connect(db) as con, pytest.raises(sqlite3.DatabaseError, match="append-only"):
        con.execute("DELETE FROM archived_20261207_07_application_attempt_events")
    command.upgrade(config, "20261207_07")
    assert {table: _rows(db, table) for table in PHASE_B_TABLES} == history
    assert not {f"archived_20261207_07_{table}" for table in PHASE_B_TABLES} & _tables(db)


def test_07_refuses_when_a_table_and_its_archive_both_exist(alembic_db):
    config, db = alembic_db
    command.upgrade(config, "20261207_07")
    command.downgrade(config, "20261206_06")
    with _connect(db) as con:
        con.execute("CREATE TABLE posting_claims (id INTEGER PRIMARY KEY)")
    with pytest.raises(RuntimeError, match="resolve this by hand"):
        command.upgrade(config, "20261207_07")
    assert _revision(db) == "20261206_06"


# ------------------------------------------------------------- 08: verifier records and inbox
def _verification(con: sqlite3.Connection, mode: str) -> int:
    return _insert(con, "verification_records", entity_type="application", entity_id="1", action="assisted_submit",
                   mode=mode, content_sha256="c" * 64, verdict="pass", reasons="[]", checks="{}",
                   verifier_version="verifier:v1", started_at=NOW, completed_at=NOW, expires_at=NOW, actor="verifier")


def test_08_records_are_append_only_and_rollback_round_trips(alembic_db):
    config, db = alembic_db
    command.upgrade(config, "head")
    with _connect(db) as con:
        _verification(con, "shadow")
        _insert(con, "inbox_messages", gmail_message_id="g-1", kind="employer_reply", received_at=NOW,
                ingested_at=NOW, parsed="{}")
    with _connect(db) as con, pytest.raises(sqlite3.IntegrityError, match="append-only"):
        con.execute("UPDATE verification_records SET verdict = 'pass'")
    with _connect(db) as con, pytest.raises(sqlite3.IntegrityError, match="append-only"):
        con.execute("DELETE FROM verification_records")
    records, inbox = _rows(db, "verification_records"), _rows(db, "inbox_messages")
    command.downgrade(config, "20261207_07")
    assert {"verification_records", "inbox_messages"}.isdisjoint(_tables(db))
    assert _rows(db, "archived_20261214_08_verification_records") == records
    command.upgrade(config, "head")
    assert _rows(db, "verification_records") == records and _rows(db, "inbox_messages") == inbox
    assert {"verification_records_no_update", "verification_records_no_delete"} <= _triggers(db)


def test_08_rollback_refuses_while_a_live_verification_exists(alembic_db):
    config, db = alembic_db
    command.upgrade(config, "head")
    with _connect(db) as con:
        _verification(con, "live")
    with pytest.raises(RuntimeError, match="live verification"):
        command.downgrade(config, "20261207_07")
    assert _revision(db) == "20261214_08"
