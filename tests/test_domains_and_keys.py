"""P1: collision-resistant employer keys and public-domain validation.

Regression tests for the third Codex review: ``company_key("A B") == company_key("AB")``,
private hosting suffixes (``appspot.com``), IP literals and local/reserved names were accepted
as employer identity. One implementation (``job_hunter.domains``) now serves confirmation,
the registry, evidence, ATS relationships and vacancy verification; these tests check each path.
"""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from job_hunter import employer_identity, models  # noqa: F401 - registers every table
from job_hunter.database import Base, build_engine
from job_hunter.domains import (
    KEY_VERSION,
    RESERVED_DOMAINS,
    board_slug_key,
    employer_key,
    is_ip_literal,
    is_private_hosting_tenant,
    is_reserved_domain,
    normalize_host,
    public_suffix,
    registrable_domain,
)
from job_hunter.employer_identity import (
    IdentityError,
    company_key,
    confirm_employer_board,
    confirm_employer_domain,
    identity_snapshot,
    record_linked_boards,
    record_trusted_configuration,
    registry_links,
)
from job_hunter.outreach_policy import contact_on_verified_employer
from job_hunter.vacancy import (
    ats_board_identity,
    employer_domains,
    employer_identity_verified,
    is_employer_origin_url,
    url_origin,
    vacancy_relationship_reasons,
    verified_identity,
)
from tests.p0_fixtures import IDENTITY_EXPIRES_AT, ready_job

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def session(monkeypatch, tmp_path):
    engine = build_engine(f"sqlite:///{tmp_path / 'identity.db'}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(employer_identity, "current_registry_links", lambda: set())
    with sessionmaker(bind=engine, class_=Session, expire_on_commit=False)() as db:
        yield db
    engine.dispose()


# ------------------------------------------------------------------------------- employer keys
@pytest.mark.parametrize("a,b", [
    ("A B", "AB"),
    ("A.B", "AB"),
    ("A-B", "A B"),
    ("Acme, Inc.", "Acme Inc"),
    ("Meta", "Metabase"),
    ("Acme AI", "AcmeAI"),
    ("Асме", "Acme"),  # Cyrillic look-alikes stay a different employer (fail closed)
    ("Acme 1", "Acme I"),
    ("Acme\tAI", "AcmeAI"),  # a control-character separator is a space, never deleted
    ("A\nB", "AB"),
])
def test_distinct_names_never_share_a_key(a, b):
    assert employer_key(a) != employer_key(b)


@pytest.mark.parametrize("a,b", [
    ("ACME AI", "acme ai"),
    ("  Acme   AI\t", "Acme AI"),
    ("Acme\nAI", "Acme AI"),
    ("Acme\tAI", "Acme\u00a0AI"),  # tab and no-break space are word separators
    ("ＡＣＭＥ ＡＩ", "Acme AI"),  # full-width compatibility forms
    ("ﬁnance co", "finance co"),  # NFKC ligature
    ("Ac​me AI", "Acme AI"),  # zero-width space (format character) removed
    ("Acme­ AI", "Acme AI"),  # soft hyphen removed
    ("Straße", "STRASSE"),  # full case folding
])
def test_case_width_and_whitespace_variants_share_a_key(a, b):
    assert employer_key(a) == employer_key(b)


def test_keys_are_stable_idempotent_and_bounded():
    assert employer_key("A B") == "a b" and employer_key("AB") == "ab"
    assert company_key("A B") == employer_key("A B")
    for name in ("Acme AI", "ＡＣＭＥ", " x ", "Ünïcødé Co."):
        assert employer_key(employer_key(name)) == employer_key(name)
    assert employer_key("") == "" and employer_key(None) == ""  # type: ignore[arg-type]
    assert len(employer_key("x" * 1000)) == 300
    assert KEY_VERSION == "nfkc-casefold-ws-v2"


def test_the_migration_uses_a_frozen_copy_that_matches_the_key_function():
    path = ROOT / "migrations" / "versions" / "20261205_05_api_auth_and_employer_keys.py"
    spec = importlib.util.spec_from_file_location("migration_05", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    corpus = ["A B", "AB", "A.B", "ＡＣＭＥ", "Ac​me", "Straße", "  x\t y ", "Acme, Inc.", "", "x" * 400]
    for name in corpus:
        assert module._employer_key(name) == employer_key(name)
    assert module._legacy_key("A B") == module._legacy_key("AB")  # the defect being migrated away


def test_board_slugs_keep_punctuation():
    assert board_slug_key(" ExampleAI ") == "exampleai"
    assert board_slug_key("example-ai") != board_slug_key("exampleai")


# ---------------------------------------------------------------------------- domain parsing
@pytest.mark.parametrize("value,expected", [
    ("acme.com", "acme.com"),
    ("https://careers.acme.com/jobs?x=1", "acme.com"),
    ("ACME.COM.", "acme.com"),
    ("  acme.com  ", "acme.com"),
    ("acme.com:443", "acme.com"),
    ("jobs.eu.acme.co.uk", "acme.co.uk"),
    ("acme.com.au", "acme.com.au"),
    ("bücher.de", "xn--bcher-kva.de"),
    ("https://BÜCHER.de/karriere", "xn--bcher-kva.de"),
    ("xn--bcher-kva.de", "xn--bcher-kva.de"),
    ("ａｃｍｅ.com", "acme.com"),
    # Look-alikes of the reserved documentation domains are ordinary public domains.
    ("exampleco.com", "exampleco.com"),
    ("https://jobs.example-labs.org/", "example-labs.org"),
    ("example.ai", "example.ai"),
    ("foo.appspot.com", "foo.appspot.com"),  # private suffix: the tenant, never appspot.com
    ("a.b.foo.appspot.com", "foo.appspot.com"),
    ("user.github.io", "user.github.io"),
])
def test_registrable_domain_uses_the_full_public_suffix_list(value, expected):
    assert registrable_domain(value) == expected


@pytest.mark.parametrize("value", [
    # public suffixes themselves (ICANN and private)
    "com", "co.uk", "appspot.com", "github.io", "https://appspot.com/",
    # IPv4 in every spelling inet_aton accepts, private and link-local ranges
    "127.0.0.1", "http://127.0.0.1:8000/x", "127.1", "0x7f.0.0.1", "2130706433", "017700000001",
    "10.0.0.1", "192.168.1.1", "172.16.0.1", "169.254.169.254", "0.0.0.0", "8.8.8.8",
    # IPv6
    "::1", "[::1]", "http://[::1]:8000/", "[2001:db8::1]", "[::ffff:127.0.0.1]", "fe80::1",
    # localhost and special-use / private-use names
    "localhost", "LOCALHOST.", "api.localhost", "http://localhost:8000/", "printer.local", "db.internal",
    "x.corp", "nas.home.arpa", "x.home", "x.lan", "x.test", "x.example", "x.invalid", "abc.onion",
    "1.0.0.127.in-addr.arpa", "x.alt", "x.localdomain", "x.intranet", "x.private",
    # single labels, unknown TLDs, malformed names
    "intranet", "acme", "acme.notarealtld", "a..com", ("a" * 64) + ".com", "-", ".", "",
    # credentials, odd schemes and malformed ports
    "https://acme.com@evil.com/", "https://user:pw@acme.com/", "ftp://acme.com/", "javascript:alert(1)",
    "file:///etc/hosts", "acme.com:99999", "acme.com:port",
])
def test_non_public_destinations_are_rejected(value):
    assert registrable_domain(value) == ""


def test_ip_literal_detection_and_private_hosting_tenants():
    for value in ("127.0.0.1", "127.1", "0x7f.1", "2130706433", "::1", "[::1]", "fe80::1%eth0"):
        assert is_ip_literal(value)
    for value in ("acme.com", "1password.com", "123.com", "deadbeef.com"):
        assert not is_ip_literal(value)
    assert registrable_domain("123.com") == "123.com"
    assert is_private_hosting_tenant("foo.appspot.com") and is_private_hosting_tenant("user.github.io")
    assert not is_private_hosting_tenant("acme.com") and not is_private_hosting_tenant("acme.co.uk")
    assert public_suffix("foo.appspot.com") == "appspot.com" and public_suffix("acme.co.uk") == "co.uk"


# --------------------------------------------------------- one rule across every identity path
@pytest.mark.parametrize("value,message", [
    ("127.0.0.1", "IP address"),
    ("http://[::1]:8000/", "IP address"),
    ("2130706433", "IP address"),
    ("localhost", "Not a public domain"),
    ("db.internal", "Not a public domain"),
    ("appspot.com", "Not a public domain"),
    ("co.uk", "Not a public domain"),
    ("acme.notarealtld", "Not a public domain"),
    ("foo.appspot.com", "hosting"),
    ("acme.github.io", "hosting"),
    ("gmail.com", "webmail"),
    ("https://boards.greenhouse.io/acme", "ATS"),
    ("remoteok.com", "job-board"),
])
def test_user_confirmation_refuses_non_employer_domains(session, value, message):
    with pytest.raises(IdentityError, match=message):
        confirm_employer_domain(session, "Acme", value)
    assert identity_snapshot(session, "Acme", registry=set())["status"] == "unverified"


def test_confirmation_normalizes_subdomains_case_and_idn(session):
    row = confirm_employer_domain(session, "Acme", "https://Careers.ACME.ai/jobs")
    assert row.value == "acme.ai"
    assert confirm_employer_domain(session, "Bücher GmbH", "jobs.bücher.de").value == "xn--bcher-kva.de"
    snapshot = identity_snapshot(session, "ACME", registry=set())
    assert [entry["domain"] for entry in snapshot["domains"]] == ["acme.ai"]


def test_one_employers_identity_never_applies_to_a_colliding_name(session):
    confirm_employer_domain(session, "A B", "https://ab-holdings.com")
    assert identity_snapshot(session, "A B", registry=set())["status"] == "verified"
    assert identity_snapshot(session, "a  b", registry=set())["status"] == "verified"
    for other in ("AB", "A.B", "A-B", "A B Inc"):
        assert identity_snapshot(session, other, registry=set())["status"] == "unverified", other


def test_registry_ignores_non_public_company_urls_but_keeps_the_board(session):
    registry = {"greenhouse": [
        {"company": "Acme", "slug": "acme", "company_url": "http://127.0.0.1:8000", "identity_verified": True},
        {"company": "Beta", "slug": "beta", "company_url": "https://beta.appspot.com", "identity_verified": True},
        {"company": "Gamma", "slug": "gamma", "company_url": "https://www.gamma.io/", "identity_verified": True},
        {"company": "Delta", "slug": "delta", "company_url": "https://delta.com", "identity_verified": False},
    ]}
    links = registry_links(registry)
    domains = {(key, value) for key, kind, value in links if kind == "domain"}
    assert domains == {("gamma", "gamma.io")}
    assert ("acme", "ats_board", "greenhouse:acme") in links
    assert not any(key == "delta" for key, _kind, _value in links)
    record_trusted_configuration(session, registry)
    session.commit()
    gamma = identity_snapshot(session, "Gamma", registry=set(links))
    assert [entry["domain"] for entry in gamma["domains"]] == ["gamma.io"]
    acme = identity_snapshot(session, "Acme", registry=set(links))
    assert acme["domains"] == [] and [board["slug"] for board in acme["boards"]] == ["acme"]


def test_linked_boards_need_evidence_on_a_verified_domain(session):
    confirm_employer_domain(session, "Acme", "acme.ai")
    recorded = record_linked_boards(session, "Acme", [
        {"provider": "greenhouse", "slug": "acme", "evidence_url": "https://careers.acme.ai/jobs"},
        {"provider": "lever", "slug": "acme", "evidence_url": "https://acme.appspot.com/jobs"},
        {"provider": "ashby", "slug": "acme", "evidence_url": "http://127.0.0.1/acme.ai"},
        {"provider": "workable", "slug": "acme", "evidence_url": "https://acme.ai.evil.com/"},
    ])
    assert recorded == ["greenhouse:acme"]
    # A board confirmation keeps the slug exactly (case aside): another tenant's slug is not the same board.
    confirm_employer_board(session, "Acme", "https://boards.greenhouse.io/Acme-Labs")
    boards = {board["slug"] for board in identity_snapshot(session, "Acme", registry=set())["boards"]}
    assert boards == {"acme", "acme-labs"}


def _entry(domain: str, **extra):
    return {"domain": domain, "basis": "user_confirmed", "evidence_url": f"https://{domain}/",
            "verified_by": "local_user", "expires_at": IDENTITY_EXPIRES_AT, **extra}


def test_vacancy_verification_revalidates_every_snapshot_entry():
    forged = ready_job(employer_identity={"status": "verified", "boards": [], "domains": [
        _entry("127.0.0.1"), _entry("localhost"), _entry("foo.appspot.com"), _entry("appspot.com"),
        _entry("db.internal"), _entry("gmail.com"),
        _entry("stale.com", expires_at=(datetime.now(UTC) - timedelta(seconds=1)).isoformat()),
        _entry("noexpiry.com", expires_at=""), _entry("garbage.com", expires_at="tomorrow"),
    ]})
    assert verified_identity(forged)["status"] == "unverified"
    good = ready_job(employer_identity={"status": "verified", "boards": [], "domains": [_entry("acme.ai")]})
    assert employer_domains(good) == {"acme.ai"}
    # Naive timestamps are read as UTC.
    naive = ready_job(employer_identity={"domains": [_entry("acme.ai", expires_at="2099-01-01T00:00:00")]})
    assert employer_domains(naive) == {"acme.ai"}


def test_evidence_and_contacts_follow_the_same_rule():
    job = ready_job(employer_identity={"status": "verified", "boards": [], "domains": [_entry("acme.ai")]})
    # Legitimate relationships are preserved: subdomains of the verified domain.
    assert contact_on_verified_employer({"email": "hr@mail.acme.ai"}, job)
    assert is_employer_origin_url("https://careers.acme.ai/jobs/1", job)
    # Look-alikes, IP literals and hosting tenants are not the employer.
    for email in ("hr@acme.ai.evil.com", "hr@127.0.0.1", "hr@[127.0.0.1]", "hr@acme.appspot.com", "hr@localhost"):
        assert not contact_on_verified_employer({"email": email, "channel_type": "job_posting_contact"}, job), email
    for url in ("http://127.0.0.1/acme.ai", "https://acme.appspot.com/", "https://acme.ai@evil.com/",
                "http://localhost:8000/acme.ai"):
        assert not is_employer_origin_url(url, job), url


# ------------------------------------------------- reserved documentation domains (RFC 2606)
RESERVED_SPELLINGS = [
    "example.com", "example.net", "example.org", "EXAMPLE.ORG", "example.com.", " example.net ",
    "https://example.com/careers", "http://careers.example.org:8443/jobs?x=1", "a.b.c.example.net",
    "www.example.com", "ｅｘａｍｐｌｅ.com",  # full-width spelling, mapped by UTS #46
]


@pytest.mark.parametrize("value", RESERVED_SPELLINGS)
def test_reserved_example_domains_and_subdomains_are_never_public(value):
    assert registrable_domain(value) == "" and public_suffix(value) == ""
    assert normalize_host(value.strip().split("//")[-1].split("/")[0].split(":")[0]) == ""


def test_the_reserved_domain_policy_is_explicit_and_complete():
    assert RESERVED_DOMAINS == {"example.com", "example.net", "example.org"}
    for domain in RESERVED_DOMAINS:
        assert is_reserved_domain(domain) and is_reserved_domain(f"jobs.{domain}")
        assert registrable_domain(domain) == ""  # not left to the Public Suffix List
    for allowed in ("exampleco.com", "example.ai", "notexample.com", "example.com.evil-but-public.io"):
        assert not is_reserved_domain(allowed), allowed


@pytest.mark.parametrize("value", ["example.com", "https://careers.example.org/jobs", "hr.example.net"])
def test_reserved_domains_cannot_be_confirmed(session, value):
    with pytest.raises(IdentityError, match="Not a public domain"):
        confirm_employer_domain(session, "Acme", value)
    assert identity_snapshot(session, "Acme", registry=set())["status"] == "unverified"


def test_reserved_domains_cannot_enter_the_trusted_registry(session):
    registry = {"greenhouse": [
        {"company": "Acme", "slug": "acme", "company_url": "https://example.com", "identity_verified": True},
        {"company": "Beta", "slug": "beta", "company_url": "https://jobs.example.org/", "identity_verified": True},
        {"company": "Gamma", "slug": "gamma", "company_url": "https://gamma.io/", "identity_verified": True},
    ]}
    links = registry_links(registry)
    assert {value for _key, kind, value in links if kind == "domain"} == {"gamma.io"}
    record_trusted_configuration(session, registry)
    session.commit()
    assert identity_snapshot(session, "Acme", registry=set(links))["domains"] == []


def test_reserved_domains_cannot_establish_ats_ownership_or_vacancy_evidence(session):
    # Forged snapshot entries naming a reserved domain are dropped on re-validation, so a board
    # "linked" from it is not the employer's and its pages are not employer-origin evidence.
    forged = ready_job(employer_identity={"status": "verified", "domains": [_entry("example.com"),
                                                                           _entry("careers.example.net")],
                                          "boards": [{"provider": "greenhouse", "slug": "acme",
                                                      "basis": "linked_from_verified_domain",
                                                      "evidence_url": "https://example.com/careers",
                                                      "expires_at": IDENTITY_EXPIRES_AT}]})
    assert employer_identity_verified(forged) is False and employer_domains(forged) == set()
    assert ats_board_identity("https://boards.greenhouse.io/acme/jobs/1", forged)["verified"] is False
    for url in ("https://example.com/jobs/1", "https://careers.example.net/jobs/1"):
        assert not is_employer_origin_url(url, forged)
        assert url_origin(url, forged) == "other"
    assert not contact_on_verified_employer({"email": "hr@example.com"}, forged)
    # A real employer can still link a board from its own verified domain, but not one whose
    # only evidence lives on a reserved domain.
    confirm_employer_domain(session, "Acme", "acme.ai")
    recorded = record_linked_boards(session, "Acme", [
        {"provider": "greenhouse", "slug": "acme", "evidence_url": "https://careers.acme.ai/jobs"},
        {"provider": "lever", "slug": "acme", "evidence_url": "https://example.com/acme"},
    ])
    assert recorded == ["greenhouse:acme"]


def test_vacancy_relationship_compares_exact_board_slugs():
    same = ready_job(official_vacancy_url="https://boards.greenhouse.io/ExampleAI/jobs/1",
                     application_url="https://boards.greenhouse.io/exampleai/jobs/1")
    assert vacancy_relationship_reasons(same) == []
    other = ready_job(official_vacancy_url="https://boards.greenhouse.io/example-ai/jobs/1",
                      application_url="https://boards.greenhouse.io/exampleai/jobs/1")
    assert vacancy_relationship_reasons(other)
