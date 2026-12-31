"""Persistent, transactionally coordinated synthetic lifecycle events."""

from __future__ import annotations

import copy
import logging
import random
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from uuid import uuid4

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from . import ids
from . import store as generation
from . import vro_changes
from .admin_db_models import (
    AdminDeploymentDB,
    AdminProjectDB,
    AdminRequestDB,
    AdminResourceDB,
    SimulationOperationDB,
    SimulationStateDB,
)
from .database import SessionLocal
from .models import Deployment, Resource, VraRequest
from .simulation_config import Catalog, SimulationConfig
from .source_profiles import enrich
from .vro import WORKFLOW_ID

logger = logging.getLogger("uvicorn.error")


def _choose(items: list[Any], weights: list[int]) -> Any:
    return random.choices(items, weights=weights, k=1)[0]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(value: datetime) -> str:
    return value.isoformat()


def _put(session: Session, table: type, model: type, payload: dict[str, Any]) -> None:
    data = model.model_validate(payload).model_dump(mode="json", exclude_unset=True)
    row = session.get(table, data["id"])
    if row is None:
        session.add(table(id=data["id"], payload=data))
    else:
        row.payload = data


def _last_request(request: dict[str, Any]) -> dict[str, Any]:
    fields = (
        "id", "name", "status", "details", "actionId", "createdAt", "updatedAt",
        "totalTasks", "completedTasks", "requestedBy", "resourceIds", "deploymentId",
    )
    return {key: request[key] for key in fields if key in request}


def _create_tree(session: Session, catalog: Catalog, now: datetime) -> tuple[dict, list[dict], dict]:
    projects = list(session.scalars(select(AdminProjectDB.payload)))
    if not projects:
        raise RuntimeError("The simulation requires at least one project")
    tree = generation._build_deployment(
        random.choice(projects), catalog.id, now, vm_count=1 if catalog.kind == "workflow" else None
    )
    deployment, resources, request = tree["deployment"], tree["resources"], tree["request"]
    name = ids.label(f"{catalog.id}-{uuid4().hex[:8]}")
    deployment.update({
        "name": name,
        "catalogItemName": ids.label(catalog.name),
        "catalogItemVersion": "1.0",
        "blueprintId": deployment["blueprint"]["id"],
        "projectId": deployment["project"]["id"],
        "lastUpdatedAt": _timestamp(now),
    })
    for index, resource in enumerate(resources, 1):
        resource["name"] = f"{name}-{'service' if catalog.kind == 'workflow' else 'vm'}-{index:02d}"
        resource["deployment"]["name"] = name
        resource["properties"]["name"] = resource["name"]
        resource["state"] = "CREATING"
    if catalog.kind != "workflow":
        machines = list(resources)
        network_id = generation._next_resource_id()
        network = {
            "id": network_id,
            "name": f"{name}-network",
            "orgId": deployment["orgId"],
            "type": "Cloud.vSphere.Network",
            "deployment": machines[0]["deployment"],
            "project": deployment["project"],
            "properties": {"name": f"{name}-network", "componentType": "NETWORK"},
            "createdAt": _timestamp(now),
            "syncStatus": "SUCCESS",
            "origin": "DEPLOYED",
            "state": "CREATING",
            "billable": False,
            "deleted": False,
        }
        resources.append(network)
        request["resourceIds"].append(network_id)
        for index, machine in enumerate(machines, 1):
            disk_id = generation._next_resource_id()
            disk = {
                "id": disk_id,
                "name": f"{name}-disk-{index:02d}",
                "orgId": deployment["orgId"],
                "type": "Cloud.vSphere.Disk",
                "deployment": machine["deployment"],
                "project": deployment["project"],
                "properties": {
                    "name": f"{name}-disk-{index:02d}",
                    "capacityGb": deployment["inputs"]["diskSize"],
                    "componentType": "DISK",
                },
                "createdAt": _timestamp(now),
                "syncStatus": "SUCCESS",
                "origin": "DEPLOYED",
                "state": "CREATING",
                "billable": True,
                "deleted": False,
            }
            machine["dependsOn"] = [disk_id, network_id]
            resources.append(disk)
            request["resourceIds"].append(disk_id)
    deployment["resources"] = [
        {"id": resource["id"], "name": resource["name"], "type": resource["type"]}
        for resource in resources
    ]
    if catalog.kind == "workflow":
        inputs = {"serviceName": name, "configuration": {"tier": "standard"}}
        deployment["inputs"] = inputs
        request["inputs"] = inputs
        resource = resources[0]
        resource["type"] = "Custom.Workflow"
        deployment["resources"][0]["type"] = resource["type"]
        resource["billable"] = False
        resource["properties"] = {
            "name": resource["name"],
            "workflowId": WORKFLOW_ID,
            "configuration": {"tier": "standard", "revision": 1},
            "executions": 0,
        }
    enrich("deployments", deployment)
    enrich("requests", request)
    for resource in resources:
        enrich("resources", resource)
    return deployment, resources, request


