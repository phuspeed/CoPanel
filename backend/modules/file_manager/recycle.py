"""Recycle bin for the File Manager.

Layout (every directory is mode 0700 and owned by the panel process, i.e. root)::

    <bin>/items/<id>/meta.json
    <bin>/items/<id>/data        the trashed file, folder or symlink

Safety rules:

* paths are reached through directory fds opened with ``O_NOFOLLOW``; a
  symlink is moved, copied or deleted as a link and never followed;
* nothing is ever overwritten;
* across filesystems a source is removed only after its copy is complete, and
  only the entries that are still unchanged since they were copied;
* folders holding a mount point are refused and removal never crosses into
  another filesystem;
* an item is ``flock``-ed while it is written, restored or purged.

Functions here take paths whose parent is already resolved and validated by
the router; access control is the router's job.
"""
from __future__ import annotations

import ctypes
import errno
import json
import logging
import os
import re
import stat
import time
import uuid
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

try:
    from core import safe_fs
except ImportError:  # core older than 1.1.15
    safe_fs = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

DEFAULT_BIN_DIR = "/var/lib/copanel/recycle_bin"
BIN_DIR_ENV = "COPANEL_RECYCLE_BIN_DIR"
RETENTION_SECONDS = 30 * 24 * 3600
# Age before a half-written item (interrupted move) is cleaned up.
GARBAGE_GRACE_SECONDS = 3600
# Free space that must remain after a cross-filesystem copy.
SPACE_RESERVE_BYTES = 64 * 1024 * 1024
MOUNTINFO = "/proc/self/mountinfo"

_ID_RE = re.compile(r"[0-9a-f]{32}")
_CHUNK = 1024 * 1024
_RENAME_NOREPLACE = 1

Meta = Dict[str, Any]
Signature = Tuple[int, ...]


