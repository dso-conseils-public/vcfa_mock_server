"""Simulateur d'exécution d'actions vRO (phase 1 de documentations/PLAN-SIMULATEUR-RUN.md).

Le module ``fr.acme.simulateur`` regroupe des actions synthétiques qui couvrent les types
d'entrée et de sortie, les erreurs, les exécutions lentes et les journaux. Les exécutions
sont conservées en mémoire (première version, D2 ouverte) et leur état est dérivé du temps.
"""

from __future__ import annotations

import base64
import binascii
import os
import random
import re
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

from fastapi import Body, HTTPException, Query
from fastapi.responses import JSONResponse

from . import vro
from .vro_api import VroApi

MODULE = "fr.acme.simulateur"
_NAMESPACE = uuid.UUID("5f0c7f0e-3c55-4c1e-9a7e-6d1d5a0b6c21")
ENABLED = os.getenv("MOCK_VRO_SIMULATOR_ENABLED", "true").lower() != "false"
PROPERTIES_KEY = os.getenv("MOCK_VRO_PROPERTIES_KEY", "properties")
COMPOSITE_KEY = os.getenv("MOCK_VRO_COMPOSITE_KEY", "CompositeObjectValue")
STRICT = os.getenv("MOCK_VRO_VALIDATION", "strict").lower() != "tolerant"
RESULT_VARIANT = os.getenv("MOCK_VRO_RESULT_VARIANT", "c12").lower()
RUNS_MAX = int(os.getenv("MOCK_VRO_RUNS_MAX", "500"))
SYNC_MAX_SECONDS = float(os.getenv("MOCK_VRO_SYNC_MAX_SECONDS", "90"))
VC_HOST = "vc-a.example.invalid"
MASK = "********"
USER = "sim-service"
_MAX = 2147483647
_NAME = re.compile(r"^[^\W\d][\w$]*$")


# ------------------------------------------------------------------ types vRO

_KEYS = {
    "string": "string", "path": "string", "text": "string", "number": "number", "boolean": "boolean",
    "date": "date", "regexp": "regex", "securestring": "secure-string", "encryptedstring": "encrypted-string",
    "properties": "properties", "mimeattachment": "mime-attachment",
}


def value_key(vtype: str) -> Optional[str]:
    """Sous-type de ``Value`` attendu pour un type vRO ; ``None`` pour ``Any``."""
    if vtype.startswith("Array/"):
        return "array"
    if vtype.startswith("CompositeType("):
        return "composite"
    lowered = vtype.lower()
    if lowered == "any":
        return None
    if lowered in _KEYS:
        return _KEYS[lowered]
    return "sdk-object" if ":" in vtype else "string"


def item_type(vtype: str) -> str:
    return vtype[len("Array/"):] if vtype.startswith("Array/") else "Any"


def composite_fields(vtype: str) -> Dict[str, str]:
    if not vtype.startswith("CompositeType("):
        return {}
    inner = vtype[len("CompositeType("):vtype.rindex(")")]
    fields = {}
    for part in inner.split(","):
        name, _, ftype = part.partition(":")
        if name.strip():
            fields[name.strip()] = ftype.strip() or "string"
    return fields


def _is_secret(vtype: str) -> bool:
    return value_key(vtype) in ("secure-string", "encrypted-string")


# ------------------------------------------------------------------ codec Value

class PayloadError(ValueError):
    pass


@dataclass
class Raw:
    """Value reçu, renvoyé tel quel (sortie « écho »)."""

    value: Dict[str, Any]


def _entries(body: Dict[str, Any], keys: Tuple[str, ...], path: str) -> Tuple[List[Any], str]:
    for key in keys:
        if key in body:
            if not isinstance(body[key], list):
                raise PayloadError(f"{path} : {key} doit être une liste")
            return body[key], key
    raise PayloadError(f"{path} : clé {' ou '.join(keys)} absente")


