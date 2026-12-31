"""Modèles Pydantic pour le mock VRA.

Basés sur les schémas observés dans les fichiers sources JSONL.
Tous les champs optionnels utilisent Optional pour rester permissifs.
Les valeurs énumérées sont importées depuis enums.py.
"""

from __future__ import annotations
from typing import Any, Dict, List, Literal, Optional
from datetime import datetime
from pydantic import BaseModel, Field, model_validator

from .enums import (
    CatalogItem,
    DeploymentStatus,
    RequestStatus,
    RequestName,
    ResourceType,
    ResourceSyncStatus,
    ResourceOrigin,
    OwnerType,
    PlacementPolicy,
    Environment,
    Site,
    OsImage,
    StorageType,
    BackupType,
    NetworkOption,
)


# ---------------------------------------------------------------------------
# Sous-modèles communs
# ---------------------------------------------------------------------------

class ProjectRef(BaseModel):
    id: str
    name: Optional[str] = None


class DeploymentRef(BaseModel):
    id: str
    name: Optional[str] = None
    iconId: Optional[str] = None
    ownedBy: Optional[str] = None
    ownerType: Optional[OwnerType] = None
    description: Optional[str] = None


class LastRequest(BaseModel):
    id: str
    name: Optional[RequestName] = None
    status: Optional[RequestStatus] = None
    details: Optional[str] = None
    actionId: Optional[str] = None
    createdAt: Optional[datetime] = None
    updatedAt: Optional[datetime] = None
    approvedAt: Optional[datetime] = None
    totalTasks: Optional[int] = None
    completedTasks: Optional[int] = None
    requestedBy: Optional[str] = None
    resourceIds: Optional[List[str]] = None
    deploymentId: Optional[str] = None


class InprogressRequest(BaseModel):
    id: str
    name: Optional[RequestName] = None
    inputs: Optional[Dict[str, Any]] = None
    status: Optional[RequestStatus] = None
    details: Optional[str] = None
    createdAt: Optional[datetime] = None
    updatedAt: Optional[datetime] = None
    approvedAt: Optional[datetime] = None
    cancelable: Optional[bool] = None
    totalTasks: Optional[int] = None
    completedTasks: Optional[int] = None
    blueprintId: Optional[str] = None
    requestedBy: Optional[str] = None
    resourceIds: Optional[List[str]] = None
    deploymentId: Optional[str] = None
    catalogItemId: Optional[str] = None


class InprogressRequestsContainer(BaseModel):
    count: int = 0
    items: List[InprogressRequest] = []


class ZoneAllocation(BaseModel):
    id: str
    zoneId: str
    cpuLimit: Optional[int] = 0
    priority: Optional[int] = 0
    allocatedCpu: Optional[int] = 0
    memoryLimitMB: Optional[int] = 0
    storageLimitGB: Optional[int] = 0
    allocatedMemoryMB: Optional[int] = 0
    allocatedStorageGB: Optional[float] = 0.0
    maxNumberInstances: Optional[int] = 0
    allocatedInstancesCount: Optional[int] = 0


class ProjectMember(BaseModel):
    type: str  # "group" | "user"
    email: str


class OsDistributionEntry(BaseModel):
    os: str
    count: int


# ---------------------------------------------------------------------------
# Modèles principaux
# ---------------------------------------------------------------------------

class Project(BaseModel):
    id: str
    teamId: str
    name: str
    appId: str
    orgId: str
    description: Optional[str] = None
    administrators: Optional[List[ProjectMember]] = []
    members: Optional[List[ProjectMember]] = []
    viewers: Optional[List[ProjectMember]] = []
    supervisors: Optional[List[ProjectMember]] = []
    zones: Optional[List[ZoneAllocation]] = []
    constraints: Optional[Dict[str, Any]] = {}
    operationTimeout: Optional[int] = 3600
    sharedResources: Optional[bool] = True
    placementPolicy: Optional[PlacementPolicy] = PlacementPolicy.DEFAULT
    customProperties: Optional[Dict[str, Any]] = {}
    DevOps: Optional[str] = None
    model_config = {"extra": "ignore"}

    @model_validator(mode="before")
    @classmethod
    def normalize_project_payload(cls, values: Any) -> Any:
        if not isinstance(values, dict):
            return values

        # Map old keys to the current target schema.
        if not values.get("teamId") and values.get("userId"):
            values["teamId"] = values.get("userId")
        if not values.get("appId") and values.get("serviceId"):
            values["appId"] = values.get("serviceId")

        values.pop("userId", None)
        values.pop("serviceId", None)
        values.pop("Service", None)
        values.pop("Managed", None)
        values.pop("Operateur", None)
        values.pop("Direction", None)
        values.pop("Commanditaire", None)
        values.pop("Plateau", None)
        values.pop("Filiale", None)
        values.pop("nb_resources", None)
        values.pop("nb_deployments", None)
        values.pop("row_updated_at", None)

        custom_props = values.get("customProperties")
        if isinstance(custom_props, dict):
            if "ACME.userId" not in custom_props and "ACME.team" in custom_props:
                custom_props["ACME.userId"] = custom_props["ACME.team"]
            if "ACME.serviceId" not in custom_props and "ACME.app" in custom_props:
                custom_props["ACME.serviceId"] = custom_props["ACME.app"]

            custom_props.pop("ACME.team", None)
            custom_props.pop("ACME.app", None)
            custom_props.pop("ACME.Service", None)
            custom_props.pop("ACME.Direction", None)

        return values


