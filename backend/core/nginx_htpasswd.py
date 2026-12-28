"""Permissions for nginx Basic Auth htpasswd files.

1.1.16 locked ``config/`` to ``0700 root:root``, which blocked nginx workers
(``www-data`` on Debian/Ubuntu, ``nginx`` on RHEL) from reading
``panel_access.htpasswd`` and ``config/web_auth/*.htpasswd``. Sites and the
panel with Basic Auth enabled then returned HTTP 500.

This module keeps those paths in place (existing vhosts already point at them)
and applies a narrower exception:

* ``config/`` and ``config/web_auth/`` are ``0711 root:root`` (traverse by
  exact path, no listing).
* htpasswd files are ``0640 root:<nginx-user>``.
* ``jwt_secret``, SQLite DBs, JSON metadata, TLS keys, and ``config/ssl/``
  (``0700``) stay root-only and are never relaxed here.
"""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

from core.paths import config_dir

HTPASSWD_FILE_MODE = 0o640
HTPASSWD_DIR_MODE = 0o711

_NGINX_CONF_CANDIDATES = (
    Path("/etc/nginx/nginx.conf"),
    Path("/usr/local/nginx/conf/nginx.conf"),
)
_NGINX_USER_RE = re.compile(r"^\s*user\s+([A-Za-z0-9_-]+)")
_NGINX_USER_FALLBACKS = ("www-data", "nginx")


def _user_exists(name: str) -> bool:
    try:
        import pwd

        pwd.getpwnam(name)
        return True
    except (KeyError, ImportError, OSError):
        return False


def _parse_nginx_user(conf: Path) -> str | None:
    try:
        text = conf.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _NGINX_USER_RE.match(line)
        if match:
            return match.group(1)
    return None


def detect_nginx_user(nginx_conf: Path | None = None) -> str | None:
    """Return the nginx worker user, or None if it cannot be determined.

    Preference order: an explicit conf path, ``COPANEL_TEST_NGINX_CONF``,
    standard nginx.conf ``user`` directives, then ``www-data`` / ``nginx``
    if that account exists on the host.
    """
    candidates: list[Path] = []
    if nginx_conf is not None:
        candidates.append(Path(nginx_conf))
    env_conf = os.environ.get("COPANEL_TEST_NGINX_CONF", "").strip()
    if env_conf:
        candidates.append(Path(env_conf))
    candidates.extend(_NGINX_CONF_CANDIDATES)

    seen: set[Path] = set()
    for conf in candidates:
        try:
            resolved = conf if not conf.exists() else conf.resolve()
        except OSError:
            resolved = conf
        if resolved in seen:
            continue
        seen.add(resolved)
        if not conf.is_file():
            continue
        user = _parse_nginx_user(conf)
        if user and _user_exists(user):
            return user

    for user in _NGINX_USER_FALLBACKS:
        if _user_exists(user):
            return user
    return None


