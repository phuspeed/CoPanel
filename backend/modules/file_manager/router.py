"""
File Manager Module Router - Role-Based Sandbox
Handles listing, creating, renaming, deleting, moving, reading, and writing files.
Includes full system access for SuperAdmins and isolated sandbox for regular Users.
"""
import os
import json
import base64
import binascii
import shutil
import asyncio
import fnmatch
import logging
import re
import stat
import time
from pathlib import Path
from typing import List, Dict, Any, Optional
from fastapi import APIRouter, HTTPException, Query, Depends, Request
from pydantic import BaseModel, Field
from modules.auth.router import get_current_user
from modules.file_manager import recycle
from core.auth import require_module
try:
    from core.user_home import chown_new, owner_for
except ImportError:  # AppStore zip installed on a core older than 1.1.12
    def chown_new(paths, user, recursive=False):  # type: ignore[no-redef]
        return None

    def owner_for(path, user):  # type: ignore[no-redef]
        return None
try:
    from core import safe_fs
except ImportError:  # core older than 1.1.15: restricted users are refused (fail closed)
    safe_fs = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# Every endpoint also requires the file_manager module grant (superadmin always passes).
router = APIRouter(dependencies=[Depends(require_module("file_manager"))])

IS_WINDOWS = os.name == 'nt'

MODULE_DIR = os.path.dirname(os.path.abspath(__file__))
BOOKMARKS_STORE_DIR = os.path.join(MODULE_DIR, "bookmarks_store")
MAX_BOOKMARKS = 100

def check_safe_path(requested_path: str, user: Dict[str, Any]) -> str:
    """Validate and return safe absolute path depending on User Role."""
    if not requested_path:
        # Default starting location based on role
        if user["role"] == "superadmin":
            requested_path = "C:\\" if IS_WINDOWS else "/"
        else:
            # First permitted folder or fallback
            p_folders = user.get("permitted_folders", "[]")
            if isinstance(p_folders, str):
                try:
                    p_folders = json.loads(p_folders)
                except:
                    p_folders = [p_folders]
            if not p_folders:
                raise HTTPException(
                    status_code=403,
                    detail="Access denied: no folders are assigned to this account.",
                )
            requested_path = p_folders[0]

    # 1. SuperAdmin has unrestricted system-wide access
    if user["role"] == "superadmin":
        return os.path.abspath(requested_path)

    # 2. Regular User is strictly restricted to their permitted directories
    p_folders = user.get("permitted_folders", "[]")
    if isinstance(p_folders, str):
        try:
            p_folders = json.loads(p_folders)
        except:
            p_folders = [p_folders]

    if not isinstance(p_folders, list):
        p_folders = []
    p_folders = [p for p in p_folders if isinstance(p, str) and p.strip() and os.path.isabs(p.strip())]
    if not p_folders:
        # No assigned folders means no file access at all (never a /home fallback).
        raise HTTPException(status_code=403, detail="Access denied: no folders are assigned to this account.")

    try:
        abs_requested = Path(requested_path).resolve()
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(status_code=403, detail="Access denied: invalid path.")

    for p in p_folders:
        try:
            abs_p = Path(p).resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        try:
            allowed = abs_requested == abs_p or abs_requested.is_relative_to(abs_p)
        except AttributeError:
            # Python < 3.9 fallback (not expected on panel hosts)
            prefix = str(abs_p)
            req_s = str(abs_requested)
            allowed = req_s == prefix or req_s.startswith(prefix + os.sep)
        if allowed:
            if recycle.is_inside_bin(str(abs_requested)):
                raise HTTPException(status_code=403, detail="Access denied: this is the recycle bin storage.")
            return str(abs_requested)

    raise HTTPException(
        status_code=403,
        detail=f"Access denied. Normal users are strictly isolated to their home folders: {p_folders}"
    )


def safe_child_name(name: Optional[str]) -> str:
    """Reduce a client-supplied file name to a single safe path component.

    Directory components (``/`` and ``\\``) are stripped; empty, ``.``, ``..``
    and names containing NUL are rejected with 400.
    """
    if not name or "\x00" in name:
        raise HTTPException(status_code=400, detail="Invalid filename.")
    base = name.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    if not base or base in (".", ".."):
        raise HTTPException(status_code=400, detail="Invalid filename.")
    return base


def safe_join(target_dir: str, name: str, user: Dict[str, Any]) -> str:
    """Join ``name`` under ``target_dir`` and re-validate the final path.

    ``check_safe_path`` resolves symlinks for sandboxed users, so a child that
    is (or traverses) a symlink pointing outside the permitted folders is 403.
    The final path must also stay directly inside ``target_dir``.
    """
    candidate = os.path.join(target_dir, name)
    if os.path.dirname(os.path.abspath(candidate)) != os.path.abspath(target_dir):
        raise HTTPException(status_code=400, detail="Invalid filename.")
    return check_safe_path(candidate, user)


CONFLICT_POLICIES = ("overwrite", "skip", "rename", "error")


def _conflict_policy(value: Optional[str], default: str) -> str:
    """Normalize an ``on_conflict`` value; unknown values are rejected with 400."""
    if value is None or value == "":
        return default
    v = str(value).strip().lower()
    if v not in CONFLICT_POLICIES:
        raise HTTPException(status_code=400, detail="on_conflict must be overwrite, skip, rename or error.")
    return v


def _relative_parts(rel: Optional[str]) -> List[str]:
    """Split a client relative path (``site/css/a.css``) into safe components.

    Absolute paths, ``.``/``..``, empty components (``a//b``), backslashes and
    NUL are rejected with 400, so the result can only point below the target.
    """
    if rel is None or rel == "":
        return []
    if "\x00" in rel or "\\" in rel or rel.startswith("/"):
        raise HTTPException(status_code=400, detail="Invalid relative path.")
    parts = rel.split("/")
    if len(parts) > 64:
        raise HTTPException(status_code=400, detail="Relative path is too deep.")
    for part in parts:
        if not part or part in (".", "..") or len(part) > 255:
            raise HTTPException(status_code=400, detail="Invalid relative path.")
    return parts


def _free_name(target_dir: str, name: str) -> str:
    """First ``name (n).ext`` that does not exist in ``target_dir``."""
    stem, ext = os.path.splitext(name)
    if stem == "":  # dotfile such as ".env"
        stem, ext = name, ""
    for n in range(1, 1000):
        candidate = f"{stem} ({n}){ext}"
        if not os.path.lexists(os.path.join(target_dir, candidate)):
            return candidate
    raise HTTPException(status_code=409, detail="Could not find a free name.")


def _is_same_or_inside(path: str, ancestor: str) -> bool:
    p = os.path.realpath(path)
    a = os.path.realpath(ancestor)
    return p == a or p.startswith(a.rstrip(os.sep) + os.sep)


