"""vRA/vRO activity derived from the simulated requests, deployments and resources.

Nothing here is stored: each read recomputes the objects from PostgreSQL, so the
blueprint requests, workflow tokens, statistics, event logs and IP usage follow
the lifecycle simulation.
"""

from __future__ import annotations

import zlib
from typing import Any, Iterable
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import DateTime, Integer, cast, func, literal_column, or_, select

from .admin_db_models import AdminDeploymentDB, AdminProjectDB, AdminRequestDB, AdminResourceDB
from .database import SessionLocal
from .filters import _timestamp
from .fixture_profile import Design
from .inventory_query import page_result
from .store import ORG_ID

_REQUEST_DEPLOYMENT_ID = AdminRequestDB.payload[literal_column("'deploymentId'")].astext
_STATUS = AdminRequestDB.payload["status"].astext
_ACTION = AdminRequestDB.payload["actionId"].astext
_CATALOG = func.coalesce(
    AdminRequestDB.payload["catalogItemId"].astext, AdminDeploymentDB.payload["catalogItemId"].astext, "",
)
_CREATED = cast(AdminRequestDB.payload["createdAt"].astext, DateTime(timezone=True))
_UPDATED = cast(AdminRequestDB.payload["updatedAt"].astext, DateTime(timezone=True))
BLUEPRINT_ACTIONS = ("Deployment.Create", "Deployment.Update", "Deployment.Delete")
FINISHED = ("SUCCESSFUL", "FAILED", "CANCELLED")

_BLUEPRINT_STATUS = {
    "PENDING": "CREATED", "INPROGRESS": "STARTED", "SUCCESSFUL": "FINISHED",
    "FAILED": "FAILED", "CANCELLED": "CANCELLED",
}
_TOKEN_STATE = {
    "PENDING": "running", "INPROGRESS": "running", "SUCCESSFUL": "completed",
    "FAILED": "failed", "CANCELLED": "canceled",
}
_BUSINESS_STATE = {"SUCCESSFUL": "Service ready", "FAILED": "Service failed", "CANCELLED": "Service canceled"}
_TRACKER_STATUS = {"PENDING": "INPROGRESS", "INPROGRESS": "INPROGRESS", "SUCCESSFUL": "FINISHED"}


def _uuid(name: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"vcfa-mock/{name}"))


def token_id(request_id: str) -> str:
    return _uuid(f"vro/token/{request_id}")


def _vro_time(value: str | None) -> str | None:
    if not value:
        return None
    moment = _timestamp(value)
    return f"{moment:%Y-%m-%dT%H:%M:%S}.{moment.microsecond // 1000:03d}Z"


def _requests(session, conditions: Iterable, *, order=None, page: int | None = None, size: int | None = None):
    statement = (
        select(AdminRequestDB.payload, AdminDeploymentDB.payload, _CATALOG)
        .outerjoin(AdminDeploymentDB, AdminDeploymentDB.id == _REQUEST_DEPLOYMENT_ID)
        .where(*conditions)
        .order_by(*(order or ()), AdminRequestDB.id.asc())
    )
    if size is not None:
        statement = statement.limit(size).offset((page or 0) * size)
    return session.execute(statement).all()


def _count(session, conditions: Iterable) -> int:
    return session.scalar(
        select(func.count()).select_from(AdminRequestDB)
        .outerjoin(AdminDeploymentDB, AdminDeploymentDB.id == _REQUEST_DEPLOYMENT_ID)
        .where(*conditions)
    )


def _blueprint_conditions(workflow_catalogs: Iterable[str]) -> list:
    return [_ACTION.in_(BLUEPRINT_ACTIONS), _CATALOG.not_in(list(workflow_catalogs))]


