"""One downloadable archive per website: files, database dump and vhost config.

Archives live in a 0700 folder under the panel config directory, are served only
through an authenticated route, and are deleted after ``TTL_SECONDS``.
"""
from __future__ import annotations

import io
import json
import logging
import os
import re
import secrets
import shutil
import stat
import tarfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core import safe_fs
from core.jobs import JobCancelled
from core.paths import config_dir

from .site_ops import Site

logger = logging.getLogger(__name__)

TTL_SECONDS = 24 * 3600
MAX_ARCHIVES = 10
STALE_PARTIAL_SECONDS = 6 * 3600
MIN_FREE_BYTES = 200 * 1024 * 1024
_ID_RE = re.compile(r"[0-9a-f]{32}")
_CONFIG_MAX_BYTES = 1024 * 1024
_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?(DB_CONNECTION|DB_DATABASE)\s*=\s*(.*?)\s*$", re.M)


def backup_dir() -> Path:
    path = config_dir() / "site_backups"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


# ---- database detection ------------------------------------------------------

def _readable_inside(root: str, path: str) -> Optional[str]:
    """``path`` resolved, when it is a small regular file that stays in ``root``."""
    real = os.path.realpath(path)
    if not real.startswith(root + os.sep):
        return None
    try:
        st = os.stat(real)
    except OSError:
        return None
    return real if stat.S_ISREG(st.st_mode) and st.st_size <= _CONFIG_MAX_BYTES else None


def _env_database(path: str) -> Optional[str]:
    values: Dict[str, str] = {}
    for key, raw in _ENV_LINE_RE.findall(Path(path).read_text(encoding="utf-8", errors="ignore")):
        if raw[:1] in ("'", '"'):
            value = raw[1:].split(raw[0], 1)[0]
        else:
            value = raw.split(" #", 1)[0].strip()
        values[key] = value
    if values.get("DB_CONNECTION", "mysql").lower() not in ("mysql", "mariadb"):
        return None
    return values.get("DB_DATABASE") or None


def _db_manager():
    """Database Manager is a separate module and may not be installed."""
    try:
        from modules.database_manager.logic import DBManager
    except ImportError:
        return None
    return DBManager


def _wordpress_database(folder: str) -> Optional[str]:
    try:
        from modules.site_wizard.logic import _read_wp_config_database
    except ImportError:
        return None
    found = _read_wp_config_database(Path(folder))
    return found["name"] if found else None


def detect_database(site: Site) -> Optional[Dict[str, str]]:
    """Database name from wp-config.php or a Laravel .env. Never the credentials."""
    folders = list(dict.fromkeys((site.document_root, site.root)))
    for folder in folders:
        if _readable_inside(site.root, os.path.join(folder, "wp-config.php")):
            name = _wordpress_database(folder)
            if name:
                return {"name": name, "source": "wp-config.php"}
    for folder in reversed(folders):
        env = _readable_inside(site.root, os.path.join(folder, ".env"))
        name = _env_database(env) if env else None
        if name:
            return {"name": name, "source": ".env"}
    return None


def list_databases() -> List[str]:
    manager = _db_manager()
    if manager is None:
        return []
    try:
        rows = manager.get_databases()
    except Exception as exc:
        logger.warning("Could not list databases: %s", exc)
        return []
    return [row["name"] for row in rows if manager.validate_mysql_db_name(row.get("name", ""))]


# ---- stored archives ---------------------------------------------------------

def _paths(backup_id: str) -> Tuple[Path, Path]:
    base = backup_dir()
    return base / f"{backup_id}.tar.gz", base / f"{backup_id}.json"


def get_backup(backup_id: str) -> Optional[Tuple[Path, Dict[str, Any]]]:
    if not _ID_RE.fullmatch(backup_id or ""):
        return None
    archive, meta_path = _paths(backup_id)
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not archive.is_file() or time.time() - meta.get("created_at", 0) > TTL_SECONDS:
        return None
    return archive, meta