class InventoryRow(BaseModel):
    org_id: str
    version: Optional[str] = None
    environment: Environment
    nb_deployments: int = 0
    nb_deployments_failed: int = 0
    nb_deployments_with_missing: int = 0
    os_distribution: List[OsDistributionEntry] = []
    row_updated_at: Optional[datetime] = None


class DeploymentInputs(BaseModel):
    """Inputs envoyés lors de la création d'un déploiement (catalogue Redhat groupe)."""
    cpu: Optional[int] = 2
    ram: Optional[int] = 4
    diskSize: Optional[int] = 80
    informations: Optional[Dict[str, Any]] = None  # {nbVM, site, image}
    typeStockage: Optional[StorageType] = StorageType.CLASSIC
    typeSauvegarde: Optional[BackupType] = BackupType.SANS
    option: Optional[NetworkOption] = NetworkOption.SANS
    description: Optional[str] = None
    metadata: Optional[List[Any]] = []
    middleware: Optional[List[Any]] = []
    # champs libres supplémentaires
    model_config = {"extra": "allow"}

    @model_validator(mode="before")
    @classmethod
    def remove_commanditaire(cls, values: Any) -> Any:
        if isinstance(values, dict):
            values.pop("commanditaire", None)
        return values


class WorkflowInputs(BaseModel):
    serviceName: str
    configuration: Dict[str, Any]
    model_config = {"extra": "allow"}


class Deployment(BaseModel):
    model_config = {"extra": "allow"}

    id: str
    name: str
    orgId: str
    ownedBy: Optional[str] = None
    createdBy: Optional[str] = None
    ownerType: Optional[OwnerType] = OwnerType.USER
    createdAt: Optional[datetime] = None
    lastUpdatedAt: Optional[datetime] = None
    lastUpdatedBy: Optional[str] = None
    description: Optional[str] = None
    blueprint: Optional[Dict[str, Any]] = {}
    leaseGracePeriodDays: Optional[int] = 1
    leaseExpireAt: Optional[datetime] = None
    inputs: Optional[WorkflowInputs | DeploymentInputs] = None
    project: Optional[ProjectRef] = None
    status: Optional[DeploymentStatus] = DeploymentStatus.CREATE_SUCCESSFUL
    deleted: Optional[bool] = False
    resources: Optional[List[Dict[str, Any]]] = []
    lastRequest: Optional[LastRequest] = None
    # champs catalogue
    catalogItemId: Optional[str] = None
    catalogItemName: Optional[str] = None
    last_seen_at: Optional[datetime] = None
    missing_since: Optional[datetime] = None
    presence_status: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def remove_deleted_and_row_updated_at(cls, values: Any) -> Any:
        if isinstance(values, dict):
            values.pop("row_updated_at", None)

            inputs = values.get("inputs")
            if isinstance(inputs, dict):
                infos = inputs.get("informations")
                if isinstance(infos, dict):
                    site = infos.get("site")
                    if site == "A":
                        infos["site"] = "siteA"
                    elif site == "B":
                        infos["site"] = "siteB"
        return values


