"""End-to-end acceptance harness tests (Task 21)."""

from __future__ import annotations

import hashlib
import json
import socket
import threading
import time
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from assetgen.approval import ApprovalService
from assetgen.cli import main
from assetgen.domain.attempts import AttemptRecord
from assetgen.domain.errors import ValidationFailed
from assetgen.domain.models import Alpha, AssetDefinition, ImageFormat, OutputSpec
from assetgen.export.lossless import ExportResult, LosslessExporter
from assetgen.formats.inventory import parse_inventory, write_inventory
from assetgen.generation import (
    ModelCapabilities,
    ModelInfo,
    ProviderImage,
    ProviderRequest,
)
from assetgen.generation.service import GenerationService
from assetgen.integrations import base as integration_base
from assetgen.integrations.base import TargetTransaction
from assetgen.project.inventory import InventoryService
from assetgen.project.store import ProjectStore
from assetgen.project.working import WorkingRepository

EXPECTED_SCENARIO_IDS = [
    "inventory-validation",
    "exitwound-import",
    "generation-review",
    "generation-policy",
    "second-review-history",
    "set-isolation-groups",
    "lossless-export-sync",
    "workspace-restore",
    "first-run-bundle",
]


def _report_scenario(report, scenario_id):
    scenario = report.scenario(scenario_id)
    assert scenario is not None, scenario_id
    return scenario


def _corrupt_exporter_output(monkeypatch):
    """Make approval exports change pixels while keeping hashes self-consistent."""

    real_export = LosslessExporter.export

    def corrupted_export(self, master, destination):
        result = real_export(self, master, destination)
        path = Path(destination)
        with Image.open(path) as image:
            converted = image.convert("RGBA")
            pixels = converted.load()
            red, green, blue, alpha = pixels[0, 0]
            pixels[0, 0] = (
                (red + 37) % 256,
                (green + 53) % 256,
                (blue + 71) % 256,
                alpha,
            )
            buffer = BytesIO()
            if path.suffix.lower() == ".webp":
                converted.save(buffer, format="WEBP", lossless=True, exact=True)
            else:
                converted.save(buffer, format="PNG")
        path.write_bytes(buffer.getvalue())
        new_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        return ExportResult(
            master_sha256=result.master_sha256,
            export_sha256=new_sha,
            master_media_type=result.master_media_type,
            width=result.width,
            height=result.height,
            mode=result.mode,
        )

    monkeypatch.setattr(LosslessExporter, "export", corrupted_export)


def test_recording_provider_contract_is_local_deterministic_and_multi_image():
    from assetgen.acceptance import RecordingImageProvider
    from assetgen.generation.models import ImageProvider

    provider = RecordingImageProvider()
    assert isinstance(provider, ImageProvider)
    models = provider.list_models()
    assert len(models) >= 2
    assert all(isinstance(model, ModelInfo) for model in models)
    assert all(model.capabilities.declared for model in models)
    assert len({model.id for model in models}) == len(models)

    multi_model = next(
        model for model in models if "multi" in model.id or model.id.endswith("multi")
    )
    request = ProviderRequest(
        model=multi_model.id,
        prompt="Deterministic contract check",
        image_config={
            "output_format": "png",
            "background": "opaque",
            "aspect_ratio": "16:9",
        },
        n=1,
    )
    assert request.n == 1
    first = provider.generate(request)
    second = provider.generate(request)
    assert isinstance(first.cost_usd, Decimal)
    assert len(first.images) >= 2
    assert [image.data for image in first.images] == [
        image.data for image in second.images
    ]
    assert len({image.data for image in first.images}) == len(first.images)
    for image in first.images:
        assert isinstance(image, ProviderImage)
        with Image.open(BytesIO(image.data)) as decoded:
            decoded.verify()
    assert provider.calls[-1] == request
    assert all(call.n == 1 for call in provider.calls)

    # Slow/cancel-safe hold hook for close-during-call behavior.
    provider.hold_next_call()
    results = []
    errors = []

    def run():
        try:
            results.append(provider.generate(request))
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not provider.entered.is_set():
        time.sleep(0.01)
    assert provider.entered.is_set()
    assert results == []
    provider.release_call()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert errors == []
    assert len(results) == 1