def decode(value: Any, vtype: str, path: str, variants: set) -> Any:
    if value is None:
        return None
    keys = [key for key in value if key != "objectType"] if isinstance(value, dict) else []
    if len(keys) != 1:
        raise PayloadError(f"{path} : Value doit contenir une seule clé de sous-type")
    key = keys[0]
    body = value[key]
    expected = value_key(vtype)
    if expected is not None and key != expected:
        raise PayloadError(f"{path} : sous-type '{key}' reçu, '{expected}' attendu pour {vtype}")
    if not isinstance(body, dict):
        raise PayloadError(f"{path} : contenu de '{key}' invalide")
    if key in ("string", "regex", "secure-string", "encrypted-string"):
        text = body.get("value")
        if text is not None and not isinstance(text, str):
            raise PayloadError(f"{path} : texte attendu")
        return text
    if key == "number":
        number = body.get("value")
        if isinstance(number, bool) or not isinstance(number, (int, float)):
            raise PayloadError(f"{path} : nombre attendu")
        return number
    if key == "boolean":
        if not isinstance(body.get("value"), bool):
            raise PayloadError(f"{path} : booléen attendu")
        return body["value"]
    if key == "date":
        text = body.get("value")
        try:
            datetime.fromisoformat(str(text).replace("Z", "+00:00"))
        except ValueError as error:
            raise PayloadError(f"{path} : date ISO 8601 attendue") from error
        return text
    if key == "array":
        elements = body.get("elements")
        if not isinstance(elements, list):
            raise PayloadError(f"{path} : array.elements doit être une liste")
        return [decode(item, item_type(vtype), f"{path}[{index}]", variants) for index, item in enumerate(elements)]
    if key == "properties":
        entries, variant = _entries(body, ("property", "properties"), path)
        variants.add(f"properties.{variant}")
        result = {}
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("key"), str):
                raise PayloadError(f"{path} : entrée de Properties sans clé")
            result[entry["key"]] = decode(entry.get("value"), "Any", f"{path}.{entry['key']}", variants)
        return result
    if key == "composite":
        entries, variant = _entries(body, ("property", "properties", "CompositeObjectValue"), path)
        variants.add(f"composite.{variant}" + (" + type" if "type" in body else ""))
        fields = composite_fields(vtype)
        result = {}
        for entry in entries:
            name = entry.get("id") if isinstance(entry, dict) else None
            if not isinstance(name, str):
                raise PayloadError(f"{path} : champ de composite sans id")
            if STRICT and fields and name not in fields:
                raise PayloadError(f"{path} : champ '{name}' absent de {vtype}")
            result[name] = decode(entry.get("value"), fields.get(name, "Any"), f"{path}.{name}", variants)
        return result
    if key == "sdk-object":
        if not body.get("id"):
            raise PayloadError(f"{path} : sdk-object sans id")
        if STRICT and expected and body.get("type") and body["type"] != vtype:
            raise PayloadError(f"{path} : objet {body['type']} reçu, {vtype} attendu")
        variants.add("sdk-object." + "+".join(sorted(k for k in body if k in ("type", "id", "displayValue", "href"))))
        return {k: body[k] for k in ("type", "id", "displayValue", "href") if k in body}
    if key == "mime-attachment":
        try:
            content = base64.b64decode(body.get("mime-content") or "", validate=True)
        except (binascii.Error, ValueError) as error:
            raise PayloadError(f"{path} : mime-content non base64") from error
        return {"name": body.get("name"), "mime-type": body.get("mime-type"), "size": len(content)}
    if key == "attribute-reference":
        return dict(body)
    raise PayloadError(f"{path} : sous-type '{key}' inconnu")


def _infer(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, dict):
        return "Properties"
    if isinstance(value, list):
        return "Array/Any"
    return "string"


def encode(vtype: str, value: Any) -> Optional[Dict[str, Any]]:
    if value is None:
        return None
    if isinstance(value, Raw):
        return value.value
    key = value_key(vtype)
    if key is None:
        vtype = _infer(value)
        key = value_key(vtype)
    if key == "array":
        return {"array": {"elements": [encode(item_type(vtype), item) for item in value]}}
    if key == "properties":
        return {"properties": {PROPERTIES_KEY: [{"key": k, "value": encode("Any", v)} for k, v in value.items()]}}
    if key == "composite":
        fields = composite_fields(vtype)
        return {"composite": {COMPOSITE_KEY: [
            {"id": k, "value": encode(fields.get(k, "Any"), v)} for k, v in value.items()
        ]}}
    if key in ("sdk-object", "mime-attachment"):
        return {key: dict(value)}
    return {key: {"value": value}}


# ------------------------------------------------------------------ objets synthétiques

@dataclass(frozen=True)
class Vm:
    moref: str
    name: str
    instance_id: str
    perimetre: str

    @property
    def dunes_id(self) -> str:
        return f"{VC_HOST},id:{self.moref}"

    @property
    def href(self) -> str:
        return f"/vco/api/catalog/VC/VirtualMachine/{quote(quote(self.dunes_id, safe=''), safe='')}/"

    def sdk(self, label: bool = False) -> Dict[str, Any]:
        obj = {"type": "VC:VirtualMachine", "id": self.dunes_id, "href": self.href}
        if label:
            obj["displayValue"] = self.name
        return obj


