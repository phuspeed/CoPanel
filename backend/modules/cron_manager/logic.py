"""
Cron Manager logic.

Persists CoPanel-managed jobs in SQLite under ``/opt/copanel/config`` and
syncs them to system crontab on Linux. This gives us a single source of truth
for settings while still executing through native cron.
"""
from __future__ import annotations

import logging
import os
import re
import shlex
import sqlite3
import shutil
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional

from core.cron_system import (
    crontab_lock,
    ensure_cron_service,
    get_cron_daemon_status,
    has_crontab as _has_crontab,
    read_crontab_bytes,
    split_crontab_lines,
    write_crontab_bytes,
)
from core.paths import config_dir

from . import runner
from .next_run import next_run
from .schedule_validate import validate_cron_command, validate_cron_schedule

logger = logging.getLogger(__name__)

MARKER = runner.MARKER
BLOCK_START = "# BEGIN COPANEL CRON"
BLOCK_END = "# END COPANEL CRON"
BACKUP_BLOCK_START = "# BEGIN COPANEL BACKUP"
BACKUP_BLOCK_END = "# END COPANEL BACKUP"
SSL_BLOCK_START = "# BEGIN COPANEL SSL"
SSL_BLOCK_END = "# END COPANEL SSL"
DB_PATH = Path("./test_nginx/cron_manager.db") if os.name == "nt" else config_dir() / runner.DB_NAME
RUNNER_NAME = "cron_runner.py"
SCHEDULE_FIELDS = ("minute", "hour", "day", "month", "weekday")
_MANAGED_LINE = re.compile(r"^(?!\s*#).*" + re.escape(MARKER) + r"[0-9A-Za-z-]+\s*$")
_ENV_LINE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")
# Serialises every read-modify-write of the crontab and the job table.
_LOCK = threading.RLock()
_UPGRADED_FOR_DB: Optional[Path] = None


class AlreadyRunningError(Exception):
    pass