def cleanup(now: Optional[float] = None) -> None:
    """Drop expired, surplus, orphaned and abandoned partial archives."""
    now = time.time() if now is None else now
    base = backup_dir()
    finished: List[Tuple[float, str]] = []
    for meta_path in base.glob("*.json"):
        try:
            created = float(json.loads(meta_path.read_text(encoding="utf-8"))["created_at"])
        except (OSError, ValueError, KeyError, TypeError):
            created = 0.0
        finished.append((created, meta_path.stem))
    finished.sort(reverse=True)
    for index, (created, backup_id) in enumerate(finished):
        if index >= MAX_ARCHIVES or now - created > TTL_SECONDS:
            for path in _paths(backup_id):
                path.unlink(missing_ok=True)
    for path in base.glob("*.tar.gz*"):
        backup_id = path.name.split(".", 1)[0]
        partial = path.name.endswith(".part")
        if not partial and _paths(backup_id)[1].exists():
            continue
        try:
            if now - path.stat().st_mtime > STALE_PARTIAL_SECONDS:
                path.unlink()
        except OSError:
            continue


def _sweep_forever() -> None:
    while True:
        time.sleep(60)
        try:
            cleanup()
        except Exception as exc:
            logger.warning("Site backup cleanup: %s", exc)
        time.sleep(3600)


def start_sweeper() -> None:
    name = "copanel-site-backup-sweeper"
    if not any(t.name == name for t in threading.enumerate()):
        threading.Thread(target=_sweep_forever, name=name, daemon=True).start()


# ---- building ----------------------------------------------------------------

class _ExactSize(io.RawIOBase):
    """Yield exactly ``size`` bytes even if a live site file shrinks mid-read."""

    def __init__(self, raw, size: int):
        self._raw, self._left = raw, size
        self.padded = False

    def read(self, n: int = -1) -> bytes:
        want = self._left if n is None or n < 0 else min(n, self._left)
        data = self._raw.read(want)
        if len(data) < want:
            self.padded = True
            data += b"\0" * (want - len(data))
        self._left -= len(data)
        return data


def _walk(root: str):
    """Yield (relative_dir, dir_fd, dir_names, file_names) on one filesystem."""
    root_fd = safe_fs.open_dir(root)

    def _fail(exc: OSError) -> None:
        raise RuntimeError(f"Cannot read {exc.filename}: {exc.strerror}")

    try:
        device = os.fstat(root_fd).st_dev
        for dirpath, dirs, files, dfd in os.fwalk(".", dir_fd=root_fd, follow_symlinks=False, onerror=_fail):
            other_device = os.fstat(dfd).st_dev != device
            if other_device:
                dirs.clear()
            rel = os.path.normpath(dirpath)
            yield "" if rel == "." else rel, dfd, sorted(dirs), [] if other_device else sorted(files)
    finally:
        os.close(root_fd)


def _scan(root: str) -> Tuple[int, Dict[Tuple[int, int], int]]:
    """Total bytes, and how often each hard-linked inode appears inside ``root``."""
    total, links = 0, {}
    for _rel, dfd, _dirs, files in _walk(root):
        for name in files:
            try:
                st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(st.st_mode):
                total += st.st_size
                if st.st_nlink > 1:
                    key = (st.st_dev, st.st_ino)
                    links[key] = links.get(key, 0) + 1
    return total, links


def _tar_info(name: str, st: os.stat_result, kind: bytes) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.mode = stat.S_IMODE(st.st_mode) & 0o777
    info.uid, info.gid = st.st_uid, st.st_gid
    info.mtime = int(st.st_mtime)
    return info


