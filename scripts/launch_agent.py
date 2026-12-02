from __future__ import annotations

import argparse
import os
import plistlib
import subprocess
from pathlib import Path

LABEL = "com.yuvraj.ai-job-hunter"
PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def launchctl(*arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["launchctl", *arguments],
        check=check,
        capture_output=True,
        text=True,
    )


def install() -> None:
    if os.name != "posix" or not Path("/System/Library/LaunchDaemons").exists():
        raise SystemExit("This installer supports macOS LaunchAgents only.")
    orbstack_app = Path("/Applications/OrbStack.app")
    if not orbstack_app.exists():
        raise SystemExit("OrbStack was not found at /Applications/OrbStack.app.")
    log_dir = Path.home() / "Library" / "Logs" / "YuvrajAIJobHunter"
    log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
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
        "StandardOutPath": str(log_dir / "launchagent.log"),
        "StandardErrorPath": str(log_dir / "launchagent-error.log"),
    }
    PLIST_PATH.write_bytes(plistlib.dumps(plist, fmt=plistlib.FMT_XML, sort_keys=True))
    PLIST_PATH.chmod(0o600)
    domain = f"gui/{os.getuid()}"
    launchctl("bootout", f"{domain}/{LABEL}", check=False)
    launchctl("bootstrap", domain, str(PLIST_PATH))
    launchctl("enable", f"{domain}/{LABEL}")
    print(f"Installed and started {LABEL} at login: {PLIST_PATH}")


def uninstall() -> None:
    domain = f"gui/{os.getuid()}"
    launchctl("bootout", f"{domain}/{LABEL}", check=False)
    PLIST_PATH.unlink(missing_ok=True)
    print(f"Removed {LABEL}. Existing containers keep running until stopped with scripts/stop.sh.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Manage the local job hunter LaunchAgent.")
    parser.add_argument("action", choices=("install", "uninstall"))
    args = parser.parse_args()
    install() if args.action == "install" else uninstall()


if __name__ == "__main__":
    main()
