"""Server-side lookup of a website: its folder, its PHP pool and its owner.

Callers identify a site by vhost file name and engine only. Every path comes
from the vhost on disk, so a client can never point an action at another folder.
"""
from __future__ import annotations

import glob
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from core.paths import config_dir
from core.validators import allowed_web_roots

from . import logic, nginx_conf

FPM_POOL_GLOBS = ("/etc/php/*/fpm/pool.d/*.conf", "/etc/php-fpm.d/*.conf")

# Refused as a site folder; anything below them is fine.
_PROTECTED_EXACT = (
    "/", "/home", "/var", "/var/www", "/opt", "/srv", "/tmp", "/var/tmp",
    "/mnt", "/media", "/usr",
)
# Refused together with everything below them.
_PROTECTED_TREES = (
    "/etc", "/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32",
    "/boot", "/dev", "/proc", "/sys", "/run", "/root", "/var/run",
    "/var/lib", "/var/log", "/var/spool", "/var/cache", "/var/backups",
    "/opt/copanel",
)


class SiteError(Exception):
    def __init__(self, message: str, http_status: int = 400):
        super().__init__(message)
        self.message = message
        self.http_status = http_status


@dataclass
class Site:
    filename: str
    engine: str
    content: str
    domain: str
    document_root: str
    root: str  # folder the actions operate on; the project folder for Laravel


def _is_within(path: str, parent: str) -> bool:
    return path == parent or path.startswith(parent.rstrip("/") + "/")


def protected_reason(path: str) -> Optional[str]:
    """Why ``path`` (already resolved) must not be treated as a site folder."""
    if path in {os.path.realpath(p) for p in _PROTECTED_EXACT} or path in _PROTECTED_EXACT:
        return f"{path} is a system folder"
    panel_dirs = (str(Path(__file__).resolve().parents[3]), str(config_dir().resolve()))
    for tree in (*_PROTECTED_TREES, *panel_dirs):
        for candidate in {tree, os.path.realpath(tree)}:
            if _is_within(path, candidate):
                return f"{path} is inside the protected folder {candidate}"
            if _is_within(candidate, path):
                return f"{path} contains the protected folder {candidate}"
    if os.path.dirname(path) == "/home" or os.path.lexists(os.path.join(path, ".ssh")):
        return f"{path} looks like a user home folder"
    return None


def check_site_folder(path: str) -> str:
    """Return the resolved folder, or raise when it is unsafe to act on."""
    real = os.path.realpath(path)
    if not os.path.isdir(real):
        raise SiteError(f"Site folder {path} does not exist.", 404)
    reason = protected_reason(real)
    if reason:
        raise SiteError(f"Refused: {reason}.")
    if not any(_is_within(real, os.path.realpath(base)) for base in allowed_web_roots()):
        raise SiteError(f"Refused: {real} is outside the allowed web roots.")
    return real


def _nginx_document_root(content: str) -> Optional[str]:
    tree = nginx_conf.parse(content)
    servers = nginx_conf.server_blocks(tree)
    roots = {d.args[0] for s in servers for d in s.children("root") if d.args}
    if not roots:
        roots = {
            d.args[0]
            for s in servers
            for loc in s.children("location")
            if loc.args == ["/"]
            for d in loc.children("root")
            if d.args
        }
    if len(roots) > 1:
        raise SiteError("This vhost has more than one document root; pick is ambiguous.")
    return roots.pop() if roots else None


def _apache_document_root(content: str) -> Optional[str]:
    roots = {
        value.strip().strip("\"'")
        for value in re.findall(r"^\s*DocumentRoot\s+(.+?)\s*$", content, re.M | re.I)
    }
    if len(roots) > 1:
        raise SiteError("This vhost has more than one document root; pick is ambiguous.")
    return roots.pop() if roots else None


def document_root_of(content: str, engine: str) -> Optional[str]:
    value = _apache_document_root(content) if engine == "apache" else _nginx_document_root(content)
    if value is not None and ("$" in value or not value.startswith("/")):
        raise SiteError(f"Document root '{value}' is not a fixed absolute path.")
    return value


def list_vhosts() -> List[Tuple[str, str, str]]:
    """(engine, filename, content) for every website the panel lists."""
    rows: List[Tuple[str, str, str]] = []
    paths = logic.get_nginx_paths()
    for filename in logic.list_nginx_site_filenames(paths):
        try:
            text = Path(logic.nginx_available_file(paths, filename)).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        rows.append(("nginx", filename, text))
    layout = logic.detect_apache_layout()
    if layout:
        for filename in logic.list_apache_site_files(layout):
            try:
                rows.append(("apache", filename, logic.read_apache_site(layout, filename)[1]))
            except Exception:
                continue
    return rows


def _project_root(document_root: str) -> str:
    """Laravel serves ``<project>/public``; .env and the app live one level up."""
    parent = os.path.dirname(document_root)
    if os.path.basename(document_root) != "public":
        return document_root
    try:
        if not stat.S_ISREG(os.lstat(os.path.join(parent, "artisan")).st_mode):
            return document_root
        return check_site_folder(parent)
    except (OSError, SiteError):
        return document_root


def resolve_site(filename: str, engine: str, user: Dict[str, Any]) -> Site:
    if engine not in ("nginx", "apache"):
        raise SiteError("Unknown web server engine.")
    match = next((row for row in list_vhosts() if row[0] == engine and row[1] == filename), None)
    if match is None:
        raise SiteError("Website not found.", 404)
    content = match[2]
    declared = document_root_of(content, engine)
    if not declared:
        raise SiteError("This website has no document root (for example a reverse proxy).")
    document_root = check_site_folder(declared)
    root = _project_root(document_root)
    check_user_access(root, user)
    parse = logic.parse_apache_vhost if engine == "apache" else logic.parse_nginx_config
    domain = parse(content)["domain"].split()[0]
    return Site(filename, engine, content, domain, document_root, root)


