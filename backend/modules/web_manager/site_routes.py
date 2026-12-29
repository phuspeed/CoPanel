"""Routes for site backup, permission repair and quick PHP limits.

Included into the Web Manager router, so its module gate applies to all of them.
"""
import asyncio
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, StrictInt

from core.audit import record_audit
from core.auth import require_module, user_has_module
from core.jobs import jobs

from . import ownership, php_limits, site_backup, site_ops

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