PERIMETRES = ("equipe-a", "equipe-b", "equipe-c")
VMS = [
    Vm(f"vm-{100 + index}", f"sim-vm-{index:02d}", str(uuid.uuid5(_NAMESPACE, f"vm/{index}")),
       PERIMETRES[index % len(PERIMETRES)])
    for index in range(1, 25)
]


# Réservées à l'inventaire (plus de 100 objets) : les actions de liste ne les renvoient pas.
BULK_VMS = [
    Vm(f"vm-{1000 + index}", f"sim-bulk-{index:03d}", str(uuid.uuid5(_NAMESPACE, f"bulk/{index}")),
       PERIMETRES[index % len(PERIMETRES)])
    for index in range(1, 151)
]
CATALOG_VMS = VMS + BULK_VMS


def find_vm(identity: Any) -> Optional[Vm]:
    if isinstance(identity, dict):
        identity = identity.get("id")
    for vm in CATALOG_VMS:
        if identity in (vm.dunes_id, vm.moref, vm.name, vm.instance_id):
            return vm
    return None


def _filtered(filtre: Optional[str], perimetre: Optional[str] = None) -> List[Vm]:
    text = (filtre or "").lower()
    return [vm for vm in VMS if text in vm.name and (perimetre is None or vm.perimetre == perimetre)]


def sample(vtype: str, rng: random.Random) -> Any:
    """Valeur synthétique d'un type vRO (sorties générées)."""
    if vtype == "void":
        return None
    if vtype.startswith("Array/"):
        return [sample(item_type(vtype), rng) for _ in range(3)]
    if vtype.startswith("CompositeType("):
        return {name: sample(ftype, rng) for name, ftype in composite_fields(vtype).items()}
    lowered = vtype.lower()
    number = rng.randint(1, 999)
    if lowered == "number":
        return number
    if lowered == "boolean":
        return rng.random() < 0.5
    if lowered == "date":
        return datetime.fromtimestamp(1_765_000_000 + number * 3600, timezone.utc).isoformat().replace("+00:00", "Z")
    if lowered == "regexp":
        return "^sim-[a-z0-9-]+$"
    if lowered in ("securestring", "encryptedstring"):
        return f"secret-simule-{number}"
    if lowered == "properties":
        return {"nom": f"objet-{number}", "taille": number, "actif": number % 2 == 0}
    if lowered == "mimeattachment":
        return {"name": f"rapport-{number}.txt", "mime-type": "text/plain",
                "mime-content": base64.b64encode(f"rapport synthétique {number}\n".encode()).decode()}
    if vtype == "VC:VirtualMachine":
        return rng.choice(VMS).sdk()
    if ":" in vtype:
        namespace, _, kind = vtype.partition(":")
        identity = f"{kind.lower()}-{number}"
        return {"type": vtype, "id": identity, "displayValue": f"{kind} {number}",
                "href": f"/vco/api/catalog/{namespace}/{kind}/{identity}/"}
    return f"valeur-{number}"


# ------------------------------------------------------------------ exécution

class ScriptError(Exception):
    def __init__(self, message: str, line: int = 1, variant: str = "c12", status: int = 200) -> None:
        super().__init__(message)
        self.message, self.line, self.variant, self.status = message, line, variant, status


@dataclass
class Context:
    inputs: Dict[str, Any]
    raw: Dict[str, Any]
    variants: set
    duration: float = 0.0
    logs: List[Tuple[float, str, str, Optional[str]]] = field(default_factory=list)

    def log(self, severity: str, message: str, detail: Optional[str] = None, at: float = 0.0) -> None:
        self.logs.append((at, severity, message, detail))


Handler = Callable[[Context], Any]


@dataclass
class Run:
    id: str
    action: Dict[str, Any]
    started: float
    duration: float
    asynchronous: bool
    value: Optional[Dict[str, Any]]
    error: Optional[Dict[str, Any]]
    logs: List[Tuple[float, Dict[str, Any]]]
    payload: Dict[str, Any]
    variants: List[str]
    canceled_at: Optional[float] = None

    def state(self, now: float) -> str:
        if self.canceled_at is not None:
            return "canceled"
        if now < self.started + self.duration:
            return "running"
        return "failed" if self.error else "completed"

    def result(self, now: float, with_state: bool) -> Dict[str, Any]:
        state = self.state(now)
        body: Dict[str, Any] = {"execution-id": self.id}
        if state == "completed":
            body["type"] = self.action["output-type"]
            if self.value is not None:
                body["value"] = self.value
        elif state == "failed":
            body.update(self.error or {})
        if with_state or state not in ("completed", "failed") or RESULT_VARIANT == "swagger" \
                or (state == "failed" and "errorMessage" in (self.error or {})):
            body["state"] = state
        return body


