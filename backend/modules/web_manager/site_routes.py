"""Routes for site backup, permission repair and quick PHP limits.

Included into the Web Manager router, so its module gate applies to all of them.
"""
import asyncio
from typing import Any, Dict, List, Literal, Optional

import os
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, StrictInt

from core.audit import record_audit
from core.auth import require_admin, require_module, user_has_module
from core.jobs import jobs

from . import ownership, php_limits, site_backup, site_ops, site_restore

BACKUP_DOWNLOAD_PATH = "/api/web_manager/sites/backup/download"
_require_web_manager = require_module("web_manager")


def web_manager_access(request: Request, authorization: str = Header(None)) -> Dict[str, Any]:
    """Module gate that also accepts a single-use ticket for backup downloads."""
    stream_user = getattr(request.state, "stream_user", None)
    if (
        stream_user
        and request.method == "GET"
        and request.url.path.startswith(BACKUP_DOWNLOAD_PATH + "/")
        and user_has_module(stream_user, "web_manager")
    ):
        return stream_user
    return _require_web_manager(authorization)


router = APIRouter()
site_backup.start_sweeper()


class SiteRef(BaseModel):
    filename: str = Field(..., min_length=1, max_length=255)
    engine: Literal["nginx", "apache"] = "nginx"


class BackupRequest(SiteRef):
    database: Optional[str] = None


class FixPermissionsRequest(SiteRef):
    expected_folder: str


class PhpLimitsRequest(BaseModel):
    upload_mb: StrictInt
    memory_mb: StrictInt
    max_execution_time: StrictInt


def _site(filename: str, engine: str, user: Dict[str, Any]) -> site_ops.Site:
    try:
        return site_ops.resolve_site(filename, engine, user)
    except site_ops.SiteError as exc:
        raise HTTPException(status_code=exc.http_status, detail=exc.message) from exc


def _reject_busy(kind: str, key: str) -> None:
    if jobs.find_active(kind=kind, payload_key="site", payload_value=key):
        raise HTTPException(status_code=409, detail="This action is already running for this website.")


# ---- backup ------------------------------------------------------------------

@router.get("/sites/backup/options")
def backup_options(
    filename: str,
    engine: Literal["nginx", "apache"] = "nginx",
    user: Dict[str, Any] = Depends(web_manager_access),
) -> Dict[str, Any]:
    site = _site(filename, engine, user)
    allowed = user_has_module(user, "database_manager")
    databases: List[str] = site_backup.list_databases() if allowed else []
    return {
        "status": "success",
        "domain": site.domain,
        "folder": site.root,
        "database_allowed": allowed,
        "detected": site_backup.detect_database(site) if allowed else None,
        "databases": databases,
    }


@router.post("/sites/backup")
async def start_backup(req: BackupRequest, user: Dict[str, Any] = Depends(web_manager_access)) -> Dict[str, Any]:
    site = await asyncio.to_thread(_site, req.filename, req.engine, user)
    database = (req.database or "").strip() or None
    if database:
        if not user_has_module(user, "database_manager"):
            raise HTTPException(status_code=403, detail="Database Manager access is required to dump a database.")
        if database not in await asyncio.to_thread(site_backup.list_databases):
            raise HTTPException(status_code=400, detail=f"Database '{database}' was not found on this server.")
    key = f"{site.engine}:{site.filename}"
    _reject_busy("web_manager.site_backup", key)
    actor = str(user.get("username") or "")

    async def _handler(job):
        return await asyncio.to_thread(site_backup.build_archive, job, site, database, actor)

    job = jobs.submit(
        kind="web_manager.site_backup",
        title=f"Backup {site.domain}",
        module="web_manager",
        actor=actor,
        payload={"site": key, "database": database},
        handler=_handler,
    )
    record_audit(
        "web_manager.site_backup", module="web_manager", target=site.domain,
        actor=actor, actor_id=user.get("id"), meta={"job_id": job.id, "database": database},
    )
    return {"status": "success", "job_id": job.id}


@router.get("/sites/backup/download/{backup_id}")
def download_backup(backup_id: str, user: Dict[str, Any] = Depends(web_manager_access)) -> FileResponse:
    site_backup.cleanup()
    found = site_backup.get_backup(backup_id)
    superadmin = user.get("role") == "superadmin"
    if not found or (not superadmin and found[1].get("actor") != user.get("username")):
        raise HTTPException(status_code=404, detail="Backup not found or expired.")
    archive, meta = found
    if not superadmin:
        try:
            site_ops.check_user_access(meta["site_folder"], user)
        except site_ops.SiteError as exc:
            raise HTTPException(status_code=exc.http_status, detail=exc.message) from exc
        if meta.get("database") and not user_has_module(user, "database_manager"):
            raise HTTPException(status_code=403, detail="Database Manager access is required.")
    record_audit(
        "web_manager.site_backup_download", module="web_manager", target=meta.get("domain"),
        actor=user.get("username"), actor_id=user.get("id"),
    )
    return FileResponse(
        archive,
        filename=meta["download_name"],
        media_type="application/gzip",
        headers={"Cache-Control": "no-store"},
    )


