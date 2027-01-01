"""Import and restore a Web Manager site backup (.tar.gz) onto this server.

Supports chunked/resumable uploads (sized under Cloudflare's 100 MB request body
limit), streaming tar.gz inspection and extraction, fresh database + user
provisioning, config credential rewriting, server-native Nginx vhost generation,
and full rollback on failure.
"""
from __future__ import annotations

import gzip
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import tarfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core import sysexec
from core.job_secrets import redact_value
from core.jobs import JobCancelled
from core.paths import config_dir
from core.validators import validate_doc_root, validate_domain

from . import logic, nginx_conf, nginx_vhost_merge, ownership, site_ops

logger = logging.getLogger(__name__)

# ---- limits & constants ------------------------------------------------------

UPLOAD_TTL_SECONDS = 6 * 3600
MAX_UPLOADS = 10
DEFAULT_CHUNK_BYTES = 16 * 1024 * 1024   # 16 MB — comfortably under Cloudflare 100 MB cap
MAX_CHUNK_BYTES = 64 * 1024 * 1024       # 64 MB hard cap per chunk request
MIN_FREE_BYTES = 200 * 1024 * 1024       # 200 MB safety headroom on disk
MAX_EXTRACT_BYTES = 50 * 1024**3         # 50 GiB decompression cap
MAX_ARCHIVE_MEMBERS = 500_000            # generous for large WordPress sites
MAX_META_MEMBER_BYTES = 2 * 1024 * 1024  # 2 MB cap for manifest.json / vhost config
STREAM_BUFFER_BYTES = 64 * 1024

_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_PHP_VERSION_RE = re.compile(r"^\d+\.\d+$")
_ARCHIVE_EXT_RE = re.compile(r"\.(tar\.gz|tgz)$", re.IGNORECASE)
_STANDARD_LOCATIONS = frozenset({"/", r"~ \.php$", r"~ /\.ht", r"~ /\."})


# ---- one-time credentials store (same pattern as site_wizard/credentials.py) -

CRED_TTL_SECONDS = 15 * 60


@dataclass
class _CredEntry:
    owner_id: Any
    owner_name: str
    deadline: float
    values: Dict[str, str]
    timer: Optional[threading.Timer] = None


_cred_lock = threading.Lock()
_cred_entries: Dict[str, _CredEntry] = {}


class NotOwner(Exception):
    pass


def _drop_cred(job_id: str) -> None:
    entry = _cred_entries.pop(job_id, None)
    if entry is not None:
        entry.values.clear()
        if entry.timer is not None:
            entry.timer.cancel()


def _purge_creds() -> None:
    now = time.monotonic()
    for jid in [k for k, e in _cred_entries.items() if e.deadline <= now]:
        _drop_cred(jid)


def _expire_creds() -> None:
    with _cred_lock:
        _purge_creds()


def separate_credentials(job_id: str, user: Dict[str, Any], result: Dict[str, Any]) -> Dict[str, Any]:
    """Store generated DB password in memory once and return redacted result."""
    values: Dict[str, str] = {}
    db = result.get("database")
    if isinstance(db, dict):
        pw = db.get("password")
        if isinstance(pw, str) and pw:
            values["database_password"] = pw
            if db.get("name"):
                values["database_name"] = str(db["name"])
            if db.get("user"):
                values["database_user"] = str(db["user"])
            if db.get("host"):
                values["database_host"] = str(db["host"])
            if db.get("engine"):
                values["database_engine"] = str(db["engine"])

    redacted = redact_value(result)
    owner_name = str(user.get("username") or "")
    if values and owner_name:
        timer = threading.Timer(CRED_TTL_SECONDS, _expire_creds)
        timer.daemon = True
        with _cred_lock:
            _purge_creds()
            _drop_cred(job_id)
            _cred_entries[job_id] = _CredEntry(
                owner_id=user.get("id"),
                owner_name=owner_name,
                deadline=time.monotonic() + CRED_TTL_SECONDS,
                values=values,
                timer=timer,
            )
            timer.start()
    return redacted


def claim_credentials(job_id: str, user: Dict[str, Any]) -> Optional[Dict[str, str]]:
    with _cred_lock:
        _purge_creds()
        entry = _cred_entries.get(job_id)
        if entry is None:
            return None
        if (
            not user.get("username")
            or user.get("username") != entry.owner_name
            or user.get("id") != entry.owner_id
        ):
            raise NotOwner()
        values = dict(entry.values)
        _drop_cred(job_id)
        return values


# ---- upload directory & cleanup ----------------------------------------------

def restore_dir() -> Path:
    path = config_dir() / "site_restores"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _upload_paths(upload_id: str) -> Tuple[Path, Path]:
    if not _ID_RE.fullmatch(upload_id or ""):
        raise ValueError("Invalid upload ID.")
    base = restore_dir()
    return base / f"{upload_id}.tar.gz", base / f"{upload_id}.json"