def _restricted(user: Dict[str, Any]) -> bool:
    """Sandboxed user: every filesystem call goes through ``core.safe_fs``."""
    if user.get("role") == "superadmin":
        return False
    if safe_fs is None or not safe_fs.supported():
        raise HTTPException(
            status_code=503,
            detail="This File Manager needs CoPanel 1.1.15 or newer for restricted users. Update CoPanel first.",
        )
    return True


def _refuse_bin_holder(path: str, user: Dict[str, Any]) -> None:
    """Sandboxed users may not move or copy a folder that holds the recycle bin."""
    if user.get("role") != "superadmin" and recycle.contains_bin(path):
        raise HTTPException(status_code=403, detail="Access denied: this folder holds the recycle bin storage.")


def _fs_error(exc: Exception) -> HTTPException:
    """Map filesystem errors to HTTP errors."""
    if isinstance(exc, HTTPException):
        return exc
    if isinstance(exc, recycle.RecycleError):
        return HTTPException(status_code=exc.status, detail=exc.detail)
    if safe_fs is not None and isinstance(exc, safe_fs.SymlinkRefused):
        return HTTPException(status_code=403, detail="Access denied: the path contains a symbolic link or a hard-linked file.")
    if isinstance(exc, FileNotFoundError):
        return HTTPException(status_code=404, detail="Path not found.")
    if isinstance(exc, FileExistsError):
        return HTTPException(status_code=400, detail="Path already exists.")
    if isinstance(exc, PermissionError):
        return HTTPException(status_code=403, detail="Permission denied.")
    if isinstance(exc, (IsADirectoryError, NotADirectoryError)):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


# Schemas
class CreateFileRequest(BaseModel):
    path: str
    content: Optional[str] = ""

class CreateDirRequest(BaseModel):
    path: str

class RenameRequest(BaseModel):
    old_path: str
    new_path: str

class DeleteRequest(BaseModel):
    path: str

class MoveRequest(BaseModel):
    source_path: str
    target_path: str

class WriteFileRequest(BaseModel):
    path: str
    content: str = ""
    # Base64 avoids proxy/WAF false positives when saving legitimate PHP or other code.
    content_b64: Optional[str] = None


class BookmarkEntry(BaseModel):
    path: str
    is_dir: bool
    label: Optional[str] = ""


class BookmarksPayload(BaseModel):
    bookmarks: List[BookmarkEntry]


def _bookmarks_json_path(user_id: int) -> str:
    os.makedirs(BOOKMARKS_STORE_DIR, exist_ok=True)
    return os.path.join(BOOKMARKS_STORE_DIR, f"{user_id}.json")


def _load_bookmarks_raw(user_id: int) -> List[Dict[str, Any]]:
    fp = _bookmarks_json_path(user_id)
    if not os.path.isfile(fp):
        return []
    try:
        with open(fp, "r", encoding="utf-8") as f:
            data = json.load(f)
        items = data.get("bookmarks")
        if not isinstance(items, list):
            return []
        return items
    except Exception:
        return []


def _save_bookmarks_raw(user_id: int, items: List[Dict[str, Any]]) -> None:
    fp = _bookmarks_json_path(user_id)
    payload = {"version": 1, "bookmarks": items}
    tmp = fp + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    os.replace(tmp, fp)


