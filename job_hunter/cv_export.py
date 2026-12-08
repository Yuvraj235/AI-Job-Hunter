"""Visible copies of tailored CVs for the owner (local file copies only; nothing is sent).

The private copies under ``data/private/tailored_cvs/`` stay the system of record. Once a
tailored CV has passed ``cv_tailor.verify_tailored_cv`` and been written there, this module
copies its PDF and DOCX to a folder the owner can open in Finder
(``TAILORED_CV_EXPORT_DIR``, default ``~/Documents/Job Hunter/Tailored CVs``), named
``<Company> - <Role> - <YYYY-MM-DD>.pdf``.

* Names are sanitized: company and role come from job postings, which are untrusted.
* A file is never overwritten. A different version that would take an existing name gets a
  short content-hash suffix, and files are created with ``O_EXCL``.
* Folders this module creates are 0700 and files 0600.
* A hidden index (``.job-hunter-index.json``) records which CV version each file holds, so the
  same version is never copied twice and a copy the owner deleted is not brought back.
* Inside Docker only a mounted folder is used: ``docker-compose.yml`` mounts
  ``~/Documents/Job Hunter/Tailored CVs`` at ``/visible-cvs``. Without that mount nothing is
  created in the container, and ``scripts/export_tailored_cvs.py --from-docker`` copies the
  CVs out on the host instead. (A launchd job cannot write into ~/Documents: macOS privacy
  controls block background jobs there.)
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from job_hunter.config import PROJECT_ROOT

logger = logging.getLogger("job_hunter.cv_export")

INDEX_NAME = ".job-hunter-index.json"
MANIFEST_SCHEMA = 1
EXPORT_EXTENSIONS = ("pdf", "docx")
DISABLED_VALUES = frozenset({"", "off", "none", "false", "0", "disabled"})
DOCKER_HINT = (
    "The app is running in Docker without the CV folder mounted, so it cannot see {path}. "
    "Redeploy the api container (docker-compose.yml mounts the folder at /visible-cvs), or run "
    "`.venv/bin/python scripts/export_tailored_cvs.py --from-docker` on the Mac."
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_UNSAFE_CHARS = re.compile(r"[^\w &+,.'()#-]")
_LEGACY_STEM_RE = re.compile(r"^cv_job(?P<job>\d+)_(?P<hash>[0-9a-f]{6,64})$")
COMPANY_MAX_BYTES = 60
ROLE_MAX_BYTES = 90


class ExportError(RuntimeError):
    """The visible copy could not be made (the private copy is unaffected)."""


@dataclass
class ExportResult:
    status: str  # exported | already_exported | skipped | failed
    paths: dict[str, str] = field(default_factory=dict)
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"status": self.status, "paths": dict(self.paths), "reason": self.reason}


# ------------------------------------------------------------------------- names
def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def sanitize_filename_part(value: Any, *, fallback: str, max_bytes: int = 80) -> str:
    """One safe file-name component from untrusted text (company or job title).

    Path separators, control characters and other punctuation become spaces; leading dots
    (hidden files) and dashes (option-like names) are removed; ``..`` cannot survive; the
    result is bounded in UTF-8 bytes. Letters in any script are kept.
    """
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = "".join(char if char.isprintable() else " " for char in text)
    text = _UNSAFE_CHARS.sub(" ", text)
    text = re.sub(r"\.{2,}", ".", text)
    text = re.sub(r"\s+", " ", text)
    text = text.strip(" .-_'")
    text = _truncate_utf8(text, max_bytes).strip(" .-_'")
    return text or fallback


def export_basename(company: Any, role: Any, day: date) -> str:
    """``<Company> - <Role> - <YYYY-MM-DD>`` (no extension)."""
    company_part = sanitize_filename_part(company, fallback="Unknown Company", max_bytes=COMPANY_MAX_BYTES)
    role_part = sanitize_filename_part(role, fallback="Role", max_bytes=ROLE_MAX_BYTES)
    return f"{company_part} - {role_part} - {day.isoformat()}"


def local_today(timezone: str = "Asia/Kolkata") -> date:
    try:
        return datetime.now(ZoneInfo(timezone)).date()
    except (KeyError, ValueError):
        return datetime.now(UTC).date()


# ------------------------------------------------------------------- the folder
def in_container() -> bool:
    """True inside Docker/Podman, where the owner's Mac folders are not visible."""
    return Path("/.dockerenv").exists() or bool(os.environ.get("container"))


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def resolve_export_dir(
    raw: str | Path | None,
    *,
    private_data_dir: Path | None = None,
    container: bool | None = None,
) -> tuple[Path | None, str]:
    """The folder for visible copies, or ``(None, reason)`` when none can be used.

    * empty / ``off`` disables visible copies;
    * inside a container the folder is used only if it already exists (i.e. was mounted);
      nothing is created in the container's own filesystem, where the owner would never see it;
    * a folder inside the repository but outside the ignored private folder is refused, so a
      CV can never end up in a commit.
    """
    text = str(raw or "").strip()
    if text.casefold() in DISABLED_VALUES:
        return None, "Visible CV copies are turned off (TAILORED_CV_EXPORT_DIR)."
    try:
        path = Path(text).expanduser()
    except RuntimeError:  # no home folder (e.g. a container user without one)
        return None, f"Cannot resolve {text}: this user has no home folder."
    if not path.is_absolute():
        path = Path.cwd() / path
    if _inside(path, PROJECT_ROOT) and not (private_data_dir and _inside(path, private_data_dir)):
        return None, f"{path} is inside the code repository; choose a folder outside it (or under data/private)."
    if (in_container() if container is None else container) and not path.is_dir():
        return None, DOCKER_HINT.format(path=path)
    return path, ""


