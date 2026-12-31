"""Identifier formats of the real vRA and vRO APIs.

Values are synthetic but keep the shape of the source objects: lowercase UUIDs for almost
every vRA/vRO object, 32 hexadecimal characters for vRO categories, packages and tasks,
40 hexadecimal characters for image mappings and vSphere managed object references
(``Datacenter:datacenter-N``) for external ids. Seeds are deterministic (``uuid5``) so that
a fixture keeps its identities; objects created at runtime receive random UUIDs.

``MOCK_INSTANCE_REF`` gives each simulator instance its own identities, organization, visible
names and random draws; empty, the data is the reference dataset.
"""

from __future__ import annotations

import hashlib
import os
import re
from uuid import NAMESPACE_URL, uuid4, uuid5

INLINE_BLUEPRINT = "inline-blueprint"  # blueprintId of deployments requested from a vRO workflow item
_SITE_MOREF = {"siteA": 3, "siteB": 1021}


def _instance_ref() -> str:
    value = os.environ.get("MOCK_INSTANCE_REF", "").strip()
    if value and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,15}", value):
        raise ValueError("MOCK_INSTANCE_REF must be 1 to 16 letters, digits, '-' or '_', starting with a letter or digit")
    return value


INSTANCE_REF = _instance_ref()
_PREFIX = f"vcfa-mock/{INSTANCE_REF}" if INSTANCE_REF else "vcfa-mock"


def _name(kind: str, key: object) -> str:
    return f"{_PREFIX}/{kind}/{key}"


def label(name: str) -> str:
    """Visible name of a generated object, prefixed by the instance reference."""
    return f"{INSTANCE_REF}-{name}" if INSTANCE_REF else name


def random_seed(default: int | str) -> int | str:
    """Seed of a fixture draw: ``default`` for the reference dataset, else bound to the instance."""
    return f"{_PREFIX}/seed/{default}" if INSTANCE_REF else default


def vra_id(kind: str, key: object = "") -> str:
    return str(uuid5(NAMESPACE_URL, _name(kind, key)))


def vro_hex_id(kind: str, key: object = "") -> str:
    return uuid5(NAMESPACE_URL, _name(kind, key)).hex


def sha1_id(kind: str, key: object = "") -> str:
    return hashlib.sha1(_name(kind, key).encode()).hexdigest()


def new_id() -> str:
    return str(uuid4())


ORG_ID = vra_id("org", "acme")
ICON_ID = vra_id("icon", "catalog")


def catalog_item_id(key: str) -> str:
    return vra_id("catalog-item", key)


def blueprint_id(key: str) -> str:
    return vra_id("blueprint", key)


def form_id(key: str) -> str:
    return vra_id("form", key)


def project_id(index: int) -> str:
    return vra_id("project", index)


def deployment_id(index: int) -> str:
    return vra_id("deployment", index)


def resource_id(index: int) -> str:
    return vra_id("resource", index)


def request_id(index: int) -> str:
    return vra_id("request", index)


def cloud_account_id(site: str) -> str:
    return vra_id("cloud-account", site)


def region_id(site: str) -> str:
    return vra_id("region", site)


def zone_id(site: str) -> str:
    return vra_id("zone", site)


def moref(site: str, offset: int) -> int:
    """Number of a vSphere managed object of the site (``dvportgroup-N``, ``dvs-N``)."""
    return _SITE_MOREF[site] * 100 + offset


def external_region_id(site: str) -> str:
    return f"Datacenter:datacenter-{_SITE_MOREF[site]}"
