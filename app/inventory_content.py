"""Synthetic design objects linked to the lifecycle simulation catalog."""

from typing import Any

from . import ids
from .fixture_profile import Design, FIXTURE_DESIGNS
from .simulation_config import SimulationConfig
from .store import CATALOG_BLUEPRINT_MAP, ORG_ID, PROJECTS
from .vro import WORKFLOW_ID

CREATED_AT = "2024-01-01T00:00:00Z"
BLUEPRINT_SOURCE_ID = ids.vra_id("catalog-source", "blueprints")
WORKFLOW_SOURCE_ID = ids.vra_id("catalog-source", "workflows")
SOURCE_NAMES = {
    BLUEPRINT_SOURCE_ID: "ACME - Modèles cloud",
    WORKFLOW_SOURCE_ID: "ACME - Workflows vRO",
}


def has_custom_form(design: Design) -> bool:
    # One fixture template in ten keeps the default vRA form (no custom form).
    return design.kind == "workflow" or (design.fixture_index or 1) % 10 != 0


def source_id(design: Design) -> str:
    return WORKFLOW_SOURCE_ID if design.kind == "workflow" else BLUEPRINT_SOURCE_ID


def designs(config: SimulationConfig, profile: str) -> list[Design]:
    result = [
        Design(c.id, ids.label(c.name), c.kind, CATALOG_BLUEPRINT_MAP[c.id], WORKFLOW_ID if c.kind == "workflow" else None)
        for c in config.catalogs
    ]
    if profile == "full":
        result.extend(FIXTURE_DESIGNS)
    return result


def catalog_items(designs: list[Design]) -> list[dict[str, Any]]:
    return [
        {
            "id": catalog.id, "name": catalog.name,
            "type": {
                "id": "com.vmw.vro.workflow" if catalog.kind == "workflow" else "com.vmw.blueprint",
                "name": "Workflow" if catalog.kind == "workflow" else "Cloud Template",
            },
            "externalId": catalog.workflow_id or f"/blueprint/api/blueprints/{catalog.blueprint_id}",
            "sourceId": source_id(catalog), "sourceName": SOURCE_NAMES[source_id(catalog)],
            "description": "Synthetic catalog item", "iconId": ids.ICON_ID,
            "formId": ids.form_id(catalog.key) if has_custom_form(catalog) else None, "projectIds": [],
            "createdAt": CREATED_AT, "lastUpdatedAt": CREATED_AT,
            "schema": {
                "type": "object",
                "properties": (
                    {"serviceName": {"type": "string"}, "tier": {"type": "string"}}
                    if catalog.kind == "workflow" else
                    {"cpu": {"type": "integer"}, "ram": {"type": "integer"}, "diskSize": {"type": "integer"}}
                ),
            },
        }
        for catalog in designs
    ]


def blueprints(designs: list[Design]) -> list[dict[str, Any]]:
    # A vRO workflow catalog item is not backed by a cloud template ("inline-blueprint").
    return [
        {
            "id": catalog.blueprint_id, "name": catalog.name,
            "orgId": ORG_ID, "projectId": PROJECTS[0]["id"], "projectName": PROJECTS[0]["name"],
            "description": "Synthetic cloud template",
            "createdAt": CREATED_AT, "updatedAt": CREATED_AT,
            "status": "RELEASED", "valid": True, "totalVersions": 1, "totalReleasedVersions": 1,
            "content": (
                "formatVersion: 1\ninputs:\n  cpu:\n    type: integer\n    default: 2\n"
                "resources:\n  machine:\n    type: Cloud.Machine\n    properties:\n"
                "      cpuCount: '${input.cpu}'\n"
                f"      image: mock-{catalog.kind}\n"
            ),
        }
        for catalog in designs if catalog.blueprint_id != ids.INLINE_BLUEPRINT
    ]


def tags(profile: str) -> list[dict[str, str]]:
    pairs = [("environment", "mock"), ("tier", "standard"), ("os", "linux"), ("os", "windows")]
    if profile == "full":
        pairs.extend(("fixture", f"service-{i:03}") for i in range(1, 201))
    return [
        {"id": ids.vra_id("tag", f"{key}/{value}"), "key": key, "value": value}
        for key, value in pairs
    ]
