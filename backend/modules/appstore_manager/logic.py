"""
AppStore Manager Logic Layer
Pulls package details from dynamic GitHub index file, handles on-demand installation.
"""
import logging
import os
import urllib.request
import json
import re
import platform
import subprocess
import shutil
import shlex
import tempfile
import threading
import time
import zipfile
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

CATALOG_URL = "https://raw.githubusercontent.com/phuspeed/CoPanel-AppStore/main/packages.json"
CATALOG_API_URL = "https://api.github.com/repos/phuspeed/CoPanel-AppStore/contents/packages.json"
BUILD_TASKS = {}
BATCH_UPDATE_TASK_ID = "__batch_update__"
logger = logging.getLogger(__name__)

# Desktop UI track: keep windowMode / lazy-xterm files when AppStore ZIP overwrites modules.
DESKTOP_UI_PRESERVE_FILES: Dict[str, tuple] = {
    "appstore_manager": ("config.ts",),
    "file_manager": ("config.ts",),
    "terminal": ("config.ts", "index.tsx"),
}


def get_copanel_home() -> Path:
    """Production: /opt/copanel. Dev: COPANEL_HOME/CoPanel_HOME or repo root (contains backend/)."""
    if Path("/opt/copanel").exists():
        return Path("/opt/copanel")
    for key in ("COPANEL_HOME", "CoPanel_HOME"):
        env = (os.environ.get(key) or "").strip()
        if not env:
            continue
        root = Path(env).expanduser().resolve()
        if (root / "backend").is_dir():
            return root
    # This file: <root>/backend/modules/appstore_manager/logic.py
    return Path(__file__).resolve().parent.parent.parent.parent


def _purge_module_pycache(module_dir: Path) -> None:
    cache = module_dir / "__pycache__"
    if cache.is_dir():
        shutil.rmtree(cache, ignore_errors=True)


def appstore_config_file() -> Path:
    return get_copanel_home() / "config" / "appstore_config.json"


def appstore_config_db_file() -> Path:
    return get_copanel_home() / "config" / "appstore_manager.db"


def _cfg_db() -> sqlite3.Connection:
    db_path = appstore_config_db_file()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    from core.paths import connect_private_sqlite

    conn = connect_private_sqlite(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _init_cfg_db() -> None:
    with _cfg_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS appstore_settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )


def _get_cfg_value(key: str, default: str = "") -> str:
    _init_cfg_db()
    with _cfg_db() as conn:
        row = conn.execute("SELECT value FROM appstore_settings WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row and row["value"] is not None else default


def _set_cfg_value(key: str, value: str) -> None:
    _init_cfg_db()
    with _cfg_db() as conn:
        conn.execute("INSERT OR REPLACE INTO appstore_settings (key, value) VALUES (?, ?)", (key, value))


def derive_pkg_id_from_upload_name(filename: str) -> str:
    """Stable module id from an uploaded zip name (handles path junk and *.v1.0.0 style)."""
    name = Path(filename or "custom_module.zip").name
    if name.lower().endswith(".zip"):
        name = name[:-4]
    name = name.split("-v")[0].split("_v")[0]
    name = name.split(".")[0].strip().lower()
    return name or "custom_module"


def normalize_version(v: str) -> str:
    if not v or not isinstance(v, str):
        return "0.0.0"
    s = v.strip()
    if s.lower().startswith("v"):
        s = s[1:].strip()
    return s or "0.0.0"


def compare_versions(a: str, b: str) -> int:
    """
    Semver-aware comparison. Returns negative if a < b, 0 if equal, positive if a > b.
    Falls back to numeric tuple compare when PEP 440 parsing fails.
    """
    from packaging.version import InvalidVersion, Version

    na, nb = normalize_version(a), normalize_version(b)
    try:
        va, vb = Version(na), Version(nb)
        if va < vb:
            return -1
        if va > vb:
            return 1
        return 0
    except InvalidVersion:
        pass
    try:
        def numeric_tuple(s: str) -> tuple:
            parts = []
            for segment in s.replace("-", ".").split("."):
                segment = "".join(c for c in segment if c.isdigit())
                if segment:
                    parts.append(int(segment))
            return tuple(parts) if parts else (0,)

        ta, tb = numeric_tuple(na), numeric_tuple(nb)
        maxlen = max(len(ta), len(tb))
        ta = ta + (0,) * (maxlen - len(ta))
        tb = tb + (0,) * (maxlen - len(tb))
        if ta < tb:
            return -1
        if ta > tb:
            return 1
        return 0
    except Exception:
        if na == nb:
            return 0
        return 1 if na > nb else -1


def is_update_available(remote_version: str, local_version: str) -> bool:
    return compare_versions(remote_version, local_version) > 0


# Modules whose installer/runtime cannot hot-reload safely — user must restart manually.
COPANEL_RESTART_RECOMMENDED = frozenset({"appstore_manager"})

_RESTART_LOG_HINT = (
    "⚠️ Restart copanel service to activate backend changes — use «Restart CoPanel» below "
    "or run: sudo systemctl restart copanel"
)


# ----- Package integrity (1.1.15) ---------------------------------------------
#
# Installs never trust the browser: the package entry (download URL, SHA-256,
# dependencies) is looked up in the catalog the server fetched itself. Official
# packages must come from the official AppStore repository over HTTPS and match
# the SHA-256 published in packages.json. Community catalogs (added by the
# superadmin) must also publish a SHA-256 for every package and use HTTPS.

import hashlib as _hashlib
import ipaddress as _ipaddress
import stat as _stat
import urllib.error as _urlerror
import urllib.parse as _urlparse

OFFICIAL_DOWNLOAD_PREFIXES = (
    "https://raw.githubusercontent.com/phuspeed/copanel-appstore/",
    "https://github.com/phuspeed/copanel-appstore/",
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
PKG_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_APT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9+.\-]{0,127}$")
_PIP_SPEC_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,99}"
    r"(\[[A-Za-z0-9._\-]+(,[A-Za-z0-9._\-]+)*\])?"
    r"((===?|>=|<=|~=|!=|<|>)[A-Za-z0-9.*+!_\-]{1,40}"
    r"(,(===?|>=|<=|~=|!=|<|>)[A-Za-z0-9.*+!_\-]{1,40}){0,4})?$"
)
MAX_PACKAGE_BYTES = 200 * 1024 * 1024
MAX_EXTRACTED_BYTES = 1024 * 1024 * 1024
MAX_ZIP_MEMBERS = 20000
_FRONTEND_INSTALL_MODES = ("rebuild", "prebuilt", "extension", "none", "auto")


class PackageIntegrityError(ValueError):
    """Download URL, checksum or archive content is not acceptable."""


def validate_pkg_id(pkg_id: Any) -> str:
    pid = str(pkg_id or "").strip()
    if not PKG_ID_RE.match(pid):
        raise PackageIntegrityError("Invalid package id.")
    return pid


def validate_system_packages(names: Any) -> List[str]:
    out: List[str] = []
    for n in names or []:
        if not isinstance(n, str) or not _APT_NAME_RE.match(n.strip().lower()):
            raise PackageIntegrityError(f"Invalid system package name: {n!r}")
        out.append(n.strip().lower())
    return out


def validate_pip_specs(specs: Any) -> List[str]:
    out: List[str] = []
    for spec in specs or []:
        if not isinstance(spec, str):
            raise PackageIntegrityError(f"Invalid Python package spec: {spec!r}")
        s = spec.strip()
        if not s or s.startswith("-") or not _PIP_SPEC_RE.match(s):
            raise PackageIntegrityError(f"Invalid Python package spec: {spec!r}")
        out.append(s)
    return out


def _is_official_url(url: str) -> bool:
    low = url.lower()
    return any(low.startswith(p) for p in OFFICIAL_DOWNLOAD_PREFIXES) and ".." not in url


def validate_download_url(url: Any, *, community: bool) -> str:
    if not isinstance(url, str) or not url.strip():
        raise PackageIntegrityError("Package has no download URL.")
    url = url.strip()
    parsed = _urlparse.urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise PackageIntegrityError("Package download URL must be a plain https:// URL.")
    if not community:
        if not _is_official_url(url):
            raise PackageIntegrityError("Official packages must be downloaded from the official AppStore repository.")
        return url
    host = parsed.hostname.lower()
    if host in ("localhost",) or host.endswith(".local") or host.endswith(".internal"):
        raise PackageIntegrityError("Package download host is not allowed.")
    try:
        ip = _ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        raise PackageIntegrityError("Package download URL must use a host name, not an IP address.")
    return url


def resolve_catalog_package(pkg_id: str, catalog: Optional[List[dict]] = None) -> Dict[str, Any]:
    """Server-side package entry for ``pkg_id`` with validated fields."""
    pid = validate_pkg_id(pkg_id)
    packages = catalog if catalog is not None else AppStoreManager.get_catalog()
    entry = next((p for p in packages or [] if isinstance(p, dict) and p.get("id") == pid), None)
    if entry is None:
        raise PackageIntegrityError(f"Package '{pid}' is not in the AppStore catalog (or the catalog could not be loaded).")
    community = bool(entry.get("is_community"))
    url = validate_download_url(entry.get("download_url"), community=community)
    sha = str(entry.get("sha256") or "").strip().lower()
    if not _SHA256_RE.match(sha):
        raise PackageIntegrityError(f"Package '{pid}' has no valid SHA-256 in the catalog; refusing to install it.")
    frontend_install = str(entry.get("frontend_install") or "rebuild")
    if frontend_install not in _FRONTEND_INSTALL_MODES:
        frontend_install = "rebuild"
    return {
        "id": pid,
        "download_url": url,
        "sha256": sha,
        "version": normalize_version(str(entry.get("version") or "1.0.0")),
        "system_packages": validate_system_packages(entry.get("system_packages")),
        "pip_packages": validate_pip_specs(entry.get("pip_packages")),
        "requires_copanel_restart": bool(entry.get("requires_copanel_restart", False)),
        "frontend_install": frontend_install,
        "is_core": entry.get("is_core") if isinstance(entry.get("is_core"), bool) else None,
        "is_community": community,
    }


class _HttpsOnlyRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if _urlparse.urlparse(newurl).scheme != "https":
            raise PackageIntegrityError("Package download redirected to a non-https URL.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download_verified(url: str, sha256: str, dest: Path, *, timeout: int = 60) -> None:
    """Download ``url`` to ``dest`` and require its SHA-256 to equal ``sha256``."""
    opener = urllib.request.build_opener(_HttpsOnlyRedirects())
    req = urllib.request.Request(url, headers={"User-Agent": "CoPanel-AppStore/1.1"})
    digest = _hashlib.sha256()
    total = 0
    with opener.open(req, timeout=timeout) as response, open(dest, "wb") as out:
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_PACKAGE_BYTES:
                raise PackageIntegrityError("Package download is too large.")
            digest.update(chunk)
            out.write(chunk)
    got = digest.hexdigest()
    if not _hmac_compare(got, sha256.lower()):
        try:
            dest.unlink()
        except OSError:
            pass
        raise PackageIntegrityError(
            f"Checksum mismatch: expected {sha256.lower()}, got {got}. The package was not installed."
        )


def _hmac_compare(a: str, b: str) -> bool:
    import hmac as _hmac

    return _hmac.compare_digest(a, b)


def safe_extract_zip(zip_path: Path, dest: Path) -> None:
    """Extract a package zip: no absolute paths, no '..', no symlinks or
    special files, bounded size and member count."""
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    total = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_MEMBERS:
            raise PackageIntegrityError("Package archive has too many entries.")
        for info in infos:
            name = info.filename.replace("\\", "/")
            if not name or "\x00" in name:
                raise PackageIntegrityError("Package archive has an invalid entry name.")
            parts = [p for p in name.split("/") if p not in ("", ".")]
            if name.startswith("/") or (parts and ":" in parts[0]) or any(p == ".." for p in parts):
                raise PackageIntegrityError(f"Unsafe path in package archive: {info.filename}")
            mode = (info.external_attr >> 16) & 0xFFFF
            ftype = _stat.S_IFMT(mode)
            if ftype and ftype not in (_stat.S_IFREG, _stat.S_IFDIR):
                raise PackageIntegrityError(f"Package archive contains a link or special file: {info.filename}")
            if not parts:
                continue
            target = root.joinpath(*parts)
            if root not in target.parents and target != root:
                raise PackageIntegrityError(f"Unsafe path in package archive: {info.filename}")
            if info.is_dir() or name.endswith("/"):
                target.mkdir(parents=True, exist_ok=True)
                continue
            total += info.file_size
            if total > MAX_EXTRACTED_BYTES:
                raise PackageIntegrityError("Package archive is too large when extracted.")
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_symlink():
                raise PackageIntegrityError(f"Unsafe path in package archive: {info.filename}")
            with zf.open(info, "r") as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out, 1024 * 1024)
            perm = _stat.S_IMODE(mode) & 0o755 if mode else 0o644
            os.chmod(target, perm or 0o644)


def _new_build_task(logs: Optional[List[str]] = None) -> Dict[str, Any]:
    return {
        "status": "running",
        "logs": logs or ["Starting download and extraction..."],
        "error": "",
        "progress": 3,
        "restart_required": False,
        "restart_scheduled": False,
        "restart_reason": None,
        "backend_status": "pending",
        "frontend_status": "pending",
        "ui_update_skipped": False,
        "ui_skip_reason": "",
        "ui_online": True,
    }


def _mark_restart_required(task_key: str, reason: str, *, log_line: Optional[str] = None) -> None:
    global BUILD_TASKS
    task = BUILD_TASKS.get(task_key)
    if not task:
        return
    task["restart_required"] = True
    task["restart_reason"] = reason
    task["logs"].append(log_line or _RESTART_LOG_HINT)


def _schedule_auto_restart(task_key: str, reason: str, *, log_line: Optional[str] = None) -> None:
    """Schedule systemd restart; UI polls health — no manual restart button."""
    global BUILD_TASKS
    task = BUILD_TASKS.get(task_key)
    if not task:
        return
    task["restart_scheduled"] = True
    task["restart_reason"] = reason
    task["logs"].append(
        log_line or "⏳ Scheduling copanel service restart to register backend API routes…"
    )
    if platform.system() != "Windows":
        restart_backend_service(delay=5.0)
    else:
        task["restart_required"] = True
        task["logs"].append(_RESTART_LOG_HINT)


