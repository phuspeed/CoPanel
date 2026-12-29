"""Symlink-safe ownership and permission changes for website folders.

Used by Web Manager's "Fix permissions", by Site Wizard after it provisions a
site, and by File Manager so admin uploads keep the site's owner.
"""
from __future__ import annotations

import logging
import os
import stat
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from core import safe_fs

logger = logging.getLogger(__name__)

DIR_MODE = 0o755
FILE_MODE = 0o644
SECRET_MAX_MODE = 0o640
_REPORT_LIMIT = 50


def is_secret_file(name: str) -> bool:
    return name in ("wp-config.php", ".env") or name.startswith((".env.", "wp-config.php."))


def secret_mode(current: int) -> int:
    """Never wider than 0640; keeps an already stricter mode."""
    return (current & SECRET_MAX_MODE) | 0o400


def file_mode(fd: int, current: int) -> int:
    """0644 by default; preserves existing execute bits on shebang/ELF executables (e.g. artisan)."""
    exec_bits = current & 0o111
    if exec_bits:
        try:
            head = os.pread(fd, 4, 0)
        except OSError:
            head = b""
        if head.startswith((b"#!", b"\x7fELF")):
            return FILE_MODE | exec_bits
    return FILE_MODE


def lookup_ids(user: str, group: str) -> Tuple[int, int]:
    import grp
    import pwd

    try:
        uid = pwd.getpwnam(user).pw_uid
        gid = grp.getgrnam(group).gr_gid
    except KeyError as exc:
        raise RuntimeError(
            f"PHP-FPM user '{user}' (group '{group}') does not exist, so site files would stay owned by root."
        ) from exc
    if uid == 0:
        raise RuntimeError("Refusing to hand website files to root; set a non-root PHP-FPM pool user.")
    return uid, gid


@dataclass
class PermissionSummary:
    directories: int = 0
    files: int = 0
    protected_files: int = 0
    skipped_symlinks: int = 0
    skipped_special: int = 0
    skipped: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def _note(self, bucket: List[str], text: str) -> None:
        if len(bucket) < _REPORT_LIMIT:
            bucket.append(text)


def apply_tree(root: str, uid: int, gid: int, on_progress: Optional[Callable[[int], None]] = None) -> PermissionSummary:
    """Own ``root`` by uid:gid with dirs 0755, files 0644, secrets <= 0640.

    Every change goes through an O_NOFOLLOW file descriptor. Symlinks, special
    files, hard-linked files and other mounted filesystems are left alone.
    """
    result = PermissionSummary()
    root_fd = safe_fs.open_dir(root)

    def _walk_error(exc: OSError) -> None:
        result._note(result.errors, f"{exc.filename}: {exc.strerror}")

    try:
        device = os.fstat(root_fd).st_dev
        for dirpath, dirs, files, dfd in os.fwalk(".", dir_fd=root_fd, follow_symlinks=False, onerror=_walk_error):
            rel = os.path.normpath(dirpath)
            try:
                if os.fstat(dfd).st_dev != device:
                    dirs.clear()
                    result._note(result.skipped, f"{rel}: separate filesystem")
                    continue
                os.fchown(dfd, uid, gid)
                os.fchmod(dfd, DIR_MODE)
                result.directories += 1
            except OSError as exc:
                result._note(result.errors, f"{rel}: {exc.strerror}")
            for name in dirs:
                try:
                    if stat.S_ISLNK(os.stat(name, dir_fd=dfd, follow_symlinks=False).st_mode):
                        result.skipped_symlinks += 1
                except OSError:
                    continue
            for name in files:
                _apply_file(dfd, name, os.path.normpath(os.path.join(rel, name)), uid, gid, result)
            if on_progress:
                on_progress(result.directories + result.files)
    finally:
        os.close(root_fd)
    return result


def _apply_file(dfd: int, name: str, rel: str, uid: int, gid: int, result: PermissionSummary) -> None:
    try:
        st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
        if stat.S_ISLNK(st.st_mode):
            result.skipped_symlinks += 1
            return
        if not stat.S_ISREG(st.st_mode):
            result.skipped_special += 1
            return
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dfd)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
                # A hard link may be the same file as something outside the site.
                result._note(result.skipped, f"{rel}: hard-linked")
                return
            os.fchown(fd, uid, gid)
            if is_secret_file(name):
                os.fchmod(fd, secret_mode(stat.S_IMODE(st.st_mode)))
                result.protected_files += 1
            else:
                os.fchmod(fd, file_mode(fd, stat.S_IMODE(st.st_mode)))
            result.files += 1
        finally:
            os.close(fd)
    except FileNotFoundError:
        return
    except OSError as exc:
        result._note(result.errors, f"{rel}: {exc.strerror}")


def inherit_site_owner(paths: Iterable[str]) -> None:
    """Give new root-owned items inside a website the owner of their folder.

    The owner is taken from the closest parent folder, up to the site folder,
    that is not owned by root. Paths outside every website are not touched.
    """
    if os.name == "nt":
        return
    try:
        _inherit(list(paths))
    except Exception as exc:  # an upload must not fail because of this
        logger.warning("Could not apply the website owner: %s", exc)


def _inherit(paths: List[str]) -> None:
    from . import site_ops

    roots = site_ops.site_roots()
    for path in paths:
        try:
            parent = os.path.realpath(os.path.dirname(os.path.abspath(path)))
            full = os.path.join(parent, os.path.basename(path))
            root = max((r for r in roots if full.startswith(r + os.sep)), key=len, default=None)
            if not root:
                continue
            folder = parent
            while folder == root or folder.startswith(root + os.sep):
                st = safe_fs.lstat(folder)
                if st and st.st_uid != 0:
                    safe_fs.chown_tree(full, (st.st_uid, st.st_gid))
                    break
                folder = os.path.dirname(folder)
        except OSError as exc:
            logger.warning("Could not set the site owner on %s: %s", path, exc)
