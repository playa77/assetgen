"""Model capabilities, catalog caching, and provider contracts."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from assetgen.domain.errors import CapabilityError, ValidationFailed

RESOLUTION_TIERS: Mapping[str, int] = MappingProxyType(
    {
        "512": 512,
        "768": 768,
        "1K": 1024,
        "1.5K": 1536,
        "2K": 2048,
        "4K": 4096,
    }
)
MIN_LONG_EDGE_FOR_TIER = 1600
MAX_GENERATION_EDGE = 1920


def _freeze_json_value(name: str, value: Any) -> Any:
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValidationFailed(f"{name} must contain only finite numbers")
        return value
    if isinstance(value, Mapping):
        frozen: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValidationFailed(f"{name} keys must be strings")
            frozen[key] = _freeze_json_value(f"{name}.{key}", item)
        return MappingProxyType(frozen)
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_json_value(name, item) for item in value)
    raise ValidationFailed(f"{name} must contain only JSON-compatible values")


def _freeze_mapping(name: str, value: Any) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValidationFailed(f"{name} must be a mapping")
    frozen = _freeze_json_value(name, value)
    assert isinstance(frozen, Mapping)
    return frozen


def _thaw_json_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw_json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw_json_value(item) for item in value]
    return value


def _string_tuple(name: str, value: Any) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise ValidationFailed(f"{name} must be a sequence of strings")
    items = tuple(value)
    if any(not isinstance(item, str) for item in items):
        raise ValidationFailed(f"{name} must contain only strings")
    return items


@dataclass(frozen=True, slots=True)
class ModelCapabilities:
    """Declared model capability metadata from the image catalog.

    The raw ``supported_parameters`` mapping is preserved immutably so the
    preflight rules can distinguish an absent capability from a declared one
    with an empty value list. An empty mapping means the catalog entry lacks
    capability metadata and must be refused before a paid request.
    """

    supported_parameters: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        frozen = _freeze_mapping("supported_parameters", self.supported_parameters)
        object.__setattr__(self, "supported_parameters", frozen)

    @classmethod
    def from_supported_parameters(
        cls, supported_parameters: Mapping[str, Any] | None = None
    ) -> ModelCapabilities:
        if supported_parameters is None:
            return cls({})
        return cls(supported_parameters)

    @property
    def declared(self) -> bool:
        return bool(self.supported_parameters)

    def advertised(self, name: str) -> bool:
        if not isinstance(name, str):
            raise ValidationFailed("capability name must be a string")
        return name in self.supported_parameters

    def values(self, name: str) -> tuple[str, ...]:
        if not isinstance(name, str):
            raise ValidationFailed("capability name must be a string")
        capability = self.supported_parameters.get(name)
        if not isinstance(capability, Mapping):
            return ()
        raw = capability.get("values")
        if not isinstance(raw, (list, tuple)):
            return ()
        return tuple(item for item in raw if isinstance(item, str))

    @property
    def max_references(self) -> int:
        capability = self.supported_parameters.get("input_references")
        if not isinstance(capability, Mapping):
            return 0
        raw = capability.get("max")
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            return 0
        return raw


@dataclass(frozen=True, slots=True)
class ModelInfo:
    """One model entry from the live image catalog."""

    id: str
    name: str
    capabilities: ModelCapabilities
    input_modalities: tuple[str, ...] = ()
    output_modalities: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or self.id == "":
            raise ValidationFailed("model ID must be a non-empty string")
        if not isinstance(self.name, str):
            raise ValidationFailed("model name must be a string")
        if not isinstance(self.capabilities, ModelCapabilities):
            raise ValidationFailed("capabilities must be a ModelCapabilities value")
        input_modalities = _string_tuple("input_modalities", self.input_modalities)
        output_modalities = _string_tuple("output_modalities", self.output_modalities)
        object.__setattr__(self, "input_modalities", input_modalities)
        object.__setattr__(self, "output_modalities", output_modalities)

    @classmethod
    def from_catalog_entry(cls, entry: Mapping[str, Any]) -> ModelInfo:
        """Build a model record from one OpenRouter catalog object."""

        if not isinstance(entry, Mapping):
            raise ValidationFailed("catalog entry must be a mapping")
        model_id = entry.get("id")
        if not isinstance(model_id, str) or model_id == "":
            raise ValidationFailed("catalog entry requires a non-empty string id")
        raw_name = entry.get("name")
        name = raw_name if isinstance(raw_name, str) else ""
        raw_architecture = entry.get("architecture")
        architecture = raw_architecture if isinstance(raw_architecture, Mapping) else {}
        raw_inputs = architecture.get("input_modalities")
        raw_outputs = architecture.get("output_modalities")
        input_modalities = (
            _string_tuple("input_modalities", raw_inputs)
            if raw_inputs is not None
            else ()
        )
        output_modalities = (
            _string_tuple("output_modalities", raw_outputs)
            if raw_outputs is not None
            else ()
        )
        raw_supported = entry.get("supported_parameters")
        supported = raw_supported if isinstance(raw_supported, Mapping) else {}
        return cls(
            id=model_id,
            name=name,
            capabilities=ModelCapabilities.from_supported_parameters(supported),
            input_modalities=input_modalities,
            output_modalities=output_modalities,
        )


@dataclass(frozen=True, slots=True)
class ProviderImage:
    """One image returned by a provider."""

    data: bytes
    media_type: str

    def __post_init__(self) -> None:
        if not isinstance(self.data, bytes):
            raise ValidationFailed("provider image data must be bytes")
        if not isinstance(self.media_type, str) or self.media_type == "":
            raise ValidationFailed("provider image media_type must be a non-empty string")


@dataclass(frozen=True, slots=True)
class ProviderResult:
    """Normalized provider response, including optional known cost."""

    images: tuple[ProviderImage, ...]
    cost_usd: Decimal | None
    elapsed_s: float

    def __post_init__(self) -> None:
        if isinstance(self.images, (str, bytes)) or not isinstance(self.images, Iterable):
            raise ValidationFailed("provider result images must be a sequence")
        images = tuple(self.images)
        if any(not isinstance(image, ProviderImage) for image in images):
            raise ValidationFailed("provider result images must be ProviderImage values")
        if self.cost_usd is not None:
            if not isinstance(self.cost_usd, Decimal):
                raise ValidationFailed("provider result cost_usd must be a Decimal or None")
            if not self.cost_usd.is_finite() or self.cost_usd < 0:
                raise ValidationFailed("provider result cost_usd must be finite and non-negative")
        if (
            isinstance(self.elapsed_s, bool)
            or not isinstance(self.elapsed_s, (int, float))
            or not math.isfinite(float(self.elapsed_s))
            or self.elapsed_s < 0
        ):
            raise ValidationFailed("provider result elapsed_s must be a finite non-negative number")
        object.__setattr__(self, "images", images)
        object.__setattr__(self, "elapsed_s", float(self.elapsed_s))


@dataclass(frozen=True, slots=True)
class ProviderRequest:
    """Transport-neutral request handed to an image provider."""

    model: str
    prompt: str
    image_config: Mapping[str, Any] = field(default_factory=dict)
    input_references: tuple[str, ...] = ()
    n: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.model, str) or self.model == "":
            raise ValidationFailed("provider request model must be a non-empty string")
        if not isinstance(self.prompt, str):
            raise ValidationFailed("provider request prompt must be a string")
        image_config = _freeze_mapping("image_config", self.image_config)
        reserved = {"model", "prompt", "n", "input_references"}
        conflicts = sorted(key for key in image_config if key in reserved)
        if conflicts:
            raise ValidationFailed(
                "image_config must not override reserved request keys: "
                + ", ".join(conflicts)
            )
        input_references = _string_tuple(
            "input_references", self.input_references
        )
        if isinstance(self.n, bool) or not isinstance(self.n, int) or self.n != 1:
            raise ValidationFailed("provider request n must always be 1")
        object.__setattr__(self, "image_config", image_config)
        object.__setattr__(self, "input_references", input_references)

    def to_payload(self) -> dict[str, Any]:
        """Return the OpenRouter Images API wire payload for this request."""

        payload: dict[str, Any] = {
            "model": self.model,
            "prompt": self.prompt,
            "n": self.n,
        }
        for key, value in self.image_config.items():
            payload[key] = _thaw_json_value(value)
        if self.input_references:
            payload["input_references"] = [
                {"type": "image_url", "image_url": {"url": url}}
                for url in self.input_references
            ]
        return payload


@runtime_checkable
class ImageProvider(Protocol):
    """Version-one image provider boundary."""

    def list_models(self) -> tuple[ModelInfo, ...]:
        ...

    def generate(self, request: ProviderRequest) -> ProviderResult:
        ...


class ModelCatalog:
    """Session-scoped catalog cache: one provider fetch unless refreshed."""

    def __init__(self, provider: ImageProvider) -> None:
        if provider is None:
            raise ValidationFailed("model catalog requires a provider")
        self._provider = provider
        self._models: tuple[ModelInfo, ...] | None = None

    @property
    def is_loaded(self) -> bool:
        return self._models is not None

    def models(self, refresh: bool = False) -> tuple[ModelInfo, ...]:
        if not isinstance(refresh, bool):
            raise ValidationFailed("refresh must be a boolean")
        if refresh or self._models is None:
            fetched = self._provider.list_models()
            if isinstance(fetched, (str, bytes)) or not isinstance(fetched, Iterable):
                raise ValidationFailed(
                    "provider list_models must return a sequence of ModelInfo"
                )
            models = tuple(fetched)
            if any(not isinstance(model, ModelInfo) for model in models):
                raise ValidationFailed(
                    "provider list_models must return only ModelInfo values"
                )
            self._models = models
        return self._models

    def require(self, model_id: str) -> ModelInfo:
        """Return a catalog model or refuse missing/malformed capabilities."""

        if not isinstance(model_id, str) or model_id == "":
            raise ValidationFailed("model_id must be a non-empty string")
        message = (
            f"{model_id} is not in the OpenRouter image catalog or lists no "
            "capabilities."
        )
        for model in self.models():
            if model.id == model_id:
                if not model.capabilities.declared:
                    raise CapabilityError(message)
                return model
        raise CapabilityError(message)