# Key routes that must exist after install — prefix /api/{module_id} is implied.
MODULE_ROUTE_PROBES: Dict[str, List[str]] = {
    "storage_manager": [
        "/partitions/delete",
        "/partitions/create",
        "/disks/{disk_name}/partitions",
        "/disks/{disk_name}/initialize",
        "/format",
        "/mount",
        "/version",
    ],
    "package_manager": ["/list"],
    "appstore_manager": ["/catalog", "/restart-copanel"],
}


def _module_api_routes_active(pkg_id: str) -> bool:
    """True if required API routes for this module are registered on the running process."""
    try:
        from core.module_reload import list_module_route_paths

        paths = set(list_module_route_paths(pkg_id))
        if not paths:
            return False
        prefix = f"/api/{pkg_id}"
        required = MODULE_ROUTE_PROBES.get(pkg_id)
        if required:
            for suffix in required:
                if f"{prefix}{suffix}" not in paths:
                    return False
            return True
        return any(p == prefix or p.startswith(prefix + "/") for p in paths)
    except Exception:
        return False


def _core_hot_reload_available() -> bool:
    try:
        from core import module_reload as _mr  # noqa: F401
        return True
    except ImportError:
        return False


def _finalize_module_install(
    pkg_id: str,
    *,
    backend_updated: bool,
    frontend_updated: bool,
    frontend_install_mode: str = "rebuild",
    requires_copanel_restart: bool = False,
    is_new_backend: bool = False,
    task_key: Optional[str] = None,
) -> None:
    """Post-install: extension/rebuild UI hints; hot-reload backend or restart when needed."""
    global BUILD_TASKS

    task_id = task_key or pkg_id
    extension_mode = frontend_install_mode in ("extension", "prebuilt")

    if frontend_updated:
        if extension_mode:
            BUILD_TASKS[task_id]["logs"].append(
                f"✅ «{pkg_id}» extension installed — refresh the browser to load the module."
            )
        else:
            BUILD_TASKS[task_id]["logs"].append(
                f"✅ «{pkg_id}» frontend updated — refresh the browser to see UI changes."
            )
    elif backend_updated:
        BUILD_TASKS[task_id]["logs"].append(f"ℹ️ «{pkg_id}» — no frontend in package, skipped frontend install.")

    if not backend_updated:
        if frontend_updated:
            if extension_mode:
                BUILD_TASKS[task_id]["logs"].append(
                    f"ℹ️ «{pkg_id}» extension-only update — no CoPanel service restart needed."
                )
            else:
                BUILD_TASKS[task_id]["logs"].append(f"ℹ️ «{pkg_id}» frontend-only update; backend unchanged.")
        return

    # Self-update: installer cannot hot-reload itself safely.
    if pkg_id in COPANEL_RESTART_RECOMMENDED:
        _mark_restart_required(
            task_id,
            "core_module",
            log_line=f"⚠️ «{pkg_id}» updated — restart copanel to load the new installer.",
        )
        return

    if is_new_backend:
        _schedule_auto_restart(
            task_id,
            "new_backend",
            log_line=f"⚠️ New backend module «{pkg_id}» — scheduling copanel restart to register API routes.",
        )
        return

    if not _core_hot_reload_available():
        BUILD_TASKS[task_id]["logs"].append(
            "⚠️ CoPanel core is outdated (missing core/module_reload.py). "
            "Run on the server: cd /opt/copanel && git pull origin main"
        )
        _schedule_auto_restart(
            task_id,
            "core_outdated",
            log_line="⏳ Scheduling copanel service restart (loads module from disk)…",
        )
        return

    try:
        from core.module_reload import reload_module

        ok, msg = reload_module(pkg_id)
    except Exception as exc:
        ok, msg = False, str(exc)

    if ok and _module_api_routes_active(pkg_id):
        BUILD_TASKS[task_id]["logs"].append(
            f"✅ Backend API reloaded for «{pkg_id}» — no CoPanel restart needed."
        )
        if extension_mode and frontend_updated:
            BUILD_TASKS[task_id]["logs"].append(
                "ℹ️ Refresh the browser to load the new extension UI."
            )
        return

    if ok:
        BUILD_TASKS[task_id]["logs"].append(
            f"⚠️ «{pkg_id}» hot-reload OK but required API routes are missing (stale process?)."
        )
    else:
        BUILD_TASKS[task_id]["logs"].append(f"⚠️ Could not hot-reload backend for «{pkg_id}»: {msg}")

    if requires_copanel_restart:
        _mark_restart_required(
            task_id,
            "module_flag",
            log_line=f"⚠️ «{pkg_id}» needs a copanel service restart to take effect.",
        )
        return

    _schedule_auto_restart(
        task_id,
        "hot_reload_failed",
        log_line="⏳ Scheduling copanel service restart — required to register backend API routes.",
    )


def restart_backend_service(delay: float = 2.0) -> Dict[str, Any]:
    """
    Restart the copanel systemd service (Linux production).
    Runs in a daemon thread with a short delay so the HTTP response can flush first.
    """
    if platform.system() == "Windows":
        return {
            "scheduled": False,
            "message": "Restart is only available on Linux hosts with systemd.",
        }

    if not shutil.which("systemctl"):
        return {
            "scheduled": False,
            "message": "systemctl not found. Run manually: sudo systemctl restart copanel",
        }

    def _run_restart() -> subprocess.CompletedProcess:
        cmd = ["systemctl", "restart", "copanel"]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0 and shutil.which("sudo"):
            result = subprocess.run(
                ["sudo", "-n", "systemctl", "restart", "copanel"],
                capture_output=True,
                text=True,
                timeout=60,
            )
        return result

    def _wait_for_idle_jobs() -> None:
        """Let Site Wizard and other jobs finish before systemd kills the process."""
        deadline = time.time() + 600
        announced = False
        while time.time() < deadline:
            try:
                from core.jobs import jobs

                busy = jobs.has_running_work()
            except Exception:
                return
            if not busy:
                return
            if not announced:
                logger.info("Deferring copanel restart for up to 10 minutes because a job is still running")
                announced = True
            time.sleep(5)
        logger.warning("Restarting copanel after waiting 10 minutes for jobs to finish")

    def _do_restart():
        time.sleep(delay)
        _wait_for_idle_jobs()
        try:
            result = _run_restart()
            if result.returncode != 0:
                logger.error(
                    "systemctl restart copanel failed (exit %s): %s",
                    result.returncode,
                    (result.stderr or result.stdout or "").strip(),
                )
        except Exception as exc:
            logger.exception("systemctl restart copanel failed: %s", exc)

    threading.Thread(target=_do_restart, daemon=True).start()
    return {
        "scheduled": True,
        "message": "CoPanel service restart scheduled.",
    }


CORE_PACKAGE_VERSIONS = {
    "appstore_manager": "1.0.21",
    "ssl_manager": "1.1.0",
    "backup_manager": "1.0.3",
    "package_manager": "1.0.0"
}

_PKG_ID_SAFE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{0,63}$")
PROTECTED_UNINSTALL_IDS = frozenset(CORE_PACKAGE_VERSIONS.keys())


def _validate_uninstall_package_id(pkg_id: str) -> str:
    pid = (pkg_id or "").strip()
    if not _PKG_ID_SAFE.match(pid):
        raise ValueError("Invalid package id.")
    if pid in PROTECTED_UNINSTALL_IDS:
        raise ValueError("Cannot uninstall a core panel module.")
    return pid


def remove_local_package_record(pkg_id: str) -> None:
    """Remove pkg_id from installed_packages.json after uninstall."""
    home = get_copanel_home()
    for cfg_dir in [home / "config"]:
        installed_file = cfg_dir / "installed_packages.json"
        if not installed_file.exists():
            continue
        try:
            with open(installed_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict) or pkg_id not in data:
                continue
            del data[pkg_id]
            with open(installed_file, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=4)
        except Exception:
            pass


def _cpu_is_arm64() -> bool:
    """ARM64/aarch64 hosts run the native linux-arm64 esbuild/Rollup binaries."""
    return platform.machine().strip().lower() in ("aarch64", "arm64")


def _cpu_lacks_avx() -> bool:
    """True on older x86 CPUs (e.g. Celeron J3455) where Rollup native may segfault under parallel I/O.

    ARM64 has no AVX flag in /proc/cpuinfo but runs Vite natively, so it is
    never treated as no-AVX. This also ignores COPANEL_FORCE_NO_AVX, which
    install.sh persisted on ARM hosts before this fix.
    """
    if _cpu_is_arm64():
        return False
    if os.environ.get("COPANEL_FORCE_NO_AVX", "").strip() in ("1", "true", "yes"):
        return True
    if platform.system() != "Linux":
        return False
    try:
        with open("/proc/cpuinfo", encoding="utf-8", errors="ignore") as f:
            return "avx" not in f.read().lower()
    except OSError:
        return False


def _noavx_node_heap_mb() -> int:
    from core.noavx_build import node_heap_mb_for_noavx

    override = os.environ.get("COPANEL_NODE_HEAP_MB", "").strip()
    if override.isdigit():
        return int(override)
    return node_heap_mb_for_noavx()


ESBUILD_WASM_VERSION = "0.21.5"
ROLLUP_WASM_VERSION = "4.60.2"


def _is_desktop_ui_track() -> bool:
    """True when panel install chose Desktop UI (config/ui_track or env)."""
    if os.environ.get("COPANEL_UI_TRACK", "").strip().lower() == "desktop":
        return True
    marker = get_copanel_home() / "config" / "ui_track"
    if marker.is_file():
        try:
            return marker.read_text(encoding="utf-8").strip().lower() == "desktop"
        except OSError:
            pass
    return False


def _is_desktop_appstore_frontend(dst: Path) -> bool:
    return (dst / "components" / "AppStoreSidebar.tsx").is_file()


def _backup_frontend_module(module_dir: Path) -> Optional[Path]:
    if not module_dir.is_dir():
        return None
    root = Path(tempfile.mkdtemp(prefix="copanel-mod-backup-"))
    shutil.copytree(module_dir, root / "module", dirs_exist_ok=True)
    return root


def _restore_frontend_module(
    module_dir: Path,
    backup_root: Optional[Path],
    log_lines: Optional[List[str]] = None,
) -> bool:
    if not backup_root:
        return False
    src = backup_root / "module"
    if not src.is_dir():
        return False
    shutil.rmtree(module_dir, ignore_errors=True)
    shutil.copytree(src, module_dir, dirs_exist_ok=True)
    shutil.rmtree(backup_root, ignore_errors=True)
    if log_lines is not None:
        log_lines.append(
            "⚠️ Rolled back src/modules/ after failed frontend build (panel dist was not replaced)."
        )
    return True


def _discard_frontend_module_backup(backup_root: Optional[Path]) -> None:
    if backup_root and backup_root.is_dir():
        shutil.rmtree(backup_root, ignore_errors=True)


def _install_frontend_module_tree(
    src_frontend: Path,
    dst_frontend: Path,
    pkg_id: str,
    log_lines: Optional[List[str]] = None,
) -> None:
    """Copy frontend module; on Desktop UI track preserve pilot windowMode / xterm files."""
    preserve_names = set(DESKTOP_UI_PRESERVE_FILES.get(pkg_id, ()))
    if _is_desktop_ui_track() and pkg_id == "appstore_manager" and _is_desktop_appstore_frontend(dst_frontend):
        preserve_names |= {"index.tsx", "i18n.ts", "types.ts", "utils.ts"}
    backups: Dict[str, str] = {}
    components_backup: Optional[Path] = None
    if _is_desktop_ui_track() and preserve_names and dst_frontend.is_dir():
        for name in preserve_names:
            path = dst_frontend / name
            if path.is_file():
                try:
                    backups[name] = path.read_text(encoding="utf-8")
                except OSError:
                    pass
        if pkg_id == "appstore_manager" and _is_desktop_appstore_frontend(dst_frontend):
            comp = dst_frontend / "components"
            if comp.is_dir():
                components_backup = get_copanel_home() / "tmp" / f"_preserve_{pkg_id}_components"
                if components_backup.exists():
                    shutil.rmtree(components_backup, ignore_errors=True)
                components_backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(comp, components_backup)
        if backups or components_backup:
            if log_lines is not None:
                kept = ", ".join(sorted(backups.keys()))
                if components_backup:
                    kept = f"{kept}, components/" if kept else "components/"
                log_lines.append(f"ℹ️ Desktop UI track — preserving {pkg_id}: {kept}")

    shutil.copytree(src_frontend, dst_frontend, dirs_exist_ok=True)

    for name, content in backups.items():
        (dst_frontend / name).write_text(content, encoding="utf-8")
    if components_backup and components_backup.is_dir():
        comp = dst_frontend / "components"
        if comp.exists():
            shutil.rmtree(comp, ignore_errors=True)
        shutil.copytree(components_backup, comp)
        shutil.rmtree(components_backup, ignore_errors=True)


def _ensure_frontend_npm_deps(frontend_dir: Path, log_lines: Optional[List[str]] = None) -> bool:
    if log_lines is not None:
        log_lines.append("Running npm install in frontend...")
    is_win = platform.system() == "Windows"
    for cmd in (["npm", "install"], ["npm", "install", "--legacy-peer-deps"]):
        proc = subprocess.run(
            cmd,
            cwd=str(frontend_dir),
            capture_output=True,
            text=True,
            timeout=600,
            shell=is_win,
        )
        if proc.returncode == 0:
            return True
        err = (proc.stderr or proc.stdout or "").strip()
        if log_lines is not None and err:
            log_lines.append(f"⚠️ {' '.join(cmd)} failed: {err[-400:]}")
    return False


def _clean_frontend_dist(frontend_dir: Path, log_lines: Optional[List[str]] = None) -> None:
    dist = frontend_dir / "dist"
    if dist.is_dir():
        if log_lines is not None:
            log_lines.append("Cleaning frontend dist/ before rebuild...")
        shutil.rmtree(dist, ignore_errors=True)


def _backup_frontend_dist(frontend_dir: Path) -> Optional[Path]:
    """Copy dist/ to a temp dir so a failed build can restore the live panel."""
    dist = frontend_dir / "dist"
    index = dist / "index.html"
    if not index.is_file():
        return None
    backup_root = Path(tempfile.mkdtemp(prefix="copanel-dist-backup-"))
    shutil.copytree(dist, backup_root / "dist", dirs_exist_ok=True)
    return backup_root


