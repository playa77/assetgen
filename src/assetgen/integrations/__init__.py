"""Generic export, target links, and rollback-safe synchronization primitives."""

from assetgen.domain.errors import SyncConflict
from assetgen.integrations.base import (
    SyncAction,
    SyncActionKind,
    SyncConflictDetail,
    SyncConfirmation,
    SyncPlan,
    SyncReport,
    TargetLink,
    TargetTransaction,
    resolve_target_path,
    restore_file_bytes,
)
from assetgen.integrations.generic import (
    GENERIC_FOLDER_ADAPTER_ID,
    GenericFolderExporter,
    ZipExportEntry,
    ZipExportResult,
)
from assetgen.integrations.targets import TargetService, target_fingerprint

__all__ = [
    "GENERIC_FOLDER_ADAPTER_ID",
    "GenericFolderExporter",
    "SyncAction",
    "SyncActionKind",
    "SyncConflict",
    "SyncConflictDetail",
    "SyncConfirmation",
    "SyncPlan",
    "SyncReport",
    "TargetLink",
    "TargetService",
    "TargetTransaction",
    "ZipExportEntry",
    "ZipExportResult",
    "resolve_target_path",
    "restore_file_bytes",
    "target_fingerprint",
]