def _candidate(session: Session, catalog: Catalog, kind: str) -> AdminDeploymentDB | None:
    active_operation = select(SimulationOperationDB.deployment_id)
    query = (
        select(AdminDeploymentDB)
        .where(
            AdminDeploymentDB.payload["catalogItemId"].astext == ids.catalog_item_id(catalog.id),
            func.coalesce(AdminDeploymentDB.payload["deleted"].astext, "false") != "true",
            ~AdminDeploymentDB.payload["status"].astext.like("%_INPROGRESS"),
            AdminDeploymentDB.id.not_in(active_operation),
        )
    )
    if kind == "update":
        query = query.where(AdminDeploymentDB.payload["status"].astext != "CREATE_FAILED")
    return session.scalar(query.order_by(func.random()).limit(1))


def _start_event(session: Session, config: SimulationConfig, now: datetime) -> None:
    eligible: dict[Literal["create", "update", "delete"], list[tuple[Catalog, AdminDeploymentDB | None]]] = {}
    for kind, weight in config.operations.items():
        if not weight:
            continue
        candidates = []
        for catalog in config.catalogs:
            if not getattr(catalog, kind):
                continue
            deployment = None if kind == "create" else _candidate(session, catalog, kind)
            if kind == "create" or deployment is not None:
                candidates.append((catalog, deployment))
        if candidates:
            eligible[kind] = candidates
    if not eligible:
        logger.warning("Simulation: no eligible operation")
        return
    kind = _choose(list(eligible), [config.operations[item] for item in eligible])
    candidates = eligible[kind]
    catalog, row = _choose(candidates, [getattr(item[0], kind) for item in candidates])
    action = _choose(catalog.day2, [item.weight for item in catalog.day2]) if kind == "update" else None
    if kind == "create":
        deployment, resources, request = _create_tree(session, catalog, now)
        for resource in resources:
            _put(session, AdminResourceDB, Resource, resource)
    else:
        if row is None:
            raise RuntimeError("Selected simulation deployment is missing")
        deployment = copy.deepcopy(row.payload)
        request = {
            "id": generation._next_request_id(),
            "name": "Execute" if action and action.effect == "workflow_execute" else kind.capitalize(),
            "requestedBy": deployment.get("ownedBy"),
            "blueprintId": (deployment.get("blueprint") or {}).get("id"),
            "catalogItemId": ids.catalog_item_id(catalog.id),
            "deploymentId": deployment["id"],
            "resourceIds": [ref["id"] for ref in deployment.get("resources") or []],
            "inputs": {},
            "deleted": False,
        }
    request.update({
        "status": "PENDING",
        "details": "",
        "createdAt": _timestamp(now),
        "updatedAt": _timestamp(now),
        "totalTasks": 3,
        "completedTasks": 0,
        "cancelable": True,
        "actionId": f"Deployment.{action.name if action else kind.capitalize()}",
    })
    enrich("requests", request)
    deployment.update({
        "status": f"{kind.upper()}_INPROGRESS",
        "lastUpdatedAt": _timestamp(now),
        "lastRequest": _last_request(request),
    })
    _put(session, AdminDeploymentDB, Deployment, deployment)
    _put(session, AdminRequestDB, VraRequest, request)
    failure_detail = ""
    if action and action.effect in {"power_on", "power_off"}:
        rows = [session.get(AdminResourceDB, ref["id"]) for ref in deployment.get("resources") or []]
        machines = [item for item in rows if item is not None and item.payload.get("type") == "Cloud.vSphere.Machine"]
        if not machines:
            raise RuntimeError(f"Deployment {deployment['id']} has no VM for {action.effect}")
        desired = "ON" if action.effect == "power_on" else "OFF"
        if all(machine.payload.get("state") == desired for machine in machines):
            failure_detail = f"All machines are already {desired}"
    if not failure_detail and random.randrange(100) < config.failure_percent:
        failure_detail = "Synthetic operation failure"
    session.add(SimulationOperationDB(
        request_id=request["id"], deployment_id=deployment["id"],
        payload={
            "kind": kind, "stage": "PENDING",
            "effect": action.effect if action else None,
            "failure_detail": failure_detail,
        },
        due_at=now + timedelta(seconds=config.pending_seconds),
    ))
    logger.info("Simulation started: %s %s %s", kind, catalog.id, deployment["id"])