def test_run_acceptance_covers_all_nine_scenarios_and_writes_report_artifacts(
    tmp_path, capsys
):
    from assetgen.acceptance import RecordingImageProvider, run_acceptance

    report_dir = tmp_path / "report"
    provider = RecordingImageProvider()
    report = run_acceptance(report_dir, provider)

    assert report.provider_mode == "recording"
    assert report.all_passed is True
    assert report.passed is True
    assert len(report.scenarios) == 9
    assert [scenario.scenario_id for scenario in report.scenarios] == (
        EXPECTED_SCENARIO_IDS
    )
    assert len({scenario.title for scenario in report.scenarios}) == 9
    assert all(scenario.title for scenario in report.scenarios)
    for scenario in report.scenarios:
        assert scenario.status == "passed", (
            scenario.scenario_id,
            scenario.error,
        )
        assert scenario.passed is True
        assert scenario.started_at and scenario.completed_at
        assert scenario.started_at <= scenario.completed_at
        assert isinstance(scenario.details, dict) and scenario.details
        assert scenario.error is None

    # The report is serializable and both report files are written.
    payload = report.to_dict()
    assert payload["provider_mode"] == "recording"
    assert payload["all_passed"] is True
    assert payload["passed"] is True
    assert len(payload["scenarios"]) == 9
    assert {item["id"] for item in payload["scenarios"]} == set(
        EXPECTED_SCENARIO_IDS
    )
    assert json.loads(report.to_json()) == payload
    json_path = report_dir / "acceptance-report.json"
    markdown_path = report_dir / "acceptance-report.md"
    assert json_path.is_file()
    assert markdown_path.is_file()
    assert json.loads(json_path.read_text(encoding="utf-8")) == payload
    markdown = markdown_path.read_text(encoding="utf-8")
    assert "AssetGen Acceptance Report" in markdown
    for scenario_id in EXPECTED_SCENARIO_IDS:
        assert scenario_id in markdown

    # Every scenario carries meaningful, invariant-bearing details.
    inventory = _report_scenario(report, "inventory-validation")
    assert inventory.details["entry_path"] == "launcher-new-llm-text"
    assert inventory.details["diagnostic_classes_covered"] >= 10
    assert inventory.details["invalid_saves_refused"] is True
    assert inventory.details["canonical_saved"] is True
    assert inventory.details["all_diagnostics_located"] is True
    artifact_text = Path(inventory.details["artifact_path"]).read_text(
        encoding="utf-8"
    )
    assert parse_inventory(artifact_text).diagnostics == ()
    assert artifact_text.endswith("\n")
    assert main(["validate", inventory.details["artifact_path"]]) == 0
    captured = capsys.readouterr()
    assert "Valid:" in captured.out
    assert "diagnostic" not in captured.out.lower()

    imported = _report_scenario(report, "exitwound-import")
    assert imported.details["current"]["source_manifest_unchanged"] is True
    assert imported.details["legacy"]["source_manifest_unchanged"] is True
    assert imported.details["current"]["source_ui_unchanged"] is True
    assert imported.details["legacy"]["source_ui_unchanged"] is True
    assert imported.details["current"]["copied_hashes_verified"] > 0
    assert imported.details["legacy"]["copied_hashes_verified"] > 0
    assert imported.details["current"]["active_set"] == "main"
    assert imported.details["current"]["issues"] == 0
    assert imported.details["legacy"]["legacy_converted"] is True
    assert imported.details["legacy"]["skipped_legacy_snapshots"]

    generation = _report_scenario(report, "generation-review")
    assert generation.details["multi_image_count"] >= 2
    assert generation.details["approved_attempt"] == 1
    assert len(generation.details["models_used"]) >= 2
    assert generation.details["close_during_call"]["wait_path"]["attempt_saved"]
    assert generation.details["close_during_call"]["auto_close"]["attempt_saved"]
    assert generation.details["close_during_call"]["reopen"]["duplicate_calls"] == 0

    policy = _report_scenario(report, "generation-policy")
    assert policy.details["absent_confirmation_refused"] is True
    assert policy.details["stale_confirmation_refused"] is True
    assert policy.details["requests_before_confirmation"] == 0
    assert policy.details["full_hd_policy_valid"] is True
    assert policy.details["resolution_tier"] == "2K"
    assert policy.details["small_target_tier_omitted"] is True

    review = _report_scenario(report, "second-review-history")
    assert review.details["approval_retained_during_review"] is True
    assert review.details["approval_replaced_after_review"] is True
    assert review.details["history_rows_after_reopen"] == 3
    assert review.details["event_payload_details"]["reviewer"] == "Alice"
    assert review.details["event_payload_details"]["attempt_number"] == 1
    assert review.details["event_payload_details"]["review_note"]

    isolation = _report_scenario(report, "set-isolation-groups")
    assert isolation.details["empty_set_isolation"] is True
    assert isolation.details["redo_preview_matches_confirmation"] is True
    assert isolation.details["copy_preview_matches_confirmation"] is True
    assert isolation.details["copied_from_provenance"] is True
    assert isolation.details["approved_only_copy"] is True
    assert isolation.details["copied_hashes_verified"] is True
    assert isolation.details["source_set_unchanged"] is True

    export = _report_scenario(report, "lossless-export-sync")
    assert export.details["lossless_pixel_equality"] is True
    assert export.details["conflict_detected"] is True
    assert export.details["conflict_preserved_external_bytes"] is True
    assert export.details["mirror_deleted"] is True
    assert export.details["rollback_verified"] is True
    assert export.details["rollback_failure_recorded"] is True
    assert export.details["rollback_failure_displayed"] is True

    restore = _report_scenario(report, "workspace-restore")
    assert restore.details["restored"] is True
    assert restore.details["project_root"]
    assert restore.details["relaunch_via_launcher"] is True
    assert restore.details["entry_path"] == "launcher-restore-last-project"
    assert restore.details["active_set"] == "original"
    assert restore.details["set_ids"] == ["backup", "original"]
    assert restore.details["selected_asset_id"] == "B"
    assert restore.details["selected_attempt_number"] == 1
    assert restore.details["working_prompt"]
    assert restore.details["model_id"] == "recording/studio-png"
    assert restore.details["top_bar"]["model"] == "Model: recording/studio-png"
    assert restore.details["top_bar"]["progress"] == "Approved: 2/3"
    assert "Project cost:" in restore.details["top_bar"]["project_cost"]
    assert restore.details["viewer_preferences"]["viewer_background"] == "dark"
    assert restore.details["viewer_preferences"]["viewer_zoom"] == 1.75
    assert restore.details["viewer_preferences"]["comparison_mode"] == "divider"
    assert restore.details["theme"] == "dark"
    assert restore.details["window_state_present"] is True
    assert restore.details["filters"]["search"]
    assert restore.details["pane_sizes"]

    first_run = _report_scenario(report, "first-run-bundle")
    assert first_run.details["isolated_config"]["settings_exists"] is True
    assert first_run.details["isolated_config"]["mode_owner_only"] is True
    assert first_run.details["isolated_config"]["no_secret_fields"] is True
    assert first_run.details["format_help"]["available"] is True
    assert first_run.details["runtime"]["frozen"] is False
    assert first_run.details["runtime"]["source_or_frozen"] == "source"
    assert set(first_run.details["runtime_imports"]) >= {
        "PIL",
        "PySide6",
        "keyring",
        "platformdirs",
        "assetgen",
    }

    # No network or paid provider was used; recorded requests stay in-policy.
    assert provider.calls
    assert all(request.n == 1 for request in provider.calls)
    assert all(
        str(request.image_config.get("resolution", "")) != "4K"
        for request in provider.calls
    )


