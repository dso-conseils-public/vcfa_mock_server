"""Synthetic vRO objects: categories, configurations, workflows, actions and resources.

Each object is one ``vro_objects`` row (``id``, ``kind``, JSON ``payload``). Payload keys starting
with ``_`` are internal (rank, category, content seed) and :func:`public` strips them before the
object is served. A deleted object keeps its row with the ``deleted`` kind so that the seed does
not recreate it at the next start.
"""

from __future__ import annotations

import json
import logging
import random
from functools import partial
from typing import Any, Callable, Iterable, Optional
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from . import ids
from . import vro_generator as generator
from .admin_db_models import VroObjectDB
from .database import SessionLocal
from .fixture_profile import FIXTURE_DESIGNS

logger = logging.getLogger("uvicorn.error")

CATEGORY_TYPE = "ConfigurationElementCategory"
CONFIGURATION_TYPE = "ConfigurationElement"
RESOURCE_CATEGORY_TYPE = "ResourceElementCategory"
RESOURCE_TYPE = "ResourceElement"
WORKFLOW_CATEGORY_TYPE = "WorkflowCategory"
MODULE_CATEGORY_TYPE = "ScriptModuleCategory"
DELETED = "deleted"
ROOT = "acme"
CATALOG_CATEGORY = "acme/Catalogue XaaS"
MAX_CATEGORY_DEPTH = 7
LIBRARY_PER_LEVEL = 6
GENERATED_ACTIONS = 40
GENERATED_RESOURCES = 16
CATALOG_RANK = 1_000_000

# Paths read by the getJsonContent action; resource elements live in their leaves.
RESOURCE_CATEGORY_PATHS = (
    "acme",
    "acme/Services Externes",
    "acme/Services Externes/DBAAS Postgres",
    "acme/Services Externes/DBAAS Postgres/JSON",
    "acme/Services Externes/DBAAS Oracle",
    "acme/Services Externes/DBAAS Oracle/JSON",
    "acme/Modèles",
    "acme/Modèles/Notifications",
    "acme/Modèles/XML",
    "acme/Images",
    "acme/Exports",
    "acme/Exports/CSV",
)
_RESOURCE_CATEGORY_BY_MIME = {
    "text/xml": "acme/Modèles/XML", "text/html": "acme/Modèles/Notifications", "text/plain": "acme/Modèles",
    "image/png": "acme/Images", "image/gif": "acme/Images", "application/octet-stream": "acme/Exports",
    "text/csv": "acme/Exports/CSV",
}
_CONFIGURATION_CATEGORIES = (
    ("acme", None),
    ("acme/External Services", "acme"),
    ("acme/External Services/Compute", "acme/External Services"),
    ("acme/projAsService", "acme"),
)
WORKFLOW_CATEGORY_PATHS = (
    "acme",
    CATALOG_CATEGORY,
    "acme/Infrastructure",
    "acme/Infrastructure/VM",
    "acme/Infrastructure/VM/Cycle de vie",
    "acme/Infrastructure/VM/Disques",
    "acme/Infrastructure/Réseau",
    "acme/Infrastructure/Réseau/DNS",
    "acme/Infrastructure/Réseau/IPAM",
    "acme/Infrastructure/Stockage",
    "acme/Intégrations",
    "acme/Intégrations/CMDB",
    "acme/Intégrations/CMDB/Synchronisation",
    "acme/Intégrations/CMDB/Synchronisation/Lots",
    "acme/Intégrations/CMDB/Synchronisation/Lots/Reprise",
    "acme/Intégrations/CMDB/Synchronisation/Lots/Reprise/Archives",
    "acme/Intégrations/Ticketing",
    "acme/Intégrations/Sauvegarde",
    "acme/Sécurité",
    "acme/Sécurité/Certificats",
    "acme/Sécurité/Comptes",
    "acme/Exploitation",
    "acme/Exploitation/Rapports",
    "acme/Exploitation/Maintenance",
    "acme/Exploitation/Purges",
    "acme/Bibliothèque",
    "acme/Bibliothèque/Outils",
    "acme/Bibliothèque/Tests",
)
GENERATED_MODULES = (
    "fr.acme.vc.vm", "fr.acme.vc.disk", "fr.acme.network.dns", "fr.acme.network.ipam", "fr.acme.cmdb",
    "fr.acme.backup", "fr.acme.security", "fr.acme.util", "fr.acme.util.string", "fr.acme.ticketing",
)

