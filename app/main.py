"""Serveur mock VRA — FastAPI.

Lance avec :
    py -m uvicorn app.main:app --host 127.0.0.1 --port 8080

URLs calquées exactement sur ce qu'OAP appelle :

  AUTH
    POST /csp/gateway/am/api/login?access_token  -> refresh_token
    POST /iaas/api/login                          -> bearer token
    GET  /csp/gateway/am/api/loggedin/user/orgs   -> org id
    GET  /config.json                             -> version

  DEPLOYMENT API
    GET  /deployment/api/deployments              (page, size, sort, deleted, createdAt, lastUpdatedAt, expand)
    GET  /deployment/api/deployments/{id}
    GET  /deployment/api/deployments/{id}/requests (page, size, sort)

  RESOURCES API
    GET  /deployment/api/resources                (page, size, sort, createdAt, syncStatus, expand)

  IAAS API
    GET  /iaas/api/projects                       ($top, $skip)
    GET  /iaas/api/cloud-accounts
    GET  /iaas/api/regions
    GET  /iaas/api/zones

  CONFIGURATION ET ACTIVITÉ DE LA PLATEFORME (app/platform_routes.py)
    Catalogue, partages, formulaires, politiques, abonnements, types de ressources,
    contenus vRO (actions, ressources, packages, tâches, exécutions, statistiques)
    et profils IaaS. Voir README.md pour la liste complète.

  ADMIN (hors VRA, pour piloter le mock)
    POST   /mock/admin/simulate
    POST   /mock/admin/seed
    DELETE /mock/admin/reset

Format de réponse liste : {"content": [...], "totalElements": N, "totalPages": N, "number": page, "size": size}
"""

from __future__ import annotations

import base64
import asyncio
import logging
import os
import secrets
from contextlib import asynccontextmanager
from threading import Lock
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl
from uuid import NAMESPACE_URL, uuid4, uuid5

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from . import ids
from .store import store, ORG_ID
from . import activity_query, inventory_query, inventory_content, platform_content, platform_routes
from . import vro_catalog, vro_runs, vro_workflows
from .admin_db_models import AdminDeploymentDB, AdminProjectDB, AdminResourceDB
from .enums import ResourceSyncStatus
from .secrets import get_auth_credentials
from . import vro, vro_changes
from .vro_api import VroApi
from .simulation_config import load_config
from .models import (
    BulkSeedRequest,
    SeedRequest,
    SimulateProjectRequest,
    SimulateRequest,
    SimulateResponse,
    VroChangeRequest,
)

# ---------------------------------------------------------------------------
# Champs calcules par OAP (a exclure des reponses VRA mock)
# Ces champs sont ajoutes par OAP apres reception, VRA ne les retourne pas.
# ---------------------------------------------------------------------------
_OAP_COMPUTED_DEPLOYMENT = {"row_updated_at", "last_seen_at", "missing_since", "presence_status"}
_OAP_COMPUTED_RESOURCE   = {"row_updated_at", "last_seen_at", "missing_since", "presence_status"}
_OAP_COMPUTED_REQUEST    = {"row_updated_at", "last_seen_at", "missing_since", "presence_status"}
# Pour Project, OAP calcule ces champs depuis customProperties + SQL joins
_OAP_COMPUTED_PROJECT    = {"row_updated_at", "userId", "serviceId", "Service", "Managed", "Operateur",
                             "Direction", "Commanditaire", "DevOps", "Plateau", "Filiale",
                             "nb_resources", "nb_deployments"}


def _as_bool(value: Optional[str], default: bool = False, name: str = "MOCK_AUTH_ENABLED") -> bool:
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean value")


MOCK_AUTH_ENABLED = _as_bool(os.getenv("MOCK_AUTH_ENABLED"), default=False)
_auth = get_auth_credentials() if MOCK_AUTH_ENABLED else {
    "username": "",
    "password": "",
    "refresh_token": "mock-refresh-token-acme",
    "bearer_token": "mock-bearer-token-acme",
}
MOCK_VRA_USERNAME = _auth["username"]
MOCK_VRA_PASSWORD = _auth["password"]
MOCK_VRA_REFRESH_TOKEN = _auth["refresh_token"]
MOCK_VRA_BEARER_TOKEN = _auth["bearer_token"]
MOCK_VCFA_ORGANIZATION = os.getenv("MOCK_VCFA_ORGANIZATION", "vcfa")
MOCK_VCFA_ROTATION_ENABLED = _as_bool(
    os.getenv("MOCK_VCFA_ROTATION_ENABLED"), default=False, name="MOCK_VCFA_ROTATION_ENABLED"
)
if MOCK_VCFA_ROTATION_ENABLED and not MOCK_AUTH_ENABLED:
    raise ValueError("MOCK_VCFA_ROTATION_ENABLED requires MOCK_AUTH_ENABLED")
