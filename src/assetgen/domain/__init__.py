"""Qt-independent AssetGen domain model and errors."""

from .errors import (
    ApprovalError,
    AssetGenError,
    CapabilityError,
    ConflictError,
    IntegrityError,
    SyncConflict,
    ValidationFailed,
)
from .models import (
    Alpha,
    AssetDefinition,
    Diagnostic,
    GroupDefinition,
    ImageFormat,
    OutputSpec,
    parse_aspect,
    parse_size,
    validate_asset_id,
    validate_destination,
)

__all__ = [
    "Alpha",
    "ApprovalError",
    "AssetDefinition",
    "AssetGenError",
    "CapabilityError",
    "ConflictError",
    "Diagnostic",
    "GroupDefinition",
    "ImageFormat",
    "IntegrityError",
    "OutputSpec",
    "SyncConflict",
    "ValidationFailed",
    "parse_aspect",
    "parse_size",
    "validate_asset_id",
    "validate_destination",
]
