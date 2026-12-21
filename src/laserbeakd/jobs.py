"""Per-job folder layout: YYYYMMDD-HHMMSS-<slug> with input, gcode, preview, result, evidence."""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from laserbeakd.paths import Roots

JOB_ID_RE = re.compile(r"^(\d{8}-\d{6})-([a-z0-9][a-z0-9-]*)$")
_SLUG_BAD = re.compile(r"[^a-z0-9]+")


def slugify(text: str, max_len: int = 32) -> str:
    slug = _SLUG_BAD.sub("-", (text or "").lower()).strip("-")
    return slug[:max_len].strip("-") or "job"


def make_job_id(slug: str = "job", now: datetime | None = None) -> str:
    now = now or datetime.now()
    return f"{now:%Y%m%d-%H%M%S}-{slugify(slug)}"


def parse_job_time(job_id: str) -> datetime | None:
    m = JOB_ID_RE.match(job_id)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y%m%d-%H%M%S")
    except ValueError:
        return None


@dataclass
class JobFolder:
    job_id: str
    path: Path

    @property
    def input_file(self) -> Path | None:
        hits = sorted(self.path.glob("input.*"))
        return hits[0] if hits else None

    @property
    def gcode_path(self) -> Path:
        return self.path / "job.gcode"

    @property
    def preview_path(self) -> Path:
        return self.path / "preview.png"

    @property
    def result_path(self) -> Path:
        return self.path / "result.json"

    @property
    def evidence_path(self) -> Path:
        return self.path / "evidence.log"

    def write_result(self, result: dict) -> Path:
        self.result_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        return self.result_path

    def read_result(self) -> dict | None:
        if not self.result_path.is_file():
            return None
        return json.loads(self.result_path.read_text(encoding="utf-8"))

    def append_evidence(self, line: str) -> None:
        with self.evidence_path.open("a", encoding="utf-8") as f:
            f.write(line.rstrip("\n") + "\n")


def create_job(
    roots: Roots,
    *,
    slug: str = "job",
    now: datetime | None = None,
    input_name: str | Path | None = None,
    input_bytes: bytes | None = None,
) -> JobFolder:
    """Create jobs/<job_id>/ with input.<ext> moved/copied from input_name or written from bytes."""
    roots.jobs_dir.mkdir(parents=True, exist_ok=True)
    base = make_job_id(slug, now)
    job_id = base
    n = 2
    while (roots.jobs_dir / job_id).exists():
        job_id = f"{base}-{n}"
        n += 1
    path = roots.jobs_dir / job_id
    path.mkdir(parents=True)
    if input_bytes is not None:
        ext = Path(input_name).suffix.lstrip(".") if input_name else "bin"
        (path / f"input.{ext or 'bin'}").write_bytes(input_bytes)
    elif input_name is not None:
        src = Path(input_name)
        ext = src.suffix.lstrip(".") or "bin"
        dest = path / f"input.{ext}"
        if src.exists():
            shutil.move(str(src), dest)
        else:
            raise FileNotFoundError(src)
    return JobFolder(job_id=job_id, path=path)


def validate_job_id(job_id: str) -> str:
    """Reject anything that is not a well-formed job id (no separators, no '..', no absolutes)."""
    if not isinstance(job_id, str) or not JOB_ID_RE.match(job_id):
        raise KeyError(f"invalid job id: {job_id!r}")
    return job_id


def open_job(roots: Roots, job_id: str) -> JobFolder:
    validate_job_id(job_id)
    path = roots.jobs_dir / job_id
    try:
        resolved = path.resolve()
        root = roots.jobs_dir.resolve()
    except OSError as e:
        raise KeyError(f"invalid job id: {job_id!r}") from e
    if resolved.parent != root:
        raise KeyError(f"invalid job id (escapes jobs dir): {job_id!r}")
    if not path.is_dir():
        raise KeyError(f"unknown job: {job_id}")
    return JobFolder(job_id=job_id, path=path)


def list_jobs(roots: Roots) -> list[JobFolder]:
    if not roots.jobs_dir.is_dir():
        return []
    dirs = [p for p in roots.jobs_dir.iterdir() if p.is_dir()]
    dirs.sort(key=lambda p: p.name, reverse=True)
    return [JobFolder(job_id=p.name, path=p) for p in dirs]


def purge_jobs(roots: Roots, older_than_days: float, now: datetime | None = None) -> list[str]:
    """Delete jobs older than N days. Age from the job_id timestamp, falling back to mtime."""
    now = now or datetime.now()
    cutoff = now - timedelta(days=older_than_days)
    removed: list[str] = []
    for job in list_jobs(roots):
        ts = parse_job_time(job.job_id) or datetime.fromtimestamp(job.path.stat().st_mtime)
        if ts < cutoff:
            shutil.rmtree(job.path, ignore_errors=True)
            removed.append(job.job_id)
    return removed


def prune_incoming(roots: Roots, max_age_hours: float = 24, now: datetime | None = None) -> list[str]:
    """Remove staged uploads older than max_age_hours."""
    if not roots.incoming_dir.is_dir():
        return []
    now = now or datetime.now()
    cutoff = now - timedelta(hours=max_age_hours)
    removed: list[str] = []
    for f in roots.incoming_dir.iterdir():
        if not f.is_file():
            continue
        if datetime.fromtimestamp(f.stat().st_mtime) < cutoff:
            f.unlink(missing_ok=True)
            removed.append(f.name)
    return removed


def clear_tmp(roots: Roots) -> list[str]:
    """Clear tmp/ contents (called on daemon start and after each job)."""
    if not roots.tmp_dir.is_dir():
        return []
    removed = []
    for entry in roots.tmp_dir.iterdir():
        if entry.is_dir():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            entry.unlink(missing_ok=True)
        removed.append(entry.name)
    return removed


LOG_ROTATION = {"max_bytes": 5 * 1024 * 1024, "keep_days": 7, "backups": 3}


def rotate_logs(
    roots: Roots,
    max_bytes: int = LOG_ROTATION["max_bytes"],
    keep_days: float = LOG_ROTATION["keep_days"],
    backups: int = LOG_ROTATION["backups"],
    now: datetime | None = None,
) -> list[str]:
    """Rotate logs/daemon.log by size or age; prune rotated files older than keep_days."""
    now = now or datetime.now()
    log_dir = roots.logs_dir
    if not log_dir.is_dir():
        return []
    rotated: list[str] = []
    log = log_dir / "daemon.log"
    if log.is_file():
        st = log.stat()
        too_big = st.st_size >= max_bytes
        too_old = datetime.fromtimestamp(st.st_mtime) < now - timedelta(days=keep_days)
        if too_big or too_old:
            for i in range(backups, 0, -1):
                src = log_dir / f"daemon.log.{i}"
                if src.is_file():
                    if i == backups:
                        src.unlink()
                    else:
                        src.rename(log_dir / f"daemon.log.{i + 1}")
            log.rename(log_dir / "daemon.log.1")
            rotated.append(log.name)
    for f in log_dir.glob("daemon.log.*"):
        if datetime.fromtimestamp(f.stat().st_mtime) < now - timedelta(days=keep_days):
            f.unlink(missing_ok=True)
    return rotated
