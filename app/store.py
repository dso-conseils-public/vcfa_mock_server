"""Store in-memory synchronisé avec PostgreSQL pour le mock VRA."""

from __future__ import annotations

import copy
import random
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import wraps
from itertools import count
from threading import RLock
from typing import Any, Callable, Concatenate, Dict, Iterator, List, Optional, ParamSpec, TypeVar
from uuid import NAMESPACE_URL, uuid5

from pydantic import ValidationError
from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from . import ids
from .database import SessionLocal, check_connection
from .admin_db_models import (
    AdminDeploymentDB,
    AdminProjectDB,
    AdminRequestDB,
    AdminResourceDB,
    FixtureStateDB,
    SimulationOperationDB,
    SimulationStateDB,
)
from .fixture_profile import FIXTURE_DESIGNS, requested_profile
from .models import Deployment, Project, Resource, VraRequest
from .scenarios import build_scenarios
from .simulation_config import load_config
from .vro import WORKFLOW_ID, initialize_vro_objects

from .enums import (
    BackupType,
    CatalogItem,
    DeploymentStatus,
    Environment,
    NetworkOption,
    OsImage,
    OwnerType,
    RequestName,
    RequestStatus,
    ResourceOrigin,
    ResourceSyncStatus,
    ResourceType,
    Site,
    StorageType,
)

# ---------------------------------------------------------------------------
# Constantes de generation
# ---------------------------------------------------------------------------

ORG_ID = ids.ORG_ID
DOMAIN = "acme.fr"
ZONE_ID = ids.zone_id(Site.A.value)

# Deployments requested from a vRO workflow item reference no cloud template.
CATALOG_BLUEPRINT_MAP: Dict[str, str] = {
    item: ids.INLINE_BLUEPRINT if item == CatalogItem.WORKFLOW else ids.blueprint_id(item.value)
    for item in CatalogItem
}
BLUEPRINT_ID = CATALOG_BLUEPRINT_MAP[CatalogItem.REDHAT_GROUPE]

CATALOG_IMAGE_MAP: Dict[str, List[OsImage]] = {
    CatalogItem.REDHAT_GROUPE: [
        OsImage.RHEL_7,
        OsImage.RHEL_8,
        OsImage.RHEL_9_4,
        OsImage.RHEL_9_6,
    ],
    CatalogItem.WINDOWS_GROUPE: [
        OsImage.WINDOWS_2019,
        OsImage.WINDOWS_2022,
    ],
    CatalogItem.LINUX_RHEL: [OsImage.RHEL_9_4, OsImage.RHEL_9_6],
    CatalogItem.LINUX_UBUNTU: [OsImage.UBUNTU_22],
    CatalogItem.LINUX_DEBIAN: [OsImage.DEBIAN_12],
    CatalogItem.WINDOWS_2019: [OsImage.WINDOWS_2019],
    CatalogItem.WINDOWS_2022: [OsImage.WINDOWS_2022],
    CatalogItem.WORKFLOW: [OsImage.RHEL_9_4],
}

ALLOWED_CPU = [2, 4, 8, 16]
ALLOWED_RAM = [4, 8, 16, 32]
ALLOWED_DISK = [50, 80, 100, 200]

def _sample_email(role: str, index: int) -> str:
    identifier = uuid5(NAMESPACE_URL, f"vcfa-mock/{role}/{index}").hex[:16]
    return f"user-{identifier}@{DOMAIN}"


SAMPLE_USERS = [_sample_email("owner", i) for i in range(1, 11)]

# ---------------------------------------------------------------------------
# 10 projets ACME pré-définis
# ---------------------------------------------------------------------------

def _project(i: int) -> Dict[str, Any]:
    return {
        "id": ids.project_id(i),
        "teamId": f"user{i:05d}",
        "name": ids.label(f"ACME-Project-{i:02d}"),
        "appId": f"service{i:04d}",
        "orgId": ORG_ID,
        "description": f"Projet ACME numéro {i:02d}",
        "administrators": [{"type": "user", "email": _sample_email("admin", i)}],
        "members": [{"type": "user", "email": _sample_email("devops", i)}],
        "viewers": [],
        "supervisors": [],
        "zones": [
            {
                "id": ids.vra_id("zone-assignment", i),
                "zoneId": ZONE_ID,
                "cpuLimit": 0,
                "priority": 1,
                "allocatedCpu": 0,
                "memoryLimitMB": 0,
                "storageLimitGB": 0,
                "allocatedMemoryMB": 0,
                "allocatedStorageGB": 0.0,
                "maxNumberInstances": 0,
                "allocatedInstancesCount": 0,
            }
        ],
        "constraints": {},
        "operationTimeout": 3600,
        "sharedResources": True,
        "placementPolicy": "DEFAULT",
        "customProperties": {
            "ACME.userId": f"user{i:05d}",
            "ACME.serviceId": f"service{i:04d}",
            "ACME.Managed": "true",
        },
        "DevOps": _sample_email("devops", i),
    }