_STATIC_ACTIONS = (
    ("fr.acme.library.resources", "getJsonContent", ("categoryPath", "fileName"), "string", None,
     "var category = Server.getResourceElementCategoryWithPath(categoryPath);\n"
     "return category.resourceElements.filter(function (e) { return e.name == fileName; })[0]"
     ".getContentAsMimeAttachment().content;"),
    ("fr.acme.library.resources", "getResourceElement", ("categoryPath", "fileName"), "ResourceElement", None,
     "return Server.getResourceElementCategoryWithPath(categoryPath).resourceElements[0];"),
    ("fr.acme.xaas", "updateConfiguration", ("deploymentId", "configuration"), "Properties", None,
     "System.log('Update ' + deploymentId); return configuration;"),
    ("fr.acme.xaas", "runOperation", ("deploymentId", "operation"), "string", None,
     "System.log(operation + ' on ' + deploymentId); return 'done';"),
    ("fr.acme.network", "computeIpRange", ("cidr",), "Array/string", "python:3.10",
     "def handler(context, inputs):\n    return [inputs['cidr']]\n"),
    ("fr.acme.notification", "buildMail", ("template", "values"), "string", None,
     "return template.replace('{name}', values.get('name'));"),
)
STATIC_MODULES = tuple(dict.fromkeys(action[0] for action in _STATIC_ACTIONS))
_STATIC_RESOURCES = (
    ("acmeDBpg-postgresEntry_data.json", "acme/Services Externes/DBAAS Postgres/JSON", "application/json",
     "DBAAS Postgres"),
    ("acmeDBOra-oracleEntry_data.json", "acme/Services Externes/DBAAS Oracle/JSON", "application/json",
     "DBAAS Oracle"),
    ("notification-template.html", "acme/Services Externes", "text/html", None),
)
_NOTIFICATION_TEMPLATE = "<html><body><p>Bonjour {name}, votre demande est terminée.</p></body></html>"


def _id(name: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"vcfa-mock/vro/{name}"))


def category_id(path: str) -> str:
    # vRO category ids are 32 hexadecimal characters, unlike the UUIDs of the other objects.
    return ids.vro_hex_id("vro-category", path)


def resource_category_id(path: str) -> str:
    return ids.vro_hex_id("vro-resource-category", path)


def workflow_category_id(path: str) -> str:
    return ids.vro_hex_id("vro-workflow-category", path)


def module_category_id(module: str) -> str:
    return ids.vro_hex_id("vro-module-category", module)


WORKFLOW_ID = _id("workflow/mock-xaas")


def public(payload: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in payload.items() if not key.startswith("_")}


def _parent(path: str) -> Optional[str]:
    return path.rsplit("/", 1)[0] if "/" in path else None


def _category(identity: str, name: str, path: str, parent_id: Optional[str], kind: str) -> dict[str, Any]:
    return {"id": identity, "name": name, "path": path, "parent_id": parent_id, "type": kind}


def _category_payloads() -> list[dict[str, Any]]:
    result = [
        _category(category_id(path), path.rsplit("/", 1)[-1], path, category_id(parent) if parent else None,
                  CATEGORY_TYPE)
        for path, parent in _CONFIGURATION_CATEGORIES
    ]
    for paths, identity, kind in ((RESOURCE_CATEGORY_PATHS, resource_category_id, RESOURCE_CATEGORY_TYPE),
                                  (WORKFLOW_CATEGORY_PATHS, workflow_category_id, WORKFLOW_CATEGORY_TYPE)):
        for path in paths:
            parent = _parent(path)
            result.append(_category(identity(path), path.rsplit("/", 1)[-1], path,
                                    identity(parent) if parent else None, kind))
    result.extend(_category(module_category_id(module), module, module, None, MODULE_CATEGORY_TYPE)
                  for module in STATIC_MODULES + GENERATED_MODULES)
    return result


def _configuration_payloads() -> list[dict[str, Any]]:
    result = []
    for parent, name in (("acme/External Services/Compute", "example-compute"),
                         ("acme/projAsService", "example-projAsService")):
        result.append({
            "id": _id(f"{parent}/{name}"), "name": name, "description": f"Paramètres du service {name}",
            "category-id": category_id(parent), "version": "1.0", "status": 0,
            "attributes": [
                {"name": "endpoint", "type": "string",
                 "value": {"string": {"value": "https://host-1c27a068b9f148de.acme.fr"}}},
                {"name": "enabled", "type": "boolean", "value": {"boolean": {"value": True}}},
            ],
        })
    return result


