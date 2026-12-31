"""Stable identities for the large, synthetic inventory (independent of lifecycle weights)."""

import os
from dataclasses import dataclass

from . import ids


def requested_profile() -> str:
    value = os.environ.get("MOCK_FIXTURE_PROFILE", "full")
    if value not in {"full", "small"}:
        raise ValueError("MOCK_FIXTURE_PROFILE must be full or small")
    return value


@dataclass(frozen=True)
class Design:
    """A catalog item: ``key`` is the readable mock name, ``id`` the vRA catalog item UUID."""

    key: str
    name: str
    kind: str
    blueprint_id: str
    workflow_id: str | None

    @property
    def id(self) -> str:
        return ids.catalog_item_id(self.key)

    @property
    def fixture_index(self) -> int | None:
        return int(self.key.rsplit("-", 1)[-1]) if self.key.startswith("fixture-") else None


def _designs() -> tuple[Design, ...]:
    result = []
    for i in range(1, 201):
        for kind in ("linux", "workflow"):
            key = f"fixture-{kind}-{i:03}"
            if kind == "workflow":
                result.append(Design(key, ids.label(f"Fixture {kind} {i:03}"), kind, ids.INLINE_BLUEPRINT, ids.vra_id("vro", key)))
            else:
                result.append(Design(key, ids.label(f"Fixture {kind} {i:03}"), kind, ids.blueprint_id(key), None))
    return tuple(result)


FIXTURE_DESIGNS = _designs()