def _add_bytes(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size, info.mode, info.mtime = len(data), 0o600, int(time.time())
    tar.addfile(info, io.BytesIO(data))


def _add_symlink(tar, root: str, rel_dir: str, dfd: int, name: str, st, skipped: List[str]) -> None:
    rel = os.path.join(rel_dir, name)
    link_dir = os.path.join(root, rel_dir) if rel_dir else root
    target = os.readlink(name, dir_fd=dfd)
    resolved = os.path.realpath(os.path.join(link_dir, target))
    if resolved != root and not resolved.startswith(root + os.sep):
        skipped.append(f"{rel}: symlink leaves the site folder")
        return
    info = _tar_info(f"files/{rel}", st, tarfile.SYMTYPE)
    info.linkname = os.path.relpath(resolved, link_dir)
    tar.addfile(info)


def _add_tree(tar, job, root: str, total: int, links: Dict[Tuple[int, int], int], skipped: List[str]) -> int:
    done = count = 0
    for rel_dir, dfd, dirs, files in _walk(root):
        if job.cancel_requested():
            raise JobCancelled()
        arc_dir = f"files/{rel_dir}" if rel_dir else "files"
        tar.addfile(_tar_info(arc_dir, os.fstat(dfd), tarfile.DIRTYPE))
        for name in dirs:
            st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
            if stat.S_ISLNK(st.st_mode):
                _add_symlink(tar, root, rel_dir, dfd, name, st, skipped)
        for name in files:
            rel = os.path.join(rel_dir, name)
            try:
                st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                if stat.S_ISLNK(st.st_mode):
                    _add_symlink(tar, root, rel_dir, dfd, name, st, skipped)
                    continue
                if not stat.S_ISREG(st.st_mode):
                    skipped.append(f"{rel}: not a regular file")
                    continue
                handle = os.fdopen(safe_fs.open_read_at(dfd, name), "rb")
            except FileNotFoundError:
                skipped.append(f"{rel}: removed during backup")
                continue
            with handle:
                st = os.fstat(handle.fileno())
                if st.st_nlink > 1 and links.get((st.st_dev, st.st_ino), 0) < st.st_nlink:
                    skipped.append(f"{rel}: hard link to a file outside the site folder")
                    continue
                info = _tar_info(f"files/{rel}", st, tarfile.REGTYPE)
                info.size = st.st_size
                reader = _ExactSize(handle, st.st_size)
                tar.addfile(info, reader)
                if reader.padded:
                    skipped.append(f"{rel}: changed during backup, content is incomplete")
            count += 1
            done += info.size
            job.update(progress=20 + int(75 * done / max(total, 1)))
    return count



def _copanel_version() -> str:
    try:
        from core.panel_update import read_local_version
        return read_local_version()
    except Exception:
        pass
    vf = Path(__file__).resolve().parents[3] / "VERSION"
    try:
        return vf.read_text(encoding="utf-8").strip()
    except OSError:
        return "unknown"


def _extract_vhost_metadata(site: Site) -> Dict[str, Any]:
    from . import logic, site_ops

    aliases: List[str] = []
    if site.engine == "nginx":
        for tokens in logic.extract_server_name_directives(site.content):
            for tok in tokens:
                if tok != site.domain and tok not in aliases:
                    aliases.append(tok)
    else:
        for line in re.findall(r"^\s*ServerAlias\s+(.+)$", site.content, re.M | re.I):
            for tok in line.split():
                if tok != site.domain and tok not in aliases:
                    aliases.append(tok)

    php_version: Optional[str] = None
    endpoints = site_ops.vhost_php_endpoints(site.content, site.engine)
    for ep in endpoints:
        m = re.search(r"php(\d+\.\d+)-fpm", ep)
        if m:
            php_version = m.group(1)
            break
    if not php_version and endpoints:
        pools = site_ops.fpm_pools()
        for ep in endpoints:
            for pool in pools:
                if pool.get("listen") and site_ops.normalize_endpoint(pool["listen"]) == ep:
                    php_version = pool.get("version")
                    break
            if php_version:
                break

    site_type = "static"
    if site.engine == "nginx" and logic.is_nginx_proxy_config(site.content):
        site_type = "proxy"
    elif (
        os.path.isfile(os.path.join(site.document_root, "wp-includes", "version.php"))
        or os.path.isfile(os.path.join(site.document_root, "wp-config.php"))
        or os.path.isfile(os.path.join(site.root, "wp-config.php"))
    ):
        site_type = "wordpress"
    elif os.path.isfile(os.path.join(site.root, "artisan")):
        site_type = "laravel"
    elif php_version or endpoints or os.path.isfile(os.path.join(site.document_root, "index.php")):
        site_type = "php"

    try:
        docroot_rel = os.path.relpath(site.document_root, site.root)
        if docroot_rel == ".":
            docroot_rel = ""
    except ValueError:
        docroot_rel = ""

    return {
        "aliases": aliases,
        "site_type": site_type,
        "php_version": php_version,
        "docroot_rel": docroot_rel,
    }


def _mysql_charset(db_name: str) -> str:
    try:
        from modules.database_manager.logic import _mysql_stdin
        res = _mysql_stdin(
            f"SELECT DEFAULT_CHARACTER_SET_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = '{db_name}';",
            timeout=15,
        )
        if res.returncode == 0:
            lines = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]
            if len(lines) >= 2:
                return lines[1]
            if len(lines) == 1 and lines[0].lower() != "default_character_set_name":
                return lines[0]
    except Exception:
        pass
    return "utf8mb4"


