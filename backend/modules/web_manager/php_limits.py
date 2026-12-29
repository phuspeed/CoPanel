"""Quick PHP-FPM limits: upload size, memory limit and max execution time.

Writes php.ini, reloads that PHP-FPM, and raises nginx ``client_max_body_size``
for the sites served by it so nginx does not reject what PHP now accepts.
Nothing is ever lowered in nginx.
"""
from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core import sysexec

from . import logic, nginx_conf, site_ops

NGINX_ROOT = "/etc/nginx"
RANGES = {
    "upload_mb": (1, 2048),
    "memory_mb": (32, 8192),
    "max_execution_time": (10, 3600),
}
POST_HEADROOM_MB = 8
_INI_DEFAULTS = {
    "upload_max_filesize": "2M",
    "post_max_size": "8M",
    "memory_limit": "128M",
    "max_execution_time": "30",
}
_PANEL_VHOSTS = ("copanel", "copanel.conf")
_lock = threading.Lock()


def _mb(value: str) -> Optional[int]:
    """PHP shorthand in MB (rounded up); None for unlimited or unparsable."""
    match = re.fullmatch(r"\s*(\d+)\s*([kKmMgG]?)\s*", value or "")
    if not match:
        return None
    factor = {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}[match.group(2).lower()]
    return -(-int(match.group(1)) * factor // (1024 ** 2))


def _public_values(raw: Dict[str, str]) -> Dict[str, Optional[int]]:
    seconds = raw.get("max_execution_time", "")
    return {
        "upload_mb": _mb(raw.get("upload_max_filesize", "")),
        "post_mb": _mb(raw.get("post_max_size", "")),
        "memory_mb": _mb(raw.get("memory_limit", "")),
        "max_execution_time": int(seconds) if seconds.isdigit() else None,
    }


def _scoped_lines(lines: List[str]):
    """(index, key) of active assignments outside [PATH=]/[HOST=] sections."""
    scoped = False
    for index, line in enumerate(lines):
        header = re.match(r"\s*\[(.*)\]", line)
        if header:
            scoped = header.group(1).upper().startswith(("PATH=", "HOST="))
            continue
        match = re.match(r"\s*([A-Za-z0-9_.]+)\s*=", line)
        if match and not scoped:
            yield index, match.group(1)


def read_ini_values(text: str) -> Dict[str, str]:
    lines = text.splitlines()
    values = dict(_INI_DEFAULTS)
    for index, key in _scoped_lines(lines):
        if key in values:
            values[key] = lines[index].split("=", 1)[1].split(";", 1)[0].strip().strip("\"'")
    return values


def set_ini_values(text: str, values: Dict[str, str]) -> str:
    lines = text.splitlines(keepends=True)
    seen = set()
    for index, key in list(_scoped_lines(lines)):
        if key in values:
            lines[index] = f"{key} = {values[key]}\n"
            seen.add(key)
    missing = [f"{key} = {value}\n" for key, value in values.items() if key not in seen]
    if missing:
        at = next((i + 1 for i, line in enumerate(lines) if line.strip().upper() == "[PHP]"), 0)
        if at and not lines[at - 1].endswith("\n"):
            lines[at - 1] += "\n"
        lines[at:at] = missing
    return "".join(lines)


def _fpm_binary(version: str) -> Optional[str]:
    for name in (f"php-fpm{version}", f"/usr/sbin/php-fpm{version}", "php-fpm", "/usr/sbin/php-fpm"):
        found = shutil.which(name)
        if found:
            return found
    return None


def effective_values(version: str) -> Dict[str, str]:
    """What this PHP-FPM actually loads, including conf.d overrides."""
    binary = _fpm_binary(version)
    if not binary:
        return {}
    try:
        result = sysexec.run([binary, "-i"], timeout=30)
    except sysexec.CommandError:
        return {}
    found: Dict[str, str] = {}
    for line in (result.stdout or "").splitlines():
        parts = [part.strip() for part in line.split("=>")]
        if len(parts) == 3 and parts[0] in _INI_DEFAULTS:
            found[parts[0]] = parts[2]
    return found


def _ini_or_fail(version: str) -> Path:
    path = logic.php_fpm_ini_path(logic._validate_php_version(version))
    if not path.is_file():
        raise ValueError(f"php.ini for PHP {version} was not found. Is php{version}-fpm installed?")
    return path


def get_limits(version: str) -> Dict[str, Any]:
    text = _ini_or_fail(version).read_text(encoding="utf-8", errors="ignore")
    raw = {**read_ini_values(text), **effective_values(version)}
    return {"values": _public_values(raw), "ranges": RANGES}


def _replace_file(path: str, data: bytes) -> None:
    """Atomic rewrite that keeps the file's mode and owner."""
    st = os.stat(path)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".copanel-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(tmp, st.st_mode & 0o7777)
        if hasattr(os, "chown"):
            os.chown(tmp, st.st_uid, st.st_gid)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


# ---- nginx -------------------------------------------------------------------

def _inherited(name: str) -> Optional[str]:
    """Value of an http-level directive from nginx.conf or conf.d."""
    value = None
    for path in [os.path.join(NGINX_ROOT, "nginx.conf"), *sorted(glob.glob(os.path.join(NGINX_ROOT, "conf.d", "*.conf")))]:
        try:
            tree = nginx_conf.parse(Path(path).read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            continue
        nodes = list(tree)
        for http in [d for d in tree if d.name == "http"]:
            nodes.extend(http.block or [])
        for node in nodes:
            if node.name == name and node.args:
                value = node.args[0]
    return value


def plan_nginx_edit(
    text: str,
    endpoints: set,
    upstreams: Dict[str, List[str]],
    body_mb: int,
    seconds: int,
    http_body: Optional[str] = None,
    http_timeout: Optional[str] = None,
) -> Tuple[Optional[str], bool, Optional[float]]:
    """(new text or None, serves this PHP, shortest too-low fastcgi timeout)."""
    needed = body_mb * 1024 * 1024

    def too_small(value: Optional[str]) -> bool:
        size = nginx_conf.parse_size(value or "1m")
        return size is not None and 0 < size < needed

    def uses_version(node: nginx_conf.Directive) -> bool:
        return node.name == "fastcgi_pass" and bool(node.args) and bool(
            endpoints.intersection(site_ops.fastcgi_endpoints(node.args[0], upstreams))
        )

    edits: List[Tuple[int, int, str]] = []
    matched = False
    short_timeout: Optional[float] = None
    for server in nginx_conf.server_blocks(nginx_conf.parse(text)):
        nodes = list(nginx_conf.walk(server.block))
        if not any(uses_version(node) for node in nodes):
            continue
        matched = True

        own = server.children("client_max_body_size")
        if not own and too_small(http_body):
            edits.append((server.body_start, server.body_start, f"\n    client_max_body_size {body_mb}M;"))
        holders = [server] + [
            n for n in nodes
            if n.name == "location" and not n.children("proxy_pass")
        ]
        for holder in holders:
            for directive in holder.children("client_max_body_size"):
                if directive.args and too_small(directive.args[0]):
                    start, end = directive.arg_spans[0]
                    edits.append((start, end, f"{body_mb}M"))

        server_timeout = next((d.args[0] for d in server.children("fastcgi_read_timeout") if d.args), http_timeout)
        for holder in [server] + [n for n in nodes if n.name == "location"]:
            if not any(uses_version(n) for n in holder.block):
                continue
            own_timeout = next((d.args[0] for d in holder.children("fastcgi_read_timeout") if d.args), server_timeout)
            limit = nginx_conf.parse_time(own_timeout or "60")
            if limit is not None and limit < seconds:
                short_timeout = limit if short_timeout is None else min(limit, short_timeout)

    if not edits:
        return None, matched, short_timeout
    for start, end, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[end:]
    return text, matched, short_timeout


def _adjust_nginx(version: str, body_mb: int, seconds: int) -> Tuple[List[str], List[Dict[str, Any]]]:
    if not shutil.which("nginx"):
        return [], []
    endpoints = site_ops.version_endpoints(version)
    upstreams = site_ops.shared_nginx_upstreams()
    http_body = _inherited("client_max_body_size")
    http_timeout = _inherited("fastcgi_read_timeout")
    paths = logic.get_nginx_paths()
    originals: Dict[str, bytes] = {}
    changed: List[str] = []
    slow: List[str] = []
    slowest: Optional[float] = None
    warnings: List[Dict[str, Any]] = []
    try:
        for filename in logic.list_nginx_site_filenames(paths):
            path = os.path.realpath(logic.nginx_available_file(paths, filename))
            data = Path(path).read_bytes()
            text = data.decode("utf-8", errors="surrogateescape")
            updated, matched, timeout = plan_nginx_edit(
                text, endpoints, upstreams, body_mb, seconds, http_body, http_timeout
            )
            if not matched:
                continue
            if timeout is not None:
                slow.append(filename)
                slowest = timeout if slowest is None else min(timeout, slowest)
            if updated is None:
                continue
            if filename in _PANEL_VHOSTS:
                warnings.append({"code": "panel_vhost", "site": filename})
                continue
            originals[path] = data
            _replace_file(path, updated.encode("utf-8", errors="surrogateescape"))
            changed.append(filename)
        if changed:
            logic.nginx_reload_test()
    except (OSError, subprocess.CalledProcessError, sysexec.CommandError) as exc:
        for path, data in originals.items():
            _replace_file(path, data)
        detail = (getattr(exc, "stderr", None) or str(exc)).strip()[-400:]
        warnings.append({"code": "nginx_failed", "detail": detail})
        changed = []
    if slow:
        warnings.append({"code": "nginx_timeout", "sites": slow, "seconds": int(slowest)})
    return changed, warnings


# ---- apply -------------------------------------------------------------------

def apply_limits(version: str, upload_mb: int, memory_mb: int, max_execution_time: int) -> Dict[str, Any]:
    requested = {"upload_mb": upload_mb, "memory_mb": memory_mb, "max_execution_time": max_execution_time}
    for key, value in requested.items():
        low, high = RANGES[key]
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{key} must be a whole number between {low} and {high}.")
    post_mb = upload_mb + POST_HEADROOM_MB
    wanted = {
        "upload_max_filesize": f"{upload_mb}M",
        "post_max_size": f"{post_mb}M",
        "memory_limit": f"{memory_mb}M",
        "max_execution_time": str(max_execution_time),
    }
    with _lock:
        path = os.path.realpath(_ini_or_fail(version))
        binary = _fpm_binary(version)
        if not binary:
            raise RuntimeError(f"php-fpm {version} binary was not found.")
        original = Path(path).read_bytes()
        updated = set_ini_values(original.decode("utf-8", errors="surrogateescape"), wanted)
        _replace_file(path, updated.encode("utf-8", errors="surrogateescape"))

        check = sysexec.run([binary, "-t"], timeout=30, as_root=True)
        if check.returncode != 0:
            _replace_file(path, original)
            raise RuntimeError(f"PHP-FPM rejected the new php.ini: {sysexec.combined_output(check)}")
        unit = logic.php_fpm_unit(version)
        reload = sysexec.run(["systemctl", "reload-or-restart", unit], timeout=60, as_root=True)
        if reload.returncode != 0:
            _replace_file(path, original)
            sysexec.run(["systemctl", "restart", unit], timeout=60, as_root=True)
            raise RuntimeError(f"Could not reload {unit}: {sysexec.combined_output(reload)}")

        changed, warnings = _adjust_nginx(version, post_mb, max_execution_time)

    effective = effective_values(version)
    for key, value in effective.items():
        if _public_values({key: value}) != _public_values({key: wanted[key]}):
            warnings.append({"code": "ini_override", "key": key, "value": value})
    for pool in site_ops.fpm_pools():
        if pool["version"] != version:
            continue
        for key in wanted:
            if key in pool["overrides"]:
                warnings.append(
                    {"code": "pool_override", "pool": pool["name"], "key": key, "value": pool["overrides"][key]}
                )
    return {
        "values": _public_values({**wanted, **effective}),
        "nginx_updated": changed,
        "warnings": warnings,
    }