def _normalize_bookmark_entry(it: Dict[str, Any], user: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    p = it.get("path")
    if not p or not isinstance(p, str):
        return None
    try:
        safe = check_safe_path(p, user)
    except HTTPException:
        return None
    abs_p = os.path.abspath(safe)
    label = it.get("label") if isinstance(it.get("label"), str) else ""
    label = label.strip()[:200]
    return {
        "path": abs_p,
        "is_dir": bool(it.get("is_dir", False)),
        "label": label,
    }


@router.get("/bookmarks")
async def get_bookmarks(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Load saved path bookmarks for the current user (JSON file per user id)."""
    uid = user.get("id")
    if uid is None:
        raise HTTPException(status_code=401, detail="Missing user id in session.")
    raw = _load_bookmarks_raw(int(uid))
    seen: set = set()
    out: List[Dict[str, Any]] = []
    for it in raw:
        if not isinstance(it, dict):
            continue
        norm = _normalize_bookmark_entry(it, user)
        if not norm:
            continue
        key = norm["path"]
        if key in seen:
            continue
        seen.add(key)
        out.append(norm)
    return {"status": "success", "bookmarks": out}


@router.put("/bookmarks")
async def put_bookmarks(req: BookmarksPayload, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Replace all bookmarks (validated paths, deduped). Persists to JSON."""
    uid = user.get("id")
    if uid is None:
        raise HTTPException(status_code=401, detail="Missing user id in session.")
    if len(req.bookmarks) > MAX_BOOKMARKS:
        raise HTTPException(status_code=400, detail=f"Too many bookmarks (max {MAX_BOOKMARKS}).")
    seen: set = set()
    out: List[Dict[str, Any]] = []
    for b in req.bookmarks:
        norm = _normalize_bookmark_entry(b.model_dump(), user)
        if not norm:
            continue
        key = norm["path"]
        if key in seen:
            continue
        seen.add(key)
        out.append(norm)
    _save_bookmarks_raw(int(uid), out)
    return {"status": "success", "bookmarks": out}


@router.get("/list")
async def list_directory(
    path: Optional[str] = Query(None),
    must_exist: bool = Query(False),
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    """List directory contents.

    ``must_exist=1`` (used by the typed path bar) returns 404 for a missing
    path instead of an empty listing. Access rules are unchanged: the path is
    always validated by ``check_safe_path`` first. Listing never creates
    folders (missing permitted folders are created at login / user save).
    """
    try:
        target_path = check_safe_path(path, user)
        restricted = _restricted(user)
        if not os.path.exists(target_path):
            if must_exist:
                raise HTTPException(status_code=404, detail="Path not found.")
            return {
                "status": "success",
                "path": target_path,
                "is_dir": False,
                "files": []
            }

        if not os.path.isdir(target_path):
            raise HTTPException(status_code=400, detail="Target path is not a directory.")

        if must_exist and not os.access(target_path, os.R_OK | os.X_OK):
            raise HTTPException(status_code=403, detail="Permission denied.")

        items = []
        try:
            if restricted:
                with safe_fs.dir_fd(target_path) as dfd:
                    entries = list(os.scandir(dfd))
                    for entry in entries:
                        try:
                            lst = os.stat(entry.name, dir_fd=dfd, follow_symlinks=False)
                            is_dir = stat_is_dir(lst.st_mode)
                            items.append({
                                "name": entry.name,
                                "path": os.path.join(target_path, entry.name),
                                "is_dir": is_dir,
                                "is_symlink": stat_is_link(lst.st_mode),
                                "size": lst.st_size,
                                "modified": lst.st_mtime,
                            })
                        except OSError:
                            continue
            else:
                entries = list(os.scandir(target_path))
                for entry in entries:
                    try:
                        stats = entry.stat()
                        items.append({
                            "name": entry.name,
                            "path": os.path.abspath(entry.path),
                            "is_dir": entry.is_dir(),
                            "size": stats.st_size,
                            "modified": stats.st_mtime
                        })
                    except Exception:
                        continue
        except PermissionError:
            raise HTTPException(status_code=403, detail="Permission denied.")

        # Sort: directories first, then files alphabetically
        items.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))

        return {
            "status": "success",
            "path": target_path,
            "files": items
        }
    except Exception as e:
        raise _fs_error(e)


def stat_is_dir(mode: int) -> bool:
    import stat as _stat
    return _stat.S_ISDIR(mode)


def stat_is_link(mode: int) -> bool:
    import stat as _stat
    return _stat.S_ISLNK(mode)


@router.get("/read")
async def read_file(path: str, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Read file content."""
    try:
        target_path = check_safe_path(path, user)
        if not os.path.exists(target_path):
            raise HTTPException(status_code=404, detail="File not found.")

        if not os.path.isfile(target_path):
            raise HTTPException(status_code=400, detail="Path is a directory, not a file.")

        if _restricted(user):
            content = safe_fs.read_bytes(target_path).decode("utf-8", errors="ignore")
        else:
            with open(target_path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()

        return {
            "status": "success",
            "path": target_path,
            "content": content
        }
    except Exception as e:
        raise _fs_error(e)


@router.post("/write")
async def write_file_content(req: WriteFileRequest, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Write content to a file."""
    try:
        target_path = check_safe_path(req.path, user)
        fields = getattr(req, "model_fields_set", None)
        if fields is None:
            fields = getattr(req, "__fields_set__", set())
        if req.content_b64 is not None:
            try:
                req = WriteFileRequest(
                    path=req.path,
                    content=base64.b64decode(req.content_b64, validate=True).decode("utf-8"),
                )
            except (binascii.Error, ValueError, UnicodeDecodeError):
                raise HTTPException(status_code=400, detail="Invalid encoded file content.")
        elif "content" not in fields:
            raise HTTPException(status_code=422, detail="File content is required.")
        if _restricted(user):
            safe_fs.write_bytes(target_path, req.content.encode("utf-8"), owner_for(target_path, user))
        else:
            with open(target_path, "w", encoding="utf-8") as f:
                f.write(req.content)

        return {
            "status": "success",
            "message": "File updated successfully."
        }
    except Exception as e:
        raise _fs_error(e)


@router.post("/create-file")
async def create_file(req: CreateFileRequest, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Create a new file."""
    try:
        target_path = check_safe_path(req.path, user)
        if os.path.lexists(target_path):
            raise HTTPException(status_code=400, detail="Path already exists.")

        if _restricted(user):
            safe_fs.write_bytes(
                target_path, (req.content or "").encode("utf-8"), owner_for(target_path, user), exclusive=True
            )
        else:
            with open(target_path, "w", encoding="utf-8") as f:
                f.write(req.content or "")

        return {
            "status": "success",
            "message": "File created successfully."
        }
    except Exception as e:
        raise _fs_error(e)


@router.post("/create-dir")
async def create_dir(req: CreateDirRequest, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Create a new directory."""
    try:
        target_path = check_safe_path(req.path, user)
        if os.path.lexists(target_path):
            raise HTTPException(status_code=400, detail="Path already exists.")

        if _restricted(user):
            safe_fs.makedirs(target_path, owner_for(target_path, user))
        else:
            os.makedirs(target_path, exist_ok=True)

        return {
            "status": "success",
            "message": "Directory created successfully."
        }
    except Exception as e:
        raise _fs_error(e)


@router.post("/rename")
async def rename_item(req: RenameRequest, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Rename a file or directory."""
    try:
        old_path = check_safe_path(req.old_path, user)
        new_path = check_safe_path(req.new_path, user)

        if not os.path.lexists(old_path):
            raise HTTPException(status_code=404, detail="Source path not found.")

        if os.path.lexists(new_path):
            raise HTTPException(status_code=400, detail="New path already exists.")
        _refuse_bin_holder(old_path, user)

        if _restricted(user):
            safe_fs.rename(old_path, new_path)
        else:
            os.rename(old_path, new_path)

        return {
            "status": "success",
            "message": "Item renamed successfully."
        }
    except Exception as e:
        raise _fs_error(e)


def _delete_path(target_path: str, user: Dict[str, Any]) -> None:
    if recycle.is_inside_bin(target_path) or recycle.contains_bin(target_path):
        raise HTTPException(
            status_code=400,
            detail="The recycle bin, and folders that contain it, cannot be deleted.",
        )
    if _restricted(user):
        safe_fs.remove(target_path)
    elif os.path.isdir(target_path) and not os.path.islink(target_path):
        shutil.rmtree(target_path)
    else:
        os.remove(target_path)


@router.post("/delete")
async def delete_item(req: DeleteRequest, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Delete a file or directory."""
    try:
        target_path = check_safe_path(req.path, user)
        if not os.path.lexists(target_path):
            raise HTTPException(status_code=404, detail="Path not found.")
        _delete_path(target_path, user)

        return {
            "status": "success",
            "message": "Item deleted successfully."
        }
    except Exception as e:
        raise _fs_error(e)


def _move_path(source_path: str, dest: str, user: Dict[str, Any]) -> None:
    if not _restricted(user):
        shutil.move(source_path, dest)
        return
    try:
        safe_fs.rename(source_path, dest)
    except OSError as exc:
        import errno as _errno
        if exc.errno != _errno.EXDEV:
            raise
        # Different filesystem: symlink-safe copy, then delete the source.
        safe_fs.copy(source_path, dest, owner_for(dest, user))
        safe_fs.remove(source_path)


@router.post("/move")
async def move_item(req: MoveRequest, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Move/Cut-and-paste a file or directory."""
    try:
        source_path = check_safe_path(req.source_path, user)
        target_path = check_safe_path(req.target_path, user)

        if not os.path.lexists(source_path):
            raise HTTPException(status_code=404, detail="Source path not found.")

        if os.path.lexists(target_path):
            raise HTTPException(status_code=400, detail="Target path already exists.")
        _refuse_bin_holder(source_path, user)

        _move_path(source_path, target_path, user)

        return {
            "status": "success",
            "message": "Item moved successfully."
        }
    except Exception as e:
        raise _fs_error(e)


class CopyRequest(BaseModel):
    source_paths: List[str]
    target_dir: str
    # None keeps the old behaviour (a clash is copied as ``copy_of_<name>``).
    on_conflict: Optional[str] = None

class MoveMultipleRequest(BaseModel):
    source_paths: List[str]
    target_dir: str
    # None keeps the old behaviour (a clash is overwritten).
    on_conflict: Optional[str] = None

class DeleteMultipleRequest(BaseModel):
    paths: List[str]

class ZipRequest(BaseModel):
    paths: List[str]
    archive_path: str

class ExtractRequest(BaseModel):
    archive_path: str
    target_dir: str

class ChmodRequest(BaseModel):
    paths: List[str]
    mode: str


@router.post("/copy")
async def copy_items(req: CopyRequest, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Copy files and directories to target directory.

    Symbolic links inside a copied tree are copied as links (never followed),
    so a copy can never pull in content from outside the source tree.

    ``on_conflict``: ``rename`` (``name (1).ext``), ``skip``, ``overwrite`` or
    ``error`` (409). Omitted keeps the legacy ``copy_of_<name>`` behaviour.
    """
    try:
        policy = _conflict_policy(req.on_conflict, "legacy") if req.on_conflict else "legacy"
        target_dir = check_safe_path(req.target_dir, user)
        if not os.path.exists(target_dir):
            raise HTTPException(status_code=404, detail="Target directory does not exist.")
        if not os.path.isdir(target_dir):
            raise HTTPException(status_code=400, detail="Target path is not a directory.")
        restricted = _restricted(user)
        copied: List[str] = []
        skipped: List[str] = []

        for p in req.source_paths:
            source_path = check_safe_path(p, user)
            if not os.path.lexists(source_path):
                raise HTTPException(status_code=404, detail=f"Source path not found: {p}")
            if os.path.isdir(source_path) and not os.path.islink(source_path) and _is_same_or_inside(target_dir, source_path):
                raise HTTPException(status_code=400, detail="Cannot copy a folder into itself.")
            _refuse_bin_holder(source_path, user)

            base_name = safe_child_name(os.path.basename(source_path))
            dest = safe_join(target_dir, base_name, user)
            if os.path.lexists(dest):
                same = os.path.realpath(dest) == os.path.realpath(source_path)
                if policy == "legacy":
                    dest = safe_join(target_dir, f"copy_of_{base_name}", user)
                    if os.path.lexists(dest):
                        raise HTTPException(status_code=400, detail=f"Target already exists: {dest}")
                elif policy == "skip":
                    skipped.append(dest)
                    continue
                elif policy == "error":
                    raise HTTPException(status_code=409, detail=f"Target already exists: {dest}")
                elif policy == "rename" or same:
                    dest = safe_join(target_dir, _free_name(target_dir, base_name), user)
                else:  # overwrite
                    _delete_path(dest, user)

            if restricted:
                safe_fs.copy(source_path, dest, owner_for(dest, user))
            elif os.path.isdir(source_path) and not os.path.islink(source_path):
                shutil.copytree(source_path, dest, symlinks=True)
            else:
                shutil.copy2(source_path, dest, follow_symlinks=False)
            copied.append(dest)

        return {"status": "success", "message": "Items copied successfully.", "copied": copied, "skipped": skipped}
    except Exception as e:
        raise _fs_error(e)


@router.post("/move-multiple")
async def move_multiple_items(req: MoveMultipleRequest, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Move multiple files or directories to target directory.

    ``on_conflict``: ``overwrite`` (default, legacy), ``skip``, ``rename`` or
    ``error`` (409). Moving an item onto itself is a no-op; moving a folder
    into itself or one of its sub-folders is refused (400).
    """
    try:
        policy = _conflict_policy(req.on_conflict, "overwrite")
        target_dir = check_safe_path(req.target_dir, user)
        if not os.path.exists(target_dir):
            raise HTTPException(status_code=404, detail="Target directory does not exist.")
        if not os.path.isdir(target_dir):
            raise HTTPException(status_code=400, detail="Target path is not a directory.")
        moved: List[str] = []
        skipped: List[str] = []

        for p in req.source_paths:
            source_path = check_safe_path(p, user)
            if not os.path.lexists(source_path):
                continue
            if os.path.isdir(source_path) and not os.path.islink(source_path) and _is_same_or_inside(target_dir, source_path):
                raise HTTPException(status_code=400, detail="Cannot move a folder into itself.")
            _refuse_bin_holder(source_path, user)

            base_name = safe_child_name(os.path.basename(source_path))
            # Validate the final destination (rejects a symlink pointing outside
            # the sandbox) but keep operating on the in-directory name.
            safe_join(target_dir, base_name, user)
            dest = os.path.join(target_dir, base_name)
            if os.path.abspath(os.path.dirname(source_path)) == os.path.abspath(target_dir):
                skipped.append(dest)  # already there
                continue
            if os.path.lexists(dest):
                if policy == "skip":
                    skipped.append(dest)
                    continue
                if policy == "error":
                    raise HTTPException(status_code=409, detail=f"Target already exists: {dest}")
                if policy == "rename":
                    new_name = _free_name(target_dir, base_name)
                    safe_join(target_dir, new_name, user)
                    dest = os.path.join(target_dir, new_name)
                else:
                    _delete_path(dest, user)

            _move_path(source_path, dest, user)
            moved.append(dest)

        return {"status": "success", "message": "Items moved successfully.", "moved": moved, "skipped": skipped}
    except Exception as e:
        raise _fs_error(e)


@router.post("/delete-multiple")
async def delete_multiple_items(req: DeleteMultipleRequest, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Delete multiple files or directories."""
    try:
        for p in req.paths:
            target_path = check_safe_path(p, user)
            if not os.path.lexists(target_path):
                continue
            _delete_path(target_path, user)

        return {"status": "success", "message": "Items deleted successfully."}
    except Exception as e:
        raise _fs_error(e)


@router.post("/zip")
async def zip_items(req: ZipRequest, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Compress files/folders into a zip archive (symlinks are skipped)."""
    try:
        import zipfile
        archive_path = check_safe_path(req.archive_path, user)

        if not archive_path.endswith('.zip'):
            archive_path = check_safe_path(archive_path + '.zip', user)
        restricted = _restricted(user)
        sources = []
        for p in req.paths:
            abs_p = check_safe_path(p, user)
            if os.path.lexists(abs_p):
                _refuse_bin_holder(abs_p, user)
                sources.append(abs_p)

        if restricted:
            out_fd = safe_fs.open_write(archive_path, owner_for(archive_path, user))
            out_fh = os.fdopen(out_fd, "wb")
        else:
            out_fh = open(archive_path, "wb")
        with out_fh, zipfile.ZipFile(out_fh, 'w', zipfile.ZIP_DEFLATED) as zip_file:
            for abs_p in sources:
                if os.path.isdir(abs_p) and not os.path.islink(abs_p):
                    base_dir = os.path.dirname(abs_p)
                    if restricted:
                        for rel, dfd, name in safe_fs.walk_files(abs_p):
                            fd = safe_fs.open_read_at(dfd, name)
                            with os.fdopen(fd, "rb") as src, zip_file.open(rel.replace('\\', '/'), "w") as dst:
                                shutil.copyfileobj(src, dst, 1024 * 1024)
                    else:
                        for root, dirs, files in os.walk(abs_p):
                            for file in files:
                                file_path = os.path.join(root, file)
                                if os.path.islink(file_path):
                                    continue
                                rel_path = os.path.relpath(file_path, base_dir).replace('\\', '/')
                                zip_file.write(file_path, rel_path)
                elif restricted:
                    fd = safe_fs.open_read(abs_p)
                    with os.fdopen(fd, "rb") as src, zip_file.open(os.path.basename(abs_p), "w") as dst:
                        shutil.copyfileobj(src, dst, 1024 * 1024)
                elif not os.path.islink(abs_p):
                    zip_file.write(abs_p, os.path.basename(abs_p))

        return {"status": "success", "message": "Items compressed successfully."}
    except Exception as e:
        raise _fs_error(e)


def _normalize_zip_member(name: str) -> str:
    """Normalize archive member paths — Windows zips often use backslashes."""
    member = name.replace('\\', '/')
    while member.startswith('/'):
        member = member[1:]
    if len(member) >= 2 and member[1] == ':':
        member = member.split(':', 1)[1].lstrip('/')
    return member


def _assert_extract_dest(dest: str, target_root: str, raw_name: str) -> str:
    """Zip-slip guard: resolved path must stay under target_root."""
    dest_real = os.path.realpath(dest)
    root = os.path.realpath(target_root)
    prefix = root if root.endswith(os.sep) else root + os.sep
    if dest_real != root and not dest_real.startswith(prefix):
        raise HTTPException(status_code=400, detail=f"Unsafe path in archive: {raw_name}")
    return dest_real


def _safe_extract_zip(zip_file, target_dir: str, owner=None, restricted: bool = False) -> List[str]:
    """Extract zip members with normalized paths and directory creation.

    Restricted users: every directory and file is created through
    ``core.safe_fs`` (no symlink is ever followed, new items get ``owner``
    from the fd). Returns the files and directories this call created.
    """
    target_root = os.path.realpath(target_dir)
    created: List[str] = []
    if restricted:
        created.extend(safe_fs.makedirs(target_root, owner))
    else:
        os.makedirs(target_root, exist_ok=True)

    def _mkdirs(path: str) -> None:
        if restricted:
            created.extend(safe_fs.makedirs(path, owner))
            return
        missing = []
        probe = path
        while probe and not os.path.exists(probe):
            missing.append(probe)
            parent = os.path.dirname(probe)
            if parent == probe:
                break
            probe = parent
        os.makedirs(path, exist_ok=True)
        created.extend(reversed(missing))

    for info in zip_file.infolist():
        member = _normalize_zip_member(info.filename)
        if not member or member in ('.', '..'):
            continue
        parts = [p for p in member.split('/') if p not in ('', '.')]
        if any(p == '..' for p in parts):
            raise HTTPException(status_code=400, detail=f"Unsafe path in archive: {info.filename}")

        is_dir = member.endswith('/') or (
            hasattr(info, 'is_dir') and callable(info.is_dir) and info.is_dir()
        )
        if is_dir:
            dir_path = os.path.join(target_root, *parts) if parts else target_root
            _assert_extract_dest(dir_path, target_root, info.filename)
            _mkdirs(dir_path)
            continue

        dest = os.path.join(target_root, *parts)
        _assert_extract_dest(dest, target_root, info.filename)
        parent = os.path.dirname(dest)
        if parent:
            _mkdirs(parent)
        with zip_file.open(info, 'r') as src:
            if restricted:
                safe_fs.write_stream(dest, src, owner)
            else:
                with open(dest, 'wb') as out:
                    shutil.copyfileobj(src, out)
        created.append(dest)
    return created


@router.post("/extract")
async def extract_item(req: ExtractRequest, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Extract a zip archive to the target directory."""
    try:
        import zipfile
        archive_path = check_safe_path(req.archive_path, user)
        target_dir = check_safe_path(req.target_dir, user)

        if not os.path.exists(archive_path):
            raise HTTPException(status_code=404, detail="Archive file not found.")
        restricted = _restricted(user)
        if restricted:
            fd = safe_fs.open_read(archive_path)
            src = os.fdopen(fd, "rb")
        else:
            src = open(archive_path, "rb")
        with src:
            if not zipfile.is_zipfile(src):
                raise HTTPException(status_code=400, detail="Path is not a valid zip file.")
            src.seek(0)
            target_existed = os.path.isdir(target_dir)
            with zipfile.ZipFile(src, 'r') as zip_file:
                created = _safe_extract_zip(
                    zip_file, target_dir, owner_for(target_dir, user) if restricted else None, restricted
                )
        if not restricted:
            chown_new(([] if target_existed else [target_dir]) + created, user)
            _inherit_site_owner(([] if target_existed else [target_dir]) + created)

        return {"status": "success", "message": "Archive extracted successfully."}
    except Exception as e:
        raise _fs_error(e)


@router.post("/chmod")
async def chmod_items(req: ChmodRequest, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Change item permissions.

    Restricted users cannot set setuid / setgid / sticky bits, and symlinks
    are never followed.
    """
    try:
        mode_str = req.mode
        if not mode_str:
            mode_str = "755"

        try:
            mode_int = int(mode_str, 8)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid octal mode string.")
        if mode_int < 0 or mode_int > 0o7777:
            raise HTTPException(status_code=400, detail="Invalid octal mode string.")
        restricted = _restricted(user)
        if restricted:
            mode_int &= 0o777

        for p in req.paths:
            abs_p = check_safe_path(p, user)
            if not os.path.lexists(abs_p):
                continue
            try:
                if restricted:
                    safe_fs.chmod(abs_p, mode_int)
                else:
                    os.chmod(abs_p, mode_int)
            except Exception as exc:
                if safe_fs is not None and isinstance(exc, safe_fs.SymlinkRefused):
                    raise
                continue

        return {"status": "success", "message": "Permissions updated successfully."}
    except Exception as e:
        raise _fs_error(e)


from fastapi import File, UploadFile
from fastapi.responses import FileResponse, StreamingResponse


@router.get("/download")
async def download_file(path: str, user: Dict[str, Any] = Depends(get_current_user)):
    """Download a file."""
    try:
        target_path = check_safe_path(path, user)
        if not os.path.exists(target_path):
            raise HTTPException(status_code=404, detail="File not found.")
        if not os.path.isfile(target_path):
            raise HTTPException(status_code=400, detail="Path is a directory, not a file.")

        if _restricted(user):
            fd = safe_fs.open_read(target_path)
            size = os.fstat(fd).st_size
            fh = os.fdopen(fd, "rb")

            def _iter():
                with fh:
                    while True:
                        chunk = fh.read(1024 * 1024)
                        if not chunk:
                            break
                        yield chunk

            from urllib.parse import quote as _q
            name = os.path.basename(target_path)
            return StreamingResponse(
                _iter(),
                media_type="application/octet-stream",
                headers={
                    "Content-Length": str(size),
                    "Content-Disposition": f"attachment; filename*=utf-8''{_q(name)}",
                },
            )
        return FileResponse(
            path=target_path,
            filename=os.path.basename(target_path),
            media_type="application/octet-stream"
        )
    except Exception as e:
        raise _fs_error(e)


def _inherit_site_owner(paths: List[str]) -> None:
    """Admin uploads into a website take that folder's owner (Web Manager rule)."""
    try:
        from modules.web_manager.ownership import inherit_site_owner
    except ImportError:
        return
    inherit_site_owner(paths)


@router.post("/upload")
async def upload_file(
    path: Optional[str] = Query(None),
    file: UploadFile = File(...),
    on_conflict: Optional[str] = None,
    relative_path: Optional[str] = None,
    user: Dict[str, Any] = Depends(get_current_user),
    request: Request = None,
) -> Dict[str, Any]:
    """Upload a file to the target directory.

    ``relative_path`` (folder upload, e.g. ``site/css/a.css``) places the file
    in sub-folders of ``path``, creating them as needed. Every component is
    validated (no ``..``, absolute paths, backslashes or NUL) and the final
    folder is re-checked with ``check_safe_path``.

    ``on_conflict`` when the file exists: ``overwrite`` (default, legacy),
    ``skip``, ``rename`` (``name (1).ext``) or ``error`` (409).
    """
    try:
        if request is not None and (path is None or relative_path is None):
            form = await request.form()
            if path is None and isinstance(form.get("path"), str):
                path = form.get("path")
            if relative_path is None and isinstance(form.get("relative_path"), str):
                relative_path = form.get("relative_path")
        if path is None:
            raise HTTPException(status_code=422, detail="Upload path is required.")
        policy = _conflict_policy(on_conflict, "overwrite")
        target_dir = check_safe_path(path, user)
        if not os.path.isdir(target_dir):
            raise HTTPException(status_code=400, detail="Path is not a directory.")
        restricted = _restricted(user)

        parts = _relative_parts(relative_path)
        if parts:
            filename = parts[-1]
            if "\x00" in filename:
                raise HTTPException(status_code=400, detail="Invalid filename.")
            sub_dirs = parts[:-1]
        else:
            if not file.filename:
                raise HTTPException(status_code=400, detail="Missing filename.")
            filename = safe_child_name(file.filename)
            sub_dirs = []

        dest_dir = target_dir
        created: List[str] = []
        for comp in sub_dirs:
            nxt = safe_join(dest_dir, comp, user)
            if os.path.lexists(nxt):
                if os.path.islink(nxt) or not os.path.isdir(nxt):
                    raise HTTPException(status_code=400, detail=f"Not a folder: {comp}")
            else:
                if restricted:
                    safe_fs.mkdir(nxt, owner_for(nxt, user))
                else:
                    os.mkdir(nxt)
                created.append(nxt)
            dest_dir = nxt

        file_path = safe_join(dest_dir, filename, user)
        if os.path.lexists(file_path):
            if os.path.isdir(file_path) and not os.path.islink(file_path):
                if policy == "skip":
                    return {"status": "skipped", "path": file_path, "message": f"'{filename}' exists; skipped."}
                if policy != "rename":
                    raise HTTPException(status_code=409 if policy == "error" else 400,
                                        detail="A directory with that name already exists.")
            if policy == "skip":
                return {"status": "skipped", "path": file_path, "message": f"'{filename}' exists; skipped."}
            if policy == "error":
                raise HTTPException(status_code=409, detail=f"'{filename}' already exists.")
            if policy == "rename":
                filename = _free_name(dest_dir, filename)
                file_path = safe_join(dest_dir, filename, user)

        if restricted:
            safe_fs.write_stream(file_path, file.file, owner_for(file_path, user))
        else:
            with open(file_path, "wb") as buffer:
                shutil.copyfileobj(file.file, buffer)
            _inherit_site_owner(created + [file_path])

        return {
            "status": "success",
            "path": file_path,
            "message": f"File '{filename}' uploaded successfully."
        }
    except Exception as e:
        raise _fs_error(e)


# ---- recursive search -------------------------------------------------------

SEARCH_DEFAULT_MAX_RESULTS = 200
SEARCH_MAX_RESULTS_CAP = 500
SEARCH_DEFAULT_MAX_DEPTH = 8
SEARCH_MAX_DEPTH_CAP = 15
SEARCH_TIME_BUDGET_SEC = 5.0
SEARCH_MAX_QUERY_LEN = 200
# Pseudo filesystems skipped when the search starts at the filesystem root.
PSEUDO_FS_AT_ROOT = frozenset({"proc", "sys", "dev"})


def _search_matcher(query: str):
    """Case-insensitive substring match, or glob match when the query has * or ?."""
    needle = query.casefold()
    if "*" in query or "?" in query:
        rx = re.compile(fnmatch.translate(needle))
        return lambda name: rx.match(name.casefold()) is not None
    return lambda name: needle in name.casefold()


def _clamp(value: Optional[int], default: int, cap: int, minimum: int = 1) -> int:
    if value is None:
        return default
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(cap, v))


def _rel_depth(rel: str) -> int:
    rel = rel.replace("\\", "/").strip("/")
    if rel in ("", "."):
        return 0
    return rel.count("/") + 1


def _result_item(root: str, parent: str, name: str, lst: os.stat_result, target: os.stat_result) -> Dict[str, Any]:
    full = os.path.abspath(os.path.join(parent, name))
    rel = os.path.relpath(full, root).replace(os.sep, "/")
    return {
        "name": name,
        "path": full,
        "relative_path": rel,
        "parent_dir": os.path.dirname(full),
        "is_dir": stat.S_ISDIR(target.st_mode),
        "is_symlink": stat.S_ISLNK(lst.st_mode),
        "size": target.st_size,
        "modified": target.st_mtime,
        "mtime": target.st_mtime,
        "permissions": stat.filemode(lst.st_mode),
    }


class _SearchState:
    def __init__(self, matcher, max_results: int, deadline: float) -> None:
        self.matcher = matcher
        self.max_results = max_results
        self.deadline = deadline
        self.results: List[Dict[str, Any]] = []
        self.truncated = False
        self.stop = False

    def timed_out(self) -> bool:
        if time.monotonic() > self.deadline:
            self.truncated = True
            self.stop = True
            return True
        return False

    def add(self, item: Dict[str, Any]) -> None:
        if len(self.results) >= self.max_results:
            self.truncated = True
            self.stop = True
            return
        self.results.append(item)


def _search_plain(root: str, state: _SearchState, max_depth: int) -> None:
    """Superadmin walk: never follows symlinks, skips pseudo and other filesystems."""
    skip_pseudo = os.path.abspath(root) == os.sep
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False, onerror=lambda _e: None):
        if state.timed_out():
            return
        rel = os.path.relpath(dirpath, root)
        depth = _rel_depth(rel)
        if depth >= max_depth:
            # This directory is already at the deepest allowed level, so its
            # children would be deeper than max_depth.
            if dirnames or filenames:
                state.truncated = True
            dirnames[:] = []
            continue
        here = sorted(dirnames, key=str.lower) + sorted(filenames, key=str.lower)

        descend: List[str] = []
        for d in dirnames:
            full = os.path.join(dirpath, d)
            if skip_pseudo and depth == 0 and d in PSEUDO_FS_AT_ROOT:
                continue
            try:
                lst = os.lstat(full)
            except OSError:
                continue
            if stat.S_ISLNK(lst.st_mode):
                continue
            descend.append(d)
        dirnames[:] = sorted(descend, key=str.lower)

        for name in here:
            if state.timed_out():
                return
            if not state.matcher(name):
                continue
            full = os.path.join(dirpath, name)
            try:
                lst = os.lstat(full)
            except OSError:
                continue
            target = lst
            if stat.S_ISLNK(lst.st_mode):
                try:
                    target = os.stat(full)
                except OSError:
                    target = lst
            state.add(_result_item(root, dirpath, name, lst, target))
            if state.stop:
                return


def _listdir_fd(dfd: int) -> List[str]:
    try:
        return os.listdir(dfd)
    except OSError:
        return []


def _search_restricted(root: str, state: _SearchState, max_depth: int) -> None:
    """Sandboxed walk through pinned directory fds (no symlink is ever followed)."""
    bin_path = recycle.bin_dir()
    with safe_fs.dir_fd(root) as root_fd:
        for dirpath, dirnames, filenames, dfd in os.fwalk(
            ".", topdown=True, dir_fd=root_fd, follow_symlinks=False, onerror=lambda _e: None
        ):
            if state.timed_out():
                return
            rel_dir = os.path.normpath(dirpath)
            depth = _rel_depth(rel_dir)
            parent = root if rel_dir == "." else os.path.join(root, rel_dir)
            if depth >= max_depth:
                if dirnames or filenames:
                    state.truncated = True
                dirnames[:] = []
                continue

            descend: List[str] = []
            for d in dirnames:
                try:
                    lst = os.stat(d, dir_fd=dfd, follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISDIR(lst.st_mode) and os.path.join(parent, d) != bin_path:
                    descend.append(d)
            dirnames[:] = sorted(descend, key=str.lower)

            for name in sorted(_listdir_fd(dfd), key=str.lower):
                if state.timed_out():
                    return
                if not state.matcher(name):
                    continue
                try:
                    lst = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                except OSError:
                    continue
                state.add(_result_item(root, parent, name, lst, lst))
                if state.stop:
                    return


def run_search(
    root: str,
    query: str,
    restricted: bool,
    max_results: int,
    max_depth: int,
    time_budget: float = SEARCH_TIME_BUDGET_SEC,
) -> Dict[str, Any]:
    state = _SearchState(_search_matcher(query), max_results, time.monotonic() + time_budget)
    if restricted:
        _search_restricted(root, state, max_depth)
    else:
        _search_plain(root, state, max_depth)
    results = state.results
    results.sort(key=lambda x: (not x["is_dir"], x["relative_path"].lower()))
    return {"results": results, "truncated": state.truncated}


@router.get("/search")
async def search_files(
    path: Optional[str] = Query(None),
    q: str = Query("", max_length=SEARCH_MAX_QUERY_LEN),
    recursive: bool = Query(True),
    max_results: Optional[int] = Query(None),
    max_depth: Optional[int] = Query(None),
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    """Search file and folder names below ``path``.

    The root is validated with ``check_safe_path`` (sandboxed users cannot
    search outside their permitted folders). Symlinks are never followed, so
    symlink loops cannot trap the walk. ``max_depth`` (default 8, max 15),
    ``max_results`` (default 200, max 500) and a short time budget bound the
    work; ``truncated`` is true when any limit stopped the search early.
    With ``recursive=false`` only the folder itself is searched.
    """
    try:
        if "\x00" in (path or "") or "\x00" in q:
            raise HTTPException(status_code=400, detail="Invalid path.")
        root = check_safe_path(path, user)
        restricted = _restricted(user)
        if not os.path.exists(root):
            raise HTTPException(status_code=404, detail="Path not found.")
        if not os.path.isdir(root):
            raise HTTPException(status_code=400, detail="Target path is not a directory.")
        query = q.strip()
        limit_results = _clamp(max_results, SEARCH_DEFAULT_MAX_RESULTS, SEARCH_MAX_RESULTS_CAP)
        limit_depth = _clamp(max_depth, SEARCH_DEFAULT_MAX_DEPTH, SEARCH_MAX_DEPTH_CAP, minimum=0)
        if not recursive:
            limit_depth = 1
        elif limit_depth < 1:
            limit_depth = 1
        if not query:
            return {"status": "success", "path": root, "query": query, "results": [], "truncated": False}
        found = await asyncio.to_thread(
            run_search, root, query, restricted, limit_results, limit_depth, SEARCH_TIME_BUDGET_SEC
        )
        return {
            "status": "success",
            "path": root,
            "query": query,
            "recursive": recursive,
            "max_results": limit_results,
            "max_depth": limit_depth,
            "results": found["results"],
            "truncated": found["truncated"],
        }
    except Exception as e:
        raise _fs_error(e)


# ---- recycle bin --------------------------------------------------------------
#
# Separate endpoints on purpose: ``/delete`` and ``/delete-multiple`` keep
# deleting permanently for existing callers, and an older server answers 404
# instead of silently deleting when the UI asks for the recycle bin.

MAX_BATCH = 1000


class TrashIdsRequest(BaseModel):
    ids: List[str]


def _entry_path(path: str, user: Dict[str, Any]) -> str:
    """Absolute path of the entry itself.

    The parent folder is resolved and validated; the last component is never
    followed, so a symlink is trashed or deleted as a link.
    """
    if not path or "\x00" in path:
        raise HTTPException(status_code=400, detail="Invalid path.")
    parent, name = os.path.split(os.path.abspath(path))
    if not name:
        raise HTTPException(status_code=400, detail="The filesystem root cannot be deleted.")
    if _restricted(user):
        return os.path.join(check_safe_path(parent, user), name)
    return os.path.join(os.path.realpath(parent), name)


def _batch(keys: List[str], action) -> tuple:
    """Run ``action`` per key; raise only when nothing at all succeeded."""
    if len(keys) > MAX_BATCH:
        raise HTTPException(status_code=400, detail=f"Too many items (max {MAX_BATCH}).")
    done: List[Any] = []
    failed: List[Dict[str, Any]] = []
    for key in keys:
        try:
            done.append(action(key))
        except Exception as exc:
            err = _fs_error(exc)
            failed.append({"key": key, "status": err.status_code, "detail": err.detail})
    if failed and not done:
        raise HTTPException(status_code=failed[0]["status"], detail=failed[0]["detail"])
    return done, failed


def _selected_entries(paths: List[str], user: Dict[str, Any]) -> List[str]:
    """Drop duplicates and items already covered by a selected parent folder."""
    entries: Dict[str, str] = {}
    rejected: List[str] = []
    for p in paths:
        try:
            entries.setdefault(_entry_path(p, user), p)
        except HTTPException:
            rejected.append(p)  # reported per item by the action
    folders = [e for e in entries if os.path.isdir(e) and not os.path.islink(e)]
    return rejected + [
        original
        for entry, original in entries.items()
        if not any(entry.startswith(f.rstrip(os.sep) + os.sep) for f in folders)
    ]


def _purge_quietly() -> None:
    """Lazy retention: expired items are dropped whenever the bin is used."""
    try:
        recycle.purge_expired()
    except Exception as exc:
        logger.warning("recycle bin purge failed: %s", exc)


def _visible_in_bin(user: Dict[str, Any]):
    """Sandboxed users see an item only if it was inside their permitted folders."""
    if not _restricted(user):
        return lambda _meta: True

    def visible(meta: Dict[str, Any]) -> bool:
        parent = os.path.dirname(meta["original_path"])
        try:
            return check_safe_path(parent, user) == parent
        except HTTPException:
            return False

    return visible


def _display(text: str) -> str:
    """File names that are not valid UTF-8 cannot be sent as JSON as-is."""
    return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def _trash_paths(paths: List[str], user: Dict[str, Any]) -> Dict[str, Any]:
    recycle.require_supported()
    _purge_quietly()

    def one(path: str) -> Dict[str, Any]:
        entry = _entry_path(path, user)
        return recycle.trash(entry, os.path.abspath(path), user)

    done, failed = _batch(_selected_entries(paths, user), one)
    for item in done:
        item["path"] = _display(item["path"])
    return {"status": "success", "trashed": done, "failed": failed}


def _delete_paths_permanently(paths: List[str], user: Dict[str, Any]) -> Dict[str, Any]:
    def one(path: str) -> str:
        recycle.delete_permanently(_entry_path(path, user))
        return path

    done, failed = _batch(_selected_entries(paths, user), one)
    return {"status": "success", "deleted": done, "failed": failed}


def _list_bin(user: Dict[str, Any]) -> Dict[str, Any]:
    visible = _visible_in_bin(user)
    _purge_quietly()
    items = [
        {
            "id": m["id"],
            "name": _display(m.get("name") or os.path.basename(m["original_path"])),
            "original_path": _display(m["original_path"]),
            "deleted_at": m["deleted_at"],
            "expires_at": m["deleted_at"] + recycle.RETENTION_SECONDS,
            "is_dir": bool(m.get("is_dir")),
            "is_symlink": bool(m.get("is_symlink")),
            "size": m.get("size"),
        }
        for m in recycle.list_items(visible)
    ]
    return {"status": "success", "items": items, "retention_days": recycle.RETENTION_SECONDS // 86400}


def _restore_items(ids: List[str], user: Dict[str, Any]) -> Dict[str, Any]:
    visible = _visible_in_bin(user)
    restricted = _restricted(user)
    _purge_quietly()

    def one(item_id: str) -> Dict[str, Any]:
        result = recycle.restore(item_id, visible, unprivileged=restricted)
        requested = result.pop("requested_dir")
        # The folder as the deleting client named it (it may differ through a symlink).
        if requested and not restricted:
            result["changed_dirs"].append(requested)
        result["changed_dirs"] = [_display(d) for d in result["changed_dirs"]]
        result["path"] = _display(result["path"])
        return result

    done, failed = _batch(ids, one)
    return {"status": "success", "restored": done, "failed": failed}


def _delete_bin_items(ids: Optional[List[str]], user: Dict[str, Any]) -> Dict[str, Any]:
    """Permanently delete bin items; ``ids=None`` empties everything visible."""
    visible = _visible_in_bin(user)
    _purge_quietly()
    if ids is None:
        ids = [m["id"] for m in recycle.list_items(visible)]

    def one(item_id: str) -> str:
        recycle.delete_item(item_id, visible)
        return item_id

    done: List[str] = []
    failed: List[Dict[str, Any]] = []
    for start in range(0, len(ids), MAX_BATCH):
        ok, bad = _batch(ids[start:start + MAX_BATCH], one)
        done += ok
        failed += bad
    return {"status": "success", "deleted": done, "failed": failed}


async def _run_bin(func, *args) -> Dict[str, Any]:
    try:
        return await asyncio.to_thread(func, *args)
    except Exception as e:
        raise _fs_error(e)


@router.post("/trash")
async def trash_items(req: DeleteMultipleRequest, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Move files or folders to the recycle bin."""
    return await _run_bin(_trash_paths, req.paths, user)


@router.post("/delete-permanent")
async def delete_permanent_items(
    req: DeleteMultipleRequest, user: Dict[str, Any] = Depends(get_current_user)
) -> Dict[str, Any]:
    """Delete immediately, never following a symlink (used by the UI)."""
    return await _run_bin(_delete_paths_permanently, req.paths, user)


@router.get("/trash")
async def list_trash(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Recycle bin contents visible to the current user, newest first."""
    return await _run_bin(_list_bin, user)


@router.post("/trash/restore")
async def restore_trash(req: TrashIdsRequest, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Restore items to their original folder; never overwrites."""
    return await _run_bin(_restore_items, req.ids, user)


@router.post("/trash/delete")
async def delete_trash(req: TrashIdsRequest, user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Permanently delete selected recycle bin items."""
    return await _run_bin(_delete_bin_items, req.ids, user)


@router.post("/trash/empty")
async def empty_trash(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """Permanently delete every recycle bin item visible to the current user."""
    return await _run_bin(_delete_bin_items, None, user)

# ---- POST variants: keep file paths out of URLs, where proxies and WAFs may
# block names such as wp-config.php or .env. GET endpoints remain for older clients.

class FilePathRequest(BaseModel):
    path: str


class FileListRequest(BaseModel):
    path: Optional[str] = None
    must_exist: bool = False


class FileSearchRequest(BaseModel):
    path: Optional[str] = None
    q: str = Field(default="", max_length=SEARCH_MAX_QUERY_LEN)
    recursive: bool = True
    max_results: Optional[int] = None
    max_depth: Optional[int] = None


@router.post("/list")
async def list_directory_post(req: FileListRequest, user: Dict[str, Any] = Depends(get_current_user)):
    return await list_directory(path=req.path, must_exist=req.must_exist, user=user)


@router.post("/read")
async def read_file_post(req: FilePathRequest, user: Dict[str, Any] = Depends(get_current_user)):
    return await read_file(path=req.path, user=user)


@router.post("/download")
async def download_file_post(req: FilePathRequest, user: Dict[str, Any] = Depends(get_current_user)):
    return await download_file(path=req.path, user=user)


@router.post("/search")
async def search_files_post(req: FileSearchRequest, user: Dict[str, Any] = Depends(get_current_user)):
    return await search_files(
        path=req.path,
        q=req.q,
        recursive=req.recursive,
        max_results=req.max_results,
        max_depth=req.max_depth,
        user=user,
    )