def _apply_effect(session: Session, deployment: dict, request: dict, effect: str, now: datetime) -> None:
    rows = [session.get(AdminResourceDB, ref["id"]) for ref in deployment.get("resources") or []]
    if any(row is None for row in rows):
        raise RuntimeError(f"Deployment {deployment['id']} references a missing resource")
    machines = [row for row in rows if row.payload.get("type") == "Cloud.vSphere.Machine"]
    workflows = [row for row in rows if row.payload.get("type") == "Custom.Workflow"]
    if effect in {"resize", "power_on", "power_off", "snapshot"} and not machines:
        raise RuntimeError(f"Deployment {deployment['id']} has no VM for {effect}")
    if effect in {"workflow_update", "workflow_execute"} and not workflows:
        raise RuntimeError(f"Deployment {deployment['id']} has no workflow resource")
    cpu, ram = 0, 0
    if effect == "resize":
        current = machines[0].payload.get("properties") or {}
        choices = [
            (cpu_value, ram_value)
            for cpu_value in generation.ALLOWED_CPU for ram_value in generation.ALLOWED_RAM
            if (cpu_value, ram_value * 1024) != (current.get("cpu"), current.get("memory"))
        ]
        cpu, ram = random.choice(choices)
    for row in machines:
        resource = copy.deepcopy(row.payload)
        properties = resource.setdefault("properties", {})
        if effect == "resize":
            properties.update({"cpu": cpu, "memory": ram * 1024})
        elif effect in {"power_on", "power_off"}:
            resource["state"] = "ON" if effect == "power_on" else "OFF"
            properties["status"] = resource["state"].lower()
        _put(session, AdminResourceDB, Resource, resource)
    if effect == "resize":
        deployment.setdefault("inputs", {}).update({"cpu": cpu, "ram": ram})
        request["inputs"] = {"cpu": cpu, "ram": ram}
    elif effect == "snapshot":
        source = machines[0].payload
        snapshot_id = generation._next_resource_id()
        snapshot = {
            "id": snapshot_id,
            "name": f"{source['name']}-snapshot-{uuid4().hex[:6]}",
            "orgId": deployment["orgId"],
            "type": "Cloud.vSphere.Snapshot",
            "deployment": source["deployment"],
            "project": source["project"],
            "properties": {"sourceResourceId": source["id"], "name": "snapshot"},
            "createdAt": _timestamp(now),
            "syncStatus": "SUCCESS",
            "origin": "DEPLOYED",
            "state": "ON",
            "billable": False,
            "deleted": False,
        }
        enrich("resources", snapshot)
        _put(session, AdminResourceDB, Resource, snapshot)
        deployment.setdefault("resources", []).append({
            "id": snapshot_id, "name": snapshot["name"], "type": snapshot["type"]
        })
        request["resourceIds"].append(snapshot_id)
    for row in workflows:
        resource = copy.deepcopy(row.payload)
        properties = resource.setdefault("properties", {})
        if effect == "workflow_update":
            configuration = properties.setdefault("configuration", {})
            configuration["revision"] = configuration.get("revision", 0) + 1
        elif effect == "workflow_execute":
            properties["executions"] = properties.get("executions", 0) + 1
        _put(session, AdminResourceDB, Resource, resource)


