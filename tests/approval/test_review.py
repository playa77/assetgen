"""Second-review assignment, queue filters, reviewer matching, and drift review."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from io import BytesIO
from pathlib import PurePosixPath

import pytest
from PIL import Image

from assetgen.approval import ApprovalService
from assetgen.domain.approval import ApprovalReport, SecondReviewAssignment
from assetgen.domain.errors import ApprovalError, ConflictError, ValidationFailed
from assetgen.domain.models import ImageFormat
from assetgen.domain.project import AssetStatus
from assetgen.generation import ProviderImage
from assetgen.generation.references import ReferenceLoader
from assetgen.project.inventory import InventoryService
from assetgen.project.store import ProjectStore


def change_output_to_webp(asset):
    return replace(
        asset,
        output=replace(
            asset.output,
            format=ImageFormat.WEBP,
            destination=PurePosixPath(f"assets/{asset.id}.webp"),
        ),
    )


def test_request_review_assigns_self_reported_reviewer_and_preserves_approval(
    approval_service, approved_attempt
):
    store = approval_service.store
    previous = approval_service.current_approval("original", "BG01")
    assert previous is not None
    export_path = store.root / previous.export_path
    export_bytes = export_path.read_bytes()

    assignment = approval_service.request_review(
        "original", "BG01", "Alice", actor="operator"
    )

    assert isinstance(assignment, SecondReviewAssignment)
    assert assignment.set_id == "original"
    assert assignment.asset_id == "BG01"
    assert assignment.reviewer == "Alice"
    assert assignment.assigned_by == "operator"
    assert assignment.matches("alice") is True
    assert assignment.matches("  ALICE  ") is True
    assert assignment.matches("Bob") is False

    state = store.load_state("original")
    asset_state = state.assets["BG01"]
    assert asset_state.status is AssetStatus.APPROVED
    assert asset_state.approval == previous.to_asset_approval()
    assert asset_state.review_assignment.reviewer == "Alice"
    assert asset_state.review_assignment.assigned_by == "operator"
    assert asset_state.review_assignment.assigned_at == assignment.assigned_at
    assert approval_service.current_approval("original", "BG01") == previous
    assert export_path.read_bytes() == export_bytes

    review_events = [e for e in store.events.read() if e.type == "review.requested"]
    assert len(review_events) == 1
    event = review_events[0]
    assert event.actor == "operator"
    assert event.reviewer == "Alice"
    assert event.payload["reviewer"] == "Alice"
    assert event.payload["assigned_by"] == "operator"
    assert event.payload["assigned_at"] == assignment.assigned_at
    assert event.payload["previous_approval"]["attempt_number"] == 1
    assert event.payload["previous_approval"]["master_sha256"] == previous.master_sha256
    assert event.payload["previous_approval"]["export_sha256"] == previous.export_sha256

    reports = approval_service.review_queue("original")
    assert len(reports) == 1
    report = reports[0]
    assert isinstance(report, ApprovalReport)
    assert report.asset_id == "BG01"
    assert report.set_id == "original"
    assert report.awaiting_review is True
    assert report.is_approved is True
    assert report.needs_review is True
    assert report.specification_changed is False
    assert report.approval == previous
    assert report.review_assignment == assignment

    assert [r.asset_id for r in approval_service.review_queue("original", "alice")] == [
        "BG01"
    ]
    assert [r.asset_id for r in approval_service.review_queue("original", "ALICE")] == [
        "BG01"
    ]
    assert approval_service.review_queue("original", "Bob") == ()


def test_retagging_for_review_updates_assignment_without_revoking_approval(
    approval_service, approved_attempt
):
    store = approval_service.store
    previous = approval_service.current_approval("original", "BG01")
    assert previous is not None
    first = approval_service.request_review("original", "BG01", "Alice", actor="operator")
    second = approval_service.request_review("original", "BG01", "Bob", actor="lead")

    state = store.load_state("original")
    assert state.assets["BG01"].status is AssetStatus.APPROVED
    assert state.assets["BG01"].approval == previous.to_asset_approval()
    assert state.assets["BG01"].review_assignment.reviewer == "Bob"
    assert approval_service.current_approval("original", "BG01") == previous

    requests = [e for e in store.events.read() if e.type == "review.requested"]
    assert len(requests) == 2
    assert requests[-1].reviewer == "Bob"
    assert requests[-1].payload["previous_approval"]["attempt_number"] == 1
    assert requests[-1].payload["previous_assignment"]["reviewer"] == "Alice"
    assert requests[-1].payload["previous_assignment"]["assigned_by"] == "operator"
    assert requests[-1].payload["previous_assignment"]["assigned_at"] == first.assigned_at
    assert second.reviewer == "Bob"

    assert approval_service.review_queue("original", "Alice") == ()
    assert [r.asset_id for r in approval_service.review_queue("original", "bob")] == [
        "BG01"
    ]


def test_request_review_on_pending_asset_keeps_asset_pending(
    approval_service, store
):
    assignment = approval_service.request_review(
        "original", "BG01", "Alice", actor="operator"
    )

    state = store.load_state("original")
    asset_state = state.assets["BG01"]
    assert asset_state.status is AssetStatus.PENDING
    assert asset_state.approval is None
    assert asset_state.specification_changed is False
    assert asset_state.review_assignment.reviewer == "Alice"
    assert approval_service.current_approval("original", "BG01") is None
    reports = approval_service.review_queue("original")
    assert [r.asset_id for r in reports] == ["BG01"]
    assert reports[0].status is AssetStatus.PENDING
    assert reports[0].awaiting_review is True
    assert reports[0].review_assignment == assignment


def test_request_review_validates_reviewer_name_and_requires_writable(
    approval_service, store
):
    for bad_name in ("", "   ", "Alice\x00", "Alice\nBob", None, 42):
        with pytest.raises(ValidationFailed):
            approval_service.request_review(
                "original", "BG01", bad_name, actor="operator"
            )
    with pytest.raises(ValidationFailed):
        approval_service.request_review("original", "BG01", "Alice", actor="")
    assert approval_service.review_queue("original") == ()


def test_specification_changed_queue_and_prompt_only_behavior(
    approval_service, store, approved_attempt, record_attempt, png_data
):
    # BG01 is approved (attempt 1) and attempt 2 exists from approved_attempt.
    # Approve BG02 as well so queue ordering is exercised.
    record_attempt(
        "BG02",
        images=(ProviderImage(png_data(color=(1, 2, 3, 255)), "image/png"),),
        number=1,
    )
    bg02_approval = approval_service.approve("original", "BG02", 1, actor="operator")
    bg01_approval = approval_service.current_approval("original", "BG01")
    assert bg01_approval is not None

    inventory = InventoryService(store)
    # Prompt-only edit: active approval stays clean and is not queued.
    bg01 = inventory.asset("BG01")
    inventory.update_asset(
        replace(bg01, prompt="Brand new prompt text"),
        expected_hash=store.inventory_hash(),
    )
    state = store.load_state("original")
    assert state.assets["BG01"].specification_changed is False
    assert state.assets["BG01"].approval == bg01_approval.to_asset_approval()
    assert approval_service.review_queue("original") == ()
    resolution = ReferenceLoader(store).resolve("original", "CH-NI")
    assert [image.asset_id for image in resolution.attached] == ["BG01"]

    # Output/export change marks approval drift but keeps the active approval.
    bg02 = inventory.asset("BG02")
    inventory.update_asset(
        change_output_to_webp(bg02), expected_hash=store.inventory_hash()
    )
    state = store.load_state("original")
    assert state.assets["BG02"].status is AssetStatus.APPROVED
    assert state.assets["BG02"].approval == bg02_approval.to_asset_approval()
    assert state.assets["BG02"].specification_changed is True
    reports = approval_service.review_queue("original")
    assert [r.asset_id for r in reports] == ["BG02"]
    report = reports[0]
    assert report.specification_changed is True
    assert report.awaiting_review is False
    assert report.needs_review is True
    assert report.approval == bg02_approval
    assert report.status is AssetStatus.APPROVED

    # A second drifted approval and an assignment exercise combined filtering.
    bg01 = inventory.asset("BG01")
    inventory.update_asset(
        change_output_to_webp(bg01), expected_hash=store.inventory_hash()
    )
    assert [r.asset_id for r in approval_service.review_queue("original")] == [
        "BG01",
        "BG02",
    ]
    assignment = approval_service.request_review(
        "original", "BG01", "Alice", actor="operator"
    )
    reports = approval_service.review_queue("original")
    assert [r.asset_id for r in reports] == ["BG01", "BG02"]
    assert reports[0].awaiting_review is True
    assert reports[0].specification_changed is True
    assert [r.asset_id for r in approval_service.review_queue("original", "alice")] == [
        "BG01"
    ]
    assert [r.asset_id for r in approval_service.review_queue("original", "BOB")] == []

    # Successful review/reapproval clears both drift and the pending assignment.
    reviewed = approval_service.approve(
        "original",
        "BG01",
        1,
        actor="operator",
        reviewer="alice",
    )
    assert reviewed.attempt_number == 1
    assert reviewed.reviewer == "Alice"
    assert reviewed.export_path == "sets/original/exports/BG01.webp"
    assert reviewed.specification_revision == store.inventory_hash()
    state = store.load_state("original")
    assert state.assets["BG01"].review_assignment is None
    assert state.assets["BG01"].specification_changed is False
    assert [r.asset_id for r in approval_service.review_queue("original")] == ["BG02"]
    assert approval_service.review_queue("original", "Alice") == ()
    assert assignment.reviewer == "Alice"


def test_reviewer_case_folding_uses_canonical_spelling_and_clears_assignment(
    approval_service, approved_attempt
):
    store = approval_service.store
    assignment = approval_service.request_review(
        "original", "BG01", "  Alice Smith  ", actor="operator"
    )
    assert assignment.reviewer == "Alice Smith"
    previous = approval_service.current_approval("original", "BG01")
    assert previous is not None

    reviewed = approval_service.approve(
        "original",
        "BG01",
        1,
        actor="operator",
        reviewer="alice smith",
    )

    assert reviewed.reviewer == "Alice Smith"
    assert reviewed.attempt_number == 1
    assert reviewed.selected_attempt_number == 1
    assert approval_service.current_approval("original", "BG01") == reviewed
    state = store.load_state("original")
    assert state.assets["BG01"].status is AssetStatus.APPROVED
    assert state.assets["BG01"].review_assignment is None
    assert state.assets["BG01"].approval.reviewer == "Alice Smith"

    events = [
        e for e in store.events.read() if e.type == "approval.granted"
    ]
    event = events[-1]
    assert event.reviewer == "Alice Smith"
    assert event.actor == "operator"
    assert event.timestamp == reviewed.timestamp
    assert event.payload["reviewer"] == "Alice Smith"
    assert event.payload["attempt_number"] == 1
    assert event.payload["previous_approval"]["attempt_number"] == 1
    assert event.payload["assignment"]["reviewer"] == "Alice Smith"
    assert event.payload["assignment"]["assigned_by"] == "operator"
    assert event.payload["assignment"]["assigned_at"] == assignment.assigned_at
    assert event.payload["review_note"] is None
    assert approval_service.review_queue("original") == ()


def test_successful_review_of_older_attempt_records_prior_approval_note_and_clears_assignment(
    approval_service, store, record_attempt, png_data
):
    first_image = png_data(color=(30, 60, 90, 255))
    second_image = png_data(color=(200, 210, 220, 255))
    record_attempt(
        "BG01", images=(ProviderImage(first_image, "image/png"),), number=1
    )
    record_attempt(
        "BG01", images=(ProviderImage(second_image, "image/png"),), number=2
    )
    prior = approval_service.approve("original", "BG01", 2, actor="operator")
    assignment = approval_service.request_review(
        "original", "BG01", "Alice", actor="lead"
    )
    events_before = len(store.events.read())

    reviewed = approval_service.approve(
        "original",
        "BG01",
        1,
        actor="operator",
        reviewer="ALICE",
        review_note="Use the earlier framing.",
    )

    assert reviewed.attempt_number == 1
    assert reviewed.reviewer == "Alice"
    assert reviewed.master_sha256 == hashlib.sha256(first_image).hexdigest()
    assert reviewed.master_sha256 != prior.master_sha256
    assert (store.root / reviewed.export_path).read_bytes() == first_image
    assert approval_service.current_approval("original", "BG01") == reviewed
    state = store.load_state("original")
    assert state.assets["BG01"].status is AssetStatus.APPROVED
    assert state.assets["BG01"].review_assignment is None

    events = store.events.read()
    assert len(events) == events_before + 1
    event = events[-1]
    assert event.type == "approval.granted"
    assert event.reviewer == "Alice"
    assert event.timestamp == reviewed.timestamp
    payload = event.payload
    assert payload["attempt_number"] == 1
    assert payload["attempt_number"] == reviewed.selected_attempt_number
    assert payload["reviewer"] == "Alice"
    assert payload["master_sha256"] == reviewed.master_sha256
    assert payload["export_sha256"] == reviewed.export_sha256
    assert payload["previous_approval"]["attempt_number"] == 2
    assert payload["previous_approval"]["master_sha256"] == prior.master_sha256
    assert payload["previous_approval"]["export_sha256"] == prior.export_sha256
    assert payload["assignment"]["reviewer"] == "Alice"
    assert payload["assignment"]["assigned_by"] == "lead"
    assert payload["assignment"]["assigned_at"] == assignment.assigned_at
    assert payload["review_note"] == "Use the earlier framing."
    assert approval_service.review_queue("original") == ()


def test_reviewer_mismatch_and_missing_reviewer_change_nothing(
    approval_service, approved_attempt
):
    store = approval_service.store
    previous = approval_service.current_approval("original", "BG01")
    assert previous is not None
    assignment = approval_service.request_review(
        "original", "BG01", "Alice", actor="operator"
    )
    export_path = store.root / previous.export_path
    export_bytes = export_path.read_bytes()
    state_bytes = store.paths.state_file("original").read_bytes()
    events_before = store.events.read()

    with pytest.raises(ApprovalError):
        approval_service.approve(
            "original", "BG01", 2, actor="operator", reviewer="Bob"
        )
    assert approval_service.current_approval("original", "BG01") == previous
    assert store.paths.state_file("original").read_bytes() == state_bytes
    assert export_path.read_bytes() == export_bytes
    assert store.events.read() == events_before
    state = store.load_state("original")
    assert state.assets["BG01"].review_assignment.reviewer == "Alice"
    assert [r.asset_id for r in approval_service.review_queue("original")] == ["BG01"]
    assert state.assets["BG01"].approval == previous.to_asset_approval()

    with pytest.raises(ApprovalError):
        approval_service.approve("original", "BG01", 2, actor="operator")
    assert approval_service.current_approval("original", "BG01") == previous
    assert store.paths.state_file("original").read_bytes() == state_bytes
    assert export_path.read_bytes() == export_bytes
    assert store.events.read() == events_before
    assert state.assets["BG01"].review_assignment.reviewer == assignment.reviewer


def test_reviewer_without_pending_assignment_is_refused_and_changes_nothing(
    approval_service, store, record_attempt, png_data
):
    record_attempt(
        "BG01",
        images=(ProviderImage(png_data(), "image/png"),),
        number=1,
    )
    events_before = store.events.read()
    with pytest.raises(ApprovalError):
        approval_service.approve(
            "original", "BG01", 1, actor="operator", reviewer="Alice"
        )
    assert approval_service.current_approval("original", "BG01") is None
    assert not (store.paths.exports_dir("original") / "BG01.png").exists()
    assert store.events.read() == events_before


def test_second_review_under_specification_drift_updates_revision_and_clears_drift(
    approval_service, approved_attempt, store
):
    previous = approval_service.current_approval("original", "BG01")
    assert previous is not None
    inventory = InventoryService(store)
    inventory.update_asset(
        change_output_to_webp(inventory.asset("BG01")),
        expected_hash=store.inventory_hash(),
    )
    drifted = store.load_state("original").assets["BG01"]
    assert drifted.specification_changed is True
    assert drifted.status is AssetStatus.APPROVED
    assert approval_service.current_approval("original", "BG01") == previous

    approval_service.request_review("original", "BG01", "Alice", actor="lead")
    reviewed = approval_service.approve(
        "original",
        "BG01",
        1,
        actor="operator",
        reviewer="alice",
        review_note="Reapproved against the updated output format.",
    )

    assert reviewed.reviewer == "Alice"
    assert reviewed.export_path == "sets/original/exports/BG01.webp"
    assert reviewed.specification_revision == store.inventory_hash()
    assert reviewed.specification_revision != previous.specification_revision
    state = store.load_state("original").assets["BG01"]
    assert state.specification_changed is False
    assert state.review_assignment is None
    assert state.approval.reviewer == "Alice"
    export_bytes = (store.root / reviewed.export_path).read_bytes()
    with Image.open(BytesIO(export_bytes)) as exported:
        assert exported.format == "WEBP"
    event = [e for e in store.events.read() if e.type == "approval.granted"][-1]
    assert event.payload["specification_changed_before"] is True
    assert event.payload["previous_approval"]["attempt_number"] == 1
    assert event.payload["review_note"] == "Reapproved against the updated output format."
    assert approval_service.review_queue("original") == ()


def test_reference_requirement_change_marks_approval_drift_in_queue(
    approval_service, store, record_attempt, png_data
):
    record_attempt(
        "CH-NI",
        images=(ProviderImage(png_data(color=(70, 80, 90, 255)), "image/png"),),
        number=1,
    )
    approval = approval_service.approve("original", "CH-NI", 1, actor="operator")
    inventory = InventoryService(store)
    asset = inventory.asset("CH-NI")
    assert asset.references == ("BG01",)
    inventory.update_asset(
        replace(asset, references=()),
        expected_hash=store.inventory_hash(),
    )
    state = store.load_state("original")
    assert state.assets["CH-NI"].specification_changed is True
    assert state.assets["CH-NI"].status is AssetStatus.APPROVED
    assert state.assets["CH-NI"].approval == approval.to_asset_approval()
    assert approval_service.current_approval("original", "CH-NI") == approval
    reports = approval_service.review_queue("original")
    assert [report.asset_id for report in reports] == ["CH-NI"]
    assert reports[0].specification_changed is True
    assert reports[0].approval == approval


def test_read_only_project_reads_approval_and_queue_but_refuses_mutations(
    approval_service, approved_attempt, store
):
    approval_service.request_review("original", "BG01", "Alice", actor="operator")
    read_only = ProjectStore.open(store.root, writable=False)
    try:
        service = ApprovalService(read_only)
        assert service.current_approval("original", "BG01") == approval_service.current_approval(
            "original", "BG01"
        )
        assert [r.asset_id for r in service.review_queue("original")] == ["BG01"]
        assert [r.asset_id for r in service.review_queue("original", "alice")] == [
            "BG01"
        ]
        with pytest.raises(ConflictError):
            service.approve("original", "BG01", 1, actor="operator", reviewer="Alice")
        with pytest.raises(ConflictError):
            service.request_review("original", "BG01", "Bob", actor="operator")
        with pytest.raises(ConflictError):
            service.revoke("original", "BG01", "operator")
    finally:
        read_only.close()