PROJECTS = [_project(i) for i in range(1, 11)]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _next_deployment_id() -> str:
    return ids.new_id()


def _next_resource_id() -> str:
    return ids.new_id()


def _next_request_id() -> str:
    return ids.new_id()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _random_past(days_back: int = 30) -> datetime:
    offset = random.randint(0, days_back * 24 * 3600)
    return _now() - timedelta(seconds=offset)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _deployment_is_deleted(dep: Dict[str, Any]) -> bool:
    if "deleted" in dep:
        return bool(dep.get("deleted"))
    return str(dep.get("status")) == DeploymentStatus.DELETE_SUCCESSFUL


def _resource_is_deleted(res: Dict[str, Any]) -> bool:
    if "deleted" in res:
        return bool(res.get("deleted"))
    return str(res.get("state")) == "DELETED"


def _request_is_deleted(req: Dict[str, Any]) -> bool:
    return bool(req.get("deleted"))


# ---------------------------------------------------------------------------
# Génération d'un déploiement complet
# ---------------------------------------------------------------------------

def _build_deployment(
    project: Dict[str, Any],
    catalog_item: str,
    created_at: Optional[datetime] = None,
    vm_count: Optional[int] = None,
) -> Dict[str, Any]:
    """Crée un déploiement complet avec ses ressources et sa requête initiale."""

    nb_vm = 1 if catalog_item == CatalogItem.WORKFLOW else (
        vm_count if vm_count is not None else random.randint(1, 3)
    )
    return _deployment_payload(
        project, catalog_item, created_at or _random_past(60), _next_deployment_id(),
        _next_request_id(), [_next_resource_id() for _ in range(nb_vm)],
    )


