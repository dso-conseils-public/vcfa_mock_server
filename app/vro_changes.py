"""Random changes of the vRO objects, so that OAP sees them evolve.

A change modifies, creates or deletes a workflow, an action, a resource or a workflow category and
is recorded in a journal of ``change`` rows (``GET /mock/admin/vro/changes``). Catalog workflows are
modified but never deleted, renamed or moved: vRA catalog items reference them. Deleted objects
become ``deleted`` rows so that the seed does not recreate them.
"""

from __future__ import annotations

import logging
import random
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from uuid import uuid4

from sqlalchemy import Text, delete, func, select, text
from sqlalchemy.orm import Session

from . import ids, vro
from . import vro_generator as generator
from .admin_db_models import VroObjectDB
from .database import SessionLocal

logger = logging.getLogger("uvicorn.error")

KINDS = ("workflow", "action", "resource", "category")
KIND_WEIGHTS = (55, 20, 15, 10)
JOURNAL_SIZE = 500
MIN_LIBRARY = 8
_PAYLOAD = VroObjectDB.payload


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _choose(rng: random.Random, weighted: tuple[tuple[str, int], ...]) -> str:
    names, weights = zip(*weighted)
    return rng.choices(names, weights)[0]


def _ids(session: Session, kind: str, *conditions: Any) -> list[str]:
    return list(session.scalars(select(VroObjectDB.id).where(VroObjectDB.kind == kind, *conditions)
                                .order_by(VroObjectDB.id)))


def _pick(session: Session, rng: random.Random, kind: str, *conditions: Any) -> Optional[VroObjectDB]:
    identities = _ids(session, kind, *conditions)
    return session.get(VroObjectDB, rng.choice(identities)) if identities else None


def _sample(rng: random.Random, items: list[str], count: int) -> list[str]:
    return rng.sample(items, min(count, len(items)))


def _referenced(session: Session, identity: str, *patterns: str) -> bool:
    """True when a workflow other than ``identity`` contains one of ``patterns`` in its JSON."""
    source = _PAYLOAD.cast(Text)
    for pattern in patterns:
        count = session.scalar(select(func.count()).select_from(VroObjectDB).where(
            VroObjectDB.kind == "workflow", VroObjectDB.id != identity, source.contains(pattern)))
        if count:
            return True
    return False