def _restore_frontend_dist(frontend_dir: Path, backup_root: Path, log_lines: Optional[List[str]] = None) -> bool:
    src = backup_root / "dist"
    if not (src / "index.html").is_file():
        return False
    dist = frontend_dir / "dist"
    shutil.rmtree(dist, ignore_errors=True)
    shutil.copytree(src, dist, dirs_exist_ok=True)
    if log_lines is not None:
        log_lines.append("⚠️ Build failed — restored previous frontend dist/ so the panel stays online.")
    return True


def _discard_frontend_dist_backup(backup_root: Optional[Path]) -> None:
    if backup_root and backup_root.is_dir():
        shutil.rmtree(backup_root, ignore_errors=True)


def _staging_dist_dir(frontend_dir: Path) -> Path:
    return frontend_dir / ".build-staging"


def _extension_artifacts_dir(pkg_id: str) -> Path:
    """Durable copy of AppStore extension files (survives dist/ rebuild swaps)."""
    return get_copanel_home() / "config" / "extension_artifacts" / pkg_id


def _backend_module_dir(pkg_id: str) -> Path:
    return get_copanel_home() / "backend" / "modules" / pkg_id


def _backend_module_installed(pkg_id: str) -> bool:
    return _backend_module_dir(pkg_id).is_dir()


def _prune_extension_artifact(pkg_id: str) -> None:
    artifact = _extension_artifacts_dir(pkg_id)
    if artifact.exists():
        shutil.rmtree(artifact, ignore_errors=True)


def _prune_orphan_extension(
    pkg_id: str,
    frontend_dir: Path,
    registry: Dict[str, Any],
    log_lines: Optional[List[str]] = None,
) -> None:
    """Drop registry entry and durable artifact when backend module is gone."""
    registry.pop(pkg_id, None)
    _prune_extension_artifact(pkg_id)
    dist_pkg = frontend_dir / "dist" / "extensions" / pkg_id
    if dist_pkg.exists():
        shutil.rmtree(dist_pkg, ignore_errors=True)
    if log_lines is not None:
        log_lines.append(
            f"⚠️ Extension «{pkg_id}» has no backend module — pruned orphan App Store artifact."
        )


def _cache_extension_artifact(pkg_id: str, src_extension: Path) -> None:
    dest = _extension_artifacts_dir(pkg_id)
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src_extension, dest)


def _restore_extensions_into_dist(frontend_dir: Path, log_lines: Optional[List[str]] = None) -> int:
    """Re-materialize registered extensions into dist/extensions/ after a rebuild.

    Prefer durable ``config/extension_artifacts/<id>/``; fall back to any leftover
    ``.dist-prev/extensions`` snapshot from the promote step.
    """
    registry = _load_extensions_registry()
    if not registry:
        return 0

    dist_ext = frontend_dir / "dist" / "extensions"
    dist_ext.mkdir(parents=True, exist_ok=True)
    prev_ext = frontend_dir / ".dist-prev" / "extensions"
    restored = 0
    registry_dirty = False

    for pkg_id in list(registry.keys()):
        if not isinstance(pkg_id, str) or not pkg_id.strip():
            continue
        if not _backend_module_installed(pkg_id):
            _prune_orphan_extension(pkg_id, frontend_dir, registry, log_lines)
            registry_dirty = True
            continue
        dest = dist_ext / pkg_id
        artifact = _extension_artifacts_dir(pkg_id)
        source = None
        if (artifact / "module.js").is_file() and (artifact / "manifest.json").is_file():
            source = artifact
        elif (
            (prev_ext / pkg_id / "module.js").is_file()
            and (prev_ext / pkg_id / "manifest.json").is_file()
        ):
            source = prev_ext / pkg_id
        if source is None:
            if log_lines is not None:
                log_lines.append(
                    f"⚠️ Extension «{pkg_id}» registered but artifact missing — reinstall from App Store."
                )
            continue
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        shutil.copytree(source, dest)
        restored += 1

    if registry_dirty:
        _save_extensions_registry(registry)
    _write_extensions_index(frontend_dir)
    if restored and log_lines is not None:
        log_lines.append(f"✓ Restored {restored} AppStore extension(s) into dist/extensions/.")
    return restored


def _promote_staging_dist(frontend_dir: Path, log_lines: Optional[List[str]] = None) -> bool:
    """Atomic swap: staging build → live dist/, preserving AppStore extensions."""
    staging = _staging_dist_dir(frontend_dir)
    if not (staging / "index.html").is_file():
        return False
    dist = frontend_dir / "dist"
    prev = frontend_dir / ".dist-prev"
    shutil.rmtree(prev, ignore_errors=True)
    if dist.exists():
        dist.rename(prev)
    staging.rename(dist)
    # Staging builds never include /extensions — restore from artifact cache / prev.
    try:
        _restore_extensions_into_dist(frontend_dir, log_lines)
    except Exception as exc:
        if log_lines is not None:
            log_lines.append(f"⚠️ Failed to restore AppStore extensions after promote: {exc}")
    shutil.rmtree(prev, ignore_errors=True)
    if log_lines is not None:
        log_lines.append("✓ Frontend dist promoted from staging (panel stayed online during build).")
    return True


def _extensions_registry_path() -> Path:
    return get_copanel_home() / "config" / "frontend_extensions.json"


def _load_extensions_registry() -> Dict[str, Any]:
    path = _extensions_registry_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_extensions_registry(registry: Dict[str, Any]) -> None:
    path = _extensions_registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(registry, indent=2) + "\n", encoding="utf-8")


def _write_extensions_index(frontend_dir: Path) -> None:
    registry = _load_extensions_registry()
    entries = []
    dist_ext = frontend_dir / "dist" / "extensions"
    stale_ids: List[str] = []
    for pkg_id, meta in sorted(registry.items()):
        if not isinstance(meta, dict):
            stale_ids.append(pkg_id)
            continue
        if not _backend_module_installed(pkg_id):
            stale_ids.append(pkg_id)
            continue
        module_js = dist_ext / pkg_id / "module.js"
        if not module_js.is_file():
            stale_ids.append(pkg_id)
            continue
        entries.append(
            {
                "id": pkg_id,
                "path": meta.get("path"),
                "name": meta.get("name"),
                "manifest_url": meta.get("manifest_url") or f"/extensions/{pkg_id}/manifest.json",
                "module_url": meta.get("module_url") or f"/extensions/{pkg_id}/module.js",
            }
        )
    if stale_ids:
        for pkg_id in stale_ids:
            registry.pop(pkg_id, None)
            _prune_extension_artifact(pkg_id)
        _save_extensions_registry(registry)
    ext_dir = dist_ext
    ext_dir.mkdir(parents=True, exist_ok=True)
    (ext_dir / "index.json").write_text(
        json.dumps({"extensions": entries}, indent=2) + "\n",
        encoding="utf-8",
    )


def _extension_runtime_ready(frontend_dir: Path) -> bool:
    """True when dist has an import map so /extensions/*/module.js can resolve react."""
    return _prebuilt_panel_dist_ready(frontend_dir / "dist")


def _prebuilt_panel_dist_ready(dist: Path) -> bool:
    """True when a panel dist/ has import map + React vendor chunks for runtime extensions."""
    index = dist / "index.html"
    if not index.is_file():
        return False
    try:
        html = index.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    has_map = 'type="importmap"' in html or (dist / "importmap.json").is_file()
    if not has_map:
        return False
    assets = dist / "assets"
    return assets.is_dir() and any(assets.glob("react-vendor*.js"))


def _is_prebuilt_extension_bundle_dir(bundle_dir: Path) -> bool:
    if not bundle_dir.is_dir():
        return False
    if not (bundle_dir / "manifest.json").is_file():
        return False
    return (bundle_dir / "module.js").is_file() or (bundle_dir / "index.js").is_file()


def _find_package_prebuilt_bundle_dir(extracted_dir: Path) -> Optional[Path]:
    """AppStore ZIP layout: frontend/dist/{manifest.json,module.js|index.js}."""
    dist = extracted_dir / "frontend" / "dist"
    if _is_prebuilt_extension_bundle_dir(dist):
        return dist
    return None


def _find_module_tree_prebuilt_dir(module_dir: Path) -> Optional[Path]:
    """Prebuilt bundle kept next to preserved module sources (install/upgrade)."""
    for name in ("dist", "prebuilt"):
        candidate = module_dir / name
        if _is_prebuilt_extension_bundle_dir(candidate):
            return candidate
    return None


NO_AVX_REBUILD_ERROR = (
    "This CPU cannot run Vite (no AVX). The package must ship a prebuilt frontend bundle "
    "(frontend/dist/manifest.json + module.js or index.js) with frontend_install=prebuilt, "
    "or an extension/ folder with frontend_install=extension. Local npm build was not started."
)


CORE_UI_FROM_PANEL_NOTE = (
    "core module on a CPU without AVX: installing backend only. The panel shell always "
    "uses the built-in UI for core modules (AppStore UI bundles are ignored for them), "
    "so the matching UI arrives with Panel Settings → Update."
)