def _advance(session: Session, operation: SimulationOperationDB, config: SimulationConfig, now: datetime) -> None:
    dep_row = session.get(AdminDeploymentDB, operation.deployment_id)
    req_row = session.get(AdminRequestDB, operation.request_id)
    if dep_row is None or req_row is None:
        raise RuntimeError(f"Simulation operation {operation.request_id} has missing objects")
    deployment, request = copy.deepcopy(dep_row.payload), copy.deepcopy(req_row.payload)
    state = operation.payload
    if state["stage"] == "PENDING":
        request.update({"status": "INPROGRESS", "completedTasks": 1, "updatedAt": _timestamp(now)})
        operation.payload = {**state, "stage": "INPROGRESS"}
        operation.due_at = now + timedelta(seconds=config.inprogress_seconds)
    else:
        failed = bool(state["failure_detail"])
        kind = state["kind"]
        request.update({
            "status": "FAILED" if failed else "SUCCESSFUL",
            "details": state["failure_detail"],
            "completedTasks": 1 if failed else request["totalTasks"],
            "updatedAt": _timestamp(now),
            "cancelable": False,
        })
        deployment["status"] = f"{kind.upper()}_{'FAILED' if failed else 'SUCCESSFUL'}"
        if kind == "create":
            for ref in deployment.get("resources") or []:
                row = session.get(AdminResourceDB, ref["id"])
                if row is None:
                    raise RuntimeError(f"Deployment {deployment['id']} references a missing resource")
                resource = copy.deepcopy(row.payload)
                resource["state"] = "ERROR" if failed else "ON"
                resource["syncStatus"] = "FAILED" if failed else "SUCCESS"
                _put(session, AdminResourceDB, Resource, resource)
        elif kind == "delete" and not failed:
            deployment["deleted"] = True
            for ref in deployment.get("resources") or []:
                row = session.get(AdminResourceDB, ref["id"])
                if row is None:
                    raise RuntimeError(f"Deployment {deployment['id']} references a missing resource")
                resource = copy.deepcopy(row.payload)
                resource.update({"state": "DELETED", "deleted": True})
                _put(session, AdminResourceDB, Resource, resource)
        elif kind == "update" and not failed:
            _apply_effect(session, deployment, request, state["effect"], now)
        session.delete(operation)
        logger.info("Simulation completed: %s %s %s", kind, request["status"], deployment["id"])
    deployment["lastUpdatedAt"] = _timestamp(now)
    deployment["lastRequest"] = _last_request(request)
    _put(session, AdminDeploymentDB, Deployment, deployment)
    _put(session, AdminRequestDB, VraRequest, request)


def tick(config: SimulationConfig, now: datetime | None = None) -> None:
    now = now or _now()
    with SessionLocal.begin() as session:
        locked = session.scalar(text(
            "SELECT pg_try_advisory_xact_lock(hashtext(current_database()), hashtext(current_schema()))"
        ))
        if not locked:
            return
        operations = session.scalars(
            select(SimulationOperationDB).where(SimulationOperationDB.due_at <= now)
            .order_by(SimulationOperationDB.due_at)
        ).all()
        for operation in operations:
            _advance(session, operation, config, now)
        session.flush()
        state = session.get(SimulationStateDB, "scheduler")
        if state is None:
            state = SimulationStateDB(id="scheduler", next_event_at=now)
            session.add(state)
        if state.next_event_at <= now:
            _start_event(session, config, now)
            state.next_event_at = now + timedelta(seconds=config.event_interval_seconds)
        _vro_event(session, config, now)


def _vro_event(session: Session, config: SimulationConfig, now: datetime) -> None:
    """Changes vRO objects every ``vro_change_interval_seconds``; a failure never blocks the vRA events."""
    interval = config.vro_change_interval_seconds
    if not interval:
        return
    state = session.get(SimulationStateDB, "vro")
    if state is None:
        session.add(SimulationStateDB(id="vro", next_event_at=now + timedelta(seconds=interval)))
        return
    if state.next_event_at > now:
        return
    state.next_event_at = now + timedelta(seconds=interval)
    try:
        with session.begin_nested():
            vro_changes.apply_in_session(session, config.vro_changes_per_event, now=now)
    except Exception:
        logger.exception("vRO change failed")
