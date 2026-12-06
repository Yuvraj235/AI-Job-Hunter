"""Per-source failed-login throttling (Codex review of 08fc5e6, finding 5).

On 08fc5e6, failed logins locked the single owner credential globally. Any unauthenticated
local process could keep the owner locked out by sending one wrong password per lock period.
Now each source (the TCP peer address) has its own failure count and exponential lock-out. A
process that guesses or spams from one source locks only itself. Credential protection per
source is unchanged: after the limit, even the correct password is refused from that source.

Local only: a temporary SQLite file and the real FastAPI app through TestClient with chosen
peer addresses. No network.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

from job_hunter import api, auth
from job_hunter.auth import (
    LOGIN_THROTTLE_KEY,
    MAX_THROTTLED_SOURCES,
    OVERFLOW_SOURCE,
    login,
    set_owner_password,
    unlock_login,
)
from job_hunter.models import AppSetting, AuditEvent
from tests.test_api_auth import PASSWORD
from tests.test_api_auth import env as auth_env

env = auth_env  # the same isolated database and settings as the authentication tests

DASHBOARD = "172.18.0.3"  # the dashboard container: where the owner signs in
ATTACKER = "172.18.0.1"  # e.g. another local process arriving through the published port
WRONG = "not the owner's password"


def _client(source: str) -> TestClient:
    return TestClient(api.app, base_url="http://localhost", client=(source, 50000))


def _post(source: str, password: str) -> int:
    return _client(source).post("/api/v1/auth/login", json={"password": password}).status_code


def _owner(env) -> None:
    with env.factory() as session:
        set_owner_password(session, PASSWORD)


def _table(env) -> dict:
    with env.factory() as session:
        record = session.get(AppSetting, LOGIN_THROTTLE_KEY)
        return dict(record.value) if record else {}


def _shift(env, source: str, **delta) -> None:
    """Move one source's recorded lock and last failure into the past (no sleeping)."""
    with env.factory() as session:
        record = session.get(AppSetting, LOGIN_THROTTLE_KEY)
        table = dict(record.value)
        entry = dict(table[source])
        for field in ("locked_until", "last_failure_at"):
            if entry.get(field):
                entry[field] = (datetime.fromisoformat(entry[field]) - timedelta(**delta)).isoformat()
        table[source] = entry
        record.value = table
        session.commit()


def test_one_source_spamming_wrong_passwords_never_locks_out_the_owner(env):
    _owner(env)
    for _ in range(env.settings.api_login_max_failures):
        assert _post(ATTACKER, WRONG) == 401
    for _ in range(20):  # the attacker keeps going: refused without even checking the password
        assert _post(ATTACKER, WRONG) == 429
    assert _post(ATTACKER, PASSWORD) == 429  # and cannot use the right password from there
    assert _post(DASHBOARD, PASSWORD) == 200  # the owner's dashboard is unaffected
    with env.factory() as session:
        failures = [event.details for event in session.scalars(
            select(AuditEvent).where(AuditEvent.event_type == "auth_login_failed"))]
    assert failures and {detail["source"] for detail in failures} == {ATTACKER}


def test_per_source_back_off_doubles_up_to_an_hour(env):
    _owner(env)
    limit = env.settings.api_login_max_failures
    for _ in range(limit):
        assert _post(ATTACKER, WRONG) == 401
    waits = []
    for _ in range(9):
        response = _client(ATTACKER).post("/api/v1/auth/login", json={"password": WRONG})
        assert response.status_code == 429
        waits.append(int(response.headers["retry-after"]))
        _shift(env, ATTACKER, hours=2)  # the lock expires (no sleeping) ...
        assert _post(ATTACKER, WRONG) == 401  # ... the next guess fails and locks for longer
    assert waits[0] <= 61 and waits == sorted(waits) and max(waits) <= 3601
    assert _table(env)[ATTACKER]["failures"] == limit + 9


def test_failures_are_forgotten_after_a_day_and_success_resets_only_its_source(env):
    _owner(env)
    for _ in range(env.settings.api_login_max_failures - 1):
        assert _post(ATTACKER, WRONG) == 401
        assert _post(DASHBOARD, WRONG) == 401
    assert _post(DASHBOARD, PASSWORD) == 200
    assert _table(env)[DASHBOARD] == {"succeeded_at": _table(env)[DASHBOARD]["succeeded_at"]}
    assert _table(env)[ATTACKER]["failures"] == env.settings.api_login_max_failures - 1
    _shift(env, ATTACKER, hours=25)
    assert _post(ATTACKER, WRONG) == 401
    assert _table(env)[ATTACKER]["failures"] == 1  # old failures expired


def test_the_cli_unlock_clears_one_source_or_every_source(env):
    _owner(env)
    for source in (ATTACKER, "172.18.0.7"):
        for _ in range(env.settings.api_login_max_failures):
            _post(source, WRONG)
        assert _post(source, PASSWORD) == 429
    with env.factory() as session:
        unlock_login(session, ATTACKER)
    assert _post(ATTACKER, PASSWORD) == 200 and _post("172.18.0.7", PASSWORD) == 429
    with env.factory() as session:
        unlock_login(session)
    assert _post("172.18.0.7", PASSWORD) == 200
    assert auth.main(["unlock", "--source", ATTACKER], session_factory=env.factory) == 0
    assert auth.main(["unlock"], session_factory=env.factory) == 0


def test_the_throttle_table_is_bounded_and_known_sources_keep_their_own_bucket(env):
    _owner(env)
    assert _post(DASHBOARD, PASSWORD) == 200  # the owner's source is known
    with env.factory() as session:
        for index in range(MAX_THROTTLED_SOURCES + 5):  # many distinct failing sources
            with pytest.raises(HTTPException):
                login(session, WRONG, source=f"10.0.{index // 250}.{index % 250}")
    table = _table(env)
    assert len([key for key, entry in table.items() if entry.get("failures") and key != OVERFLOW_SOURCE]) == (
        MAX_THROTTLED_SOURCES)
    assert table[OVERFLOW_SOURCE]["failures"] == 5  # the rest share one bucket
    for _ in range(env.settings.api_login_max_failures):
        _post("10.9.9.9", WRONG)  # an unknown source lands in the overflow bucket and locks it
    assert _post("10.9.9.10", PASSWORD) == 429  # another unknown source shares that lock
    assert _post(DASHBOARD, PASSWORD) == 200  # the owner's known source is never in the overflow


def test_the_login_route_uses_the_peer_address_not_forwarded_headers(env):
    _owner(env)
    for _ in range(env.settings.api_login_max_failures):
        response = _client(ATTACKER).post("/api/v1/auth/login", json={"password": WRONG},
                                          headers={"X-Forwarded-For": DASHBOARD})
        assert response.status_code == 401
    assert DASHBOARD not in _table(env) and _post(DASHBOARD, PASSWORD) == 200