def _blueprint_request(request: dict[str, Any], deployment: dict[str, Any] | None) -> dict[str, Any]:
    deployment = deployment or {}
    project = deployment.get("project") or {}
    failed = request.get("status") == "FAILED"
    return {
        "id": _uuid(f"blueprint-request/{request['id']}"),
        "deploymentId": request.get("deploymentId"),
        "deploymentName": deployment.get("name") or request.get("deploymentId"),
        "requestId": request["id"],
        "requestTrackerId": _uuid(f"request-tracker/{request['id']}"),
        "reason": f"{request.get('name') or request.get('actionId')} demandé par {request.get('requestedBy')}",
        "status": _BLUEPRINT_STATUS.get(request.get("status"), "STARTED"),
        "failureMessage": (request.get("details") or "Échec du provisionnement") if failed else None,
        "blueprintId": request.get("blueprintId") or (deployment.get("blueprint") or {}).get("id"),
        "blueprintVersion": "1",
        "projectId": project.get("id"), "projectName": project.get("name"),
        "simulate": False, "plan": False, "destroy": request.get("actionId") == "Deployment.Delete",
        "ignoreDeleteFailures": False,
        "inputs": request.get("inputs") or deployment.get("inputs") or {},
        "validationMessages": [],
        "orgId": ORG_ID,
        "createdAt": request.get("createdAt"), "createdBy": request.get("requestedBy"),
        "updatedAt": request.get("updatedAt"), "updatedBy": request.get("requestedBy"),
    }


def blueprint_requests_page(workflow_catalogs: Iterable[str], page: int, size: int) -> dict[str, Any]:
    conditions = _blueprint_conditions(workflow_catalogs)
    with SessionLocal() as session:
        total = _count(session, conditions)
        rows = _requests(session, conditions, order=[_CREATED.desc()], page=page, size=size)
    return page_result([_blueprint_request(request, deployment) for request, deployment, _ in rows], total, page, size)


def _workflow_rows(session, workflows: dict[str, Design], conditions: Iterable = ()):
    return _requests(session, [_CATALOG.in_(list(workflows)), *conditions], order=[_CREATED.desc()])


def _token(request: dict[str, Any], design: Design) -> dict[str, Any]:
    status = request.get("status")
    finished = status in FINISHED
    return {
        "id": token_id(request["id"]), "name": design.name, "state": _TOKEN_STATE.get(status, "running"),
        "businessState": _BUSINESS_STATE.get(status, "Create service"), "workflowId": design.workflow_id,
        "startedBy": request.get("requestedBy"), "startDate": _vro_time(request.get("createdAt")),
        "endDate": _vro_time(request.get("updatedAt")) if finished else None,
        "contentException": (request.get("details") or "Workflow item item0 failed") if status == "FAILED" else None,
        "currentItemDisplayName": None if finished else "Create service",
    }


def workflow_tokens(workflows: dict[str, Design]) -> list[dict[str, Any]]:
    with SessionLocal() as session:
        rows = _workflow_rows(session, workflows)
    result = []
    for request, _, catalog in rows:
        token = _token(request, workflows[catalog])
        result.append({
            "href": f"/vco/api/workflows/{token['workflowId']}/executions/{token['id']}/", "rel": "down",
            "attributes": [{"name": name, "value": value} for name, value in token.items()],
        })
    return result


def _duration_ms(request: dict[str, Any]) -> int:
    elapsed = (_timestamp(request["updatedAt"]) - _timestamp(request["createdAt"])).total_seconds() * 1000
    # Fixture requests start and end at once; keep a stable, realistic minimum duration.
    floor = 1500 + zlib.crc32(request["id"].encode()) % 90_000
    return max(int(elapsed), floor)


def workflow_statistics(workflows: dict[str, Design], limit: int) -> list[dict[str, Any]]:
    with SessionLocal() as session:
        rows = _workflow_rows(session, workflows, [_STATUS.in_(FINISHED)])
    result = []
    for request, _, catalog in rows:
        total = _duration_ms(request)
        transitions = 3 if request.get("status") == "SUCCESSFUL" else 2
        user, system, blocked = total * 40 // 100, total * 10 // 100, total * 5 // 100
        result.append({"r": {
            "id": token_id(request["id"]), "name": workflows[catalog].name,
            "workflow-id": workflows[catalog].workflow_id,
            "total-time": total, "token-User": user, "token-system": system,
            "token-wait": total - user - system - blocked, "token-blocked": blocked,
            "number-of-transitions": transitions, "total-number-of-transitions": transitions,
            "token-size": 2048 + len(str(request.get("inputs") or {})),
            "activities": [{
                "id": "item0", "name": "Create service", "total-time": user + system,
                "number-of-transitions": 1,
            }],
        }})
    result.sort(key=lambda item: (-item["r"]["total-time"], item["r"]["id"]))
    return result[:limit]


