"""Use source field shapes with exclusively synthetic values."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from .ids import ICON_ID


with Path(__file__).with_name("source_shapes.json").open(encoding="utf-8") as file:
    SOURCE_SHAPES = json.load(file)

SYNTHETIC_OPTIONAL_FIELDS: dict[str, dict[str, Any]] = {
    "deployments": {
        "blueprintVersion": "1.0",
        "catalogItemVersion": "1.0",
        "iconId": ICON_ID,
        "description": "Synthetic deployment",
    },
    "resources": {
        "description": "Synthetic resource",
        "expense": 0.0,
        "dependsOn": [],
    },
    "requests": {
        "approvedAt": None,
        "dismissed": False,
    },
    "catalog": {
        "description": "Synthetic catalog item",
        "iconId": ICON_ID,
        "projectIds": [],
    },
    "projects": {"description": "Synthetic project"},
    "cloud_accounts": {"description": "Synthetic cloud account", "tags": []},
    "zones": {"description": "Synthetic zone", "tags": []},
}


def enrich(group: str, payload: dict[str, Any]) -> dict[str, Any]:
    sources = SOURCE_SHAPES[group]
    fields = {key for profile in sources.values() for key in profile["fields"]}
    for key, value in SYNTHETIC_OPTIONAL_FIELDS.get(group, {}).items():
        if key in fields and key not in payload:
            payload[key] = copy.deepcopy(value)
    return payload
