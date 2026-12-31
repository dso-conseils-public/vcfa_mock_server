"""Synthetic vRA platform configuration served next to the simulated inventory.

Only the shapes follow the vRA/vRO APIs: every value is synthetic (``acme.fr`` accounts,
RFC 2544/5737 addresses, ``uuid5`` identities) and linked to the simulation catalogs,
sites and workflows.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
from dataclasses import dataclass, field
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from . import ids
from .enums import OsImage
from .fixture_profile import Design
from .inventory_content import (
    BLUEPRINT_SOURCE_ID, CREATED_AT, SOURCE_NAMES, WORKFLOW_SOURCE_ID,
)
from .store import ALLOWED_CPU, ALLOWED_DISK, ALLOWED_RAM, DOMAIN, ORG_ID, PROJECTS
from .vro import WORKFLOW_ID

UPDATED_AT = "2024-06-01T08:00:00Z"
SITES = ("siteA", "siteB")
SOURCE_PROJECT = PROJECTS[0]
VRO_TYPE = "com.vmw.vro.workflow"
BLUEPRINT_TYPE = "com.vmw.blueprint"
MACHINE_TYPE = "Cloud.vSphere.Machine"
WORKFLOW_RESOURCE_TYPE = "Custom.Workflow"
# RFC 2544 benchmark block: large enough for the full profile and never routed.
SITE_SUPERNETS = {"siteA": "198.18.0.0/16", "siteB": "198.19.0.0/16"}
NETWORKS = (("prod", 0), ("dev", 1))


def _uuid(name: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"vcfa-mock/{name}"))


def _email(role: str) -> str:
    return f"user-{uuid5(NAMESPACE_URL, f'vcfa-mock/{role}').hex[:16]}@{DOMAIN}"


def _host(name: str) -> str:
    return f"host-{uuid5(NAMESPACE_URL, f'vcfa-mock/{name}').hex[:16]}.{DOMAIN}"


SERVICE_ACCOUNT = _email("svc-platform/1")
APPROVER = _email("approver/1")
VRO_INTEGRATION_ID = _uuid("integration/vro")
VRO_INTEGRATION_NAME = "vRO-ACME"
VRO_ENDPOINT_LINK = f"/resources/endpoints/{VRO_INTEGRATION_ID}"


def _audit(created_by: str = "createdBy", updated_by: str = "updatedBy", updated: str = "updatedAt") -> dict:
    return {"createdAt": CREATED_AT, created_by: SERVICE_ACCOUNT, updated: UPDATED_AT, updated_by: SERVICE_ACCOUNT}


def _iaas(collection: str, identity: str, **links: Any) -> dict[str, Any]:
    return {"_links": {"self": {"href": f"/iaas/api/{collection}/{identity}"}, **links}}


def _site_refs(site: str) -> dict[str, str]:
    return {
        "externalRegionId": ids.external_region_id(site),
        "cloudAccountId": ids.cloud_account_id(site),
    }


# ---------------------------------------------------------------------------
# Catalog, forms and blueprint configuration
# ---------------------------------------------------------------------------

def catalog_sources(designs: list[Design]) -> list[dict[str, Any]]:
    workflows = [design for design in designs if design.kind == "workflow"]
    templates = len(designs) - len(workflows)
    common = {
        **_audit("createdBy", "lastUpdatedBy", "lastUpdatedAt"),
        "projectId": SOURCE_PROJECT["id"], "global": True, "iconId": ids.ICON_ID,
        "lastImportStartedAt": "2024-06-01T07:59:00Z", "lastImportCompletedAt": UPDATED_AT,
        "lastImportErrors": [],
    }
    return [
        {
            "id": BLUEPRINT_SOURCE_ID, "name": SOURCE_NAMES[BLUEPRINT_SOURCE_ID],
            "description": "Modèles cloud publiés pour les projets ACME", "typeId": BLUEPRINT_TYPE,
            "config": {"sourceProjectId": SOURCE_PROJECT["id"]},
            "itemsFound": templates, "itemsImported": templates, **common,
        },
        {
            "id": WORKFLOW_SOURCE_ID, "name": SOURCE_NAMES[WORKFLOW_SOURCE_ID],
            "description": "Workflows vRO publiés dans le catalogue", "typeId": VRO_TYPE,
            "config": {"workflows": [
                {
                    "id": design.workflow_id, "name": design.name, "version": "1.0.0",
                    "integration": {"name": VRO_INTEGRATION_NAME, "endpointConfigurationLink": VRO_ENDPOINT_LINK},
                }
                for design in workflows
            ]},
            "itemsFound": len(workflows), "itemsImported": len(workflows), **common,
        },
    ]


def entitlements(
    project_id: str, sources: list[dict[str, Any]], workflow_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """The source project shares both sources; the others get the templates and each workflow item."""
    is_source = project_id == SOURCE_PROJECT["id"]
    shared = [
        {
            "id": source["id"], "type": "CatalogSourceIdentifier", "name": source["name"],
            "description": source["description"], "sourceType": source["typeId"],
            "numItems": source["itemsImported"], "iconId": source["iconId"],
        }
        for source in sources if is_source or source["id"] != WORKFLOW_SOURCE_ID
    ]
    if not is_source:
        shared.extend(
            {
                "id": item["id"], "type": "CatalogItemIdentifier", "name": item["name"],
                "description": item["description"], "sourceName": item["sourceName"],
                "sourceType": item["type"]["id"], "iconId": item["iconId"],
            }
            for item in workflow_items
        )
    return [
        {
            "id": _uuid(f"entitlement/{project_id}/{definition['id']}"),
            "projectId": project_id, "definition": definition, "migrated": False,
        }
        for definition in shared
    ]


_FIELD_VALUES = {
    "cpu": ALLOWED_CPU, "ram": ALLOWED_RAM, "diskSize": ALLOWED_DISK, "tier": ["standard", "premium"],
}


def catalog_form(item: dict[str, Any], design: Design) -> dict[str, Any]:
    properties = item["schema"]["properties"]
    form = {
        "layout": {"pages": [{
            "id": "page_general", "title": "Général",
            "sections": [
                {"id": f"section_{name}", "fields": [{
                    "id": name, "signpostPosition": "right-middle",
                    "display": "dropDown" if name in _FIELD_VALUES else "textField",
                }]}
                for name in properties
            ],
        }]},
        "schema": {
            name: {
                "label": name, "type": {"dataType": spec["type"], "isMultiple": False},
                "constraints": {"required": True},
                **({"valueList": [{"label": str(value), "value": value} for value in _FIELD_VALUES[name]]}
                   if name in _FIELD_VALUES else {}),
            }
            for name, spec in properties.items()
        },
        "options": {"externalValidations": []},
    }
    index = design.fixture_index
    return {
        "id": item["formId"], "name": item["name"], "form": json.dumps(form, ensure_ascii=False),
        "formFormat": "JSON", "styles": None, "sourceType": item["type"]["id"], "sourceId": item["id"],
        "providerRef": item["externalId"], "tenant": ORG_ID, "type": "requestForm",
        "status": "OFF" if index is not None and index % 7 == 0 else "ON",
    }


def property_groups() -> list[dict[str, Any]]:
    def enum(values: list, kind: str) -> dict[str, Any]:
        return {"type": kind, "enum": values, "default": values[0]}

    project = PROJECTS[1]
    groups = [
        ("acmeSizing", "Dimensionnement des VM", "INPUT", None, {
            "cpu": enum(ALLOWED_CPU, "integer"), "ram": enum(ALLOWED_RAM, "integer"),
            "diskSize": enum(ALLOWED_DISK, "integer"),
        }),
        ("acmeStorage", "Stockage et sauvegarde", "INPUT", None, {
            "typeStockage": enum(["classic", "premium"], "string"),
            "typeSauvegarde": enum(["sans", "standard", "premium"], "string"),
        }),
        ("acmeNetwork", "Options réseau du projet", "INPUT", project, {
            "option": enum(["sans", "prive", "public"], "string"),
        }),
        ("acmeConstants", "Constantes de la plateforme", "CONSTANT", None, {
            "domain": {"type": "string", "const": DOMAIN},
            "defaultSite": {"type": "string", "const": SITES[0]},
        }),
    ]
    return [
        {
            "id": _uuid(f"property-group/{name}"), "name": name, "displayName": display,
            "description": f"Groupe de propriétés {display.lower()}", "type": kind, "orgId": ORG_ID,
            "projectId": owner["id"] if owner else None, "projectName": owner["name"] if owner else None,
            "properties": properties, **_audit(),
        }
        for name, display, kind, owner, properties in groups
    ]


_BLUEPRINT_TYPES = (
    ("Cloud.Machine", "Machine", "provisioning", "", ("image", "flavor", "cpuCount", "totalMemoryMB")),
    ("Cloud.Network", "Réseau", "provisioning", "", ("networkType",)),
    ("Cloud.SecurityGroup", "Groupe de sécurité", "provisioning", "", ("securityGroupType", "rules")),
    (MACHINE_TYPE, "Machine vSphere", "provisioning", "vsphere", ("image", "cpuCount", "totalMemoryMB", "folderName")),
    ("Cloud.vSphere.Disk", "Disque vSphere", "provisioning", "vsphere", ("capacityGb", "provisioningType")),
    ("Cloud.vSphere.Network", "Réseau vSphere", "provisioning", "vsphere", ("networkType", "networkCidr")),
    ("Cloud.vRO.Workflow", "Workflow vRO", "vro-workflow", "vro", ("workflowId",)),
    (WORKFLOW_RESOURCE_TYPE, "Service XaaS", "vro-workflow", "vro", ("serviceName", "tier")),
)


def _schema(properties: tuple[str, ...]) -> dict[str, Any]:
    return {"type": "object", "properties": {name: {"type": "string"} for name in properties}}


def blueprint_resource_types() -> list[dict[str, Any]]:
    return [
        {
            "id": name, "name": name, "displayName": display, "description": f"Ressource {display}",
            "providerId": provider, "providerName": "Cloud Assembly" if provider == "provisioning" else "vRealize Orchestrator",
            "providerVersion": "8.16.0", "endpointType": endpoint, "composable": True,
            "schema": _schema(properties),
            "operations": {op: f"{provider}:{name}:{op}" for op in ("allocate", "create", "read", "update", "delete")},
        }
        for name, display, provider, endpoint, properties in _BLUEPRINT_TYPES
    ]


def terraform_versions() -> list[dict[str, Any]]:
    return [
        {
            "id": _uuid(f"terraform/{version}"), "version": version, "orgId": ORG_ID, "enabled": enabled,
            "url": f"https://releases.hashicorp.com/terraform/{version}/terraform_{version}_linux_amd64.zip",
            "sha256Checksum": hashlib.sha256(f"vcfa-mock/terraform/{version}".encode()).hexdigest(),
            **_audit(),
        }
        for version, enabled in (("1.5.7", True), ("1.9.8", True), ("1.0.11", False))
    ]


_DEPLOYMENT_TYPES = (
    (MACHINE_TYPE, "Machine vSphere", "provisioning-service", "vsphere", ["Cloud.Machine"]),
    ("Cloud.vSphere.Disk", "Disque vSphere", "provisioning-service", "vsphere", ["Cloud.Volume"]),
    ("Cloud.vSphere.Network", "Réseau vSphere", "provisioning-service", "vsphere", ["Cloud.Network"]),
    ("Cloud.vSphere.Snapshot", "Snapshot vSphere", "provisioning-service", "vsphere", []),
    (WORKFLOW_RESOURCE_TYPE, "Service XaaS", "vro-workflow", None, []),
)


def deployment_resource_types() -> list[dict[str, Any]]:
    return [
        {
            "id": name, "name": name, "displayName": display, "description": f"Ressource {display}",
            "providerId": provider, "accountType": account, "abstractTypes": abstract,
            "composable": True, "containerType": False, "schema": _schema(("name",)), **_audit(),
        }
        for name, display, provider, account, abstract in _DEPLOYMENT_TYPES
    ]


# ---------------------------------------------------------------------------
# Governance and extensibility
# ---------------------------------------------------------------------------

def policies() -> list[dict[str, Any]]:
    lease_project = PROJECTS[1]
    rows = [
        ("approval", "Approbation des suppressions", "com.vmware.policy.approval", None,
         {"matchExpression": [{"key": "actionId", "operator": "eq", "value": "Deployment.Delete"}]},
         {"level": 1, "approverType": "USER", "approvers": [f"USER:{APPROVER}"], "approvalMode": "ANY_OF",
          "autoApprovalDecision": "REJECT", "autoApprovalExpiry": 3, "actions": ["Deployment.Delete"]},
         {"matchExpression": [{"key": "id", "operator": "notEq", "value": SOURCE_PROJECT["id"]}]}),
        ("entitlement", "Partage du catalogue ACME", "com.vmware.policy.catalog.entitlement", SOURCE_PROJECT["id"],
         None,
         {"entitledUsers": [{"userType": "USER", "principals": [{"type": "PROJECT", "referenceId": ""}],
                             "items": [{"id": source, "type": "CATALOG_SOURCE_IDENTIFIER"}
                                       for source in (BLUEPRINT_SOURCE_ID, WORKFLOW_SOURCE_ID)]}]}, None),
        ("day2", "Actions de jour 2 autorisées", "com.vmware.policy.deployment.action", None, None,
         {"allowedActions": [{"authorities": ["ROLE:member"], "actions": [
             "Deployment.Resize", "Deployment.Snapshot", "Deployment.PowerOff", "Deployment.PowerOn",
             "Deployment.UpdateConfiguration", "Deployment.RunWorkflow",
         ]}]}, None),
        ("lease", "Bail des déploiements de test", "com.vmware.policy.deployment.lease", lease_project["id"], None,
         {"leaseTermMax": 30, "leaseTotalTermMax": 90, "leaseGrace": 7}, None),
    ]
    return [
        {
            "id": _uuid(f"policy/{key}"), "name": name, "description": f"Politique {name.lower()}",
            "typeId": type_id, "enforcementType": "HARD", "orgId": ORG_ID, "projectId": project,
            "scopeCriteria": scope, "criteria": criteria, "definition": definition,
            **_audit("createdBy", "lastUpdatedBy", "lastUpdatedAt"),
        }
        for key, name, type_id, project, criteria, definition, scope in rows
    ]


_TOPICS = (
    ("compute.allocation.pre", "Allocation des machines", "provisioning", True),
    ("compute.provision.post", "Machine provisionnée", "provisioning", True),
    ("compute.removal.post", "Machine supprimée", "provisioning", False),
    ("deployment.request.post", "Requête de déploiement terminée", "deployment", False),
    ("deployment.resource.request.post", "Requête de ressource terminée", "deployment", False),
)


def event_topics() -> list[dict[str, Any]]:
    return [
        {
            "id": topic, "name": name, "description": f"Événement « {name} »", "type": "REGULAR",
            "serviceTypeId": service, "blockable": blockable, "orgId": ORG_ID,
            "schema": {"type": "object", "properties": {
                "projectId": {"type": "string"}, "deploymentId": {"type": "string"},
                "resourceIds": {"type": "array", "items": {"type": "string"}},
            }},
        }
        for topic, name, service, blockable in _TOPICS
    ]


def subscriptions() -> list[dict[str, Any]]:
    rows = (
        ("naming", "ACME - Nommage des machines", "compute.allocation.pre", True, False, 10, 30, None),
        ("cmdb-add", "ACME - Enregistrement CMDB", "compute.provision.post", False, False, 10, 60, SOURCE_PROJECT["id"]),
        ("cmdb-remove", "ACME - Retrait CMDB", "compute.removal.post", False, False, 10, 60, None),
        ("notify", "ACME - Notification des requêtes", "deployment.request.post", False, True, 20, 30, None),
    )
    # Event broker ids are "sub_" followed by a millisecond timestamp; owners are user names.
    return [
        {
            "id": f"sub_{1704067200000 + index * 60_000}", "name": name, "description": f"Abonnement {name}",
            "type": "RUNNABLE", "eventTopicId": topic, "runnableType": "extensibility.vro",
            "runnableId": WORKFLOW_ID, "blocking": blocking, "broadcast": False, "contextual": False,
            "disabled": disabled, "system": False, "priority": priority, "timeout": timeout,
            "criteria": f"event.data.projectId == '{project}'" if project else "",
            "constraints": {"projectId": [project]} if project else {},
            "orgId": ORG_ID, "ownerId": "svcacme1", "subscriberId": "acme-vro-svc1",
        }
        for index, (key, name, topic, blocking, disabled, priority, timeout, project) in enumerate(rows)
    ]


def _runnable(parameters: tuple[str, ...]) -> dict[str, Any]:
    return {
        "id": WORKFLOW_ID, "name": ids.label("Workflow XaaS"), "type": "vro.workflow", "endpointLink": VRO_ENDPOINT_LINK,
        "inputParameters": [{"type": "string", "name": name} for name in parameters],
    }


def custom_resource_types() -> list[dict[str, Any]]:
    return [{
        "id": _uuid("custom-resource-type/workflow"), "displayName": "Service XaaS",
        "description": "Ressource personnalisée créée par le workflow XaaS",
        "resourceType": WORKFLOW_RESOURCE_TYPE, "externalType": "Properties", "status": "RELEASED",
        "projectId": SOURCE_PROJECT["id"], "orgId": ORG_ID,
        "mainActions": {action: _runnable(("serviceName",)) for action in ("create", "update", "delete")},
        "properties": _schema(("serviceName", "tier", "configuration")),
    }]


def custom_resource_actions() -> list[dict[str, Any]]:
    rows = (
        ("UpdateConfiguration", "Mettre à jour la configuration", WORKFLOW_RESOURCE_TYPE, "RELEASED", ("serviceName", "tier")),
        ("RunWorkflow", "Exécuter le workflow", WORKFLOW_RESOURCE_TYPE, "RELEASED", ("serviceName",)),
        ("AddDisk", "Ajouter un disque", MACHINE_TYPE, "DRAFT", ("diskSize",)),
    )
    result = []
    for name, display, resource_type, status, parameters in rows:
        identity = _uuid(f"custom-resource-action/{resource_type}/{name}")
        result.append({
            "id": identity, "name": name, "displayName": display, "description": display,
            "providerName": "vro-workflow", "resourceType": resource_type, "status": status, "orgId": ORG_ID,
            "runnableItem": {**_runnable(parameters), "inputBindings": [
                {"inputKey": "serviceName", "type": {"dataType": "string", "isMultiple": False},
                 "bindingAction": {"type": "BINDING", "value": "${properties.serviceName}"}},
            ]},
            "formDefinition": {
                "id": _uuid(f"form/custom-action/{identity}"), "name": display, "tenant": ORG_ID,
                "form": json.dumps({"layout": {"pages": []}, "schema": {}}), "formFormat": "JSON",
                "sourceType": "resource.action", "sourceId": f"{resource_type}.custom.{name}",
                "type": "requestForm", "status": "ON",
            },
        })
    return result


# ---------------------------------------------------------------------------
# IaaS infrastructure
# ---------------------------------------------------------------------------

def integrations() -> list[dict[str, Any]]:
    rows = (
        ("vro", VRO_INTEGRATION_NAME, "vro", {"hostName": _host("vro"), "dcId": "onprem"}),
        ("ipam", "IPAM-ACME", "ipam", {"hostName": _host("ipam"), "providerId": "acme-ipam"}),
        ("gitlab", "GitLab-ACME", "com.gitlab", {"url": f"https://{_host('gitlab')}"}),
    )
    result = []
    for key, name, kind, properties in rows:
        identity = VRO_INTEGRATION_ID if key == "vro" else _uuid(f"integration/{key}")
        result.append({
            "id": identity, "name": name, "description": f"Intégration {name}", "integrationType": kind,
            "integrationProperties": properties, "customProperties": {"ACME.team": "platform"}, "orgId": ORG_ID,
            "createdAt": CREATED_AT, "updatedAt": UPDATED_AT, **_iaas("integrations", identity),
        })
    return result


_IMAGES = {
    OsImage.RHEL_9_4: "linux", OsImage.RHEL_9_6: "linux", OsImage.UBUNTU_22: "linux",
    OsImage.DEBIAN_12: "linux", OsImage.WINDOWS_2019: "windows", OsImage.WINDOWS_2022: "windows",
}


def image_profiles() -> list[dict[str, Any]]:
    result = []
    for site in SITES:
        # vRA image profile ids join an organisation-level UUID and the region UUID.
        identity = f"{_uuid('image-profile/acme')}-{ids.region_id(site)}"
        result.append({
            "id": identity, "name": f"images-{site}", "description": f"Images du site {site.upper()}",
            **_site_refs(site), "orgId": ORG_ID, "createdAt": CREATED_AT, "updatedAt": UPDATED_AT,
            "imageMappings": {"externalRegionId": ids.external_region_id(site), "mapping": {
                image.value: {
                    "id": ids.sha1_id("image-mapping", f"{site}/{image.value}"), "name": image.value,
                    "osFamily": family.upper(), "externalId": _uuid(f"template/{site}/{image.value}"),
                }
                for image, family in _IMAGES.items()
            }},
            **_iaas("image-profiles", identity),
        })
    return result


def flavor_profiles() -> list[dict[str, Any]]:
    sizes = {"small": 0, "medium": 1, "large": 2, "xlarge": 3}
    result = []
    for site in SITES:
        identity = _uuid(f"flavor-profile/{site}")
        result.append({
            "id": identity, "name": f"gabarits-{site}", "description": f"Gabarits du site {site.upper()}",
            **_site_refs(site), "orgId": ORG_ID, "createdAt": CREATED_AT, "updatedAt": UPDATED_AT,
            "flavorMappings": {"mapping": {
                name: {"cpuCount": ALLOWED_CPU[index], "memoryInMB": ALLOWED_RAM[index] * 1024}
                for name, index in sizes.items()
            }},
            **_iaas("flavor-profiles", identity),
        })
    return result


def storage_profiles() -> list[dict[str, Any]]:
    result = []
    for site in SITES:
        for priority, tier in enumerate(("classic", "premium"), 1):
            identity = _uuid(f"storage-profile/{site}/{tier}")
            result.append({
                "id": identity, "name": f"stockage-{tier}-{site}", "description": f"Stockage {tier} {site.upper()}",
                **_site_refs(site), "defaultItem": tier == "classic", "priority": priority,
                "storageFilterType": "MANUAL", "supportsEncryption": tier == "premium",
                "diskProperties": {"provisioningType": "thin", "sharesLevel": "normal", "limitIops": "", "shares": ""},
                "tags": [{"key": "storage", "value": tier}], "tagsToMatch": [{"key": "storage", "value": tier}],
                "computeHostId": _uuid(f"cluster/{site}") if tier == "premium" else None,
                "orgId": ORG_ID, "createdAt": CREATED_AT, "updatedAt": UPDATED_AT,
                **_iaas("storage-profiles", identity),
            })
    return result


def _cidr(site: str, index: int) -> ipaddress.IPv4Network:
    return list(ipaddress.ip_network(SITE_SUPERNETS[site]).subnets(new_prefix=18))[index]


def networks() -> list[dict[str, Any]]:
    result = []
    for site in SITES:
        for name, index in NETWORKS:
            identity = _uuid(f"network/{site}/{name}")
            result.append({
                "id": identity, "name": f"VLAN-{name.upper()}-{site.upper()}",
                "description": f"Réseau {name} du site {site.upper()}",
                "externalId": f"DistributedVirtualPortgroup:dvportgroup-{ids.moref(site, 10 + index)}",
                "externalRegionId": ids.external_region_id(site), "cloudAccountIds": [ids.cloud_account_id(site)],
                "cidr": str(_cidr(site, index)), "tags": [{"key": "env", "value": name}],
                "customProperties": {"networkType": "VLAN"}, "orgId": ORG_ID, "updatedAt": UPDATED_AT,
                **_iaas("networks", identity, **{"network-domains": {"hrefs": [
                    f"/iaas/api/network-domains/{_uuid(f'network-domain/{site}')}"
                ]}}),
            })
    return result


def network_profiles() -> list[dict[str, Any]]:
    result = []
    for site in SITES:
        identity = _uuid(f"network-profile/{site}")
        result.append({
            "id": identity, "name": f"reseaux-{site}", "description": f"Réseaux du site {site.upper()}",
            **_site_refs(site), "isolationType": "NONE", "customProperties": {"ACME.site": site},
            "tags": [{"key": "site", "value": site}], "orgId": ORG_ID,
            "createdAt": CREATED_AT, "updatedAt": UPDATED_AT,
            **_iaas("network-profiles", identity, **{"fabric-networks": {"hrefs": [
                f"/iaas/api/fabric-networks/{_uuid(f'network/{site}/{name}')}" for name, _ in NETWORKS
            ]}}),
        })
    return result


def network_ip_ranges() -> list[dict[str, Any]]:
    result = []
    for site in SITES:
        for name, index in NETWORKS:
            network = _cidr(site, index)
            start, end = network.network_address + 10, network.broadcast_address - 5
            identity = _uuid(f"ip-range/{site}/{name}")
            result.append({
                "id": identity, "name": f"plage-{name}-{site}", "description": f"Plage {name} {site.upper()}",
                "ipVersion": "IPv4", "startIPAddress": str(start), "endIPAddress": str(end),
                "site": site, "role": name,
                "orgId": ORG_ID, "createdAt": CREATED_AT, "updatedAt": UPDATED_AT,
                **_iaas("network-ip-ranges", identity, **{"fabric-network": {
                    "href": f"/iaas/api/fabric-networks/{_uuid(f'network/{site}/{name}')}"
                }}),
            })
    return result


def ip_range_usage(ip_range: dict[str, Any], machines: dict[str, tuple[int, int]]) -> dict[str, Any]:
    """Allocation counters derived from the live and deleted VMs of the range site."""
    total = int(ipaddress.ip_address(ip_range["endIPAddress"])) - int(ipaddress.ip_address(ip_range["startIPAddress"])) + 1
    live, deleted = machines.get(ip_range["site"], (0, 0))

    # Production holds two thirds of the site VMs, development the remaining third.
    def share(count: int) -> int:
        return count - count // 3 if ip_range["role"] == "prod" else count // 3

    allocated = min(total, share(live))
    released = share(deleted)
    result = {key: value for key, value in ip_range.items() if key not in {"site", "role"}}
    result.update({
        "totalNumberOfIPs": total, "numberOfAllocatedIPs": allocated, "numberOfSystemAllocatedIPs": allocated,
        "numberOfUserAllocatedIPs": 0, "numberOfReleasedIPs": released, "numberOfAvailableIPs": total - allocated,
    })
    return result


def network_domains() -> list[dict[str, Any]]:
    result = []
    for site in SITES:
        identity = _uuid(f"network-domain/{site}")
        result.append({
            "id": identity, "name": f"DVS-{site.upper()}",
            "externalId": f"VmwareDistributedVirtualSwitch:dvs-{ids.moref(site, 5)}",
            "externalRegionId": ids.external_region_id(site), "cloudAccountIds": [ids.cloud_account_id(site)],
            "customProperties": {"ACME.site": site}, "orgId": ORG_ID, "createdAt": CREATED_AT, "updatedAt": UPDATED_AT,
            **_iaas("network-domains", identity),
        })
    return result


def security_groups() -> list[dict[str, Any]]:
    result = []
    for site in SITES:
        for role, port in (("web", "443"), ("db", "5432")):
            identity = _uuid(f"security-group/{site}/{role}")
            result.append({
                "id": identity, "name": f"SG-{role.upper()}-{site.upper()}", "description": f"Flux {role} {site.upper()}",
                "externalId": _uuid(f"nsgroup/{site}/{role}"),
                "externalRegionId": ids.external_region_id(site), "cloudAccountIds": [ids.cloud_account_id(site)],
                "rules": [{
                    "name": f"allow-{role}", "direction": "inbound", "access": "Allow", "protocol": "TCP",
                    "ports": port, "ipRangeCidr": SITE_SUPERNETS[site],
                }],
                "tags": [{"key": "role", "value": role}], "orgId": ORG_ID,
                "createdAt": CREATED_AT, "updatedAt": UPDATED_AT, **_iaas("security-groups", identity),
            })
    return result


def naming(machine_counter: int) -> list[dict[str, Any]]:
    """Custom naming whose machine counter follows the simulated provisioning."""
    project = PROJECTS[0]
    return [
        {
            "id": _uuid("naming/machines"), "name": "ACME - Nommage des machines",
            "description": "Nom des machines créées par les déploiements", "orgId": ORG_ID,
            "projects": [{"id": _uuid("naming/machines/org"), "projectId": "*", "projectName": "*",
                          "active": True, "orgDefault": True, "defaultOrg": True, "orgId": ORG_ID}],
            "templates": [{
                "id": _uuid("naming/machines/compute"), "name": "machines", "resourceType": "COMPUTE",
                "resourceTypeName": "Machine", "resourceDefault": True, "uniqueName": True,
                "pattern": "acme-${project.name}-${######}", "staticPattern": "", "startCounter": 1,
                "incrementStep": 1, "counters": [{
                    "id": _uuid("naming/machines/counter"), "projectId": "*", "cpCurrentCounter": machine_counter,
                }],
            }],
        },
        {
            "id": _uuid("naming/networks"), "name": "ACME - Nommage des réseaux",
            "description": "Nom des réseaux du projet de référence", "orgId": ORG_ID,
            "projects": [{"id": _uuid("naming/networks/project"), "projectId": project["id"],
                          "projectName": project["name"], "active": True, "orgDefault": False,
                          "defaultOrg": False, "orgId": ORG_ID}],
            "templates": [{
                "id": _uuid("naming/networks/network"), "name": "reseaux", "resourceType": "NETWORK",
                "resourceTypeName": "Network", "resourceDefault": False, "uniqueName": True,
                "pattern": "net-${project.name}-${###}", "staticPattern": "", "startCounter": 1,
                "incrementStep": 1, "counters": [],
            }],
        },
    ]


# ---------------------------------------------------------------------------
# vRO content
# ---------------------------------------------------------------------------
# Actions, resources and workflows are ``vro_objects`` rows (see ``vro.py``); packages group them.


def _reference(kind: str, obj: dict[str, Any], names: tuple[str, ...], href: str) -> dict[str, Any]:
    return {kind: {
        "attributes": [{"name": name, "value": obj.get(name, "")} for name in names],
        "href": href, "rel": "down",
    }}


def vro_packages(workflows: list[dict[str, Any]], actions: list[dict[str, Any]], resources: list[dict[str, Any]],
                 configurations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Static packages hold the hand-written objects; ``fr.acme.automation`` holds the generated ones."""
    action_names = ("id", "name", "description", "fqn", "version", "result-type", "module")

    def workflow_refs(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [_reference("workflow", {**item, "name": item["display-name"]}, ("id", "name", "description", "version"),
                           f"/vco/api/workflows/{item['id']}/") for item in items]

    def action_refs(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [_reference("actions", {**item, "result-type": item["output-type"]}, action_names, item["href"])
                for item in items]

    def resource_refs(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [_reference("resource", {**item, "mimeType": item["mime-type"]},
                           ("id", "name", "description", "version", "mimeType"), item["href"]) for item in items]

    def static_actions(*prefixes: str) -> list[dict[str, Any]]:
        return [item for item in actions if not item.get("_generated") and item["module"].startswith(prefixes)]

    packages = [
        ("fr.acme.library", "Bibliothèque ACME : actions, ressources et configurations", [],
         action_refs(static_actions("fr.acme.library")),
         [_reference("configuration", item, ("id", "name", "description", "version"),
                     f"/vco/api/configurations/{item['id']}/") for item in configurations],
         resource_refs([item for item in resources if not item.get("_generated")])),
        ("fr.acme.xaas", "Services XaaS du catalogue", workflow_refs([item for item in workflows if item.get("_catalog")]),
         action_refs(static_actions("fr.acme.xaas")), [], []),
        ("fr.acme.network", "Réseau et notifications", [],
         action_refs(static_actions("fr.acme.network", "fr.acme.notification")), [], []),
        ("fr.acme.automation", "Workflows, actions et ressources d'automatisation",
         workflow_refs([item for item in workflows if item.get("_generated") and not item.get("_catalog")]),
         action_refs([item for item in actions if item.get("_generated")]), [],
         resource_refs([item for item in resources if item.get("_generated")])),
    ]
    return [
        {
            "id": ids.vro_hex_id("vro-package", name), "name": name, "description": description,
            "href": f"/vco/api/packages/{name}/", "workflows": package_workflows, "actions": package_actions,
            "configurations": package_configurations, "resources": package_resources,
            "environments": [], "workflowTokens": [], "policy-templates": [], "environment-repositories": [],
            "used-plugins": [],
        }
        for name, description, package_workflows, package_actions, package_configurations, package_resources in packages
    ]


def vro_tasks() -> list[dict[str, Any]]:
    rows = (
        ("purge-snapshots", "ACME - Purge des snapshots", "pending", "normal", "every-days", "02:00:00",
         ("olderThanDays", "number", 7)),
        ("sync-cmdb", "ACME - Synchronisation CMDB", "pending", "start-in-the-past", "every-hours", "00:15:00",
         ("site", "string", "siteA")),
        ("weekly-report", "ACME - Rapport hebdomadaire", "suspended", "normal", "every-weeks", "Monday 06:00:00",
         ("recipient", "string", _email("report/1"))),
    )
    result = []
    for key, name, state, mode, cycle, pattern, (input_name, input_type, input_value) in rows:
        identity = ids.vro_hex_id("vro-task", key)
        href = f"/vco/api/tasks/{identity}/"
        result.append({
            "id": identity, "name": name, "description": f"Tâche planifiée {name}", "href": href,
            "state": state, "user": SERVICE_ACCOUNT, "start-mode": mode, "recurrence-cycle": cycle,
            "recurrence-pattern": pattern, "recurrence-start-date": CREATED_AT, "recurrence-end-date": None,
            "running-instance-id": None, "formInputs": [{
                "name": input_name, "type": input_type, "value": {input_type: {"value": input_value}},
            }],
            "workflow": {"id": WORKFLOW_ID, "name": ids.label("Workflow XaaS"), "customized-icon": False,
                         "href": f"/vco/api/workflows/{WORKFLOW_ID}/"},
            "relations": {"link": [
                {"href": "/vco/api/tasks/", "rel": "up"}, {"href": f"{href}executions/", "rel": "executions"},
                {"href": href, "rel": "remove"}, {"href": f"{href}permissions/", "rel": "permissions"},
            ]},
        })
    return result


@dataclass
class PlatformContent:
    """Static synthetic platform objects, computed once per process."""

    designs: list[Design]
    catalog_sources: list[dict[str, Any]] = field(init=False)
    property_groups: list[dict[str, Any]] = field(default_factory=property_groups)
    blueprint_resource_types: list[dict[str, Any]] = field(default_factory=blueprint_resource_types)
    terraform_versions: list[dict[str, Any]] = field(default_factory=terraform_versions)
    deployment_resource_types: list[dict[str, Any]] = field(default_factory=deployment_resource_types)
    policies: list[dict[str, Any]] = field(default_factory=policies)
    event_topics: list[dict[str, Any]] = field(default_factory=event_topics)
    subscriptions: list[dict[str, Any]] = field(default_factory=subscriptions)
    custom_resource_types: list[dict[str, Any]] = field(default_factory=custom_resource_types)
    custom_resource_actions: list[dict[str, Any]] = field(default_factory=custom_resource_actions)
    integrations: list[dict[str, Any]] = field(default_factory=integrations)
    image_profiles: list[dict[str, Any]] = field(default_factory=image_profiles)
    flavor_profiles: list[dict[str, Any]] = field(default_factory=flavor_profiles)
    storage_profiles: list[dict[str, Any]] = field(default_factory=storage_profiles)
    network_profiles: list[dict[str, Any]] = field(default_factory=network_profiles)
    networks: list[dict[str, Any]] = field(default_factory=networks)
    network_ip_ranges: list[dict[str, Any]] = field(default_factory=network_ip_ranges)
    network_domains: list[dict[str, Any]] = field(default_factory=network_domains)
    security_groups: list[dict[str, Any]] = field(default_factory=security_groups)
    vro_tasks: list[dict[str, Any]] = field(default_factory=vro_tasks)

    def __post_init__(self) -> None:
        self.catalog_sources = catalog_sources(self.designs)
        self.designs_by_id = {design.id: design for design in self.designs}
        self.workflow_designs = {design.id: design for design in self.designs if design.kind == "workflow"}
