"""Gmail OAuth callback: validate everything, then consume exactly one matching state (Codex
review of 08fc5e6, finding 2).

On 08fc5e6 the callback deleted the pending state before checking the supplied state and
cookie. Any request to the public callback URL (a wrong state, no cookie, a cross-site link)
silently cancelled the owner's in-progress connection. Now nothing is consumed unless the state,
the cookie, the pending connection and its expiry all match, and consumption is atomic and
single-use.

Local only: a temporary file-backed SQLite database and a fake Gmail client. No network, and
no real OAuth.
"""

from __future__ import annotations

import hashlib
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import Session, sessionmaker
from starlette.requests import Request

import job_hunter.models  # noqa: F401 - registers the tables before create_all
from job_hunter import api
from job_hunter.config import Settings
from job_hunter.database import Base, build_engine
from job_hunter.models import AppSetting

WAIT = 10  # seconds; only a guard against a hung test


@pytest.fixture()
def oauth(tmp_path: Path, monkeypatch):
    engine = build_engine(f"sqlite:///{tmp_path / 'oauth.sqlite3'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)
    settings = Settings(_env_file=None, private_data_dir=tmp_path, google_oauth_client_id="c",
                        google_oauth_client_secret="s")
    exchanged: list[str] = []
    lock = threading.Lock()

    class FakeGmail:
        configured = True

        def __init__(self, _settings):
            pass

        def authorization_url(self, state: str) -> str:
            return f"https://accounts.example.invalid/o/oauth2/auth?state={state}"

        def exchange_code(self, code: str) -> None:
            with lock:
                exchanged.append(code)

    monkeypatch.setattr(api, "get_settings", lambda: settings)
    monkeypatch.setattr(api, "GmailDraftClient", FakeGmail)
    monkeypatch.setattr(api, "consume_ticket", lambda session, ticket, purpose: ticket == "valid-ticket")
    yield SimpleNamespace(factory=factory, exchanged=exchanged)
    engine.dispose()


def _connect(oauth) -> SimpleNamespace:
    """Start a connection the way the dashboard does; return the state Google will echo and the
    cookie the owner's browser now holds."""
    with oauth.factory() as session:
        response = api.gmail_connect(session, ticket="valid-ticket")
    state = parse_qs(urlparse(response.headers["location"]).query)["state"][0]
    cookie = response.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1]
    assert cookie == hashlib.sha256(state.encode()).hexdigest()
    return SimpleNamespace(state=state, cookie=cookie)


def _request(cookie: str | None) -> Request:
    headers = [(b"cookie", f"gmail_oauth_state={cookie}".encode())] if cookie is not None else []
    return Request({"type": "http", "method": "GET", "path": "/api/v1/gmail/callback", "query_string": b"",
                    "headers": headers})


def _callback(oauth, *, state: str | None, cookie: str | None, code: str | None = "code", error: str | None = None):
    with oauth.factory() as session:
        return api.gmail_callback(_request(cookie), session, code=code, state=state, error=error)


def _rejected(oauth, **kwargs) -> None:
    with pytest.raises(HTTPException) as refused:
        _callback(oauth, **kwargs)
    assert refused.value.status_code == 400


def _pending(oauth) -> dict | None:
    with oauth.factory() as session:
        record = session.get(AppSetting, "gmail_oauth_state")
        return dict(record.value) if record is not None else None


def _assert_legitimate_flow_still_completes(oauth, flow) -> None:
    response = _callback(oauth, state=flow.state, cookie=flow.cookie, code="owner-code")
    assert response.status_code == 307 and response.headers["location"].endswith("gmail=connected")
    assert oauth.exchanged == ["owner-code"] and _pending(oauth) is None