def _deployment_payload(
    project: Dict[str, Any], catalog_item: str, created_at: datetime, dep_id: str,
    req_id: str, resource_ids: list[str], rng: random.Random | None = None,
) -> Dict[str, Any]:
    draw = rng or random
    updated_at = created_at + timedelta(minutes=draw.randint(5, 60))
    owner = draw.choice(SAMPLE_USERS)
    site = draw.choice(list(Site))
    image = draw.choice(CATALOG_IMAGE_MAP.get(catalog_item, [OsImage.RHEL_9_4]))
    cpu = draw.choice(ALLOWED_CPU)
    ram = draw.choice(ALLOWED_RAM)
    disk = draw.choice(ALLOWED_DISK)
    storage_type = draw.choice(list(StorageType))
    backup_type = draw.choice(list(BackupType))
    nb_vm = len(resource_ids)
    blueprint_id = CATALOG_BLUEPRINT_MAP.get(catalog_item, BLUEPRINT_ID)
    catalog_key = str(getattr(catalog_item, "value", catalog_item))
    catalog_item_id = ids.catalog_item_id(catalog_key)
    dep_name = ids.label(f"{catalog_key}-{dep_id[:8]}")

    # Resources: machines virtuelles
    resources: List[Dict[str, Any]] = []
    for vm_idx, machine_id in enumerate(resource_ids):
        vm_name = f"{dep_name}-vm-{vm_idx + 1:02d}"
        machine = {
            "id": machine_id,
            "name": vm_name,
            "orgId": ORG_ID,
            "type": ResourceType.VSPHERE_MACHINE,
            "deployment": {
                "id": dep_id,
                "name": dep_name,
                "iconId": None,
                "ownedBy": owner,
                "ownerType": OwnerType.USER,
                "description": f"Déploiement {dep_name}",
            },
            "project": {"id": project["id"], "name": project["name"]},
            "currentRequest": {},
            "inprogressRequests": {"count": 0, "items": []},
            "properties": {
                "name": vm_name,
                "cpu": cpu,
                "memory": ram * 1024,
                "storage": disk,
                "osType": "WINDOWS" if "Windows" in image else "LINUX",
                "image": image,
                "softwareName": image,
                "site": site,
                "zone": f"Zone-{site.value.upper()}-01",
                "region": ids.external_region_id(site.value),
                "status": "on",
                "account": f"vCenter-{site.value.upper()}",
                "encrypted": False,
                "endpointType": "vsphere",
                "componentType": "VIRTUAL_MACHINE",
                "ACME.userId": project.get("teamId"),
                "ACME.serviceId": project.get("appId"),
                "ACME.Managed": "true",
            },
            "createdAt": _iso(created_at),
            "syncStatus": ResourceSyncStatus.SUCCESS,
            "origin": ResourceOrigin.DEPLOYED,
            "state": "ON",
            "billable": True,
            "deleted": False,
        }
        resources.append(machine)

    # Requête initiale Create
    last_request = {
        "id": req_id,
        "name": RequestName.CREATE,
        "status": RequestStatus.SUCCESSFUL,
        "details": "",
        "actionId": "Deployment.Create",
        "createdAt": _iso(created_at),
        "updatedAt": _iso(updated_at),
        "totalTasks": 10,
        "completedTasks": 10,
        "requestedBy": owner,
        "resourceIds": resource_ids,
        "deploymentId": dep_id,
    }

    vra_request = {
        "id": req_id,
        "name": RequestName.CREATE,
        "requestedBy": owner,
        "blueprintId": blueprint_id,
        "catalogItemId": catalog_item_id,
        "deploymentId": dep_id,
        "resourceIds": resource_ids,
        "inputs": {
            "cpu": cpu,
            "ram": ram,
            "diskSize": disk,
            "informations": {"nbVM": nb_vm, "site": site, "image": image},
            "typeStockage": storage_type,
            "typeSauvegarde": backup_type,
            "option": NetworkOption.SANS,
            "description": f"Déploiement {catalog_item} pour {project['name']}",
        },
        "status": RequestStatus.SUCCESSFUL,
        "details": "",
        "createdAt": _iso(created_at),
        "updatedAt": _iso(updated_at),
        "totalTasks": 10,
        "completedTasks": 10,
        "dismissed": False,
        "actionId": "Deployment.Create",
        "cancelable": False,
        "deleted": False,
    }

    deployment = {
        "id": dep_id,
        "name": dep_name,
        "orgId": ORG_ID,
        "ownedBy": owner,
        "createdBy": owner,
        "ownerType": OwnerType.USER,
        "createdAt": _iso(created_at),
        "lastUpdatedAt": _iso(updated_at),
        "lastUpdatedBy": owner,
        "description": f"Déploiement {catalog_item} pour {project['name']}",
        "blueprint": {"id": blueprint_id},
        "leaseGracePeriodDays": 1,
        "leaseExpireAt": None,
        "inputs": {
            "cpu": cpu,
            "ram": ram,
            "diskSize": disk,
            "informations": {"nbVM": nb_vm, "site": site, "image": image},
            "typeStockage": storage_type,
            "typeSauvegarde": backup_type,
            "option": NetworkOption.SANS,
        },
        "project": {"id": project["id"], "name": project["name"]},
        "status": DeploymentStatus.CREATE_SUCCESSFUL,
        "deleted": False,
        "resources": [{"id": r["id"], "name": r["name"], "type": r["type"]} for r in resources],
        "lastRequest": last_request,
        "catalogItemId": catalog_item_id,
        "catalogItemName": catalog_key,
        "last_seen_at": _iso(updated_at),
        "missing_since": None,
        "presence_status": "PRESENT",
    }

    if catalog_item == CatalogItem.WORKFLOW:
        resource = resources[0]
        resource["type"] = ResourceType.CUSTOM_WORKFLOW
        resource["billable"] = False
        resource["properties"] = {
            "name": resource["name"],
            "workflowId": WORKFLOW_ID,
            "configuration": {"tier": "standard", "revision": 1},
            "executions": 0,
        }
        inputs = {"serviceName": dep_name, "configuration": {"tier": "standard"}}
        deployment["inputs"] = inputs
        deployment["resources"][0]["type"] = ResourceType.CUSTOM_WORKFLOW
        vra_request["inputs"] = inputs

    return {"deployment": deployment, "resources": resources, "request": vra_request}


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

