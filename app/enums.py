"""Enumérations extraites des fichiers sources VRA.

Chaque enum correspond à un champ observé dans les données sources.
Toutes les occurrences acme (valeurs ET clés de propriétés) sont remplacées par ACME.
Ex : acme.userId → ACME.userId, acme.Managed → ACME.Managed, Filiale: "acme" → "ACME".
"""

from enum import Enum


class DeploymentStatus(str, Enum):
    CREATE_SUCCESSFUL = "CREATE_SUCCESSFUL"
    CREATE_INPROGRESS = "CREATE_INPROGRESS"
    CREATE_FAILED = "CREATE_FAILED"
    UPDATE_SUCCESSFUL = "UPDATE_SUCCESSFUL"
    UPDATE_INPROGRESS = "UPDATE_INPROGRESS"
    UPDATE_FAILED = "UPDATE_FAILED"
    DELETE_SUCCESSFUL = "DELETE_SUCCESSFUL"
    DELETE_INPROGRESS = "DELETE_INPROGRESS"
    DELETE_FAILED = "DELETE_FAILED"


class RequestStatus(str, Enum):
    SUCCESSFUL = "SUCCESSFUL"
    INPROGRESS = "INPROGRESS"
    FAILED = "FAILED"
    PENDING = "PENDING"
    CANCELLED = "CANCELLED"


class RequestName(str, Enum):
    CREATE = "Create"
    DELETE = "Delete"
    UPDATE = "Update"
    POWER_ON = "PowerOn"
    POWER_OFF = "PowerOff"
    SNAPSHOT = "Snapshot"
    EXECUTE = "Execute"


class ResourceType(str, Enum):
    VSPHERE_MACHINE = "Cloud.vSphere.Machine"
    VSPHERE_DISK = "Cloud.vSphere.Disk"
    VSPHERE_NETWORK = "Cloud.vSphere.Network"
    VSPHERE_SNAPSHOT = "Cloud.vSphere.Snapshot"
    CUSTOM_WORKFLOW = "Custom.Workflow"


class ResourceSyncStatus(str, Enum):
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    STALE = "STALE"
    MISSING = "MISSING"


class ResourceOrigin(str, Enum):
    DEPLOYED = "DEPLOYED"
    DISCOVERED = "DISCOVERED"


class OwnerType(str, Enum):
    USER = "USER"
    SERVICE = "SERVICE"


class PlacementPolicy(str, Enum):
    DEFAULT = "DEFAULT"
    SPREAD = "SPREAD"
    BINPACK = "BINPACK"


class Environment(str, Enum):
    DEV = "dev"
    SANDBOX = "sandbox"
    PREPROD = "preprod"
    PROD = "prod"
    siteA = "siteA"
    siteB = "siteB"


class Site(str, Enum):
    """Noms de site simplifies pour les simulations."""
    A = "siteA"
    B = "siteB"


class OsImage(str, Enum):
    RHEL_7 = "Linux - RHEL 7.9 - N3"
    RHEL_8 = "Linux - RHEL 8.9 - N3"
    RHEL_9_4 = "Linux - RHEL 9.4 - N3"
    RHEL_9_6 = "Linux - RHEL 9.6 - N3"
    UBUNTU_22 = "Linux - Ubuntu 22.04"
    DEBIAN_12 = "Linux - Debian 12"
    WINDOWS_2019 = "Windows - Windows Server 2019 - N3"
    WINDOWS_2022 = "Windows - Windows Server 2022 - N3"


class StorageType(str, Enum):
    CLASSIC = "classic"
    PREMIUM = "premium"


class BackupType(str, Enum):
    SANS = "sans"
    STANDARD = "standard"
    PREMIUM = "premium"


class NetworkOption(str, Enum):
    SANS = "sans"
    PRIVE = "prive"
    PUBLIC = "public"


class CatalogItem(str, Enum):
    """Catalogue items disponibles pour le mock. Redhat groupe en priorité."""
    REDHAT_GROUPE = "redhat-groupe"
    WINDOWS_GROUPE = "windows-groupe"
    LINUX_RHEL = "linux-rhel"
    LINUX_UBUNTU = "linux-ubuntu"
    LINUX_DEBIAN = "linux-debian"
    WINDOWS_2019 = "windows-2019"
    WINDOWS_2022 = "windows-2022"
    WORKFLOW = "workflow-xaas"