@pytest.mark.parametrize("attempt", [
    "incorrect_state", "missing_state", "missing_cookie", "incorrect_cookie", "cross_site_attacker_pair",
])
def test_an_invalid_callback_never_consumes_the_owners_pending_state(oauth, attempt):
    flow = _connect(oauth)
    pending = _pending(oauth)
    attacker_state = "attacker-chosen-state"
    attacker_cookie = hashlib.sha256(attacker_state.encode()).hexdigest()
    kwargs = {
        "incorrect_state": {"state": "wrong", "cookie": flow.cookie},
        "missing_state": {"state": None, "cookie": flow.cookie},
        "missing_cookie": {"state": flow.state, "cookie": None},
        "incorrect_cookie": {"state": flow.state, "cookie": attacker_cookie},
        # A cross-site link carrying the attacker's own consistent state/cookie pair (login CSRF):
        # it does not match the owner's pending state.
        "cross_site_attacker_pair": {"state": attacker_state, "cookie": attacker_cookie},
    }[attempt]
    _rejected(oauth, code="attacker-code", **kwargs)
    assert oauth.exchanged == [] and _pending(oauth) == pending
    _assert_legitimate_flow_still_completes(oauth, flow)


def test_an_expired_state_is_refused_and_never_exchanged(oauth):
    flow = _connect(oauth)
    with oauth.factory() as session:
        record = session.get(AppSetting, "gmail_oauth_state")
        record.value = {**record.value, "expires_at": (datetime.now(UTC) - timedelta(seconds=1)).isoformat()}
        session.commit()
    _rejected(oauth, state=flow.state, cookie=flow.cookie)
    assert oauth.exchanged == []
    fresh = _connect(oauth)  # starting again works, and the stale callback cannot use the new state
    _rejected(oauth, state=flow.state, cookie=flow.cookie)
    _assert_legitimate_flow_still_completes(oauth, fresh)


def test_a_replayed_valid_callback_is_refused(oauth):
    flow = _connect(oauth)
    _assert_legitimate_flow_still_completes(oauth, flow)
    _rejected(oauth, state=flow.state, cookie=flow.cookie, code="replayed-code")
    assert oauth.exchanged == ["owner-code"]


def test_a_valid_callback_consumes_exactly_its_own_state(oauth):
    first = _connect(oauth)
    second = _connect(oauth)  # the owner clicked Connect again: only the newest flow is pending
    _rejected(oauth, state=first.state, cookie=first.cookie)
    assert _pending(oauth)["sha256"] == second.cookie
    _assert_legitimate_flow_still_completes(oauth, second)


def test_google_error_with_a_valid_state_ends_the_flow_without_exchanging(oauth):
    flow = _connect(oauth)
    response = _callback(oauth, state=flow.state, cookie=flow.cookie, code=None, error="access_denied")
    assert response.headers["location"].endswith("gmail=not_connected")
    assert oauth.exchanged == [] and _pending(oauth) is None


def _race(oauth, calls: list[dict]) -> list[object]:
    barrier = threading.Barrier(len(calls))
    results: list[object] = [None] * len(calls)

    def run(index: int, kwargs: dict) -> None:
        barrier.wait(WAIT)
        try:
            results[index] = _callback(oauth, **kwargs).status_code
        except HTTPException as exc:
            results[index] = exc.status_code

    threads = [threading.Thread(target=run, args=(i, kwargs), daemon=True) for i, kwargs in enumerate(calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(WAIT)
        assert not thread.is_alive()
    return results


def test_concurrent_valid_and_invalid_callbacks(oauth):
    flow = _connect(oauth)
    invalid = [{"state": "wrong", "cookie": flow.cookie, "code": "bad-1"},
               {"state": flow.state, "cookie": None, "code": "bad-2"},
               {"state": "attacker", "cookie": hashlib.sha256(b"attacker").hexdigest(), "code": "bad-3"}]
    results = _race(oauth, [{"state": flow.state, "cookie": flow.cookie, "code": "owner-code"}, *invalid])
    assert results == [307, 400, 400, 400]  # whatever the interleaving
    assert oauth.exchanged == ["owner-code"] and _pending(oauth) is None


def test_concurrent_identical_valid_callbacks_consume_the_state_once(oauth):
    flow = _connect(oauth)
    results = _race(oauth, [{"state": flow.state, "cookie": flow.cookie, "code": f"code-{i}"} for i in range(4)])
    assert sorted(results) == [307, 400, 400, 400]
    assert len(oauth.exchanged) == 1 and _pending(oauth) is None
