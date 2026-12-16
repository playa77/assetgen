"""Approved-reference resolution from the active set's project exports."""

from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import dataclass
from typing import Iterable

from assetgen.domain.errors import IntegrityError, ValidationFailed
from assetgen.domain.models import validate_asset_id
from assetgen.domain.project import validate_set_id
from assetgen.project.atomic import safe_join
from assetgen.project.inventory import InventoryService
from assetgen.project.store import ProjectStore

MEDIA_TYPES = {
    ".png": "image/png",
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def signature_media_type(content: bytes) -> str | None:
    """Return the media type from a PNG, JPEG, or WebP byte signature."""

    if content[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if content[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    return None


@dataclass(frozen=True, slots=True)
class ReferenceImage:
    """One verified approved reference ready for data-URL attachment."""

    asset_id: str
    media_type: str
    data_url: str
    sha256: str
    export_path: str
    suffix_media_type: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "asset_id", validate_asset_id(self.asset_id))
        if not isinstance(self.media_type, str) or self.media_type == "":
            raise ValidationFailed("reference media_type must be a non-empty string")
        if not isinstance(self.data_url, str) or self.data_url == "":
            raise ValidationFailed("reference data_url must be a non-empty string")
        if not isinstance(self.sha256, str) or _SHA256_RE.fullmatch(self.sha256) is None:
            raise ValidationFailed(
                "reference sha256 must be a lowercase 64-character SHA-256 digest"
            )
        if not isinstance(self.export_path, str) or self.export_path == "":
            raise ValidationFailed("reference export_path must be a non-empty string")
        if self.suffix_media_type is not None and not isinstance(
            self.suffix_media_type, str
        ):
            raise ValidationFailed("reference suffix_media_type must be a string or None")

    @property
    def media_type_mismatch(self) -> bool:
        return (
            self.suffix_media_type is not None
            and self.suffix_media_type != self.media_type
        )


@dataclass(frozen=True, slots=True)
class ReferenceIssue:
    """A missing, refused, or noted reference condition."""

    asset_id: str
    code: str
    message: str

    def __post_init__(self) -> None:
        if not isinstance(self.asset_id, str) or self.asset_id == "":
            raise ValidationFailed("reference issue asset_id must be a non-empty string")
        if not isinstance(self.code, str) or self.code == "":
            raise ValidationFailed("reference issue code must be a non-empty string")
        if not isinstance(self.message, str) or self.message == "":
            raise ValidationFailed("reference issue message must be a non-empty string")


@dataclass(frozen=True, slots=True)
class ReferenceResolution:
    """Approved references attached for one asset, plus missing/refused ones."""

    attached: tuple[ReferenceImage, ...] = ()
    missing: tuple[str, ...] = ()
    issues: tuple[ReferenceIssue, ...] = ()

    def __post_init__(self) -> None:
        if isinstance(self.attached, (str, bytes)) or not isinstance(
            self.attached, Iterable
        ):
            raise ValidationFailed("attached references must be a sequence")
        attached = tuple(self.attached)
        if any(not isinstance(image, ReferenceImage) for image in attached):
            raise ValidationFailed("attached references must be ReferenceImage values")
        if isinstance(self.missing, (str, bytes)) or not isinstance(
            self.missing, Iterable
        ):
            raise ValidationFailed("missing references must be a sequence of asset IDs")
        missing = tuple(self.missing)
        if any(not isinstance(asset_id, str) for asset_id in missing):
            raise ValidationFailed("missing references must contain only strings")
        if isinstance(self.issues, (str, bytes)) or not isinstance(self.issues, Iterable):
            raise ValidationFailed("reference issues must be a sequence")
        issues = tuple(self.issues)
        if any(not isinstance(issue, ReferenceIssue) for issue in issues):
            raise ValidationFailed("reference issues must be ReferenceIssue values")
        object.__setattr__(self, "attached", attached)
        object.__setattr__(self, "missing", missing)
        object.__setattr__(self, "issues", issues)

    @property
    def references(self) -> tuple[ReferenceImage, ...]:
        """Alias used by callers that name the attached collection directly."""

        return self.attached


class ReferenceLoader:
    """Resolve a target asset's references from one set's approved exports."""

    def __init__(self, store: ProjectStore) -> None:
        if not isinstance(store, ProjectStore):
            raise ValidationFailed("ReferenceLoader requires a ProjectStore")
        self.store = store

    def _require_set(self, set_id: str) -> str:
        validated = validate_set_id(set_id)
        if not self.store.paths.set_metadata(validated).is_file():
            raise ValidationFailed(f"unknown set {validated!r}")
        return validated

    def resolve(self, set_id: str, asset_id: str) -> ReferenceResolution:
        validated_set = self._require_set(set_id)
        asset = InventoryService(self.store).asset(asset_id)
        state = self.store.load_state(validated_set)
        exports_dir = self.store.paths.exports_dir(validated_set)

        attached: list[ReferenceImage] = []
        missing: list[str] = []
        issues: list[ReferenceIssue] = []

        for ref_id in asset.references:
            ref_state = state.assets.get(ref_id)
            if (
                ref_state is None
                or not ref_state.is_approved
                or ref_state.approval is None
            ):
                missing.append(ref_id)
                issues.append(
                    ReferenceIssue(
                        asset_id=ref_id,
                        code="missing_approval",
                        message=(
                            f"{ref_id} has no active approval in set "
                            f"{validated_set!r}"
                        ),
                    )
                )
                continue

            approval = ref_state.approval
            try:
                path = safe_join(self.store.root, approval.export_path)
            except IntegrityError as exc:
                missing.append(ref_id)
                issues.append(
                    ReferenceIssue(
                        asset_id=ref_id,
                        code="export_path_invalid",
                        message=f"approved export for {ref_id} is invalid: {exc}",
                    )
                )
                continue

            if not path.is_relative_to(exports_dir):
                missing.append(ref_id)
                issues.append(
                    ReferenceIssue(
                        asset_id=ref_id,
                        code="export_outside_active_set",
                        message=(
                            f"approved export {approval.export_path!r} for "
                            f"{ref_id} is not inside set {validated_set!r} exports"
                        ),
                    )
                )
                continue

            if not path.is_file():
                missing.append(ref_id)
                issues.append(
                    ReferenceIssue(
                        asset_id=ref_id,
                        code="missing_export",
                        message=(
                            f"approved export {approval.export_path!r} for "
                            f"{ref_id} does not exist"
                        ),
                    )
                )
                continue

            try:
                content = path.read_bytes()
            except OSError as exc:
                missing.append(ref_id)
                issues.append(
                    ReferenceIssue(
                        asset_id=ref_id,
                        code="export_unreadable",
                        message=f"approved export for {ref_id} cannot be read: {exc}",
                    )
                )
                continue

            digest = hashlib.sha256(content).hexdigest()
            if digest != approval.export_sha256:
                missing.append(ref_id)
                issues.append(
                    ReferenceIssue(
                        asset_id=ref_id,
                        code="export_hash_mismatch",
                        message=(
                            f"approved export for {ref_id} does not match its "
                            "recorded SHA-256"
                        ),
                    )
                )
                continue

            media_type = signature_media_type(content)
            if media_type is None:
                missing.append(ref_id)
                issues.append(
                    ReferenceIssue(
                        asset_id=ref_id,
                        code="unknown_media_type",
                        message=(
                            f"approved export for {ref_id} is not a recognized "
                            "PNG, JPEG, or WebP image"
                        ),
                    )
                )
                continue

            suffix_media_type = MEDIA_TYPES.get(path.suffix.lower())
            if suffix_media_type is not None and suffix_media_type != media_type:
                issues.append(
                    ReferenceIssue(
                        asset_id=ref_id,
                        code="media_type_mismatch",
                        message=(
                            f"{ref_id} export {path.name} is labelled "
                            f"{suffix_media_type} but holds {media_type} data"
                        ),
                    )
                )

            encoded = base64.b64encode(content).decode("ascii")
            attached.append(
                ReferenceImage(
                    asset_id=ref_id,
                    media_type=media_type,
                    data_url=f"data:{media_type};base64,{encoded}",
                    sha256=digest,
                    export_path=approval.export_path,
                    suffix_media_type=suffix_media_type,
                )
            )

        return ReferenceResolution(
            attached=tuple(attached),
            missing=tuple(missing),
            issues=tuple(issues),
        )
