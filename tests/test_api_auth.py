"""P1: authentication and action-level authorization of every API route.

Loopback binding is not authentication: these tests drive the real ASGI app (``TestClient``
without its lifespan, so the live database is never opened) against a temporary database and
prove that every route category refuses unauthenticated and under-scoped callers, that Host and
Origin checks stop DNS rebinding and cross-site requests, and that credentials are never stored
or logged in clear text.
"""

from __future__ import annotations

import io
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import Depends, FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from job_hunter import api, auth, email_dispatch
from job_hunter.auth import (
    AUTHENTICATED,
    OWNER_ONLY_SCOPES,
    PUBLIC,
    ROUTE_POLICY,
    SCOPES,
    SERVICE_SCOPES,
    TICKET,
    HostOriginGuard,
    RedactQueryStrings,
    create_service_token,
    set_owner_password,
)
from job_hunter.config import Settings
from job_hunter.database import Base, build_engine, get_session
from job_hunter.models import ApiCredential, ApiToken, AuditEvent

PASSWORD = "correct horse battery staple"


@pytest.fixture()
def env(tmp_path: Path, monkeypatch):
    engine = build_engine(f"sqlite:///{tmp_path / 'auth.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)
    settings = Settings(_env_file=None, private_data_dir=tmp_path, database_url=f"sqlite:///{tmp_path / 'auth.db'}")
    for module in (api, auth, email_dispatch):
        monkeypatch.setattr(module, "get_settings", lambda: settings)

    def session_override():
        with factory() as session:
            yield session

    api.app.dependency_overrides[get_session] = session_override
    # No ``with``: the lifespan (init_db on the configured database) never runs.
    client = TestClient(api.app, base_url="http://localhost")
    env = type("Env", (), {})()
    env.client, env.factory, env.settings, env.engine = client, factory, settings, engine
    yield env
    api.app.dependency_overrides.pop(get_session, None)
    engine.dispose()


def _login(env) -> str:
    with env.factory() as session:
        if auth.owner_credential(session) is None:
            set_owner_password(session, PASSWORD)
    response = env.client.post("/api/v1/auth/login", json={"password": PASSWORD})
    assert response.status_code == 200, response.text
    return response.json()["token"]


def _service(env, scopes, name="automation") -> str:
    with env.factory() as session:
        token, _row = create_service_token(session, name, scopes)
    return token


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _routes() -> list[tuple[str, str]]:
    found = []
    for route in api.app.routes:
        if isinstance(route, APIRoute):
            for method in sorted(route.methods - {"HEAD"}):
                found.append((method, route.path))
    return found


def _url(path: str) -> str:
    return path.replace("{job_id}", "1").replace("{application_id}", "1")


def _fixed_scope(method: str, path: str) -> str | None:
    policy = ROUTE_POLICY[(method, path)]
    return None if callable(policy) else policy


# ---------------------------------------------------------------------------- policy coverage
def test_every_registered_route_is_in_the_policy_and_the_policy_has_no_stale_entries():
    registered = set(_routes())
    assert registered == set(ROUTE_POLICY), {
        "unmapped": sorted(registered - set(ROUTE_POLICY)),
        "stale": sorted(set(ROUTE_POLICY) - registered),
    }
    for policy in ROUTE_POLICY.values():
        assert callable(policy) or policy in {PUBLIC, AUTHENTICATED, TICKET, *SCOPES}


def test_only_liveness_login_and_the_oauth_hops_are_public():
    public = {key for key, policy in ROUTE_POLICY.items() if policy in {PUBLIC, TICKET}}
    assert public == {
        ("GET", "/api/v1/health"),
        ("POST", "/api/v1/auth/login"),
        ("GET", "/api/v1/gmail/connect"),
        ("GET", "/api/v1/gmail/readonly/connect"),  # ticket-checked, like the compose connect
        ("GET", "/api/v1/gmail/callback"),
    }


def test_privileged_actions_need_owner_only_scopes():
    expected = {
        ("POST", "/api/v1/employers/identity/confirm"): "identity",
        ("POST", "/api/v1/employers/identity/revoke"): "identity",
        ("POST", "/api/v1/applications/{application_id}/approve"): "approve",
        ("POST", "/api/v1/applications/{application_id}/send-email"): "send",
        ("POST", "/api/v1/applications/{application_id}/reconcile-send"): "send",
        ("POST", "/api/v1/applications/{application_id}/resolve-send"): "send",
        ("POST", "/api/v1/applications/{application_id}/withdraw"): "review",
        ("POST", "/api/v1/profile/import"): "review",
        ("POST", "/api/v1/profile/confirmed-facts"): "review",
        ("POST", "/api/v1/gmail/connect-ticket"): "admin",
    }
    for key, scope in expected.items():
        assert ROUTE_POLICY[key] == scope and scope in OWNER_ONLY_SCOPES
    private_reads = ["/api/v1/profile", "/api/v1/applications/{application_id}/cv", "/api/v1/workbook",
                     "/api/v1/contacts", "/api/v1/applications", "/api/v1/jobs/{job_id}"]
    for path in private_reads:
        assert ROUTE_POLICY[("GET", path)] == "read_private"


def test_a_route_missing_from_the_policy_is_refused(env):
    app = FastAPI(dependencies=[Depends(auth.authorize)])

    @app.get("/api/v1/not-reviewed")
    def not_reviewed():
        return {"leak": True}

    app.dependency_overrides[get_session] = api.app.dependency_overrides[get_session]
    token = _login(env)
    response = TestClient(app, base_url="http://localhost").get("/api/v1/not-reviewed", headers=_bearer(token))
    assert response.status_code == 403 and "leak" not in response.text


# ------------------------------------------------------------------- unauthenticated / unauthorized
@pytest.mark.parametrize("method,path", [key for key in sorted(ROUTE_POLICY) if ROUTE_POLICY[key] not in {PUBLIC, TICKET}])
def test_every_protected_route_rejects_missing_and_invalid_credentials(env, method, path):
    url = _url(path) + ("?enabled=true" if path.endswith("emergency-stop") else "")
    for headers in ({}, _bearer("jhs_not-a-real-token"), _bearer("jht_forged"), {"Authorization": "Basic Zm9vOmJhcg=="},
                    _bearer("")):
        response = env.client.request(method, url, headers=headers)
        assert response.status_code == 401, (method, path, headers, response.text)
        assert response.headers.get("www-authenticate") == "Bearer"


@pytest.mark.parametrize(
    "method,path",
    [key for key in sorted(ROUTE_POLICY) if _fixed_scope(*key) in SCOPES],
)
def test_every_scoped_route_rejects_a_credential_without_its_scope(env, method, path):
    scope = _fixed_scope(method, path)
    # The strongest service token that still lacks the scope (owner-only scopes: every service scope).
    token = _service(env, sorted(SERVICE_SCOPES - {scope}))
    response = env.client.request(method, _url(path), headers=_bearer(token))
    assert response.status_code == 403, (method, path, response.text)
    assert scope in response.json()["detail"]


def test_service_tokens_can_never_hold_owner_only_scopes(env):
    with env.factory() as session:
        for scope in sorted(OWNER_ONLY_SCOPES):
            with pytest.raises(ValueError, match="Owner-only"):
                create_service_token(session, "n8n", ["read", scope])
        with pytest.raises(ValueError, match="Unknown"):
            create_service_token(session, "n8n", ["read", "superuser"])
        with pytest.raises(ValueError):
            create_service_token(session, "n8n", [])
        token, row = create_service_token(session, "n8n", ["read"])
        # Defence in depth: a row tampered with in the database still cannot act as the owner.
        row.scopes = sorted(SCOPES)
        session.commit()
    for path in ("/api/v1/applications/1/approve", "/api/v1/applications/1/send-email",
                 "/api/v1/employers/identity/confirm", "/api/v1/gmail/connect-ticket"):
        assert env.client.post(path, headers=_bearer(token)).status_code == 403


def test_valid_credentials_reach_each_category(env):
    owner = _login(env)
    reader = _service(env, ["read"])
    private = _service(env, ["read_private"])
    pipeline = _service(env, ["pipeline"])
    form = _service(env, ["form_assist"])
    ok = [
        ("GET", "/api/v1/safety", reader),
        ("GET", "/api/v1/stats", reader),
        ("GET", "/api/v1/system/status", reader),
        ("GET", "/api/v1/applications", private),
        ("GET", "/api/v1/contacts", private),
        ("POST", "/api/v1/email-dispatches/recover", pipeline),
        ("GET", "/api/v1/safety", owner),
        ("GET", "/api/v1/auth/session", reader),
    ]
    for method, path, token in ok:
        response = env.client.request(method, path, headers=_bearer(token))
        assert response.status_code == 200, (method, path, response.text)
    response = env.client.post("/api/v1/permissions/check", headers=_bearer(form),
                               json={"action": "application_submit"})
    assert response.status_code == 200 and response.json()["allowed"] is False  # DRY_RUN stays on
    # Owner-only routes accept the owner session (the handler answers: no such packet / bad input).
    for path in ("/api/v1/applications/999/approve", "/api/v1/applications/999/send-email",
                 "/api/v1/applications/999/withdraw"):
        status = env.client.post(path, headers=_bearer(owner), json={"action": "email_send"}).status_code
        assert status not in {401, 403}, path
    status = env.client.post("/api/v1/employers/identity/confirm", headers=_bearer(owner),
                             json={"company": "Acme", "domain": "127.0.0.1"}).status_code
    assert status not in {401, 403}
    # A read-only credential is refused for private data and for every action.
    assert env.client.get("/api/v1/profile", headers=_bearer(reader)).status_code == 403
    assert env.client.post("/api/v1/scan", headers=_bearer(reader)).status_code == 403


def test_emergency_stop_on_is_delegable_but_off_needs_the_owner(env):
    stopper = _service(env, ["safety:stop"], name="n8n")
    owner = _login(env)
    for query in ("enabled=false", "enabled=0", "enabled=true&enabled=false", "enabled=yes&enabled=yes", ""):
        response = env.client.post(f"/api/v1/safety/emergency-stop?{query}", headers=_bearer(stopper))
        assert response.status_code == 403, query
    response = env.client.post("/api/v1/safety/emergency-stop?enabled=true", headers=_bearer(stopper))
    assert response.status_code == 200 and response.json()["emergency_stop"] is True
    with env.factory() as session:
        events = session.scalars(select(AuditEvent).where(AuditEvent.event_type.like("%emergency%"))).all()
        assert any("service:n8n" in str(event.details) for event in events)
    reader = _service(env, ["read"])
    assert env.client.post("/api/v1/safety/emergency-stop?enabled=true", headers=_bearer(reader)).status_code == 403
    response = env.client.post("/api/v1/safety/emergency-stop?enabled=false", headers=_bearer(owner))
    assert response.status_code == 200 and response.json()["emergency_stop"] is False


# -------------------------------------------------------------------- Host / Origin / CSRF
@pytest.mark.parametrize("host", ["attacker.example", "attacker.example:8000", "localhost.attacker.example",
                                  "127.0.0.1.nip.io", "0.0.0.0:8000", "192.168.1.5:8000", ""])
def test_invalid_host_headers_are_rejected_before_routing(env, host):
    token = _login(env)
    response = env.client.get("/api/v1/safety", headers={**_bearer(token), "Host": host})
    assert response.status_code == 400 and response.json()["detail"] == "Invalid Host header."
    # Even public routes: a DNS-rebinding page cannot probe the API.
    assert env.client.get("/api/v1/health", headers={"Host": host}).status_code == 400


@pytest.mark.parametrize("host", ["localhost", "localhost:8000", "127.0.0.1:8000", "[::1]:8000", "api:8000",
                                  "LOCALHOST:8000"])
def test_loopback_and_compose_hosts_are_accepted(env, host):
    assert env.client.get("/api/v1/health", headers={"Host": host}).status_code == 200


def test_host_guard_refuses_duplicate_or_missing_host_headers():
    guard = HostOriginGuard(None, lambda: Settings(_env_file=None))

    def scope(*headers):
        return {"type": "http", "method": "GET", "path": "/api/v1/health",
                "headers": [(name.encode(), value.encode()) for name, value in headers]}

    assert guard.problem(scope(("host", "localhost"))) is None
    assert guard.problem(scope())[0] == 400
    assert guard.problem(scope(("host", "localhost"), ("host", "attacker.example")))[0] == 400
    assert guard.problem(scope(("host", "localhost"), ("origin", "null")))[0] == 403
    assert guard.problem(scope(("host", "localhost"), ("origin", "http://localhost"),
                               ("origin", "http://localhost")))[0] == 403


@pytest.mark.parametrize("origin", ["http://attacker.example", "null", "http://localhost:8501", "http://127.0.0.1:8000"])
def test_cross_origin_requests_are_rejected_even_with_a_valid_token(env, origin):
    token = _login(env)
    response = env.client.post("/api/v1/safety/emergency-stop?enabled=true", headers={**_bearer(token), "Origin": origin})
    assert response.status_code == 403 and "Cross-origin" in response.json()["detail"]
    with env.factory() as session:
        assert not session.scalars(select(AuditEvent).where(AuditEvent.event_type.like("%emergency%"))).all()


def test_an_explicitly_allowed_origin_is_accepted(env, monkeypatch):
    settings = env.settings.model_copy(update={"api_allowed_origins": "http://localhost:8501"})
    monkeypatch.setattr(auth, "get_settings", lambda: settings)
    token = _login(env)
    response = env.client.get("/api/v1/safety", headers={**_bearer(token), "Origin": "http://localhost:8501"})
    assert response.status_code == 200


def test_cross_site_browser_requests_are_rejected_except_the_oauth_navigation(env):
    token = _login(env)
    cross = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "cors"}
    assert env.client.get("/api/v1/safety", headers={**_bearer(token), **cross}).status_code == 403
    assert env.client.post("/api/v1/auth/login", json={"password": PASSWORD},
                           headers={"Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "cors"}).status_code == 403
    # A top-level navigation to the Gmail OAuth hops passes the guard (the route then needs a ticket).
    navigate = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"}
    assert env.client.get("/api/v1/gmail/connect", headers=navigate).status_code == 401
    # ...but a cross-site navigation to anything else does not.
    assert env.client.get("/api/v1/workbook", headers={**_bearer(token), **navigate}).status_code == 403


def test_cookies_never_authenticate_so_there_is_no_csrf_surface(env):
    token = _login(env)
    login = env.client.post("/api/v1/auth/login", json={"password": PASSWORD})
    assert "set-cookie" not in {name.casefold() for name in login.headers}
    for cookie in (f"session={token}", f"Authorization=Bearer {token}", f"token={token}"):
        response = env.client.post("/api/v1/safety/emergency-stop?enabled=true", headers={"Cookie": cookie})
        assert response.status_code == 401
    env.client.cookies.clear()


def test_docs_and_openapi_schema_are_not_served(env):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert env.client.get(path).status_code == 404


def test_health_is_minimal_and_status_needs_a_credential(env):
    assert env.client.get("/api/v1/health").json() == {"status": "ok"}
    assert env.client.get("/api/v1/system/status").status_code == 401


# ------------------------------------------------------------------------ login and sessions
def test_login_needs_a_password_to_be_set_first(env):
    response = env.client.post("/api/v1/auth/login", json={"password": PASSWORD})
    assert response.status_code == 503 and "set-password" in response.json()["detail"]
    with env.factory() as session, pytest.raises(ValueError):
        set_owner_password(session, "short")


def test_secrets_are_stored_only_as_hashes_and_never_audited(env):
    token = _login(env)
    service = _service(env, ["read"])
    with env.factory() as session:
        credential = session.scalar(select(ApiCredential))
        assert credential.secret_hash.startswith("scrypt$") and PASSWORD not in credential.secret_hash
        stored = " ".join(f"{row.token_sha256} {row.name} {row.scopes}" for row in session.scalars(select(ApiToken)))
        audit = " ".join(str(event.details) for event in session.scalars(select(AuditEvent)))
    for secret in (token, service, PASSWORD):
        assert secret not in stored and secret not in audit


def test_session_lifecycle_logout_idle_expiry_and_password_change(env):
    token = _login(env)
    whoami = env.client.get("/api/v1/auth/session", headers=_bearer(token)).json()
    assert whoami["kind"] == "session" and set(whoami["scopes"]) == set(SCOPES)
    assert env.client.post("/api/v1/auth/logout", headers=_bearer(token)).json() == {"logged_out": True}
    assert env.client.get("/api/v1/safety", headers=_bearer(token)).status_code == 401

    def age(token: str, **changes):
        with env.factory() as session:
            row = session.scalar(select(ApiToken).where(ApiToken.token_sha256 == auth.token_digest(token)))
            for name, value in changes.items():
                setattr(row, name, value)
            session.commit()

    idle = _login(env)
    age(idle, last_used_at=datetime.now(UTC) - timedelta(minutes=31))
    assert env.client.get("/api/v1/safety", headers=_bearer(idle)).status_code == 401
    expired = _login(env)
    age(expired, expires_at=datetime.now(UTC) - timedelta(seconds=1))
    assert env.client.get("/api/v1/safety", headers=_bearer(expired)).status_code == 401

    active = _login(env)
    service = _service(env, ["read"])
    with env.factory() as session:
        set_owner_password(session, PASSWORD + " v2")
    assert env.client.get("/api/v1/safety", headers=_bearer(active)).status_code == 401
    assert env.client.get("/api/v1/safety", headers=_bearer(service)).status_code == 200  # revoked separately
    # Service tokens cannot "log out"; they are revoked with the CLI.
    assert env.client.post("/api/v1/auth/logout", headers=_bearer(service)).status_code == 400


def test_failed_logins_lock_out_with_back_off_until_unlocked(env):
    _login(env)
    for _ in range(env.settings.api_login_max_failures):
        assert env.client.post("/api/v1/auth/login", json={"password": "wrong password!"}).status_code == 401
    locked = env.client.post("/api/v1/auth/login", json={"password": PASSWORD})
    assert locked.status_code == 429 and int(locked.headers["retry-after"]) > 0
    with env.factory() as session:
        auth.unlock_login(session)
    assert env.client.post("/api/v1/auth/login", json={"password": PASSWORD}).status_code == 200


# --------------------------------------------------------------------------------- tickets
def test_gmail_connect_ticket_is_single_use_scoped_and_short_lived(env):
    owner = _login(env)
    assert env.client.post("/api/v1/gmail/connect-ticket", headers=_bearer(_service(env, ["read", "pipeline"]))).status_code == 403
    path = env.client.post("/api/v1/gmail/connect-ticket", headers=_bearer(owner)).json()["path"]
    ticket = path.split("ticket=")[1]
    # A ticket is not a bearer credential for anything.
    assert env.client.get("/api/v1/safety", headers=_bearer(ticket)).status_code == 401
    # A session token is not a ticket.
    assert env.client.get(f"/api/v1/gmail/connect?ticket={owner}").status_code == 401
    first = env.client.get(path, follow_redirects=False)
    assert first.status_code == 503  # ticket accepted; OAuth client not configured in tests
    assert env.client.get(path, follow_redirects=False).status_code == 401  # used
    late = env.client.post("/api/v1/gmail/connect-ticket", headers=_bearer(owner)).json()["path"]
    with env.factory() as session:
        row = session.scalar(select(ApiToken).where(ApiToken.kind == "ticket", ApiToken.revoked_at.is_(None)))
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()
    assert env.client.get(late, follow_redirects=False).status_code == 401


# ------------------------------------------------------------------------------ logging
def test_access_log_query_strings_are_redacted():
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1:5000", "GET", "/api/v1/gmail/callback?code=SECRETCODE&state=S", "1.1", 200),
                               None)
    RedactQueryStrings().filter(record)
    assert "SECRETCODE" not in record.getMessage() and "?[redacted]" in record.getMessage()
    auth.install_log_redaction()
    auth.install_log_redaction()
    filters = logging.getLogger("uvicorn.access").filters
    assert sum(isinstance(item, RedactQueryStrings) for item in filters) == 1


def test_authorization_failures_do_not_log_the_presented_token(env, caplog):
    caplog.set_level(logging.DEBUG)
    env.client.get("/api/v1/safety", headers=_bearer("jhs_PRESENTED_SECRET"))
    env.client.post("/api/v1/auth/login", json={"password": "PRESENTED_PASSWORD"})
    assert "PRESENTED_SECRET" not in caplog.text and "PRESENTED_PASSWORD" not in caplog.text


# ---------------------------------------------------------------------------------- CLI
def test_cli_bootstrap_token_management_and_recovery(env, monkeypatch, capsys):
    run = lambda *argv: auth.main(list(argv), session_factory=env.factory)  # noqa: E731
    monkeypatch.setattr("sys.stdin", io.StringIO(PASSWORD + "\n"))
    assert run("set-password", "--stdin") == 0
    assert env.client.post("/api/v1/auth/login", json={"password": PASSWORD}).status_code == 200
    capsys.readouterr()
    assert run("create-token", "--name", "n8n", "--scopes", "read,pipeline,safety:stop", "--days", "30") == 0
    token = capsys.readouterr().out.strip().splitlines()[-1]
    assert token.startswith("jht_")
    assert env.client.get("/api/v1/safety", headers=_bearer(token)).status_code == 200
    assert run("create-token", "--name", "bad", "--scopes", "read,approve") == 2
    assert run("list-tokens") == 0
    listing = capsys.readouterr().out
    assert "n8n" in listing and token not in listing
    with env.factory() as session:
        token_id = session.scalar(select(ApiToken.id).where(ApiToken.name == "n8n"))
    assert run("revoke-token", str(token_id)) == 0
    assert env.client.get("/api/v1/safety", headers=_bearer(token)).status_code == 401
    session_token = env.client.post("/api/v1/auth/login", json={"password": PASSWORD}).json()["token"]
    assert run("revoke-sessions") == 0
    assert env.client.get("/api/v1/safety", headers=_bearer(session_token)).status_code == 401
    other = _service(env, ["read"])
    assert run("revoke-all") == 0
    assert env.client.get("/api/v1/safety", headers=_bearer(other)).status_code == 401
    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
    assert run("set-password", "--stdin") == 2
    assert run("unlock") == 0