@contextmanager
def _db() -> Iterator[sqlite3.Connection]:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    from core.paths import connect_private_sqlite

    conn = connect_private_sqlite(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _init_db() -> None:
    with _db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cron_jobs (
                id TEXT PRIMARY KEY,
                minute TEXT NOT NULL,
                hour TEXT NOT NULL,
                day TEXT NOT NULL,
                month TEXT NOT NULL,
                weekday TEXT NOT NULL,
                command TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(cron_jobs)").fetchall()]
        if "is_active" not in cols:
            conn.execute("ALTER TABLE cron_jobs ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1")
        runner.ensure_history_schema(conn)


def _load_crontab() -> str:
    """Current crontab, byte-exact. Raises rather than report a failed read as empty."""
    return read_crontab_bytes()


def _read_crontab() -> str:
    """Crontab for display only."""
    if not _has_crontab():
        return ""
    try:
        return _load_crontab().encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    except RuntimeError:
        return ""


def _write_crontab(content: str) -> None:
    if not _has_crontab():
        return
    write_crontab_bytes(content)


def _parse_manual_lines(raw: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    in_copanel_block = False
    in_backup_block = False
    in_ssl_block = False
    for line in raw.splitlines():
        line = line.rstrip("\n")
        if line.strip() == BLOCK_START:
            in_copanel_block = True
            continue
        if line.strip() == BLOCK_END:
            in_copanel_block = False
            continue
        if line.strip() == BACKUP_BLOCK_START:
            in_backup_block = True
            continue
        if line.strip() == BACKUP_BLOCK_END:
            in_backup_block = False
            continue
        if line.strip() == SSL_BLOCK_START:
            in_ssl_block = True
            continue
        if line.strip() == SSL_BLOCK_END:
            in_ssl_block = False
            continue
        if in_copanel_block or in_backup_block or in_ssl_block:
            continue
        if not line or line.startswith("#"):
            continue
        if MARKER in line:
            # Ignore legacy unmanaged parsing of tagged lines; managed lines come from DB.
            continue
        parts = line.split(maxsplit=5)
        if len(parts) < 6:
            continue
        out.append({
            "id": None,
            "minute": parts[0],
            "hour": parts[1],
            "day": parts[2],
            "month": parts[3],
            "weekday": parts[4],
            "command": parts[5],
            "managed": False,
        })
    return out


@lru_cache(maxsize=1)
def _runner_python() -> str:
    """Prefer the system interpreter so job lines survive a rebuilt panel venv."""
    for candidate in ("/usr/bin/python3", sys.executable):
        if not os.access(candidate, os.X_OK):
            continue
        probe = subprocess.run([candidate, "-I", "-S", "-c", "import select, sqlite3"], capture_output=True)
        if probe.returncode == 0:
            return candidate
    return sys.executable


def _runner_path() -> Path:
    return DB_PATH.resolve().parent / RUNNER_NAME


def _install_runner() -> None:
    source = Path(runner.__file__).read_bytes()
    target = _runner_path()
    if target.is_file() and target.read_bytes() == source:
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    staged = target.with_name(f"{RUNNER_NAME}.{os.getpid()}.tmp")
    staged.write_bytes(source)
    os.chmod(staged, 0o600)
    os.replace(staged, target)


def _runner_argv(job_id: str) -> List[str]:
    return [_runner_python(), "-I", "-S", str(_runner_path()), job_id]


def _schedule_text(job: Dict[str, Any]) -> str:
    return " ".join(str(job[field]) for field in SCHEDULE_FIELDS)


def _legacy_line(job: Dict[str, Any]) -> str:
    """The line format written before run history existed."""
    return f"{_schedule_text(job)} {job['command']} {MARKER}{job['id']}"


def _cron_line(job: Dict[str, Any]) -> str:
    call = " ".join(shlex.quote(part) for part in _runner_argv(job["id"]))
    if "%" in call:
        raise RuntimeError("The CoPanel config path must not contain '%'.")
    return f"{_schedule_text(job)} {call} {MARKER}{job['id']}"


def _active_jobs() -> List[Dict[str, Any]]:
    with _db() as conn:
        rows = conn.execute(
            """
            SELECT id, minute, hour, day, month, weekday, command
            FROM cron_jobs
            WHERE is_active = 1
            ORDER BY created_at DESC
            """
        ).fetchall()
    return [dict(r) for r in rows]


def _split_lines(content: str) -> List[str]:
    return split_crontab_lines(content)


def _block_spans(lines: List[str]) -> List[tuple]:
    """Return (body_range, next_cursor) for each CoPanel block, including unterminated ones."""
    spans: List[tuple] = []
    start: Optional[int] = None
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped == BLOCK_START:
            if start is not None:
                spans.append((range(start + 1, index), index))
            start = index
        elif stripped == BLOCK_END and start is not None:
            spans.append((range(start + 1, index), index + 1))
            start = None
        elif start is not None and stripped.startswith("# BEGIN COPANEL "):
            spans.append((range(start + 1, index), index))
            start = None
    if start is not None:
        spans.append((range(start + 1, len(lines)), len(lines)))
    return spans


def _block_ranges(lines: List[str]) -> List[range]:
    """Line indexes inside each CoPanel block."""
    return [body for body, _ in _block_spans(lines)]


def _render_crontab(content: str, managed: List[str]) -> str:
    """Replace CoPanel's job lines in place, leaving every other line untouched."""
    lines = _split_lines(content)
    spans = _block_spans(lines)
    if not spans:
        if managed:
            lines += [BLOCK_START, *managed, BLOCK_END]
        return "".join(line + "\n" for line in lines)

    pending = list(managed)
    out: List[str] = []
    cursor = 0
    for block, next_cursor in spans:
        out += lines[cursor : block.start - 1]
        body: List[str] = []
        for line in (lines[i] for i in block):
            if _MANAGED_LINE.match(line):
                body += pending
                pending = []
            else:
                body.append(line)
        body += pending
        pending = []
        if body:
            out += [BLOCK_START, *body, BLOCK_END]
        cursor = next_cursor
    out += lines[cursor:]
    return "".join(line + "\n" for line in out)


def _sync_managed_crontab(*, start_service: bool = True) -> None:
    if not _has_crontab():
        return
    with _LOCK, crontab_lock():
        jobs = _active_jobs()
        if jobs:
            _install_runner()
        _write_crontab(_render_crontab(_load_crontab(), [_cron_line(job) for job in jobs]))
    if start_service:
        ensure_cron_service()


def _upgrade_legacy_lines(*, force: bool = False) -> None:
    """Route jobs created by older versions through the runner so they get history.

    Only lines that match the old format exactly are touched. Runs once per
    DB_PATH unless force=True so periodic UI polling does not write crontab.
    """
    global _UPGRADED_FOR_DB
    if os.name == "nt" or not _has_crontab():
        return
    current_db = DB_PATH.resolve()
    if not force and _UPGRADED_FOR_DB == current_db:
        return
    with _LOCK, crontab_lock():
        if not force and _UPGRADED_FOR_DB == current_db:
            return
        content = _load_crontab()
        jobs = {_legacy_line(job): job for job in _active_jobs()}
        lines = _split_lines(content)
        legacy = [i for block in _block_ranges(lines) for i in block if lines[i] in jobs]
        # Also refreshes the installed runner after a module update.
        if legacy or _runner_path().is_file():
            _install_runner()
        if legacy:
            for index in legacy:
                lines[index] = _cron_line(jobs[lines[index]])
            _write_crontab("".join(line + "\n" for line in lines))
        _UPGRADED_FOR_DB = current_db


def _ensure_cron_service() -> None:
    ensure_cron_service()


def get_system_status() -> Dict[str, Any]:
    has = _has_crontab()
    daemon = get_cron_daemon_status()
    return {
        "crontab_available": has,
        "cron_daemon": daemon,
        "cron_service_active": bool(daemon.get("active")),
        "install_hint": (
            ""
            if has and daemon.get("active")
            else (
                "Gói cron hệ thống chưa cài. Chạy: apt install cron && systemctl enable --now cron"
                if not has
                else "Crontab có nhưng daemon cron chưa chạy. Bấm «Cài cron & sync» hoặc: systemctl enable --now cron"
            )
        ),
    }


def ensure_crontab() -> Dict[str, Any]:
    """Install cron package on Debian/RHEL when crontab binary is missing."""
    if _has_crontab():
        _ensure_cron_service()
        _sync_managed_crontab()
        return {"ok": True, "message": "crontab available", "installed": False}
    if os.name == "nt":
        return {"ok": False, "message": "Windows has no crontab."}
    if shutil.which("apt-get"):
        env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
        cmd = (
            ["apt-get", "install", "-y", "cron"]
            if os.geteuid() == 0
            else ["sudo", "-n", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y", "cron"]
        )
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600, env=env)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            return {"ok": False, "message": f"apt install cron failed: {err or proc.returncode}"}
    elif shutil.which("yum"):
        cmd = ["yum", "install", "-y", "cronie"] if os.geteuid() == 0 else ["sudo", "-n", "yum", "install", "-y", "cronie"]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            return {"ok": False, "message": f"yum install cronie failed: {err or proc.returncode}"}
    else:
        return {"ok": False, "message": "Install cron manually (apt install cron or yum install cronie)."}
    _ensure_cron_service()
    if not _has_crontab():
        return {"ok": False, "message": "Package installed but crontab still missing."}
    _sync_managed_crontab()
    return {"ok": True, "message": "Installed cron and synced jobs.", "installed": True}


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def next_run_iso(schedule: Dict[str, Any]) -> Optional[str]:
    """Next fire time with the server's UTC offset, so browsers can localise it."""
    upcoming = next_run(schedule)
    return upcoming.astimezone().isoformat() if upcoming else None


def _runner_alive(pid: int) -> bool:
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    return RUNNER_NAME.encode() in cmdline


def _run_view(row: sqlite3.Row) -> Dict[str, Any]:
    if row["exit_code"] is not None:
        status = "success" if row["exit_code"] == 0 else "failed"
    elif (_runner_alive(row["pid"]) if row["pid"] else time.time() - row["started_at"] < 30):
        status = "running"
    else:
        status = "interrupted"
    return {
        "id": row["id"],
        "trigger": row["trigger"],
        "status": status,
        "started_at": _iso(row["started_at"]),
        "duration_ms": row["duration_ms"],
        "exit_code": row["exit_code"],
        "output": row["output"],
        "truncated": bool(row["truncated"]),
    }


def list_jobs() -> List[Dict[str, Any]]:
    _init_db()
    try:
        _upgrade_legacy_lines()
    except (OSError, RuntimeError) as exc:
        logger.warning("cron job history upgrade skipped: %s", exc)
    with _db() as conn:
        rows = conn.execute(
            """
            SELECT id, minute, hour, day, month, weekday, command, is_active
            FROM cron_jobs
            ORDER BY created_at DESC
            """
        ).fetchall()
        latest = {
            r["job_id"]: r
            for r in conn.execute(
                "SELECT * FROM cron_runs WHERE id IN (SELECT MAX(id) FROM cron_runs GROUP BY job_id)"
            )
        }
    managed = []
    for r in rows:
        job = {**dict(r), "managed": True, "is_active": bool(r["is_active"])}
        job["next_run"] = next_run_iso(job) if job["is_active"] else None
        job["last_run"] = _run_view(latest[job["id"]]) if job["id"] in latest else None
        managed.append(job)
    manual = [{**job, "next_run": next_run_iso(job)} for job in _parse_manual_lines(_read_crontab())]
    return managed + manual


def _require_crontab() -> None:
    if not _has_crontab():
        raise ValueError(
            "System crontab unavailable. Open Cron Manager and click «Install cron», "
            "or run: apt install cron && systemctl enable --now cron"
        )


def _clean_job(schedule: Dict[str, str], command: str) -> Dict[str, str]:
    validate_cron_schedule(schedule)
    validate_cron_command(command)
    job = {field: schedule.get(field, "*").strip() for field in SCHEDULE_FIELDS}
    job["command"] = command.strip()
    return job


def _get_row(job_id: str) -> Optional[Dict[str, Any]]:
    with _db() as conn:
        row = conn.execute("SELECT * FROM cron_jobs WHERE id = ?", (job_id,)).fetchone()
    return dict(row) if row else None


def _put_row(row: Dict[str, Any]) -> None:
    columns = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    with _db() as conn:
        conn.execute(f"INSERT OR REPLACE INTO cron_jobs ({columns}) VALUES ({marks})", tuple(row.values()))


def _delete_row(job_id: str) -> None:
    with _db() as conn:
        conn.execute("DELETE FROM cron_jobs WHERE id = ?", (job_id,))


def _apply(job_id: str, previous: Optional[Dict[str, Any]]) -> None:
    """Sync the crontab after a job change, undoing the change if that fails."""
    try:
        _sync_managed_crontab(start_service=False)
    except Exception:
        if previous:
            _put_row(previous)
        else:
            _delete_row(job_id)
        raise


def add_job(schedule: Dict[str, str], command: str) -> Dict[str, Any]:
    _init_db()
    _require_crontab()
    job = {"id": str(uuid.uuid4()), **_clean_job(schedule, command)}
    now = datetime.utcnow().isoformat()
    with _LOCK:
        _put_row({**job, "is_active": 1, "created_at": now, "updated_at": now})
        _apply(job["id"], None)
    ensure_cron_service()
    return {**job, "managed": True, "is_active": True}


def update_job(cid: str, schedule: Dict[str, str], command: str) -> Optional[Dict[str, Any]]:
    _init_db()
    _require_crontab()
    changes = _clean_job(schedule, command)
    with _LOCK:
        previous = _get_row(cid)
        if not previous:
            return None
        _put_row({**previous, **changes, "updated_at": datetime.utcnow().isoformat()})
        _apply(cid, previous)
    ensure_cron_service()
    return {"id": cid, **changes, "managed": True, "is_active": bool(previous["is_active"])}


def remove_job(cid: str) -> bool:
    _init_db()
    with _LOCK:
        previous = _get_row(cid)
        if not previous:
            return False
        _delete_row(cid)
        _apply(cid, previous)
        with _db() as conn:
            conn.execute("DELETE FROM cron_runs WHERE job_id = ?", (cid,))
    ensure_cron_service()
    return True


def set_job_active(cid: str, active: bool) -> bool:
    _init_db()
    with _LOCK:
        previous = _get_row(cid)
        if not previous:
            return False
        _put_row({**previous, "is_active": 1 if active else 0, "updated_at": datetime.utcnow().isoformat()})
        _apply(cid, previous)
    ensure_cron_service()
    return True


def list_runs(cid: str) -> Optional[List[Dict[str, Any]]]:
    _init_db()
    if not _get_row(cid):
        return None
    with _db() as conn:
        rows = conn.execute("SELECT * FROM cron_runs WHERE job_id = ? ORDER BY id DESC", (cid,)).fetchall()
    return [_run_view(r) for r in rows]


def _cron_environment() -> Dict[str, str]:
    """Approximate what the cron daemon gives a job, without the panel's own secrets."""
    import pwd

    user = pwd.getpwuid(os.getuid())
    env = {"HOME": user.pw_dir, "LOGNAME": user.pw_name, "PATH": "/usr/bin:/bin", "SHELL": "/bin/sh"}

    def assignments(lines: List[str]) -> Iterator[tuple]:
        for line in lines:
            match = _ENV_LINE.match(line)
            if not match:
                continue
            name, value = match.group(1), match.group(2)
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            yield name, value

    # Debian's cron adds these through PAM.
    for path in ("/etc/environment", "/etc/default/locale"):
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for name, value in assignments(text.splitlines()):
            env.setdefault(name, value)

    lines = _split_lines(_read_crontab())
    blocks = _block_ranges(lines)
    for name, value in assignments(lines[: blocks[0].start] if blocks else lines):
        if name != "LOGNAME":
            env[name] = value
    return env


def run_job_now(cid: str) -> Optional[int]:
    """Start the job in the background and return its history row id."""
    _init_db()
    if os.name == "nt":
        raise ValueError("Running jobs is only supported on Linux.")
    with _LOCK:
        if not _get_row(cid):
            return None
        with _db() as conn:
            active = conn.execute(
                "SELECT * FROM cron_runs WHERE job_id = ? AND trigger = 'manual' ORDER BY id DESC LIMIT 1",
                (cid,),
            ).fetchone()
        if active and _run_view(active)["status"] == "running":
            raise AlreadyRunningError("This job is already running.")
        _install_runner()
        env = _cron_environment()
        home = env["HOME"] if os.path.isdir(env["HOME"]) else "/"
        with _db() as conn:
            run_id = runner.insert_run(conn, cid, "manual")
        try:
            proc = subprocess.Popen(
                [*_runner_argv(cid), "--run-id", str(run_id)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                cwd=home,
                start_new_session=True,
            )
        except OSError as exc:
            with _db() as conn:
                conn.execute("DELETE FROM cron_runs WHERE id = ?", (run_id,))
            raise RuntimeError(f"Could not start the job: {exc}")
        with _db() as conn:
            conn.execute("UPDATE cron_runs SET pid = ? WHERE id = ?", (proc.pid, run_id))
    threading.Thread(target=proc.wait, daemon=True).start()
    return run_id


_init_db()