MOCK_ADMIN_ENABLED = _as_bool(
    os.getenv("MOCK_ADMIN_ENABLED"), default=False, name="MOCK_ADMIN_ENABLED"
)


class VcfaTokenRotation:
    def __init__(self, initial_token: str):
        self._current = initial_token
        self._next = secrets.token_urlsafe(32)
        self._lock = Lock()

    def exchange(self, token: str) -> Optional[str]:
        token_bytes = token.encode("utf-8")
        with self._lock:
            if secrets.compare_digest(token_bytes, self._current.encode("utf-8")):
                return self._next
            if secrets.compare_digest(token_bytes, self._next.encode("utf-8")):
                self._current = self._next
                self._next = secrets.token_urlsafe(32)
                return self._next
            return None


_vcfa_rotation = VcfaTokenRotation(MOCK_VRA_REFRESH_TOKEN)


def _check_bearer_token(token: Optional[str]) -> None:
    if MOCK_AUTH_ENABLED and token != MOCK_VRA_BEARER_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid token")


def _require_auth_header(authorization: Optional[str] = Header(None)) -> None:
    if not MOCK_AUTH_ENABLED:
        return
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token")
    token = authorization.split(" ", 1)[1].strip()
    _check_bearer_token(token)


def _require_csp_auth_header(csp_auth_token: Optional[str] = Header(None)) -> None:
    if not MOCK_AUTH_ENABLED:
        return
    if not csp_auth_token:
        raise HTTPException(status_code=401, detail="Missing csp-auth-token")
    _check_bearer_token(csp_auth_token)


def _require_basic_auth(authorization: Optional[str] = Header(None)) -> None:
    if not MOCK_AUTH_ENABLED:
        return
    expected = base64.b64encode(f"{MOCK_VRA_USERNAME}:{MOCK_VRA_PASSWORD}".encode()).decode()
    if not authorization or not secrets.compare_digest(authorization, f"Basic {expected}"):
        raise HTTPException(status_code=401, detail="Invalid basic credentials")


def _require_admin_enabled() -> None:
    if not MOCK_ADMIN_ENABLED:
        raise HTTPException(status_code=403, detail="Mock administration is disabled")


def _strip(obj: Dict, excluded: set) -> Dict:
    return {k: v for k, v in obj.items() if k not in excluded}


_DEPLOYMENT_EXPANSIONS = {"blueprint", "lastRequest", "project", "resources", "inprogressRequests"}
_RESOURCE_EXPANSIONS = {"project", "deployment", "currentRequest", "inprogressRequests"}
_DEPLOYMENT_RESOURCE_FIELDS = {
    "id", "name", "description", "type", "properties", "createdAt",
    "syncStatus", "origin", "state", "expense", "dependsOn",
}
_INPROGRESS_STATUSES = {"PENDING", "INPROGRESS"}


def _parse_expansions(values: Optional[List[str]], supported: set[str]) -> set[str]:
    requested = {name.strip() for value in values or [] for name in value.split(",")}
    unsupported = requested - supported
    if unsupported:
        raise HTTPException(
            status_code=400, detail=f"Unsupported expansion(s): {', '.join(sorted(unsupported))}"
        )
    return requested


def _inprogress_requests(
    requests: List[Dict[str, Any]],
    deployment_id: Optional[str] = None,
    resource_id: Optional[str] = None,
) -> Dict[str, Any]:
    items = [
        _strip(request, _OAP_COMPUTED_REQUEST)
        for request in requests
        if request.get("status") in _INPROGRESS_STATUSES
        and not request.get("deleted")
        and (deployment_id is None or request.get("deploymentId") == deployment_id)
        and (resource_id is None or resource_id in (request.get("resourceIds") or []))
    ]
    return {"count": len(items), "items": items} if items else {}


def _expanded_resource(
    resource: Dict[str, Any], requests: List[Dict[str, Any]]
) -> Dict[str, Any]:
    result = {key: value for key, value in resource.items() if key in _DEPLOYMENT_RESOURCE_FIELDS}
    pending = _inprogress_requests(requests, resource_id=resource["id"])
    result["inprogressRequests"] = pending
    result["currentRequest"] = pending["items"][-1] if pending else {}
    return result


