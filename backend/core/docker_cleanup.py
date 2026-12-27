"""Helpers for reading Docker disk usage and pruning Docker caches.

Shared by ``system_cleaner`` and ``docker_manager``. Every command is run as an
argument list (never through a shell) with a timeout. Hosts without the Docker
CLI, or with the daemon stopped, are reported as *unavailable* instead of
raising, so callers can hide or zero the Docker categories.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from typing import Any, Dict, List, Optional

DF_TIMEOUT = 60
PRUNE_TIMEOUT = 900

_SIZE_RE = re.compile(r"^\s*([0-9]*\.?[0-9]+)\s*([a-zA-Z]*)\s*$")
_UNITS = {
    "": 1,
    "b": 1,
    "kb": 1000,
    "mb": 1000**2,
    "gb": 1000**3,
    "tb": 1000**4,
    "pb": 1000**5,
    "kib": 1024,
    "mib": 1024**2,
    "gib": 1024**3,
    "tib": 1024**4,
    "pib": 1024**5,
}
_RECLAIMED_RE = re.compile(r"Total(?: reclaimed space)?:\s*([0-9.]+\s*[a-zA-Z]*)", re.IGNORECASE)

_TYPE_KEYS = {
    "images": "images",
    "containers": "containers",
    "local volumes": "volumes",
    "volumes": "volumes",
    "build cache": "build_cache",
}


def parse_docker_size(text: Any) -> int:
    """Convert a Docker human size (``8.94GB``, ``0B``, ``1.5MiB``, ``8.94GB (100%)``) to bytes."""
    if text is None:
        return 0
    if isinstance(text, (int, float)):
        return int(text)
    s = str(text).strip()
    if not s:
        return 0
    s = re.sub(r"\s*\([^)]*\)\s*$", "", s).strip()
    m = _SIZE_RE.match(s)
    if not m:
        return 0
    value = float(m.group(1))
    mult = _UNITS.get(m.group(2).lower())
    if mult is None:
        return 0
    return int(round(value * mult))


def _to_int(value: Any) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def _empty_row() -> Dict[str, Any]:
    return {
        "total_count": 0,
        "active": 0,
        "size": "0B",
        "size_bytes": 0,
        "reclaimable": "0B",
        "reclaimable_bytes": 0,
    }


def parse_system_df(output: str) -> Dict[str, Dict[str, Any]]:
    """Parse ``docker system df --format '{{json .}}'`` (one JSON object per line).

    Also accepts a single JSON array. Unknown rows are ignored.
    """
    rows: List[Dict[str, Any]] = []
    text = (output or "").strip()
    if text.startswith("["):
        try:
            data = json.loads(text)
            if isinstance(data, list):
                rows = [r for r in data if isinstance(r, dict)]
        except json.JSONDecodeError:
            rows = []
    else:
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)

    result = {k: _empty_row() for k in ("images", "containers", "volumes", "build_cache")}
    for row in rows:
        lower = {str(k).lower(): v for k, v in row.items()}
        key = _TYPE_KEYS.get(str(lower.get("type", "")).strip().lower())
        if not key:
            continue
        size = str(lower.get("size", "0B") or "0B")
        reclaimable = str(lower.get("reclaimable", "0B") or "0B")
        result[key] = {
            "total_count": _to_int(lower.get("totalcount", lower.get("total", 0))),
            "active": _to_int(lower.get("active", 0)),
            "size": size,
            "size_bytes": parse_docker_size(size),
            "reclaimable": reclaimable,
            "reclaimable_bytes": parse_docker_size(reclaimable),
        }
    return result


def parse_reclaimed(output: str) -> Dict[str, Any]:
    """Extract ``Total reclaimed space: X`` from prune output."""
    m = _RECLAIMED_RE.search(output or "")
    if not m:
        return {"reclaimed": "0B", "reclaimed_bytes": 0}
    text = m.group(1).strip()
    return {"reclaimed": text, "reclaimed_bytes": parse_docker_size(text)}


def docker_bin() -> Optional[str]:
    return shutil.which("docker")


def _run(args: List[str], timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, check=False, timeout=timeout)


def get_docker_disk_usage() -> Dict[str, Any]:
    """Return ``docker system df`` per category, or ``available: False`` with a reason."""
    base: Dict[str, Any] = {"available": False, "reason": None}
    base.update({k: _empty_row() for k in ("images", "containers", "volumes", "build_cache")})
    binary = docker_bin()
    if not binary:
        base["reason"] = "not_installed"
        return base
    try:
        res = _run([binary, "system", "df", "--format", "{{json .}}"], DF_TIMEOUT)
    except subprocess.TimeoutExpired:
        base["reason"] = "timeout"
        return base
    except (FileNotFoundError, OSError):
        base["reason"] = "not_installed"
        return base
    if res.returncode != 0:
        base["reason"] = "daemon_unavailable"
        base["details"] = (res.stderr or res.stdout or "").strip()[:300]
        return base
    base.update(parse_system_df(res.stdout))
    base["available"] = True
    return base


def _prune(args: List[str]) -> Dict[str, Any]:
    binary = docker_bin()
    empty = {"reclaimed": "0B", "reclaimed_bytes": 0}
    if not binary:
        return {"ok": False, "reason": "not_installed", "output": "Docker is not installed.", **empty}
    try:
        res = _run([binary, *args], PRUNE_TIMEOUT)
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "timeout", "output": "Docker command timed out.", **empty}
    except (FileNotFoundError, OSError) as exc:
        return {"ok": False, "reason": "not_installed", "output": str(exc), **empty}
    output = (res.stdout or "").strip()
    if res.returncode != 0 and res.stderr:
        output = (output + "\n" + res.stderr.strip()).strip()
    result: Dict[str, Any] = {"ok": res.returncode == 0, "output": output}
    if res.returncode != 0:
        result["reason"] = "command_failed"
    result.update(parse_reclaimed(res.stdout or ""))
    return result


def prune_build_cache() -> Dict[str, Any]:
    """``docker builder prune -af``: remove all unused build cache. Never touches images, containers or volumes."""
    return _prune(["builder", "prune", "-af"])


def prune_images(all_unused: bool = False) -> Dict[str, Any]:
    """``docker image prune -f`` (dangling only) or ``-af`` (all images not used by any container).

    Images referenced by stopped containers are kept; containers and volumes are never removed.
    """
    args = ["image", "prune", "-af"] if all_unused else ["image", "prune", "-f"]
    return _prune(args)
