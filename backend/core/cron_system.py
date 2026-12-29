"""Shared helpers for Linux system cron (crontab + cron/crond daemon)."""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Tuple

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

from core.paths import config_dir

IS_WINDOWS = os.name == "nt"
SYSTEMCTL_TIMEOUT = 10
_THREAD_LOCK = threading.RLock()


def has_crontab() -> bool:
    return not IS_WINDOWS and shutil.which("crontab") is not None


@contextmanager
def crontab_lock() -> Iterator[None]:
    """Serialise crontab read-modify-write across threads and processes."""
    with _THREAD_LOCK:
        if IS_WINDOWS or fcntl is None:
            yield
            return
        lock_path = config_dir() / ".crontab.lock"
        fd = None
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError:
            if fd is not None:
                os.close(fd)
                fd = None
        try:
            yield
        finally:
            if fd is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)


def read_crontab_bytes() -> str:
    """Read the current crontab byte-exact (surrogateescape).

    Returns "" only when the user has no crontab; raises RuntimeError on any
    other failure so callers never wipe an unreadable crontab.
    """
    res = subprocess.run(["crontab", "-l"], capture_output=True)
    if res.returncode == 0:
        return res.stdout.decode("utf-8", "surrogateescape")
    err = res.stderr.decode("utf-8", "replace").strip()
    if "no crontab" in err.lower():
        return ""
    raise RuntimeError(err or "Failed to read crontab")


def write_crontab_bytes(content: str) -> None:
    """Write content (surrogateescape str) to the current crontab."""
    proc = subprocess.run(
        ["crontab", "-"],
        input=content.encode("utf-8", "surrogateescape"),
        capture_output=True,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(err or "Failed to write crontab")


def split_crontab_lines(content: str) -> List[str]:
    """Split crontab text on LF only (never Unicode/form-feed separators)."""
    lines = content.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _run_systemctl(args: List[str]) -> Optional[subprocess.CompletedProcess]:
    try:
        return subprocess.run(
            ["systemctl", *args],
            capture_output=True,
            text=True,
            timeout=SYSTEMCTL_TIMEOUT,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None


def get_cron_daemon_status() -> Dict[str, Any]:
    """Return whether systemd knows cron/crond and if the unit is active."""
    if IS_WINDOWS:
        return {"available": False, "service": None, "active": False, "enabled": False}
    service = None
    active = False
    enabled = False
    for svc in ("cron", "crond"):
        probe = _run_systemctl(["status", svc])
        if probe is not None and probe.returncode in (0, 3):
            service = svc
            is_active = _run_systemctl(["is-active", svc])
            active = bool(is_active and (is_active.stdout or "").strip() == "active")
            is_enabled = _run_systemctl(["is-enabled", svc])
            enabled = bool(is_enabled and (is_enabled.stdout or "").strip() in ("enabled", "static"))
            break
    return {
        "available": service is not None,
        "service": service,
        "active": active,
        "enabled": enabled,
    }


def ensure_cron_service() -> bool:
    """Enable and start cron/crond when the unit exists. Returns True if daemon is active."""
    if IS_WINDOWS:
        return False
    for svc in ("cron", "crond"):
        probe = _run_systemctl(["status", svc])
        if probe is not None and probe.returncode in (0, 3):
            _run_systemctl(["enable", "--now", svc])
            return get_cron_daemon_status().get("active", False)
    return False


def ensure_crontab_ready() -> Tuple[bool, str]:
    """Ensure crontab binary exists and cron daemon is running."""
    if not has_crontab():
        return False, "crontab binary missing — install cron package"
    if not ensure_cron_service():
        return False, "cron daemon not running — systemctl enable --now cron"
    return True, ""
