"""Copy tailored CVs to your visible folder. Runs on the Mac; sends nothing anywhere.

The live app runs in Docker. Its private folder is a Docker volume the Mac cannot open, and the
container cannot see ~/Documents, so CVs tailored during a scan stay inside Docker. This command
copies them out (a read-only ``docker compose cp``; Docker is not changed or restarted) and puts
the newest version for each job in TAILORED_CV_EXPORT_DIR (default ~/Documents/Job Hunter/
Tailored CVs) as "<Company> - <Role> - <YYYY-MM-DD>.pdf/.docx".

    .venv/bin/python scripts/export_tailored_cvs.py --from-docker     # the live app
    .venv/bin/python scripts/export_tailored_cvs.py                   # CVs tailored on the Mac

Run it as often as you like: a version already copied (even one you deleted since) is skipped,
and no file is ever overwritten; a different version with the same name gets a short hash
suffix. Use --again to re-create copies you deleted, --all-versions for every version.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from datetime import UTC, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from job_hunter.config import get_settings  # noqa: E402
from job_hunter.cv_export import (  # noqa: E402
    ensure_private_dir,
    export_tailored_cv,
    newest_per_job,
    private_versions,
    resolve_export_dir,
)

CONTAINER_TAILORED_DIR = "/app/data/private/tailored_cvs"
DOCKER_STAGING_NAME = "docker_tailored_cvs"


def copy_from_docker(staging: Path, service: str = "api") -> tuple[bool, str]:
    """``docker compose cp <service>:/app/data/private/tailored_cvs/. <staging>`` (read-only for
    the container). The staging folder is private (0700) under data/private."""
    ensure_private_dir(staging)
    command = ["docker", "compose", "cp", f"{service}:{CONTAINER_TAILORED_DIR}/.", str(staging)]
    try:
        result = subprocess.run(command, cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=300, check=False)
    except FileNotFoundError:
        return False, "The docker command was not found. Is Docker Desktop installed and running?"
    except subprocess.TimeoutExpired:
        return False, "docker compose cp did not finish within 5 minutes."
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()[-1:] or ["unknown error"]
        return False, f"docker compose cp failed: {detail[0][:300]} (no CVs tailored in Docker yet, or the stack is not running?)"
    return True, ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Copy tailored CVs to your visible folder.")
    parser.add_argument("--from-docker", action="store_true",
                        help="First copy the tailored CVs out of the running Docker app (docker compose cp).")
    parser.add_argument("--service", default="api", help="Compose service that holds the CVs (default: api).")
    parser.add_argument("--source-dir", type=Path, help="Private folder to read (default: data/private/tailored_cvs).")
    parser.add_argument("--export-dir", help="Visible folder (overrides TAILORED_CV_EXPORT_DIR).")
    parser.add_argument("--all-versions", action="store_true", help="Copy every version, not only the newest per job.")
    parser.add_argument("--again", action="store_true", help="Re-create copies that were exported before and deleted.")
    args = parser.parse_args(argv)

    settings = get_settings()
    folder, reason = resolve_export_dir(args.export_dir or settings.tailored_cv_export_dir,
                                        private_data_dir=settings.private_data_dir)
    if folder is None:
        print(reason, file=sys.stderr)
        return 2
    source = args.source_dir.expanduser() if args.source_dir else settings.tailored_cv_dir
    if args.from_docker:
        source = settings.private_data_dir / DOCKER_STAGING_NAME
        ok, problem = copy_from_docker(source, args.service)
        if not ok:
            print(problem, file=sys.stderr)
            return 1

    versions = private_versions(source)
    if not args.all_versions:
        versions = newest_per_job(versions)
    if not versions:
        print(f"No tailored CVs found in {source}.")
        return 0
    exported = skipped = failed = 0
    for version in sorted(versions, key=lambda item: item.tailored_at):
        try:
            result = export_tailored_cv(
                version.files,
                company=version.company,
                role=version.role,
                day=version.tailored_at.astimezone(_zone(settings.timezone)).date(),
                content_sha256=version.content_sha256,
                export_dir=folder,
                job_id=version.job_key,
                force=args.again,
            )
        except OSError as exc:
            failed += 1
            print(f"Could not copy {version.company} - {version.role}: {exc}", file=sys.stderr)
            continue
        if result.status == "exported":
            exported += 1
            for path in result.paths.values():
                print(f"Copied: {path}")
        else:
            skipped += 1
    print(f"{exported} new CV(s) copied to {folder}; {skipped} already there or copied before"
          + (f"; {failed} failed" if failed else "") + ".")
    return 1 if failed else 0


def _zone(name: str) -> tzinfo:
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError):
        return UTC


if __name__ == "__main__":
    raise SystemExit(main())
