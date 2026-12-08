"""Tailor your CV for one job, on request. Runs on the Mac (not in Docker) and sends nothing.

Examples (from the project root):

    # An official job posting (employer careers page or its ATS: Greenhouse, Lever, Ashby ...).
    .venv/bin/python scripts/tailor_cv.py --url https://boards.greenhouse.io/acme/jobs/4012345

    # Any other posting (LinkedIn and Indeed included): save the job description to a text file.
    .venv/bin/python scripts/tailor_cv.py --text-file ~/Desktop/job.txt --company "Acme" --title "ML Engineer"

The posting is fetched with one GET (plus robots.txt), only from public addresses and only where
robots.txt allows it; LinkedIn and Indeed pages are never fetched. The CV is matched to the job,
then reordered and selected from your own CV only; the truth check must pass or nothing is
written. The PDF and DOCX go to TAILORED_CV_EXPORT_DIR (default ~/Documents/Job Hunter/Tailored
CVs) as "<Company> - <Role> - <YYYY-MM-DD>"; a private copy stays under data/private/tailored_cvs.
Your resume file is only read, never changed.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

import httpx

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from job_hunter.config import get_settings  # noqa: E402
from job_hunter.tailor_request import (  # noqa: E402
    BLOCKED_SITE_MESSAGE,
    PostingUnavailable,
    default_resume,
    fetch_posting,
    format_report,
    is_blocked_job_site,
    posting_from_text,
    profile_from_resume,
    read_text_file,
    tailor_for_posting,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Tailor your CV for one job (reorders and selects your own CV content only)."
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--url", help="Official public job posting URL (not LinkedIn or Indeed).")
    source.add_argument("--text-file", type=Path, help="A text file containing the job description.")
    parser.add_argument("--company", default="", help="Company name (used in the file name).")
    parser.add_argument("--title", default="", help="Job title (used for matching and the file name).")
    parser.add_argument("--resume", type=Path, help="Resume to tailor (default: your imported 2026 resume).")
    parser.add_argument("--export-dir", help="Folder for the visible copy (overrides TAILORED_CV_EXPORT_DIR).")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = get_settings()
    if args.export_dir:
        settings = settings.model_copy(update={"tailored_cv_export_dir": args.export_dir})

    try:
        if args.url:
            if is_blocked_job_site(args.url):
                print(BLOCKED_SITE_MESSAGE, file=sys.stderr)
                return 2
            posting = asyncio.run(fetch_posting(args.url, timeout=settings.source_timeout_seconds))
            if args.title:
                posting.title = args.title
            if args.company:
                posting.company = args.company
        else:
            posting = posting_from_text(read_text_file(args.text_file.expanduser()),
                                        title=args.title, company=args.company)
    except PostingUnavailable as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except httpx.HTTPError as exc:
        print(f"Could not fetch the posting ({type(exc).__name__}). Save its text to a file and use "
              "--text-file.", file=sys.stderr)
        return 2
    if not posting.description.strip():
        print("The job description is empty.", file=sys.stderr)
        return 2

    try:
        resume = args.resume.expanduser() if args.resume else default_resume(settings)
        profile = profile_from_resume(resume, settings.private_data_dir)
    except (FileNotFoundError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2

    report = tailor_for_posting(posting, profile, settings)
    print(format_report(report))
    if not args.title and not args.url:
        print("Tip: pass --title and --company for better matching and file names.")
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