_RUNS: "OrderedDict[str, Run]" = OrderedDict()
_LOCK = threading.Lock()


def _store(run: Run) -> None:
    with _LOCK:
        _RUNS[run.id] = run
        while len(_RUNS) > RUNS_MAX:
            _RUNS.popitem(last=False)


def _get_run(execution_id: str) -> Run:
    with _LOCK:
        run = _RUNS.get(execution_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"Action execution {execution_id} not found")
    return run


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _log_entry(epoch: float, severity: str, message: str, detail: Optional[str], system: bool = True) -> Dict[str, Any]:
    """``WsSysLog`` (journal serveur) ou, sans ``system``, ``WsLog`` (journal d'un workflow)."""
    entry = {"severity": severity, "short-description": message, "userName": USER, "time-stamp": _iso(epoch)}
    if system:
        entry.update({"origin": "server", "time-stamp-val": int(epoch * 1000)})
    if detail is not None:
        entry["long-description"] = detail
    return entry


def _summary(name: str, vtype: str, value: Any) -> str:
    if value is None:
        return "null"
    if _is_secret(vtype):
        return MASK
    text = repr(value)
    return text if len(text) <= 200 else f"{text[:200]}… ({len(text)} caractères)"


def _decode_parameters(action: Dict[str, Any], parameters: Any, variants: set) -> Tuple[Dict, Dict]:
    declared = {item["name"]: item.get("type") or "string" for item in action.get("input-parameters") or []}
    if parameters is None:
        parameters = []
    if not isinstance(parameters, list):
        raise PayloadError("parameters doit être une liste")
    inputs: Dict[str, Any] = {}
    raw: Dict[str, Any] = {}
    problems: List[str] = []
    for index, parameter in enumerate(parameters):
        name = parameter.get("name") if isinstance(parameter, dict) else None
        if not isinstance(name, str) or not _NAME.match(name):
            problems.append(f"parameters[{index}] : nom invalide {name!r}")
            continue
        if name in inputs:
            problems.append(f"{name} : paramètre en double")
            continue
        if name not in declared:
            if STRICT:
                problems.append(f"{name} : paramètre inconnu de l'action")
            continue
        sent_type = parameter.get("type")
        if STRICT and sent_type is not None and sent_type != declared[name]:
            problems.append(f"{name} : type '{sent_type}' reçu, '{declared[name]}' attendu")
            continue
        try:
            inputs[name] = decode(parameter.get("value"), declared[name], name, variants)
            raw[name] = parameter.get("value")
        except PayloadError as error:
            problems.append(str(error))
    if problems:
        raise PayloadError("; ".join(problems))
    for name in declared:
        inputs.setdefault(name, None)
    return inputs, raw


def execute(action: Dict[str, Any], body: Dict[str, Any], handler: Optional[Handler]) -> Tuple[Run, int]:
    variants: set = set()
    inputs, raw = _decode_parameters(action, body.get("parameters"), variants)
    declared = {item["name"]: item.get("type") or "string" for item in action.get("input-parameters") or []}
    context = Context(inputs, raw, variants)
    context.log("info", f"Début de {action['fqn']}")
    for name, value in inputs.items():
        context.log("debug", f"Entrée {name} ({declared[name]}) : {_summary(name, declared[name], value)}")
    status = 200
    value: Optional[Dict[str, Any]] = None
    error: Optional[Dict[str, Any]] = None
    try:
        output = handler(context) if handler else sample(action["output-type"], random.Random(action["id"]))
        if action["output-type"] != "void":
            value = encode(action["output-type"], output)
        context.log("info", f"Fin de {action['fqn']}", at=context.duration)
    except ScriptError as failure:
        status = failure.status
        key = "errorMessage" if failure.variant == "swagger" else "error"
        error = {key: failure.message, "errorLineNumber": failure.line}
        context.log("error", failure.message, f"{action['fqn']}#{failure.line}", at=context.duration)
    except Exception as failure:  # erreur de script simulée inattendue
        error = {"error": f"{type(failure).__name__}: {failure}", "errorLineNumber": 1}
        context.log("error", error["error"], at=context.duration)
    asynchronous = bool(body.get("async-execution"))
    started = time.time()
    if not asynchronous and context.duration:
        time.sleep(min(context.duration, SYNC_MAX_SECONDS))
        started -= context.duration
    run = Run(
        id=str(uuid.uuid4()), action=action, started=started, duration=context.duration if asynchronous else 0.0,
        asynchronous=asynchronous, value=value, error=error,
        logs=[(offset, _log_entry(started + offset, severity, message, detail))
              for offset, severity, message, detail in context.logs],
        payload=body, variants=sorted(variants),
    )
    _store(run)
    return run, status


