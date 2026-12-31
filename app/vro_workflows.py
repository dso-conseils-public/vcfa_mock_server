"""Workflows synthétiques et exécutions vRO utilisées par OAP-MANDATE.

Les exécutions sont servies sur les URL du swagger vRO : ``/workflows/{workflowId}/executions`` porte le GET
(liste) et le POST (démarrage), ``.../{executionId}`` le détail et la suppression, ``.../state`` l'état et
l'annulation, ``.../logs`` et ``.../syslogs`` les journaux. Les exécutions du profil de fixtures
(``System/WorkflowToken``) sont lisibles sur les mêmes URL.
"""

from __future__ import annotations

import random
import re
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi import Body, HTTPException, Query, Request
from fastapi.responses import Response

from . import vro, vro_runs
from .vro_api import BASE_PATH, VroApi

_NAMESPACE = uuid.UUID("635a073a-a941-496e-8b05-4d7f2971f425")
CATEGORY_ID = uuid.uuid5(_NAMESPACE, "category").hex
CATEGORY = {"id": CATEGORY_ID, "name": "Simulateur", "path": "Simulateur",
            "type": "WorkflowCategory", "parent_id": None}
_CONDITION = re.compile(r"^\s*([^~=!]+?)\s*(!=|~|=)\s*(.*?)\s*$")
_MAX = 2147483647

# Liens du profil de fixtures (attributs d'un WorkflowToken) ; fournis par main.py.
TokenSource = Callable[[], List[Dict[str, Any]]]
# (horodatage, sévérité, message court, message long)
Event = Tuple[float, str, str, Optional[str]]


def _definition(name: str, inputs: list[dict], outputs: list[dict]) -> dict:
    identity = str(uuid.uuid5(_NAMESPACE, name))
    return {
        "id": identity, "name": name, "display-name": name, "version": "1.0.0",
        "description": "Workflow synthétique pour les tests d'intégration.",
        "_category-id": CATEGORY_ID, "input": {"param": inputs}, "output": {"param": outputs},
        "presentation": {}, "workflow-item": [],
    }


def _param(name: str, kind: str) -> dict:
    return {"name": name, "type": kind, "description": ""}


_SPECS = [
    ("sim-entrees-cascade", [_param("perimetre", "string"), _param("vm", "string")],
     [_param("resultat", "Properties")]),
    ("sim-entree-objet-inventaire", [_param("vm", "VC:VirtualMachine")],
     [_param("vm", "VC:VirtualMachine")]),
    ("sim-succes-rapide", [_param("message", "string")], [_param("resultat", "string")]),
    ("sim-echec-script", [], []),
    ("sim-annulable", [], []),
]
DEFINITIONS = {item["id"]: item for item in (_definition(*spec) for spec in _SPECS)}


def simulated() -> List[dict]:
    return list(DEFINITIONS.values()) if vro_runs.ENABLED else []


def get_workflow(workflow_id: str) -> Optional[dict]:
    if vro_runs.ENABLED and workflow_id in DEFINITIONS:
        return DEFINITIONS[workflow_id]
    return vro.get_object("workflow", workflow_id)


def detail(workflow: dict) -> dict:
    return {
        "id": workflow["id"], "name": workflow["display-name"], "display-name": workflow["display-name"],
        "version": workflow["version"], "description": workflow["description"],
        "category-id": workflow.get("_category-id"), "href": f"{BASE_PATH}/workflows/{workflow['id']}/",
        "inputParameters": (workflow.get("input") or {}).get("param") or [],
        "outputParameters": (workflow.get("output") or {}).get("param") or [],
    }


def _href(workflow_id: str, execution_id: Optional[str] = None) -> str:
    base = f"{BASE_PATH}/workflows/{workflow_id}/executions/"
    return base if execution_id is None else f"{base}{execution_id}/"