_EVENT_FILTER = or_(
    _STATUS == "FAILED",
    (_STATUS == "SUCCESSFUL") & (_ACTION == "Deployment.Delete"),
)


def event_logs_page(top: int, skip: int) -> dict[str, Any]:
    with SessionLocal() as session:
        total = _count(session, [_EVENT_FILTER])
        rows = session.execute(
            select(AdminRequestDB.payload).where(_EVENT_FILTER)
            .order_by(_UPDATED.desc(), AdminRequestDB.id.asc()).offset(skip).limit(top)
        ).scalars().all()
    content = []
    for request in rows:
        identity = _uuid(f"event-log/{request['id']}")
        failed = request.get("status") == "FAILED"
        content.append({
            "id": identity, "eventLogType": "ERROR" if failed else "INFO",
            "description": (
                f"La requête {request['id']} ({request.get('actionId')}) a échoué sur {request.get('deploymentId')}"
                if failed else f"Déploiement {request.get('deploymentId')} supprimé"
            ),
            "owner": request.get("requestedBy"), "orgId": ORG_ID, "updatedAt": request.get("updatedAt"),
            "_links": {"self": {"href": f"/iaas/api/event-logs/{identity}"}},
        })
    return {"content": content, "totalElements": total, "numberOfElements": len(content)}


def request_trackers(limit: int = 100) -> list[dict[str, Any]]:
    with SessionLocal() as session:
        rows = session.execute(
            select(AdminRequestDB.payload).order_by(_UPDATED.desc(), AdminRequestDB.id.asc()).limit(limit)
        ).scalars().all()
    result = []
    for request in rows:
        identity = _uuid(f"request-tracker/{request['id']}")
        status = _TRACKER_STATUS.get(request.get("status"), "FAILED")
        total, done = request.get("totalTasks") or 0, request.get("completedTasks") or 0
        progress = 100 if status != "INPROGRESS" else (done * 100 // total if total else 50)
        result.append({
            "id": identity, "name": request.get("actionId") or request.get("name"), "status": status,
            "progress": progress,
            "message": "Échec de la requête" if status == "FAILED" else (
                "Requête terminée" if status == "FINISHED" else "Requête en cours"),
            "deploymentId": request.get("deploymentId"),
            "resources": [f"/iaas/api/machines/{item}" for item in request.get("resourceIds") or []],
            "_links": {"self": {"href": f"/iaas/api/request-tracker/{identity}"}},
        })
    return result


def machines_by_site() -> dict[str, tuple[int, int]]:
    """Live and deleted vSphere machines per site; scenario VMs without site run on siteA."""
    site = func.coalesce(AdminResourceDB.payload["properties"]["site"].astext, "siteA")
    deleted = func.coalesce(AdminResourceDB.payload["deleted"].astext, "false") == "true"
    with SessionLocal() as session:
        rows = session.execute(
            select(site, func.sum(cast(~deleted, Integer)), func.sum(cast(deleted, Integer)))
            .where(AdminResourceDB.payload["type"].astext == "Cloud.vSphere.Machine")
            .group_by(site)
        ).all()
    return {name: (int(live or 0), int(removed or 0)) for name, live, removed in rows}


def policy_counts(lease_project_id: str) -> dict[str, int]:
    day2 = ~_ACTION.in_(BLUEPRINT_ACTIONS)
    live = func.coalesce(AdminDeploymentDB.payload["deleted"].astext, "false") != "true"
    with SessionLocal() as session:
        deletes, day2_requests = session.execute(
            select(func.count().filter(_ACTION == "Deployment.Delete"), func.count().filter(day2))
            .select_from(AdminRequestDB)
        ).one()
        leases = session.scalar(
            select(func.count()).select_from(AdminDeploymentDB).where(
                AdminDeploymentDB.payload["project"]["id"].astext == lease_project_id, live,
            )
        )
        projects = session.scalar(select(func.count()).select_from(AdminProjectDB))
    return {"approval": deletes, "day2": day2_requests, "lease": leases, "entitlement": projects}


def machine_counter() -> int:
    return sum(live + removed for live, removed in machines_by_site().values())