class ResourceProperties(BaseModel):
    """Propriétés d'une ressource vSphere (machine ou disque)."""
    id: Optional[str] = None
    name: Optional[str] = None
    type: Optional[str] = None
    cpu: Optional[int] = None
    memory: Optional[int] = None
    storage: Optional[int] = None
    osType: Optional[str] = None
    image: Optional[OsImage] = None
    site: Optional[Site] = None
    zone: Optional[str] = None
    origin: Optional[ResourceOrigin] = None
    status: Optional[str] = None
    account: Optional[str] = None
    accounts: Optional[List[str]] = []
    region: Optional[str] = None
    encrypted: Optional[bool] = False
    capacityGb: Optional[int] = None
    endpointId: Optional[str] = None
    externalId: Optional[str] = None
    endpointType: Optional[str] = "vsphere"
    componentType: Optional[str] = None
    # champs custom observés dans les sources
    model_config = {"extra": "allow"}

    @model_validator(mode="before")
    @classmethod
    def normalize_site(cls, values: Any) -> Any:
        if isinstance(values, dict):
            site = values.get("site")
            if site == "A":
                values["site"] = "siteA"
            elif site == "B":
                values["site"] = "siteB"
        return values


class Resource(BaseModel):
    model_config = {"extra": "allow"}

    id: str
    name: str
    orgId: str
    type: Optional[ResourceType] = ResourceType.VSPHERE_MACHINE
    deployment: Optional[DeploymentRef] = None
    project: Optional[ProjectRef] = None
    currentRequest: Optional[Dict[str, Any]] = {}
    inprogressRequests: Optional[InprogressRequestsContainer] = None
    properties: Optional[ResourceProperties] = None
    createdAt: Optional[datetime] = None
    syncStatus: Optional[ResourceSyncStatus] = None
    origin: Optional[ResourceOrigin] = ResourceOrigin.DEPLOYED
    state: Optional[str] = None
    billable: Optional[bool] = False
    deleted: Optional[bool] = False
    last_seen_at: Optional[datetime] = None
    missing_since: Optional[datetime] = None
    presence_status: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def remove_deleted_and_row_updated_at(cls, values: Any) -> Any:
        if isinstance(values, dict):
            values.pop("row_updated_at", None)
        return values


class VraRequest(BaseModel):
    model_config = {"extra": "allow"}

    id: str
    name: Optional[RequestName] = RequestName.CREATE
    requestedBy: Optional[str] = None
    blueprintId: Optional[str] = None
    catalogItemId: Optional[str] = None
    deploymentId: Optional[str] = None
    resourceIds: Optional[List[str]] = []
    inputs: Optional[Dict[str, Any]] = None
    status: Optional[RequestStatus] = RequestStatus.SUCCESSFUL
    details: Optional[str] = ""
    createdAt: Optional[datetime] = None
    updatedAt: Optional[datetime] = None
    totalTasks: Optional[int] = 10
    completedTasks: Optional[int] = 10
    dismissed: Optional[bool] = None
    actionId: Optional[str] = None
    cancelable: Optional[bool] = None
    deleted: Optional[bool] = False
    last_seen_at: Optional[datetime] = None
    missing_since: Optional[datetime] = None
    presence_status: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def remove_deleted_and_row_updated_at(cls, values: Any) -> Any:
        if isinstance(values, dict):
            values.pop("row_updated_at", None)
        return values


# ---------------------------------------------------------------------------
# Payloads pour les endpoints de simulation
# ---------------------------------------------------------------------------

class SimulateAction(str):
    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"
    POWER_ON = "power_on"
    POWER_OFF = "power_off"


class SimulateRequest(BaseModel):
    action: str = "create"             # create | update | delete | power_on | power_off
    count: int = Field(1, ge=1, le=50) # nombre de déploiements à créer/modifier/supprimer
    catalog_item: str = CatalogItem.REDHAT_GROUPE.value
    project_id: Optional[str] = None   # si None, choisi aléatoirement


class SimulateResponse(BaseModel):
    action: str
    affected: List[str]   # ids des déploiements affectés
    message: str


class SeedRequest(BaseModel):
    count: int = Field(5, ge=1, le=200)
    catalog_item: str = CatalogItem.REDHAT_GROUPE.value


class BulkSeedRequest(BaseModel):
    deployments: int = Field(..., ge=1, le=50000)
    resources: int = Field(..., ge=1, le=200000)
    requests: int = Field(..., ge=1, le=500000)

    @model_validator(mode="after")
    def validate_counts(self) -> "BulkSeedRequest":
        if self.resources < self.deployments or self.requests < self.deployments:
            raise ValueError("Each deployment requires at least one resource and one request")
        if self.resources > self.deployments * 10 or self.requests > self.deployments * 20:
            raise ValueError("At most 10 resources and 20 requests per deployment")
        return self


class SimulateProjectRequest(BaseModel):
    count: int = Field(1, ge=1, le=50)


class VroChangeRequest(BaseModel):
    count: int = Field(1, ge=1, le=200)
    kind: Optional[Literal["workflow", "action", "resource", "category"]] = None
