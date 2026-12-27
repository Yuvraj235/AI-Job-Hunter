"""Interview preparation from the terminal (run on the Mac, from the project root).

    # Write the prep pack for job 42 and print it (also saved privately by the app):
    .venv/bin/python scripts/interview_prep.py --job-id 42

    # Same, and copy the Markdown to your visible folder (~/Documents/Job Hunter/Interview Prep):
    .venv/bin/python scripts/interview_prep.py --job-id 42 --export

    # Mock interview: questions one at a time, feedback after each answer. Type your answer and
    # finish it with an empty line; type "skip" to skip a question and "quit" to stop. The
    # transcript is saved under data/private/interview_prep/ (owner-only).
    .venv/bin/python scripts/interview_prep.py --job-id 42 --mock --stage technical

The app writes a pack automatically when you record an interview for a job, or when an employer
replies. The API needs a token with the read_private scope:

    .venv/bin/python -m job_hunter.auth create-token --name interview-prep --scopes read_private
    # store it in data/private/interview_prep.token (chmod 600) and pass --token-file, or export
    # JOB_HUNTER_API_TOKEN for this shell only. Use --no-auth only for an API that has no auth.

Nothing is sent anywhere: the script talks only to the local API.
"""

from __future__ import annotations

import argparse
import os
import re
import stat
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from job_hunter.interview_prep import answer_feedback  # noqa: E402

DEFAULT_API = "http://127.0.0.1:8000"
TOKEN_ENV = "JOB_HUNTER_API_TOKEN"
VISIBLE_DIR = Path("~/Documents/Job Hunter/Interview Prep")
PRIVATE_DIR = ROOT / "data" / "private" / "interview_prep"


def load_token(token_file: str | None, no_auth: bool) -> str:
    if no_auth:
        return ""
    if token_file:
        path = Path(token_file).expanduser()
        try:
            if stat.S_IMODE(path.stat().st_mode) & 0o077:
                raise SystemExit("The token file must be readable by you only: chmod 600 it.")
            token = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise SystemExit(f"Cannot read the token file ({type(exc).__name__}).") from exc
    else:
        token = str(os.environ.get(TOKEN_ENV) or "").strip()
    if not token:
        raise SystemExit(f"No API credential: pass --token-file, set {TOKEN_ENV}, or use --no-auth.")
    return token


def fetch_pack(api: str, job_id: int, stage: str, token: str, client: httpx.Client | None = None) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    owned = client is None
    client = client or httpx.Client(timeout=60)
    try:
        response = client.post(f"{api.rstrip('/')}/api/v1/jobs/{job_id}/interview-prep",
                               params={"stage": stage}, headers=headers)
    finally:
        if owned:
            client.close()
    if response.status_code != 200:
        raise SystemExit(f"The API refused ({response.status_code}): {response.text[:300]}")
    result = response.json()
    if result.get("status") != "written":
        raise SystemExit(f"No pack: {result.get('reason') or result.get('status')}")
    return result


def _safe_name(value: str) -> str:
    return re.sub(r"[^\w .,&()-]+", "", value).strip()[:80] or "Job"


def export_markdown(markdown: str, pack: dict[str, Any], folder: Path = VISIBLE_DIR) -> Path:
    folder = folder.expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    job = pack["job"]
    path = folder / f"{_safe_name(job['company'])} - {_safe_name(job['title'])} - interview prep.md"
    path.write_text(markdown, encoding="utf-8")
    return path


def _private_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)


def read_answer(prompt_input=input) -> str:
    lines: list[str] = []
    while True:
        line = prompt_input("")
        if not line.strip():
            return "\n".join(lines).strip()
        lines.append(line)
        if line.strip().casefold() in {"skip", "quit"} and len(lines) == 1:
            return line.strip().casefold()


def mock_interview(pack: dict[str, Any], stage: str, *, prompt_input=input, out=print,
                   private_dir: Path = PRIVATE_DIR) -> Path | None:
    order = {"screen": ("screen", "behavioural"), "technical": ("technical", "system_design", "behavioural"),
             "final": ("screen", "technical", "system_design", "behavioural")}[stage]
    questions = [q for wanted in order for q in pack["questions"] if q["stage"] == wanted]
    transcript = [f"# Mock interview: {pack['job']['title']} at {pack['job']['company']} ({stage})", ""]
    out(f"Mock interview, {len(questions)} questions. End each answer with an empty line; 'skip' or 'quit'.\n")
    for number, question in enumerate(questions, start=1):
        out(f"Q{number}. {question['question']}")
        answer = read_answer(prompt_input)
        if answer == "quit":
            break
        if answer == "skip" or not answer:
            continue
        feedback = answer_feedback(question, answer, pack)
        out("  " + "\n  ".join(feedback) + "\n")
        transcript += [f"## Q{number}. {question['question']}", "", answer, "", "Feedback:",
                       *[f"- {item}" for item in feedback], ""]
    if len(transcript) <= 2:
        return None
    job_id = pack["job"].get("id") or "adhoc"
    path = private_dir / f"job_{job_id}" / f"mock_{datetime.now().strftime('%Y%m%d-%H%M%S')}.md"
    _private_write(path, "\n".join(transcript))
    out(f"Transcript saved (owner-only): {path}")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--job-id", type=int, required=True)
    parser.add_argument("--stage", choices=["screen", "technical", "final"], default="screen")
    parser.add_argument("--mock", action="store_true", help="Run a mock interview in the terminal.")
    parser.add_argument("--export", action="store_true", help="Copy the pack to ~/Documents/Job Hunter/Interview Prep.")
    parser.add_argument("--api", default=DEFAULT_API)
    parser.add_argument("--token-file")
    parser.add_argument("--no-auth", action="store_true", help="For a local API without authentication.")
    args = parser.parse_args(argv)
    if args.no_auth and args.token_file:
        parser.error("--no-auth and --token-file cannot be combined.")
    result = fetch_pack(args.api, args.job_id, args.stage, load_token(args.token_file, args.no_auth))
    if args.export:
        print(f"Saved: {export_markdown(result['markdown'], result['pack'])}")
    if args.mock:
        mock_interview(result["pack"], args.stage)
    elif not args.export:
        print(result["markdown"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
