"""Validated configuration for the synthetic vRA lifecycle."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .enums import CatalogItem

CATALOG_KINDS = {
    CatalogItem.LINUX_RHEL.value: "linux",
    CatalogItem.LINUX_UBUNTU.value: "linux",
    CatalogItem.LINUX_DEBIAN.value: "linux",
    CatalogItem.WINDOWS_2019.value: "windows",
    CatalogItem.WINDOWS_2022.value: "windows",
    CatalogItem.WORKFLOW.value: "workflow",
}


class Day2Action(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    effect: Literal["resize", "power_on", "power_off", "snapshot", "workflow_update", "workflow_execute"]
    weight: int = Field(ge=0, le=100)


class Catalog(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    kind: Literal["linux", "windows", "workflow"]
    create: int = Field(ge=0, le=100)
    update: int = Field(ge=0, le=100)
    delete: int = Field(ge=0, le=100)
    day2: list[Day2Action] = Field(min_length=2)

    @model_validator(mode="after")
    def validate_actions(self) -> "Catalog":
        if CATALOG_KINDS.get(self.id) != self.kind:
            raise ValueError(f"{self.id}: unsupported catalog ID or kind")
        if sum(action.weight for action in self.day2) != 100:
            raise ValueError(f"{self.id}: day2 weights must total 100")
        if len({action.name for action in self.day2}) != len(self.day2):
            raise ValueError(f"{self.id}: day2 action names must be unique")
        workflow_effects = {"workflow_update", "workflow_execute"}
        if any((action.effect in workflow_effects) != (self.kind == "workflow") for action in self.day2):
            raise ValueError(f"{self.id}: day2 effect is incompatible with catalog kind")
        return self


class SimulationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    poll_seconds: float = Field(gt=0)
    event_interval_seconds: float = Field(gt=0)
    pending_seconds: float = Field(gt=0)
    inprogress_seconds: float = Field(gt=0)
    failure_percent: int = Field(ge=0, le=100)
    # vRO workflows, actions, resources and categories change at this pace; null disables the changes.
    vro_change_interval_seconds: Optional[float] = Field(300, gt=0)
    vro_changes_per_event: int = Field(1, ge=1, le=50)
    operations: dict[Literal["create", "update", "delete"], int]
    catalogs: list[Catalog] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_distributions(self) -> "SimulationConfig":
        if set(self.operations) != {"create", "update", "delete"}:
            raise ValueError("operations must define create, update and delete")
        if any(weight < 0 or weight > 100 for weight in self.operations.values()) or sum(self.operations.values()) != 100:
            raise ValueError("operation weights must total 100")
        if len({catalog.id for catalog in self.catalogs}) != len(self.catalogs):
            raise ValueError("catalog IDs must be unique")
        for operation in self.operations:
            if sum(getattr(catalog, operation) for catalog in self.catalogs) != 100:
                raise ValueError(f"{operation} catalog weights must total 100")
        return self


def load_config() -> SimulationConfig:
    path = Path(os.environ.get("MOCK_SIMULATION_CONFIG", Path(__file__).with_name("simulation.json")))
    with path.open(encoding="utf-8") as file:
        config = SimulationConfig.model_validate(json.load(file))
    override = os.environ.get("MOCK_SIMULATION_ENABLED")
    if override is not None:
        if override.lower() not in {"true", "false"}:
            raise ValueError("MOCK_SIMULATION_ENABLED must be true or false")
        config.enabled = override.lower() == "true"
    return config