def _with_variants(context: Context, result: Dict[str, Any]) -> Dict[str, Any]:
    if context.variants:
        result["_variantes"] = sorted(context.variants)
    return result


# ------------------------------------------------------------------ actions du simulateur

_COMPOSITE = "CompositeType(nom:string,taille:number,actif:boolean):SimPaire"
_PROCESS = "CompositeType(pid:number,name:string,owner:string,cmdLine:string,exitCode:number):GuestProcessInfoType"
_SEVERITIES = ["debug", "info", "warning", "error", "unknown"]


def _echo(context: Context) -> Dict[str, Any]:
    return _with_variants(context, {name: Raw(value) for name, value in context.raw.items() if value is not None})


def _echo_sdk(context: Context) -> Dict[str, Any]:
    result = _echo(context)
    vm = find_vm(context.inputs.get("vm"))
    result["vm.instanceId"] = vm.instance_id if vm else "inconnue"
    result["vms.resolues"] = sum(1 for item in context.inputs.get("vms") or [] if find_vm(item))
    return result


def _echo_secrets(context: Context) -> Dict[str, Any]:
    fichier = context.inputs.get("fichier") or {}
    return _with_variants(context, {
        "secret.longueur": len(context.inputs.get("secret") or ""),
        "chiffre.longueur": len(context.inputs.get("chiffre") or ""),
        "fichier.nom": fichier.get("name"), "fichier.type": fichier.get("mime-type"),
        "fichier.taille": fichier.get("size"),
    })


def _identity(context: Context) -> str:
    vm = find_vm(context.inputs.get("vm"))
    if vm is None:
        raise ScriptError("TypeError: Cannot read property \"instanceId\" from undefined")
    context.log("info", f"VM résolue : {vm.name}")
    return vm.instance_id


def _resolve(context: Context) -> Optional[Dict[str, Any]]:
    vm = find_vm(context.inputs.get("id"))
    return vm.sdk() if vm else None


def _perimetre(context: Context) -> List[Dict[str, Any]]:
    perimetre = context.inputs.get("perimetre")
    if not perimetre:
        return []
    return [{"value": vm.moref, "label": vm.name} for vm in _filtered(context.inputs.get("filtre"), perimetre)]


def _dependante(context: Context) -> List[str]:
    parent = context.inputs.get("parent")
    if isinstance(parent, dict):
        parent = parent.get("displayValue") or parent.get("id")
    return [f"{parent}-enfant-{index}" for index in range(1, 6)] if parent else []


def _longue(context: Context) -> List[str]:
    size = max(0, min(int(context.inputs.get("taille") or 0), 5000))
    return [f"element-{index:04d}" for index in range(1, size + 1)]


def _default(vtype: str) -> Handler:
    def handler(context: Context) -> Any:
        reference, constante = context.inputs.get("reference"), context.inputs.get("constante")
        if vtype == "number":
            return len(reference or "") + len(constante or "")
        if vtype == "boolean":
            return bool(reference)
        if vtype == "SecureString":
            return f"secret-{reference or 'defaut'}"
        return f"{reference or ''}{constante or ''}" or "defaut"
    return handler


def _failure(context: Context) -> Any:
    status = int(context.inputs.get("statutHttp") or 200)
    variant = (context.inputs.get("variante") or "c12").lower()
    raise ScriptError(context.inputs.get("message") or "Échec simulé", line=3, variant=variant, status=status)


def _slow(context: Context) -> str:
    seconds = max(0.0, float(context.inputs.get("secondes") or 0))
    steps = max(1, min(int(seconds), 20))
    for index in range(1, steps + 1):
        context.log("info", f"Étape {index}/{steps}", at=seconds * index / (steps + 1))
    context.duration = seconds
    return f"terminé après {seconds:g} s"