def _json_action_payloads() -> list[dict[str, Any]]:
    """Values returned by ``getJsonContent`` (the OAP collector executes this action)."""
    return [
        {"id": _id(f"action/{service}"), "category": "fr.acme.library.resources", "name": "getJsonContent",
         "categoryPath": f"acme/Services Externes/{service}/JSON", "fileName": filename,
         "value": json.dumps({"synthetic": {"name": f"synthetic-{service.lower().replace(' ', '-')}"}})}
        for service, filename in (("DBAAS Postgres", "acmeDBpg-postgresEntry_data.json"),
                                  ("DBAAS Oracle", "acmeDBOra-oracleEntry_data.json"))
    ]


def _static_action(module: str, name: str, inputs: tuple[str, ...], output: str, runtime: Optional[str],
                   script: str) -> dict[str, Any]:
    identity = ids.vra_id("vro/action-definition", f"{module}/{name}")
    href = f"/vco/api/actions/{identity}/"
    action = {
        "id": identity, "name": name, "module": module, "fqn": f"{module}/{name}", "version": "1.0.0",
        "description": f"Action {name} du module {module}", "script": script, "bundleHasContent": False,
        "output-type": output, "href": href,
        "input-parameters": [
            {"name": item, "type": "Properties" if item in {"configuration", "values"} else "string",
             "description": item}
            for item in inputs
        ],
        "relations": {"link": [
            {"href": href, "rel": "alternate"}, {"href": f"{href}permissions/", "rel": "permissions"},
            {"href": f"{href}executions/", "rel": "executions"},
        ]},
    }
    if runtime:
        action.update(runtime=runtime, runtimeTimeout=60, runtimeMemoryLimit=67108864)
    return action


def _static_resource(name: str, category: str, mime: str, service: Optional[str]) -> dict[str, Any]:
    identity = ids.vra_id("vro/resource", name)
    href = f"/vco/api/resources/{identity}/"
    resource = {
        "id": identity, "name": name, "description": f"Ressource {name}", "version": "1.0.0",
        "mime-type": mime, "category-id": resource_category_id(category), "href": href, "status": 1,
        "relations": {"link": [{"href": f"{href}permissions/", "rel": "permissions"}]},
    }
    if service:
        resource["_service"] = service
    else:
        resource["_content"] = _NOTIFICATION_TEMPLATE
    return resource


def _content_rng(identity: str) -> random.Random:
    return random.Random(f"vcfa-mock/vro/content/{identity}")


def _unique(name: str, taken: set[str]) -> str:
    candidate, index = name, 2
    while candidate in taken:
        candidate, index = f"{name} {index}" if " " in name else f"{name}{index}", index + 1
    taken.add(candidate)
    return candidate


def generated_actions() -> list[tuple[str, str, str]]:
    """``(id, module, name)`` of the seeded generated actions."""
    taken = {f"{module}/{name}" for module, name, *_ in _STATIC_ACTIONS}
    result = []
    for index in range(GENERATED_ACTIONS):
        identity = ids.vra_id("vro-action", f"generated/{index}")
        module = GENERATED_MODULES[index % len(GENERATED_MODULES)]
        name = generator.action_name(random.Random(f"vcfa-mock/vro/action-name/{identity}"))
        name = _unique(f"{module}/{name}", taken).split("/", 1)[1]
        result.append((identity, module, name))
    return result


def library_workflows() -> list[tuple[str, str, str, str]]:
    """``(id, name, level, category path)`` of the seeded library workflows, in rank order."""
    paths = [path for path in WORKFLOW_CATEGORY_PATHS if path not in (ROOT, CATALOG_CATEGORY)]
    taken: set[str] = set()
    result = []
    for index in range(LIBRARY_PER_LEVEL * len(generator.LEVELS)):
        identity = ids.vra_id("vro-workflow", f"library/{index}")
        rng = random.Random(f"vcfa-mock/vro/workflow-name/{identity}")
        name = _unique(ids.label(generator.workflow_name(rng)), taken)
        result.append((identity, name, generator.LEVELS[index % len(generator.LEVELS)], rng.choice(paths)))
    return result


def _seed_context(workflows: list[tuple[str, str]]) -> generator.Context:
    actions = [(module, name) for module, name, *_ in _STATIC_ACTIONS]
    actions += [(module, name) for _, module, name in generated_actions()]
    configurations = [
        (item["id"], item["name"], attribute["name"], attribute["type"])
        for item in _configuration_payloads() for attribute in item["attributes"]
    ]
    return generator.Context(workflows=list(workflows), actions=actions, configurations=configurations)


def _workflow_payload(identity: str, name: str, level: str, category: str, rank: int, catalog: bool,
                      workflows: list[tuple[str, str]]) -> dict[str, Any]:
    workflow = generator.new_workflow(_content_rng(identity), identity, _seed_context(workflows), name=name,
                                      level=level, catalog=catalog)
    workflow.update({"_rank": rank, "_generated": True, "_catalog": catalog,
                     "_category-id": workflow_category_id(category)})
    return workflow


