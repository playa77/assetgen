"""Domain exception hierarchy for AssetGen."""


class AssetGenError(Exception):
    """Base class for all AssetGen domain and service errors."""


class ValidationFailed(AssetGenError):
    """Raised when a value violates a format, syntax, or validation rule."""


class ConflictError(AssetGenError):
    """Raised when a precondition, such as an expected hash, no longer holds."""


class IntegrityError(AssetGenError):
    """Raised when stored data or a filesystem boundary fails integrity checks."""


class CapabilityError(AssetGenError):
    """Raised when a model cannot satisfy a required generation capability."""


class ApprovalError(AssetGenError):
    """Raised when an approval, revocation, or review operation is invalid."""


class SyncConflict(AssetGenError):
    """Raised when an external target conflicts with a synchronization plan."""