def _journaux(context: Context) -> None:
    volume = max(0, min(int(context.inputs.get("volume") or 10), 5000))
    severities = [s for s in context.inputs.get("severites") or [] if s in _SEVERITIES] or _SEVERITIES
    samples = [
        ("Message simple", None), ("Unicode : é à ü ß 漢字 🚀", None), ("", None),
        ("Trace d'erreur", "Error: échec simulé\n    at script (fr.acme.simulateur/journaux#12)\n    at main"),
        ('JSON {"cle": "valeur", "liste": [1, 2]}', None), ("Ligne longue " + "x" * 2000, None),
        ("Caractères spéciaux \" \\ < > &", "multi\nligne"),
    ]
    for index in range(volume):
        message, detail = samples[index % len(samples)]
        context.log(severities[index % len(severities)], f"[{index + 1}/{volume}] {message}", detail,
                    at=0.001 * index)


def _returns() -> List[Tuple[str, str, Handler]]:
    fixed: List[Tuple[str, str, Handler]] = [
        ("retourVoid", "void", lambda c: None),
        ("retourNull", "string", lambda c: None),
        ("retourArrayVide", "Array/string", lambda c: []),
        ("retourVm", "VC:VirtualMachine", lambda c: VMS[0].sdk()),
        ("retourArrayVm", "Array/VC:VirtualMachine", lambda c: [vm.sdk() for vm in VMS[:3]]),
        ("retourComposite", _PROCESS, lambda c: {"pid": 4242, "name": "sim.exe", "owner": "SYSTEM",
                                                  "cmdLine": "sim.exe --run", "exitCode": 0}),
    ]
    generated = [
        ("retourString", "string"), ("retourNumber", "number"), ("retourBoolean", "boolean"),
        ("retourDate", "Date"), ("retourRegexp", "Regexp"), ("retourSecureString", "SecureString"),
        ("retourProperties", "Properties"), ("retourArrayString", "Array/string"),
        ("retourArrayNumber", "Array/number"), ("retourArrayProperties", "Array/Properties"),
        ("retourRestHost", "REST:RESTHost"), ("retourMime", "MimeAttachment"),
    ]
    return fixed + [(name, vtype, (lambda t: lambda c: sample(t, random.Random(t)))(vtype))
                    for name, vtype in generated]