def _chmod(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _chown_root_nginx(path: Path) -> None:
    group = htpasswd_group()
    if not group:
        return
    try:
        shutil.chown(path, user="root", group=group)
    except (PermissionError, LookupError, OSError):
        # Non-root test runs and missing accounts must still leave 0640 in place.
        pass


def is_htpasswd_file(path: Path) -> bool:
    return path.is_file() and path.name.endswith(".htpasswd")


def ensure_htpasswd_parent_dirs(path: Path) -> None:
    """Make ``config/`` and ``config/web_auth/`` traversable (0711)."""
    parent = Path(path).parent
    if parent.is_dir():
        _chmod(parent, HTPASSWD_DIR_MODE)
    if parent.name == "web_auth" and parent.parent.is_dir():
        _chmod(parent.parent, HTPASSWD_DIR_MODE)


def secure_htpasswd_file(path: Path) -> None:
    """Set ``0640 root:copanel-nginx`` (fallback ``root:<nginx-user>``) if it exists."""
    path = Path(path)
    if not is_htpasswd_file(path):
        return
    try:
        ensure_nginx_only_group()
    except Exception as exc:  # never block a password write
        logger.warning("nginx-only htpasswd group setup: %s", exc)
    _chmod(path, HTPASSWD_FILE_MODE)
    _chown_root_nginx(path)
    ensure_htpasswd_parent_dirs(path)


def write_htpasswd_text(path: Path, content: str) -> None:
    """Write an htpasswd file and immediately apply nginx-readable permissions."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    secure_htpasswd_file(path)


def repair_nginx_htpasswd_permissions(config_root: Path | None = None) -> None:
    """Repair config / web_auth / htpasswd modes after a 1.1.16-style lock-down.

    Never relaxes ``config/ssl/``, ``jwt_secret``, databases, JSON, or keys.
    """
    root = Path(config_root) if config_root is not None else config_dir()
    if not root.is_dir():
        return
    _chmod(root, HTPASSWD_DIR_MODE)
    web_auth = root / "web_auth"
    if web_auth.is_dir():
        _chmod(web_auth, HTPASSWD_DIR_MODE)
        for child in web_auth.iterdir():
            if is_htpasswd_file(child):
                secure_htpasswd_file(child)
    panel = root / "panel_access.htpasswd"
    if is_htpasswd_file(panel):
        secure_htpasswd_file(panel)


# ---------------------------------------------------------------------------
# nginx-only group for htpasswd files
# ---------------------------------------------------------------------------
#
# 0640 root:<nginx-user> lets every process running as the nginx worker user
# read the hashes. On Debian/Ubuntu that user is ``www-data``, which is also the
# PHP-FPM pool user, so a PHP site could read every htpasswd file.
#
# Fix: a dedicated group ``copanel-nginx`` that only nginx workers carry.
#
# * htpasswd files become ``0640 root:copanel-nginx``.
# * nginx.conf gets ``user <worker-user> copanel-nginx;``. nginx calls
#   setgid(<group>) + initgroups(<worker-user>, <group>) before dropping to the
#   worker user, so workers get ``copanel-nginx`` as primary group while PHP-FPM
#   (same user, its own primary group) does not.
# * A systemd ``SupplementaryGroups=`` drop-in does NOT work: verified on nginx
#   1.26, workers lose the master's supplementary groups because of initgroups().
# * Adding ``www-data`` to ``copanel-nginx`` in /etc/group would also give it to
#   PHP-FPM, so the group is kept without members.
# * Side effect: the worker's primary group is no longer the worker user's own
#   group. To keep access to files/sockets readable by that group, the worker
#   user is listed as a member of its own primary group (no new privileges:
#   it already had that GID as its primary group).
#
# Fallback: if the nginx worker group cannot be switched safely (nginx master
# not root, a custom worker group, nginx -t failure, not root, ...), htpasswd
# files keep the previous ``0640 root:<nginx-user>`` so Basic Auth never 500s.

import grp
import logging
import pwd
import subprocess

logger = logging.getLogger(__name__)

NGINX_ONLY_GROUP = "copanel-nginx"
_USER_LINE_RE = re.compile(
    r"^(?P<indent>\s*)user\s+(?P<user>[A-Za-z0-9_.-]+)(?:\s+(?P<group>[A-Za-z0-9_.-]+))?\s*;"
)


def _is_root() -> bool:
    try:
        return os.geteuid() == 0
    except AttributeError:
        return False


def _group_exists(name: str) -> bool:
    try:
        grp.getgrnam(name)
        return True
    except (KeyError, OSError):
        return False


def _nginx_conf_path(nginx_conf: Path | None = None) -> Path | None:
    candidates: list[Path] = []
    if nginx_conf is not None:
        candidates.append(Path(nginx_conf))
    env_conf = os.environ.get("COPANEL_TEST_NGINX_CONF", "").strip()
    if env_conf:
        candidates.append(Path(env_conf))
    candidates.extend(_NGINX_CONF_CANDIDATES)
    for conf in candidates:
        if conf.is_file():
            return conf
    return None


def _find_user_line(lines: list[str]) -> tuple[int, re.Match[str]] | None:
    for idx, line in enumerate(lines):
        if line.lstrip().startswith("#"):
            continue
        match = _USER_LINE_RE.match(line)
        if match:
            return idx, match
    return None


def nginx_worker_group_is_dedicated(nginx_conf: Path | None = None) -> bool:
    """True when nginx.conf sets the worker group to ``copanel-nginx``."""
    conf = _nginx_conf_path(nginx_conf)
    if conf is None or not _group_exists(NGINX_ONLY_GROUP):
        return False
    try:
        lines = conf.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    found = _find_user_line(lines)
    return bool(found and found[1].group("group") == NGINX_ONLY_GROUP)


def _run(argv: list[str], timeout: int = 30) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def _nginx_master_is_root() -> bool | None:
    """True/False if an nginx master runs, None if nginx is not running."""
    proc = Path("/proc")
    if not proc.is_dir():
        return None
    running = False
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmd = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode(errors="replace")
        except OSError:
            continue
        if "nginx: master process" in cmd:
            running = True
            try:
                if entry.stat().st_uid == 0:
                    return True
            except OSError:
                pass
    return False if running else None


def _primary_group_name(user: str) -> str | None:
    try:
        return grp.getgrgid(pwd.getpwnam(user).pw_gid).gr_name
    except (KeyError, OSError):
        return None


def _ensure_member(user: str, group: str) -> None:
    """List ``user`` as a member of ``group`` (used only for its own primary group)."""
    try:
        members = grp.getgrnam(group).gr_mem
    except KeyError:
        return
    if user in members:
        return
    if shutil.which("gpasswd"):
        _run(["gpasswd", "-a", user, group])
    elif shutil.which("usermod"):
        _run(["usermod", "-a", "-G", group, user])


def _is_member(user: str, group: str) -> bool:
    try:
        return user in grp.getgrnam(group).gr_mem
    except KeyError:
        return False


def _remove_member(user: str, group: str) -> None:
    try:
        members = grp.getgrnam(group).gr_mem
    except KeyError:
        return
    if user in members and shutil.which("gpasswd"):
        _run(["gpasswd", "-d", user, group])


def _reload_nginx() -> None:
    if _nginx_master_is_root() is None:
        return
    if os.environ.get("COPANEL_TEST_NGINX_CONF", "").strip():
        return
    if shutil.which("systemctl") and Path("/run/systemd/system").is_dir():
        res = _run(["systemctl", "reload", "nginx"])
        if res is not None and res.returncode == 0:
            return
    nginx = shutil.which("nginx")
    if nginx:
        _run([nginx, "-s", "reload"])


def ensure_nginx_only_group(nginx_conf: Path | None = None) -> bool:
    """Make nginx workers (and only them) carry ``copanel-nginx``.

    Returns True when nginx.conf ends up with ``user <worker> copanel-nginx;``.
    Never raises; on any problem nginx.conf is left/restored as it was.
    """
    conf = _nginx_conf_path(nginx_conf)
    if conf is None:
        return False
    try:
        original = conf.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    lines = original.splitlines(keepends=True)
    found = _find_user_line([ln.rstrip("\r\n") for ln in lines])

    if found is None:
        worker = detect_nginx_user(conf)
        if not worker:
            return False
        current_group = None
        insert_at = 0
    else:
        idx, match = found
        worker = match.group("user")
        current_group = match.group("group")
        if not _user_exists(worker):
            return False

    primary = _primary_group_name(worker)

    if current_group == NGINX_ONLY_GROUP and _group_exists(NGINX_ONLY_GROUP):
        # Already configured (possibly by install.sh): keep PHP users out.
        if _is_root():
            for name in {worker, "www-data", "nginx"}:
                _remove_member(name, NGINX_ONLY_GROUP)
            if primary and not _is_member(worker, primary):
                _ensure_member(worker, primary)
                _reload_nginx()
        return True

    # A custom worker group that differs from the user's own group would be
    # lost as primary group; do not change it.
    if current_group and primary and current_group != primary:
        logger.info("nginx worker group %s is custom; keeping htpasswd group as nginx user", current_group)
        return False

    if not _is_root():
        return False
    if _nginx_master_is_root() is False:
        # The user directive is ignored when the master is not root.
        return False

    if not _group_exists(NGINX_ONLY_GROUP):
        groupadd = shutil.which("groupadd") or "/usr/sbin/groupadd"
        res = _run([groupadd, "--system", NGINX_ONLY_GROUP])
        if not _group_exists(NGINX_ONLY_GROUP):
            logger.warning("could not create group %s: %s", NGINX_ONLY_GROUP, getattr(res, "stderr", ""))
            return False

    if found is None:
        newline = "\n" if original.endswith("\n") or not original else "\n"
        lines.insert(insert_at, f"user {worker} {NGINX_ONLY_GROUP};{newline}")
    else:
        old = lines[idx]
        ending = old[len(old.rstrip("\r\n")):]
        lines[idx] = f"{match.group('indent')}user {worker} {NGINX_ONLY_GROUP};{ending}"
    updated = "".join(lines)

    try:
        conf.write_text(updated, encoding="utf-8")
    except OSError:
        return False

    nginx = shutil.which("nginx")
    if nginx and conf.resolve() in {p.resolve() for p in _NGINX_CONF_CANDIDATES if p.exists()}:
        res = _run([nginx, "-t"])
        if res is not None and res.returncode != 0:
            conf.write_text(original, encoding="utf-8")
            logger.warning("nginx -t failed after setting worker group; reverted nginx.conf")
            return False

    for name in {worker, "www-data", "nginx"}:
        _remove_member(name, NGINX_ONLY_GROUP)
    if primary:
        _ensure_member(worker, primary)
    if updated != original:
        # Reload only after group membership is fixed so new workers pick it up.
        _reload_nginx()
    return True


def htpasswd_group(nginx_conf: Path | None = None) -> str | None:
    """Group that should own htpasswd files."""
    if nginx_worker_group_is_dedicated(nginx_conf):
        return NGINX_ONLY_GROUP
    return detect_nginx_user(nginx_conf)


# ---------------------------------------------------------------------------
# bcrypt hashes for htpasswd
# ---------------------------------------------------------------------------

# bcrypt only uses the first 72 bytes; bcrypt>=4 raises on longer input.
_BCRYPT_MAX_BYTES = 72
_BCRYPT_ROUNDS = 12


def hash_htpasswd_password(password: str) -> str:
    """Return a bcrypt ``$2y$`` hash for an nginx htpasswd line.

    nginx verifies ``$2y$``/``$2b$``/``$2a$`` through crypt(3) (libxcrypt on
    Ubuntu 22.04/24.04 and Debian). Existing ``$apr1$`` lines keep working
    until that password is changed. Passwords longer than 72 bytes (bcrypt's
    limit) fall back to the previous ``$apr1$`` hash so nothing breaks.
    """
    raw = password.encode("utf-8")
    if len(raw) > _BCRYPT_MAX_BYTES:
        from passlib.hash import apr_md5_crypt

        return apr_md5_crypt.hash(password)
    try:
        import bcrypt

        hashed = bcrypt.hashpw(raw, bcrypt.gensalt(rounds=_BCRYPT_ROUNDS)).decode("ascii")
    except Exception:
        from passlib.hash import bcrypt as passlib_bcrypt

        hashed = passlib_bcrypt.using(rounds=_BCRYPT_ROUNDS, ident="2b").hash(password)
    if hashed.startswith(("$2b$", "$2a$")):
        hashed = "$2y$" + hashed[4:]
    return hashed
