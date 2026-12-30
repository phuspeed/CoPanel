"""One-time delivery of Site Wizard credentials to the job's creator.

Credentials live only in this process's memory, until the first claim or the
expiry time. Job history and events receive a redacted copy.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional

from core.job_secrets import redact_value

TTL_SECONDS = 15 * 60

@dataclass
class _Entry:
    owner_id: Any
    owner_name: str
    deadline: float
    values: Dict[str, str]
    timer: Optional[threading.Timer] = None


_lock = threading.Lock()
_entries: Dict[str, _Entry] = {}


def _drop(job_id: str) -> None:
    entry = _entries.pop(job_id, None)
    if entry is not None:
        entry.values.clear()
        if entry.timer is not None:
            entry.timer.cancel()


def _purge() -> None:
    now = time.monotonic()
    for job_id in [k for k, e in _entries.items() if e.deadline <= now]:
        _drop(job_id)


def _expire() -> None:
    with _lock:
        _purge()


def separate(job_id: str, user: Dict[str, Any], result: Dict[str, Any]) -> Dict[str, Any]:
    values: Dict[str, str] = {}
    for section, field, target in (
        ("database", "password", "database_password"),
        ("deployment", "admin_password", "wordpress_password"),
    ):
        data = result.get(section)
        pw = data.get(field) if isinstance(data, dict) else None
        if isinstance(pw, str) and pw:
            values[target] = pw

    redacted = redact_value(result)
    owner_name = str(user.get("username") or "")
    if values and owner_name:
        timer = threading.Timer(TTL_SECONDS, _expire)
        timer.daemon = True
        with _lock:
            _purge()
            _drop(job_id)
            _entries[job_id] = _Entry(
                owner_id=user.get("id"),
                owner_name=owner_name,
                deadline=time.monotonic() + TTL_SECONDS,
                values=values,
                timer=timer,
            )
            timer.start()
    return redacted


class NotOwner(Exception):
    pass


def claim(job_id: str, user: Dict[str, Any]) -> Optional[Dict[str, str]]:
    with _lock:
        _purge()
        entry = _entries.get(job_id)
        if entry is None:
            return None
        if (
            not user.get("username")
            or user.get("username") != entry.owner_name
            or user.get("id") != entry.owner_id
        ):
            raise NotOwner()
        values = dict(entry.values)
        _drop(job_id)
        return values
