"""Cron Manager router."""
from typing import Any, Dict

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from core.api import ApiError, ok
from core.audit import record_audit
from core.auth import require_module

from . import logic

router = APIRouter()


class AddJobRequest(BaseModel):
    minute: str = "*"
    hour: str = "*"
    day: str = "*"
    month: str = "*"
    weekday: str = "*"
    command: str = Field(..., min_length=1)


class SetJobStateRequest(BaseModel):
    active: bool


@router.get("/system")
def system_status(_user: Dict[str, Any] = Depends(require_module("cron_manager"))) -> Dict[str, Any]:
    return ok(logic.get_system_status())


@router.post("/system/ensure-cron")
def ensure_cron(user: Dict[str, Any] = Depends(require_module("cron_manager"))) -> Dict[str, Any]:
    result = logic.ensure_crontab()
    if not result.get("ok"):
        raise ApiError("SERVICE_ERROR", result.get("message", "Failed to install cron"), http_status=503)
    record_audit(
        "cron.ensure_system",
        module="cron_manager",
        target="cron",
        actor=user.get("username"),
        actor_id=user.get("id"),
    )
    return ok(result)


@router.get("/jobs")
def list_jobs(user: Dict[str, Any] = Depends(require_module("cron_manager"))) -> Dict[str, Any]:
    return ok(logic.list_jobs())


@router.post("/jobs")
def add_job(req: AddJobRequest, user: Dict[str, Any] = Depends(require_module("cron_manager"))) -> Dict[str, Any]:
    try:
        job = logic.add_job(req.dict(exclude={"command"}), req.command)
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), http_status=400)
    except RuntimeError as exc:
        raise ApiError("INTERNAL_ERROR", str(exc), http_status=500)
    record_audit(
        "cron.add",
        module="cron_manager",
        target=job["id"],
        actor=user.get("username"),
        actor_id=user.get("id"),
        meta={"command": req.command},
    )
    return ok(job)


@router.put("/jobs/{job_id}")
def update_job(
    job_id: str,
    req: AddJobRequest,
    user: Dict[str, Any] = Depends(require_module("cron_manager")),
) -> Dict[str, Any]:
    try:
        job = logic.update_job(job_id, req.dict(exclude={"command"}), req.command)
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), http_status=400)
    except RuntimeError as exc:
        raise ApiError("INTERNAL_ERROR", str(exc), http_status=500)
    if not job:
        raise ApiError("NOT_FOUND", "Job not found.", http_status=404)
    record_audit(
        "cron.edit",
        module="cron_manager",
        target=job_id,
        actor=user.get("username"),
        actor_id=user.get("id"),
        meta={"command": req.command},
    )
    return ok(job)


@router.post("/jobs/{job_id}/run")
def run_job(job_id: str, user: Dict[str, Any] = Depends(require_module("cron_manager"))) -> Dict[str, Any]:
    try:
        run_id = logic.run_job_now(job_id)
    except logic.AlreadyRunningError as exc:
        raise ApiError("ALREADY_RUNNING", str(exc), http_status=409)
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), http_status=400)
    except (OSError, RuntimeError) as exc:
        raise ApiError("INTERNAL_ERROR", str(exc), http_status=500)
    if run_id is None:
        raise ApiError("NOT_FOUND", "Job not found.", http_status=404)
    record_audit(
        "cron.run",
        module="cron_manager",
        target=job_id,
        actor=user.get("username"),
        actor_id=user.get("id"),
    )
    return ok({"run_id": run_id})


@router.get("/jobs/{job_id}/runs")
def list_runs(job_id: str, _user: Dict[str, Any] = Depends(require_module("cron_manager"))) -> Dict[str, Any]:
    runs = logic.list_runs(job_id)
    if runs is None:
        raise ApiError("NOT_FOUND", "Job not found.", http_status=404)
    return ok(runs)


@router.get("/next-run")
def preview_next_run(
    minute: str = Query("*"),
    hour: str = Query("*"),
    day: str = Query("*"),
    month: str = Query("*"),
    weekday: str = Query("*"),
    _user: Dict[str, Any] = Depends(require_module("cron_manager")),
) -> Dict[str, Any]:
    schedule = {"minute": minute, "hour": hour, "day": day, "month": month, "weekday": weekday}
    return ok({"next_run": logic.next_run_iso(schedule)})


@router.delete("/jobs/{job_id}")
def remove_job(job_id: str, user: Dict[str, Any] = Depends(require_module("cron_manager"))) -> Dict[str, Any]:
    if not logic.remove_job(job_id):
        raise ApiError("NOT_FOUND", "Job not found.", http_status=404)
    record_audit(
        "cron.remove",
        module="cron_manager",
        target=job_id,
        actor=user.get("username"),
        actor_id=user.get("id"),
    )
    return ok({"removed": True})


@router.post("/jobs/{job_id}/state")
def set_job_state(
    job_id: str,
    req: SetJobStateRequest,
    user: Dict[str, Any] = Depends(require_module("cron_manager")),
) -> Dict[str, Any]:
    if not logic.set_job_active(job_id, req.active):
        raise ApiError("NOT_FOUND", "Job not found.", http_status=404)
    record_audit(
        "cron.state",
        module="cron_manager",
        target=job_id,
        actor=user.get("username"),
        actor_id=user.get("id"),
        meta={"active": req.active},
    )
    return ok({"id": job_id, "active": req.active})