def ensure_private_dir(path: Path) -> None:
    """Create ``path`` and any missing parents with mode 0700 (existing folders are left as they are)."""
    missing: list[Path] = []
    current = path
    while not current.exists() and not current.is_symlink():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    for directory in reversed(missing):
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            pass
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
    if not path.is_dir():
        raise ExportError(f"{path} is not a folder.")


@contextmanager
def _folder_lock(path: Path) -> Iterator[None]:
    """Serialize index updates between the scan and the host export script."""
    fd = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read_index(folder: Path) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads((folder / INDEX_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict):
        return {}
    return {str(name): dict(entry) for name, entry in files.items() if isinstance(entry, dict)}


def _write_index(folder: Path, files: dict[str, dict[str, Any]]) -> None:
    target = folder / INDEX_NAME
    temporary = folder / f"{INDEX_NAME}.{os.getpid()}.tmp"
    payload = json.dumps({"schema": 1, "files": files}, indent=2, sort_keys=True).encode("utf-8")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)
    os.replace(temporary, target)


def _copy_exclusive(source: Path, target: Path) -> None:
    """Copy bytes to a new file; fails (never overwrites) if anything already has that name."""
    data = source.read_bytes()
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
    except BaseException:
        os.close(fd)
        target.unlink(missing_ok=True)
        raise
    os.close(fd)
    os.chmod(target, 0o600)


def _choose_name(folder: Path, base: str, sha: str, extensions: list[str], index: dict[str, dict[str, Any]]) -> str:
    """The first name whose files are free or already hold this same version."""
    short = sha[:8]
    candidates = [base, f"{base} ({short})", *(f"{base} ({short}-{n})" for n in range(2, 100))]
    for name in candidates:
        taken = [ext for ext in extensions if os.path.lexists(folder / f"{name}.{ext}")]
        if all((index.get(f"{name}.{ext}") or {}).get("content_sha256") == sha for ext in taken):
            return name
    raise ExportError(f"No free file name for {base}.")


def export_tailored_cv(
    sources: dict[str, str | Path],
    *,
    company: Any,
    role: Any,
    day: date,
    content_sha256: str,
    export_dir: Path,
    job_id: int | str | None = None,
    force: bool = False,
) -> ExportResult:
    """Copy a truth-checked CV's PDF/DOCX (``{"pdf": path, "docx": path}``) to ``export_dir``.

    ``content_sha256`` is the tailored CV's rendered-content hash (its version). A version that
    was exported before is not copied again unless ``force`` (then only its missing files are
    re-created, under the same names).
    """
    sha = str(content_sha256 or "").casefold()
    if not _SHA256_RE.match(sha):
        return ExportResult("failed", reason="The tailored CV has no valid content hash; nothing was copied.")
    available = {
        ext: Path(sources[ext]) for ext in EXPORT_EXTENSIONS if sources.get(ext) and Path(sources[ext]).is_file()
    }
    if not available:
        return ExportResult("skipped", reason="No rendered PDF or DOCX to copy.")
    ensure_private_dir(export_dir)
    with _folder_lock(export_dir):
        index = _read_index(export_dir)
        earlier = sorted(name for name, entry in index.items() if entry.get("content_sha256") == sha)
        if earlier and not force:
            return ExportResult(
                "already_exported",
                {Path(name).suffix.lstrip("."): str(export_dir / name) for name in earlier},
                "This CV version was copied to the folder before.",
            )
        name = _choose_name(export_dir, export_basename(company, role, day), sha, list(available), index)
        written: dict[str, str] = {}
        created = False
        for ext, source in available.items():
            target = export_dir / f"{name}.{ext}"
            if not os.path.lexists(target):
                _copy_exclusive(source, target)
                created = True
            index[target.name] = {
                "content_sha256": sha,
                "job_id": job_id,
                "exported_at": datetime.now(UTC).isoformat(timespec="seconds"),
            }
            written[ext] = str(target)
        _write_index(export_dir, index)
    if not created:
        return ExportResult("already_exported", written, "This CV version is already in the folder.")
    return ExportResult("exported", written)