def _entry(kind: str, identity: str, name: str, operation: str, detail: str,
           before: Optional[dict[str, Any]], after: Optional[dict[str, Any]],
           metrics: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None,
           info: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    return {
        "objectKind": kind, "objectId": identity, "objectName": name, "operation": operation,
        "mutation": (info or {}).get("operation"), "detail": detail,
        "structural": (info or {}).get("structural", operation != "modification"),
        "versionBefore": (before or {}).get("version"), "versionAfter": (after or {}).get("version"),
        "metricsBefore": metrics(before) if metrics and before else None,
        "metricsAfter": metrics(after) if metrics and after else None,
    }


def _tombstone(row: VroObjectDB) -> None:
    row.kind = vro.DELETED


# ---------------------------------------------------------------------------
# Workflows
# ---------------------------------------------------------------------------

def _workflow_categories(session: Session) -> list[dict[str, Any]]:
    """Workflow categories that may receive or lose non-catalog workflows."""
    return [
        item for item in session.scalars(select(VroObjectDB.payload).where(
            VroObjectDB.kind == "category", _PAYLOAD["type"].astext == vro.WORKFLOW_CATEGORY_TYPE,
        ).order_by(VroObjectDB.id))
        if item["path"] != vro.CATALOG_CATEGORY and not item["path"].startswith(vro.CATALOG_CATEGORY + "/")
    ]


def _library_condition() -> tuple[Any, ...]:
    return (_PAYLOAD["_generated"].as_boolean().is_(True), _PAYLOAD["_catalog"].as_boolean().is_(False))


def _modify_workflow(session: Session, rng: random.Random) -> Optional[dict[str, Any]]:
    row = _pick(session, rng, "workflow", _PAYLOAD.has_key("_rank"))
    if row is None:
        return None
    before = row.payload
    ctx = vro.context(session, below_rank=before["_rank"])
    after, info = generator.mutate_workflow(rng, before, ctx)
    row.payload = after
    return _entry("workflow", row.id, after["display-name"], "modification", info["detail"], before, after,
                  generator.workflow_metrics, info)


def _create_workflow(session: Session, rng: random.Random, now: datetime) -> Optional[dict[str, Any]]:
    categories = _workflow_categories(session)
    if not categories:
        return None
    identity = ids.new_id()
    rank = int(now.timestamp() * 1_000_000)
    workflow = generator.new_workflow(rng, identity, vro.context(session, below_rank=rank))
    workflow.update({"_rank": rank, "_generated": True, "_catalog": False,
                     "_category-id": rng.choice(categories)["id"]})
    session.add(VroObjectDB(id=identity, kind="workflow", payload=workflow))
    metrics = generator.workflow_metrics(workflow)
    return _entry("workflow", identity, workflow["display-name"], "creation",
                  f"nouveau workflow de niveau {metrics['level']} ({metrics['steps']} étape(s))", None, workflow,
                  generator.workflow_metrics)


def _delete_workflow(session: Session, rng: random.Random) -> Optional[dict[str, Any]]:
    candidates = _ids(session, "workflow", *_library_condition())
    if len(candidates) <= MIN_LIBRARY:
        return None
    for identity in _sample(rng, candidates, 5):
        if _referenced(session, identity, identity):
            continue
        row = session.get(VroObjectDB, identity)
        _tombstone(row)
        return _entry("workflow", identity, row.payload["display-name"], "suppression",
                      "workflow supprimé (non référencé)", row.payload, None, generator.workflow_metrics)
    return None


def _workflow_change(session: Session, rng: random.Random, now: datetime) -> Optional[dict[str, Any]]:
    operation = _choose(rng, (("modification", 80), ("creation", 12), ("suppression", 8)))
    change = None
    if operation == "creation":
        change = _create_workflow(session, rng, now)
    elif operation == "suppression":
        change = _delete_workflow(session, rng)
    return change or _modify_workflow(session, rng)


# ---------------------------------------------------------------------------
# Actions and resources
# ---------------------------------------------------------------------------

def _action_change(session: Session, rng: random.Random, now: datetime) -> Optional[dict[str, Any]]:
    operation = _choose(rng, (("modification", 75), ("creation", 15), ("suppression", 10)))
    generated = _PAYLOAD["_generated"].as_boolean().is_(True)
    if operation == "creation":
        module = rng.choice(vro.GENERATED_MODULES)
        taken = set(session.scalars(select(_PAYLOAD["name"].astext).where(
            VroObjectDB.kind == "action-definition", _PAYLOAD["module"].astext == module)))
        name = generator.action_name(rng)
        while name in taken:
            name = generator.action_name(rng) + str(rng.randint(2, 99))
        identity = ids.new_id()
        action = generator.new_action(rng, identity, module, name)
        action["_generated"] = True
        session.add(VroObjectDB(id=identity, kind="action-definition", payload=action))
        return _entry("action", identity, action["fqn"], "creation", "nouvelle action", None, action,
                      generator.action_metrics)
    if operation == "suppression":
        for identity in _sample(rng, _ids(session, "action-definition", generated), 5):
            row = session.get(VroObjectDB, identity)
            module, name = row.payload["module"], row.payload["name"]
            if _referenced(session, identity, f"{module}/{name}", f'{module}\\").{name}('):
                continue
            _tombstone(row)
            return _entry("action", identity, row.payload["fqn"], "suppression", "action supprimée (non référencée)",
                          row.payload, None, generator.action_metrics)
    row = _pick(session, rng, "action-definition", generated)
    if row is None:
        return None
    before = row.payload
    after, info = generator.mutate_action(rng, before)
    row.payload = after
    return _entry("action", row.id, after["fqn"], "modification", info["detail"], before, after,
                  generator.action_metrics, info)


def _resource_change(session: Session, rng: random.Random, now: datetime) -> Optional[dict[str, Any]]:
    operation = _choose(rng, (("modification", 70), ("creation", 18), ("suppression", 12)))
    generated = _PAYLOAD["_generated"].as_boolean().is_(True)
    if operation == "creation":
        identity = ids.new_id()
        resource = generator.new_resource(rng, identity, "")
        resource["category-id"] = vro.resource_category_for(resource["mime-type"])
        taken = set(session.scalars(select(_PAYLOAD["name"].astext).where(VroObjectDB.kind == "resource")))
        while resource["name"] in taken:
            resource["name"] = generator.resource_name(rng, resource["mime-type"])
        resource["_generated"] = True
        session.add(VroObjectDB(id=identity, kind="resource", payload=resource))
        return _entry("resource", identity, resource["name"], "creation", f"nouvelle ressource {resource['mime-type']}",
                      None, resource, generator.resource_metrics)
    row = _pick(session, rng, "resource", generated)
    if row is None:
        return None
    if operation == "suppression" and len(_ids(session, "resource", generated)) > 4:
        _tombstone(row)
        return _entry("resource", row.id, row.payload["name"], "suppression", "ressource supprimée", row.payload,
                      None, generator.resource_metrics)
    before = row.payload
    after, info = generator.mutate_resource(rng, before)
    row.payload = after
    return _entry("resource", row.id, after["name"], "modification", info["detail"], before, after,
                  generator.resource_metrics, info)

# ---------------------------------------------------------------------------
# Workflow categories
# ---------------------------------------------------------------------------

def _depth(path: str) -> int:
    return path.count("/") + 1


def _child_name(rng: random.Random, categories: list[dict[str, Any]], parent_id: Optional[str]) -> str:
    taken = {item["name"] for item in categories if item["parent_id"] == parent_id}
    name = generator.category_name(rng)
    while name in taken:
        name = f"{generator.category_name(rng)} {rng.randint(2, 99)}"
    return name


def _category_change(session: Session, rng: random.Random, now: datetime) -> Optional[dict[str, Any]]:
    categories = _workflow_categories(session)
    editable = [item for item in categories if item["path"] != vro.ROOT]
    operation = _choose(rng, (("creation", 35), ("renommage", 30), ("deplacement", 25), ("suppression", 10)))
    if operation == "suppression":
        for item in [item for item in editable if item.get("_generated")]:
            children = [other for other in categories if other["parent_id"] == item["id"]]
            members = _ids(session, "workflow", _PAYLOAD["_category-id"].astext == item["id"])
            if not children and not members:
                _tombstone(session.get(VroObjectDB, item["id"]))
                return _entry("category", item["id"], item["path"], "suppression", "catégorie vide supprimée",
                              None, None)
        operation = "creation"
    if operation == "renommage" and editable:
        item = rng.choice(editable)
        old_path = item["path"]
        name = _child_name(rng, categories, item["parent_id"])
        new_path = f"{old_path.rsplit('/', 1)[0]}/{name}"
        for other in categories:
            if other["id"] == item["id"] or other["path"].startswith(old_path + "/"):
                row = session.get(VroObjectDB, other["id"])
                row.payload = {**row.payload, "path": new_path + row.payload["path"][len(old_path):]}
                if other["id"] == item["id"]:
                    row.payload = {**row.payload, "name": name}
        return _entry("category", item["id"], new_path, "renommage", f"{old_path} -> {new_path}", None, None)
    if operation == "deplacement" and len(categories) > 1:
        row = _pick(session, rng, "workflow", *_library_condition())
        if row is not None:
            by_id = {item["id"]: item for item in categories}
            current = row.payload.get("_category-id")
            target = rng.choice([item for item in categories if item["id"] != current])
            row.payload = {**row.payload, "_category-id": target["id"]}
            source = by_id.get(current, {}).get("path", "?")
            return _entry("workflow", row.id, row.payload["display-name"], "deplacement",
                          f"{source} -> {target['path']}", None, None)
    parents = [item for item in categories if _depth(item["path"]) < vro.MAX_CATEGORY_DEPTH]
    if not parents:
        return None
    parent = rng.choice(parents)
    name = _child_name(rng, categories, parent["id"])
    identity = uuid4().hex
    path = f"{parent['path']}/{name}"
    payload = {"id": identity, "name": name, "path": path, "parent_id": parent["id"],
               "type": vro.WORKFLOW_CATEGORY_TYPE, "_generated": True}
    session.add(VroObjectDB(id=identity, kind="category", payload=payload))
    return _entry("category", identity, path, "creation", f"nouvelle catégorie sous {parent['path']}", None, None)


# ---------------------------------------------------------------------------
# Journal and entry points
# ---------------------------------------------------------------------------

_HANDLERS: dict[str, Callable[[Session, random.Random, datetime], Optional[dict[str, Any]]]] = {
    "workflow": _workflow_change,
    "action": _action_change,
    "resource": _resource_change,
    "category": _category_change,
}
_SEQUENCE = _PAYLOAD["sequence"].as_integer()


def _record(session: Session, change: dict[str, Any], now: datetime) -> dict[str, Any]:
    session.flush()
    sequence = (session.scalar(select(func.max(_SEQUENCE)).where(VroObjectDB.kind == "change")) or 0) + 1
    entry = {"id": str(uuid4()), "at": now.isoformat(), "sequence": sequence, **change}
    session.add(VroObjectDB(id=entry["id"], kind="change", payload=entry))
    session.flush()
    return entry


def apply_in_session(session: Session, count: int, kind: Optional[str] = None,
                     rng: Optional[random.Random] = None, now: Optional[datetime] = None) -> list[dict[str, Any]]:
    rng = rng or random.Random()
    now = now or _now()
    changes = []
    for index in range(1, count + 1):
        chosen = kind or rng.choices(KINDS, KIND_WEIGHTS)[0]
        change = _HANDLERS[chosen](session, rng, now)
        if change is None:
            logger.info("vRO change %d/%d: no %s to change", index, count, chosen)
            continue
        entry = _record(session, change, now)
        changes.append(entry)
        logger.info("vRO change %d/%d: %s %s « %s » - %s", index, count, entry["operation"], entry["objectKind"],
                    entry["objectName"], entry["detail"])
    if changes:
        last = changes[-1]["sequence"]
        session.execute(delete(VroObjectDB).where(VroObjectDB.kind == "change", _SEQUENCE <= last - JOURNAL_SIZE)
                        .execution_options(synchronize_session=False))
    return changes


def apply_changes(count: int, kind: Optional[str] = None, rng: Optional[random.Random] = None,
                  now: Optional[datetime] = None) -> list[dict[str, Any]]:
    """Applies ``count`` changes in one transaction, serialized with the simulation tick."""
    with SessionLocal.begin() as session:
        session.execute(text("SELECT pg_advisory_xact_lock(hashtext(current_database()), hashtext(current_schema()))"))
        return apply_in_session(session, count, kind, rng, now)


def list_changes(limit: int = 50) -> list[dict[str, Any]]:
    with SessionLocal() as session:
        return list(session.scalars(select(VroObjectDB.payload).where(VroObjectDB.kind == "change")
                                    .order_by(_SEQUENCE.desc()).limit(limit)))


def workflow_report() -> dict[str, Any]:
    """Complexity of every workflow, to compare with what OAP collected."""
    categories = {item["id"]: item["path"] for item in vro.list_objects("category")}
    workflows = []
    for item in vro.list_objects("workflow"):
        workflows.append({
            "id": item["id"], "name": item["display-name"], "version": item.get("version"),
            "category": categories.get(item.get("_category-id")), "catalog": bool(item.get("_catalog")),
            **generator.workflow_metrics(item),
        })
    levels: dict[str, int] = {level: 0 for level in generator.LEVELS}
    for item in workflows:
        levels[item["level"]] += 1
    return {"total": len(workflows), "levels": levels, "workflows": workflows}