P = ParamSpec("P")
R = TypeVar("R")


def atomic_mutation(
    method: Callable[Concatenate["VraStore", P], R],
) -> Callable[Concatenate["VraStore", P], R]:
    @wraps(method)
    def wrapped(self: VraStore, *args: P.args, **kwargs: P.kwargs) -> R:
        with self._transaction():
            snapshot = copy.deepcopy(
                (self.deployments, self.resources, self.requests, self.projects)
            )
            try:
                return method(self, *args, **kwargs)
            except Exception:
                self.deployments, self.resources, self.requests, self.projects = snapshot
                raise

    return wrapped


def read_snapshot(
    method: Callable[Concatenate["VraStore", P], R],
) -> Callable[Concatenate["VraStore", P], R]:
    @wraps(method)
    def wrapped(self: VraStore, *args: P.args, **kwargs: P.kwargs) -> R:
        with self._transaction():
            return copy.deepcopy(method(self, *args, **kwargs))

    return wrapped


class VraStore:
    """Store in-memory unique, synchronise avec PostgreSQL."""

    def __init__(self, load: bool = True) -> None:
        self._lock = RLock()
        self._active_session: Optional[Session] = None
        self.deployments: Dict[str, Dict[str, Any]] = {}
        self.resources: Dict[str, Dict[str, Any]] = {}
        self.requests: Dict[str, Dict[str, Any]] = {}
        self.projects: Dict[str, Dict[str, Any]] = {p["id"]: p for p in PROJECTS}
        check_connection()
        profile = requested_profile()
        with SessionLocal.begin() as session:
            # A second worker may have to wait for the entire first seed.
            session.execute(text(
                "SELECT pg_advisory_xact_lock(hashtext(current_database()), hashtext(current_schema()))"
            ))
            marker = session.get(FixtureStateDB, "inventory")
            if marker is not None:
                self.fixture_profile = marker.profile
            else:
                self.fixture_profile = profile
                self._bootstrap_from_seed(session, profile)
                session.add(FixtureStateDB(id="inventory", profile=profile))
            initialize_vro_objects(session, self.fixture_profile)
            if load:
                self._load(session)

    # ------------------------------------------------------------------
    # Persistance
    # ------------------------------------------------------------------

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        with self._lock, SessionLocal.begin() as session:
            session.execute(text("SET LOCAL lock_timeout = '10s'"))
            session.execute(text(
                "SELECT pg_advisory_xact_lock(hashtext(current_database()), hashtext(current_schema()))"
            ))
            self._active_session = session
            try:
                self._load(session)
                yield
            finally:
                self._active_session = None

    def _load(self, session: Session) -> None:
        deployments = session.execute(select(AdminDeploymentDB)).scalars().all()
        resources = session.execute(select(AdminResourceDB)).scalars().all()
        requests = session.execute(select(AdminRequestDB)).scalars().all()
        projects = session.execute(select(AdminProjectDB)).scalars().all()

        self.deployments = {row.id: row.payload for row in deployments}
        self.resources = {row.id: row.payload for row in resources}
        self.requests = {row.id: row.payload for row in requests}
        self.projects = {row.id: row.payload for row in projects}

        self.deployments = self._validate_collection(self.deployments, Deployment, "deployments")
        self.resources = self._validate_collection(self.resources, Resource, "resources")
        self.requests = self._validate_collection(self.requests, VraRequest, "requests")
        self.projects = self._validate_collection(self.projects, Project, "projects")

    @staticmethod
    def _bootstrap_from_seed(session: Session, profile: str) -> None:
        scenarios = build_scenarios(PROJECTS[0], ORG_ID)
        projects = [_project(i) for i in range(1, 211)] if profile == "full" else PROJECTS
        for records, model, table in (
            (projects, Project, AdminProjectDB),
            (scenarios["deployments"], Deployment, AdminDeploymentDB),
            (scenarios["resources"], Resource, AdminResourceDB),
            (scenarios["requests"], VraRequest, AdminRequestDB),
        ):
            session.execute(insert(table), [
                {"id": row["id"], "payload": model.model_validate(row).model_dump(mode="json")}
                for row in records
            ])
        if profile == "small":
            return

        rng = random.Random(ids.random_seed(42))
        epoch = datetime(2026, 1, 10, tzinfo=timezone.utc)
        resource_ids = count(len(scenarios["resources"]) + 1)
        request_ids = count(len(scenarios["requests"]) + 1)
        pending: dict[type, list[dict]] = {}

        def append(table, model, row):
            batch = pending.setdefault(table, [])
            batch.append({"id": row["id"], "payload": model.model_validate(row).model_dump(
                mode="json", exclude_unset=True)})
            if len(batch) == 500:
                session.execute(insert(table).values(batch))
                batch.clear()

        for index in range(len(scenarios["deployments"]), 10_000):
            offset = index - len(scenarios["deployments"])
            design = FIXTURE_DESIGNS[offset % len(FIXTURE_DESIGNS)]
            created = epoch + timedelta(minutes=offset)
            tree = _deployment_payload(
                projects[offset % len(projects)],
                CatalogItem.WORKFLOW if design.workflow_id else CatalogItem.LINUX_RHEL,
                created, ids.deployment_id(index + 1), ids.request_id(next(request_ids)),
                [ids.resource_id(next(resource_ids)) for _ in range(1 if design.workflow_id else 2)],
                rng,
            )
            dep, request = tree["deployment"], tree["request"]
            dep.update(blueprint={"id": design.blueprint_id}, blueprintId=design.blueprint_id,
                       catalogItemId=design.id, catalogItemName=design.name, projectId=dep["project"]["id"])
            request.update(blueprintId=design.blueprint_id, catalogItemId=design.id)
            for resource in tree["resources"]:
                if design.workflow_id:
                    resource["properties"]["workflowId"] = design.workflow_id
                append(AdminResourceDB, Resource, resource)
            append(AdminRequestDB, VraRequest, request)
            if offset == 0:
                # The requests API is scoped to one deployment, not the global inventory.
                for step in range(200):
                    stamp = _iso(created + timedelta(minutes=61 + step))
                    request.update(id=ids.request_id(next(request_ids)), name="Update",
                                   actionId="Deployment.Update", createdAt=stamp, updatedAt=stamp)
                    append(AdminRequestDB, VraRequest, request)
                dep["lastRequest"] = {key: request[key] for key in dep["lastRequest"]}
                dep.update(lastUpdatedAt=request["updatedAt"], status=DeploymentStatus.UPDATE_SUCCESSFUL)
            append(AdminDeploymentDB, Deployment, dep)
        for table, rows in pending.items():
            if rows:
                session.execute(insert(table).values(rows))
        for table_name in ("deployments", "resources", "requests", "projects"):
            session.execute(text(f"ANALYZE {table_name}"))
        # A first lifespan tick must not change the initial count before it can be read.
        interval = load_config().event_interval_seconds
        session.add(SimulationStateDB(id="scheduler", next_event_at=_now() + timedelta(seconds=interval)))

    @staticmethod
    def _validate_collection(records: Dict[str, Dict[str, Any]], model, entity_name: str) -> Dict[str, Dict[str, Any]]:
        validated: Dict[str, Dict[str, Any]] = {}
        for record_id, payload in records.items():
            try:
                obj = model.model_validate(payload)
            except ValidationError as exc:
                raise ValueError(
                    f"Payload invalide pour {entity_name}#{record_id}: {exc}"
                ) from exc

            dumped = obj.model_dump(mode="json")
            validated[dumped["id"]] = dumped
        return validated

    @staticmethod
    def _sync_payload_table(session, model, records: Dict[str, Dict[str, Any]]) -> None:
        ids = list(records.keys())

        for rec in records.values():
            stmt = insert(model).values(id=rec["id"], payload=rec)
            stmt = stmt.on_conflict_do_update(
                index_elements=[model.id],
                set_={"payload": stmt.excluded.payload},
            )
            session.execute(stmt)

        if ids:
            session.execute(delete(model).where(model.id.not_in(ids)))
        else:
            session.execute(delete(model))

    def save(self) -> None:
        if self._active_session is None:
            raise RuntimeError("Store writes require a locked transaction")
        self._sync_payload_table(self._active_session, AdminDeploymentDB, self.deployments)
        self._sync_payload_table(self._active_session, AdminResourceDB, self.resources)
        self._sync_payload_table(self._active_session, AdminRequestDB, self.requests)
        self._sync_payload_table(self._active_session, AdminProjectDB, self.projects)

    # ------------------------------------------------------------------
    # Simulation
    # ------------------------------------------------------------------

    def _next_project_index(self) -> int:
        index = len(self.projects) + 1
        while ids.project_id(index) in self.projects:
            index += 1
        return index

    @atomic_mutation
    def simulate_create_projects(self, count: int = 1) -> List[str]:
        created_ids: List[str] = []
        next_index = self._next_project_index()

        for i in range(count):
            idx = next_index + i
            project = _project(idx)
            validated_project = Project.model_validate(project).model_dump(mode="json")
            self.projects[validated_project["id"]] = validated_project
            created_ids.append(validated_project["id"])

        self.save()
        return created_ids

    @atomic_mutation
    def simulate_create(
        self,
        count: int = 1,
        catalog_item: str = CatalogItem.REDHAT_GROUPE,
        project_id: Optional[str] = None,
        base_time: Optional[datetime] = None,
    ) -> List[str]:
        """Crée `count` déploiements complets et retourne leurs ids."""
        created_ids: List[str] = []
        project_ids = list(self.projects.keys())
        if project_id and project_id not in self.projects:
            available = ", ".join(sorted(self.projects.keys()))
            raise ValueError(
                f"project_id inconnu: {project_id}. Valeurs autorisées: {available}. "
                "Créez d'abord un projet via /mock/admin/projects/simulate."
            )

        for i in range(count):
            pid = project_id or random.choice(project_ids)
            project = self.projects[pid]
            created_at = (base_time or _now()) + timedelta(seconds=i * 10)
            tree = _build_deployment(project, catalog_item, created_at)

            dep = tree["deployment"]
            validated_dep = Deployment.model_validate(dep).model_dump(mode="json")
            self.deployments[validated_dep["id"]] = validated_dep
            for r in tree["resources"]:
                validated_res = Resource.model_validate(r).model_dump(mode="json")
                self.resources[validated_res["id"]] = validated_res
            req = tree["request"]
            validated_req = VraRequest.model_validate(req).model_dump(mode="json")
            self.requests[validated_req["id"]] = validated_req
            created_ids.append(validated_dep["id"])

        self.save()
        return created_ids

    def bulk_create(self, deployments: int, resources: int, requests: int) -> None:
        """Create a linked synthetic inventory in one transaction."""
        with self._transaction():
            session = self._active_session
            if session is None:
                raise RuntimeError("Store writes require a locked transaction")
            projects = list(self.projects.values())
            pending: dict[type, list[dict[str, Any]]] = {
                AdminDeploymentDB: [],
                AdminResourceDB: [],
                AdminRequestDB: [],
            }

            def flush(model: type) -> None:
                if pending[model]:
                    session.execute(insert(model), pending[model])
                    pending[model].clear()

            start = _now() - timedelta(days=60)
            for i in range(deployments):
                vm_count = ((i + 1) * resources // deployments) - (i * resources // deployments)
                request_count = ((i + 1) * requests // deployments) - (i * requests // deployments)
                tree = _build_deployment(
                    projects[i % len(projects)],
                    CatalogItem.REDHAT_GROUPE,
                    start + timedelta(seconds=i * 60),
                    vm_count=vm_count,
                )
                deployment = Deployment.model_validate(tree["deployment"]).model_dump(mode="json")
                pending[AdminDeploymentDB].append({"id": deployment["id"], "payload": deployment})
                for resource in tree["resources"]:
                    payload = Resource.model_validate(resource).model_dump(mode="json")
                    pending[AdminResourceDB].append({"id": payload["id"], "payload": payload})
                for request_index in range(request_count):
                    request = dict(tree["request"])
                    if request_index:
                        request["id"] = _next_request_id()
                    payload = VraRequest.model_validate(request).model_dump(mode="json")
                    pending[AdminRequestDB].append({"id": payload["id"], "payload": payload})
                for model in pending:
                    if len(pending[model]) >= 500:
                        flush(model)
            for model in pending:
                flush(model)
            for table in ("deployments", "resources", "requests"):
                session.execute(text(f"ANALYZE {table}"))

    @atomic_mutation
    def simulate_update(self, count: int = 1) -> List[str]:
        """Modifie `count` déploiements existants (CPU+RAM)."""
        candidates = [
            d for d in self.deployments.values()
            if not _deployment_is_deleted(d) and not str(d.get("status", "")).endswith("_INPROGRESS")
        ]
        sample = random.sample(candidates, min(count, len(candidates)))
        updated_ids: List[str] = []

        for dep in sample:
            new_cpu = random.choice(ALLOWED_CPU)
            new_ram = random.choice(ALLOWED_RAM)
            req_id = _next_request_id()
            now = _now()

            if dep.get("inputs"):
                dep["inputs"]["cpu"] = new_cpu
                dep["inputs"]["ram"] = new_ram
            for ref in dep.get("resources", []):
                resource = self.resources.get(ref["id"])
                if resource and resource.get("properties") is not None:
                    resource["properties"]["cpu"] = new_cpu
                    resource["properties"]["memory"] = new_ram * 1024

            dep["status"] = DeploymentStatus.UPDATE_SUCCESSFUL
            dep["deleted"] = False
            dep["lastUpdatedAt"] = _iso(now)
            update_req = {
                "id": req_id,
                "name": RequestName.UPDATE,
                "requestedBy": dep.get("ownedBy"),
                "blueprintId": dep.get("blueprint", {}).get("id"),
                "catalogItemId": dep.get("catalogItemId"),
                "deploymentId": dep["id"],
                "resourceIds": [r["id"] for r in dep.get("resources", [])],
                "inputs": dep.get("inputs", {}),
                "status": RequestStatus.SUCCESSFUL,
                "details": "",
                "createdAt": _iso(now - timedelta(minutes=5)),
                "updatedAt": _iso(now),
                "totalTasks": 5,
                "completedTasks": 5,
                "dismissed": False,
                "actionId": "Deployment.Update",
                "cancelable": False,
                "deleted": False,
            }
            dep["lastRequest"] = {
                k: update_req[k]
                for k in ("id", "name", "status", "actionId", "createdAt", "updatedAt",
                          "totalTasks", "completedTasks", "requestedBy", "resourceIds", "deploymentId")
            }
            self.requests[req_id] = VraRequest.model_validate(update_req).model_dump(mode="json")
            updated_ids.append(dep["id"])

        self.save()
        return updated_ids

    @atomic_mutation
    def simulate_delete(self, count: int = 1) -> List[str]:
        """Marque `count` déploiements et leurs ressources comme supprimés."""
        candidates = [
            d for d in self.deployments.values()
            if not _deployment_is_deleted(d) and not str(d.get("status", "")).endswith("_INPROGRESS")
        ]
        sample = random.sample(candidates, min(count, len(candidates)))
        deleted_ids: List[str] = []

        for dep in sample:
            req_id = _next_request_id()
            now = _now()

            dep["status"] = DeploymentStatus.DELETE_SUCCESSFUL
            dep["deleted"] = True
            dep["lastUpdatedAt"] = _iso(now)

            # Marquer les resources associées
            for r_ref in dep.get("resources", []):
                r = self.resources.get(r_ref.get("id") if isinstance(r_ref, dict) else r_ref)
                if r:
                    r["state"] = "DELETED"
                    r["deleted"] = True

            delete_req = {
                "id": req_id,
                "name": RequestName.DELETE,
                "requestedBy": dep.get("ownedBy"),
                "blueprintId": dep.get("blueprint", {}).get("id"),
                "catalogItemId": dep.get("catalogItemId"),
                "deploymentId": dep["id"],
                "resourceIds": [r["id"] if isinstance(r, dict) else r for r in dep.get("resources", [])],
                "inputs": {},
                "status": RequestStatus.SUCCESSFUL,
                "details": "",
                "createdAt": _iso(now - timedelta(minutes=2)),
                "updatedAt": _iso(now),
                "totalTasks": 3,
                "completedTasks": 3,
                "dismissed": False,
                "actionId": "Deployment.Delete",
                "cancelable": False,
                "deleted": True,
            }
            dep["lastRequest"] = {
                k: delete_req[k]
                for k in ("id", "name", "status", "actionId", "createdAt", "updatedAt",
                          "totalTasks", "completedTasks", "requestedBy", "resourceIds", "deploymentId")
            }
            self.requests[req_id] = VraRequest.model_validate(delete_req).model_dump(mode="json")
            deleted_ids.append(dep["id"])

        self.save()
        return deleted_ids

    @atomic_mutation
    def reset(self) -> None:
        if self._active_session is None:
            raise RuntimeError("Store writes require a locked transaction")
        self._active_session.execute(delete(SimulationOperationDB))
        self.deployments.clear()
        self.resources.clear()
        self.requests.clear()
        self.save()

    # ------------------------------------------------------------------
    # Requêtes de lecture
    # ------------------------------------------------------------------

    @read_snapshot
    def api_snapshot(
        self, deleted: Optional[bool] = None
    ) -> tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
        deployments = [
            deployment for deployment in self.deployments.values()
            if deleted is None or _deployment_is_deleted(deployment) == deleted
        ]
        return deployments, self.resources, list(self.requests.values())

    @read_snapshot
    def list_deployments(
        self,
        project_id: Optional[str] = None,
        deleted: Optional[bool] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        items = list(self.deployments.values())
        if project_id:
            items = [d for d in items if d.get("project", {}).get("id") == project_id]
        if deleted is not None:
            items = [d for d in items if _deployment_is_deleted(d) == deleted]
        if status:
            items = [d for d in items if d.get("status") == status]
        return items

    @read_snapshot
    def get_deployment(self, dep_id: str) -> Optional[Dict[str, Any]]:
        return self.deployments.get(dep_id)

    @read_snapshot
    def list_resources(
        self,
        deployment_id: Optional[str] = None,
        project_id: Optional[str] = None,
        resource_type: Optional[str] = None,
        deleted: Optional[bool] = None,
    ) -> List[Dict[str, Any]]:
        items = list(self.resources.values())
        if deployment_id:
            items = [r for r in items if r.get("deployment", {}).get("id") == deployment_id]
        if project_id:
            items = [r for r in items if r.get("project", {}).get("id") == project_id]
        if resource_type:
            items = [r for r in items if r.get("type") == resource_type]
        if deleted is not None:
            items = [r for r in items if _resource_is_deleted(r) == deleted]
        return items

    @read_snapshot
    def get_resource(self, res_id: str) -> Optional[Dict[str, Any]]:
        return self.resources.get(res_id)

    @read_snapshot
    def list_requests(
        self,
        deployment_id: Optional[str] = None,
        deleted: Optional[bool] = False,
    ) -> List[Dict[str, Any]]:
        items = list(self.requests.values())
        if deployment_id:
            items = [r for r in items if r.get("deploymentId") == deployment_id]
        if deleted is not None:
            items = [r for r in items if _request_is_deleted(r) == deleted]
        return items

    @read_snapshot
    def get_request(self, req_id: str) -> Optional[Dict[str, Any]]:
        return self.requests.get(req_id)

    @read_snapshot
    def list_projects(self) -> List[Dict[str, Any]]:
        return list(self.projects.values())

    @read_snapshot
    def get_project(self, proj_id: str) -> Optional[Dict[str, Any]]:
        return self.projects.get(proj_id)

    @read_snapshot
    def get_inventory(self) -> List[Dict[str, Any]]:
        """Calcule l'inventaire par environnement à partir du store."""
        env_map: Dict[str, Dict[str, Any]] = {}
        for env in Environment:
            env_map[env.value] = {
                "org_id": ORG_ID,
                "version": "1.0",
                "environment": env.value,
                "nb_deployments": 0,
                "nb_deployments_failed": 0,
                "nb_deployments_with_missing": 0,
                "os_distribution": {},
                "row_updated_at": _iso(_now()),
            }

        # Pour simplification: on compte tous déploiements non supprimés dans "prod"
        active = [d for d in self.deployments.values() if not _deployment_is_deleted(d)]
        failed = [d for d in self.deployments.values() if not _deployment_is_deleted(d) and "FAILED" in str(d.get("status", ""))]

        env_map["prod"]["nb_deployments"] = len(active)
        env_map["prod"]["nb_deployments_failed"] = len(failed)

        result = []
        for entry in env_map.values():
            os_dist = entry.pop("os_distribution")
            entry["os_distribution"] = [{"os": k, "count": v} for k, v in os_dist.items()]
            result.append(entry)
        return result

    @read_snapshot
    def counts(self) -> Dict[str, int]:
        return {
            "deployments": len(self.deployments),
            "resources": len(self.resources),
            "requests": len(self.requests),
        }


# Singleton
store = VraStore(load=False)