class RecycleError(Exception):
    """An expected failure, with the HTTP status the router should answer."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def require_supported() -> None:
    if safe_fs is None or fcntl is None or not safe_fs.supported():
        raise RecycleError(503, "The recycle bin needs CoPanel 1.1.15 or newer on Linux.")


# ---- locations ---------------------------------------------------------------

def bin_dir() -> str:
    return os.path.realpath(os.environ.get(BIN_DIR_ENV, "").strip() or DEFAULT_BIN_DIR)


def _within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def is_inside_bin(path: str) -> bool:
    """True when ``path`` resolves to the bin or something below it."""
    return _within(os.path.realpath(path), bin_dir())


def contains_bin(path: str) -> bool:
    """True when ``path`` is the bin or a folder holding it (links do not count)."""
    if os.path.islink(path):
        return False
    return _within(bin_dir(), os.path.realpath(path))


def _mount_points() -> List[str]:
    try:
        with open(MOUNTINFO, "rb") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        fields = line.split(b" ")
        if len(fields) > 4:
            raw = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m.group(1), 8)]), fields[4])
            out.append(os.fsdecode(raw))
    return out


def has_mount(path: str) -> bool:
    """A mount point at or below ``path`` (also catches same-device bind mounts)."""
    return any(_within(mount, path) for mount in _mount_points())


def _refuse_mounts(path: str) -> None:
    if has_mount(path):
        raise RecycleError(409, "This item is, or contains, a mounted filesystem. Unmount it first.")


# ---- low level ---------------------------------------------------------------

def _load_renameat2():
    try:
        fn = ctypes.CDLL(None, use_errno=True).renameat2
    except (OSError, AttributeError, TypeError):
        return None
    fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    return fn


_renameat2 = _load_renameat2()


def _rename_noreplace(sfd: int, sname: str, dfd: int, dname: str) -> None:
    """Atomic rename that raises ``FileExistsError`` instead of replacing."""
    if _renameat2 is not None:
        if _renameat2(sfd, os.fsencode(sname), dfd, os.fsencode(dname), _RENAME_NOREPLACE) == 0:
            return
        err = ctypes.get_errno()
        if err not in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
            raise OSError(err, os.strerror(err), dname)
    # Filesystem without RENAME_NOREPLACE: claim the name first, then replace
    # only our own empty placeholder.
    is_dir = stat.S_ISDIR(os.stat(sname, dir_fd=sfd, follow_symlinks=False).st_mode)
    if is_dir:
        os.mkdir(dname, 0o700, dir_fd=dfd)
    else:
        os.close(os.open(dname, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dfd))
    try:
        os.rename(sname, dname, src_dir_fd=sfd, dst_dir_fd=dfd)
    except OSError:
        (os.rmdir if is_dir else os.unlink)(dname, dir_fd=dfd)
        raise


def _exists(dfd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _signature(st: os.stat_result) -> Signature:
    if stat.S_ISDIR(st.st_mode):
        return (st.st_ino, stat.S_IFMT(st.st_mode))
    return (st.st_ino, stat.S_IFMT(st.st_mode), st.st_size, st.st_mtime_ns)


def _child(rel: str, name: str) -> str:
    return f"{rel}/{name}" if rel else name


def _remove(pfd: int, name: str, dev: int, manifest: Optional[Dict[str, Signature]] = None, rel: str = "") -> bool:
    """Delete ``name`` in ``pfd`` without following links or leaving device ``dev``.

    With ``manifest`` (removing the source of a copy) entries that are new or
    changed, or that cannot be removed, are kept and False is returned.
    """
    try:
        st = os.stat(name, dir_fd=pfd, follow_symlinks=False)
    except FileNotFoundError:
        return True
    if st.st_dev != dev:
        raise RecycleError(409, "Refusing to delete across filesystems: there is a mount point inside.")
    if manifest is not None and manifest.get(rel) != _signature(st):
        return False
    try:
        if not stat.S_ISDIR(st.st_mode):
            os.unlink(name, dir_fd=pfd)
            return True
        fd = os.open(name, safe_fs.DIR_FLAGS, dir_fd=pfd)
        try:
            complete = True
            for child in os.listdir(fd):
                complete = _remove(fd, child, dev, manifest, _child(rel, child)) and complete
        finally:
            os.close(fd)
        if complete:
            os.rmdir(name, dir_fd=pfd)
        return complete
    except OSError:
        if manifest is None:
            raise
        return False


def _tree_size(pfd: int, name: str, dev: int) -> int:
    st = os.stat(name, dir_fd=pfd, follow_symlinks=False)
    if st.st_dev != dev:
        raise RecycleError(409, "This folder contains another filesystem. Unmount it first.")
    if not stat.S_ISDIR(st.st_mode):
        return st.st_size if stat.S_ISREG(st.st_mode) else 0
    fd = os.open(name, safe_fs.DIR_FLAGS, dir_fd=pfd)
    try:
        return sum(_tree_size(fd, child, dev) for child in os.listdir(fd))
    finally:
        os.close(fd)


def _require_space(dst_fd: int, size: int) -> None:
    vfs = os.fstatvfs(dst_fd)
    if vfs.f_bavail * vfs.f_frsize < size + SPACE_RESERVE_BYTES:
        raise RecycleError(
            507, "Not enough free space to move this item. Free some space or delete it permanently."
        )


def _copy_xattrs(src_fd: int, dst_fd: int) -> None:
    ignorable = (errno.EPERM, errno.ENOTSUP, errno.ENODATA, errno.EINVAL, errno.EACCES)
    try:
        names = os.listxattr(src_fd)
    except OSError as exc:
        if exc.errno in ignorable:
            return
        raise
    for name in names:
        try:
            os.setxattr(dst_fd, name, os.getxattr(src_fd, name))
        except OSError as exc:
            if exc.errno not in ignorable:
                raise


def _apply_metadata(src_fd: int, dst_fd: int, st: os.stat_result) -> None:
    # chown first: it clears setuid bits and file capabilities.
    os.fchown(dst_fd, st.st_uid, st.st_gid)
    os.fchmod(dst_fd, stat.S_IMODE(st.st_mode))
    _copy_xattrs(src_fd, dst_fd)
    os.utime(dst_fd, ns=(st.st_atime_ns, st.st_mtime_ns))


class _Copier:
    """Strict cross-filesystem copy: any problem aborts, so nothing is lost silently."""

    def __init__(self, top_dfd: int, top_name: str, dev: int):
        self.top_dfd = top_dfd
        self.top_name = top_name
        self.dev = dev
        self.manifest: Dict[str, Signature] = {}
        self.hardlinks: Dict[int, str] = {}

    def copy(self, sfd: int, sname: str, dfd: int, dname: str, rel: str = "") -> None:
        st = os.stat(sname, dir_fd=sfd, follow_symlinks=False)
        if st.st_dev != self.dev:
            raise RecycleError(409, "This folder contains another filesystem. Unmount it first.")
        if stat.S_ISDIR(st.st_mode):
            self._directory(sfd, sname, dfd, dname, rel, st)
        elif stat.S_ISREG(st.st_mode):
            self._file(sfd, sname, dfd, dname, rel, st)
        else:
            if stat.S_ISLNK(st.st_mode):
                os.symlink(os.readlink(sname, dir_fd=sfd), dname, dir_fd=dfd)
                os.chown(dname, st.st_uid, st.st_gid, dir_fd=dfd, follow_symlinks=False)
            else:  # fifo, socket, device node
                os.mknod(dname, st.st_mode, st.st_rdev, dir_fd=dfd)
                os.chown(dname, st.st_uid, st.st_gid, dir_fd=dfd, follow_symlinks=False)
                os.chmod(dname, stat.S_IMODE(st.st_mode), dir_fd=dfd)
            os.utime(dname, ns=(st.st_atime_ns, st.st_mtime_ns), dir_fd=dfd, follow_symlinks=False)
        self.manifest[rel] = _signature(st)

    def _directory(self, sfd: int, sname: str, dfd: int, dname: str, rel: str, st: os.stat_result) -> None:
        src = os.open(sname, safe_fs.DIR_FLAGS, dir_fd=sfd)
        try:
            os.mkdir(dname, 0o700, dir_fd=dfd)
            dst = os.open(dname, safe_fs.DIR_FLAGS, dir_fd=dfd)
            try:
                for child in os.listdir(src):
                    self.copy(src, child, dst, child, _child(rel, child))
                _apply_metadata(src, dst, st)
                os.fsync(dst)
            finally:
                os.close(dst)
        finally:
            os.close(src)

    def _file(self, sfd: int, sname: str, dfd: int, dname: str, rel: str, st: os.stat_result) -> None:
        if st.st_nlink > 1 and st.st_ino in self.hardlinks:
            os.link(
                _child(self.top_name, self.hardlinks[st.st_ino]),
                dname,
                src_dir_fd=self.top_dfd,
                dst_dir_fd=dfd,
                follow_symlinks=False,
            )
            return
        src = os.open(sname, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=sfd)
        try:
            if _signature(os.fstat(src)) != _signature(st):
                raise RecycleError(409, "A file changed while it was being moved. Try again.")
            os.set_blocking(src, True)
            dst = os.open(dname, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
            try:
                while True:
                    buf = os.read(src, _CHUNK)
                    if not buf:
                        break
                    view = memoryview(buf)
                    while view:
                        view = view[os.write(dst, view):]
                if _signature(os.fstat(src)) != _signature(st):
                    raise RecycleError(409, "A file changed while it was being moved. Try again.")
                _apply_metadata(src, dst, st)
                os.fsync(dst)
            finally:
                os.close(dst)
        finally:
            os.close(src)
        if st.st_nlink > 1 and rel:
            self.hardlinks[st.st_ino] = rel


# ---- bin storage -------------------------------------------------------------

def _open_private_dir(parent_fd: int, name: str) -> int:
    try:
        os.mkdir(name, 0o700, dir_fd=parent_fd)
    except FileExistsError:
        pass
    fd = os.open(name, safe_fs.DIR_FLAGS, dir_fd=parent_fd)
    st = os.fstat(fd)
    if st.st_uid != os.geteuid():
        os.close(fd)
        raise RecycleError(500, "The recycle bin folder is not owned by the panel user; refusing to use it.")
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.fchmod(fd, 0o700)
    return fd


@contextmanager
def _items_dir() -> Iterator[int]:
    require_supported()
    root = bin_dir()
    fds: List[int] = []
    try:
        try:
            parent, name = safe_fs.split(root)
            safe_fs.makedirs(parent, None, mode=0o700)
            fds.append(safe_fs.open_dir(parent))
            fds.append(_open_private_dir(fds[-1], name))
            fds.append(_open_private_dir(fds[-1], "items"))
        except OSError as exc:
            raise RecycleError(500, f"The recycle bin at {root} is not usable: {exc.strerror or exc}")
        yield fds[-1]
    finally:
        for fd in fds:
            os.close(fd)


@contextmanager
def _locked_item(items_fd: int, item_id: str, *, wait: bool = False) -> Iterator[int]:
    missing = RecycleError(404, "Item not found in the recycle bin.")
    if not _ID_RE.fullmatch(item_id or ""):
        raise missing
    try:
        fd = os.open(item_id, safe_fs.DIR_FLAGS, dir_fd=items_fd)
    except FileNotFoundError:
        raise missing
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise RecycleError(409, "This item is being processed. Try again in a moment.")
        yield fd
    finally:
        os.close(fd)


def _write_meta(item_fd: int, meta: Meta) -> None:
    # ASCII output keeps non-UTF-8 file names (surrogate escapes) round-trippable.
    data = json.dumps(meta).encode("ascii")
    fd = os.open("meta.json.tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600, dir_fd=item_fd)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.rename("meta.json.tmp", "meta.json", src_dir_fd=item_fd, dst_dir_fd=item_fd)
    os.fsync(item_fd)


def _read_meta(item_fd: int) -> Optional[Meta]:
    try:
        fd = os.open("meta.json", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=item_fd)
        with os.fdopen(fd, "rb") as fh:
            meta = json.loads(fh.read())
        path = meta["original_path"]
        if not isinstance(path, str) or not os.path.isabs(path) or os.path.normpath(path) != path:
            return None
        float(meta["deleted_at"])
        str(meta["state"])
        return meta
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _ready_meta(item_fd: int, visible: Callable[[Meta], bool]) -> Meta:
    meta = _read_meta(item_fd)
    if not meta or meta["state"] != "ready" or not _exists(item_fd, "data") or not visible(meta):
        raise RecycleError(404, "Item not found in the recycle bin.")
    return meta


def _destroy(items_fd: int, item_id: str, item_fd: int) -> None:
    """Remove one (locked) item: data first, so a failure leaves it listed."""
    _refuse_mounts(os.path.join(bin_dir(), "items", item_id))
    dev = os.fstat(item_fd).st_dev
    for name in os.listdir(item_fd):
        if name != "meta.json":
            _remove(item_fd, name, dev)
    try:
        os.unlink("meta.json", dir_fd=item_fd)
    except FileNotFoundError:
        pass
    os.rmdir(item_id, dir_fd=items_fd)


def _item_ids(items_fd: int) -> List[str]:
    return [name for name in os.listdir(items_fd) if _ID_RE.fullmatch(name)]


# ---- operations --------------------------------------------------------------

def _ancestor_attrs(folder: str) -> List[List[int]]:
    """uid, gid and mode of each folder level, to recreate missing parents."""
    out, current = [], os.sep
    for part in [p for p in folder.split(os.sep) if p]:
        current = os.path.join(current, part)
        st = os.lstat(current)
        out.append([st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)])
    return out


def trash(path: str, requested_path: str, user: Dict[str, Any]) -> Dict[str, Any]:
    """Move ``path`` (resolved parent + entry name) into the bin."""
    require_supported()
    if path == os.sep or _within(path, bin_dir()) or _within(bin_dir(), path):
        raise RecycleError(400, "The recycle bin, and folders that contain it, cannot be moved to the recycle bin.")
    with safe_fs.parent_of(path) as (pfd, name), _items_dir() as items:
        st = os.stat(name, dir_fd=pfd, follow_symlinks=False)
        _refuse_mounts(path)
        if stat.S_ISDIR(st.st_mode) and st.st_dev != os.fstat(pfd).st_dev:
            raise RecycleError(409, "This item is a mounted filesystem. Unmount it first.")
        item_id = uuid.uuid4().hex
        meta: Meta = {
            "version": 1,
            "state": "ready",
            "original_path": path,
            "requested_path": requested_path,
            "name": name,
            "deleted_at": time.time(),
            "deleted_by": {"id": user.get("id"), "username": user.get("username")},
            "is_dir": stat.S_ISDIR(st.st_mode),
            "is_symlink": stat.S_ISLNK(st.st_mode),
            "size": None if stat.S_ISDIR(st.st_mode) else st.st_size,
            "parents": _ancestor_attrs(os.path.dirname(path)),
        }
        partial = False
        os.mkdir(item_id, 0o700, dir_fd=items)
        with _locked_item(items, item_id, wait=True) as item_fd:
            stored = False
            try:
                _write_meta(item_fd, meta)
                try:
                    _rename_noreplace(pfd, name, item_fd, "data")
                    stored = True
                except OSError as exc:
                    if exc.errno != errno.EXDEV:
                        raise
                    meta["state"] = "copying"
                    _write_meta(item_fd, meta)
                    _require_space(item_fd, _tree_size(pfd, name, st.st_dev))
                    copier = _Copier(item_fd, "data", st.st_dev)
                    copier.copy(pfd, name, item_fd, "data")
                    os.fsync(item_fd)
                    meta["state"] = "ready"
                    _write_meta(item_fd, meta)
                    stored = True
                    partial = not _remove(pfd, name, st.st_dev, copier.manifest)
            except BaseException:
                if not stored:
                    _destroy(items, item_id, item_fd)
                raise
        os.fsync(pfd)
    return {"id": item_id, "path": requested_path, "partial": partial}


def delete_permanently(path: str) -> None:
    """Delete an entry immediately; a symlink is removed, not its target."""
    require_supported()
    if path == os.sep or _within(path, bin_dir()) or _within(bin_dir(), path):
        raise RecycleError(400, "The recycle bin, and folders that contain it, cannot be deleted.")
    with safe_fs.parent_of(path) as (pfd, name):
        st = os.stat(name, dir_fd=pfd, follow_symlinks=False)
        _refuse_mounts(path)
        if stat.S_ISDIR(st.st_mode) and st.st_dev != os.fstat(pfd).st_dev:
            raise RecycleError(409, "This item is a mounted filesystem. Unmount it first.")
        _remove(pfd, name, st.st_dev)


def list_items(visible: Callable[[Meta], bool]) -> List[Meta]:
    out: List[Meta] = []
    with _items_dir() as items:
        for item_id in _item_ids(items):
            try:
                fd = os.open(item_id, safe_fs.DIR_FLAGS, dir_fd=items)
            except OSError:
                continue
            try:
                meta = _read_meta(fd)
                if meta and meta["state"] == "ready" and _exists(fd, "data") and visible(meta):
                    out.append(dict(meta, id=item_id))
            finally:
                os.close(fd)
    out.sort(key=lambda m: m["deleted_at"], reverse=True)
    return out


def delete_item(item_id: str, visible: Callable[[Meta], bool]) -> None:
    with _items_dir() as items, _locked_item(items, item_id) as item_fd:
        _ready_meta(item_fd, visible)
        _destroy(items, item_id, item_fd)


def purge_expired(now: Optional[float] = None) -> int:
    """Drop items past retention and leftovers of interrupted moves."""
    now = time.time() if now is None else now
    purged = 0
    with _items_dir() as items:
        for item_id in _item_ids(items):
            try:
                with _locked_item(items, item_id) as item_fd:
                    meta = _read_meta(item_fd)
                    has_data = _exists(item_fd, "data")
                    if meta and meta["state"] == "ready" and has_data:
                        if now - float(meta["deleted_at"]) < RETENTION_SECONDS:
                            continue
                    else:
                        if now - os.fstat(item_fd).st_mtime < GARBAGE_GRACE_SECONDS:
                            continue
                        # Unreadable metadata next to data: keep it for an admin.
                        if meta is None and has_data:
                            continue
                    _destroy(items, item_id, item_fd)
                    purged += 1
            except (OSError, RecycleError) as exc:
                logger.warning("recycle bin: could not purge %s: %s", item_id, exc)
    return purged


def _has_privileged_content(pfd: int, name: str) -> bool:
    """Device nodes, setuid / setgid files or file capabilities."""
    st = os.stat(name, dir_fd=pfd, follow_symlinks=False)
    if stat.S_ISCHR(st.st_mode) or stat.S_ISBLK(st.st_mode):
        return True
    if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
        return False
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=pfd)
    try:
        if stat.S_ISDIR(st.st_mode):
            return any(_has_privileged_content(fd, child) for child in os.listdir(fd))
        if st.st_mode & (stat.S_ISUID | stat.S_ISGID):
            return True
        try:
            return "security.capability" in os.listxattr(fd)
        except OSError:
            return False
    finally:
        os.close(fd)


def _open_or_create_dir(folder: str, attrs: List[List[int]]) -> Tuple[int, List[str]]:
    """Open ``folder`` without following links, recreating missing levels.

    Returns the fd and the folders whose listing changed.
    """
    changed: List[str] = []
    current = os.sep
    fd = os.open(current, safe_fs.DIR_FLAGS)
    try:
        for level, part in enumerate(p for p in folder.split(os.sep) if p):
            created = False
            try:
                os.mkdir(part, 0o700, dir_fd=fd)
                created = True
                changed.append(current)
            except FileExistsError:
                pass
            current = os.path.join(current, part)
            try:
                nfd = os.open(part, safe_fs.DIR_FLAGS, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise safe_fs.SymlinkRefused(folder)
                raise
            os.close(fd)
            fd = nfd
            if created:
                uid, gid, mode = attrs[level] if level < len(attrs) else (0, 0, 0o755)
                if os.geteuid() == 0:
                    os.fchown(fd, uid, gid)
                os.fchmod(fd, mode)
        return fd, changed
    except BaseException:
        os.close(fd)
        raise


def _restore_names(name: str, is_dir: bool) -> Iterator[str]:
    """``name``, then ``name (1).ext``, ``name (2).ext``, ... within NAME_MAX."""
    yield name
    stem, ext = (name, "") if is_dir else os.path.splitext(name)
    for n in range(1, 1000):
        suffix = f" ({n}){ext}"
        base = stem
        while base and len(os.fsencode(base + suffix)) > 255:
            base = base[:-1]
        yield base + suffix


def _rename_to_free_name(sfd: int, sname: str, dfd: int, name: str, is_dir: bool) -> str:
    for candidate in _restore_names(name, is_dir):
        try:
            _rename_noreplace(sfd, sname, dfd, candidate)
            return candidate
        except FileExistsError:
            continue
    raise RecycleError(409, "Could not find a free name.")


def restore(item_id: str, visible: Callable[[Meta], bool], *, unprivileged: bool) -> Dict[str, Any]:
    """Put an item back; a name clash restores under a suffixed name."""
    with _items_dir() as items, _locked_item(items, item_id) as item_fd:
        meta = _ready_meta(item_fd, visible)
        original = meta["original_path"]
        if is_inside_bin(original):
            raise RecycleError(400, "Cannot restore into the recycle bin.")
        if unprivileged and _has_privileged_content(item_fd, "data"):
            raise RecycleError(
                403, "This item holds setuid files or device nodes. Ask an administrator to restore it."
            )
        data = os.stat("data", dir_fd=item_fd, follow_symlinks=False)
        is_dir = stat.S_ISDIR(data.st_mode)
        parent, name = os.path.split(original)
        parent_fd, changed = _open_or_create_dir(parent, meta.get("parents") or [])
        try:
            try:
                final = _rename_to_free_name(item_fd, "data", parent_fd, name, is_dir)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                temp = f".copanel-restore-{item_id}"
                parent_dev = os.fstat(parent_fd).st_dev
                _remove(parent_fd, temp, parent_dev)  # left by an interrupted restore
                _require_space(parent_fd, _tree_size(item_fd, "data", data.st_dev))
                try:
                    _Copier(parent_fd, temp, data.st_dev).copy(item_fd, "data", parent_fd, temp)
                    final = _rename_to_free_name(parent_fd, temp, parent_fd, name, is_dir)
                except BaseException:
                    _remove(parent_fd, temp, parent_dev)
                    raise
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
        _destroy(items, item_id, item_fd)
    changed.append(parent)
    requested = meta.get("requested_path")
    return {
        "id": item_id,
        "path": os.path.join(parent, final),
        "renamed": final != name,
        "changed_dirs": changed,
        "requested_dir": os.path.dirname(requested) if isinstance(requested, str) else None,
    }