def _epoch(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


@dataclass
class WorkflowRun:
    id: str
    workflow: dict
    started: float
    duration: float
    inputs: List[dict]
    outputs: List[dict]
    failure: Optional[str] = None
    canceled: Optional[float] = None

    @property
    def workflow_id(self) -> str:
        return self.workflow["id"]

    def state(self, now: float) -> str:
        if self.canceled is not None:
            return "canceled"
        if now < self.started + self.duration:
            return "running"
        return "failed" if self.failure else "completed"

    def attributes(self, now: float) -> Dict[str, Any]:
        """Attributs d'un ``System/WorkflowToken`` ; l'exécution complète et sa liste en dérivent."""
        state = self.state(now)
        running = state == "running"
        return {
            "id": self.id, "name": self.workflow["display-name"], "state": state, "businessState": None,
            "workflowId": self.workflow_id, "startedBy": vro_runs.USER, "startDate": vro_runs._iso(self.started),
            "endDate": None if running else vro_runs._iso(self.canceled or self.started + self.duration),
            "contentException": self.failure if state == "failed" else None,
            "currentItemDisplayName": "Script" if running else None,
        }

    def parameters(self, now: float) -> Tuple[List[dict], List[dict]]:
        return self.inputs, self.outputs if self.state(now) == "completed" else []

    def events(self, now: float) -> List[Event]:
        name = self.workflow["display-name"]
        events: List[Event] = [(self.started, "info", f"Début de {name}", None)]
        events += [(self.started, "debug", f"Entrée {item.get('name')} ({item.get('type')})", None)
                   for item in self.inputs]
        state = self.state(now)
        end = self.canceled or self.started + self.duration
        if state == "completed":
            events.append((end, "info", f"Fin de {name}", None))
        elif state == "failed":
            events.append((end, "error", self.failure or "Échec", f"{name}#item0"))
        elif state == "canceled":
            events.append((end, "warning", "Exécution annulée", None))
        return events

    def cancel(self, now: float) -> None:
        with _LOCK:
            if self.state(now) == "running":
                self.canceled = now


@dataclass(frozen=True)
class _Fixture:
    """Exécution du profil de fixtures (attributs d'un WorkflowToken) : lecture seule."""

    values: Dict[str, Any]

    @property
    def id(self) -> str:
        return self.values["id"]

    @property
    def workflow_id(self) -> str:
        return self.values["workflowId"]

    def state(self, now: float) -> str:
        return self.values["state"]

    def attributes(self, now: float) -> Dict[str, Any]:
        return self.values

    def parameters(self, now: float) -> Tuple[List[dict], List[dict]]:
        return [], []

    def events(self, now: float) -> List[Event]:
        values = self.values
        events: List[Event] = [(_epoch(values["startDate"]), "info", f"Début de {values['name']}", None)]
        if values.get("endDate"):
            failed = values["state"] == "failed"
            message = (values.get("contentException") if failed else None) or f"Exécution {values['state']}"
            events.append((_epoch(values["endDate"]), "error" if failed else "info", message, None))
        return events

    def cancel(self, now: float) -> None:
        return None


Execution = Any  # WorkflowRun ou _Fixture : même interface

_RUNS: "OrderedDict[str, WorkflowRun]" = OrderedDict()
# Le profil de fixtures est immuable : une exécution supprimée y est seulement masquée.
_DELETED: set = set()
_LOCK = threading.Lock()


def _fixtures(source: TokenSource) -> List[_Fixture]:
    with _LOCK:
        removed = set(_DELETED)
    items = (_Fixture({item["name"]: item["value"] for item in link["attributes"]}) for link in source())
    return [item for item in items if item.id not in removed]


def _runs(workflow_id: Optional[str], fixtures: TokenSource) -> List[Execution]:
    """Exécutions simulées (récentes d'abord), puis exécutions du profil de fixtures."""
    with _LOCK:
        simulated_runs = [run for run in reversed(_RUNS.values()) if workflow_id in (None, run.workflow_id)]
    return simulated_runs + [item for item in _fixtures(fixtures) if workflow_id in (None, item.workflow_id)]


def _find(workflow_id: str, execution_id: str, fixtures: TokenSource) -> Execution:
    with _LOCK:
        run = _RUNS.get(execution_id)
    if run is not None and run.workflow_id == workflow_id:
        return run
    for item in _fixtures(fixtures):
        if item.id == execution_id and item.workflow_id == workflow_id:
            return item
    raise HTTPException(status_code=404, detail="Workflow execution not found")


_FIELDS = (
    ("startDate", "start-date"), ("endDate", "end-date"), ("businessState", "business-state"),
    ("startedBy", "started-by"), ("contentException", "content-exception"),
    ("currentItemDisplayName", "current-item-display-name"),
)


def _execution(run: Execution, now: float) -> Dict[str, Any]:
    """``WsWorkflowExecution``."""
    values = run.attributes(now)
    inputs, outputs = run.parameters(now)
    body = {"id": run.id, "name": values["name"], "state": values["state"],
            "href": _href(run.workflow_id, run.id), "inputParameters": inputs, "outputParameters": outputs}
    body.update({field: values[key] for key, field in _FIELDS if values.get(key) is not None})
    return body


def _link(run: Execution, now: float) -> Dict[str, Any]:
    return {"href": _href(run.workflow_id, run.id), "rel": "down",
            "attributes": [{"name": name, "value": value} for name, value in run.attributes(now).items()]}


def _texts(values: Optional[List[str]]) -> List[str]:
    return [value.strip() for value in values or [] if value.strip()]


def _compare(actual: Any, operator: str, expected: str) -> bool:
    text = "" if actual is None else str(actual)
    if operator == "=":
        return text == expected
    if operator == "!=":
        return text != expected
    return expected.lower() in text.lower()


def _select(rows: list, get: Callable[[Any, str], Any], conditions: List[str], orders: List[str]) -> list:
    """Paramètres ``conditions`` (``nom=valeur``, ``nom!=valeur``, ``nom~texte``) et ``sortOrders`` (``-nom``)."""
    for text in conditions:
        match = _CONDITION.match(text)
        if not match:
            raise HTTPException(status_code=400, detail=f"Condition invalide : {text}")
        name, operator, expected = match.groups()
        rows = [row for row in rows if _compare(get(row, name), operator, expected)]
    for order in reversed(orders):
        name = order.lstrip("+- ")
        rows = sorted(rows, key=lambda row: str(get(row, name) or ""), reverse=order.startswith("-"))
    return rows


def _start(workflow: dict, body: dict) -> WorkflowRun:
    definition = {"input-parameters": (workflow.get("input") or {}).get("param") or []}
    inputs, raw = vro_runs._decode_parameters(definition, body.get("parameters"), set())
    name = workflow["display-name"]
    outputs = []
    for parameter in (workflow.get("output") or {}).get("param") or []:
        output_name = parameter["name"]
        kind = parameter.get("type") or "string"
        if name == "sim-entrees-cascade":
            value = {"perimetre": inputs.get("perimetre"), "vm": inputs.get("vm")}
        elif output_name in raw:
            value = vro_runs.Raw(raw[output_name])
        elif name == "sim-succes-rapide":
            value = inputs.get("message") or "succès"
        else:
            value = vro_runs.sample(kind, random.Random(f"{workflow['id']}/{output_name}"))
        outputs.append({"name": output_name, "type": kind, "value": vro_runs.encode(kind, value)})
    run = WorkflowRun(
        id=str(uuid.uuid4()), workflow=workflow, started=time.time(),
        duration=60.0 if name == "sim-annulable" else 0.1,
        inputs=body.get("parameters") or [], outputs=outputs,
        failure="Erreur de script simulée" if name == "sim-echec-script" else None,
    )
    with _LOCK:
        _RUNS[run.id] = run
        while len(_RUNS) > vro_runs.RUNS_MAX:
            _RUNS.popitem(last=False)
    return run


def token_provider(fixtures: TokenSource) -> Callable[[List[str]], Dict[str, Any]]:
    """Contenu de ``GET /catalog/System/WorkflowToken`` : exécutions simulées, puis exécutions des fixtures."""

    def provider(sort_orders: List[str]) -> Dict[str, Any]:
        if any(order != "-startDate" for order in sort_orders):
            raise HTTPException(status_code=400, detail="Only sortOrders=-startDate is supported")
        now = time.time()
        links = [_link(run, now) for run in _runs(None, fixtures)]
        return {"link": links, "total": len(links)}

    return provider


def register(api: VroApi, fixtures: TokenSource = lambda: []) -> None:
    @api.get("/forms/{id}")
    def form(id: str) -> dict:
        workflow = DEFINITIONS.get(id) if vro_runs.ENABLED else None
        if not workflow or workflow["name"] != "sim-entrees-cascade":
            raise HTTPException(status_code=404, detail="Workflow form not found")
        action = next(item for item in vro_runs.DEFINITIONS.values() if item["name"] == "listePerimetre")
        return {"itemId": id, "schema": {
            "perimetre": {"label": "Périmètre", "constraints": {"required": True}},
            "vm": {"label": "Machine", "constraints": {"required": True},
                   "valueList": {"type": "scriptAction", "id": action["id"],
                                 "parameters": [{"perimetre": "perimetre"}]}},
        }}

    @api.get("/workflows/{workflowId}/executions")
    def list_executions(
        workflowId: str, maxResult: int = Query(_MAX, ge=0), startIndex: int = Query(0, ge=0),
        conditions: Optional[List[str]] = Query(None), sortOrders: Optional[List[str]] = Query(None),
    ) -> dict:
        runs = _runs(workflowId, fixtures)
        if not runs and get_workflow(workflowId) is None:
            raise HTTPException(status_code=404, detail="Workflow not found")
        now = time.time()
        runs = _select(runs, lambda run, name: run.attributes(now).get(name), _texts(conditions), _texts(sortOrders))
        page = runs[startIndex:startIndex + maxResult]
        return {"relations": {"startIndex": startIndex, "count": len(page), "total": len(runs),
                              "link": [_link(run, now) for run in page]}, "href": _href(workflowId)}

    @api.post("/workflows/{workflowId}/executions")
    def start(request: Request, workflowId: str, body: dict = Body(default_factory=dict)) -> Response:
        workflow = get_workflow(workflowId)
        if workflow is None:
            raise HTTPException(status_code=404, detail="Workflow not found")
        try:
            run = _start(workflow, body)
        except vro_runs.PayloadError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        # Comme un vRO réel : 202 sans corps, l'identifiant de l'exécution est dans l'en-tête Location.
        location = str(request.base_url).rstrip("/") + _href(workflowId, run.id)
        return Response(status_code=202, headers={"Location": location})

    @api.get("/workflows/{workflowId}/executions/{executionId}")
    def get_execution(workflowId: str, executionId: str) -> dict:
        return _execution(_find(workflowId, executionId, fixtures), time.time())

    @api.delete("/workflows/{workflowId}/executions/{executionId}")
    def delete_execution(workflowId: str, executionId: str) -> Response:
        run = _find(workflowId, executionId, fixtures)
        with _LOCK:
            if isinstance(run, _Fixture):
                _DELETED.add(run.id)
            else:
                _RUNS.pop(run.id, None)
        return Response(status_code=204)

    @api.get("/workflows/{workflowId}/executions/{executionId}/state")
    def get_state(workflowId: str, executionId: str) -> dict:
        return {"state": _find(workflowId, executionId, fixtures).state(time.time())}

    @api.delete("/workflows/{workflowId}/executions/{executionId}/state")
    def cancel(workflowId: str, executionId: str) -> Response:
        _find(workflowId, executionId, fixtures).cancel(time.time())
        return Response(status_code=204)

    def journal(workflow_id: str, execution_id: str, limit: int, conditions: Optional[List[str]],
                system: bool) -> dict:
        run = _find(workflow_id, execution_id, fixtures)
        entries = [vro_runs._log_entry(*event, system=system) for event in run.events(time.time())]
        entries = _select(entries, lambda entry, name: entry.get(name), _texts(conditions), [])
        return {"logs": entries[max(len(entries) - limit, 0):]}

    @api.get("/workflows/{workflowId}/executions/{executionId}/logs")
    def logs(workflowId: str, executionId: str, maxResult: int = Query(_MAX, ge=0),
             conditions: Optional[List[str]] = Query(None)) -> dict:
        return journal(workflowId, executionId, maxResult, conditions, system=False)

    @api.get("/workflows/{workflowId}/executions/{executionId}/syslogs")
    def syslogs(workflowId: str, executionId: str, maxResult: int = Query(_MAX, ge=0),
                conditions: Optional[List[str]] = Query(None)) -> dict:
        return journal(workflowId, executionId, maxResult, conditions, system=True)

