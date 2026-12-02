"""Host-side employer-form assistant.

Examples (run from the project root on the Mac, not inside Docker):

    .venv/bin/python scripts/form_assist.py --application-id 12
    .venv/bin/python scripts/form_assist.py --application-id 12 --cv ~/Desktop/tailored_cv.pdf
    .venv/bin/python scripts/form_assist.py --url https://careers.example.com/contact --kind contact_form

The browser opens headed by default so you can watch, review and finish the form yourself.
Nothing is submitted unless --submit is given AND the central permission guard allows it
(emergency stop off, DRY_RUN=false, the per-action switch on, a current human approval for
this exact content, daily cap not reached). With the safe defaults it will always refuse.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import httpx

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from job_hunter.browser.form_assistant import FormAssistant  # noqa: E402
from job_hunter.config import get_settings  # noqa: E402
from job_hunter.permissions import (  # noqa: E402
    OutboundAction,
    PermissionDecision,
    PermissionDenied,
    PermissionGuard,
)

DEFAULT_API = "http://127.0.0.1:8000"


def _api_get(api: str, path: str) -> dict | None:
    try:
        response = httpx.get(f"{api}{path}", timeout=20)
    except httpx.HTTPError as exc:
        print(f"warning: local API unavailable for {path} ({type(exc).__name__})", file=sys.stderr)
        return None
    if response.status_code == 404:
        print(f"warning: {path} returned 404", file=sys.stderr)
        return None
    response.raise_for_status()
    return response.json()


def _post_result(api: str, application_id: int, payload: dict) -> None:
    try:
        response = httpx.post(
            f"{api}/api/v1/applications/{application_id}/form-result", json=payload, timeout=20
        )
    except httpx.HTTPError as exc:
        print(f"warning: could not record the result ({type(exc).__name__})", file=sys.stderr)
        return
    if response.status_code == 404:
        print("warning: the API has no form-result endpoint; result printed only", file=sys.stderr)
    elif response.is_error:
        print(
            f"warning: the API rejected the result (HTTP {response.status_code})", file=sys.stderr
        )


def _resolve_cv(args: argparse.Namespace, application: dict | None) -> str:
    settings = get_settings()
    private_dir = Path(settings.private_data_dir).resolve()
    if args.cv:
        candidate = Path(args.cv).expanduser().resolve()
        if not candidate.is_file():
            raise SystemExit(f"CV file not found: {candidate}")
        if not candidate.is_relative_to(private_dir):
            raise SystemExit(
                f"For privacy the CV must live under {private_dir}; copy it there first."
            )
        return str(candidate)
    tailored = (application or {}).get("tailored_cv") or {}
    for key in ("pdf_path", "docx_path"):
        relative = tailored.get(key)
        if relative:
            path = (private_dir / relative).resolve()
            if path.is_file() and path.is_relative_to(private_dir):
                return str(path)
    resumes = sorted((private_dir / "resumes").glob("*.pdf"))
    if resumes:
        print(
            "note: tailored CV not found on the host (it lives in the Docker volume); "
            f"falling back to the original resume {resumes[0].name}",
            file=sys.stderr,
        )
        return str(resumes[0])
    return ""


class RemotePermissionGuard:
    """Asks the local API (which owns the approvals database) for every decision.

    Any error or missing API answer is treated as a denial, so the host CLI can never
    submit on its own authority.
    """

    def __init__(self, api: str, application_id: int | None):
        self.api = api
        self.application_id = application_id

    def check(self, action, **_kwargs) -> PermissionDecision:
        action = OutboundAction(action)
        try:
            response = httpx.post(
                f"{self.api}/api/v1/permissions/check",
                json={"action": action.value, "application_id": self.application_id},
                timeout=15,
            )
            response.raise_for_status()
            payload = response.json()
            return PermissionDecision(action, bool(payload.get("allowed")), list(payload.get("reasons") or []))
        except (httpx.HTTPError, ValueError) as exc:
            return PermissionDecision(action, False, [f"Permission check unavailable: {type(exc).__name__}"])

    def require(self, action, **kwargs) -> PermissionDecision:
        decision = self.check(action, **kwargs)
        if not decision.allowed:
            raise PermissionDenied(decision)
        return decision


def _host_guard(api: str, submit: bool, application_id: int | None = None):
    if submit:
        safety = _api_get(api, "/api/v1/safety")
        if safety is None:
            raise SystemExit("Refusing to submit: the local API safety status is unavailable.")
        if safety.get("emergency_stop"):
            raise SystemExit("Refusing to submit: the emergency stop is active.")
        return RemotePermissionGuard(api, application_id)
    return PermissionGuard(get_settings(), None)


def _flatten_answers(answers: dict) -> dict[str, str]:
    """API answers look like {"email": {"value": ..., "source": ...}}; keep verified values only."""
    flat: dict[str, str] = {}
    for key, value in (answers or {}).items():
        if isinstance(value, dict):
            if value.get("value") and value.get("source") != "manual_required":
                flat[key.replace("_", " ")] = str(value["value"])
        elif value:
            flat[key] = str(value)
    return flat


def main() -> None:
    parser = argparse.ArgumentParser(description="Pre-fill an official employer form locally.")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--application-id", type=int, help="Prepared application packet ID.")
    target.add_argument("--url", help="Ad-hoc official form URL to inspect and pre-fill.")
    parser.add_argument("--kind", choices=("application", "contact_form"), default="application")
    parser.add_argument("--cv", help="CV file to upload (must be under the private data folder).")
    parser.add_argument("--api", default=DEFAULT_API, help="Local API base URL.")
    parser.add_argument("--headless", action="store_true", help="Run without a visible window.")
    parser.add_argument("--inspect-only", action="store_true", help="Only list fields; no filling.")
    parser.add_argument(
        "--submit",
        action="store_true",
        help="Attempt submission (still requires every permission gate to pass).",
    )
    args = parser.parse_args()

    settings = get_settings()
    api = args.api.rstrip("/")
    application = None
    if args.application_id is not None:
        application = _api_get(api, f"/api/v1/applications/{args.application_id}")
        if not application:
            raise SystemExit("Application packet not found through the local API.")
        url = str(application.get("application_url") or "")
        if not url:
            raise SystemExit("This packet has no verified official application URL.")
        if application.get("channel") in {"contact_form", "official_contact_form"}:
            args.kind = "contact_form"
    else:
        url = args.url

    assistant = FormAssistant(
        settings,
        _host_guard(api, args.submit, args.application_id),
        headless=True if args.headless else settings.form_assist_headless,
    )
    if args.inspect_only:
        inspection = asyncio.run(assistant.inspect(url))
        print(json.dumps(inspection.as_dict(), indent=2))
        return

    profile = _api_get(api, "/api/v1/profile") or {}
    candidate = dict(profile.get("payload") or {})
    candidate.setdefault("full_name", profile.get("full_name", ""))
    candidate.setdefault("email", profile.get("email", ""))
    candidate.setdefault("location", profile.get("location", ""))
    packet = {
        "cover_letter": (application or {}).get("cover_letter", ""),
        "answers": _flatten_answers((application or {}).get("answers") or {}),
        "cv_path": _resolve_cv(args, application),
    }
    entity_id = args.application_id if args.application_id is not None else "adhoc"
    result = asyncio.run(
        assistant.run(
            url,
            candidate,
            packet,
            kind=args.kind,
            entity_id=entity_id,
            content_hash=str((application or {}).get("content_sha256") or ""),
            evidence_dir=Path(settings.evidence_dir) / "forms",
            submit=args.submit,
        )
    )
    payload = result.as_dict()
    print(json.dumps(payload, indent=2))
    if args.application_id is not None:
        _post_result(api, args.application_id, payload)
    if result.manual_completion_url:
        print(f"\nFinish manually here: {result.manual_completion_url}")


if __name__ == "__main__":
    main()