_FILTRE = [("filtre", "string", "Texte contenu dans le nom")]
_SPECS: List[Tuple[str, List[Tuple[str, str, str]], str, str, Handler]] = [
    ("echoScalaires", [("texte", "string", "Texte"), ("nombre", "number", "Nombre"), ("booleen", "boolean", "Booléen"),
                       ("date", "Date", "Date"), ("motif", "Regexp", "Expression régulière"),
                       ("chemin", "Path", "Chemin"), ("quelconque", "Any", "Valeur de type Any")],
     "Properties", "Renvoie les Value reçus tels quels", _echo),
    ("echoCollections", [("proprietes", "Properties", "Propriétés"), ("chaines", "Array/string", "Chaînes"),
                         ("nombres", "Array/number", "Nombres"), ("booleens", "Array/boolean", "Booléens"),
                         ("quelconques", "Array/Any", "Valeurs Any"),
                         ("listeProprietes", "Array/Properties", "Liste de propriétés")],
     "Properties", "Renvoie les collections reçues et la variante property/properties", _echo),
    ("echoComposite", [("composite", _COMPOSITE, "Composite"), ("composites", f"Array/{_COMPOSITE}", "Composites")],
     "Properties", "Renvoie les composites reçus et la variante détectée", _echo),
    ("echoObjetsSdk", [("vm", "VC:VirtualMachine", "VM"), ("vms", "Array/VC:VirtualMachine", "VM multiples"),
                       ("hoteRest", "REST:RESTHost", "Hôte REST"), ("projet", "VCFA:Project", "Projet")],
     "Properties", "Renvoie les objets SDK reçus et l'instanceId de la VM résolue", _echo_sdk),
    ("echoSecretsFichier", [("secret", "SecureString", "Secret"), ("chiffre", "EncryptedString", "Chiffré"),
                            ("fichier", "MimeAttachment", "Fichier")],
     "Properties", "Longueurs et métadonnées seulement, jamais la valeur", _echo_secrets),
    ("listeChaines", _FILTRE, "Array/string", "Noms de VM", lambda c: [vm.name for vm in _filtered(c.inputs["filtre"])]),
    ("listeProprietes", _FILTRE, "Array/Properties", "Paires {value, label}",
     lambda c: [{"value": vm.dunes_id, "label": vm.name} for vm in _filtered(c.inputs["filtre"])]),
    ("listeObjets", _FILTRE, "Array/VC:VirtualMachine", "VM sans displayValue (forme C12)",
     lambda c: [vm.sdk() for vm in _filtered(c.inputs["filtre"])]),
    ("listeObjetsLibelles", _FILTRE, "Array/VC:VirtualMachine", "VM avec displayValue",
     lambda c: [vm.sdk(label=True) for vm in _filtered(c.inputs["filtre"])]),
    ("identiteVm", [("vm", "VC:VirtualMachine", "VM")], "string",
     "instanceId de la VM résolue ; erreur de script si inconnue", _identity),
    ("listePerimetre", [("perimetre", "string", "equipe-a, equipe-b ou equipe-c"), *_FILTRE], "Array/Properties",
     "Mode 2 : {value = identifiant stable, label = nom}", _perimetre),
    ("resoudreObjet", [("id", "string", "moref, nom, dunesId ou instanceId")], "VC:VirtualMachine",
     "Identifiant vers objet ; null si inconnu", _resolve),
    ("listeDependante", [("parent", "string", "Valeur du champ parent")], "Array/string",
     "Liste vide tant que le parent est vide", _dependante),
    ("listeLongue", [("taille", "number", "Nombre d'éléments (0 à 5000)")], "Array/string", "Liste longue", _longue),
    ("defautTexte", [("reference", "string", "Champ référencé"), ("constante", "string", "Constante")], "string",
     "Valeur par défaut calculée", _default("string")),
    ("defautNombre", [("reference", "string", "Champ référencé"), ("constante", "string", "Constante")], "number",
     "Valeur par défaut calculée", _default("number")),
    ("defautBooleen", [("reference", "string", "Champ référencé")], "boolean", "Valeur par défaut calculée",
     _default("boolean")),
    ("defautSecret", [("reference", "string", "Champ référencé")], "SecureString", "Valeur par défaut calculée",
     _default("SecureString")),
    ("echecScript", [("message", "string", "Message d'erreur"),
                     ("variante", "string", "c12 (error, sans state) ou swagger (errorMessage + state)"),
                     ("statutHttp", "number", "Statut HTTP de la réponse (200 par défaut)")],
     "string", "Erreur de script avec errorLineNumber", _failure),
    ("lente", [("secondes", "number", "Durée simulée")], "string",
     "Synchrone : attend la durée (bornée) ; asynchrone : running puis completed", _slow),
    ("journaux", [("volume", "number", "Nombre de journaux (10 par défaut)"),
                  ("severites", "Array/string", "debug, info, warning, error, unknown")], "void",
     "Journaux variés pour /actions/{id}/logs", _journaux),
] + [(name, [], vtype, f"Retour de type {vtype}", handler) for name, vtype, handler in _returns()]


def _definition(name: str, inputs: List[Tuple[str, str, str]], output: str, description: str) -> Dict[str, Any]:
    identity = str(uuid.uuid5(_NAMESPACE, f"{MODULE}/{name}"))
    href = f"/vco/api/actions/{identity}/"
    return {
        "id": identity, "name": name, "module": MODULE, "fqn": f"{MODULE}/{name}", "version": "1.0.0",
        "description": description, "script": f"// Action simulée {name}", "bundleHasContent": False,
        "output-type": output, "href": href,
        "input-parameters": [{"name": n, "type": t, "description": d} for n, t, d in inputs],
        "relations": {"link": [{"href": href, "rel": "alternate"}, {"href": f"{href}executions/", "rel": "executions"}]},
    }


DEFINITIONS: Dict[str, Dict[str, Any]] = {}
HANDLERS: Dict[str, Handler] = {}
for _name, _inputs, _output, _description, _handler in _SPECS:
    _action = _definition(_name, _inputs, _output, _description)
    DEFINITIONS[_action["id"]] = _action
    HANDLERS[_action["id"]] = _handler


def _simulated() -> List[Dict[str, Any]]:
    return list(DEFINITIONS.values()) if ENABLED else []


def _find_action(action_id: str) -> Tuple[Dict[str, Any], Optional[Handler]]:
    if ENABLED and action_id in DEFINITIONS:
        return DEFINITIONS[action_id], HANDLERS[action_id]
    action = vro.get_object("action-definition", action_id)
    if action is None:
        raise HTTPException(status_code=404, detail="Action not found")
    return vro.public(action), None


# ------------------------------------------------------------------ routes

def _run(action: Dict[str, Any], handler: Optional[Handler], body: Dict[str, Any]) -> Any:
    try:
        run, status = execute(action, body or {}, handler)
    except PayloadError as error:
        return JSONResponse({"error": f"Paramètres invalides : {error}", "status": 400}, status_code=400)
    result = run.result(time.time(), with_state=run.asynchronous)
    return JSONResponse(result, status_code=status) if status != 200 else result


