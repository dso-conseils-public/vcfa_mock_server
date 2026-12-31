"""Contrat de l'API vRO : mêmes chemins, mêmes méthodes et mêmes paramètres qu'un vRO réel.

Tout vRO (VCF Operations orchestrator 9, Aria Automation Orchestrator 8) est servi sous un chemin unique,
``/vco/api`` ; une URL porte toutes ses méthodes (le ``GET`` et le ``POST`` de
``/workflows/{workflowId}/executions`` sont sur la même URL) et accepte un ``/`` final, comme les ``href`` et
``Location`` d'un vRO réel.

``vro_contract.json`` liste les opérations des deux swaggers (``scripts/build_vro_contract.py``). ``VroApi``
enregistre les gestionnaires simulés *sous le chemin exact du swagger* et refuse tout chemin ou toute méthode
absent du contrat, y compris le nom des paramètres de chemin. Une opération du contrat sans gestionnaire répond
501 (et non 404) : l'écart avec un vRO réel est visible. Le document OpenAPI du mock reprend les
operationId, tags et paramètres du contrat et marque chaque opération ``x-mock-simulated``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

BASE_PATH = "/vco/api"
CONTRACT = Path(__file__).with_name("vro_contract.json")
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
_WILDCARD = "/**"
_PATH_PARAMETER = re.compile(r"{([^}:]+)(?::[^}]*)?}")

Handler = Callable[..., Any]
Key = Tuple[str, str]


@dataclass(frozen=True)
class Operation:
    path: str
    method: str
    id: str
    summary: str
    tags: Tuple[str, ...]
    parameters: Tuple[Dict[str, Any], ...]
    body: Tuple[str, ...]
    status: int
    products: Tuple[str, ...]

    @property
    def key(self) -> Key:
        return self.method, self.path

    @property
    def route_path(self) -> str:
        """Chemin Starlette : le ``**`` des swaggers (Spring) capture toute la fin du chemin."""
        return self.path[:-2] + "{wildcard:path}" if self.path.endswith(_WILDCARD) else self.path

    @property
    def sort_key(self) -> tuple:
        # Un segment littéral passe avant une variable ; les chemins génériques (**) viennent en dernier.
        segments = [segment for segment in self.path.split("/") if segment]
        flags = tuple(int(segment.startswith("{")) for segment in segments)
        return self.path.endswith(_WILDCARD), len(segments), flags, self.path, METHODS.index(self.method)


@lru_cache(maxsize=1)
def operations() -> Tuple[Operation, ...]:
    data = json.loads(CONTRACT.read_text(encoding="utf-8"))
    return tuple(
        Operation(
            path=item["path"], method=item["method"], id=item["id"], summary=item["summary"].strip(),
            tags=tuple(item["tags"]), parameters=tuple(item["parameters"]), body=tuple(item["body"]),
            status=item["status"], products=tuple(item["products"]),
        )
        for item in data["operations"]
    )


async def _not_simulated(request: Request) -> JSONResponse:
    message = f"{request.method} {request.url.path} existe dans l'API vRO mais n'est pas simulé par le mock"
    return JSONResponse({"error": message, "status": 501}, status_code=501)


class _TrailingSlash:
    """Sert ``/vco/api/x/`` comme ``/vco/api/x``, ce que fait un vRO réel : ses ``href`` et ses ``Location`` se
    terminent par ``/`` et doivent être lisibles tels quels, sans redirection."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            path = scope["path"]
            if path.startswith(BASE_PATH + "/") and path.endswith("/") and len(path) > len(BASE_PATH) + 1:
                scope = {**scope, "path": path[:-1]}
        await self.app(scope, receive, send)


