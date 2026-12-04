"""Host-side employer-form assistant.

Examples (run from the project root on the Mac, not inside Docker):

    .venv/bin/python scripts/form_assist.py --application-id 12
    .venv/bin/python scripts/form_assist.py --application-id 12 --cv data/private/tailored_cvs/job_12/cv.pdf
    .venv/bin/python scripts/form_assist.py --url https://careers.example.com/contact --kind contact_form

The API requires a credential. Create a scoped service token once on the host (it is printed
once) and keep it in an owner-only file or the environment, never in the repository:

    .venv/bin/python -m job_hunter.auth create-token --name form-assistant --scopes read_private,form_assist
    # store it in data/private/form_assist.token (chmod 600) and pass --token-file, or export
    # JOB_HUNTER_API_TOKEN for this shell only.

The browser opens headed by default so you can watch, review and finish the form yourself.
Nothing is submitted unless --submit is given AND the central permission guard allows it
(emergency stop off, DRY_RUN=false, the per-action switch on, a current human approval for
this exact content, daily cap not reached). With the safe defaults it will always refuse.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import stat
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
)

DEFAULT_API = "http://127.0.0.1:8000"
TOKEN_ENV = "JOB_HUNTER_API_TOKEN"
_TOKEN = {"value": ""}


def load_api_token(token_file: str | None, environ: dict[str, str] | None = None) -> str:
    """The service token from ``--token-file`` (must be readable by the owner only) or the
    ``JOB_HUNTER_API_TOKEN`` environment variable. Never printed or logged."""
    environ = os.environ if environ is None else environ
    if token_file:
        path = Path(token_file).expanduser()
        try:
            mode = path.stat().st_mode
        except OSError as exc:
            raise SystemExit(f"Cannot read the token file ({type(exc).__name__}).") from exc
        if stat.S_IMODE(mode) & 0o077:
            raise SystemExit("The token file must be readable by you only: chmod 600 it.")
        token = path.read_text(encoding="utf-8").strip()
    else:
        token = str(environ.get(TOKEN_ENV) or "").strip()
    if not token:
        raise SystemExit(
            "No API credential. Create one with `python -m job_hunter.auth create-token --name form-assistant "
            f"--scopes read_private,form_assist`, then pass --token-file or set {TOKEN_ENV}."
        )
    return token


def _headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {_TOKEN['value']}"} if _TOKEN["value"] else {}


def _refuse_auth(response: httpx.Response) -> None:
    if response.status_code == 401:
        raise SystemExit("The API rejected the credential (missing, expired or revoked token).")
    if response.status_code == 403:
        raise SystemExit("The API credential lacks a needed scope (read_private, form_assist).")


def _api_get(api: str, path: str) -> dict | None:
    try:
        response = httpx.get(f"{api}{path}", headers=_headers(), timeout=20)
    except httpx.HTTPError as exc:
        print(f"warning: local API unavailable for {path} ({type(exc).__name__})", file=sys.stderr)
        return None
    _refuse_auth(response)
    if response.status_code == 404:
        print(f"warning: {path} returned 404", file=sys.stderr)
        return None
    response.raise_for_status()
    return response.json()


def _post_result(api: str, application_id: int, payload: dict) -> None:
    try:
        response = httpx.post(
            f"{api}/api/v1/applications/{application_id}/form-result", json=payload, headers=_headers(), timeout=20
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
    tailored = (application or {}).get("tailored_cv") or {}
    expected_sha256 = str(tailored.get("attachment_sha256") or "").casefold()

    def approved_path(candidate: Path) -> str:
        if not candidate.is_file():
            raise SystemExit(f"CV file not found: {candidate}")
        if not candidate.is_relative_to(private_dir):
            raise SystemExit(
                f"For privacy the CV must live under {private_dir}; copy it there first."
            )
        if application is not None:
            actual = hashlib.sha256(candidate.read_bytes()).hexdigest()
            if not expected_sha256 or actual != expected_sha256:
                raise SystemExit(
                    "The selected CV does not match the exact tailored attachment in the approved packet."
                )
        return str(candidate)

    if args.cv:
        candidate = Path(args.cv).expanduser().resolve()
        return approved_path(candidate)

    if application is None:
        return ""
    if not tailored:
        return ""
    attachment_format = str(tailored.get("attachment_format") or "pdf").casefold()
    path_keys = {
        "pdf": ("pdf_path", "docx_path"),
        "docx": ("docx_path", "pdf_path"),
    }.get(attachment_format, ("pdf_path", "docx_path"))
    for key in path_keys:
        relative = tailored.get(key)
        if relative:
            path = (private_dir / relative).resolve()
            if path.is_file() and path.is_relative_to(private_dir):
                return approved_path(path)
    raise SystemExit(
        "The approved tailored CV is unavailable in host private storage; refusing to substitute another file."
    )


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
                headers=_headers(),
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


def _host_guard(api: str, application_id: int | None = None):
    return RemotePermissionGuard(api, application_id)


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
    parser.add_argument("--token-file", help=f"File holding the API service token (chmod 600); else ${TOKEN_ENV}.")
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
    _TOKEN["value"] = load_api_token(args.token_file)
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
        _host_guard(api, args.application_id),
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
        "candidate_snapshot": ((application or {}).get("result") or {}).get("candidate_snapshot") or {},
        "freeze_candidate": application is not None,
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