def _generated_action_payload(identity: str, module: str, name: str) -> dict[str, Any]:
    action = generator.new_action(_content_rng(identity), identity, module, name)
    action["_generated"] = True
    return action


def _generated_resource_payload(index: int) -> dict[str, Any]:
    identity = ids.vra_id("vro-resource", f"generated/{index}")
    resource = generator.new_resource(_content_rng(identity), identity, "")
    resource["category-id"] = resource_category_id(_RESOURCE_CATEGORY_BY_MIME[resource["mime-type"]])
    stem, extension = resource["name"].rsplit(".", 1)
    resource["name"] = f"{stem}-{index:02d}.{extension}"
    resource["_generated"] = True
    return resource


def resource_category_for(mime: str) -> str:
    return resource_category_id(_RESOURCE_CATEGORY_BY_MIME.get(mime, "acme/Modèles"))


SeedEntry = tuple[str, str, Callable[[], dict[str, Any]]]


def _seed_plan(profile: str) -> list[SeedEntry]:
    """``(id, kind, builder)`` of every seeded object; builders are only called for missing rows."""
    plan: list[SeedEntry] = []

    def constant(payload: dict[str, Any]) -> Callable[[], dict[str, Any]]:
        return lambda: payload

    plan += [(item["id"], "category", constant(item)) for item in _category_payloads()]
    plan += [(item["id"], "configuration", constant(item)) for item in _configuration_payloads()]
    plan += [(item["id"], "action", constant({key: value for key, value in item.items() if key != "id"}))
             for item in _json_action_payloads()]
    plan += [(item["id"], "action-definition", constant(item))
             for item in (_static_action(*definition) for definition in _STATIC_ACTIONS)]
    plan += [(identity, "action-definition", partial(_generated_action_payload, identity, module, name))
             for identity, module, name in generated_actions()]
    plan += [(item["id"], "resource", constant(item))
             for item in (_static_resource(*definition) for definition in _STATIC_RESOURCES)]
    plan += [(ids.vra_id("vro-resource", f"generated/{index}"), "resource",
              partial(_generated_resource_payload, index)) for index in range(GENERATED_RESOURCES)]
    library = library_workflows()
    for rank, (identity, name, level, category) in enumerate(library):
        earlier = [(item[0], item[1]) for item in library[:rank]]
        plan.append((identity, "workflow",
                     partial(_workflow_payload, identity, name, level, category, rank, False, earlier)))
    references = [(item[0], item[1]) for item in library]
    catalog = [(WORKFLOW_ID, ids.label("Workflow XaaS"), "complexe")]
    if profile == "full":
        catalog += [
            (design.workflow_id, design.name,
             generator.random_level(random.Random(f"vcfa-mock/vro/level/{design.workflow_id}")))
            for design in FIXTURE_DESIGNS if design.workflow_id
        ]
    for offset, (identity, name, level) in enumerate(catalog):
        plan.append((identity, "workflow", partial(_workflow_payload, identity, name, level, CATALOG_CATEGORY,
                                                   CATALOG_RANK + offset, True, references)))
    return plan


def initialize_vro_objects(session: Session, profile: str) -> None:
    existing = set(session.scalars(select(VroObjectDB.id)))
    pending = [entry for entry in _seed_plan(profile) if entry[0] not in existing]
    if not pending:
        return
    logger.info("vRO seed: %d objects to create", len(pending))
    rows: list[dict[str, Any]] = []
    for index, (identity, kind, build) in enumerate(pending, 1):
        rows.append({"id": identity, "kind": kind, "payload": build()})
        if len(rows) >= 100 or index == len(pending):
            session.execute(insert(VroObjectDB).values(rows).on_conflict_do_nothing(index_elements=[VroObjectDB.id]))
            logger.info("vRO seed: %d/%d objects created (last: %s %s)", index, len(pending), kind, identity)
            rows = []

# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------

SUMMARY_KEYS = ("id", "display-name", "version", "description", "_category-id", "_catalog", "_generated", "_rank")
_RELATION_TYPES = {
    "resource": RESOURCE_TYPE, "configuration": CONFIGURATION_TYPE, "workflow": "Workflow", "action": "ScriptModule",
}


def _summary_select():
    return select(*(VroObjectDB.payload[key] for key in SUMMARY_KEYS))


def _summaries(rows: Iterable[Any]) -> list[dict[str, Any]]:
    return [dict(zip(SUMMARY_KEYS, row)) for row in rows]