# ---- permissions -------------------------------------------------------------

@router.get("/sites/permissions")
def permissions_preview(
    filename: str,
    engine: Literal["nginx", "apache"] = "nginx",
    user: Dict[str, Any] = Depends(web_manager_access),
) -> Dict[str, Any]:
    site = _site(filename, engine, user)
    owner, group = site_ops.web_identity(site)
    return {
        "status": "success",
        "folder": site.root,
        "user": owner,
        "group": group,
        "nested_sites": [r for r in site_ops.site_roots() if r.startswith(site.root + "/")],
    }


def _fix_permissions(job, folder: str, uid: int, gid: int) -> Dict[str, Any]:
    job.update(progress=10, message="Fixing permissions")

    def _progress(count: int) -> None:
        job.update(message=f"Fixing permissions ({count} items)")

    summary = ownership.apply_tree(folder, uid, gid, on_progress=_progress)
    for line in summary.skipped:
        job.log(f"Skipped {line}", level="warning")
    for line in summary.errors:
        job.log(line, level="error")
    if summary.errors:
        raise RuntimeError(f"Some items could not be changed, for example {summary.errors[0]}")
    return summary.as_dict()


@router.post("/sites/permissions/fix")
async def fix_permissions(
    req: FixPermissionsRequest, user: Dict[str, Any] = Depends(web_manager_access)
) -> Dict[str, Any]:
    site = await asyncio.to_thread(_site, req.filename, req.engine, user)
    if site.root != req.expected_folder:
        raise HTTPException(status_code=409, detail="The website folder changed. Reopen the dialog and confirm again.")
    owner, group = await asyncio.to_thread(site_ops.web_identity, site)
    try:
        uid, gid = ownership.lookup_ids(owner, group)
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    key = f"{site.engine}:{site.filename}"
    _reject_busy("web_manager.fix_permissions", key)
    actor = str(user.get("username") or "")

    async def _handler(job):
        return await asyncio.to_thread(_fix_permissions, job, site.root, uid, gid)

    job = jobs.submit(
        kind="web_manager.fix_permissions",
        title=f"Fix permissions: {site.domain}",
        module="web_manager",
        actor=actor,
        payload={"site": key, "folder": site.root},
        handler=_handler,
    )
    record_audit(
        "web_manager.fix_permissions", module="web_manager", target=site.root,
        actor=actor, actor_id=user.get("id"), meta={"job_id": job.id, "owner": f"{owner}:{group}"},
    )
    return {"status": "success", "job_id": job.id}


# ---- PHP limits --------------------------------------------------------------

