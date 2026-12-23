"""Atomic local project storage, locking, paths, events, prompts, and settings."""

from assetgen.project.atomic import (
    atomic_write_bytes,
    atomic_write_text,
    safe_join,
    sha256_file,
)
from assetgen.project.events import (
    EventLog,
    EventRecoveryReport,
    QuarantinedEvent,
)
from assetgen.project.factory import create_project_from_inventory_text
from assetgen.project.inventory import InventoryService
from assetgen.project.lock import ProjectLock
from assetgen.project.paths import ProjectPaths
from assetgen.project.secrets import CredentialService
from assetgen.project.settings import AppSettings
from assetgen.project.store import ProjectStore
from assetgen.project.templates import (
    TemplateDefinition,
    TemplateManifest,
    TemplateService,
)
from assetgen.project.working import WorkingRepository

__all__ = [
    "AppSettings",
    "CredentialService",
    "EventLog",
    "EventRecoveryReport",
    "InventoryService",
    "ProjectLock",
    "ProjectPaths",
    "ProjectStore",
    "QuarantinedEvent",
    "TemplateDefinition",
    "TemplateManifest",
    "TemplateService",
    "WorkingRepository",
    "atomic_write_bytes",
    "atomic_write_text",
    "create_project_from_inventory_text",
    "safe_join",
    "sha256_file",
]
