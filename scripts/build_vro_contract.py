"""Génère app/vro_contract.json, l'index des opérations de l'API REST vRO (VCF Automation 9 et Aria Automation 8).

Depuis la racine du dépôt :
    python -m scripts.build_vro_contract vcfa=<swagger-vcfa.json> vra=<swagger-vra.json>

Chaque opération du fichier produit est servie par le mock sous /vco/api avec le même chemin, la même méthode,
le même operationId et les mêmes paramètres que dans le swagger. Une opération présente dans les deux produits
est fusionnée ; ``products`` indique les produits qui la portent.
"""

import argparse
import json
import sys
from pathlib import Path

METHODS = ("get", "post", "put", "patch", "delete")
OUTPUT = Path(__file__).resolve().parents[1] / "app" / "vro_contract.json"


def _schema(raw: dict) -> dict:
    schema = {key: raw[key] for key in ("type", "format", "enum", "default") if key in raw}
    if "items" in raw:
        schema["items"] = _schema(raw["items"])
    return schema


def _operation(path: str, method: str, raw: dict) -> dict:
    statuses = [int(code) for code in raw.get("responses", {}) if code.isdigit() and 200 <= int(code) < 300]
    return {
        "path": path,
        "method": method.upper(),
        "id": raw["operationId"],
        "summary": raw.get("summary", ""),
        "tags": raw.get("tags", []),
        "parameters": [
            {"name": item["name"], "in": item["in"], "required": bool(item.get("required")),
             "schema": _schema(item.get("schema", {}))}
            for item in raw.get("parameters", [])
        ],
        "body": sorted((raw.get("requestBody") or {}).get("content", {})),
        "status": min(statuses, default=200),
        "products": [],
    }


def _unique_ids(operations: list[dict]) -> None:
    """Un operationId peut porter deux chemins (une variante par produit) : OpenAPI exige des identifiants uniques."""
    taken = {item["id"] for item in operations}
    seen: set[str] = set()
    for item in operations:
        if item["id"] in seen:
            number = 1
            while f"{item['id']}_{number}" in taken:
                number += 1
            item["id"] = f"{item['id']}_{number}"
            taken.add(item["id"])
        seen.add(item["id"])


def build(sources: dict[str, dict]) -> dict:
    merged: dict[tuple[str, str], dict] = {}
    differences: list[str] = []
    for product, swagger in sources.items():
        for path, item in swagger["paths"].items():
            for method in METHODS:
                if method not in item:
                    continue
                operation = _operation(path, method, item[method])
                current = merged.setdefault((path, method), operation)
                current["products"].append(product)
                if current is operation:
                    continue
                if current["id"] != operation["id"]:
                    differences.append(f"{method.upper()} {path}: operationId {current['id']} / {operation['id']}")
                known = {(parameter["name"], parameter["in"]) for parameter in current["parameters"]}
                for parameter in operation["parameters"]:
                    if (parameter["name"], parameter["in"]) not in known:
                        current["parameters"].append(parameter)
                        differences.append(f"{method.upper()} {path}: paramètre {parameter['name']} propre à {product}")
    operations = [merged[key] for key in sorted(merged, key=lambda key: (key[0], METHODS.index(key[1])))]
    _unique_ids(operations)
    titles = {product: swagger["info"]["title"] + " " + swagger["info"]["version"]
              for product, swagger in sources.items()}
    for line in differences:
        print("différence:", line, file=sys.stderr)
    return {"base_path": "/vco/api", "sources": titles, "operations": operations}


def render(contract: dict) -> str:
    rows = ",\n".join(json.dumps(item, ensure_ascii=False, separators=(",", ":")) for item in contract["operations"])
    head = json.dumps({key: contract[key] for key in ("base_path", "sources")}, ensure_ascii=False)[:-1]
    return f'{head},"operations":[\n{rows}\n]}}\n'


def main() -> None:
    parser = argparse.ArgumentParser(description="Génère app/vro_contract.json depuis les swaggers vRO")
    parser.add_argument("swaggers", nargs="+", metavar="produit=fichier.json")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    sources = {}
    for item in args.swaggers:
        product, _, location = item.partition("=")
        if not location:
            parser.error("attendu : produit=fichier.json")
        sources[product] = json.loads(Path(location).read_text(encoding="utf-8"))
    contract = build(sources)
    args.output.write_text(render(contract), encoding="utf-8", newline="\n")
    print(f"{len(contract['operations'])} opérations, {len({op['path'] for op in contract['operations']})} chemins "
          f"-> {args.output}")


if __name__ == "__main__":
    main()