def _is_core_module(pkg_id: str, project_root: Path, hint: Optional[bool] = None) -> bool:
    """True when ``pkg_id`` is a built-in CoPanel module.

    ``hint`` comes from the catalog (``is_core``). Without it, a module whose
    ``frontend/src/modules/<id>/config.ts`` is tracked by the panel's own git
    checkout is core (AppStore installs only add untracked files there).
    """
    if hint is not None:
        return bool(hint)
    rel = f"frontend/src/modules/{pkg_id}/config.ts"
    if not re.fullmatch(r"[A-Za-z0-9_\-]+", pkg_id or ""):
        return False
    if not (project_root / ".git").exists():
        return False
    try:
        proc = subprocess.run(
            ["git", "-C", str(project_root), "ls-files", "--error-unmatch", rel],
            capture_output=True,
            timeout=10,
            shell=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _coerce_frontend_install_for_cpu(mode: str, extracted_dir: Path) -> str:
    """On no-AVX hosts, never use rebuild — prefer prebuilt or fail clearly."""
    if not _cpu_lacks_avx():
        return mode
    if mode in ("extension", "none", "prebuilt"):
        return mode
    prebuilt = _find_package_prebuilt_bundle_dir(extracted_dir)
    if prebuilt is not None:
        return "prebuilt"
    if mode == "rebuild" and (extracted_dir / "extension" / "manifest.json").is_file():
        return "extension"
    raise ValueError(NO_AVX_REBUILD_ERROR)


def _warn_extension_importmap(frontend_dir: Path, log_lines: Optional[List[str]] = None) -> None:
    if _extension_runtime_ready(frontend_dir):
        return
    msg = (
        "⚠️ Panel frontend is missing React import map / vendor chunks — "
        "AppStore extensions may not appear until you upgrade CoPanel and rebuild the frontend "
        "(Settings → Upgrade, or install a rebuild package after updating panel source)."
    )
    if log_lines is not None:
        log_lines.append(msg)


def _stage_extension_bundle_dir(src_bundle: Path) -> Path:
    """Copy bundle to a temp dir, normalizing index.js → module.js for the runtime loader."""
    staging = Path(tempfile.mkdtemp(prefix="copanel-ext-bundle-"))
    shutil.copytree(src_bundle, staging, dirs_exist_ok=True)
    module_js = staging / "module.js"
    index_js = staging / "index.js"
    if not module_js.is_file() and index_js.is_file():
        shutil.copy2(index_js, module_js)
    return staging


def _install_frontend_extension(
    pkg_id: str,
    src_extension: Path,
    frontend_dir: Path,
    log_lines: Optional[List[str]] = None,
) -> None:
    manifest_src = src_extension / "manifest.json"
    if not manifest_src.is_file():
        raise ValueError(f"extension/manifest.json missing for {pkg_id}")
    if not (src_extension / "module.js").is_file() and not (src_extension / "index.js").is_file():
        raise ValueError(f"extension/module.js (or index.js) missing for {pkg_id}")

    staged = _stage_extension_bundle_dir(src_extension)
    try:
        dest = frontend_dir / "dist" / "extensions" / pkg_id
        if dest.exists():
            shutil.rmtree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(staged, dest, dirs_exist_ok=True)
    finally:
        shutil.rmtree(staged, ignore_errors=True)
    # Durable cache so later npm rebuilds (which replace dist/) keep extensions loadable.
    try:
        _cache_extension_artifact(pkg_id, dest)
    except Exception:
        pass

    manifest = json.loads(manifest_src.read_text(encoding="utf-8"))
    registry = _load_extensions_registry()
    registry[pkg_id] = {
        "id": pkg_id,
        "path": manifest.get("path"),
        "name": manifest.get("name") or pkg_id,
        "manifest_url": f"/extensions/{pkg_id}/manifest.json",
        "module_url": f"/extensions/{pkg_id}/module.js",
        "version": manifest.get("version"),
        "core_ui": manifest.get("core_ui"),
    }
    _save_extensions_registry(registry)
    _write_extensions_index(frontend_dir)
    if log_lines is not None:
        log_lines.append(f"✓ Extension installed to dist/extensions/{pkg_id}/ (no npm build).")



def _check_served_extension_version(pkg_id: str, version: str, frontend_dir: Path, log_lines: list) -> None:
    """Warn when the bundle nginx serves is not the version just installed."""
    served = frontend_dir / "dist" / "extensions" / pkg_id / "manifest.json"
    if not served.is_file():
        log_lines.append(f"⚠️ «{pkg_id}» — served extension manifest is missing at {served}")
        return
    try:
        served_version = str(json.loads(served.read_text(encoding="utf-8")).get("version") or "")
    except Exception as exc:
        log_lines.append(f"⚠️ «{pkg_id}» — could not read served extension manifest: {exc}")
        return
    backend_version = ""
    vf = _backend_module_dir(pkg_id) / "version.txt"
    if vf.is_file():
        backend_version = vf.read_text(encoding="utf-8").strip()
    if served_version and version and served_version != str(version):
        log_lines.append(
            f"⚠️ «{pkg_id}» — served UI version {served_version} != installed package {version} ({served})"
        )
    elif backend_version and served_version and backend_version != served_version:
        log_lines.append(
            f"⚠️ «{pkg_id}» — served UI version {served_version} != backend version {backend_version}"
        )
    else:
        log_lines.append(f"✓ «{pkg_id}» — served UI version {served_version or '?'} matches installed {version}")

def _install_frontend_prebuilt(
    pkg_id: str,
    src_bundle: Path,
    frontend_dir: Path,
    log_lines: Optional[List[str]] = None,
) -> None:
    """Install AppStore frontend/dist prebuilt ESM bundle as a runtime extension."""
    if not _is_prebuilt_extension_bundle_dir(src_bundle):
        raise ValueError(
            f"frontend/dist must contain manifest.json and module.js (or index.js) for {pkg_id}"
        )
    _install_frontend_extension(pkg_id, src_bundle, frontend_dir, log_lines)
    if log_lines is not None:
        log_lines.append(f"✓ Prebuilt frontend bundle registered for «{pkg_id}» (no npm build).")


def register_preserved_prebuilt_extensions(
    frontend_dir: Path,
    preserved_module_ids: List[str],
    log_lines: Optional[List[str]] = None,
) -> int:
    """no-AVX install: restore cached extensions and register preserved modules' prebuilt dirs."""
    registered = _restore_extensions_into_dist(frontend_dir, log_lines)
    modules_root = frontend_dir / "src" / "modules"
    registry = _load_extensions_registry()
    for pkg_id in preserved_module_ids:
        if not pkg_id or pkg_id in registry:
            continue
        module_dir = modules_root / pkg_id
        bundle_dir = _find_module_tree_prebuilt_dir(module_dir)
        if bundle_dir is None:
            if log_lines is not None:
                log_lines.append(
                    f"⚠️ Preserved module «{pkg_id}» has no frontend/dist or frontend/prebuilt bundle — "
                    "reinstall from App Store with frontend_install=prebuilt on this CPU."
                )
            continue
        try:
            _install_frontend_prebuilt(pkg_id, bundle_dir, frontend_dir, log_lines)
            registered += 1
        except Exception as exc:
            if log_lines is not None:
                log_lines.append(f"⚠️ Could not register prebuilt UI for «{pkg_id}»: {exc}")
    return registered


def _remove_extension_install(pkg_id: str, frontend_dir: Path, log_lines: Optional[List[str]] = None) -> bool:
    dest = frontend_dir / "dist" / "extensions" / pkg_id
    removed = False
    if dest.exists():
        shutil.rmtree(dest)
        removed = True
    artifact = _extension_artifacts_dir(pkg_id)
    if artifact.exists():
        shutil.rmtree(artifact, ignore_errors=True)
        removed = True
    registry = _load_extensions_registry()
    if pkg_id in registry:
        del registry[pkg_id]
        _save_extensions_registry(registry)
        removed = True
    if removed:
        _write_extensions_index(frontend_dir)
        if log_lines is not None:
            log_lines.append(f"Removed extension dist/extensions/{pkg_id}/")
    return removed


def _normalize_frontend_install(
    frontend_install: Optional[str],
    extracted_dir: Path,
    *,
    auto_detect: bool = False,
) -> str:
    mode = (frontend_install or "").strip().lower()
    if not mode and auto_detect:
        if _find_package_prebuilt_bundle_dir(extracted_dir) is not None:
            return "prebuilt"
        if (extracted_dir / "extension" / "manifest.json").is_file():
            return "extension"
        if (extracted_dir / "frontend").is_dir():
            return "rebuild"
        return "none"
    if not mode:
        mode = "rebuild"
    if mode not in ("rebuild", "extension", "prebuilt", "none"):
        mode = "rebuild"
    if mode == "extension" and not (extracted_dir / "extension" / "manifest.json").is_file():
        raise ValueError("ZIP missing extension/manifest.json but frontend_install=extension")
    if mode == "prebuilt" and _find_package_prebuilt_bundle_dir(extracted_dir) is None:
        raise ValueError(
            "ZIP missing frontend/dist/manifest.json + module.js (or index.js) but frontend_install=prebuilt"
        )
    return _coerce_frontend_install_for_cpu(mode, extracted_dir)


def _should_run_npm_install(frontend_dir: Path) -> bool:
    import os

    if os.environ.get("COPANEL_FORCE_NPM_INSTALL", "").strip().lower() in ("1", "true", "yes"):
        return True
    node_modules = frontend_dir / "node_modules"
    if not node_modules.is_dir():
        return True
    pkg = frontend_dir / "package.json"
    if not pkg.is_file():
        return False
    lock = frontend_dir / "package-lock.json"
    pkg_mtime = pkg.stat().st_mtime
    lock_mtime = lock.stat().st_mtime if lock.is_file() else pkg_mtime
    nm_mtime = node_modules.stat().st_mtime
    if pkg_mtime > nm_mtime or lock_mtime > nm_mtime:
        return True
    if _cpu_lacks_avx() and not _frontend_wasm_ready(frontend_dir):
        return True
    return False


def _prepare_frontend_for_build(frontend_dir: Path, log_lines: Optional[List[str]] = None) -> None:
    """Staging build prep — never wipe live dist/ before success."""
    if _cpu_lacks_avx():
        _ensure_modern_npm(log_lines)
        _maybe_apply_rollup_wasm_override(frontend_dir, log_lines)
    else:
        _strip_wasm_overrides(frontend_dir, log_lines)
    staging = _staging_dist_dir(frontend_dir)
    shutil.rmtree(staging, ignore_errors=True)
    vite_cache = frontend_dir / "node_modules" / ".vite"
    if vite_cache.is_dir():
        if log_lines is not None:
            log_lines.append("Cleaning Vite cache...")
        shutil.rmtree(vite_cache, ignore_errors=True)


def _npm_major_version() -> int:
    try:
        proc = subprocess.run(["npm", "-v"], capture_output=True, text=True, timeout=30)
        major = (proc.stdout or "").strip().split(".")[0]
        return int(major) if major.isdigit() else 0
    except Exception:
        return 0


def _ensure_modern_npm(log_lines: Optional[List[str]] = None) -> None:
    if _npm_major_version() >= 10:
        return
    if log_lines is not None:
        log_lines.append("Upgrading npm to >= 10 (required for Rollup WASM overrides)...")
    proc = subprocess.run(
        ["npm", "install", "-g", "npm@10"],
        capture_output=True,
        text=True,
        timeout=180,
    )
    if proc.returncode != 0 and log_lines is not None:
        log_lines.append("⚠️ npm upgrade failed — WASM override path may break on no-AVX hosts.")


def _strip_wasm_overrides(frontend_dir: Path, log_lines: Optional[List[str]] = None) -> bool:
    pkg_path = frontend_dir / "package.json"
    if not pkg_path.is_file():
        return False
    try:
        data = json.loads(pkg_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    overrides = data.get("overrides")
    if not isinstance(overrides, dict):
        return False
    rollup = str(overrides.get("rollup") or "")
    esbuild = str(overrides.get("esbuild") or "")
    if "wasm" not in rollup.lower() and "wasm" not in esbuild.lower():
        return False
    overrides.pop("rollup", None)
    overrides.pop("esbuild", None)
    if not overrides:
        data.pop("overrides", None)
    pkg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    if log_lines is not None:
        log_lines.append("Removed WASM overrides (CPU has AVX — native esbuild/rollup).")
    return True


def _run_frontend_node_script(
    frontend_dir: Path,
    script_rel: str,
    args: List[str],
    *,
    timeout: int = 120,
) -> subprocess.CompletedProcess:
    script = frontend_dir / script_rel
    return subprocess.run(
        ["node", str(script), *args],
        cwd=str(frontend_dir),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _frontend_wasm_ready(frontend_dir: Path) -> bool:
    """True when node_modules resolves esbuild-wasm + @rollup/wasm-node (no native @esbuild / rollup-linux-*)."""
    script = frontend_dir / "scripts" / "wasm-toolchain.mjs"
    if not script.is_file():
        return False
    proc = _run_frontend_node_script(frontend_dir, "scripts/wasm-toolchain.mjs", ["verify"])
    return proc.returncode == 0


def _log_wasm_toolchain_report(frontend_dir: Path, log_lines: Optional[List[str]]) -> None:
    if log_lines is None:
        return
    proc = _run_frontend_node_script(frontend_dir, "scripts/wasm-toolchain.mjs", ["report"])
    text = (proc.stdout or proc.stderr or "").strip()
    if text:
        for line in text.splitlines():
            log_lines.append(f"ℹ️ {line}")


def _npm_ls_rollup_esbuild(frontend_dir: Path, log_lines: Optional[List[str]] = None) -> None:
    proc = subprocess.run(
        ["npm", "ls", "rollup", "esbuild", "esbuild-wasm", "@rollup/wasm-node", "--depth=1"],
        cwd=str(frontend_dir),
        capture_output=True,
        text=True,
        timeout=120,
    )
    blob = (proc.stdout or proc.stderr or "").strip()
    if log_lines is not None and blob:
        log_lines.append("npm ls (rollup/esbuild):")
        for line in blob.splitlines()[:40]:
            log_lines.append(f"  {line}")


def _ensure_frontend_wasm_toolchain(
    frontend_dir: Path,
    log_lines: Optional[List[str]] = None,
    *,
    force_reinstall: bool = False,
) -> bool:
    """
    Install esbuild-wasm + @rollup/wasm-node and swap onto disk.

    package.json overrides do not replace packages pinned in package-lock.json;
    npm may still install native rollup/esbuild and only mark them overridden in npm ls.
    """
    if not _cpu_lacks_avx():
        return False
    pkg_path = frontend_dir / "package.json"
    if not pkg_path.is_file():
        return False
    wasm_script = frontend_dir / "scripts" / "wasm-toolchain.mjs"
    if not wasm_script.is_file():
        if log_lines is not None:
            log_lines.append("❌ Missing frontend/scripts/wasm-toolchain.mjs")
        return False

    _ensure_modern_npm(log_lines)
    _strip_wasm_overrides(frontend_dir, log_lines)

    if not force_reinstall and _frontend_wasm_ready(frontend_dir):
        if log_lines is not None:
            log_lines.append("ℹ️ CPU without AVX — WASM esbuild/Rollup already active.")
        _log_wasm_toolchain_report(frontend_dir, log_lines)
        return False

    if log_lines is not None:
        log_lines.append(
            "ℹ️ CPU without AVX — installing esbuild-wasm + @rollup/wasm-node "
            "(disk swap; package-lock keeps native pins without this step)..."
        )

    node_modules = frontend_dir / "node_modules"
    if force_reinstall and node_modules.is_dir():
        shutil.rmtree(node_modules, ignore_errors=True)

    if not node_modules.is_dir() or force_reinstall:
        if not _ensure_frontend_npm_deps(frontend_dir, log_lines):
            if log_lines is not None:
                log_lines.append("❌ npm install failed before WASM toolchain swap.")
            return False

    wasm_install = subprocess.run(
        [
            "npm",
            "install",
            "--no-save",
            "--legacy-peer-deps",
            f"esbuild-wasm@{ESBUILD_WASM_VERSION}",
            f"@rollup/wasm-node@{ROLLUP_WASM_VERSION}",
        ],
        cwd=str(frontend_dir),
        capture_output=True,
        text=True,
        timeout=600,
    )
    if wasm_install.returncode != 0:
        err = (wasm_install.stderr or wasm_install.stdout or "").strip()
        if log_lines is not None:
            log_lines.append(f"❌ Could not install esbuild-wasm / @rollup/wasm-node: {err[-500:]}")
        return False

    swap = _run_frontend_node_script(frontend_dir, "scripts/wasm-toolchain.mjs", ["install"], timeout=180)
    if swap.returncode != 0:
        err = (swap.stderr or swap.stdout or "").strip()
        if log_lines is not None:
            log_lines.append(f"❌ WASM toolchain swap failed: {err[-500:]}")
        return False

    _npm_ls_rollup_esbuild(frontend_dir, log_lines)
    _log_wasm_toolchain_report(frontend_dir, log_lines)

    if not _frontend_wasm_ready(frontend_dir):
        if log_lines is not None:
            log_lines.append(
                "❌ esbuild/rollup are still native binaries after WASM install — "
                "this CPU cannot run Vite safely."
            )
        return False
    if log_lines is not None:
        log_lines.append("✓ Using WASM esbuild and Rollup (native optional packages removed).")
    return True


def _maybe_apply_rollup_wasm_override(
    frontend_dir: Path,
    log_lines: Optional[List[str]] = None,
    *,
    force_reinstall: bool = False,
) -> bool:
    """Ensure WASM Rollup/esbuild on no-AVX (same strategy as scripts/install.sh)."""
    return _ensure_frontend_wasm_toolchain(frontend_dir, log_lines, force_reinstall=force_reinstall)


def _prefer_serial_vite_build() -> bool:
    """Use serial chunk rendering (maxParallelFileOps=1) to avoid Rollup native crashes."""
    import os

    flag = os.environ.get("VITE_BUILD_SERIAL", "").strip().lower()
    if flag in ("1", "true", "yes"):
        return True
    if flag in ("0", "false", "no"):
        return False
    return _cpu_lacks_avx()


def _frontend_build_env(*, serial: bool = False) -> dict:
    """Env for npm/vite. *serial* enables VITE_BUILD_LOW_MEMORY (serial Rollup file ops + smaller heap)."""
    import os

    env = os.environ.copy()
    if _cpu_lacks_avx():
        heap = str(_noavx_node_heap_mb())
        env["COPANEL_NOAVX"] = "1"
        env["VITE_BUILD_LOW_MEMORY"] = "1"
        serial = True
    else:
        heap = "2048" if serial else "1536"
    extra = f"--max-old-space-size={heap}"
    existing = env.get("NODE_OPTIONS", "").strip()
    env["NODE_OPTIONS"] = f"{existing} {extra}".strip() if existing else extra
    if serial:
        env["VITE_BUILD_LOW_MEMORY"] = "1"
    return env


def _frontend_build_cmd(frontend_dir: Path) -> list:
    """Skip tsc during AppStore install when script exists; else run vite directly."""
    pkg = frontend_dir / "package.json"
    if pkg.is_file():
        try:
            data = json.loads(pkg.read_text(encoding="utf-8"))
            scripts = data.get("scripts") or {}
            if "build:appstore" in scripts:
                return ["npm", "run", "build:appstore"]
        except Exception:
            pass
    return ["npx", "vite", "build"]


def _log_blob(log_lines: Optional[List[str]]) -> str:
    return " ".join(log_lines or []).lower()


def _is_segfault_build_failure(return_code: int, log_lines: Optional[List[str]] = None) -> bool:
    if return_code == 139:
        return True
    return "segmentation fault" in _log_blob(log_lines)


def _is_oom_build_failure(return_code: int, log_lines: Optional[List[str]] = None) -> bool:
    if return_code == 137:
        return True
    blob = _log_blob(log_lines)
    return "heap out of memory" in blob or "javascript heap" in blob


def _is_wasm_render_build_failure(return_code: int, log_lines: Optional[List[str]] = None) -> bool:
    from core.noavx_build import is_wasm_render_failure

    return is_wasm_render_failure(return_code, _log_blob(log_lines))


def _is_retriable_build_failure(return_code: int, log_lines: Optional[List[str]] = None) -> bool:
    return (
        _is_segfault_build_failure(return_code, log_lines)
        or _is_oom_build_failure(return_code, log_lines)
        or _is_wasm_render_build_failure(return_code, log_lines)
    )


def _build_failure_hint(return_code: int, log_lines: Optional[List[str]]) -> str:
    if _is_wasm_render_build_failure(return_code, log_lines):
        return (
            "💡 esbuild-wasm crashed during Vite render (SIGPIPE/SIGSEGV). "
            "CoPanel retries with COPANEL_NOAVX=1 (no esbuild minify). "
            "Ensure swap is available and re-run the build."
        )
    if _is_segfault_build_failure(return_code, log_lines):
        return (
            "💡 Native esbuild/Rollup crash (exit 139) on a CPU without AVX. "
            "Lockfile overrides alone leave @rollup/rollup-linux-* installed. "
            "Run: cd /opt/copanel/frontend && npm install --no-save esbuild-wasm@0.21.5 "
            "@rollup/wasm-node@4.60.2 && node scripts/wasm-toolchain.mjs install && "
            "node scripts/wasm-toolchain.mjs verify"
        )
    if _is_oom_build_failure(return_code, log_lines):
        return (
            "💡 Out of memory during build. Add swap (e.g. 2G), then: "
            "cd /opt/copanel/frontend && NODE_OPTIONS='--max-old-space-size=2048' "
            "VITE_BUILD_LOW_MEMORY=1 npm run build:appstore"
        )
    return ""


def _run_frontend_build_once(frontend_dir: Path, *, serial: bool = False) -> tuple:
    """Run one frontend build attempt. Returns (return_code, output_lines)."""
    is_win = platform.system() == "Windows"
    lines: List[str] = []
    env = _frontend_build_env(serial=serial)
    env["VITE_BUILD_OUTDIR"] = str(_staging_dist_dir(frontend_dir))

    build_cmd: List[str]
    if _cpu_lacks_avx() and not is_win:
        report = _run_frontend_node_script(frontend_dir, "scripts/wasm-toolchain.mjs", ["report"])
        if report.stdout:
            lines.append("Toolchain: " + report.stdout.strip().replace("\n", " | "))
        preload = frontend_dir / "scripts" / "preload-esbuild-wasm.mjs"
        vite_bin = frontend_dir / "node_modules" / "vite" / "bin" / "vite.js"
        if preload.is_file() and vite_bin.is_file():
            env["VITE_BUILD_LOW_MEMORY"] = "1"
            node_opts = env.get("NODE_OPTIONS", "").strip()
            import_flag = f"--import {preload.resolve()}"
            env["NODE_OPTIONS"] = f"{node_opts} {import_flag}".strip() if node_opts else import_flag
            build_cmd = ["node", str(vite_bin), "build"]
        else:
            build_cmd = _frontend_build_cmd(frontend_dir)
    else:
        build_cmd = _frontend_build_cmd(frontend_dir)

    try:
        process = subprocess.Popen(
            build_cmd,
            cwd=str(frontend_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            shell=is_win,
            bufsize=1,
            env=env,
        )
        while True:
            line = process.stdout.readline()
            if not line and process.poll() is not None:
                break
            if line:
                stripped = line.strip()
                if stripped:
                    lines.append(stripped)
        return process.wait(), lines
    except Exception as e:
        return -1, [str(e)]


def _run_frontend_build_with_retry(frontend_dir: Path) -> tuple:
    """Build frontend into staging; promote to dist/ only on success."""
    lines: List[str] = []
    if _cpu_lacks_avx():
        return 1, [f"❌ {NO_AVX_REBUILD_ERROR}"]
    missing = [tool for tool in ("node", "npm") if not shutil.which(tool)]
    if missing:
        return 1, [
            "❌ Cannot build the panel UI: " + " and ".join(missing) + " not found on this server. "
            "Install Node.js (which includes npm), then reinstall this module from the App Store. "
            "The new module UI is not shown until the frontend is rebuilt."
        ]
    try:
        _prepare_frontend_for_build(frontend_dir, lines)
        serial_first = _prefer_serial_vite_build()

        if serial_first:
            _maybe_apply_rollup_wasm_override(frontend_dir, lines)
            lines.append(
                "ℹ️ CPU without AVX — using Rollup WASM (when available) + serial Vite build."
            )
        elif _should_run_npm_install(frontend_dir):
            lines.append("Running npm install in frontend...")
            if not _ensure_frontend_npm_deps(frontend_dir, lines):
                lines.append("⚠️ npm install failed — continuing build attempt anyway.")

        return_code = -1
        max_attempts = 3
        for attempt in range(max_attempts):
            if attempt == 1:
                if _is_wasm_render_build_failure(return_code, lines):
                    lines.append(
                        "⚠️ esbuild-wasm render/minify failure — retrying with COPANEL_NOAVX conservative Vite settings..."
                    )
                    vite_cache = frontend_dir / "node_modules" / ".vite"
                    shutil.rmtree(vite_cache, ignore_errors=True)
                elif _is_segfault_build_failure(return_code, lines):
                    if _maybe_apply_rollup_wasm_override(frontend_dir, lines, force_reinstall=True):
                        lines.append("⚠️ Segfault (exit 139) — reinstalled WASM esbuild/Rollup, retrying...")
                    else:
                        lines.append("⚠️ Segfault (exit 139) — retrying with serial chunk rendering...")
                elif _is_oom_build_failure(return_code, lines):
                    lines.append("⚠️ Build OOM (exit 137) — retrying with reduced memory settings...")
                elif not _is_retriable_build_failure(return_code, lines):
                    break
            elif attempt == 2:
                if not _is_retriable_build_failure(return_code, lines):
                    break
                _maybe_apply_rollup_wasm_override(frontend_dir, lines, force_reinstall=True)
                lines.append("⚠️ Final build retry (serial + WASM toolchain reinstall)...")

            use_serial = serial_first or attempt > 0
            attempt_code, attempt_lines = _run_frontend_build_once(frontend_dir, serial=use_serial)
            lines.extend(attempt_lines)
            return_code = attempt_code
            staging_index = _staging_dist_dir(frontend_dir) / "index.html"
            if return_code == 0 and staging_index.is_file():
                _promote_staging_dist(frontend_dir, lines)
                return 0, lines
            if return_code == 0:
                return_code = 1
                lines.append("❌ Build exited 0 but staging index.html missing.")

        if return_code != 0:
            shutil.rmtree(_staging_dist_dir(frontend_dir), ignore_errors=True)
            lines.append(
                "💡 Live panel dist/ was not replaced (staging build failed). Fix errors and retry."
            )
        return return_code, lines
    except Exception as exc:
        shutil.rmtree(_staging_dist_dir(frontend_dir), ignore_errors=True)
        return -1, lines + [str(exc)]


def _run_frontend_build_sync() -> tuple:
    """Run npm build in CoPanel frontend. Returns (success: bool, error_snippet: str)."""
    frontend_dir = get_copanel_home() / "frontend"
    if not (frontend_dir / "package.json").exists():
        return True, ""
    return_code, lines = _run_frontend_build_with_retry(frontend_dir)
    if return_code == 0:
        return True, ""
    tail = "\n".join(lines).strip()
    if len(tail) > 1500:
        tail = tail[-1500:]
    return False, tail or f"exit code {return_code}"

def get_local_version(pkg_id: str, modules_dir: Path) -> str:
    # 1. Check version.txt inside backend module directory first
    version_file = modules_dir / pkg_id / "version.txt"
    if version_file.exists():
        try:
            raw = version_file.read_text(encoding="utf-8").strip()
            if raw:
                return normalize_version(raw)
        except Exception:
            pass

    # 2. installed_packages.json under CoPanel config
    possible_installed_files = [
        get_copanel_home() / "config" / "installed_packages.json",
    ]
    for installed_file in possible_installed_files:
        if installed_file.exists():
            try:
                with open(installed_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict) and pkg_id in data:
                        val = data[pkg_id]
                        if isinstance(val, dict) and val.get("version") is not None:
                            return normalize_version(str(val["version"]))
                        return normalize_version(str(val))
            except Exception:
                pass

    # 3. Fall back to core package hardcoded version
    if pkg_id in CORE_PACKAGE_VERSIONS:
        return normalize_version(CORE_PACKAGE_VERSIONS[pkg_id])

    # 4. Default fallback
    return normalize_version("1.0.0")


def save_local_version(pkg_id: str, version: str):
    ver = normalize_version(version)
    home = get_copanel_home()
    modules_dir = home / "backend" / "modules"
    try:
        vfile = modules_dir / pkg_id / "version.txt"
        vfile.parent.mkdir(parents=True, exist_ok=True)
        vfile.write_text(ver, encoding="utf-8")
    except Exception:
        pass

    for cfg_dir in [home / "config"]:
        try:
            cfg_dir.mkdir(parents=True, exist_ok=True)
            installed_file = cfg_dir / "installed_packages.json"
            data = {}
            if installed_file.exists():
                try:
                    with open(installed_file, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        if not isinstance(data, dict):
                            data = {}
                except Exception:
                    pass
            data[pkg_id] = ver
            with open(installed_file, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=4)
        except Exception:
            pass


APT_YUM_MAPPING = {
    "redis": {"apt": "redis-server", "yum": "redis"},
    "nginx": {"apt": "nginx", "yum": "nginx"},
    "mariadb": {"apt": "mariadb-server", "yum": "mariadb-server"},
    "mysql": {"apt": "mysql-server", "yum": "mysql-community-server"},
    "postgresql": {"apt": "postgresql", "yum": "postgresql-server"},
    "memcached": {"apt": "memcached", "yum": "memcached"},
}


DEPENDENCY_PACKAGES = {
    "module_redis": {"id": "redis", "apt": "redis-server", "yum": "redis"},
    "module_cron": {"id": "memcached", "apt": "memcached", "yum": "memcached"},
    "web_manager": {"id": "nginx", "apt": "nginx", "yum": "nginx"},
    "database_manager": {"id": "mariadb", "apt": "mariadb-server", "yum": "mariadb-server"},
}

PIP_PACKAGES_BY_MODULE: Dict[str, List[str]] = {
    "webdav": ["wsgidav==4.3.3", "cheroot==10.0.1"],
    "cloudflare_ddns": ["httpx==0.27.0"],
    "download_manager": ["yt-dlp"],
    "audio_station": ["mutagen==1.47.0"],
    "web_browser": ["playwright==1.49.1"],
}


def _detect_pkg_manager() -> str:
    if shutil.which("apt-get"):
        return "apt"
    if shutil.which("yum"):
        return "yum"
    return ""


def _is_pkg_installed(pkg_manager: str, pkg_name: str) -> bool:
    try:
        if pkg_manager == "apt" and shutil.which("dpkg-query"):
            res = subprocess.run(
                ["dpkg-query", "-W", "-f=${Status}", pkg_name],
                shell=False,
                capture_output=True,
                text=True,
            )
            return "install ok installed" in (res.stdout or "")
        if pkg_manager == "yum" and shutil.which("rpm"):
            res = subprocess.run(["rpm", "-q", pkg_name], shell=False, capture_output=True, text=True)
            return res.returncode == 0
    except Exception:
        return False
    return False


def _is_apt_lock_error(text: str) -> bool:
    lower = (text or "").lower()
    return (
        "lock-frontend" in lower
        or "could not get lock" in lower
        or "unable to acquire the dpkg" in lower
        or "dpkg was interrupted" in lower
    )


def _apt_argv(*args: str) -> List[str]:
    """argv for apt-get (never a shell string). Root runs it directly."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return ["apt-get", *args]
    return ["sudo", "-n", "DEBIAN_FRONTEND=noninteractive", "apt-get", *args]


def _run_apt(*args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
    return subprocess.run(_apt_argv(*args), capture_output=True, text=True, env=env, timeout=1800)


def _apt_install_packages(pkg_names: list, max_retries: int = 8, retry_delay: int = 8) -> dict:
    """Install multiple Debian packages in one apt-get invocation (avoids dpkg lock races)."""
    try:
        names = validate_system_packages([p for p in pkg_names if p])
    except PackageIntegrityError as exc:
        return {"ok": False, "message": str(exc)}
    if not names:
        return {"ok": True, "message": "No packages to install."}

    last_err = ""
    for attempt in range(max_retries):
        if attempt > 0:
            time.sleep(retry_delay)
        res = _run_apt("install", "-y", "--", *names)
        out = (res.stderr or res.stdout or "").strip()
        if res.returncode == 0:
            return {"ok": True, "message": out}
        last_err = out

        # If the local package index is outdated, we might get 404s. Auto-update and retry immediately.
        if "404 Not Found" in out or "Unable to fetch some archives" in out:
            _run_apt("update")
            res = _run_apt("install", "-y", "--", *names)
            out = (res.stderr or res.stdout or "").strip()
            if res.returncode == 0:
                return {"ok": True, "message": out}
            last_err = out

        if not _is_apt_lock_error(out):
            break
    return {"ok": False, "message": last_err or "apt-get install failed"}


def _install_system_dependencies(deps: list, is_windows: bool) -> list:
    """Install module system dependencies sequentially; batch apt packages to avoid lock contention."""
    if not deps:
        return []
    if is_windows:
        return [_install_system_dependency(dep, True) for dep in deps]

    pkg_manager = _detect_pkg_manager()
    if not pkg_manager:
        return [
            {"id": dep.get("id", "unknown"), "ok": False, "message": "No supported package manager found (apt/yum)."}
            for dep in deps
        ]

    results: list = []
    pending: list = []

    for dep in deps:
        dep_id = dep.get("id", "unknown")
        target_pkg = dep.get("apt") if pkg_manager == "apt" else dep.get("yum")
        if not target_pkg:
            results.append({"id": dep_id, "ok": False, "message": f"No package mapping for {pkg_manager}."})
            continue
        if _is_pkg_installed(pkg_manager, target_pkg):
            results.append({
                "id": dep_id,
                "ok": True,
                "message": f"Dependency '{dep_id}' already installed ({target_pkg}).",
            })
        else:
            pending.append((dep_id, target_pkg, dep))

    if not pending:
        return results

    if pkg_manager == "apt":
        batch = _apt_install_packages([t[1] for t in pending])
        for dep_id, target_pkg, _dep in pending:
            if batch.get("ok") and _is_pkg_installed(pkg_manager, target_pkg):
                results.append({
                    "id": dep_id,
                    "ok": True,
                    "message": f"Installed dependency '{dep_id}' ({target_pkg}).",
                })
            elif batch.get("ok"):
                results.append({
                    "id": dep_id,
                    "ok": False,
                    "message": f"Install command ran but package '{target_pkg}' is still missing.",
                })
            else:
                results.append({"id": dep_id, "ok": False, "message": batch.get("message") or f"Failed to install {target_pkg}."})
        return results

    for _dep_id, _target_pkg, dep in pending:
        results.append(_install_system_dependency(dep, False))
    return results


def _resolve_pip_bin() -> Optional[str]:
    home = get_copanel_home()
    for candidate in (
        home / "venv" / "bin" / "pip",
        home / "venv" / "bin" / "pip3",
        Path("/opt/copanel/venv/bin/pip"),
        Path("/opt/copanel/venv/bin/pip3"),
    ):
        if candidate.is_file():
            return str(candidate)
    return shutil.which("pip3") or shutil.which("pip")


def _is_pip_package_installed(pip_bin: str, package_name: str) -> bool:
    try:
        proc = subprocess.run(
            [pip_bin, "show", package_name],
            capture_output=True,
            text=True,
            timeout=30,
        )
        return proc.returncode == 0
    except Exception:
        return False


def _install_pip_packages(packages: List[str], is_windows: bool) -> List[Dict[str, Any]]:
    if not packages:
        return []
    if is_windows:
        return [
            {"package": pkg, "ok": True, "message": f"Skipping pip install of '{pkg}' on Windows."}
            for pkg in packages
        ]

    try:
        packages = validate_pip_specs(packages)
    except PackageIntegrityError as exc:
        return [{"package": "pip", "ok": False, "message": str(exc)}]
    pip_bin = _resolve_pip_bin()
    if not pip_bin:
        return [{"package": "pip", "ok": False, "message": "pip not found in CoPanel venv."}]

    results: List[Dict[str, Any]] = []
    to_install: List[str] = []
    for pkg in packages:
        if not isinstance(pkg, str) or not pkg.strip():
            continue
        spec = pkg.strip()
        name = re.split(r"[=<>!~\[,]", spec, maxsplit=1)[0]
        if _is_pip_package_installed(pip_bin, name):
            results.append({"package": name, "ok": True, "message": f"Python package '{name}' already installed."})
        else:
            to_install.append(spec)

    if to_install:
        proc = subprocess.run(
            [pip_bin, "install", "--disable-pip-version-check", "-q", *to_install],
            capture_output=True,
            text=True,
            timeout=300,
        )
        out = (proc.stderr or proc.stdout or "").strip()
        if proc.returncode == 0:
            for spec in to_install:
                name = spec.split("==")[0].split("[")[0]
                results.append({"package": name, "ok": True, "message": f"Installed Python package '{name}'."})
        else:
            for spec in to_install:
                name = spec.split("==")[0].split("[")[0]
                results.append({
                    "package": name,
                    "ok": False,
                    "message": out or f"pip install failed for {name}.",
                })

    return results


def _install_system_dependency(dep: dict, is_windows: bool) -> dict:
    dep_id = dep.get("id", "unknown")
    if is_windows:
        return {"id": dep_id, "ok": True, "message": f"Skipping Linux system package '{dep_id}' on Windows."}

    pkg_manager = _detect_pkg_manager()
    if not pkg_manager:
        return {"id": dep_id, "ok": False, "message": "No supported package manager found (apt/yum)."}

    target_pkg = dep.get("apt") if pkg_manager == "apt" else dep.get("yum")
    if not target_pkg:
        return {"id": dep_id, "ok": False, "message": f"No package mapping for {pkg_manager}."}

    if _is_pkg_installed(pkg_manager, target_pkg):
        return {"id": dep_id, "ok": True, "message": f"Dependency '{dep_id}' already installed ({target_pkg})."}

    try:
        target_pkg = validate_system_packages([target_pkg])[0]
    except PackageIntegrityError as exc:
        return {"id": dep_id, "ok": False, "message": str(exc)}
    if pkg_manager == "apt":
        res = _run_apt("install", "-y", "--", target_pkg)
        out = (res.stderr or res.stdout or "").strip()
        if res.returncode != 0 and ("404 Not Found" in out or "Unable to fetch some archives" in out):
            _run_apt("update")
            res = _run_apt("install", "-y", "--", target_pkg)
    else:
        res = subprocess.run(["sudo", "-n", "yum", "install", "-y", "--", target_pkg], shell=False, capture_output=True, text=True)

    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        return {"id": dep_id, "ok": False, "message": detail or f"Failed to install {target_pkg}."}

    if _is_pkg_installed(pkg_manager, target_pkg):
        return {"id": dep_id, "ok": True, "message": f"Installed dependency '{dep_id}' ({target_pkg})."}
    return {"id": dep_id, "ok": False, "message": f"Install command ran but package '{target_pkg}' is still missing."}


def _collect_package_deps(
    pkg_id: str,
    system_packages: Optional[list],
    pip_packages: Optional[list],
) -> tuple:
    """Return (system_deps, pip_specs) for a catalog package."""
    deps: List[dict] = []
    if isinstance(system_packages, list) and system_packages:
        for sp in system_packages:
            if isinstance(sp, str):
                mapping = APT_YUM_MAPPING.get(sp.lower(), {"apt": sp.lower(), "yum": sp.lower()})
                deps.append({"id": sp, "apt": mapping.get("apt", sp), "yum": mapping.get("yum", sp)})
    else:
        dep = DEPENDENCY_PACKAGES.get(pkg_id)
        if dep:
            deps.append(dep)

    pip_specs: List[str] = []
    if isinstance(pip_packages, list) and pip_packages:
        pip_specs = [p for p in pip_packages if isinstance(p, str) and p.strip()]
    elif pkg_id in PIP_PACKAGES_BY_MODULE:
        pip_specs = list(PIP_PACKAGES_BY_MODULE[pkg_id])
    return deps, pip_specs


def _resolve_install_paths(project_root: Path) -> tuple:
    """Return (dst_backend_parent, frontend_cwd) — dst paths are built per pkg_id."""
    if Path("/opt/copanel").exists():
        return Path("/opt/copanel/backend/modules"), Path("/opt/copanel/frontend")
    return project_root / "backend" / "modules", project_root / "frontend"


def _install_package_files(
    pkg_id: str,
    download_url: str,
    version: str,
    *,
    system_packages: Optional[list] = None,
    pip_packages: Optional[list] = None,
    requires_copanel_restart: bool = False,
    frontend_install: str = "rebuild",
    task_key: str,
    install_deps: bool = True,
    run_frontend_build: bool = True,
    is_core: Optional[bool] = None,
    sha256: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Download, extract, and install one package.
    The download must match *sha256* (from the server-side catalog).
    When *run_frontend_build* is False (batch mode), frontend sources are copied but npm build is deferred.
    """
    global BUILD_TASKS
    task = BUILD_TASKS[task_key]
    is_windows = platform.system() == "Windows"
    result: Dict[str, Any] = {
        "ok": False,
        "pkg_id": pkg_id,
        "version": version,
        "backend_updated": False,
        "frontend_updated": False,
        "install_mode": "none",
        "is_new_backend": False,
        "requires_copanel_restart": requires_copanel_restart,
        "needs_rebuild": False,
        "build_return_code": 0,
    }

    if install_deps:
        deps, pip_specs = _collect_package_deps(pkg_id, system_packages, pip_packages)
        if deps:
            task["logs"].append(f"«{pkg_id}» — checking {len(deps)} system dependencies...")
            dep_results = _install_system_dependencies(deps, is_windows)
            for r in dep_results:
                task["logs"].append(r.get("message", "Dependency step completed."))
            if any(not r.get("ok") for r in dep_results):
                task["logs"].append(f"❌ «{pkg_id}» — system dependency installation failed.")
                return result

        if pip_specs:
            task["logs"].append(f"«{pkg_id}» — installing {len(pip_specs)} Python package(s)...")
            pip_results = _install_pip_packages(pip_specs, is_windows)
            for r in pip_results:
                task["logs"].append(r.get("message", "pip step completed."))
            if any(not r.get("ok") for r in pip_results):
                task["logs"].append(f"❌ «{pkg_id}» — Python dependency installation failed.")
                return result

    project_root = get_copanel_home()
    tmp_dir = project_root / "tmp"
    tmp_dir.mkdir(exist_ok=True)
    tmp_zip = tmp_dir / f"{pkg_id}.zip"
    extracted_dir = tmp_dir / f"extracted_{pkg_id}"
    modules_parent, frontend_cwd = _resolve_install_paths(project_root)
    dst_backend = modules_parent / pkg_id
    dst_frontend = frontend_cwd / "src" / "modules" / pkg_id

    try:
        if not sha256 or not _SHA256_RE.match(str(sha256).lower()):
            raise PackageIntegrityError("No SHA-256 for this package; refusing to install it.")
        task["logs"].append(f"«{pkg_id}» — downloading from {download_url}...")
        download_verified(download_url, str(sha256), tmp_zip)
        task["logs"].append(f"«{pkg_id}» — download complete, SHA-256 verified ({str(sha256)[:12]}…).")

        if extracted_dir.exists():
            shutil.rmtree(extracted_dir)
        safe_extract_zip(tmp_zip, extracted_dir)
        task["logs"].append(f"«{pkg_id}» — extraction complete.")

        src_backend = extracted_dir / "backend"
        src_frontend = extracted_dir / "frontend"
        src_extension = extracted_dir / "extension"
        backend_updated = src_backend.exists()

        if _cpu_lacks_avx() and _is_core_module(pkg_id, project_root, is_core):
            install_mode = "none"
            task["logs"].append(f"ℹ️ «{pkg_id}» — {CORE_UI_FROM_PANEL_NOTE}")
            task["ui_update_skipped"] = True
            task["ui_skip_reason"] = CORE_UI_FROM_PANEL_NOTE
        else:
            try:
                install_mode = _normalize_frontend_install(frontend_install, extracted_dir)
            except ValueError as ve:
                task["logs"].append(f"❌ «{pkg_id}» — {ve}")
                return result

        task["logs"].append(f"«{pkg_id}» — frontend install mode: {install_mode}")

        if src_backend.exists():
            is_new_backend = not (dst_backend / "router.py").is_file()
            task["logs"].append(f"«{pkg_id}» — installing backend to {dst_backend}...")
            shutil.copytree(src_backend, dst_backend, dirs_exist_ok=True)
            _purge_module_pycache(dst_backend)
            task["backend_status"] = "success"
        else:
            is_new_backend = False
            task["backend_status"] = "skipped"

        return_code = 0
        frontend_updated = False

        if install_mode == "extension":
            task["logs"].append(f"«{pkg_id}» — installing pre-built extension...")
            try:
                _install_frontend_extension(pkg_id, src_extension, frontend_cwd, task["logs"])
                # Do NOT copy frontend/ into src/modules for extension installs.
                # That path is only absorbed on a later Vite rebuild and masks
                # broken runtime extension loading (import map / vendor chunks).
                if dst_frontend.exists():
                    shutil.rmtree(dst_frontend, ignore_errors=True)
                    task["logs"].append(
                        f"«{pkg_id}» — removed stale src/modules/{pkg_id} (extension runtime path)."
                    )
                _warn_extension_importmap(frontend_cwd, task["logs"])
                task["frontend_status"] = "success"
                frontend_updated = True
            except Exception as ext_err:
                task["frontend_status"] = "failed"
                task["logs"].append(f"❌ «{pkg_id}» — extension install failed: {ext_err}")
                return result
        elif install_mode == "prebuilt":
            prebuilt_dir = _find_package_prebuilt_bundle_dir(extracted_dir)
            if prebuilt_dir is None:
                task["logs"].append(f"❌ «{pkg_id}» — {NO_AVX_REBUILD_ERROR}")
                return result
            task["logs"].append(f"«{pkg_id}» — installing prebuilt frontend bundle...")
            try:
                src_frontend_tree = extracted_dir / "frontend"
                if src_frontend_tree.is_dir() and (src_frontend_tree / "src").is_dir():
                    task["logs"].append(
                        f"«{pkg_id}» — copying frontend sources to {dst_frontend} (no Vite build)."
                    )
                    _install_frontend_module_tree(src_frontend, dst_frontend, pkg_id, task["logs"])
                elif dst_frontend.exists():
                    shutil.rmtree(dst_frontend, ignore_errors=True)
                _install_frontend_prebuilt(pkg_id, prebuilt_dir, frontend_cwd, task["logs"])
                _warn_extension_importmap(frontend_cwd, task["logs"])
                task["frontend_status"] = "success"
                frontend_updated = True
            except Exception as prebuilt_err:
                task["frontend_status"] = "failed"
                task["logs"].append(f"❌ «{pkg_id}» — prebuilt install failed: {prebuilt_err}")
                return result
        elif install_mode == "rebuild":
            if src_frontend.exists():
                task["logs"].append(f"«{pkg_id}» — installing frontend to {dst_frontend}...")
                module_backup = _backup_frontend_module(dst_frontend)
                try:
                    _install_frontend_module_tree(src_frontend, dst_frontend, pkg_id, task["logs"])
                    frontend_updated = True
                    if run_frontend_build:
                        task["logs"].append(f"«{pkg_id}» — starting frontend build...")
                        task["frontend_status"] = "building"
                        try:
                            return_code, build_lines = _run_frontend_build_with_retry(frontend_cwd)
                            for line in build_lines:
                                task["logs"].append(line)
                            task["frontend_status"] = "success" if return_code == 0 else "failed"
                            if return_code != 0 and _cpu_lacks_avx():
                                _restore_frontend_module(dst_frontend, module_backup, task["logs"])
                                module_backup = None
                        finally:
                            _discard_frontend_module_backup(module_backup)
                            module_backup = None
                    else:
                        task["logs"].append(f"«{pkg_id}» — frontend copied (build deferred to batch).")
                        task["frontend_status"] = "pending"
                        result["needs_rebuild"] = True
                finally:
                    _discard_frontend_module_backup(module_backup)
            else:
                task["logs"].append(f"«{pkg_id}» — no frontend in package, skipping npm build.")
                task["frontend_status"] = "skipped"
        else:
            task["logs"].append(f"«{pkg_id}» — frontend_install=none, skipping frontend.")
            task["frontend_status"] = "skipped"

        if return_code != 0:
            result["build_return_code"] = return_code
            task["logs"].append(f"❌ «{pkg_id}» — npm run build failed with exit code {return_code}")
            hint = _build_failure_hint(return_code, task["logs"])
            if hint:
                task["logs"].append(hint)
            return result

        if install_mode in ("prebuilt", "extension"):
            try:
                _check_served_extension_version(pkg_id, version, frontend_cwd, task["logs"])
            except Exception as exc:
                task["logs"].append(f"⚠️ «{pkg_id}» — served version check failed: {exc}")

        result.update({
            "ok": True,
            "backend_updated": backend_updated,
            "frontend_updated": frontend_updated,
            "install_mode": install_mode,
            "is_new_backend": is_new_backend,
            "build_return_code": return_code,
        })
        return result
    except Exception as exc:
        task["logs"].append(f"❌ «{pkg_id}» — error: {exc}")
        return result
    finally:
        if tmp_zip.exists():
            tmp_zip.unlink()
        if extracted_dir.exists():
            shutil.rmtree(extracted_dir)


class AppStoreManager:
    @staticmethod
    def load_config() -> dict:
        """Loads config from config DB (with JSON-file fallback migration)."""
        try:
            raw = _get_cfg_value("community_urls", "[]")
            parsed = json.loads(raw) if raw else []
            if isinstance(parsed, list):
                return {"community_urls": [u for u in parsed if isinstance(u, str)]}
        except Exception:
            pass

        cfg_path = appstore_config_file()
        if not cfg_path.exists():
            legacy = get_copanel_home() / "backend" / "config" / "appstore_config.json"
            if legacy.exists():
                try:
                    cfg_path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(legacy, cfg_path)
                except Exception:
                    pass
        if cfg_path.exists():
            try:
                with open(cfg_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    urls = data.get("community_urls", [])
                    if not isinstance(urls, list):
                        urls = []
                    try:
                        _set_cfg_value("community_urls", json.dumps(urls))
                    except Exception:
                        pass
                    return {**data, "community_urls": urls}
            except Exception:
                pass
        return {"community_urls": []}

    @staticmethod
    def save_config(update: dict) -> bool:
        """Persists config in DB; writes JSON mirror for backward compatibility."""
        cfg_path = appstore_config_file()
        try:
            current = AppStoreManager.load_config()
            merged = {**current, **(update or {})}
            urls = merged.get("community_urls", [])
            urls = list(urls) if isinstance(urls, list) else []
            urls = [u.strip() for u in urls if isinstance(u, str) and u.strip()]
            _set_cfg_value("community_urls", json.dumps(urls))

            # Optional mirror file for compatibility with older tooling.
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"community_urls": urls}, f, indent=4)
            return True
        except Exception:
            return False

    @staticmethod
    def get_catalog() -> list:
        """Fetches available packages from remote GitHub catalog with installed status."""
        project_root = get_copanel_home()
        if Path("/opt/copanel").exists():
            modules_dir = Path("/opt/copanel/backend/modules")
        else:
            modules_dir = project_root / "backend" / "modules"
            
        packages = []
        try:
            req = urllib.request.Request(
                CATALOG_API_URL, 
                headers={
                    'User-Agent': 'Mozilla/5.0',
                    'Accept': 'application/vnd.github.v3.raw'
                }
            )
            with urllib.request.urlopen(req, timeout=5) as response:
                packages = json.loads(response.read().decode("utf-8"))
        except Exception:
            try:
                import time
                url_with_t = f"{CATALOG_URL}?t={int(time.time())}"
                req = urllib.request.Request(
                    url_with_t, 
                    headers={'User-Agent': 'Mozilla/5.0'}
                )
                with urllib.request.urlopen(req, timeout=5) as response:
                    packages = json.loads(response.read().decode("utf-8"))
            except Exception:
                packages = []
        if not isinstance(packages, list):
            packages = []
        packages = [p for p in packages if isinstance(p, dict) and "id" in p]
        for p in packages:
            # Only the official catalog may publish official packages.
            p["is_community"] = False

        # Load community URLs from config (https only; they can never
        # replace an official package id because the first entry wins).
        cfg = AppStoreManager.load_config()
        community_urls = cfg.get("community_urls", [])
        for url in community_urls:
            if not url or not isinstance(url, str) or not url.lower().startswith("https://"):
                continue
            try:
                fetch_url = url
                headers = {'User-Agent': 'Mozilla/5.0'}
                if "raw.githubusercontent.com" in url:
                    parts = url.replace("https://raw.githubusercontent.com/", "").split("/")
                    if len(parts) >= 3:
                        user, repo = parts[0], parts[1]
                        fetch_url = f"https://api.github.com/repos/{user}/{repo}/contents/packages.json"
                        headers['Accept'] = 'application/vnd.github.v3.raw'

                req = urllib.request.Request(fetch_url, headers=headers)
                with urllib.request.urlopen(req, timeout=5) as response:
                    comm_pkgs = json.loads(response.read().decode("utf-8"))
                    if isinstance(comm_pkgs, list):
                        for p in comm_pkgs:
                            if isinstance(p, dict) and "id" in p:
                                p["is_community"] = True
                                packages.append(p)
            except Exception:
                pass

        seen = set()
        merged_packages = []
        for p in packages:
            if p.get("id") not in seen:
                seen.add(p["id"])
                merged_packages.append(p)

        packages = merged_packages

        for p in packages:
            if not isinstance(p, dict) or "id" not in p:
                continue
            remote_ver = normalize_version(p.get("version", "1.0.0"))
            p["version"] = remote_ver
            p["remote_version"] = remote_ver
            installed = (modules_dir / p["id"]).exists()
            p["installed"] = installed
            if installed:
                local_ver = get_local_version(p["id"], modules_dir)
                p["local_version"] = local_ver
                cmpv = compare_versions(remote_ver, local_ver)
                if cmpv > 0:
                    p["has_update"] = True
                    p["update_status"] = "update_available"
                elif cmpv < 0:
                    p["has_update"] = False
                    p["update_status"] = "ahead"
                else:
                    p["has_update"] = False
                    p["update_status"] = "up_to_date"
            else:
                p["local_version"] = ""
                p["has_update"] = False
                p["update_status"] = "not_installed"
            
        return packages



    @staticmethod
    def install_package(
        pkg_id: str,
        download_url: str,
        version: str = "1.0.0",
        system_packages: list = None,
        pip_packages: list = None,
        requires_copanel_restart: bool = False,
        frontend_install: str = "rebuild",
        is_core: Optional[bool] = None,
        sha256: Optional[str] = None,
    ) -> dict:
        """Starts package installation and frontend build in a background thread.

        Callers pass the fields of ``resolve_catalog_package`` (server-side
        catalog), never values from the client.
        """
        global BUILD_TASKS
        BUILD_TASKS[pkg_id] = _new_build_task()

        def run_install():
            task = BUILD_TASKS[pkg_id]
            task["progress"] = 5
            result = _install_package_files(
                pkg_id,
                download_url,
                version,
                system_packages=system_packages,
                pip_packages=pip_packages,
                requires_copanel_restart=requires_copanel_restart,
                frontend_install=frontend_install,
                task_key=pkg_id,
                install_deps=True,
                run_frontend_build=True,
                is_core=is_core,
                sha256=sha256,
            )
            if result.get("ok"):
                task["status"] = "success"
                task["progress"] = 100
                task["logs"].append("🎉 Installation completed successfully!")
                try:
                    save_local_version(pkg_id, version)
                except Exception:
                    pass
                _finalize_module_install(
                    pkg_id,
                    backend_updated=result["backend_updated"],
                    frontend_updated=result["frontend_updated"],
                    frontend_install_mode=result["install_mode"],
                    requires_copanel_restart=requires_copanel_restart,
                    is_new_backend=result["is_new_backend"],
                )
            else:
                task["status"] = "failed"
                task["error"] = (
                    f"npm run build failed with exit code {result.get('build_return_code')}"
                    if result.get("build_return_code")
                    else "Package installation failed."
                )
                if result.get("build_return_code"):
                    task["logs"].append(f"❌ npm run build failed with exit code {result['build_return_code']}")
                elif not any("❌" in line for line in task["logs"]):
                    task["logs"].append("❌ Installation failed.")
                if any("error TS" in line for line in task["logs"]):
                    task["logs"].append(
                        "💡 If errors reference another module (e.g. download_manager), update that module from AppStore first, then retry."
                    )
                task["progress"] = 100

        thread = threading.Thread(target=run_install)
        thread.daemon = True
        thread.start()

        return {"status": "success", "message": f"Package {pkg_id} installation started."}

    @staticmethod
    def install_packages_batch(packages: List[dict]) -> dict:
        """
        Update multiple packages in one job: download/extract/install each module,
        install shared dependencies once, then run a single npm build at the end.
        """
        global BUILD_TASKS
        if not packages:
            return {"status": "error", "message": "No packages to update."}

        valid = [p for p in packages if isinstance(p, dict) and p.get("id") and p.get("download_url")]
        if not valid:
            return {"status": "error", "message": "Each package requires id and download_url."}

        BUILD_TASKS[BATCH_UPDATE_TASK_ID] = _new_build_task(
            [f"Starting batch update of {len(valid)} module(s) — single frontend build at end..."]
        )

        def run_batch():
            task = BUILD_TASKS[BATCH_UPDATE_TASK_ID]
            is_windows = platform.system() == "Windows"
            total = len(valid)

            # Batch system + pip dependencies (deduplicated)
            all_deps: Dict[str, dict] = {}
            all_pip: List[str] = []
            pip_seen: set = set()
            for pkg in valid:
                deps, pip_specs = _collect_package_deps(
                    pkg["id"], pkg.get("system_packages"), pkg.get("pip_packages")
                )
                for dep in deps:
                    all_deps[dep["id"]] = dep
                for spec in pip_specs:
                    name = spec.split("==")[0].split("[")[0]
                    if name not in pip_seen:
                        pip_seen.add(name)
                        all_pip.append(spec)

            if all_deps:
                task["logs"].append(f"Installing {len(all_deps)} system dependencies (batch)...")
                task["progress"] = 3
                dep_results = _install_system_dependencies(list(all_deps.values()), is_windows)
                for r in dep_results:
                    task["logs"].append(r.get("message", "Dependency step completed."))
                if any(not r.get("ok") for r in dep_results):
                    task["status"] = "failed"
                    task["error"] = "System dependency installation failed."
                    task["logs"].append("❌ Batch update aborted: system package install failed.")
                    task["progress"] = 100
                    return

            if all_pip:
                task["logs"].append(f"Installing {len(all_pip)} Python package(s) (batch)...")
                task["progress"] = 6
                pip_results = _install_pip_packages(all_pip, is_windows)
                for r in pip_results:
                    task["logs"].append(r.get("message", "pip step completed."))
                if any(not r.get("ok") for r in pip_results):
                    task["status"] = "failed"
                    task["error"] = "Python dependency installation failed."
                    task["logs"].append("❌ Batch update aborted: pip install failed.")
                    task["progress"] = 100
                    return

            project_root = get_copanel_home()
            _, frontend_cwd = _resolve_install_paths(project_root)

            install_results: List[Dict[str, Any]] = []
            needs_rebuild = False
            failed_ids: List[str] = []

            for idx, pkg in enumerate(valid):
                pkg_id = pkg["id"]
                task["logs"].append(f"── [{idx + 1}/{total}] {pkg_id} ──")
                base = 10 + int((idx / max(total, 1)) * 55)
                task["progress"] = base

                result = _install_package_files(
                    pkg_id,
                    pkg["download_url"],
                    str(pkg.get("version") or "1.0.0"),
                    system_packages=pkg.get("system_packages"),
                    pip_packages=pkg.get("pip_packages"),
                    requires_copanel_restart=bool(pkg.get("requires_copanel_restart", False)),
                    frontend_install=str(pkg.get("frontend_install") or "rebuild"),
                    task_key=BATCH_UPDATE_TASK_ID,
                    install_deps=False,
                    run_frontend_build=False,
                    is_core=pkg.get("is_core"),
                    sha256=pkg.get("sha256"),
                )
                if result.get("ok"):
                    install_results.append(result)
                    if result.get("needs_rebuild"):
                        needs_rebuild = True
                    task["logs"].append(f"✓ «{pkg_id}» files installed.")
                else:
                    failed_ids.append(pkg_id)

            build_return_code = 0
            if needs_rebuild:
                if _cpu_lacks_avx():
                    task["status"] = "failed"
                    task["error"] = NO_AVX_REBUILD_ERROR
                    task["logs"].append(f"❌ {NO_AVX_REBUILD_ERROR}")
                    task["progress"] = 100
                    return
                task["logs"].append(
                    f"All {len(install_results)} module(s) copied — running single frontend build..."
                )
                task["progress"] = 72
                task["frontend_status"] = "building"
                build_return_code, build_lines = _run_frontend_build_with_retry(frontend_cwd)
                for line in build_lines:
                    task["logs"].append(line)
                task["frontend_status"] = "success" if build_return_code == 0 else "failed"
            elif install_results:
                task["logs"].append("ℹ️ No rebuild needed (extensions only or backend-only updates).")
                task["frontend_status"] = "skipped"

            if build_return_code != 0:
                task["status"] = "failed"
                task["error"] = f"npm run build failed with exit code {build_return_code}"
                task["logs"].append(f"❌ Batch frontend build failed with exit code {build_return_code}")
                hint = _build_failure_hint(build_return_code, task["logs"])
                if hint:
                    task["logs"].append(hint)
                task["progress"] = 100
                return

            for result in install_results:
                try:
                    save_local_version(result["pkg_id"], result["version"])
                except Exception:
                    pass
                _finalize_module_install(
                    result["pkg_id"],
                    backend_updated=result["backend_updated"],
                    frontend_updated=result["frontend_updated"],
                    frontend_install_mode=result["install_mode"],
                    requires_copanel_restart=result["requires_copanel_restart"],
                    is_new_backend=result["is_new_backend"],
                    task_key=BATCH_UPDATE_TASK_ID,
                )

            if failed_ids and install_results:
                task["status"] = "failed"
                task["error"] = f"Partial batch failure: {', '.join(failed_ids)}"
                task["logs"].append(
                    f"⚠️ Batch finished with errors — failed: {', '.join(failed_ids)}; "
                    f"succeeded: {len(install_results)} module(s), 1 frontend build."
                )
            elif failed_ids:
                task["status"] = "failed"
                task["error"] = "All packages in batch failed."
                task["logs"].append("❌ Batch update failed — no modules were updated.")
            else:
                task["status"] = "success"
                build_note = " (1 frontend build)" if needs_rebuild else ""
                task["logs"].append(
                    f"🎉 Batch update completed — {len(install_results)} module(s) updated{build_note}."
                )
            task["progress"] = 100

        thread = threading.Thread(target=run_batch, daemon=True)
        thread.daemon = True
        thread.start()

        return {
            "status": "success",
            "message": f"Batch update of {len(valid)} package(s) started.",
            "task_id": BATCH_UPDATE_TASK_ID,
        }

    @staticmethod
    def list_installed_extensions() -> dict:
        """Return installed AppStore extension registry."""
        registry = _load_extensions_registry()
        return {"extensions": list(registry.values())}

    @staticmethod
    def get_build_status(pkg_id: str) -> dict:
        """Retrieves status and logs for the given package ID."""
        global BUILD_TASKS
        default = {
            "status": "not_started",
            "logs": [],
            "error": "",
            "progress": 0,
            "restart_required": False,
            "restart_scheduled": False,
            "restart_reason": None,
            "backend_status": "unknown",
            "frontend_status": "unknown",
            "ui_online": True,
        }
        task = BUILD_TASKS.get(pkg_id)
        if not task:
            return default
        return {**default, **task}

    @staticmethod
    def trigger_copanel_restart() -> Dict[str, Any]:
        """Schedule a copanel systemd restart (admin action from UI)."""
        return restart_backend_service(delay=1.5)

    @staticmethod
    def uninstall_package(pkg_id: str) -> dict:
        """Remove backend/frontend module dirs, clear install record, rebuild frontend bundle."""
        try:
            pid = _validate_uninstall_package_id(pkg_id)
        except ValueError as e:
            return {"status": "error", "message": str(e)}

        root = get_copanel_home()
        dst_backend = root / "backend" / "modules" / pid
        dst_frontend = root / "frontend" / "src" / "modules" / pid
        frontend_dir = root / "frontend"

        removed_backend = False
        removed_frontend = False
        removed_extension = False
        try:
            if dst_backend.exists():
                shutil.rmtree(dst_backend)
                removed_backend = True
            if dst_frontend.exists():
                shutil.rmtree(dst_frontend)
                removed_frontend = True
            removed_extension = _remove_extension_install(pid, frontend_dir)
        except Exception as e:
            return {"status": "error", "message": f"Failed to remove module files: {e}"}

        remove_local_package_record(pid)

        needs_rebuild = removed_frontend
        rebuild_ok, rebuild_err = (True, "")
        if needs_rebuild:
            rebuild_ok, rebuild_err = _run_frontend_build_sync()
        parts = []
        if removed_backend:
            parts.append("Backend module removed.")
        if removed_frontend:
            parts.append("Frontend module removed.")
        if removed_extension:
            parts.append("Extension removed (no full rebuild needed).")
        if not removed_backend and not removed_frontend and not removed_extension:
            parts.append("Module was not installed locally.")
        base_msg = " ".join(parts)

        if not rebuild_ok:
            return {
                "status": "partial",
                "message": base_msg + f" Frontend rebuild failed: {rebuild_err}",
                "rebuild_ok": False,
                "removed_backend": removed_backend,
                "removed_frontend": removed_frontend,
            }

        return {
            "status": "success",
            "message": base_msg + (" Frontend rebuilt." if needs_rebuild else ""),
            "rebuild_ok": rebuild_ok,
            "removed_backend": removed_backend,
            "removed_frontend": removed_frontend,
            "removed_extension": removed_extension,
        }

    @staticmethod
    def install_local_zip(pkg_id: str, zip_path: Path) -> dict:
        """Installs a module directly from a local zip file."""
        global BUILD_TASKS
        BUILD_TASKS[pkg_id] = _new_build_task(["Starting installation from uploaded ZIP..."])
        BUILD_TASKS[pkg_id]["progress"] = 5
        
        def run_install():
            is_windows = platform.system() == "Windows"
            
            project_root = get_copanel_home()
            tmp_dir = project_root / "tmp"
            tmp_dir.mkdir(exist_ok=True)
            extracted_dir = tmp_dir / f"extracted_{pkg_id}"
            
            try:
                if extracted_dir.exists():
                    shutil.rmtree(extracted_dir)
                
                safe_extract_zip(zip_path, extracted_dir)

                BUILD_TASKS[pkg_id]["logs"].append("Extraction complete.")
                BUILD_TASKS[pkg_id]["progress"] = 40
                
                found_backend = None
                found_frontend = None
                found_extension = None
                
                # Check all deep matches
                for p in extracted_dir.rglob("*"):
                    if p.is_dir():
                        if p.name == pkg_id and p.parent.name == "modules" and p.parent.parent.name == "backend":
                            found_backend = p
                        elif p.name == pkg_id and p.parent.name == "modules" and p.parent.parent.name == "src" and p.parent.parent.parent.name == "frontend":
                            found_frontend = p

                # Fallback 1: search for any backend or frontend directories
                if not found_backend:
                    for p in extracted_dir.rglob("backend"):
                        if p.is_dir():
                            if (p / "modules" / pkg_id).exists():
                                found_backend = p / "modules" / pkg_id
                            else:
                                found_backend = p

                if not found_frontend:
                    for p in extracted_dir.rglob("frontend"):
                        if p.is_dir():
                            if (p / "src" / "modules" / pkg_id).exists():
                                found_frontend = p / "src" / "modules" / pkg_id
                            else:
                                found_frontend = p

                # Fallback 2: nested parent directories
                if not found_backend or not found_frontend:
                    subdirs = [x for x in extracted_dir.iterdir() if x.is_dir()]
                    if len(subdirs) == 1:
                        if (subdirs[0] / "backend").exists():
                            found_backend = subdirs[0] / "backend"
                        if (subdirs[0] / "frontend").exists():
                            found_frontend = subdirs[0] / "frontend"

                # Standard AppStore ZIP layout (backend/ frontend/ extension/)
                if (extracted_dir / "backend").is_dir():
                    found_backend = extracted_dir / "backend"
                if (extracted_dir / "frontend").is_dir():
                    found_frontend = extracted_dir / "frontend"
                found_extension = (extracted_dir / "extension") if (extracted_dir / "extension").is_dir() else None

                if not found_backend and not found_frontend and not found_extension:
                    BUILD_TASKS[pkg_id]["status"] = "failed"
                    BUILD_TASKS[pkg_id]["error"] = "Invalid ZIP structure: need backend/, frontend/, or extension/."
                    BUILD_TASKS[pkg_id]["logs"].append(
                        "❌ Invalid ZIP structure: neither backend/, frontend/, nor extension/ found."
                    )
                    return

                try:
                    install_mode = _normalize_frontend_install(None, extracted_dir, auto_detect=True)
                except ValueError as ve:
                    BUILD_TASKS[pkg_id]["status"] = "failed"
                    BUILD_TASKS[pkg_id]["error"] = str(ve)
                    BUILD_TASKS[pkg_id]["logs"].append(f"❌ {ve}")
                    BUILD_TASKS[pkg_id]["progress"] = 100
                    return

                BUILD_TASKS[pkg_id]["logs"].append(f"Frontend install mode: {install_mode}")

                if Path("/opt/copanel").exists():
                    dst_backend = Path(f"/opt/copanel/backend/modules/{pkg_id}")
                    dst_frontend = Path(f"/opt/copanel/frontend/src/modules/{pkg_id}")
                    frontend_cwd = Path("/opt/copanel/frontend")
                else:
                    dst_backend = project_root / "backend" / "modules" / pkg_id
                    dst_frontend = project_root / "frontend" / "src" / "modules" / pkg_id
                    frontend_cwd = project_root / "frontend"
                
                if found_backend and found_backend.exists():
                    is_new_backend = not (dst_backend / "router.py").is_file()
                    BUILD_TASKS[pkg_id]["logs"].append(f"Installing backend module to {dst_backend}...")
                    dst_backend.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(found_backend, dst_backend, dirs_exist_ok=True)
                    _purge_module_pycache(dst_backend)
                    BUILD_TASKS[pkg_id]["backend_status"] = "success"
                else:
                    is_new_backend = False
                    BUILD_TASKS[pkg_id]["backend_status"] = "skipped"
                backend_updated = bool(found_backend and found_backend.exists())

                return_code = 0
                frontend_updated = False

                if install_mode == "extension" and found_extension:
                    BUILD_TASKS[pkg_id]["progress"] = 65
                    _install_frontend_extension(
                        pkg_id,
                        found_extension,
                        frontend_cwd,
                        BUILD_TASKS[pkg_id]["logs"],
                    )
                    # Runtime extension path only — avoid baking into src/modules.
                    if dst_frontend.exists():
                        shutil.rmtree(dst_frontend, ignore_errors=True)
                        BUILD_TASKS[pkg_id]["logs"].append(
                            f"«{pkg_id}» — removed stale src/modules/{pkg_id} (extension runtime path)."
                        )
                    _warn_extension_importmap(frontend_cwd, BUILD_TASKS[pkg_id]["logs"])
                    BUILD_TASKS[pkg_id]["frontend_status"] = "success"
                    frontend_updated = True
                elif install_mode == "prebuilt":
                    prebuilt_dir = _find_package_prebuilt_bundle_dir(extracted_dir)
                    if prebuilt_dir is None:
                        BUILD_TASKS[pkg_id]["status"] = "failed"
                        BUILD_TASKS[pkg_id]["error"] = NO_AVX_REBUILD_ERROR
                        BUILD_TASKS[pkg_id]["logs"].append(f"❌ {NO_AVX_REBUILD_ERROR}")
                        BUILD_TASKS[pkg_id]["progress"] = 100
                        return
                    BUILD_TASKS[pkg_id]["progress"] = 65
                    BUILD_TASKS[pkg_id]["logs"].append("Installing prebuilt frontend bundle (no npm build)...")
                    if found_frontend and found_frontend.exists() and (found_frontend / "src").is_dir():
                        dst_frontend.parent.mkdir(parents=True, exist_ok=True)
                        _install_frontend_module_tree(
                            found_frontend,
                            dst_frontend,
                            pkg_id,
                            BUILD_TASKS[pkg_id]["logs"],
                        )
                    elif dst_frontend.exists():
                        shutil.rmtree(dst_frontend, ignore_errors=True)
                    _install_frontend_prebuilt(
                        pkg_id,
                        prebuilt_dir,
                        frontend_cwd,
                        BUILD_TASKS[pkg_id]["logs"],
                    )
                    _warn_extension_importmap(frontend_cwd, BUILD_TASKS[pkg_id]["logs"])
                    BUILD_TASKS[pkg_id]["frontend_status"] = "success"
                    frontend_updated = True
                elif install_mode == "rebuild" and found_frontend and found_frontend.exists():
                    BUILD_TASKS[pkg_id]["logs"].append(f"Installing frontend module to {dst_frontend}...")
                    dst_frontend.parent.mkdir(parents=True, exist_ok=True)
                    module_backup = _backup_frontend_module(dst_frontend)
                    try:
                        _install_frontend_module_tree(
                            found_frontend,
                            dst_frontend,
                            pkg_id,
                            BUILD_TASKS[pkg_id]["logs"],
                        )
                        frontend_updated = True
                        BUILD_TASKS[pkg_id]["logs"].append(
                            "Starting frontend build (npm run build:appstore → staging)..."
                        )
                        BUILD_TASKS[pkg_id]["progress"] = 65
                        BUILD_TASKS[pkg_id]["frontend_status"] = "building"
                        return_code, build_lines = _run_frontend_build_with_retry(frontend_cwd)
                        for line in build_lines:
                            BUILD_TASKS[pkg_id]["logs"].append(line)
                        BUILD_TASKS[pkg_id]["frontend_status"] = "success" if return_code == 0 else "failed"
                        if return_code != 0 and _cpu_lacks_avx():
                            _restore_frontend_module(dst_frontend, module_backup, BUILD_TASKS[pkg_id]["logs"])
                            module_backup = None
                    finally:
                        _discard_frontend_module_backup(module_backup)
                else:
                    BUILD_TASKS[pkg_id]["logs"].append("ℹ️ No frontend work for this ZIP.")
                    BUILD_TASKS[pkg_id]["frontend_status"] = "skipped"

                if return_code == 0:
                    BUILD_TASKS[pkg_id]["status"] = "success"
                    BUILD_TASKS[pkg_id]["progress"] = 100
                    BUILD_TASKS[pkg_id]["logs"].append("🎉 Installation completed successfully!")
                    try:
                        if Path("/opt/copanel").exists():
                            mod_dir = Path(f"/opt/copanel/backend/modules/{pkg_id}")
                        else:
                            mod_dir = project_root / "backend" / "modules" / pkg_id
                        vf = mod_dir / "version.txt"
                        if vf.exists():
                            save_local_version(pkg_id, vf.read_text(encoding="utf-8").strip())
                    except Exception:
                        pass
                    _finalize_module_install(
                        pkg_id,
                        backend_updated=backend_updated,
                        frontend_updated=frontend_updated,
                        frontend_install_mode=install_mode,
                        is_new_backend=is_new_backend,
                    )
                else:
                    BUILD_TASKS[pkg_id]["status"] = "failed"
                    BUILD_TASKS[pkg_id]["error"] = f"npm run build failed with exit code {return_code}"
                    BUILD_TASKS[pkg_id]["logs"].append(f"❌ npm run build failed with exit code {return_code}")
                    hint = _build_failure_hint(return_code, BUILD_TASKS[pkg_id]["logs"])
                    if hint:
                        BUILD_TASKS[pkg_id]["logs"].append(hint)
                    elif any("error TS" in line for line in BUILD_TASKS[pkg_id]["logs"]):
                        BUILD_TASKS[pkg_id]["logs"].append(
                            "💡 If errors reference another module (e.g. download_manager), update that module from AppStore first, then retry."
                        )
                    BUILD_TASKS[pkg_id]["progress"] = 100
                    
            except Exception as e:
                BUILD_TASKS[pkg_id]["status"] = "failed"
                BUILD_TASKS[pkg_id]["error"] = str(e)
                BUILD_TASKS[pkg_id]["logs"].append(f"❌ Error: {str(e)}")
                BUILD_TASKS[pkg_id]["progress"] = 100
            finally:
                if zip_path.exists(): zip_path.unlink()
                if extracted_dir.exists(): shutil.rmtree(extracted_dir)
                
        thread = threading.Thread(target=run_install)
        thread.daemon = True
        thread.start()
        
        return {"status": "success", "message": f"Module {pkg_id} installation started."}