def workflows_page(start: int, limit: int) -> tuple[int, list[dict[str, Any]]]:
    """Workflow summaries (no ``workflow-item``), ordered by id."""
    with SessionLocal() as session:
        condition = VroObjectDB.kind == "workflow"
        total = session.execute(select(func.count()).select_from(VroObjectDB).where(condition)).scalar_one()
        rows = session.execute(_summary_select().where(condition).order_by(VroObjectDB.id).offset(start).limit(limit))
        return total, _summaries(rows)


def workflow_summaries() -> list[dict[str, Any]]:
    with SessionLocal() as session:
        rows = session.execute(_summary_select().where(VroObjectDB.kind == "workflow").order_by(VroObjectDB.id))
        return _summaries(rows)


def list_objects(kind: str) -> list[dict[str, Any]]:
    with SessionLocal() as session:
        rows = session.execute(
            select(VroObjectDB.payload).where(VroObjectDB.kind == kind).order_by(VroObjectDB.id)
        )
        return list(rows.scalars())


def get_object(kind: str, object_id: str) -> dict[str, Any] | None:
    with SessionLocal() as session:
        return session.execute(
            select(VroObjectDB.payload).where(
                VroObjectDB.kind == kind, VroObjectDB.id == object_id
            )
        ).scalar_one_or_none()


def relation(obj: dict[str, Any], rel: str, kind: str) -> dict[str, Any]:
    attributes = {
        "id": obj["id"],
        "name": obj.get("name") or obj.get("display-name"),
        "type": obj.get("type", CATEGORY_TYPE) if kind == "category" else _RELATION_TYPES.get(kind, CONFIGURATION_TYPE),
        "description": obj.get("description") or "",
    }
    return {
        "rel": rel,
        "attributes": [{"name": key, "value": value} for key, value in attributes.items()],
    }


def member_links(category: dict[str, Any]) -> list[dict[str, Any]]:
    """Links to the objects stored in ``category`` (workflows, actions, resources or configurations)."""
    kind = category["type"]
    with SessionLocal() as session:
        if kind == WORKFLOW_CATEGORY_TYPE:
            rows = session.execute(_summary_select().where(
                VroObjectDB.kind == "workflow", VroObjectDB.payload["_category-id"].astext == category["id"],
            ).order_by(VroObjectDB.id))
            return [{**relation(item, "down", "workflow"), "href": f"/vco/api/workflows/{item['id']}/"}
                    for item in _summaries(rows)]
        if kind == MODULE_CATEGORY_TYPE:
            member, relation_kind = "action-definition", "action"
            condition = VroObjectDB.payload["module"].astext == category["name"]
        elif kind == RESOURCE_CATEGORY_TYPE:
            member, relation_kind = "resource", "resource"
            condition = VroObjectDB.payload["category-id"].astext == category["id"]
        else:
            member, relation_kind = "configuration", "configuration"
            condition = VroObjectDB.payload["category-id"].astext == category["id"]
        items = session.scalars(
            select(VroObjectDB.payload).where(VroObjectDB.kind == member, condition).order_by(VroObjectDB.id)
        )
        return [
            {**relation(item, "down", relation_kind),
             "href": item.get("href") or f"/vco/api/configurations/{item['id']}/"}
            for item in items
        ]


def resource_bytes(resource: dict[str, Any], json_values: dict[str, str]) -> bytes:
    if resource.get("_service"):
        return json_values.get(resource["name"], "{}").encode("utf-8")
    return generator.resource_body(resource)


def context(session: Session, below_rank: Optional[int] = None) -> generator.Context:
    """Objects a workflow may reference; ``below_rank`` keeps nested workflow references acyclic."""
    rank = VroObjectDB.payload["_rank"]
    workflows = [
        (identity, name) for identity, name, value in session.execute(
            select(VroObjectDB.id, VroObjectDB.payload["display-name"].astext, rank)
            .where(VroObjectDB.kind == "workflow").order_by(VroObjectDB.id)
        )
        if below_rank is None or (isinstance(value, int) and value < below_rank)
    ]
    actions = list(session.execute(
        select(VroObjectDB.payload["module"].astext, VroObjectDB.payload["name"].astext)
        .where(VroObjectDB.kind == "action-definition").order_by(VroObjectDB.id)
    ).tuples())
    configurations = [
        (item["id"], item["name"], attribute["name"], attribute["type"])
        for item in session.scalars(select(VroObjectDB.payload).where(VroObjectDB.kind == "configuration")
                                    .order_by(VroObjectDB.id))
        for attribute in item.get("attributes", [])
    ]
    return generator.Context(workflows=workflows, actions=actions, configurations=configurations)