def _save_meta(meta_path: Path, meta: Dict[str, Any]) -> None:
    tmp = meta_path.with_suffix(".json.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=2)
    tmp.replace(meta_path)


def _load_meta(upload_id: str) -> Tuple[Path, Path, Dict[str, Any]]:
    archive_path, meta_path = _upload_paths(upload_id)
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FileNotFoundError("Upload session not found or expired.") from exc
    if time.time() - float(meta.get("created_at", 0)) > UPLOAD_TTL_SECONDS:
        delete_upload(upload_id)
        raise FileNotFoundError("Upload session expired.")
    return archive_path, meta_path, meta


def delete_upload(upload_id: str) -> None:
    if not _ID_RE.fullmatch(upload_id or ""):
        return
    archive_path, meta_path = _upload_paths(upload_id)
    for p in (archive_path, meta_path, meta_path.with_suffix(".json.tmp")):
        p.unlink(missing_ok=True)


def cleanup_uploads(now: Optional[float] = None) -> None:
    now = time.time() if now is None else now
    base = restore_dir()
    entries: List[Tuple[float, str]] = []
    for mp in base.glob("*.json"):
        if mp.name.endswith(".json.tmp"):
            continue
        try:
            created = float(json.loads(mp.read_text(encoding="utf-8")).get("created_at", 0))
        except (OSError, ValueError, TypeError):
            created = 0.0
        entries.append((created, mp.stem))
    entries.sort(reverse=True)
    for idx, (created, uid) in enumerate(entries):
        if idx >= MAX_UPLOADS or now - created > UPLOAD_TTL_SECONDS:
            delete_upload(uid)
    for ap in base.glob("*.tar.gz"):
        uid = ap.name[: -len(".tar.gz")]
        if not (base / f"{uid}.json").exists():
            try:
                if now - ap.stat().st_mtime > UPLOAD_TTL_SECONDS:
                    ap.unlink(missing_ok=True)
            except OSError:
                pass


def _sweep_forever() -> None:
    while True:
        time.sleep(120)
        try:
            cleanup_uploads()
        except Exception as exc:
            logger.warning("Site restore cleanup: %s", exc)
        time.sleep(1800)


def start_sweeper() -> None:
    name = "copanel-site-restore-sweeper"
    if not any(t.name == name for t in threading.enumerate()):
        threading.Thread(target=_sweep_forever, name=name, daemon=True).start()


# ---- chunked upload API helpers ----------------------------------------------

def init_upload(filename: str, total_size: int, actor: str, chunk_size: Optional[int] = None) -> Dict[str, Any]:
    cleanup_uploads()
    clean_name = os.path.basename((filename or "").strip())
    if not clean_name or not _ARCHIVE_EXT_RE.search(clean_name):
        raise ValueError("Backup file must be a .tar.gz or .tgz archive.")
    if total_size <= 0:
        raise ValueError("Backup file size must be greater than 0.")
    if total_size > MAX_EXTRACT_BYTES:
        raise ValueError("Backup file exceeds the maximum supported archive size.")

    free = shutil.disk_usage(restore_dir()).free
    needed = total_size + MIN_FREE_BYTES
    if free < needed:
        raise ValueError(
            f"Not enough free disk space for upload: need {needed >> 20} MB, have {free >> 20} MB."
        )

    eff_chunk = DEFAULT_CHUNK_BYTES
    if chunk_size is not None:
        eff_chunk = max(256 * 1024, min(int(chunk_size), MAX_CHUNK_BYTES))

    upload_id = secrets.token_hex(16)
    archive_path, meta_path = _upload_paths(upload_id)
    fd = os.open(archive_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)

    meta = {
        "upload_id": upload_id,
        "actor": actor,
        "filename": clean_name,
        "total_size": int(total_size),
        "chunk_size": eff_chunk,
        "received_bytes": 0,
        "completed": False,
        "created_at": time.time(),
    }
    _save_meta(meta_path, meta)
    return {
        "upload_id": upload_id,
        "chunk_size": eff_chunk,
        "max_chunk_size": MAX_CHUNK_BYTES,
        "total_size": int(total_size),
    }


def open_chunk_writer(upload_id: str, offset: int) -> Tuple[Path, Path, Dict[str, Any]]:
    archive_path, meta_path, meta = _load_meta(upload_id)
    if meta.get("completed"):
        raise ValueError("Upload is already completed.")
    if offset < 0 or offset > int(meta["total_size"]):
        raise ValueError("Invalid chunk offset.")
    expected = int(meta.get("received_bytes", 0))
    if offset > expected:
        raise ValueError(f"Chunk offset {offset} skips ahead of received bytes {expected}.")
    return archive_path, meta_path, meta


def record_chunk_progress(meta_path: Path, meta: Dict[str, Any], new_end: int) -> Dict[str, Any]:
    meta["received_bytes"] = max(int(meta.get("received_bytes", 0)), new_end)
    _save_meta(meta_path, meta)
    return {
        "upload_id": meta["upload_id"],
        "received_bytes": meta["received_bytes"],
        "total_size": meta["total_size"],
    }


def complete_upload(upload_id: str) -> Dict[str, Any]:
    archive_path, meta_path, meta = _load_meta(upload_id)
    actual_size = archive_path.stat().st_size
    expected_size = int(meta["total_size"])
    if actual_size != expected_size:
        raise ValueError(
            f"Incomplete upload: received {actual_size} bytes, expected {expected_size} bytes."
        )
    preview = inspect_archive(archive_path)
    meta["completed"] = True
    meta["preview"] = preview
    _save_meta(meta_path, meta)
    return {"upload_id": upload_id, "preview": preview}


def get_upload_preview(upload_id: str) -> Dict[str, Any]:
    archive_path, _meta_path, meta = _load_meta(upload_id)
    if not meta.get("completed"):
        raise ValueError("Upload is not yet complete.")
    preview = dict(meta.get("preview") or inspect_archive(archive_path))
    _enrich_preview_with_server_state(preview)
    return {"upload_id": upload_id, "preview": preview}


# ---- path & member safety ----------------------------------------------------

def _validate_member_relpath(raw_name: str, prefix: str) -> Optional[str]:
    """Validate a tar member path under prefix and return clean relative path."""
    if not raw_name or "\x00" in raw_name or "\\" in raw_name:
        raise ValueError(f"Unsafe archive path: {raw_name!r}")
    name = raw_name[2:] if raw_name.startswith("./") else raw_name
    while name.startswith("./"):
        name = name[2:]
    if name.startswith("/"):
        raise ValueError(f"Absolute path not allowed in archive: {raw_name!r}")
    parts = [p for p in name.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise ValueError(f"Path traversal ('..') not allowed in archive: {raw_name!r}")
    if not parts:
        return None
    if prefix:
        if parts[0] != prefix:
            return None
        return "/".join(parts[1:])
    return "/".join(parts)


def _check_safe_member_type(member: tarfile.TarInfo) -> None:
    if member.size < 0:
        raise ValueError(f"Negative file size in archive: {member.name!r}")
    if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
        raise ValueError(f"Device or FIFO entry not allowed in archive: {member.name!r}")
    if member.islnk():
        raise ValueError(f"Hard link entry not allowed in archive: {member.name!r}")
    if not (member.isfile() or member.isdir() or member.issym()):
        raise ValueError(f"Unsupported archive entry type for {member.name!r}")


def _validate_symlink_target(root_real: str, rel_link_path: str, linkname: str) -> str:
    if not linkname or "\x00" in linkname or linkname.startswith("/"):
        raise ValueError(f"Unsafe symlink target in archive: {rel_link_path!r} -> {linkname!r}")
    link_parent = os.path.dirname(os.path.join(root_real, rel_link_path))
    resolved = os.path.realpath(os.path.join(link_parent, linkname))
    if resolved != root_real and not resolved.startswith(root_real + os.sep):
        raise ValueError(f"Symlink escapes site root: {rel_link_path!r} -> {linkname!r}")
    return linkname


# ---- target server introspection ---------------------------------------------

def _existing_domains() -> List[str]:
    domains: List[str] = []
    seen = set()
    for engine, filename, content in site_ops.list_vhosts():
        parse = logic.parse_apache_vhost if engine == "apache" else logic.parse_nginx_config
        dom_field = parse(content).get("domain", "")
        for token in dom_field.split():
            tok = token.strip().lower()
            if tok and tok != "_" and tok not in seen:
                seen.add(tok)
                domains.append(tok)
        stem = filename[:-5].lower() if filename.endswith(".conf") else filename.lower()
        if stem and "." in stem and stem not in seen:
            seen.add(stem)
            domains.append(stem)
    return sorted(domains)


def _installed_php_fpm_versions() -> List[str]:
    """Return installed PHP versions that have PHP-FPM available, sorted newest first."""
    versions: List[str] = []
    try:
        for row in logic.list_php_fpm_versions():
            v = str(row.get("version") or "").strip()
            if _PHP_VERSION_RE.fullmatch(v) and v not in versions:
                versions.append(v)
    except Exception:
        pass
    if not versions:
        try:
            for v in logic.get_php_versions():
                if _PHP_VERSION_RE.fullmatch(v) and v not in versions:
                    if logic.detect_php_fpm_socket(v) or os.path.isdir(f"/etc/php/{v}/fpm"):
                        versions.append(v)
        except Exception:
            pass

    def _ver_key(v: str) -> Tuple[int, ...]:
        return tuple(int(p) for p in v.split("."))

    versions.sort(key=_ver_key, reverse=True)
    return versions


def _default_target_php(installed: List[str]) -> Optional[str]:
    if not installed:
        return None
    try:
        active = (logic.get_active_php_version() or "").strip()
        if active in installed:
            return active
    except Exception:
        pass
    return installed[0]


def _db_engine_available(engine: Optional[str]) -> bool:
    if not engine:
        return True
    eng = engine.lower()
    if eng in ("mysql", "mariadb"):
        return bool(shutil.which("mysql") or shutil.which("mariadb"))
    if eng in ("postgresql", "postgres", "pgsql"):
        return bool(shutil.which("psql"))
    return False


# ---- vhost hint parsing (read-only, never copied to live nginx) --------------

def _parse_vhost_hints(engine: str, content: str) -> Dict[str, Any]:
    hints: Dict[str, Any] = {
        "domain": "",
        "aliases": [],
        "docroot": "",
        "php_version": None,
        "proxy_port": None,
        "custom_locations": [],
    }
    if not content:
        return hints

    if engine == "nginx":
        parsed = logic.parse_nginx_config(content)
        tokens = [t.strip().lower() for t in parsed.get("domain", "").split() if t.strip() and t.strip() != "_"]
        if tokens:
            hints["domain"] = tokens[0]
            hints["aliases"] = [t for t in tokens[1:] if t != tokens[0]]
        if parsed.get("root") and parsed["root"] != "N/A":
            hints["docroot"] = parsed["root"]
        m_php = re.search(r"php(\d+\.\d+)-fpm", content)
        if m_php:
            hints["php_version"] = m_php.group(1)
        m_proxy = re.search(r"proxy_pass\s+https?://(?:127\.0\.0\.1|localhost):(\d+)", content)
        if m_proxy:
            try:
                hints["proxy_port"] = int(m_proxy.group(1))
            except ValueError:
                pass
        try:
            tree = nginx_conf.parse(content)
            for server in nginx_conf.server_blocks(tree):
                for loc in server.children("location"):
                    sig = " ".join(loc.args).strip()
                    if sig and sig not in _STANDARD_LOCATIONS and sig not in hints["custom_locations"]:
                        hints["custom_locations"].append(sig)
        except Exception:
            pass
    else:
        parsed = logic.parse_apache_vhost(content)
        tokens = [t.strip().lower() for t in parsed.get("domain", "").split() if t.strip()]
        if tokens:
            hints["domain"] = tokens[0]
            hints["aliases"] = [t for t in tokens[1:] if t != tokens[0]]
        if parsed.get("root") and parsed["root"] != "N/A":
            hints["docroot"] = parsed["root"]
        m_php = re.search(r"php(\d+\.\d+)-fpm", content)
        if m_php:
            hints["php_version"] = m_php.group(1)
    return hints


def _detect_dump_engine(raw_head: bytes) -> str:
    text = raw_head.decode("utf-8", errors="ignore")
    if (
        raw_head.startswith(b"PGDMP")
        or "PostgreSQL database dump" in text
        or "SET statement_timeout =" in text
        or "SET default_table_access_method" in text
    ):
        return "postgresql"
    if "MariaDB dump" in text:
        return "mariadb"
    return "mysql"


# ---- archive inspection ------------------------------------------------------

def inspect_archive(archive_path: Path) -> Dict[str, Any]:
    """Stream-inspect a backup .tar.gz without extracting files to disk."""
    if not archive_path.is_file():
        raise FileNotFoundError("Archive file not found.")

    manifest: Optional[Dict[str, Any]] = None
    vhost_engine = "nginx"
    vhost_content = ""
    db_member_name: Optional[str] = None
    db_dump_size = 0
    db_engine_inferred: Optional[str] = None
    db_name_inferred: Optional[str] = None

    file_count = 0
    total_files_size = 0
    member_count = 0
    has_wp_config = False
    has_wp_version = False
    has_artisan = False
    has_public_index = False
    has_env = False
    has_any_php = False
    has_files_prefix = False

    try:
        with tarfile.open(archive_path, mode="r:gz") as tar:
            for member in tar:
                member_count += 1
                if member_count > MAX_ARCHIVE_MEMBERS:
                    raise ValueError(f"Archive exceeds maximum entry count ({MAX_ARCHIVE_MEMBERS}).")
                _check_safe_member_type(member)

                clean_full = _validate_member_relpath(member.name, "")
                if not clean_full:
                    continue

                if clean_full == "manifest.json" and member.isfile():
                    if member.size > MAX_META_MEMBER_BYTES:
                        raise ValueError("manifest.json is unexpectedly large.")
                    fh = tar.extractfile(member)
                    if fh is not None:
                        try:
                            parsed = json.loads(fh.read(MAX_META_MEMBER_BYTES).decode("utf-8"))
                            if isinstance(parsed, dict):
                                manifest = parsed
                        except Exception as exc:
                            logger.warning("Could not parse manifest.json: %s", exc)
                    continue

                if clean_full.startswith("vhost/") and member.isfile() and not vhost_content:
                    if member.size <= MAX_META_MEMBER_BYTES:
                        parts = clean_full.split("/")
                        if len(parts) >= 2 and parts[1] in ("nginx", "apache"):
                            vhost_engine = parts[1]
                        fh = tar.extractfile(member)
                        if fh is not None:
                            vhost_content = fh.read(MAX_META_MEMBER_BYTES).decode("utf-8", errors="ignore")
                    continue

                if clean_full.startswith("database/") and member.isfile() and not db_member_name:
                    fname = os.path.basename(clean_full)
                    if fname.endswith(".sql.gz") or fname.endswith(".sql"):
                        db_member_name = clean_full
                        db_dump_size = member.size
                        db_name_inferred = (
                            fname[: -len(".sql.gz")] if fname.endswith(".sql.gz") else fname[: -len(".sql")]
                        )
                        fh = tar.extractfile(member)
                        if fh is not None:
                            try:
                                if fname.endswith(".sql.gz"):
                                    with gzip.GzipFile(fileobj=fh, mode="rb") as gz:
                                        head = gz.read(4096)
                                else:
                                    head = fh.read(4096)
                                db_engine_inferred = _detect_dump_engine(head)
                            except Exception:
                                db_engine_inferred = "mysql"
                    continue

                if clean_full == "files" or clean_full.startswith("files/"):
                    has_files_prefix = True
                    rel = clean_full[6:] if clean_full.startswith("files/") else ""
                    if not rel:
                        continue
                    if member.isfile():
                        file_count += 1
                        total_files_size += member.size
                        if total_files_size > MAX_EXTRACT_BYTES:
                            raise ValueError("Archive extracted size exceeds maximum limit.")
                        low = rel.lower()
                        if low == "wp-config.php" or low.endswith("/wp-config.php"):
                            has_wp_config = True
                        if low == "wp-includes/version.php" or low.endswith("/wp-includes/version.php"):
                            has_wp_version = True
                        if low == "artisan":
                            has_artisan = True
                        if low == "public/index.php":
                            has_public_index = True
                        if low == ".env":
                            has_env = True
                        if low.endswith(".php"):
                            has_any_php = True
    except tarfile.TarError as exc:
        raise ValueError(f"Invalid or corrupted .tar.gz archive: {exc}") from exc

    if not has_files_prefix and not db_member_name and not vhost_content and not manifest:
        raise ValueError("Archive does not look like a CoPanel website backup.")

    hints = _parse_vhost_hints(vhost_engine, vhost_content)
    m = manifest or {}
    format_version = int(m.get("format_version") or (1 if manifest else 0))

    domain = str(m.get("domain") or hints.get("domain") or "").strip().lower()
    aliases = m.get("aliases") if isinstance(m.get("aliases"), list) else hints.get("aliases", [])
    aliases = [str(a).strip().lower() for a in aliases if str(a).strip() and str(a).strip().lower() != domain]

    docroot_rel = ""
    if isinstance(m.get("docroot_rel"), str):
        docroot_rel = m["docroot_rel"].strip("/")
    elif m.get("site_folder") and m.get("document_root"):
        try:
            rel = os.path.relpath(str(m["document_root"]), str(m["site_folder"]))
            docroot_rel = "" if rel in (".", "") or rel.startswith("..") else rel.strip("/")
        except ValueError:
            docroot_rel = ""
    elif has_artisan and has_public_index:
        docroot_rel = "public"

    site_type = str(m.get("site_type") or "").strip().lower()
    if site_type not in ("wordpress", "laravel", "php", "static", "proxy"):
        if hints.get("proxy_port") and not has_any_php and file_count == 0:
            site_type = "proxy"
        elif has_wp_config or has_wp_version:
            site_type = "wordpress"
        elif has_artisan:
            site_type = "laravel"
        elif hints.get("php_version") or has_any_php:
            site_type = "php"
        else:
            site_type = "static"

    source_php = m.get("php_version") or hints.get("php_version")
    if source_php is not None:
        source_php = str(source_php).strip() or None

    has_database = bool(db_member_name)
    db_name = str(m.get("db_name") or m.get("database") or db_name_inferred or "").strip() or None
    db_engine = str(m.get("db_engine") or db_engine_inferred or ("mysql" if has_database else "")).strip().lower() or None
    db_charset = str(m.get("db_charset") or ("utf8mb4" if db_engine in ("mysql", "mariadb") else "UTF8") or "") or None

    preview: Dict[str, Any] = {
        "format_version": format_version,
        "has_manifest": manifest is not None,
        "copanel_version": m.get("copanel_version"),
        "domain": domain,
        "aliases": aliases,
        "site_type": site_type,
        "source_php_version": source_php,
        "docroot_rel": docroot_rel,
        "has_database": has_database,
        "db_engine": db_engine,
        "db_name": db_name,
        "db_charset": db_charset,
        "db_dump_member": db_member_name,
        "db_dump_size": db_dump_size,
        "file_count": file_count,
        "total_files_size": total_files_size,
        "archive_size": archive_path.stat().st_size,
        "has_wp_config": has_wp_config,
        "has_env": has_env,
        "vhost_hints": {
            "docroot": hints.get("docroot") or m.get("document_root") or "",
            "proxy_port": hints.get("proxy_port"),
            "custom_locations": hints.get("custom_locations", []),
        },
        "created_at": m.get("created_at"),
    }
    _enrich_preview_with_server_state(preview)
    return preview


def _enrich_preview_with_server_state(preview: Dict[str, Any]) -> None:
    installed_php = _installed_php_fpm_versions()
    default_php = _default_target_php(installed_php)
    existing = _existing_domains()
    domain = (preview.get("domain") or "").strip().lower()
    site_type = preview.get("site_type", "static")
    needs_php = site_type in ("wordpress", "laravel", "php")
    source_php = preview.get("source_php_version")

    warnings: List[str] = []
    if not preview.get("has_manifest"):
        warnings.append("Backup has no manifest.json; settings were inferred from the archive contents.")
    if domain and domain in existing:
        warnings.append(f"Domain '{domain}' already exists on this server. Choose a new domain or remove the existing site first.")
    if needs_php:
        if not installed_php:
            warnings.append(
                "No PHP-FPM version is installed on this server. Install PHP from Web Manager -> PHP before restoring a PHP/WordPress site."
            )
        elif source_php and default_php and source_php != default_php:
            warnings.append(
                f"Backup used PHP {source_php}; this server will default to PHP {default_php}. Check plugin/theme compatibility."
            )
    if preview.get("has_database") and not _db_engine_available(preview.get("db_engine")):
        warnings.append(
            f"Database engine '{preview.get('db_engine')}' is not available on this server. Install it or uncheck database restore."
        )
    if (preview.get("vhost_hints") or {}).get("custom_locations"):
        warnings.append(
            "Original Nginx config had custom location rules. A fresh Nginx vhost will be generated for this server; review custom rules afterward."
        )

    preview["installed_php_versions"] = installed_php
    preview["default_php_version"] = default_php if needs_php else None
    preview["php_blocked"] = bool(needs_php and not installed_php)
    preview["existing_domains"] = existing
    preview["domain_exists"] = bool(domain and domain in existing)
    preview["db_engine_available"] = _db_engine_available(preview.get("db_engine")) if preview.get("has_database") else True
    preview["wp_cli_available"] = bool(shutil.which("wp"))
    preview["warnings"] = warnings


# ---- safe extraction ---------------------------------------------------------

def extract_site_files(
    archive_path: Path,
    target_root: Path,
    job: Optional[Any] = None,
    total_expected_bytes: int = 0,
) -> Dict[str, Any]:
    """Safely stream-extract files/ from archive_path into target_root."""
    target_root.mkdir(parents=True, exist_ok=True)
    root_real = os.path.realpath(str(target_root))

    free = shutil.disk_usage(root_real).free
    if total_expected_bytes and free < total_expected_bytes + MIN_FREE_BYTES:
        raise RuntimeError(
            f"Not enough disk space to extract files: need {(total_expected_bytes + MIN_FREE_BYTES) >> 20} MB, have {free >> 20} MB."
        )

    extracted_files = 0
    extracted_dirs = 0
    extracted_symlinks = 0
    extracted_bytes = 0
    member_count = 0

    with tarfile.open(archive_path, mode="r:gz") as tar:
        for member in tar:
            if job is not None and job.cancel_requested():
                raise JobCancelled()
            member_count += 1
            if member_count > MAX_ARCHIVE_MEMBERS:
                raise ValueError(f"Archive exceeds maximum entry count ({MAX_ARCHIVE_MEMBERS}).")
            _check_safe_member_type(member)

            rel = _validate_member_relpath(member.name, "files")
            if rel is None or rel == "":
                continue

            dest = os.path.join(root_real, rel)
            parent_dir = os.path.dirname(dest)
            os.makedirs(parent_dir, exist_ok=True)
            parent_real = os.path.realpath(parent_dir)
            if parent_real != root_real and not parent_real.startswith(root_real + os.sep):
                raise ValueError(f"Refused path escaping site root: {rel!r}")

            if member.isdir():
                os.makedirs(dest, exist_ok=True)
                dest_real = os.path.realpath(dest)
                if dest_real != root_real and not dest_real.startswith(root_real + os.sep):
                    raise ValueError(f"Directory escapes site root: {rel!r}")
                extracted_dirs += 1
                continue

            if member.issym():
                link_target = _validate_symlink_target(root_real, rel, member.linkname)
                if os.path.lexists(dest):
                    os.unlink(dest)
                os.symlink(link_target, dest)
                extracted_symlinks += 1
                continue

            if member.isfile():
                if os.path.lexists(dest):
                    if os.path.isdir(dest) and not os.path.islink(dest):
                        shutil.rmtree(dest)
                    else:
                        os.unlink(dest)
                src = tar.extractfile(member)
                if src is None:
                    continue
                mode = (member.mode & 0o777) or 0o644
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(dest, flags, mode)
                try:
                    with os.fdopen(fd, "wb") as out:
                        while True:
                            chunk = src.read(STREAM_BUFFER_BYTES)
                            if not chunk:
                                break
                            extracted_bytes += len(chunk)
                            if extracted_bytes > MAX_EXTRACT_BYTES:
                                raise ValueError("Decompression limit exceeded (possible archive bomb).")
                            out.write(chunk)
                except BaseException:
                    try:
                        os.unlink(dest)
                    except OSError:
                        pass
                    raise
                extracted_files += 1
                if job is not None and total_expected_bytes > 0 and (extracted_files % 50 == 0):
                    pct = 10 + int(35 * min(extracted_bytes, total_expected_bytes) / max(total_expected_bytes, 1))
                    job.update(progress=pct)

    return {
        "files": extracted_files,
        "directories": extracted_dirs,
        "symlinks": extracted_symlinks,
        "bytes": extracted_bytes,
    }


# ---- config rewriters --------------------------------------------------------

def _php_single_quote_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def rewrite_wp_config(wp_config_path: Path, db_name: str, db_user: str, db_password: str, db_host: str = "localhost") -> bool:
    """Update DB_NAME, DB_USER, DB_PASSWORD, DB_HOST in wp-config.php safely."""
    if not wp_config_path.is_file():
        return False
    original = wp_config_path.read_text(encoding="utf-8", errors="ignore")
    updated = original
    mapping = (
        ("DB_NAME", db_name),
        ("DB_USER", db_user),
        ("DB_PASSWORD", db_password),
        ("DB_HOST", db_host),
    )
    for key, val in mapping:
        escaped = _php_single_quote_escape(val)
        pattern = re.compile(
            rf"(define\s*\(\s*['\"]{key}['\"]\s*,\s*)(['\"])(?:\\.|(?!\2).)*\2(\s*\)\s*;)",
            re.DOTALL,
        )
        updated = pattern.sub(lambda m, e=escaped: f"{m.group(1)}'{e}'{m.group(3)}", updated, count=1)

    if updated != original:
        wp_config_path.write_text(updated, encoding="utf-8")
        return True
    return False


def _env_quote(value: str) -> str:
    if any(ch in value for ch in (" ", "#", "'", '"', "$", "\\", "\n", "\r")):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
        return f'"{escaped}"'
    return value


def rewrite_laravel_env(
    env_path: Path,
    db_name: str,
    db_user: str,
    db_password: str,
    db_host: str = "127.0.0.1",
    new_domain: Optional[str] = None,
    old_domain: Optional[str] = None,
) -> bool:
    """Update DB_* keys (and APP_URL if domain changed) in a Laravel-style .env."""
    if not env_path.is_file():
        return False
    lines = env_path.read_text(encoding="utf-8", errors="ignore").splitlines(keepends=True)
    updates = {
        "DB_DATABASE": db_name,
        "DB_USERNAME": db_user,
        "DB_PASSWORD": db_password,
        "DB_HOST": db_host,
    }
    changed = False
    out_lines: List[str] = []
    for line in lines:
        m = re.match(r"^(\s*(?:export\s+)?)([A-Za-z0-9_]+)\s*=.*$", line)
        if m:
            prefix, key = m.group(1), m.group(2)
            eol = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
            if key in updates:
                out_lines.append(f"{prefix}{key}={_env_quote(updates[key])}{eol}")
                changed = True
                continue
            if key == "APP_URL" and new_domain and old_domain and new_domain != old_domain and old_domain in line:
                out_lines.append(line.replace(old_domain, new_domain))
                changed = True
                continue
        out_lines.append(line)
    if changed:
        env_path.write_text("".join(out_lines), encoding="utf-8")
    return changed


# ---- database provisioning & streaming import --------------------------------

def _make_db_identifiers(domain: str, engine_obj: Any) -> Tuple[str, str]:
    slug = re.sub(r"[^a-z0-9]+", "_", domain.lower()).strip("_") or "site"
    base = slug[:18].rstrip("_") or "site"
    for _ in range(12):
        suffix = secrets.token_hex(3)
        name = f"{base}_{suffix}"[:64]
        user = f"{base}_{suffix}"[:32]
        try:
            if not engine_obj.database_exists(name) and not engine_obj.user_exists(user):
                return name, user
        except Exception:
            return name, user
    suffix = secrets.token_hex(5)
    return f"site_{suffix}", f"u_{suffix}"


def _provision_database(db_engine: str, domain: str) -> Dict[str, Any]:
    from modules.database_manager.provision import create_database_with_user

    eng = (db_engine or "mysql").lower()
    if eng in ("postgresql", "postgres", "pgsql"):
        from modules.database_manager import postgres as pg
        engine_obj = pg.provisioner()
        normalized_engine = "postgresql"
    else:
        from modules.database_manager.logic import DBManager
        engine_obj = DBManager.provisioner()
        normalized_engine = "mysql"

    db_name, db_user = _make_db_identifiers(domain, engine_obj)
    res = create_database_with_user(engine_obj, db_name, db_user)
    if res.get("status") != "success":
        raise RuntimeError(res.get("message") or "Could not create database and user.")
    conn = dict(res["connection"])
    conn["engine"] = normalized_engine
    return conn


def _drop_database_and_user(db_engine: str, db_name: str, db_user: str) -> None:
    eng = (db_engine or "mysql").lower()
    if eng in ("postgresql", "postgres", "pgsql"):
        from modules.database_manager import postgres as pg
        try:
            pg.delete_database(db_name)
        except Exception as exc:
            logger.warning("Rollback drop PostgreSQL db %s: %s", db_name, exc)
        try:
            pg.delete_user(db_user)
        except Exception as exc:
            logger.warning("Rollback drop PostgreSQL user %s: %s", db_user, exc)
    else:
        from modules.database_manager.logic import DBManager
        try:
            DBManager.delete_database(db_name)
        except Exception as exc:
            logger.warning("Rollback drop MySQL db %s: %s", db_name, exc)
        for host in ("localhost", "127.0.0.1"):
            try:
                DBManager.delete_user(db_user, host)
            except Exception:
                pass


def _import_database_dump(archive_path: Path, dump_member: str, db_engine: str, db_name: str) -> None:
    """Stream the SQL dump from archive_path directly into mysql or psql."""
    eng = (db_engine or "mysql").lower()
    if eng in ("postgresql", "postgres", "pgsql"):
        psql_bin = shutil.which("psql")
        if not psql_bin:
            raise RuntimeError("psql client not found on PATH.")
        argv = ["sudo", "-u", "postgres", psql_bin, "-v", "ON_ERROR_STOP=1", "-d", db_name]
    else:
        mysql_bin = shutil.which("mysql") or shutil.which("mariadb")
        if not mysql_bin:
            raise RuntimeError("mysql / mariadb client not found on PATH.")
        argv = sysexec.prepare_argv([mysql_bin, "-u", "root", db_name], as_root=True)

    is_gzip = dump_member.endswith(".gz")
    with tarfile.open(archive_path, mode="r:gz") as tar:
        member = tar.getmember(dump_member)
        raw_stream = tar.extractfile(member)
        if raw_stream is None:
            raise RuntimeError(f"Could not read database dump '{dump_member}' from archive.")

        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc.stdin is not None
        try:
            reader: Any = gzip.GzipFile(fileobj=raw_stream, mode="rb") if is_gzip else raw_stream
            try:
                while True:
                    chunk = reader.read(STREAM_BUFFER_BYTES)
                    if not chunk:
                        break
                    proc.stdin.write(chunk)
            finally:
                if is_gzip:
                    reader.close()
        except BrokenPipeError:
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
            proc.stdin = None

        stdout, stderr = proc.communicate(timeout=3600)
        if proc.returncode != 0:
            err_msg = (stderr or stdout or b"").decode("utf-8", errors="ignore").strip()
            first_line = err_msg.splitlines()[0] if err_msg else "Database import failed."
            raise RuntimeError(f"Database import failed (exit {proc.returncode}): {first_line}")


def _run_wp_search_replace(doc_root: Path, old_domain: str, new_domain: str) -> Dict[str, Any]:
    wp_bin = shutil.which("wp")
    if not wp_bin:
        return {
            "ran": False,
            "note": "Skipped WordPress URL search-replace because wp-cli is not installed on this server.",
        }
    res = subprocess.run(
        [
            wp_bin,
            "search-replace",
            old_domain,
            new_domain,
            "--all-tables",
            "--precise",
            "--skip-columns=guid",
            f"--path={str(doc_root)}",
            "--allow-root",
        ],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip().splitlines()
        msg = detail[0] if detail else "wp search-replace failed"
        return {"ran": False, "note": f"wp-cli search-replace failed: {msg}"}
    return {"ran": True, "note": f"Updated WordPress URLs from {old_domain} to {new_domain} via wp-cli."}


# ---- Nginx vhost generation from THIS server's template ----------------------

def generate_nginx_vhost(
    *,
    domain: str,
    aliases: List[str],
    doc_root: str,
    site_type: str,
    php_version: Optional[str] = None,
    php_socket: Optional[str] = None,
    proxy_port: Optional[int] = None,
    port: int = 80,
) -> str:
    """Generate a clean Nginx vhost from THIS server's template (never copies uploaded config)."""
    names = [domain]
    for alias in aliases:
        clean = alias.strip().lower()
        if clean and clean not in names:
            try:
                validate_domain(clean)
                names.append(clean)
            except ValueError:
                continue
    if not domain.startswith("www.") and f"www.{domain}" not in names:
        names.append(f"www.{domain}")
    server_name_str = " ".join(names)

    if site_type == "proxy" and proxy_port:
        return (
            f"server {{\n"
            f"    listen {port};\n"
            f"    server_name {server_name_str};\n"
            "    client_max_body_size 500M;\n\n"
            "    location / {\n"
            f"        proxy_pass http://127.0.0.1:{int(proxy_port)};\n"
            "        proxy_set_header Host $host;\n"
            "        proxy_set_header X-Real-IP $remote_addr;\n"
            "        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n"
            "        proxy_set_header X-Forwarded-Proto $scheme;\n\n"
            "        proxy_http_version 1.1;\n"
            "        proxy_set_header Upgrade $http_upgrade;\n"
            '        proxy_set_header Connection "upgrade";\n\n'
            "        proxy_connect_timeout 60s;\n"
            "        proxy_send_timeout 600s;\n"
            "        proxy_read_timeout 600s;\n"
            "    }\n"
            "}\n"
        )

    if php_version:
        sock = php_socket or logic.ensure_php_fpm_socket(php_version)
        return (
            f"server {{\n"
            f"    listen {port};\n"
            f"    server_name {server_name_str};\n"
            f"    root {doc_root};\n"
            "    client_max_body_size 500M;\n\n"
            "    index index.php index.html index.htm;\n\n"
            "    location / {\n"
            "        try_files $uri $uri/ /index.php?$query_string;\n"
            "    }\n\n"
            + (
                "    location ~* /wp-content/uploads/.*\\.php$ {\n"
                "        deny all;\n"
                "    }\n\n"
                if site_type == "wordpress"
                else ""
            )
            + "    location ~ \\.php$ {\n"
            "        include fastcgi_params;\n"
            f"        fastcgi_pass unix:{sock};\n"
            "        fastcgi_param SCRIPT_FILENAME $document_root$fastcgi_script_name;\n"
            "        fastcgi_read_timeout 300;\n"
            "    }\n\n"
            + "    location ~ /\\.(?!well-known) {\n"
            "        deny all;\n"
            "    }\n"
            "}\n"
        )

    return (
        f"server {{\n"
        f"    listen {port};\n"
        f"    server_name {server_name_str};\n"
        f"    root {doc_root};\n"
        "    client_max_body_size 500M;\n\n"
        "    index index.html index.htm;\n\n"
        "    location / {\n"
        "        try_files $uri $uri/ =404;\n"
        "    }\n"
        "}\n"
    )



# ---- custom nginx rules from the backup --------------------------------------

def read_backup_vhost(archive_path: Path) -> Tuple[str, str]:
    """Return (engine, text) of the vhost stored in the backup, or ('', '')."""
    try:
        with tarfile.open(archive_path, "r:*") as tar:
            for member in tar:
                clean = _validate_member_relpath(member.name, "")
                if not clean or not clean.startswith("vhost/") or not member.isfile():
                    continue
                if member.size > MAX_META_MEMBER_BYTES:
                    continue
                parts = clean.split("/")
                engine = parts[1] if len(parts) >= 3 and parts[1] in ("nginx", "apache") else "nginx"
                fh = tar.extractfile(member)
                if fh is None:
                    continue
                return engine, fh.read(MAX_META_MEMBER_BYTES).decode("utf-8", errors="ignore")
    except Exception:
        pass
    return "", ""


def _server_names(domain: str, aliases: List[str]) -> str:
    names = [domain]
    for alias in aliases:
        clean = alias.strip().lower()
        if clean and clean not in names:
            try:
                validate_domain(clean)
                names.append(clean)
            except ValueError:
                continue
    if not domain.startswith("www.") and f"www.{domain}" not in names:
        names.append(f"www.{domain}")
    return " ".join(names)


def plan_vhost(
    archive_path: Path,
    *,
    domain: str,
    aliases: Optional[List[str]],
    doc_root: str,
    site_type: str,
    php_version: Optional[str],
    proxy_port: Optional[int] = None,
) -> Dict[str, Any]:
    """Return the clean template and, when possible, the merged vhost with custom rules."""
    alias_list = aliases if aliases is not None else []
    sock = logic.ensure_php_fpm_socket(php_version) if php_version else None
    template = generate_nginx_vhost(
        domain=domain,
        aliases=alias_list,
        doc_root=doc_root,
        site_type=site_type,
        php_version=php_version,
        php_socket=sock,
        proxy_port=proxy_port,
    )
    engine, source = read_backup_vhost(archive_path)
    plan: Dict[str, Any] = {
        "template": template,
        "source_engine": engine,
        "has_source_vhost": bool(source.strip()),
        "merged": None,
    }
    if engine == "apache":
        plan["merged"] = nginx_vhost_merge.MergeResult(
            False, template, False, reason="The backup vhost is an Apache config; the Nginx template is used."
        ).as_dict()
        return plan
    php_block = ""
    if sock:
        php_block = (
            "location ~ \\.php$ {\n"
            "    include fastcgi_params;\\n"
            f"    fastcgi_pass unix:{sock};\\n"
            "    fastcgi_param SCRIPT_FILENAME $document_root$fastcgi_script_name;\\n"
            "    fastcgi_read_timeout 300;\\n"
            "}"
        )
    header = ["    listen 80;", f"    server_name {_server_names(domain, alias_list)};"]
    if not (site_type == "proxy" and proxy_port):
        header.append(f"    root {doc_root};")
    merged = nginx_vhost_merge.build_merged_vhost(
        source,
        header_lines=header,
        template_text=template,
        template_php_block=php_block,
        php_socket=sock,
        site_type=site_type,
    )
    plan["merged"] = merged.as_dict()
    return plan


def preview_vhost_plan(
    upload_id: str,
    *,
    domain: str,
    aliases: Optional[List[str]] = None,
    php_version: Optional[str] = None,
    target_root: Optional[str] = None,
    proxy_port: Optional[int] = None,
) -> Dict[str, Any]:
    archive_path, _meta, meta = _load_meta(upload_id)
    if not meta.get("completed"):
        raise ValueError("Upload is not yet complete.")
    preview = meta.get("preview") or inspect_archive(archive_path)
    clean_domain = validate_domain(domain)
    site_type = preview["site_type"]
    chosen = None
    if site_type in ("wordpress", "laravel", "php"):
        installed = _installed_php_fpm_versions()
        chosen = (php_version or preview.get("default_php_version") or "").strip() or None
        if chosen not in installed:
            chosen = _default_target_php(installed)
    raw_root = (target_root or "").strip() or f"/var/www/{clean_domain}"
    resolved_root = validate_doc_root(raw_root)
    docroot_rel = (preview.get("docroot_rel") or "").strip("/")
    doc_root_path = (Path(resolved_root) / docroot_rel) if docroot_rel else Path(resolved_root)
    plan = plan_vhost(
        archive_path,
        domain=clean_domain,
        aliases=aliases,
        doc_root=str(doc_root_path),
        site_type=site_type,
        php_version=chosen,
        proxy_port=proxy_port or (preview.get("vhost_hints") or {}).get("proxy_port"),
    )
    merged = plan["merged"] or {}
    plan["default_keep_custom"] = bool(merged.get("ok") and merged.get("custom_detected"))
    return plan

# ---- full restore execution with rollback ------------------------------------

def execute_restore(
    job: Any,
    upload_id: str,
    *,
    domain: str,
    aliases: Optional[List[str]] = None,
    php_version: Optional[str] = None,
    target_root: Optional[str] = None,
    restore_database: bool = True,
    wp_search_replace: bool = False,
    proxy_port: Optional[int] = None,
    keep_custom_nginx: Optional[bool] = None,
    user: Dict[str, Any],
) -> Dict[str, Any]:
    """Run the full site restore with rollback on any error."""
    archive_path, _meta_path, meta = _load_meta(upload_id)
    if not meta.get("completed"):
        raise RuntimeError("Upload is not complete.")

    job.update(progress=3, message="Validating restore options")
    preview = inspect_archive(archive_path)
    clean_domain = validate_domain(domain)
    if clean_domain in preview["existing_domains"]:
        raise RuntimeError(f"Domain '{clean_domain}' already exists on this server.")

    site_type = preview["site_type"]
    needs_php = site_type in ("wordpress", "laravel", "php")
    installed_php = preview["installed_php_versions"]

    chosen_php: Optional[str] = None
    if needs_php:
        if not installed_php:
            raise RuntimeError(
                "No PHP-FPM version is installed on this server. Install PHP from Web Manager -> PHP first."
            )
        chosen_php = (php_version or preview.get("default_php_version") or "").strip()
        if chosen_php not in installed_php:
            raise RuntimeError(
                f"PHP {chosen_php or '(none)'} is not installed on this server. Installed: {', '.join(installed_php)}."
            )

    raw_root = (target_root or "").strip() or f"/var/www/{clean_domain}"
    resolved_root = validate_doc_root(raw_root)
    reason = site_ops.protected_reason(resolved_root)
    if reason:
        raise RuntimeError(f"Refused target folder: {reason}.")
    root_path = Path(resolved_root)
    if root_path.exists() and any(root_path.iterdir()):
        raise RuntimeError(f"Target folder '{resolved_root}' already exists and is not empty.")

    docroot_rel = (preview.get("docroot_rel") or "").strip("/")
    doc_root_path = (root_path / docroot_rel).resolve() if docroot_rel else root_path
    if doc_root_path != root_path and not doc_root_path.is_relative_to(root_path):
        raise RuntimeError("Invalid relative document root.")

    np = logic.ensure_nginx_dirs()
    vhost_filename = logic.sanitize_filename(f"{clean_domain}.conf")
    vhost_path = logic.nginx_available_file(np, vhost_filename)
    if os.path.exists(vhost_path) or os.path.exists(vhost_path + ".disabled"):
        raise RuntimeError(f"Nginx configuration '{vhost_filename}' already exists.")

    want_db = bool(restore_database and preview.get("has_database") and preview.get("db_dump_member"))
    if want_db and not preview.get("db_engine_available"):
        raise RuntimeError(f"Database engine '{preview.get('db_engine')}' is not available on this server.")

    created_root = not root_path.exists()
    created_db: Optional[Tuple[str, str, str]] = None
    created_vhost = False
    notes: List[str] = []

    try:
        # 1. Extract files
        job.update(progress=10, message="Extracting website files")
        extract_summary = extract_site_files(
            archive_path,
            root_path,
            job=job,
            total_expected_bytes=int(preview.get("total_files_size") or 0),
        )
        job.log(f"Extracted {extract_summary['files']} files to {resolved_root}")

        # 2. Provision new DB + user and stream import dump
        db_info: Optional[Dict[str, Any]] = None
        if want_db:
            if job.cancel_requested():
                raise JobCancelled()
            db_engine = preview.get("db_engine") or "mysql"
            job.update(progress=50, message="Creating database and dedicated user")
            db_info = _provision_database(db_engine, clean_domain)
            created_db = (db_info["engine"], db_info["database"], db_info["user"])
            job.log(f"Created {db_info['engine']} database '{db_info['database']}' and user '{db_info['user']}'")

            job.update(progress=58, message="Importing database dump")
            _import_database_dump(archive_path, str(preview["db_dump_member"]), db_info["engine"], db_info["database"])
            job.log("Database dump imported")

            # 3. Rewrite wp-config.php / .env credentials
            job.update(progress=76, message="Updating application database configuration")
            db_host = "127.0.0.1" if db_info["engine"] == "postgresql" else "localhost"
            wp_updated = False
            for candidate in (doc_root_path / "wp-config.php", root_path / "wp-config.php"):
                if candidate.is_file():
                    if rewrite_wp_config(candidate, db_info["database"], db_info["user"], db_info["password"], db_host):
                        wp_updated = True
                        job.log(f"Updated database credentials in {candidate.name}")
                    break
            env_updated = False
            env_file = root_path / ".env"
            if env_file.is_file():
                if rewrite_laravel_env(
                    env_file,
                    db_info["database"],
                    db_info["user"],
                    db_info["password"],
                    db_host="127.0.0.1",
                    new_domain=clean_domain,
                    old_domain=preview.get("domain") or None,
                ):
                    env_updated = True
                    job.log("Updated database credentials in .env")
            if not wp_updated and not env_updated:
                notes.append("No wp-config.php or .env was updated; update your application's database config manually with the generated credentials.")

            old_domain = (preview.get("domain") or "").strip().lower()
            if site_type == "wordpress" and wp_search_replace and old_domain and clean_domain != old_domain:
                job.update(progress=80, message="Updating WordPress URLs")
                sr = _run_wp_search_replace(doc_root_path, old_domain, clean_domain)
                notes.append(sr["note"])
                job.log(sr["note"])

        # 4. Ownership & permissions
        job.update(progress=84, message="Applying file ownership and permissions")
        owner, group = logic.php_fpm_identity(chosen_php or "")
        try:
            uid, gid = ownership.lookup_ids(owner, group)
            ownership.apply_tree(resolved_root, uid, gid)
            job.log(f"Applied ownership {owner}:{group} and permissions")
        except Exception as exc:
            notes.append(f"Permissions note: {exc}")
            job.log(f"Ownership/permissions warning: {exc}", level="warning")

        # 5. Regenerate Nginx vhost from THIS server's template and reload
        job.update(progress=90, message="Creating Nginx virtual host")
        vhost_plan = plan_vhost(
            archive_path,
            domain=clean_domain,
            aliases=aliases if aliases is not None else [],
            doc_root=str(doc_root_path),
            site_type=site_type,
            php_version=chosen_php,
            proxy_port=proxy_port or (preview.get("vhost_hints") or {}).get("proxy_port"),
        )
        merged_plan = vhost_plan.get("merged") or {}
        use_custom = (
            bool(merged_plan.get("ok"))
            and (bool(merged_plan.get("custom_detected")) if keep_custom_nginx is None else bool(keep_custom_nginx))
        )
        vhost_text = merged_plan["vhost"] if use_custom else vhost_plan["template"]
        vhost_mode = "custom" if use_custom else "template"
        Path(vhost_path).write_text(vhost_text, encoding="utf-8")
        if np.style != "rhel":
            logic.enable_nginx_site(np, vhost_filename)
        created_vhost = True

        if keep_custom_nginx and not merged_plan.get("ok"):
            notes.append("Custom Nginx rules were requested but could not be used: " + str(merged_plan.get("reason") or "unknown"))
        if use_custom:
            job.log("Wrote Nginx vhost with custom rules from the backup")
        else:
            job.log("Wrote Nginx vhost from this server's template")

        def _test_and_reload() -> None:
            try:
                logic.nginx_reload_test()
            except subprocess.CalledProcessError as exc:
                detail = (exc.stderr or exc.stdout or "nginx -t failed").strip()
                if "not been booted with systemd" in detail.lower():
                    try:
                        sysexec.run(["nginx", "-t"], timeout=30, check=True)
                        sysexec.run(["nginx", "-s", "reload"], timeout=30, as_root=True, check=True)
                    except subprocess.CalledProcessError as exc2:
                        detail2 = (exc2.stderr or exc2.stdout or "nginx reload failed").strip()
                        raise RuntimeError(f"Nginx configuration test failed: {detail2}") from exc2
                else:
                    raise RuntimeError(f"Nginx configuration test failed: {detail}") from exc

        if not logic.IS_WINDOWS:
            job.update(progress=95, message="Testing and reloading Nginx")
            try:
                _test_and_reload()
            except RuntimeError as ngx_exc:
                if vhost_mode != "custom":
                    raise
                job.log(f"Merged Nginx vhost failed nginx -t ({ngx_exc}); falling back to the clean template", level="warning")
                Path(vhost_path).write_text(vhost_plan["template"], encoding="utf-8")
                vhost_mode = "template_fallback"
                notes.append(
                    "The Nginx config with custom rules from the backup failed nginx -t, so the clean template was used. "
                    "Review the original rules and add them manually if needed."
                )
                _test_and_reload()
            job.log("Nginx configuration tested and reloaded")

    except BaseException as exc:
        job.log(f"Restore failed ({exc}); rolling back partial changes...", level="error")
        if created_vhost:
            try:
                logic.remove_nginx_site(np, vhost_filename)
                if not logic.IS_WINDOWS:
                    try:
                        logic.nginx_reload_test()
                    except Exception:
                        pass
                job.log(f"Rolled back Nginx vhost {vhost_filename}")
            except Exception as rb_exc:
                job.log(f"Rollback warning (vhost): {rb_exc}", level="warning")
        if created_root and root_path.exists():
            try:
                shutil.rmtree(root_path)
                job.log(f"Rolled back site folder {resolved_root}")
            except Exception as rb_exc:
                job.log(f"Rollback warning (folder): {rb_exc}", level="warning")
        if created_db is not None:
            _drop_database_and_user(*created_db)
            job.log(f"Rolled back database '{created_db[1]}' and user '{created_db[2]}'")
        raise

    delete_upload(upload_id)

    source_php = preview.get("source_php_version")
    if chosen_php and source_php and source_php != chosen_php:
        notes.append(f"Source backup used PHP {source_php}; restored with PHP {chosen_php}.")
    if vhost_mode == "custom":
        notes.append("Custom Nginx rules from the backup were kept (PHP socket remapped to this server).")
        for item in merged_plan.get("notes") or []:
            notes.append(item)
    elif vhost_mode == "template" and (merged_plan.get("custom_detected")):
        notes.append("Custom Nginx rules from the backup were not applied (option disabled); the clean template was used.")
    elif (preview.get("vhost_hints") or {}).get("custom_locations") and vhost_mode != "custom":
        notes.append(
            "Original Nginx vhost had custom locations ("
            + ", ".join(preview["vhost_hints"]["custom_locations"][:5])
            + ") — review and add manually if needed."
        )

    raw_result: Dict[str, Any] = {
        "domain": clean_domain,
        "vhost": vhost_filename,
        "vhost_mode": vhost_mode,
        "site_folder": resolved_root,
        "document_root": str(doc_root_path),
        "site_type": site_type,
        "php_version": chosen_php,
        "files": extract_summary["files"],
        "database": (
            {
                "engine": db_info["engine"],
                "host": "127.0.0.1" if db_info["engine"] == "postgresql" else "localhost",
                "name": db_info["database"],
                "user": db_info["user"],
                "password": db_info["password"],
            }
            if db_info
            else None
        ),
        "has_credentials": bool(db_info and db_info.get("password")),
        "notes": notes,
        "next_steps": [
            f"Point DNS A record for {clean_domain} to this server's IP address.",
            "Open SSL Manager to issue an HTTPS certificate for the restored site.",
        ],
    }
    redacted = separate_credentials(job.id, user, raw_result)
    job.update(progress=100, message="Website restored")
    return redacted
