"""Reproducible, synthetic VM inventory scenarios."""

from __future__ import annotations

from typing import Any

from . import ids


def build_scenarios(project: dict[str, Any], org_id: str) -> dict[str, list[dict[str, Any]]]:
    scenarios = [
        ("CREATE_SUCCESSFUL", "SUCCESS", "ON", False, 1),
        ("UPDATE_SUCCESSFUL", "SUCCESS", "ON", False, 1),
        ("CREATE_FAILED", "FAILED", "ERROR", False, 1),
        ("CREATE_INPROGRESS", "SUCCESS", "ON", False, 1),
        ("DELETE_SUCCESSFUL", "SUCCESS", "DELETED", True, 1),
        ("CREATE_SUCCESSFUL", "MISSING", "UNKNOWN", False, 1),
        ("CREATE_SUCCESSFUL", "STALE", "ON", False, 1),
        ("CREATE_SUCCESSFUL", "SUCCESS", "OFF", False, 1),
        ("CREATE_SUCCESSFUL", "SUCCESS", "ON", False, 2),
    ]
    deployments: list[dict[str, Any]] = []
    resources: list[dict[str, Any]] = []
    requests: list[dict[str, Any]] = []
    resource_index = 0
    for index, (status, sync_status, state, deleted, count) in enumerate(scenarios, 1):
        dep_id = ids.deployment_id(index)
        req_id = ids.request_id(index)
        timestamp = f"2026-01-{index:02d}T12:00:00Z"
        project_ref = {"id": project["id"], "name": project["name"]}
        dep_ref = {"id": dep_id, "name": ids.label(f"scenario-{index:02d}")}
        vm_ids = []
        for vm_index in range(1, count + 1):
            resource_index += 1
            vm_id = ids.resource_id(resource_index)
            vm_ids.append(vm_id)
            resources.append(
                {
                    "id": vm_id,
                    "name": ids.label(f"scenario-{index:02d}-vm-{vm_index:02d}"),
                    "orgId": org_id,
                    "type": "Cloud.vSphere.Machine",
                    "deployment": dep_ref,
                    "project": project_ref,
                    "properties": {
                        "cpu": 2,
                        "memory": 4096,
                        "endpointType": "vsphere",
                        "componentType": "VIRTUAL_MACHINE",
                    },
                    "createdAt": timestamp,
                    "syncStatus": sync_status,
                    "origin": "DEPLOYED",
                    "state": state,
                    "billable": True,
                    "deleted": deleted,
                }
            )
        req_status = "FAILED" if status.endswith("FAILED") else (
            "INPROGRESS" if status.endswith("INPROGRESS") else "SUCCESSFUL"
        )
        req_name = (
            "Update" if status.startswith("UPDATE_")
            else "Delete" if status.startswith("DELETE_")
            else "Create"
        )
        request = {
            "id": req_id,
            "name": req_name,
            "status": req_status,
            "deploymentId": dep_id,
            "resourceIds": vm_ids,
            "createdAt": timestamp,
            "updatedAt": timestamp,
            "requestedBy": "user-9a7df75db4864a12@acme.fr",
            "actionId": f"Deployment.{req_name}",
            "deleted": False,
        }
        requests.append(request)
        deployments.append(
            {
                "id": dep_id,
                "name": dep_ref["name"],
                "orgId": org_id,
                "ownedBy": "user-9a7df75db4864a12@acme.fr",
                "createdBy": "user-9a7df75db4864a12@acme.fr",
                "ownerType": "USER",
                "createdAt": timestamp,
                "lastUpdatedAt": timestamp,
                "lastUpdatedBy": "user-9a7df75db4864a12@acme.fr",
                "leaseGracePeriodDays": 1,
                "project": project_ref,
                "status": status,
                "deleted": deleted,
                "resources": [
                    {"id": vm_id, "type": "Cloud.vSphere.Machine"} for vm_id in vm_ids
                ],
                "lastRequest": request,
            }
        )
    return {"deployments": deployments, "resources": resources, "requests": requests}