def build_archive(job, site: Site, database: Optional[str], actor: str) -> Dict[str, Any]:
    """Create the archive for ``site``. Any failure leaves nothing behind."""
    cleanup()
    backup_id = secrets.token_hex(16)
    archive, meta_path = _paths(backup_id)
    partial = archive.with_name(archive.name + ".part")
    dump_path: Optional[str] = None
    try:
        if database:
            job.update(progress=5, message="Dumping database")
            manager = _db_manager()
            if manager is None:
                raise RuntimeError("Database Manager is not installed, so the database cannot be dumped.")
            try:
                dump_path = manager.dump_database_gzip_file(database)
            except Exception as exc:
                raise RuntimeError(f"Database dump of '{database}' failed: {exc}") from exc
            job.log(f"Database {database} dumped")

        job.update(progress=15, message="Scanning website files")
        total, links = _scan(site.root)
        needed = total + (os.path.getsize(dump_path) if dump_path else 0) + MIN_FREE_BYTES
        free = shutil.disk_usage(backup_dir()).free
        if free < needed:
            raise RuntimeError(f"Not enough disk space: need {needed >> 20} MB, have {free >> 20} MB.")

        job.update(progress=20, message="Archiving website files")
        skipped: List[str] = []
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as out, tarfile.open(fileobj=out, mode="w:gz", compresslevel=6) as tar:
            if dump_path:
                tar.add(dump_path, arcname=f"database/{database}.sql.gz", recursive=False)
            _add_bytes(tar, f"vhost/{site.engine}/{site.filename}", site.content.encode("utf-8"))
            count = _add_tree(tar, job, site.root, total, links, skipped)
            vhost_meta = _extract_vhost_metadata(site)
            db_engine = "mysql" if database else None
            db_charset = _mysql_charset(database) if database else None
            manifest = {
                "format_version": 2,
                "copanel_version": _copanel_version(),
                "domain": site.domain,
                "aliases": vhost_meta["aliases"],
                "site_type": vhost_meta["site_type"],
                "php_version": vhost_meta["php_version"],
                "docroot_rel": vhost_meta["docroot_rel"],
                "engine": site.engine,
                "vhost": site.filename,
                "site_folder": site.root,
                "document_root": site.document_root,
                "database": database,
                "db_engine": db_engine,
                "db_name": database,
                "db_charset": db_charset,
                "files": count,
                "skipped": skipped,
                "created_at": int(time.time()),
            }
            _add_bytes(tar, "manifest.json", json.dumps(manifest, indent=2).encode("utf-8"))
        partial.replace(archive)

        safe_domain = re.sub(r"[^A-Za-z0-9.-]", "_", site.domain)
        meta = {
            "actor": actor,
            "domain": site.domain,
            "site_folder": site.root,
            "database": database,
            "download_name": f"{safe_domain}-{time.strftime('%Y%m%d-%H%M%S')}.tar.gz",
            "created_at": time.time(),
        }
        meta_path.touch(mode=0o600)
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
    except BaseException:
        for path in (partial, archive, meta_path):
            path.unlink(missing_ok=True)
        raise
    finally:
        if dump_path:
            Path(dump_path).unlink(missing_ok=True)

    for line in skipped[:50]:
        job.log(f"Skipped {line}", level="warning")
    job.update(progress=100, message="Backup ready")
    cleanup()
    return {
        "backup_id": backup_id,
        "download_name": meta["download_name"],
        "size": archive.stat().st_size,
        "files": count,
        "database": database,
        "skipped": len(skipped),
    }
