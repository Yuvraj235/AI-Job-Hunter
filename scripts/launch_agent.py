"""Manage macOS LaunchAgents for the local job hunter.

* ``install`` / ``uninstall``: open OrbStack at login (containers restart themselves).
* ``install-scheduler`` / ``uninstall-scheduler``: weekday 08:00 recovery run. launchd runs
  ``/usr/bin/curl`` against the local API's idempotent ``/api/v1/scan/scheduled`` endpoint,
  so it never executes files inside ~/Documents (macOS privacy controls block that) and it
  skips automatically when n8n already ran a scan. launchd also fires a missed calendar
  job once the Mac wakes, which n8n's cron does not.
* ``status``: show what is installed and loaded.

The API requires a credential. ``install-scheduler`` takes a service token with the
``pipeline`` scope (``--token-file`` or ``JOB_HUNTER_API_TOKEN``) and writes it, as a curl header
file readable by you only, to ``~/Library/Application Support/YuvrajAIJobHunter``; the plist only
names that file, so the token never appears in the plist, the process list or the logs.
"""

from __future__ import annotations

import argparse
import os
import plistlib
import stat
import subprocess
from pathlib import Path

LABEL = "com.yuvraj.ai-job-hunter"
SCHEDULER_LABEL = "com.yuvraj.ai-job-hunter.discovery"
AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
PLIST_PATH = AGENTS_DIR / f"{LABEL}.plist"
SCHEDULER_PLIST_PATH = AGENTS_DIR / f"{SCHEDULER_LABEL}.plist"
LOG_DIR = Path.home() / "Library" / "Logs" / "YuvrajAIJobHunter"
API = os.getenv("JOB_HUNTER_API_URL", "http://127.0.0.1:8000").rstrip("/")
SUPPORT_DIR = Path.home() / "Library" / "Application Support" / "YuvrajAIJobHunter"
AUTH_HEADER_PATH = SUPPORT_DIR / "scheduler-auth.header"
TOKEN_ENV = "JOB_HUNTER_API_TOKEN"


def launchctl(*arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["launchctl", *arguments], check=check, capture_output=True, text=True)


def _require_macos() -> None:
    if os.name != "posix" or not Path("/System/Library/LaunchDaemons").exists():
        raise SystemExit("This installer supports macOS LaunchAgents only.")


def _load(label: str, path: Path) -> None:
    domain = f"gui/{os.getuid()}"
    launchctl("bootout", f"{domain}/{label}", check=False)
    launchctl("bootstrap", domain, str(path))
    launchctl("enable", f"{domain}/{label}")


def install() -> None:
    _require_macos()
    orbstack_app = Path("/Applications/OrbStack.app")
    if not orbstack_app.exists():
        raise SystemExit("OrbStack was not found at /Applications/OrbStack.app.")
    LOG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    plist = {
        "Label": LABEL,
        # OrbStack restores containers with restart: unless-stopped. Keeping this
        # LaunchAgent outside Documents avoids macOS TCC blocking launchd access.
        "ProgramArguments": ["/usr/bin/open", "-a", str(orbstack_app)],
        "WorkingDirectory": str(Path.home()),
        "RunAtLoad": True,
        "KeepAlive": False,
        "EnvironmentVariables": {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
            "LOCAL_UID": str(os.getuid()),
            "LOCAL_GID": str(os.getgid()),
        },
        "StandardOutPath": str(LOG_DIR / "launchagent.log"),
        "StandardErrorPath": str(LOG_DIR / "launchagent-error.log"),
    }
    PLIST_PATH.write_bytes(plistlib.dumps(plist, fmt=plistlib.FMT_XML, sort_keys=True))
    PLIST_PATH.chmod(0o600)
    _load(LABEL, PLIST_PATH)
    print(f"Installed and started {LABEL} at login: {PLIST_PATH}")


def read_token(token_file: str | None, environ: dict[str, str] | None = None) -> str:
    environ = os.environ if environ is None else environ
    if token_file:
        path = Path(token_file).expanduser()
        if stat.S_IMODE(path.stat().st_mode) & 0o077:
            raise SystemExit("The token file must be readable by you only: chmod 600 it.")
        token = path.read_text(encoding="utf-8").strip()
    else:
        token = str(environ.get(TOKEN_ENV) or "").strip()
    if not token.startswith("jht_") or any(ch.isspace() for ch in token):
        raise SystemExit(
            "Give a service token with the 'pipeline' scope (--token-file or JOB_HUNTER_API_TOKEN). Create one with "
            "`python -m job_hunter.auth create-token --name launchd-recovery --scopes pipeline`."
        )
    return token