def test_run_acceptance_fails_on_injected_export_integrity_violation(
    tmp_path, monkeypatch
):
    from assetgen.acceptance import RecordingImageProvider, run_acceptance

    _corrupt_exporter_output(monkeypatch)
    report = run_acceptance(tmp_path / "integrity", RecordingImageProvider())

    assert report.all_passed is False
    assert report.passed is False
    assert len(report.scenarios) == 9
    failed = _report_scenario(report, "lossless-export-sync")
    assert failed.status == "failed"
    assert failed.passed is False
    assert failed.error
    assert "pixel" in failed.error.lower() or "lossless" in failed.error.lower()
    # Other scenarios still run and are reported.
    assert any(scenario.status == "passed" for scenario in report.scenarios)
    disk = json.loads(
        (tmp_path / "integrity" / "acceptance-report.json").read_text(
            encoding="utf-8"
        )
    )
    assert disk["all_passed"] is False


def test_run_acceptance_fails_on_injected_confirmation_violation(
    tmp_path, monkeypatch
):
    from assetgen.acceptance import RecordingImageProvider, run_acceptance

    real_generate = GenerationService.generate

    def ignores_missing_confirmation(self, prepared, confirmation):
        if confirmation is None:
            confirmation = self.confirm(prepared)
        return real_generate(self, prepared, confirmation)

    monkeypatch.setattr(
        GenerationService, "generate", ignores_missing_confirmation
    )
    report = run_acceptance(tmp_path / "confirmation", RecordingImageProvider())

    assert report.all_passed is False
    failed = _report_scenario(report, "generation-policy")
    assert failed.status == "failed"
    assert failed.error
    lowered = failed.error.lower()
    assert "confirmation" in lowered or "unconfirmed" in lowered
    assert len(report.scenarios) == 9