def export_for_owner(
    files: dict[str, str],
    *,
    company: Any,
    role: Any,
    content_sha256: str,
    export_setting: str | Path | None,
    private_data_dir: Path | None = None,
    job_id: int | str | None = None,
    day: date | None = None,
    timezone: str = "Asia/Kolkata",
    force: bool = False,
) -> ExportResult:
    """Resolve the folder and export; never raises (a failure leaves the private copy intact)."""
    try:
        folder, reason = resolve_export_dir(export_setting, private_data_dir=private_data_dir)
    except OSError as exc:
        return ExportResult("skipped", reason=f"The visible folder could not be checked: {exc}"[:500])
    if folder is None:
        return ExportResult("skipped", reason=reason)
    try:
        return export_tailored_cv(
            {"pdf": files.get("pdf_path", ""), "docx": files.get("docx_path", "")},
            company=company,
            role=role,
            day=day or local_today(timezone),
            content_sha256=content_sha256,
            export_dir=folder,
            job_id=job_id,
            force=force,
        )
    except (OSError, ExportError) as exc:
        logger.warning("Visible CV copy failed for job %s: %s", job_id, exc)
        return ExportResult("failed", reason=f"Could not copy to {folder}: {type(exc).__name__}: {exc}"[:500])


# ------------------------------------------------- private manifests (host export)
def write_private_manifest(directory: Path, stem: str, data: dict[str, Any]) -> Path:
    """Record company/role/date next to the private files so the host can name copies
    without the database. ``tailored_at`` of an earlier write of the same version is kept."""
    path = directory / f"{stem}.json"
    record = {"schema": MANIFEST_SCHEMA, **data}
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
        if previous.get("content_sha256") == record.get("content_sha256") and previous.get("tailored_at"):
            record["tailored_at"] = previous["tailored_at"]
    except (OSError, ValueError, AttributeError):
        pass
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = directory / f".{stem}.json.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps(record, indent=2, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(temporary, path)
    return path


@dataclass
class PrivateVersion:
    """One tailored CV version found under the private folder."""

    job_key: str
    content_sha256: str
    company: str
    role: str
    tailored_at: datetime
    files: dict[str, str]


def _parse_time(value: Any, fallback: float) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except ValueError:
        return datetime.fromtimestamp(fallback, UTC)


def private_versions(source_dir: Path) -> list[PrivateVersion]:
    """Every tailored CV version under ``source_dir`` (``job_<id>/`` and ``adhoc/`` folders).

    Versions with a manifest carry company and role. Older versions without one are named
    ``Job <id> - Tailored CV``; their content hash is the SHA-256 of the private Markdown copy,
    which is exactly the rendered content the truth check hashed.
    """
    found: list[PrivateVersion] = []
    if not source_dir.is_dir():
        return found
    for folder in sorted(path for path in source_dir.iterdir() if path.is_dir() and not path.is_symlink()):
        stems: dict[str, dict[str, Path]] = {}
        for path in folder.iterdir():
            if path.is_file() and not path.is_symlink() and not path.name.startswith("."):
                stems.setdefault(path.stem, {})[path.suffix.lstrip(".").casefold()] = path
        for stem, by_ext in sorted(stems.items()):
            files = {ext: str(by_ext[ext]) for ext in EXPORT_EXTENSIONS if ext in by_ext}
            if not files:
                continue
            mtime = max(by_ext[ext].stat().st_mtime for ext in files)
            manifest: dict[str, Any] = {}
            if "json" in by_ext:
                try:
                    loaded = json.loads(by_ext["json"].read_text(encoding="utf-8"))
                    manifest = loaded if isinstance(loaded, dict) else {}
                except (OSError, ValueError):
                    manifest = {}
            sha = str(manifest.get("content_sha256") or "").casefold()
            if not _SHA256_RE.match(sha) and "md" in by_ext:
                sha = hashlib.sha256(by_ext["md"].read_bytes()).hexdigest()
            if not _SHA256_RE.match(sha):
                continue  # cannot tell versions apart safely; skip rather than risk duplicates
            legacy = _LEGACY_STEM_RE.match(stem)
            job_id = str(manifest.get("job_id") or (legacy.group("job") if legacy else "") or "")
            found.append(
                PrivateVersion(
                    job_key=f"{folder.name}/{job_id or stem}",
                    content_sha256=sha,
                    company=str(manifest.get("company") or (f"Job {job_id}" if job_id else "Unknown Company")),
                    role=str(manifest.get("title") or "Tailored CV"),
                    tailored_at=_parse_time(manifest.get("tailored_at"), mtime),
                    files=files,
                )
            )
    return found


def newest_per_job(versions: list[PrivateVersion]) -> list[PrivateVersion]:
    latest: dict[str, PrivateVersion] = {}
    for version in versions:
        current = latest.get(version.job_key)
        if current is None or version.tailored_at > current.tailored_at:
            latest[version.job_key] = version
    return sorted(latest.values(), key=lambda item: item.tailored_at, reverse=True)
