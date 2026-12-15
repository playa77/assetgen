"""Capability-aware generation preflight with deterministic request hashing."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from assetgen.domain.errors import CapabilityError, ValidationFailed
from assetgen.domain.models import Alpha, AssetDefinition
from assetgen.generation.models import (
    MAX_GENERATION_EDGE,
    MIN_LONG_EDGE_FOR_TIER,
    RESOLUTION_TIERS,
    ModelCapabilities,
    ModelInfo,
    ProviderRequest,
    _freeze_mapping,
)
from assetgen.generation.references import (
    ReferenceImage,
    ReferenceResolution,
)


def _warning(code: str, message: str) -> PreflightIssue:
    return PreflightIssue(
        code=code, message=message, requires_acknowledgement=True
    )


def _block(code: str, message: str) -> PreflightIssue:
    return PreflightIssue(
        code=code, message=message, requires_acknowledgement=False
    )


@dataclass(frozen=True, slots=True)
class PreflightIssue:
    """One warning or hard block discovered by preflight."""

    code: str
    message: str
    requires_acknowledgement: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.code, str) or self.code == "":
            raise ValidationFailed("preflight issue code must be a non-empty string")
        if not isinstance(self.message, str) or self.message == "":
            raise ValidationFailed("preflight issue message must be a non-empty string")
        if not isinstance(self.requires_acknowledgement, bool):
            raise ValidationFailed("requires_acknowledgement must be a boolean")


@dataclass(frozen=True, slots=True)
class PreparedPayload(Mapping[str, Any]):
    """Immutable payload prepared for one confirmed generation call.

    Mapping access (``result.payload["image_config"]``) exposes the normalized
    payload shape, while ``to_provider_request()`` converts it into the
    transport-neutral record consumed by an ``ImageProvider``.
    """

    model: str
    prompt: str
    image_config: Mapping[str, Any] = field(default_factory=dict)
    references: tuple[ReferenceImage, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.model, str) or self.model == "":
            raise ValidationFailed("prepared payload model must be a non-empty string")
        if not isinstance(self.prompt, str):
            raise ValidationFailed("prepared payload prompt must be a string")
        image_config = _freeze_mapping("image_config", self.image_config)
        if isinstance(self.references, (str, bytes)) or not isinstance(
            self.references, Iterable
        ):
            raise ValidationFailed("prepared payload references must be a sequence")
        references = tuple(self.references)
        if any(not isinstance(ref, ReferenceImage) for ref in references):
            raise ValidationFailed(
                "prepared payload references must be ReferenceImage values"
            )
        object.__setattr__(self, "image_config", image_config)
        object.__setattr__(self, "references", references)

    @property
    def n(self) -> int:
        return 1

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "model": self.model,
            "prompt": self.prompt,
            "n": 1,
            "image_config": {
                key: value for key, value in self.image_config.items()
            },
        }
        if self.references:
            result["input_references"] = [
                {
                    "type": "image_url",
                    "image_url": {"url": reference.data_url},
                }
                for reference in self.references
            ]
        return result

    def to_provider_request(self) -> ProviderRequest:
        return ProviderRequest(
            model=self.model,
            prompt=self.prompt,
            image_config=self.image_config,
            input_references=tuple(
                reference.data_url for reference in self.references
            ),
        )

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def __iter__(self):
        return iter(self.to_dict())

    def __len__(self) -> int:
        return len(self.to_dict())


@dataclass(frozen=True, slots=True)
class PreflightResult:
    """Exact prepared request, capability warnings, and hard blocks."""

    asset_id: str
    model_id: str
    prompt: str
    payload: PreparedPayload
    warnings: tuple[PreflightIssue, ...] = ()
    blocks: tuple[PreflightIssue, ...] = ()
    references: tuple[ReferenceImage, ...] = ()
    missing_references: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.asset_id, str) or self.asset_id == "":
            raise ValidationFailed("preflight asset_id must be a non-empty string")
        if not isinstance(self.model_id, str) or self.model_id == "":
            raise ValidationFailed("preflight model_id must be a non-empty string")
        if not isinstance(self.prompt, str):
            raise ValidationFailed("preflight prompt must be a string")
        if not isinstance(self.payload, PreparedPayload):
            raise ValidationFailed("preflight payload must be a PreparedPayload")
        for name, value, expected in (
            ("warnings", self.warnings, PreflightIssue),
            ("blocks", self.blocks, PreflightIssue),
            ("references", self.references, ReferenceImage),
        ):
            if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
                raise ValidationFailed(f"preflight {name} must be a sequence")
            items = tuple(value)
            if any(not isinstance(item, expected) for item in items):
                raise ValidationFailed(
                    f"preflight {name} must contain only {expected.__name__} values"
                )
            object.__setattr__(self, name, items)
        if isinstance(self.missing_references, (str, bytes)) or not isinstance(
            self.missing_references, Iterable
        ):
            raise ValidationFailed("preflight missing_references must be a sequence")
        missing = tuple(self.missing_references)
        if any(not isinstance(asset_id, str) for asset_id in missing):
            raise ValidationFailed(
                "preflight missing_references must contain strings"
            )
        object.__setattr__(self, "missing_references", missing)

    @property
    def is_blocked(self) -> bool:
        return bool(self.blocks)

    @property
    def requires_acknowledgement(self) -> bool:
        return bool(self.warnings)

    def request_hash(self) -> str:
        """Deterministic hash of the exact prepared request and preflight state."""

        canonical = {
            "asset_id": self.asset_id,
            "model_id": self.model_id,
            "prompt": self.prompt,
            "payload": self.payload.to_dict(),
            "references": [
                {
                    "asset_id": reference.asset_id,
                    "media_type": reference.media_type,
                    "data_url": reference.data_url,
                    "sha256": reference.sha256,
                    "export_path": reference.export_path,
                    "suffix_media_type": reference.suffix_media_type,
                }
                for reference in self.references
            ],
            "warnings": [
                {
                    "code": warning.code,
                    "message": warning.message,
                    "requires_acknowledgement": warning.requires_acknowledgement,
                }
                for warning in self.warnings
            ],
            "blocks": [
                {
                    "code": block.code,
                    "message": block.message,
                    "requires_acknowledgement": block.requires_acknowledgement,
                }
                for block in self.blocks
            ],
            "missing_references": list(self.missing_references),
        }
        encoded = json.dumps(
            canonical,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


def _normalize_references(
    references: ReferenceResolution | Iterable[ReferenceImage] | None,
) -> tuple[tuple[ReferenceImage, ...], tuple[str, ...]]:
    if references is None:
        return (), ()
    if isinstance(references, ReferenceResolution):
        return references.attached, references.missing
    if isinstance(references, (str, bytes)) or not isinstance(references, Iterable):
        raise ValidationFailed(
            "references must be a ReferenceResolution or ReferenceImage sequence"
        )
    items = tuple(references)
    if any(not isinstance(item, ReferenceImage) for item in items):
        raise ValidationFailed(
            "references must contain only ReferenceImage values"
        )
    return items, ()


class PreflightService:
    """Build capability-aware, deterministic generation requests."""

    def build(
        self,
        model: ModelInfo,
        asset: AssetDefinition,
        prompt: str,
        references: ReferenceResolution | Iterable[ReferenceImage] | None = (),
    ) -> PreflightResult:
        if not isinstance(model, ModelInfo):
            raise ValidationFailed("model must be a ModelInfo")
        if not isinstance(asset, AssetDefinition):
            raise ValidationFailed("asset must be an AssetDefinition")
        if not isinstance(prompt, str):
            raise ValidationFailed("prompt must be a string")
        if not model.capabilities.declared:
            raise CapabilityError(
                f"{model.id} is not in the OpenRouter image catalog or lists no "
                "capabilities."
            )

        refs, missing = _normalize_references(references)
        capabilities = model.capabilities
        warnings: list[PreflightIssue] = []
        blocks: list[PreflightIssue] = []
        image_config: dict[str, Any] = {}

        if capabilities.advertised("output_format"):
            if "png" in capabilities.values("output_format"):
                image_config["output_format"] = "png"
            else:
                blocks.append(
                    _block(
                        "output_format_png_unsupported",
                        "Selected model does not support PNG output.",
                    )
                )
        else:
            warnings.append(
                _warning(
                    "output_format_omitted",
                    "model does not list output_format support; omitted; rely on "
                    "response media validation",
                )
            )

        requested_background = (
            "transparent"
            if asset.output.alpha is Alpha.TRANSPARENT
            else "opaque"
        )
        if capabilities.advertised("background"):
            if requested_background in capabilities.values("background"):
                image_config["background"] = requested_background
            else:
                blocks.append(
                    _block(
                        "background_unavailable",
                        f"Selected model does not support "
                        f"{requested_background} backgrounds.",
                    )
                )
        elif asset.output.alpha is Alpha.TRANSPARENT:
            warnings.append(
                _warning(
                    "missing_transparency_control",
                    "model has no transparency control; verify real alpha and "
                    "prepare alpha cleanup before approval",
                )
            )

        aspect = f"{asset.output.aspect[0]}:{asset.output.aspect[1]}"
        if capabilities.advertised("aspect_ratio"):
            ratios = capabilities.values("aspect_ratio")
            if aspect in ratios:
                image_config["aspect_ratio"] = aspect
            elif "auto" in ratios:
                image_config["aspect_ratio"] = "auto"
                warnings.append(
                    _warning(
                        "aspect_ratio_auto_substitution",
                        f"{aspect} is not a model aspect-ratio preset; using auto "
                        "with the unchanged prompt. Verify composition and prepare "
                        "the exact export without stretching.",
                    )
                )
            else:
                blocks.append(
                    _block(
                        "aspect_ratio_unavailable",
                        f"Selected model does not support aspect ratio {aspect}.",
                    )
                )
        else:
            warnings.append(
                _warning(
                    "aspect_ratio_omitted",
                    "model does not list aspect_ratio support; omitted",
                )
            )

        target = asset.output.source_size or asset.output.size
        capped_long_edge = min(max(target), MAX_GENERATION_EDGE)
        if capabilities.advertised("resolution") and (
            capped_long_edge >= MIN_LONG_EDGE_FOR_TIER
        ):
            tier_values = capabilities.values("resolution")
            tiers = sorted(
                (RESOLUTION_TIERS[name], name)
                for name in tier_values
                if name in RESOLUTION_TIERS and name != "4K"
            )
            if not tiers:
                if "4K" in tier_values:
                    warnings.append(
                        _warning(
                            "resolution_unavailable",
                            "model offers only 4K resolution; 4K is never "
                            "requested; resolution omitted; verify actual "
                            "dimensions and prepare an export",
                        )
                    )
            else:
                chosen_pixels, tier = tiers[-1]
                for pixels, name in tiers:
                    if pixels >= capped_long_edge:
                        chosen_pixels, tier = pixels, name
                        break
                image_config["resolution"] = tier
                if chosen_pixels < capped_long_edge:
                    warnings.append(
                        _warning(
                            "resolution_below_target",
                            f"requested size exceeds model's {tier} resolution "
                            "tier; verify actual dimensions and prepare an export",
                        )
                    )

        included_refs: tuple[ReferenceImage, ...]
        if len(refs) > capabilities.max_references:
            limit = capabilities.max_references
            blocks.append(
                _block(
                    "reference_limit_exceeded",
                    f"Selected model accepts at most {limit} references; "
                    f"{len(refs)} supplied.",
                )
            )
            included_refs = ()
        else:
            included_refs = refs

        if missing:
            warnings.append(
                _warning(
                    "missing_references",
                    "missing approved references: " + ", ".join(missing),
                )
            )

        payload = PreparedPayload(
            model=model.id,
            prompt=prompt,
            image_config=MappingProxyType(dict(image_config)),
            references=included_refs,
        )
        return PreflightResult(
            asset_id=asset.id,
            model_id=model.id,
            prompt=prompt,
            payload=payload,
            warnings=tuple(warnings),
            blocks=tuple(blocks),
            references=included_refs,
            missing_references=missing,
        )
