"""
Site Wizard router.

Submits a wizard run as a background job so progress streams through the
unified Task Center (``core.jobs``) and the frontend wizard UI.
"""
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from core.api import ApiError, ok
from core.audit import record_audit
from core.auth import require_module
from core.jobs import jobs
from core import notifications

from .logic import WizardRequest, get_preflight_status, run_wizard
from .templates import TEMPLATES, resolve_wizard_defaults
from . import credentials

router = APIRouter()


class WizardCreateRequest(BaseModel):
    domain: str = Field(..., min_length=3, max_length=253)
    document_root: Optional[str] = None
    template_id: Optional[str] = "static"
    php_version: Optional[str] = None
    php_modules: List[str] = []
    proxy_port: Optional[int] = None
    create_database: Optional[bool] = None
    database_name: Optional[str] = None
    database_user: Optional[str] = None
    database_password: Optional[str] = None
    issue_ssl: Optional[bool] = None
    ssl_email: Optional[str] = None


@router.get("/preflight")
def preflight(
    domain: Optional[str] = None,
    user: Dict[str, Any] = Depends(require_module("site_wizard")),
) -> Dict[str, Any]:
    """Stack readiness for 1-click install UI. Optional domain adds a DNS check."""
    return ok(get_preflight_status(domain))


@router.post("/run")
def start_wizard(req: WizardCreateRequest, user: Dict[str, Any] = Depends(require_module("site_wizard"))) -> Dict[str, Any]:
    """Kick off a Site Wizard provisioning job."""
    resolved = resolve_wizard_defaults(
        req.template_id,
        domain=req.domain,
        document_root=req.document_root or "/var/www",
        php_version=req.php_version,
        php_modules=req.php_modules,
        proxy_port=req.proxy_port,
        create_database=req.create_database,
        issue_ssl=req.issue_ssl,
        ssl_email=req.ssl_email,
    )
    if resolved["issue_ssl"] and not resolved["ssl_email"]:
        raise ApiError("VALIDATION_ERROR", "ssl_email is required when issue_ssl is true.", http_status=422)
    if req.create_database and req.database_password and len(req.database_password) < 8:
        raise ApiError("VALIDATION_ERROR", "Database password must be at least 8 characters.", http_status=422)

    domain = req.domain.strip().lower()
    active = jobs.find_active(kind="site_wizard.run", payload_key="domain", payload_value=domain)
    if active:
        raise ApiError(
            "JOB_CONFLICT",
            f"A provisioning job for {domain} is already running ({active}).",
            http_status=409,
        )

    payload = WizardRequest(
        domain=domain,
        document_root=resolved["document_root"],
        template_id=resolved["template_id"],
        php_version=resolved["php_version"],
        php_modules=resolved["php_modules"],
        proxy_port=resolved["proxy_port"],
        create_database=resolved["create_database"],
        database_name=req.database_name,
        database_user=req.database_user,
        database_password=req.database_password,
        issue_ssl=resolved["issue_ssl"],
        ssl_email=resolved["ssl_email"],
        requested_by=user,
    )

    async def _handler(job, request: WizardRequest):
        try:
            result = await run_wizard(job, request)
            return credentials.separate(job.id, user, result)
        except Exception as exc:
            notifications.notify(
                f"Site provisioning failed for {request.domain}",
                level="error",
                module="site_wizard",
                actor=user.get("username"),
                body=str(exc),
            )
            raise

    job = jobs.submit(
        kind="site_wizard.run",
        title=f"Provision {resolved['template_id']}: {domain}",
        module="site_wizard",
        actor=user.get("username"),
        payload={**req.dict(exclude={"database_password"}), **resolved, "domain": domain},
        handler=_handler,
        args=(payload,),
    )

    record_audit(
        "site_wizard.start",
        module="site_wizard",
        target=req.domain,
        actor=user.get("username"),
        actor_id=user.get("id"),
        meta={"job_id": job.id, "template_id": resolved["template_id"]},
    )
    notifications.notify(
        f"Provisioning {resolved['template_id']} on {req.domain}",
        level="info",
        module="site_wizard",
        actor=user.get("username"),
        action_url=f"/site-wizard?job={job.id}",
    )
    return ok({"job_id": job.id})


@router.get("/templates")
def list_templates(user: Dict[str, Any] = Depends(require_module("site_wizard"))) -> Dict[str, Any]:
    """Return suggested templates for 1-click and custom wizard UI."""
    return ok(TEMPLATES)

@router.post("/jobs/{job_id}/credentials")
def claim_credentials(
    job_id: str,
    user: Dict[str, Any] = Depends(require_module("site_wizard")),
) -> Response:
    """Return this job's generated credentials once, only to the user who ran it."""
    job = jobs.get(job_id)
    if (
        not job
        or job.get("kind") != "site_wizard.run"
        or not user.get("username")
        or job.get("actor") != user.get("username")
    ):
        raise ApiError("NOT_FOUND", "Job not found.", http_status=404)
    try:
        values = credentials.claim(job_id, user)
    except credentials.NotOwner:
        raise ApiError("NOT_FOUND", "Job not found.", http_status=404)
    return JSONResponse(
        ok({"available": values is not None, "credentials": values or {}}),
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )
