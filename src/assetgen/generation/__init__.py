"""Qt-independent model capabilities, references, and generation preflight."""

from .models import (
    MAX_GENERATION_EDGE,
    MIN_LONG_EDGE_FOR_TIER,
    RESOLUTION_TIERS,
    ImageProvider,
    ModelCapabilities,
    ModelCatalog,
    ModelInfo,
    ProviderImage,
    ProviderRequest,
    ProviderResult,
)
from .preflight import (
    PreflightIssue,
    PreflightResult,
    PreflightService,
    PreparedPayload,
)
from .references import (
    ReferenceImage,
    ReferenceIssue,
    ReferenceLoader,
    ReferenceResolution,
)

__all__ = [
    "MAX_GENERATION_EDGE",
    "MIN_LONG_EDGE_FOR_TIER",
    "RESOLUTION_TIERS",
    "ImageProvider",
    "ModelCapabilities",
    "ModelCatalog",
    "ModelInfo",
    "PreflightIssue",
    "PreflightResult",
    "PreflightService",
    "PreparedPayload",
    "ProviderImage",
    "ProviderRequest",
    "ProviderResult",
    "ReferenceImage",
    "ReferenceIssue",
    "ReferenceLoader",
    "ReferenceResolution",
]