def _read_resource(category_name: str, action_name: str, body: Dict[str, Any]) -> Dict[str, Any]:
    """Action de lecture d'un élément de ressource (``getJsonContent`` du collecteur OAP), hors simulateur."""
    parameters = body.get("parameters")
    if not isinstance(parameters, list):
        raise HTTPException(status_code=400, detail="Expected action parameters")
    values = {}
    for parameter in parameters:
        if not isinstance(parameter, dict) or parameter.get("type") != "string":
            raise HTTPException(status_code=400, detail="Expected string action parameters")
        name = parameter.get("name")
        value = parameter.get("value")
        if not isinstance(name, str) or name in values or not isinstance(value, dict):
            raise HTTPException(status_code=400, detail="Invalid action parameter")
        string_value = value.get("string")
        if not isinstance(string_value, dict) or not isinstance(string_value.get("value"), str):
            raise HTTPException(status_code=400, detail="Invalid string action parameter")
        values[name] = string_value["value"]
    if set(values) != {"categoryPath", "fileName"}:
        raise HTTPException(status_code=400, detail="Expected categoryPath and fileName")
    for action in vro.list_objects("action"):
        if (
            action["category"] == category_name
            and action["name"] == action_name
            and action["categoryPath"] == values["categoryPath"]
            and action["fileName"] == values["fileName"]
        ):
            return {
                "type": "string",
                "value": {"string": {"value": action["value"]}},
                "execution-id": str(uuid.uuid4()),
                "state": "completed",
            }
    raise HTTPException(status_code=404, detail="Action or resource not found")


def register(api: VroApi) -> None:
    @api.get("/about")
    def about() -> Dict[str, Any]:
        return {"version": "9.0.0.0", "build-number": "simulateur", "build-date": "2026-01-01T00:00:00Z",
                "api-version": "9.0"}

    @api.get("/actions")
    def list_actions() -> Dict[str, Any]:
        names = ("id", "name", "module", "fqn", "version", "description")
        links = [
            {"href": item["href"], "rel": "down",
             "attributes": [{"name": name, "value": item.get(name)} for name in names]}
            for item in vro.list_objects("action-definition") + _simulated()
        ]
        return {"link": links, "total": len(links)}

    @api.get("/actions/runs/{executionId}")
    def get_run(executionId: str) -> Dict[str, Any]:
        return _get_run(executionId).result(time.time(), with_state=True)

    @api.delete("/actions/runs/{executionId}")
    def cancel_run(executionId: str) -> Dict[str, Any]:
        run = _get_run(executionId)
        now = time.time()
        if run.state(now) == "running":
            run.canceled_at = now
            run.logs.append((now - run.started, _log_entry(now, "warning", "Exécution annulée", None)))
        return run.result(now, with_state=True)

    @api.get("/actions/{executionId}/logs")
    def run_logs(executionId: str, maxResult: int = Query(_MAX, ge=0)) -> Dict[str, Any]:
        run = _get_run(executionId)
        now = time.time()
        if run.canceled_at is not None:
            limit = run.canceled_at - run.started
        elif run.state(now) == "running":
            limit = now - run.started
        else:
            limit = float("inf")
        entries = [entry for offset, entry in run.logs if offset <= limit]
        return {"logs": entries[max(len(entries) - maxResult, 0):]}

    @api.post("/actions/{actionId}/executions")
    def run_action(actionId: str, body: Dict[str, Any] = Body(default_factory=dict)) -> Any:
        action, handler = _find_action(actionId)
        return _run(action, handler, body)

    @api.post("/actions/{categoryName}/{actionName}/executions")
    def run_action_by_name(categoryName: str, actionName: str, body: Dict[str, Any] = Body(default_factory=dict)) -> Any:
        for action in _simulated():
            if action["module"] == categoryName and action["name"] == actionName:
                return _run(action, HANDLERS[action["id"]], body)
        return _read_resource(categoryName, actionName, body)

    @api.get("/actions/{categoryName}/{actionName}")
    def get_action_by_name(categoryName: str, actionName: str) -> Dict[str, Any]:
        for action in _simulated() + vro.list_objects("action-definition"):
            if action.get("module") == categoryName and action.get("name") == actionName:
                return vro.public(action)
        raise HTTPException(status_code=404, detail="Action not found")

    @api.get("/actions/{actionId}")
    def get_action(actionId: str) -> Dict[str, Any]:
        return _find_action(actionId)[0]
