"""Verified candidate facts with provenance (P0 remediation, Codex review item 6).

A candidate fact may appear in a tailored CV, cover letter, recruiter email, application
answer or form only when it was read from the imported CV text (provenance ``cv``) or the
candidate explicitly confirmed it (``candidate_confirmed``). Configured fallbacks — a
default city, hard-coded profile links, a LinkedIn snapshot — are never presented as facts.

``profile["candidate_confirmed"]`` holds what the candidate confirmed personally::

    {"location": "Noida, India", "links": {"github": "https://github.com/..."},
     "answers": {"notice_period": "30 days"}, "confirmed_at": "...", "confirmed_by": "local_user"}
"""

from __future__ import annotations

from typing import Any

LINK_KEYS = ("linkedin", "github", "website", "portfolio")
#: Fields the importer has always read from the CV text with a regex (never a fallback), so a
#: legacy profile imported before provenance was recorded may still present them.
IDENTITY_FIELDS = ("full_name", "headline", "email", "phone")


def _provenance(profile: dict[str, Any]) -> dict[str, Any]:
    return dict(profile.get("field_provenance") or {})


def candidate_confirmed(profile: dict[str, Any]) -> dict[str, Any]:
    return dict(profile.get("candidate_confirmed") or {})


def field_source(profile: dict[str, Any], field: str) -> str:
    """``cv`` / ``candidate_confirmed`` / ``unverified`` / ``missing`` for one profile field."""
    confirmed = candidate_confirmed(profile)
    if str(confirmed.get(field) or "").strip():
        return "candidate_confirmed"
    if not str(profile.get(field) or "").strip():
        return "missing"
    provenance = _provenance(profile)
    if provenance.get(field) == "cv":
        return "cv"
    if not provenance and field in IDENTITY_FIELDS:
        return "cv"  # Legacy import: identity fields were only ever read from the CV text.
    return "unverified"


def verified_value(profile: dict[str, Any], field: str) -> tuple[str, str]:
    """(value, source) — empty value unless read from the CV or confirmed by the candidate."""
    confirmed = candidate_confirmed(profile)
    if str(confirmed.get(field) or "").strip():
        return str(confirmed[field]).strip(), "candidate_confirmed"
    source = field_source(profile, field)
    if source == "cv":
        return str(profile.get(field) or "").strip(), "cv"
    return "", source


def verified_location(profile: dict[str, Any]) -> str:
    """The candidate's city/location only when the CV states it or the candidate confirmed it."""
    return verified_value(profile, "location")[0]


def candidate_country(profile: dict[str, Any]) -> str:
    """The country from the candidate's own brief ("I am based in India and will remain there")."""
    policy = dict(profile.get("candidate_policy") or {})
    return str(policy.get("physical_base_country") or "India")


def location_for_letters(profile: dict[str, Any]) -> str:
    """Verified location, else the candidate's stated country (never a configured city)."""
    return verified_location(profile) or candidate_country(profile)


def verified_links(profile: dict[str, Any]) -> dict[str, str]:
    """Profile links read from the CV text or confirmed by the candidate; defaults are dropped."""
    link_provenance = dict(_provenance(profile).get("links") or {})
    links: dict[str, str] = {}
    for key, url in dict(profile.get("links") or {}).items():
        if url and link_provenance.get(key) == "cv":
            links[str(key)] = str(url)
    for key, url in dict(candidate_confirmed(profile).get("links") or {}).items():
        if url:
            links[str(key)] = str(url)
    return links


def link_source(profile: dict[str, Any], key: str) -> str:
    if str(dict(candidate_confirmed(profile).get("links") or {}).get(key) or ""):
        return "candidate_confirmed"
    if not str(dict(profile.get("links") or {}).get(key) or ""):
        return "missing"
    return "cv" if dict(_provenance(profile).get("links") or {}).get(key) == "cv" else "unverified"


def verified_candidate_snapshot(profile: dict[str, Any]) -> dict[str, Any]:
    """Identity and contact facts for packets and forms, each with its provenance."""
    snapshot: dict[str, Any] = {}
    sources: dict[str, Any] = {}
    for field in ("full_name", "email", "phone", "location"):
        value, source = verified_value(profile, field)
        snapshot[field] = value
        sources[field] = source
    snapshot["country"] = candidate_country(profile)
    sources["country"] = "candidate_policy"
    snapshot["links"] = {key: url for key, url in verified_links(profile).items() if key in LINK_KEYS}
    sources["links"] = {key: link_source(profile, key) for key in snapshot["links"]}
    snapshot["provenance"] = sources
    return snapshot


def unverified_fields(profile: dict[str, Any]) -> list[str]:
    """Profile values that exist but may not be used in candidate materials."""
    names = [
        field for field in ("full_name", "headline", "email", "phone", "location")
        if field_source(profile, field) == "unverified"
    ]
    names += [f"links.{key}" for key in dict(profile.get("links") or {}) if link_source(profile, key) == "unverified"]
    return names
