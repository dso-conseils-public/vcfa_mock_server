"""Extract whitelisted JSON field shapes without copying source values."""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterator


FILES = {
    "api_export": {
        "catalog": (Path("catalog", "items-configuration.json"),),
        "deployments": (Path("statistiques", "deployments.json"),),
        "projects": (Path("project-service", "projects-configuration.json"),),
        "cloud_accounts": (Path("iaas", "cloud-accounts-configuration.json"),),
        "zones": (Path("iaas", "zones-configuration.json"),),
        "vro_configurations": (Path("orchestrator", "confelements-configuration.json"),),
    },
    "table_export": {
        "deployments": ("public_deployments_current_state.json",),
        "resources": ("public_resources_current_state_partie 1.json", "public_resources_current_state_partie 2.json"),
        "requests": ("public_requests_current_state.json",),
        "projects": ("public_project_current_state.json",),
        "cloud_accounts": ("public_cloud_account_current_state.json",),
        "zones": ("public_zone_current_state.json",),
        "inventory": ("public_inventory_current_state.json",),
        "lcm_environments": ("public_lcm_environments_current_state.json",),
    },
}

# Deliberately omit client-specific property names, object values and identifiers.
FIELDS = {
    "id", "name", "description", "orgId", "org_id", "environment", "status", "type",
    "createdAt", "createdBy", "updatedAt", "lastUpdatedAt", "lastUpdatedBy", "ownedBy",
    "ownerType", "project", "projectId", "deployment", "deploymentId", "resourceIds",
    "resources", "properties", "inputs", "blueprint", "blueprintId", "blueprintVersion",
    "catalogItemId", "catalogItemVersion", "iconId", "leaseGracePeriodDays", "leaseExpireAt",
    "lastRequest", "currentRequest", "inprogressRequests", "syncStatus", "origin", "state",
    "billable", "deleted", "actionId", "requestedBy", "totalTasks", "completedTasks",
    "cancelable", "dismissed", "details", "approvedAt", "schema", "projectIds", "externalId",
    "cloudAccountType", "cloudAccountProperties", "enabledRegionIds", "customProperties",
    "healthy", "tags", "tagsToMatch", "cloudAccountId", "externalRegionId", "placementPolicy",
    "teamId", "appId", "administrators", "members", "viewers", "supervisors", "zones",
    "constraints", "operationTimeout", "sharedResources", "environmentId", "environmentName",
    "environmentDescription", "environmentHealth", "environmentStatus", "infrastructure",
    "products", "certificates", "version", "nb_deployments", "nb_deployments_failed",
    "nb_deployments_with_missing", "os_distribution", "attributes", "category-id",
    "expense", "dependsOn",
}


def rows(path: Path, limit: int | None) -> Iterator[dict[str, Any]]:
    decoder = json.JSONDecoder()
    with path.open(encoding="utf-8-sig") as file:
        buffer = file.read(65536).lstrip()
        array = buffer.startswith("[")
        if array:
            buffer = buffer[1:]
        count = 0
        while limit is None or count < limit:
            buffer = buffer.lstrip()
            if array and buffer.startswith("]"):
                return
            if buffer.startswith(","):
                buffer = buffer[1:].lstrip()
            while True:
                try:
                    value, end = decoder.raw_decode(buffer)
                    break
                except json.JSONDecodeError as exc:
                    chunk = file.read(65536)
                    if not chunk:
                        if not buffer.strip() and not array:
                            return
                        raise ValueError(f"Invalid or truncated JSON in {path.name}") from exc
                    buffer = (buffer + chunk).lstrip()
                    if array and buffer.startswith("]"):
                        return
            if not isinstance(value, dict):
                raise ValueError(f"Expected an object in {path.name}")
            yield value
            count += 1
            buffer = buffer[end:]


def profile(roots: dict[str, Path], limit: int | None) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for source, groups in FILES.items():
        for group, paths in groups.items():
            fields: dict[str, Counter[str]] = defaultdict(Counter)
            count = 0
            for name in paths:
                for row in rows(roots[source] / name, limit):
                    count += 1
                    for key in FIELDS.intersection(row):
                        value = row[key]
                        kind = (
                            "null" if value is None else
                            "boolean" if isinstance(value, bool) else
                            "number" if isinstance(value, (int, float)) else
                            "object" if isinstance(value, dict) else
                            "array" if isinstance(value, list) else "string"
                        )
                        fields[key][kind] += 1
            result.setdefault(group, {})[source] = {
                "sample_count": count,
                "fields": {key: sorted(types) for key, types in sorted(fields.items())},
            }
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-export", type=Path, required=True, help="vRA API export directory")
    parser.add_argument("--table-export", type=Path, required=True, help="vRA database table export directory")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--sample-per-file", type=int)
    args = parser.parse_args()
    if args.sample_per_file is not None and args.sample_per_file < 1:
        parser.error("--sample-per-file must be positive")
    data = profile({"api_export": args.api_export, "table_export": args.table_export}, args.sample_per_file)
    args.output.write_text(json.dumps(data, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    print(f"Profiled {len(data)} object families; no source values copied.")


if __name__ == "__main__":
    main()
