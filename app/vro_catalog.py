"""Inventaire vRO simulé (phase 2 de documentations/PLAN-SIMULATEUR-RUN.md).

``GET /vco/api/catalog/{namespace}/{type}`` et ``GET /vco/api/catalog/{namespace}/{type}/{id}`` servent
les objets que les entrées de type SDK (``VC:VirtualMachine``…) choisissent dans l'inventaire. La forme
des réponses reprend les captures C12 d'un vRO réel (VM) ; les autres types sont synthétiques.
Les types ``Sim:*`` couvrent les cas limites : liste vide, grande liste, noms difficiles, erreur.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote

from fastapi import HTTPException, Query
from fastapi.responses import JSONResponse

from .vro_api import VroApi
from .vro_runs import CATALOG_VMS, ENABLED, VC_HOST, Vm

# Types servis ailleurs que par l'inventaire simulé (ex. System/WorkflowToken) : fonction des ``sortOrders``.
Provider = Callable[[List[str]], Any]

_NAMESPACE = uuid.UUID("0b7c1f52-84f6-4c7e-bb5c-3f0f2f4d2a10")
_CONDITION = re.compile(r"^\s*([^~=!]+?)\s*(!=|~|=)\s*(.*?)\s*$")
_DISPLAY = {
    "vimType": "SDK Type", "hostName": "DNS Name", "memory": "Consumed Host Memory",
    "productFullVersion": "Product Version", "vmToolsStatus": "VMware Tools Status",
    "displayName": "Display name of this virtual machine", "unsharedStorage": "Non-shared Storage",
    "configStatus": "configStatus", "type": "type", "hostMemoryUsage": "Consumed Host Memory",
    "productName": "Product Name", "biosId": "128-bit SMBIOS UUID of a virtual machine",
    "totalStorage": "Provisioned Storage", "instanceId": "instanceId", "mem": "Memory",
    "id": "Orchestrator unique ID", "state": "Power State", "annotation": "Annotation", "vimId": "id",
    "overallCpuUsage": "Consumed Host CPU", "connectionState": "VM Connection State",
    "guestHeartbeatStatus": "guestHeartbeatStatus", "guestMemoryUsage": "Active Guest Memory", "cpu": "CPU",
    "productVendor": "Product Vendor", "guestOS": "Guest OS", "memoryOverhead": "Memory Overhead",
    "sdkId": "sdkId", "isTemplate": "VM Template", "name": "Name", "committedStorage": "Used Storage",
    "vmVersion": "VM Version", "vmToolsVersionStatus": "VMware Tools Version Status",
    "alarmActionsEnabled": "alarmActionsEnabled", "overallStatus": "overallStatus",
}
_GUEST_OS = ("Red Hat Enterprise Linux 9 (64-bit)", "Microsoft Windows Server 2022 (64-bit)",
             "Ubuntu Linux (64-bit)")


@dataclass(frozen=True)
class Item:
    namespace: str
    kind: str
    short_id: str
    name: str
    dunes_id: str
    attributes: Tuple[Tuple[str, str], ...]

    @property
    def href(self) -> str:
        return f"/vco/api/catalog/{self.namespace}/{self.kind}/{quote(quote(self.dunes_id, safe=''), safe='')}/"

    def attribute(self, name: str) -> Optional[str]:
        return next((value for key, value in self.attributes if key == name), None)

    def link(self, keys: List[str]) -> Dict[str, Any]:
        return {"href": self.href, "rel": "down", "attributes": self._rows(keys, with_display=True)}

    def single(self, keys: List[str]) -> Dict[str, Any]:
        return {"attributes": self._rows(keys, with_display=False), "href": self.href}

    def _rows(self, keys: List[str], with_display: bool) -> List[Dict[str, Any]]:
        rows = []
        for name, value in self.attributes:
            if keys and name not in keys:
                continue
            row: Dict[str, Any] = {"value": value}
            if with_display and name in _DISPLAY:
                row["displayName"] = _DISPLAY[name]
            row["name"] = name
            rows.append(row)
        return rows


def _vm_item(index: int, vm: Vm) -> Item:
    on = index % 2 == 0
    cpus = 2 + index % 3 * 2
    memory = 4096 * (1 + index % 3)
    return Item("VC", "VirtualMachine", vm.moref, vm.name, vm.dunes_id, (
        ("vimType", "VirtualMachine"), ("hostName", vm.name), ("memory", f"{memory if on else 0} MB"),
        ("productFullVersion", ""), ("vmToolsStatus", "guestToolsRunning" if on else "guestToolsNotRunning"),
        ("displayName", vm.name), ("@type", "VirtualMachine"), ("unsharedStorage", "29935 MB"),
        ("configStatus", "green"), ("type", "VirtualMachine"), ("hostMemoryUsage", f"{memory // 2 if on else 0} MB"),
        ("productName", ""), ("biosId", str(uuid.uuid5(_NAMESPACE, f"bios/{vm.moref}"))),
        ("totalStorage", "146941 MB"), ("instanceId", vm.instance_id), ("mem", f"{memory} MB"), ("id", vm.moref),
        ("state", "poweredOn" if on else "poweredOff"), ("@fullType", "VC:VirtualMachine"), ("annotation", ""),
        ("vimId", vm.moref), ("overallCpuUsage", "120 MHz" if on else "0 MHz"),
        ("connectionState", "connected"), ("guestHeartbeatStatus", "green" if on else "gray"),
        ("guestMemoryUsage", "512 MB" if on else "0 MB"), ("cpu", f"{cpus} vCPUs"), ("productVendor", ""),
        ("guestOS", _GUEST_OS[index % len(_GUEST_OS)]), ("memoryOverhead", ""), ("dunesId", vm.dunes_id),
        ("sdkId", f"{VC_HOST}/{vm.moref}"), ("isTemplate", "false"), ("name", vm.name),
        ("committedStorage", "29938 MB"), ("vmVersion", "vmx-21"), ("vmToolsVersionStatus", "guestToolsCurrent"),
        ("alarmActionsEnabled", "true"), ("overallStatus", "green"),
    ))


def _simple(namespace: str, kind: str, short_id: str, name: str, dunes_id: Optional[str] = None,
            extra: Tuple[Tuple[str, str], ...] = ()) -> Item:
    dunes_id = dunes_id or short_id
    return Item(namespace, kind, short_id, name, dunes_id, (
        ("id", short_id), ("name", name), ("displayName", name), ("dunesId", dunes_id),
        ("@fullType", f"{namespace}:{kind}"), ("@type", kind), ("type", kind), *extra,
    ))


def _vc(kind: str, prefix: str, label: str, count: int) -> List[Item]:
    return [_simple("VC", kind, f"{prefix}-{500 + index}", f"{label}-{index:02d}",
                    f"{VC_HOST},id:{prefix}-{500 + index}", (("sdkId", f"{VC_HOST}/{prefix}-{500 + index}"),))
            for index in range(1, count + 1)]


_ACCENTS = (
    ("Café, état #1", "sim-accents-1"),
    ("Équipe «Ouest» (prod)", "sim-accents-2"),
    ("名前-テスト", "sim-accents-3"),
    ("a+b=c & d~e", "sim-accents-4"),
    ("100% sûr", "sim-accents-5"),
    ("doublon", "sim-accents-6"),
    ("doublon", "sim-accents-7"),
    ("nom-très-long-" + "x" * 150, "sim-accents-8"),
    ("identifiant spécial", f"{VC_HOST},id:accent é+x"),
)


def _build() -> Dict[Tuple[str, str], List[Item]]:
    catalog: Dict[Tuple[str, str], List[Item]] = {
        ("VC", "VirtualMachine"): [_vm_item(index, vm) for index, vm in enumerate(CATALOG_VMS, start=1)],
        ("VC", "Datastore"): _vc("Datastore", "datastore", "sim-ds", 12),
        ("VC", "ClusterComputeResource"): _vc("ClusterComputeResource", "domain-c", "sim-cluster", 3),
        ("VC", "HostSystem"): _vc("HostSystem", "host", "sim-esx", 6),
        ("VC", "Network"): _vc("Network", "network", "sim-net", 5),
        ("REST", "RESTHost"): [
            _simple("REST", "RESTHost", str(uuid.uuid5(_NAMESPACE, f"rest/{index}")), f"sim-rest-{index}")
            for index in range(1, 4)
        ],
        ("Sim", "Vide"): [],
        ("Sim", "Gros"): [
            _simple("Sim", "Gros", f"gros-{index:04d}", f"sim-gros-{index:04d}") for index in range(1, 1001)
        ],
        ("Sim", "Accents"): [_simple("Sim", "Accents", dunes.rpartition(",id:")[2], name, dunes)
                             for name, dunes in _ACCENTS],
        ("Sim", "Erreur"): [],
    }
    return catalog


CATALOG = _build()


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message, "status": status}, status_code=status)


def _split(values: Optional[List[str]]) -> List[str]:
    return [value.strip() for value in values or [] if value.strip()]


def _matches(item: Item, conditions: List[Tuple[str, str, str]]) -> bool:
    for name, operator, expected in conditions:
        actual = item.attribute(name)
        if actual is None:
            return False
        if operator == "~" and expected.lower() not in actual.lower():
            return False
        if operator == "=" and actual != expected:
            return False
        if operator == "!=" and actual == expected:
            return False
    return True


def _sort(items: List[Item], orders: List[str]) -> List[Item]:
    for order in reversed(orders):
        descending = order.startswith("-")
        name = order.lstrip("+- ")
        items = sorted(items, key=lambda item: item.attribute(name) or "", reverse=descending)
    return items


def resolve(namespace: str, kind: str, identity: str) -> Optional[Item]:
    candidates = {identity}
    for _ in range(2):
        identity = unquote(identity)
        candidates.add(identity)
    for item in CATALOG.get((namespace, kind), []):
        if candidates & {item.dunes_id, item.short_id, item.attribute("sdkId") or ""}:
            return item
    return None


def register(api: VroApi, providers: Optional[Dict[Tuple[str, str], Provider]] = None) -> None:
    providers = providers or {}

    @api.get("/catalog/{namespace}/{type}")
    def search_catalog(
        namespace: str, type: str,
        maxResult: int = Query(2147483647, ge=0),
        startIndex: int = Query(0, ge=0),
        queryCount: bool = Query(False),
        conditions: Optional[List[str]] = Query(None),
        sortOrders: Optional[List[str]] = Query(None),
        keys: Optional[List[str]] = Query(None),
    ) -> Any:
        provider = providers.get((namespace, type))
        if provider is not None:
            return provider(_split(sortOrders))
        if not ENABLED or (namespace, type) not in CATALOG:
            return _error(404, f"Type {namespace}:{type} inconnu de l'inventaire")
        if (namespace, type) == ("Sim", "Erreur"):
            return _error(500, "Erreur simulée de l'inventaire")
        parsed = []
        for text in _split(conditions):
            match = _CONDITION.match(text)
            if not match:
                return _error(400, f"Condition invalide : {text}")
            parsed.append(match.groups())
        items = _sort([item for item in CATALOG[(namespace, type)] if _matches(item, parsed)],
                      _split(sortOrders))
        page = items[startIndex:startIndex + maxResult]
        return {"link": [item.link(_split(keys)) for item in page],
                "total": len(items) if queryCount else len(page)}

    @api.get("/catalog/{namespace}/{type}/{id}")
    def get_catalog_item(namespace: str, type: str, id: str, keys: Optional[List[str]] = Query(None)) -> Any:
        if (namespace, type) == ("Sim", "Erreur") and ENABLED:
            return _error(500, "Erreur simulée de l'inventaire")
        item = resolve(namespace, type, id) if ENABLED else None
        if item is None:
            raise HTTPException(status_code=404, detail=f"Objet {namespace}:{type} introuvable")
        return item.single(_split(keys))