def check_user_access(path: str, user: Dict[str, Any]) -> None:
    """Restricted users may only act on sites inside their permitted folders."""
    if user.get("role") == "superadmin":
        return
    from fastapi import HTTPException
    from modules.file_manager.router import check_safe_path

    try:
        check_safe_path(path, user)
    except HTTPException as exc:
        raise SiteError(str(exc.detail), exc.status_code) from exc


def site_roots() -> List[str]:
    """Resolved folders of all websites that are safe to act on."""
    roots: Set[str] = set()
    for engine, _filename, content in list_vhosts():
        try:
            declared = document_root_of(content, engine)
            if declared:
                roots.add(_project_root(check_site_folder(declared)))
        except SiteError:
            continue
    return sorted(roots)


# ---- PHP-FPM pools -----------------------------------------------------------

def normalize_endpoint(value: str) -> str:
    text = (value or "").strip()
    if text.startswith("unix:"):
        text = text[5:]
    if text.startswith("/"):
        return "unix:" + os.path.realpath(text)
    if text.isdigit():
        return f"tcp:127.0.0.1:{text}"
    host, _, port = text.rpartition(":")
    if host in ("localhost", "0.0.0.0", "[::]", "[::1]"):
        host = "127.0.0.1"
    return f"tcp:{host}:{port}"


def fpm_pools() -> List[Dict[str, Any]]:
    pools: List[Dict[str, Any]] = []
    for pattern in FPM_POOL_GLOBS:
        for path in sorted(glob.glob(pattern)):
            match = re.search(r"/php/(\d+\.\d+)/", path)
            version = match.group(1) if match else logic._php_cli_version()
            try:
                lines = Path(path).read_text(encoding="utf-8", errors="ignore").splitlines()
            except OSError:
                continue
            pool: Optional[Dict[str, Any]] = None
            for raw in lines:
                line = raw.strip()
                if not line or line.startswith((";", "#")):
                    continue
                if line.startswith("[") and line.endswith("]"):
                    name = line[1:-1]
                    pool = None
                    if name != "global":
                        pool = {"version": version, "name": name, "overrides": {}}
                        pools.append(pool)
                    continue
                if pool is None or "=" not in line:
                    continue
                key, value = (part.strip() for part in line.split("=", 1))
                value = value.strip("\"'").replace("$pool", pool["name"])
                override = re.fullmatch(r"php_(?:admin_)?(?:value|flag)\[(.+)\]", key)
                if override:
                    pool["overrides"][override.group(1)] = value
                elif key in ("user", "group", "listen"):
                    pool[key] = value
    return pools


def _upstreams(trees: List[List[nginx_conf.Directive]]) -> Dict[str, List[str]]:
    found: Dict[str, List[str]] = {}
    for tree in trees:
        for node in nginx_conf.walk(tree):
            if node.name == "upstream" and node.args:
                found[node.args[0]] = [s.args[0] for s in node.children("server") if s.args]
    return found


def shared_nginx_upstreams() -> Dict[str, List[str]]:
    paths = logic.get_nginx_paths()
    files = glob.glob("/etc/nginx/conf.d/*.conf") + glob.glob(os.path.join(paths.sites_enabled, "*"))
    trees = []
    for path in files:
        try:
            trees.append(nginx_conf.parse(Path(path).read_text(encoding="utf-8", errors="ignore")))
        except OSError:
            continue
    return _upstreams(trees)


def fastcgi_endpoints(value: str, upstreams: Dict[str, List[str]]) -> List[str]:
    if value in upstreams:
        return [normalize_endpoint(v) for v in upstreams[value]]
    return [normalize_endpoint(value)]


def vhost_php_endpoints(content: str, engine: str) -> List[str]:
    if engine == "apache":
        sockets = re.findall(r"proxy:unix:(/[^|\"]+)\|", content)
        tcp = re.findall(r"proxy:fcgi://([\w.\[\]:-]+:\d+)", content)
        return [normalize_endpoint(v) for v in sockets + tcp]
    tree = nginx_conf.parse(content)
    upstreams = {**shared_nginx_upstreams(), **_upstreams([tree])}
    found: List[str] = []
    for node in nginx_conf.walk(tree):
        if node.name == "fastcgi_pass" and node.args:
            found.extend(fastcgi_endpoints(node.args[0], upstreams))
    return found


def version_endpoints(version: str) -> Set[str]:
    """Every address that reaches the PHP-FPM of ``version``."""
    found = {normalize_endpoint(p["listen"]) for p in fpm_pools() if p["version"] == version and p.get("listen")}
    socket = logic.detect_php_fpm_socket(version)
    if socket:
        found.add(normalize_endpoint(socket))
    return found


def web_identity(site: Site) -> Tuple[str, str]:
    """User and group that must own the site: its PHP pool, else the PHP default."""
    endpoints = vhost_php_endpoints(site.content, site.engine)
    pools = fpm_pools()
    for endpoint in endpoints:
        for pool in pools:
            if pool.get("user") and pool.get("listen") and normalize_endpoint(pool["listen"]) == endpoint:
                return pool["user"], pool.get("group") or pool["user"]
    for endpoint in endpoints:
        match = re.search(r"php(\d+\.\d+)-fpm", endpoint)
        if match:
            return logic.php_fpm_identity(match.group(1))
    return logic.php_fpm_identity("")
