"""HTTP routes for the vRA platform configuration and the derived activity."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Header, HTTPException, Query, Response

from . import activity_query, inventory_query, platform_content, vro
from .admin_db_models import AdminProjectDB
from .vro_api import VroApi

_TOP = Query(200, alias="$top", ge=1, le=500)
_SKIP = Query(0, alias="$skip", ge=0)
_COUNT = Query(None, alias="$count")


def _top_skip(items: List[Dict[str, Any]], top: int, skip: int) -> Dict[str, Any]:
    page = items[skip: skip + top]
    return {"content": page, "totalElements": len(items), "numberOfElements": len(page)}


def _page_size(items: List[Dict[str, Any]], page: int, size: int) -> Dict[str, Any]:
    page, size = inventory_query.normalize_page(page, size, 200)
    return inventory_query.page_result(items[page * size:(page + 1) * size], len(items), page, size)


def _find(items: List[Dict[str, Any]], identity: str, label: str, key: str = "id") -> Dict[str, Any]:
    for item in items:
        if item[key] == identity:
            return item
    raise HTTPException(status_code=404, detail=f"{label} not found")


def _static_list(router: APIRouter, path: str, items: List[Dict[str, Any]], tag: str) -> None:
    def handler(top: int = _TOP, skip: int = _SKIP, count: Optional[bool] = _COUNT) -> Dict[str, Any]:
        return _top_skip(items, top, skip)

    router.add_api_route(path, handler, methods=["GET"], tags=[tag], name=f"list {path}")


def create_router(
    content: platform_content.PlatformContent, catalog: Dict[str, Dict[str, Any]], api: VroApi,
) -> APIRouter:
    router = APIRouter()
    workflows = content.workflow_designs
    forms = [
        platform_content.catalog_form(item, content.designs_by_id[item["id"]])
        for item in catalog.values() if item.get("formId")
    ]
    forms_by_id = {form["id"]: form for form in forms}
    forms_by_source = {(form["sourceType"], form["sourceId"]): form for form in forms}
    # Simulation workflows are shared one by one; fixture workflows only through their source.
    shared_workflows = [
        catalog[design.id] for design in workflows.values()
        if design.id in catalog and design.fixture_index is None
    ]

    # ----------------------------------------------------------------- catalog
    @router.get("/catalog/api/admin/sources", tags=["catalog"])
    def list_catalog_sources(top: int = _TOP, skip: int = _SKIP, count: Optional[bool] = _COUNT) -> Dict[str, Any]:
        return _top_skip(content.catalog_sources, top, skip)

    @router.get("/catalog/api/admin/sources/{source_id}", tags=["catalog"])
    def get_catalog_source(source_id: str) -> Dict[str, Any]:
        return _find(content.catalog_sources, source_id, "Catalog source")

    @router.get("/catalog/api/admin/entitlements", tags=["catalog"])
    def list_entitlements(project_id: Optional[str] = Query(None, alias="projectId")) -> List[Dict[str, Any]]:
        if not project_id:
            raise HTTPException(status_code=400, detail="projectId is required")
        if inventory_query.object_payload(AdminProjectDB, project_id) is None:
            return []
        return platform_content.entitlements(project_id, content.catalog_sources, shared_workflows)

    # Declared before /forms/{form_id}, which would otherwise capture this path.
    @router.get("/form-service/api/forms/fetchBySourceAndType", tags=["forms"])
    def fetch_form(
        source_type: str = Query(..., alias="sourceType"), source_id: str = Query(..., alias="sourceId"),
        form_type: str = Query("requestForm", alias="formType"),
        form_format: str = Query("JSON", alias="formFormat"),
    ) -> Dict[str, Any]:
        form = forms_by_source.get((source_type, source_id))
        if form is None or form["type"] != form_type or form_format != "JSON":
            raise HTTPException(status_code=404, detail="Form not found")
        return form

    @router.get("/form-service/api/forms/{form_id}", tags=["forms"])
    def get_form(form_id: str, form_format: str = Query("JSON", alias="formFormat")) -> Dict[str, Any]:
        form = forms_by_id.get(form_id)
        if form is None or form_format != "JSON":
            raise HTTPException(status_code=404, detail="Form not found")
        return form

    @router.get("/form-service/api/custom/resource-types", tags=["forms"])
    def list_custom_resource_types(page: int = Query(0), size: int = Query(20)) -> Dict[str, Any]:
        return _page_size(content.custom_resource_types, page, size)

    @router.get("/form-service/api/custom/resource-actions", tags=["forms"])
    def list_custom_resource_actions(page: int = Query(0), size: int = Query(20)) -> Dict[str, Any]:
        return _page_size(content.custom_resource_actions, page, size)

    # --------------------------------------------------------------- blueprint
    @router.get("/blueprint/api/blueprint-requests", tags=["blueprints"])
    def list_blueprint_requests(
        page: int = Query(0), size: int = Query(20), sort: Optional[List[str]] = Query(None),
    ) -> Dict[str, Any]:
        if sort and any(item.replace(" ", "").lower() != "createdat,desc" for item in sort):
            raise HTTPException(status_code=400, detail="Only sort=createdAt,desc is supported")
        page, size = inventory_query.normalize_page(page, size, 200)
        return activity_query.blueprint_requests_page(workflows, page, size)

    for path, items, tag in (
        ("/blueprint/api/resource-types", content.blueprint_resource_types, "blueprints"),
        ("/blueprint/api/blueprint-integrations/terraform/versions", content.terraform_versions, "blueprints"),
        ("/properties/api/property-groups", content.property_groups, "properties"),
        ("/deployment/api/resource-types", content.deployment_resource_types, "resources"),
        ("/event-broker/api/subscriptions", content.subscriptions, "extensibility"),
        ("/event-broker/api/topics", content.event_topics, "extensibility"),
        ("/iaas/api/integrations", content.integrations, "infra"),
        ("/iaas/api/image-profiles", content.image_profiles, "infra"),
        ("/iaas/api/flavor-profiles", content.flavor_profiles, "infra"),
        ("/iaas/api/storage-profiles", content.storage_profiles, "infra"),
        ("/iaas/api/network-profiles", content.network_profiles, "infra"),
        ("/iaas/api/networks", content.networks, "infra"),
        ("/iaas/api/network-domains", content.network_domains, "infra"),
        ("/iaas/api/security-groups", content.security_groups, "infra"),
    ):
        _static_list(router, path, items, tag)

    # ------------------------------------------------------------------ policy
    def _policies(statistics: bool) -> List[Dict[str, Any]]:
        if not statistics:
            return content.policies
        counts = activity_query.policy_counts(platform_content.PROJECTS[1]["id"])
        return [
            {**policy, "statistics": {"enforcedCount": counts[key]}}
            for policy, key in zip(content.policies, ("approval", "entitlement", "day2", "lease"))
        ]

    @router.get("/policy/api/policies", tags=["policy"])
    def list_policies(
        page: int = Query(0), size: int = Query(20), compute_stats: bool = Query(False, alias="computeStats"),
    ) -> Dict[str, Any]:
        return _page_size(_policies(compute_stats), page, size)

    @router.get("/policy/api/policies/{policy_id}", tags=["policy"])
    def get_policy(policy_id: str) -> Dict[str, Any]:
        return _find(content.policies, policy_id, "Policy")

    # --------------------------------------------------------------------- vRO
    @api.get("/configurations")
    def list_vro_configurations() -> Dict[str, Any]:
        links = [
            {**vro.relation(item, "down", "configuration"), "href": f"/vco/api/configurations/{item['id']}/"}
            for item in vro.list_objects("configuration")
        ]
        return {"link": links, "total": len(links)}

    @api.get("/mgmt/statistics/workflow-execution")
    def workflow_statistics(
        sort: str = Query("totalTime"), limit: int = Query(100, ge=1, le=100_000),
    ) -> Dict[str, Any]:
        if sort != "totalTime":
            raise HTTPException(status_code=400, detail="Only sort=totalTime is supported")
        return {"statistics": activity_query.workflow_statistics(workflows, limit)}

    def _packages() -> List[Dict[str, Any]]:
        return platform_content.vro_packages(
            vro.workflow_summaries(), vro.list_objects("action-definition"), vro.list_objects("resource"),
            vro.list_objects("configuration"),
        )

    @api.get("/packages")
    def list_vro_packages() -> Dict[str, Any]:
        links = [{"href": item["href"], "rel": "down"} for item in _packages()]
        return {"link": links, "total": len(links)}

    @api.get("/packages/{packageName}")
    def get_vro_package(packageName: str) -> Dict[str, Any]:
        return _find(_packages(), packageName, "Package", key="name")

    @api.get("/resources")
    def list_vro_resources() -> Dict[str, Any]:
        links = [{"href": item["href"], "rel": "down"} for item in vro.list_objects("resource")]
        return {"link": links, "total": len(links)}

    @api.get("/resources/{id}")
    def get_vro_resource(id: str, accept: Optional[str] = Header(None)):
        resource = vro.get_object("resource", id)
        if resource is None:
            raise HTTPException(status_code=404, detail="Resource not found")
        if accept and "metadata" in accept:
            return vro.public(resource)
        values = {item["fileName"]: item["value"] for item in vro.list_objects("action")}
        return Response(vro.resource_bytes(resource, values), media_type=resource["mime-type"])

    @api.get("/tasks")
    def list_vro_tasks() -> Dict[str, Any]:
        links = [{"href": item["href"], "rel": "down", "name": item["name"]} for item in content.vro_tasks]
        links.append({"href": "/vco/api/tasks/", "rel": "add"})
        return {"relations": {"link": links}}

    @api.get("/tasks/{id}")
    def get_vro_task(id: str) -> Dict[str, Any]:
        return _find(content.vro_tasks, id, "Task")

    # -------------------------------------------------------------------- IaaS
    def _ip_ranges() -> List[Dict[str, Any]]:
        machines = activity_query.machines_by_site()
        return [platform_content.ip_range_usage(item, machines) for item in content.network_ip_ranges]

    @router.get("/iaas/api/network-ip-ranges", tags=["infra"])
    def list_network_ip_ranges(top: int = _TOP, skip: int = _SKIP, count: Optional[bool] = _COUNT) -> Dict[str, Any]:
        return _top_skip(_ip_ranges(), top, skip)

    @router.get("/iaas/api/network-ip-ranges/{range_id}", tags=["infra"])
    def get_network_ip_range(range_id: str) -> Dict[str, Any]:
        return _find(_ip_ranges(), range_id, "Network IP range")

    @router.get("/iaas/api/event-logs", tags=["infra"])
    def list_event_logs(top: int = _TOP, skip: int = _SKIP, count: Optional[bool] = _COUNT) -> Dict[str, Any]:
        return activity_query.event_logs_page(top, skip)

    @router.get("/iaas/api/request-tracker", tags=["infra"])
    def list_request_trackers() -> Dict[str, Any]:
        items = activity_query.request_trackers()
        return {"content": items, "totalElements": len(items), "numberOfElements": len(items)}

    @router.get("/iaas/api/naming", tags=["infra"])
    def list_naming() -> Dict[str, Any]:
        items = platform_content.naming(activity_query.machine_counter())
        return {"content": items, "totalElements": len(items), "numberOfElements": len(items)}

    return router