def write_auth_header(token: str, path: Path = AUTH_HEADER_PATH) -> Path:
    """Write the curl header file with mode 0600 (directory 0700); the token is never printed."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(f"Authorization: Bearer {token}\n")
    path.chmod(0o600)
    return path


def scheduler_plist(hour: int = 8, minute: int = 30, header_path: Path = AUTH_HEADER_PATH) -> dict:
    return {
        "Label": SCHEDULER_LABEL,
        "ProgramArguments": [
            "/usr/bin/curl",
            "--silent",
            "--show-error",
            "--fail",
            "--max-time",
            "1800",
            "-H",
            f"@{header_path}",
            "-X",
            "POST",
            f"{API}/api/v1/scan/scheduled?min_interval_hours=6",
        ],
        "WorkingDirectory": str(Path.home()),
        # Monday (1) to Friday (5) in the Mac's local time zone.
        "StartCalendarInterval": [
            {"Weekday": day, "Hour": hour, "Minute": minute} for day in range(1, 6)
        ],
        "RunAtLoad": False,
        "StandardOutPath": str(LOG_DIR / "discovery.log"),
        "StandardErrorPath": str(LOG_DIR / "discovery-error.log"),
    }


def install_scheduler(hour: int, minute: int, token_file: str | None = None) -> None:
    _require_macos()
    write_auth_header(read_token(token_file))
    LOG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    SCHEDULER_PLIST_PATH.write_bytes(
        plistlib.dumps(scheduler_plist(hour, minute), fmt=plistlib.FMT_XML, sort_keys=True)
    )
    SCHEDULER_PLIST_PATH.chmod(0o600)
    _load(SCHEDULER_LABEL, SCHEDULER_PLIST_PATH)
    tz = subprocess.run(["date", "+%Z"], capture_output=True, text=True).stdout.strip()
    print(
        f"Installed {SCHEDULER_LABEL}: weekdays {hour:02d}:{minute:02d} local time ({tz}). "
        f"Logs: {LOG_DIR}. It skips if a scan completed in the last 6 hours."
    )


def uninstall() -> None:
    launchctl("bootout", f"gui/{os.getuid()}/{LABEL}", check=False)
    PLIST_PATH.unlink(missing_ok=True)
    print(f"Removed {LABEL}. Existing containers keep running until stopped with scripts/stop.sh.")


def uninstall_scheduler() -> None:
    launchctl("bootout", f"gui/{os.getuid()}/{SCHEDULER_LABEL}", check=False)
    SCHEDULER_PLIST_PATH.unlink(missing_ok=True)
    AUTH_HEADER_PATH.unlink(missing_ok=True)
    print(f"Removed {SCHEDULER_LABEL} and its stored credential. Revoke the token with "
          "`python -m job_hunter.auth revoke-token <id>`.")


def status() -> None:
    for label, path in ((LABEL, PLIST_PATH), (SCHEDULER_LABEL, SCHEDULER_PLIST_PATH)):
        loaded = launchctl("print", f"gui/{os.getuid()}/{label}", check=False).returncode == 0
        print(f"{label}: plist {'present' if path.exists() else 'absent'}, {'loaded' if loaded else 'not loaded'}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Manage the local job hunter LaunchAgents.")
    parser.add_argument(
        "action",
        choices=("install", "uninstall", "install-scheduler", "uninstall-scheduler", "status"),
    )
    parser.add_argument("--hour", type=int, default=8)
    parser.add_argument("--minute", type=int, default=30)
    parser.add_argument("--token-file", help="Service token with the 'pipeline' scope (chmod 600); else $JOB_HUNTER_API_TOKEN.")
    args = parser.parse_args()
    if args.action == "install":
        install()
    elif args.action == "uninstall":
        uninstall()
    elif args.action == "install-scheduler":
        install_scheduler(args.hour, args.minute, args.token_file)
    elif args.action == "uninstall-scheduler":
        uninstall_scheduler()
    else:
        status()


if __name__ == "__main__":
    main()