class VroApi:
    """Gestionnaires simulés rangés par (méthode, chemin du swagger), exposés sous ``/vco/api``."""

    def __init__(self) -> None:
        self.contract: Dict[Key, Operation] = {item.key: item for item in operations()}
        self.handlers: Dict[Key, Handler] = {}

    def route(self, method: str, path: str) -> Callable[[Handler], Handler]:
        key = (method.upper(), path)
        if key not in self.contract:
            raise ValueError(f"{key[0]} {BASE_PATH}{path} n'existe dans aucun swagger vRO")
        if key in self.handlers:
            raise ValueError(f"{key[0]} {BASE_PATH}{path} est déjà simulé")

        def register(handler: Handler) -> Handler:
            self.handlers[key] = handler
            return handler

        return register

    def get(self, path: str) -> Callable[[Handler], Handler]:
        return self.route("GET", path)

    def post(self, path: str) -> Callable[[Handler], Handler]:
        return self.route("POST", path)

    def put(self, path: str) -> Callable[[Handler], Handler]:
        return self.route("PUT", path)

    def patch(self, path: str) -> Callable[[Handler], Handler]:
        return self.route("PATCH", path)

    def delete(self, path: str) -> Callable[[Handler], Handler]:
        return self.route("DELETE", path)

    def build(self, dependencies: Optional[Sequence[Any]] = None) -> APIRouter:
        """Un seul routeur ``/vco/api`` avec toutes les opérations du contrat, simulées ou non."""
        router = APIRouter(prefix=BASE_PATH, dependencies=list(dependencies or []))
        problems: List[str] = []
        for item in sorted(self.contract.values(), key=lambda item: item.sort_key):
            handler = self.handlers.get(item.key)
            router.add_api_route(
                item.route_path, handler or _not_simulated, methods=[item.method],
                name=item.id, operation_id=item.id, summary=item.summary, tags=list(item.tags),
                status_code=item.status,
            )
            if handler is not None:
                problems.extend(self._deviations(item, router.routes[-1]))
        if problems:
            raise ValueError("Gestionnaires non conformes au swagger vRO :\n" + "\n".join(problems))
        return router

    @staticmethod
    def _deviations(item: Operation, route: Any) -> List[str]:
        """Écarts entre ce que le gestionnaire déclare (chemin, requête, corps) et ce que le swagger définit."""
        label = f"{item.method} {BASE_PATH}{item.path}"
        dependant = route.dependant
        problems = []
        declared = {field.alias for field in dependant.path_params}
        for name in _PATH_PARAMETER.findall(item.route_path):
            if name not in declared:
                problems.append(f"  {label} : le gestionnaire doit déclarer le paramètre de chemin « {name} »")
        known = {parameter["name"] for parameter in item.parameters if parameter["in"] == "query"}
        for field in dependant.query_params:
            if field.alias not in known:
                problems.append(f"  {label} : « {field.alias} » n'est pas un paramètre de requête du swagger")
        if dependant.body_params and not item.body:
            problems.append(f"  {label} : le swagger ne définit aucun corps de requête")
        return problems

    def install(self, app: FastAPI) -> None:
        """Aligne l'application sur un vRO réel : ``/`` final toléré, document OpenAPI conforme au contrat."""
        app.add_middleware(_TrailingSlash)
        generate = app.openapi

        def openapi() -> Dict[str, Any]:
            if app.openapi_schema is None:
                self._conform(generate())
            return app.openapi_schema

        app.openapi = openapi  # type: ignore[method-assign]

    def _conform(self, schema: Dict[str, Any]) -> None:
        paths = schema["paths"]
        for path in [path for path in paths if path.startswith(BASE_PATH) and "{wildcard}" in path]:
            paths[path.replace("{wildcard}", "**")] = paths.pop(path)
        for item in self.contract.values():
            node = paths[BASE_PATH + item.path][item.method.lower()]
            simulated = item.key in self.handlers
            node["parameters"] = [
                {"name": parameter["name"], "in": parameter["in"], "required": parameter["required"],
                 "schema": parameter["schema"]}
                for parameter in item.parameters
            ]
            node.pop("requestBody", None)
            if item.body:
                node["requestBody"] = {"content": {media: {"schema": {}} for media in item.body}}
            node["responses"] = {str(item.status): {"description": "Réponse du vRO réel"}}
            if not simulated:
                node["responses"]["501"] = {"description": "Opération non simulée par le mock"}
            node["x-mock-simulated"] = simulated