def _paginate_skip(items: List, top: int, skip: int) -> Dict[str, Any]:
    total = len(items)
    paged = items[skip: skip + top]
    return {
        "content": paged,
        "totalElements": total,
        "numberOfElements": len(paged),
    }


def _paginate(items: List, page: int, size: int) -> Dict[str, Any]:
    return inventory_query.page_result(items[page * size:(page + 1) * size], len(items), page, size)


SIMULATION_CONFIG = load_config()
simulation_logger = logging.getLogger("uvicorn.error")


async def _simulation_loop(stop: asyncio.Event) -> None:
    from .simulation import tick

    while not stop.is_set():
        try:
            await asyncio.to_thread(tick, SIMULATION_CONFIG)
            app.state.simulation_error = None
        except Exception as exc:
            app.state.simulation_error = type(exc).__name__
            simulation_logger.exception("Simulation tick failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=SIMULATION_CONFIG.poll_seconds)
        except asyncio.TimeoutError:
            continue


@asynccontextmanager
async def lifespan(_: FastAPI):
    stop = asyncio.Event()
    task = asyncio.create_task(_simulation_loop(stop)) if SIMULATION_CONFIG.enabled else None
    app.state.simulation_running = task is not None
    if task:
        simulation_logger.info("Lifecycle simulation started")
    try:
        yield
    finally:
        if task:
            stop.set()
            await task
            app.state.simulation_running = False
            simulation_logger.info("Lifecycle simulation stopped")


app = FastAPI(
    title="Mock VRA API",
    description="Serveur FastAPI simulant VRA pour le scheduler OAP (ACME)",
    version="1.0.0",
    lifespan=lifespan,
)
app.state.simulation_running = False
app.state.simulation_error = None
_designs = inventory_content.designs(SIMULATION_CONFIG, store.fixture_profile)
_content = platform_content.PlatformContent(_designs)
_catalog = {item["id"]: item for item in inventory_content.catalog_items(_designs)}
_blueprints = {item["id"]: item for item in inventory_content.blueprints(_designs)}
_catalog_summaries = [_strip(item, {"schema", "formId", "externalId"}) for item in _catalog.values()]
_blueprint_summaries = [_strip(item, {"content"}) for item in _blueprints.values()]
_tags = inventory_content.tags(store.fixture_profile)

# ===========================================================================
# CATALOG
# ===========================================================================

@app.get("/catalog/api/items", tags=["catalog"])
def list_catalog_items(
    page: int = Query(0),
    size: int = Query(20),
    sort: Optional[List[str]] = Query(None),
    _: None = Depends(_require_auth_header),
) -> Dict[str, Any]:
    page, size = inventory_query.normalize_page(page, size, 200)
    try:
        items = inventory_query.sort_documents(_catalog_summaries, sort, {"createdAt", "lastUpdatedAt"})
    except inventory_query.UnsupportedSortError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _paginate(items, page, size)


@app.get("/catalog/api/items/{item_id}", tags=["catalog"])
def get_catalog_item(item_id: str, _: None = Depends(_require_auth_header)) -> Dict[str, Any]:
    item = _catalog.get(item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Catalog item not found")
    return item


@app.get("/blueprint/api/blueprints", tags=["blueprints"])
def list_blueprints(
    page: int = Query(0), size: int = Query(20),
    sort: Optional[List[str]] = Query(None),
    _: None = Depends(_require_auth_header),
) -> Dict[str, Any]:
    page, size = inventory_query.normalize_page(page, size)
    try:
        items = inventory_query.sort_documents(_blueprint_summaries, sort, {"createdAt", "updatedAt"})
    except inventory_query.UnsupportedSortError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _paginate(items, page, size)


@app.get("/blueprint/api/blueprints/{blueprint_id}", tags=["blueprints"])
def get_blueprint(blueprint_id: str, _: None = Depends(_require_auth_header)) -> Dict[str, Any]:
    item = _blueprints.get(blueprint_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Blueprint not found")
    return item


LCM_ENVIRONMENT_ID = ids.vra_id("lcm-environment", "vra")


@app.get("/lcm/lcops/api/environments", tags=["lcm"])
def list_lcm_environments(_: None = Depends(_require_basic_auth)) -> List[Dict[str, Any]]:
    return [{
        "environmentId": LCM_ENVIRONMENT_ID,
        "environmentName": "Mock environment",
        "environmentDescription": "Synthetic vRA environment",
        "environmentHealth": {},
        "logHistory": [],
        "environmentStatus": "COMPLETED",
        "infrastructure": {"properties": {"dataCenterVmid": ids.vra_id("lcm-datacenter", "acme")}},
        "products": [{
            "id": "vra",
            "name": "VMware Aria Automation",
            "patchHistory": [],
            "logHistory": [],
            "properties": {"certificateChain": []},
        }],
    }]


@app.get("/lcm/lcops/api/v2/environments/{environment_id}/products/{product_id}/certificates", tags=["lcm"])
def get_lcm_certificate(
    environment_id: str, product_id: str, _: None = Depends(_require_basic_auth)
) -> Dict[str, Any]:
    if environment_id != LCM_ENVIRONMENT_ID or product_id != "vra":
        raise HTTPException(status_code=404, detail="Product not found")
    return {"validity": {"expiresOn": "2035-01-01T00:00:00Z"}}


# ===========================================================================
# AUTH endpoints
# ===========================================================================

@app.post("/csp/gateway/am/api/login", tags=["auth"])
def csp_login(body: Dict[str, Any] = {}) -> Dict[str, str]:
    if MOCK_AUTH_ENABLED and (
        body.get("username") != MOCK_VRA_USERNAME
        or body.get("password") != MOCK_VRA_PASSWORD
    ):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    return {"refresh_token": MOCK_VRA_REFRESH_TOKEN}


@app.post("/iaas/api/login", tags=["auth"])
def iaas_login(body: Dict[str, Any] = {}) -> Dict[str, str]:
    if MOCK_AUTH_ENABLED and body.get("refreshToken") != MOCK_VRA_REFRESH_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid refresh token")
    return {"token": MOCK_VRA_BEARER_TOKEN}


@app.post("/oauth/tenant/{organization}/token", tags=["auth"])
async def vcfa_oauth_token(organization: str, request: Request):
    if organization != MOCK_VCFA_ORGANIZATION:
        return JSONResponse(status_code=404, content={"error": "unknown_organization"})
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded":
        return JSONResponse(status_code=415, content={"error": "invalid_request"})
    try:
        values = parse_qsl(
            (await request.body()).decode("utf-8"), keep_blank_values=True,
            strict_parsing=True, max_num_fields=4, errors="strict",
        )
    except (UnicodeDecodeError, ValueError):
        return JSONResponse(status_code=400, content={"error": "invalid_request"})
    form = dict(values)
    if len(values) != len(form) or set(form) != {"grant_type", "refresh_token"}:
        return JSONResponse(status_code=400, content={"error": "invalid_request"})
    if form["grant_type"] != "refresh_token":
        return JSONResponse(status_code=400, content={"error": "unsupported_grant_type"})
    supplied_token = form["refresh_token"]
    if MOCK_VCFA_ROTATION_ENABLED:
        next_token = _vcfa_rotation.exchange(supplied_token)
    elif supplied_token and (
        not MOCK_AUTH_ENABLED or secrets.compare_digest(
            supplied_token.encode("utf-8"), MOCK_VRA_REFRESH_TOKEN.encode("utf-8")
        )
    ):
        next_token = supplied_token
    else:
        next_token = None
    if not next_token:
        return JSONResponse(status_code=400, content={"error": "invalid_grant"})
    return JSONResponse(
        content={"access_token": MOCK_VRA_BEARER_TOKEN, "token_type": "Bearer", "expires_in": 3600,
                 "refresh_token": next_token},
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


@app.get("/csp/gateway/am/api/loggedin/user/orgs", tags=["auth"])
def get_orgs(_: None = Depends(_require_csp_auth_header)) -> Dict[str, Any]:
    return {"refLinks": [f"/csp/gateway/am/api/orgs/{ORG_ID}"]}


@app.get("/config.json", tags=["auth"])
def get_config(_: None = Depends(_require_auth_header)) -> Dict[str, str]:
    version = base64.b64encode(b"VMware Aria Automation 8.16.0").decode("ascii")
    return {"applicationVersion": version}


# ===========================================================================
# VRO API
# ===========================================================================
# Every route of /vco/api is registered on ``vro_api`` (app/vro_api.py), which mirrors the vRO swagger
# (path, method, parameters): an operation without a handler answers 501. The router is built and
# included at the end of this module, once every ``register`` has run.

vro_api = VroApi()


@vro_api.get("/workflows")
def list_vro_workflows(
    startIndex: Optional[int] = Query(None, ge=0),
    maxResult: Optional[int] = Query(None, ge=1),
    queryCount: Optional[bool] = Query(None),
    conditions: Optional[List[str]] = Query(None),
) -> Dict[str, Any]:
    if queryCount:
        raise HTTPException(status_code=400, detail="queryCount is not supported")
    items = vro_workflows.simulated() + vro.workflow_summaries()
    for condition in conditions or []:
        if condition.startswith("name~"):
            query = condition[len("name~"):].lower()
            items = [item for item in items if query in item["display-name"].lower()]
        elif condition.startswith("categoryId="):
            category_id = condition[len("categoryId="):]
            items = [item for item in items if item["_category-id"] == category_id]
        else:
            raise HTTPException(status_code=400, detail=f"Unsupported workflow condition: {condition}")
    # The real server observed by the campaign ignored startIndex: every page repeated the first links, with total=-1.
    if startIndex is None and maxResult is None:
        page, total = items, len(items)
    else:
        page, total = items[:maxResult or 200], -1
    categories = {item["id"]: item["name"] for item in vro.list_objects("category")}
    if vro_workflows.simulated():
        categories[vro_workflows.CATEGORY_ID] = vro_workflows.CATEGORY["name"]
    return {
        "startIndex": startIndex or 0, "count": len(page), "total": total,
        "link": [
            {
                "href": f"/vco/api/workflows/{item['id']}", "rel": "down",
                "type": "application/vnd.vmware.vmw-vco-workflow+json",
                "attributes": [
                    {"name": name, "value": value}
                    for name, value in {
                        "id": item["id"], "name": item["display-name"], "version": item["version"],
                        "description": item["description"], "categoryId": item["_category-id"],
                        "categoryName": categories.get(item["_category-id"]),
                    }.items()
                ],
            }
            for item in page
        ],
    }


@vro_api.get("/workflows/{id}")
def get_vro_workflow(id: str) -> Dict[str, Any]:
    workflow = vro_workflows.get_workflow(id)
    if workflow is None:
        raise HTTPException(status_code=404, detail="Workflow not found")
    return vro_workflows.detail(workflow)


@vro_api.get("/workflows/{id}/content")
def get_vro_workflow_content(id: str) -> Dict[str, Any]:
    workflow = vro_workflows.get_workflow(id)
    if workflow is None:
        raise HTTPException(status_code=404, detail="Workflow not found")
    return vro.public(workflow)


@vro_api.get("/categories")
def list_vro_categories(
    categoryType: Optional[str] = Query(None),
    isRoot: bool = Query(False),
) -> Dict[str, Any]:
    categories = vro.list_objects("category")
    if vro_workflows.simulated():
        categories.append(vro_workflows.CATEGORY)
    categories = [
        item for item in categories
        if (categoryType is None or item["type"] == categoryType)
        and (not isRoot or item["parent_id"] is None)
    ]
    return {
        "startIndex": 0,
        "count": len(categories),
        "total": len(categories),
        "link": [vro.relation(item, "down", "category") for item in categories],
    }


@vro_api.get("/categories/{id}")
def get_vro_category(id: str) -> Dict[str, Any]:
    category_id = id
    if category_id == vro_workflows.CATEGORY_ID and vro_workflows.simulated():
        links = [{**vro.relation(item, "down", "workflow"),
                  "href": f"/vco/api/workflows/{item['id']}/"} for item in vro_workflows.simulated()]
        return {**vro_workflows.CATEGORY, "path-ids": [category_id], "relations": {"link": links}}
    category = vro.get_object("category", category_id)
    if category is None:
        raise HTTPException(status_code=404, detail="Category not found")
    categories = vro.list_objects("category")
    by_id = {item["id"]: item for item in categories}
    path_ids = []
    current = category
    while current is not None:
        if current["id"] in path_ids:
            raise HTTPException(status_code=500, detail="Invalid category hierarchy")
        path_ids.append(current["id"])
        parent_id = current["parent_id"]
        if parent_id is not None and parent_id not in by_id:
            raise HTTPException(status_code=500, detail="Category parent not found")
        current = by_id.get(parent_id)
    links = [
        vro.relation(item, "down", "category")
        for item in categories if item["parent_id"] == category_id
    ]
    links.extend(vro.member_links(category))
    links.append({"href": f"/vco/api/categories/{category_id}/permissions/", "rel": "permissions"})
    if category["parent_id"] is not None:
        links.append(vro.relation(by_id[category["parent_id"]], "up", "category"))
    return {
        "id": category["id"],
        "name": category["name"],
        "path": category["path"],
        "path-ids": list(reversed(path_ids)),
        "type": category["type"],
        "relations": {"link": links},
    }


@vro_api.get("/configurations/{id}")
def get_vro_configuration(id: str) -> Dict[str, Any]:
    configuration = vro.get_object("configuration", id)
    if configuration is None:
        raise HTTPException(status_code=404, detail="Configuration not found")
    return configuration


# ===========================================================================
# DEPLOYMENT API
# ===========================================================================

@app.get("/deployment/api/deployments", tags=["deployments"])
def list_deployments(
    page: int = Query(0),
    size: int = Query(20),
    deleted: Optional[bool] = Query(None),
    lastUpdatedAt: Optional[str] = Query(None),
    createdAt: Optional[str] = Query(None),
    sort: Optional[List[str]] = Query(None),
    expand: Optional[List[str]] = Query(None),
    _: None = Depends(_require_auth_header),
) -> Dict[str, Any]:
    page, size = inventory_query.normalize_page(page, size, 200)
    expansions = _parse_expansions(expand, _DEPLOYMENT_EXPANSIONS)
    try:
        result, resources, requests = inventory_query.deployments_page(
            page, size, False if deleted is None else deleted, lastUpdatedAt,
            "resources" in expansions, "inprogressRequests" in expansions,
            created_interval=createdAt, sort=sort,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    cleaned = []
    for deployment in result["content"]:
        item = _strip(deployment, _OAP_COMPUTED_DEPLOYMENT | _DEPLOYMENT_EXPANSIONS)
        for name in expansions - {"resources", "inprogressRequests"}:
            if name in deployment:
                item[name] = deployment[name]
        if "resources" in expansions:
            item["resources"] = []
            for ref in deployment.get("resources") or []:
                resource_id = ref["id"]
                if resource_id not in resources:
                    raise HTTPException(status_code=500, detail=f"Missing resource {resource_id}")
                item["resources"].append(_expanded_resource(resources[resource_id], requests))
        if "inprogressRequests" in expansions:
            item["inprogressRequests"] = _inprogress_requests(requests, deployment_id=deployment["id"])
        cleaned.append(item)
    result["content"] = cleaned
    return result


@app.get("/deployment/api/deployments/{deployment_id}", tags=["deployments"])
def get_deployment(deployment_id: str, _: None = Depends(_require_auth_header)) -> Dict[str, Any]:
    dep = inventory_query.object_payload(AdminDeploymentDB, deployment_id)
    if not dep:
        raise HTTPException(status_code=404, detail=f"Deployment {deployment_id} not found")
    return _strip(dep, _OAP_COMPUTED_DEPLOYMENT)


@app.get("/deployment/api/deployments/{deployment_id}/requests", tags=["deployments"])
def get_deployment_requests(
    deployment_id: str,
    page: int = Query(0),
    size: int = Query(20),
    sort: Optional[List[str]] = Query(None),
    _: None = Depends(_require_auth_header),
) -> Dict[str, Any]:
    page, size = inventory_query.normalize_page(page, size, 200)
    try:
        result = inventory_query.requests_page(deployment_id, page, size, sort)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if result is None:
        raise HTTPException(status_code=404, detail=f"Requests for deployment {deployment_id} are unavailable")
    result["content"] = [_strip(r, _OAP_COMPUTED_REQUEST) for r in result["content"]]
    return result


# ===========================================================================
# RESOURCES API
# ===========================================================================

@app.get("/deployment/api/resources", tags=["resources"])
def list_resources(
    page: int = Query(0),
    size: int = Query(20),
    createdAt: Optional[str] = Query(None),
    syncStatus: Optional[str] = Query(None),
    sort: Optional[List[str]] = Query(None),
    expand: Optional[List[str]] = Query(None),
    _: None = Depends(_require_auth_header),
) -> Dict[str, Any]:
    page, size = inventory_query.normalize_page(page, size, 200)
    expansions = _parse_expansions(expand, _RESOURCE_EXPANSIONS)
    statuses = None
    if syncStatus is not None:
        statuses = {status.strip() for status in syncStatus.split(",")}
        if not statuses.issubset({status.value for status in ResourceSyncStatus}):
            raise HTTPException(status_code=400, detail="Invalid syncStatus")
    try:
        result, requests = inventory_query.resources_page(
            page, size, statuses, createdAt, bool(expansions & {"currentRequest", "inprogressRequests"}),
            sort=sort,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    cleaned = []
    for resource in result["content"]:
        item = _strip(resource, _OAP_COMPUTED_RESOURCE | _RESOURCE_EXPANSIONS)
        for name in expansions - {"currentRequest", "inprogressRequests"}:
            if name in resource:
                item[name] = resource[name]
        if expansions & {"currentRequest", "inprogressRequests"}:
            pending = _inprogress_requests(requests, resource_id=resource["id"])
            if "inprogressRequests" in expansions:
                item["inprogressRequests"] = pending
            if "currentRequest" in expansions:
                item["currentRequest"] = pending["items"][-1] if pending else {}
        cleaned.append(item)
    result["content"] = cleaned
    return result


@app.get("/deployment/api/resources/{resource_id}", tags=["resources"])
def get_resource(resource_id: str, _: None = Depends(_require_auth_header)) -> Dict[str, Any]:
    res = inventory_query.object_payload(AdminResourceDB, resource_id)
    if not res:
        raise HTTPException(status_code=404, detail=f"Resource {resource_id} not found")
    return _strip(res, _OAP_COMPUTED_RESOURCE)


# ===========================================================================
# IAAS API
# ===========================================================================

@app.get("/iaas/api/projects", tags=["projects"])
def list_projects(
    top: int = Query(200, alias="$top", ge=1, le=500),
    skip: int = Query(0, alias="$skip", ge=0),
    count: Optional[bool] = Query(None, alias="$count"),
    _: None = Depends(_require_auth_header),
) -> Dict[str, Any]:
    result = inventory_query.projects_page(top, skip)
    if count:
        result["content"] = []
        result["numberOfElements"] = 0
    result["content"] = [_strip(p, _OAP_COMPUTED_PROJECT) for p in result["content"]]
    return result


@app.get("/iaas/api/tags", tags=["infra"])
def list_tags(
    top: int = Query(200, alias="$top", ge=1, le=500),
    skip: int = Query(0, alias="$skip", ge=0),
    count: Optional[bool] = Query(None, alias="$count"),
    _: None = Depends(_require_auth_header),
) -> Dict[str, Any]:
    if count:
        raise HTTPException(status_code=400, detail="$count is not supported")
    return _paginate_skip(_tags, top, skip)


@app.get("/iaas/api/projects/{project_id}", tags=["projects"])
def get_project(project_id: str, _: None = Depends(_require_auth_header)) -> Dict[str, Any]:
    proj = inventory_query.object_payload(AdminProjectDB, project_id)
    if not proj:
        raise HTTPException(status_code=404, detail=f"Project {project_id} not found")
    return _strip(proj, _OAP_COMPUTED_PROJECT)


@app.get("/iaas/api/cloud-accounts", tags=["infra"])
def list_cloud_accounts(_: None = Depends(_require_auth_header)) -> Dict[str, Any]:
    accounts = [
        {
            "id": ids.cloud_account_id(site),
            "orgId": ORG_ID,
            "cloudAccountType": "vsphere",
            "cloudAccountProperties": {
                "hostName": f"host-{uuid5(NAMESPACE_URL, f'vcfa-mock/{site}').hex[:16]}.acme.fr"
            },
            "enabledRegionIds": [ids.external_region_id(site)],
            "enabledRegions": [{
                "id": ids.region_id(site), "name": "Datacenter", "orgId": ORG_ID,
                "externalRegionId": ids.external_region_id(site), "cloudAccountId": ids.cloud_account_id(site),
            }],
            "customProperties": {},
            "tags": [],
            "healthy": True,
            "name": f"vCenter-{site.upper()}",
            "description": f"Cloud account vSphere site {site.upper()}",
            "createdAt": "2024-01-01T00:00:00.000Z",
            "updatedAt": "2024-01-01T00:00:00.000Z",
        }
        for site in ["siteA", "siteB"]
    ]
    return {"content": accounts, "totalElements": len(accounts)}


@app.get("/iaas/api/regions", tags=["infra"])
def list_regions(_: None = Depends(_require_auth_header)) -> Dict[str, Any]:
    regions = [
        {
            "id": ids.region_id(site),
            "cloudAccountId": ids.cloud_account_id(site),
            "name": f"Datacenter-{site.upper()}",
            "updatedAt": "2024-01-01T00:00:00.000Z",
            "orgId": ORG_ID,
            "externalRegionId": ids.external_region_id(site),
        }
        for site in ["siteA", "siteB"]
    ]
    return {"content": regions, "totalElements": len(regions)}


@app.get("/iaas/api/zones", tags=["infra"])
def list_zones(_: None = Depends(_require_auth_header)) -> Dict[str, Any]:
    zones = [
        {
            "id": ids.zone_id(site),
            "orgId": ORG_ID,
            "name": f"Zone-{site.upper()}-01",
            "description": f"Zone de deploiement {site.upper()}",
            "placementPolicy": "DEFAULT",
            "tags": [],
            "tagsToMatch": [],
            "customProperties": {},
            "externalRegionId": ids.external_region_id(site),
            "cloudAccountId": ids.cloud_account_id(site),
            "updatedAt": "2024-01-01T00:00:00.000Z",
        }
        for site in ["siteA", "siteB"]
    ]
    return {"content": zones, "totalElements": len(zones)}


# ===========================================================================
# ADMIN
# ===========================================================================


@app.post("/mock/admin/simulate", tags=["admin"], dependencies=[Depends(_require_admin_enabled)])
def simulate(body: SimulateRequest) -> SimulateResponse:
    action = body.action.lower()
    try:
        if action == "create":
            ids = store.simulate_create(count=body.count, catalog_item=body.catalog_item, project_id=body.project_id)
        elif action == "update":
            ids = store.simulate_update(count=body.count)
        elif action == "delete":
            ids = store.simulate_delete(count=body.count)
        else:
            raise HTTPException(status_code=400, detail=f"Action inconnue: {action}. Utiliser create|update|delete")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return SimulateResponse(
        action=action,
        affected=ids,
        message=f"{len(ids)} deployment(s) {action}d",
    )


@app.post("/mock/admin/seed", tags=["admin"], dependencies=[Depends(_require_admin_enabled)])
def seed(body: SeedRequest) -> SimulateResponse:
    ids = store.simulate_create(count=body.count, catalog_item=body.catalog_item)
    return SimulateResponse(
        action="seed",
        affected=ids,
        message=f"Store peuple avec {len(ids)} deploiement(s)",
    )


@app.post("/mock/admin/bulk-seed", tags=["admin"], dependencies=[Depends(_require_admin_enabled)])
def bulk_seed(body: BulkSeedRequest) -> Dict[str, int]:
    store.bulk_create(body.deployments, body.resources, body.requests)
    return body.model_dump()


@app.post("/mock/admin/projects/simulate", tags=["admin"], dependencies=[Depends(_require_admin_enabled)])
def simulate_projects(body: SimulateProjectRequest) -> SimulateResponse:
    ids = store.simulate_create_projects(count=body.count)
    return SimulateResponse(
        action="create-projects",
        affected=ids,
        message=f"{len(ids)} projet(s) cree(s)",
    )


@app.delete("/mock/admin/reset", tags=["admin"], dependencies=[Depends(_require_admin_enabled)])
def reset_store() -> Dict[str, str]:
    store.reset()
    return {"message": "Store reinitialise. Projets mainves."}


@app.post("/mock/admin/vro/changes", tags=["admin"], dependencies=[Depends(_require_admin_enabled)])
def apply_vro_changes(body: VroChangeRequest) -> Dict[str, Any]:
    changes = vro_changes.apply_changes(body.count, body.kind)
    return {"applied": len(changes), "changes": changes}


@app.get("/mock/admin/vro/changes", tags=["admin"], dependencies=[Depends(_require_admin_enabled)])
def list_vro_changes(limit: int = Query(50, ge=1, le=vro_changes.JOURNAL_SIZE)) -> Dict[str, Any]:
    changes = vro_changes.list_changes(limit)
    return {"count": len(changes), "changes": changes}


@app.get("/mock/admin/vro/workflows", tags=["admin"], dependencies=[Depends(_require_admin_enabled)])
def vro_workflow_report() -> Dict[str, Any]:
    return vro_changes.workflow_report()


@app.get("/healthz", tags=["health"])
def healthz() -> Dict[str, Any]:
    simulation_status = (
        "disabled" if not SIMULATION_CONFIG.enabled else
        "error" if app.state.simulation_error else
        "running" if app.state.simulation_running else "stopped"
    )
    return {
        "status": "ok",
        "fixtureProfile": store.fixture_profile,
        **inventory_query.counts(),
        "simulation": {"status": simulation_status, "error": app.state.simulation_error},
    }


def _fixture_tokens() -> List[Dict[str, Any]]:
    return activity_query.workflow_tokens(_content.workflow_designs)


# Every ``register`` must run before ``build``: the /vco/api router is built once from what was registered.
vro_runs.register(vro_api)
vro_workflows.register(vro_api, _fixture_tokens)
vro_catalog.register(vro_api, {("System", "WorkflowToken"): vro_workflows.token_provider(_fixture_tokens)})
app.include_router(
    platform_routes.create_router(_content, _catalog, vro_api), dependencies=[Depends(_require_auth_header)],
)
app.include_router(vro_api.build(), dependencies=[Depends(_require_auth_header)])
vro_api.install(app)