def test_run_acceptance_fails_on_injected_rollback_violation(
    tmp_path, monkeypatch
):
    from assetgen.acceptance import RecordingImageProvider, run_acceptance

    def broken_rollback(self):
        # Simulate a regression that silently skips restoring target files.
        self._applied.clear()
        self._staged.clear()
        self._created_dirs.clear()

    monkeypatch.setattr(TargetTransaction, "rollback", broken_rollback)
    report = run_acceptance(tmp_path / "rollback", RecordingImageProvider())

    assert report.all_passed is False
    failed = _report_scenario(report, "lossless-export-sync")
    assert failed.status == "failed"
    assert failed.error
    lowered = failed.error.lower()
    assert "rollback" in lowered or "preserved" in lowered or "bytes" in lowered
    assert len(report.scenarios) == 9


def test_cli_acceptance_report_works_isolated_without_network_or_keyring(
    tmp_path, monkeypatch, capsys
):
    config_dir = tmp_path / "config-home"
    data_dir = tmp_path / "data-home"
    cache_dir = tmp_path / "cache-home"
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_dir))
    monkeypatch.setenv("XDG_DATA_HOME", str(data_dir))
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_dir))
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    import keyring

    def forbidden_keyring(*args, **kwargs):
        raise AssertionError("acceptance must not touch the OS keyring")

    monkeypatch.setattr(keyring, "get_password", forbidden_keyring)
    monkeypatch.setattr(keyring, "set_password", forbidden_keyring)
    monkeypatch.setattr(keyring, "delete_password", forbidden_keyring)

    def forbidden_network(*args, **kwargs):
        raise AssertionError("acceptance must not open a network connection")

    monkeypatch.setattr(socket, "create_connection", forbidden_network)
    monkeypatch.setattr(socket.socket, "connect", forbidden_network)

    report_dir = tmp_path / "report"
    exit_code = main(["--acceptance-report", str(report_dir)])
    assert exit_code == 0
    output = capsys.readouterr().out
    assert "acceptance-report.json" in output
    report_path = report_dir / "acceptance-report.json"
    assert report_path.is_file()
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["all_passed"] is True
    assert payload["provider_mode"] == "recording"
    assert len(payload["scenarios"]) == 9
    assert all(item["status"] == "passed" for item in payload["scenarios"])

    # Scenario 9 stays inside the report sandbox; the ambient XDG config root
    # is never created or modified.
    assert not config_dir.exists()
    first_run = next(
        item for item in payload["scenarios"] if item["id"] == "first-run-bundle"
    )
    isolated = first_run["details"]["isolated_config"]
    assert isolated["config_strategy"] == "report_isolated_config"
    settings_file = Path(isolated["settings_file"])
    assert settings_file.is_file()
    assert settings_file.is_relative_to(report_dir)
    mode = settings_file.stat().st_mode & 0o777
    assert mode & 0o077 == 0
    settings_text = settings_file.read_text(encoding="utf-8")
    assert "api_key" not in settings_text.lower()
    settings = json.loads(settings_text)
    assert "model_id" in settings and "theme" in settings
    assert "api_key" not in settings

    artifact = Path(payload["artifacts"]["llm_inventory"])
    assert artifact.is_file()
    assert artifact.is_relative_to(report_dir)
    assert parse_inventory(artifact.read_text(encoding="utf-8")).diagnostics == ()


def test_cli_acceptance_report_exits_one_when_any_scenario_fails(
    tmp_path, monkeypatch
):
    _corrupt_exporter_output(monkeypatch)
    report_dir = tmp_path / "report"
    exit_code = main(["--acceptance-report", str(report_dir)])
    assert exit_code == 1
    payload = json.loads(
        (report_dir / "acceptance-report.json").read_text(encoding="utf-8")
    )
    assert payload["all_passed"] is False
    assert len(payload["scenarios"]) == 9