@router.get("/php/limits/{version}")
def get_php_limits(version: str) -> Dict[str, Any]:
    try:
        return {"status": "success", **php_limits.get_limits(version)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/php/limits/{version}")
def save_php_limits(version: str, req: PhpLimitsRequest) -> Dict[str, Any]:
    try:
        result = php_limits.apply_limits(version, req.upload_mb, req.memory_mb, req.max_execution_time)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (RuntimeError, OSError) as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {"status": "success", **result}


# ---- site restore (admin only) -----------------------------------------------

site_restore.start_sweeper()


class RestoreUploadInitRequest(BaseModel):
    filename: str = Field(..., min_length=1, max_length=255)
    total_size: StrictInt = Field(..., gt=0)
    chunk_size: Optional[StrictInt] = None


class RestoreExecuteRequest(BaseModel):
    upload_id: str = Field(..., min_length=32, max_length=32)
    domain: str = Field(..., min_length=3, max_length=253)
    aliases: Optional[List[str]] = None
    php_version: Optional[str] = None
    target_root: Optional[str] = None
    restore_database: bool = True
    wp_search_replace: bool = False
    proxy_port: Optional[StrictInt] = None
    keep_custom_nginx: Optional[bool] = None


class RestoreVhostPreviewRequest(BaseModel):
    domain: str = Field(..., min_length=3, max_length=253)
    aliases: Optional[List[str]] = None
    php_version: Optional[str] = None
    target_root: Optional[str] = None
    proxy_port: Optional[StrictInt] = None


@router.post("/sites/restore/upload/{upload_id}/vhost-preview")
async def restore_vhost_preview(
    upload_id: str,
    req: RestoreVhostPreviewRequest,
    user: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    """Preview the Nginx vhost that restore would write, with and without the backup's custom rules."""
    try:
        plan = await asyncio.to_thread(
            site_restore.preview_vhost_plan,
            upload_id,
            domain=req.domain,
            aliases=req.aliases,
            php_version=req.php_version,
            target_root=req.target_root,
            proxy_port=req.proxy_port,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "success", "plan": plan}


@router.post("/sites/restore/upload/init")
def restore_upload_init(
    req: RestoreUploadInitRequest,
    user: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    actor = str(user.get("username") or "")
    try:
        data = site_restore.init_upload(req.filename, req.total_size, actor, req.chunk_size)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "success", **data}


@router.put("/sites/restore/upload/{upload_id}/chunk")
async def restore_upload_chunk(
    upload_id: str,
    request: Request,
    offset: int = Query(..., ge=0),
    user: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    try:
        archive_path, meta_path, meta = site_restore.open_chunk_writer(upload_id, offset)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    total_size = int(meta["total_size"])
    max_chunk = site_restore.MAX_CHUNK_BYTES
    written = 0

    fd = os.open(archive_path, os.O_WRONLY)
    try:
        os.lseek(fd, offset, os.SEEK_SET)
        async for piece in request.stream():
            if not piece:
                continue
            written += len(piece)
            if written > max_chunk:
                raise HTTPException(
                    status_code=413,
                    detail=f"Chunk exceeds maximum size ({max_chunk >> 20} MB).",
                )
            if offset + written > total_size:
                raise HTTPException(
                    status_code=400,
                    detail="Uploaded bytes exceed declared file size.",
                )
            view = memoryview(piece)
            pos = 0
            while pos < len(view):
                n = os.write(fd, view[pos:])
                pos += n
    finally:
        os.close(fd)

    progress = site_restore.record_chunk_progress(meta_path, meta, offset + written)
    return {"status": "success", "chunk_bytes": written, **progress}


@router.post("/sites/restore/upload/{upload_id}/complete")
async def restore_upload_complete(
    upload_id: str,
    user: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    try:
        data = await asyncio.to_thread(site_restore.complete_upload, upload_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "success", **data}


@router.get("/sites/restore/upload/{upload_id}/preview")
async def restore_upload_preview(
    upload_id: str,
    user: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    try:
        data = await asyncio.to_thread(site_restore.get_upload_preview, upload_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "success", **data}


@router.delete("/sites/restore/upload/{upload_id}")
def restore_upload_delete(
    upload_id: str,
    user: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    site_restore.delete_upload(upload_id)
    return {"status": "success"}


@router.post("/sites/restore/execute")
async def restore_execute(
    req: RestoreExecuteRequest,
    user: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    try:
        preview_data = await asyncio.to_thread(site_restore.get_upload_preview, req.upload_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    preview = preview_data["preview"]
    from core.validators import validate_domain
    try:
        clean_domain = validate_domain(req.domain)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if clean_domain in preview.get("existing_domains", []):
        raise HTTPException(status_code=409, detail=f"Domain '{clean_domain}' already exists on this server.")

    if preview.get("php_blocked"):
        raise HTTPException(
            status_code=400,
            detail="No PHP-FPM version is installed on this server. Install PHP from Web Manager -> PHP first.",
        )

    _reject_busy("web_manager.site_restore", clean_domain)
    actor = str(user.get("username") or "")

    async def _handler(job):
        return await asyncio.to_thread(
            site_restore.execute_restore,
            job,
            req.upload_id,
            domain=clean_domain,
            aliases=req.aliases,
            php_version=req.php_version,
            target_root=req.target_root,
            restore_database=req.restore_database,
            wp_search_replace=req.wp_search_replace,
            proxy_port=req.proxy_port,
            keep_custom_nginx=req.keep_custom_nginx,
            user=user,
        )

    job = jobs.submit(
        kind="web_manager.site_restore",
        title=f"Restore {clean_domain}",
        module="web_manager",
        actor=actor,
        payload={"site": clean_domain, "upload_id": req.upload_id},
        handler=_handler,
    )
    record_audit(
        "web_manager.site_restore",
        module="web_manager",
        target=clean_domain,
        actor=actor,
        actor_id=user.get("id"),
        meta={"job_id": job.id, "restore_database": req.restore_database, "keep_custom_nginx": req.keep_custom_nginx},
    )
    return {"status": "success", "job_id": job.id}


@router.post("/sites/restore/jobs/{job_id}/credentials")
def restore_claim_credentials(
    job_id: str,
    user: Dict[str, Any] = Depends(require_admin),
) -> JSONResponse:
    """Return generated DB credentials once, only to the admin who started the restore."""
    try:
        values = site_restore.claim_credentials(job_id, user)
    except site_restore.NotOwner:
        raise HTTPException(status_code=403, detail="Only the administrator who started this restore can view its credentials.")
    return JSONResponse(
        content={"status": "success", "available": values is not None, "credentials": values or {}},
        headers={"Cache-Control": "no-store"},
    )
