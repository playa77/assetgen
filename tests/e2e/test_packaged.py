"""Packaging and frozen executable release-gate tests (Task 21)."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from assetgen.formats.inventory import parse_inventory

ROOT = Path(__file__).resolve().parents[2]
SPEC = ROOT / "packaging" / "assetgen.spec"
# The local packaged gate builds its one-folder bundle outside `dist/`:
# `dist/` holds only the standalone release artifact built from
# `packaging/assetgen-standalone.spec`.
GATE_DIST = ROOT / "build" / "packaged-gate" / "dist"
GATE_WORK = ROOT / "build" / "packaged-gate" / "work"
EXE = GATE_DIST / "assetgen" / "assetgen"
WARN_FILE = GATE_WORK / "assetgen" / "warn-assetgen.txt"

REQUIRED_RUNTIME_MODULES = ("PIL", "PySide6", "keyring", "platformdirs", "assetgen")
_MISSING_MODULE_LINE_RE = re.compile(
    r"^missing module named (?P<quote>['\"]?)(?P<name>[^\s'\"]+)(?P=quote)(?=\s|$)"
)


def _missing_required_runtime_imports(warnings_text: str) -> list[str]:
    """Return required runtime module names reported as missing by PyInstaller.

    PyInstaller writes simple missing names unquoted (for example
    ``missing module named PIL - imported by ...``) and dotted names quoted
    (for example ``missing module named 'gi.repository' - imported by ...``).
    Both forms, plus double-quoted variants, are accepted here and checked by
    import-package prefix so any missing ``PIL.*``, ``PySide6.*``, ``keyring.*``,
    ``platformdirs.*``, or ``assetgen.*`` module is rejected.
    """

    matches: list[str] = []
    for line in warnings_text.splitlines():
        match = _MISSING_MODULE_LINE_RE.match(line)
        if match is None:
            continue
        name = match.group("name")
        if any(
            name == required or name.startswith(required + ".")
            for required in REQUIRED_RUNTIME_MODULES
        ):
            matches.append(name)
    return matches


def test_pyinstaller_warning_inspection_rejects_required_runtime_imports():
    required_names = (
        "PIL",
        "PIL.Image",
        "PIL.ImageDraw",
        "PySide6",
        "PySide6.QtCore",
        "keyring",
        "keyring.backends",
        "platformdirs",
        "assetgen",
        "assetgen.acceptance",
    )
    for name in required_names:
        for line in (
            f"missing module named {name} - imported by assetgen.cli (top-level)",
            f"missing module named '{name}' - imported by assetgen.cli (top-level)",
            f'missing module named "{name}" - imported by assetgen.cli (top-level)',
        ):
            assert _missing_required_runtime_imports(line) == [name]

    optional_text = "\n".join(
        (
            "missing module named dbus - imported by keyring.backends.kwallet (optional)",
            "missing module named defusedxml - imported by PIL.Image (optional)",
            "missing module named olefile - imported by PIL.FpxImagePlugin (top-level)",
            "missing module named jnius - imported by platformdirs._android (delayed)",
            "missing module named 'gi.repository' - imported by keyring.backends.libsecret (optional)",
            "missing module named win32cred - imported by keyring.backends.Windows (optional)",
            "missing module named 'collections.abc' - imported by typing (top-level)",
            "This file lists modules PyInstaller was not able to find.",
        )
    )
    assert _missing_required_runtime_imports(optional_text) == []

    combined = optional_text + "\n" + "\n".join(
        (
            "missing module named PIL.Image - imported by assetgen.acceptance (top-level)",
            "missing module named 'PySide6.QtGui' - imported by assetgen.ui.main_window (top-level)",
            "missing module named keyring - imported by assetgen.project.secrets (top-level)",
            "missing module named platformdirs - imported by assetgen.project.settings (top-level)",
            "missing module named 'assetgen.cli' - imported by __main__ (top-level)",
        )
    )
    assert _missing_required_runtime_imports(combined) == [
        "PIL.Image",
        "PySide6.QtGui",
        "keyring",
        "platformdirs",
        "assetgen.cli",
    ]


def _newest_input_mtime() -> float:
    candidates = [SPEC, ROOT / "pyproject.toml", ROOT / "docs" / "project-format.md"]
    candidates.extend((ROOT / "examples").rglob("*"))
    candidates.extend((ROOT / "src").rglob("*.py"))
    mtimes = [path.stat().st_mtime for path in candidates if path.is_file()]
    return max(mtimes) if mtimes else 0.0


@pytest.fixture(scope="session")
def packaged_executable():
    assert SPEC.is_file(), "packaging/assetgen.spec is missing"
    needs_build = (
        not EXE.is_file()
        or not WARN_FILE.is_file()
        or EXE.stat().st_mtime < _newest_input_mtime()
    )
    if needs_build:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "PyInstaller",
                "--clean",
                "--noconfirm",
                "--distpath",
                str(GATE_DIST),
                "--workpath",
                str(GATE_WORK),
                "packaging/assetgen.spec",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=900,
        )
        assert result.returncode == 0, (
            "PyInstaller build failed:\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    assert EXE.is_file(), f"missing packaged executable {EXE}"
    assert os.access(EXE, os.X_OK)
    assert WARN_FILE.is_file(), f"missing PyInstaller warnings {WARN_FILE}"
    return EXE


def _git_status() -> str:
    result = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def _real_config_snapshot() -> dict[str, tuple[int, int]]:
    snapshot: dict[str, tuple[int, int]] = {}
    for name in (".config/AssetGen", ".config/assetgen", ".local/share/AssetGen"):
        root = Path.home() / name
        if not root.exists():
            continue
        for path in sorted(root.rglob("*")):
            if path.is_file() and not path.is_symlink():
                info = path.stat()
                snapshot[str(path)] = (info.st_size, info.st_mtime_ns)
    return snapshot


def _sandbox(tmp_path: Path) -> tuple[dict[str, str], dict[str, Path]]:
    home = tmp_path / "home"
    config = tmp_path / "config"
    data = tmp_path / "data"
    cache = tmp_path / "cache"
    tmpdir = tmp_path / "tmp"
    work = tmp_path / "work"
    for directory in (home, tmpdir, work):
        directory.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(config),
            "XDG_DATA_HOME": str(data),
            "XDG_CACHE_HOME": str(cache),
            "TMPDIR": str(tmpdir),
            "QT_QPA_PLATFORM": "offscreen",
            "PYTHONNOUSERSITE": "1",
        }
    )
    env.pop("OPENROUTER_API_KEY", None)
    paths = {
        "home": home,
        "config": config,
        "data": data,
        "cache": cache,
        "tmp": tmpdir,
        "work": work,
    }
    return env, paths


def _run(
    executable: Path,
    args: list[str],
    *,
    env: dict[str, str],
    cwd: Path,
    timeout: int = 300,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(executable), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def test_packaged_executable_smoke_acceptance_and_first_run_configuration(
    tmp_path, packaged_executable
):
    env, paths = _sandbox(tmp_path)
    status_before = _git_status()
    real_home_before = _real_config_snapshot()

    smoke = _run(
        packaged_executable,
        ["--smoke-test"],
        env=env,
        cwd=paths["work"],
        timeout=120,
    )
    assert smoke.returncode == 0, (smoke.stdout, smoke.stderr)
    assert not paths["config"].exists()
    assert not paths["data"].exists()
    assert not paths["cache"].exists()

    report_dir = tmp_path / "report"
    acceptance = _run(
        packaged_executable,
        ["--acceptance-report", str(report_dir)],
        env=env,
        cwd=paths["work"],
        timeout=300,
    )
    assert acceptance.returncode == 0, (
        acceptance.stdout,
        acceptance.stderr,
    )
    assert "acceptance-report.json" in acceptance.stdout

    report_path = report_dir / "acceptance-report.json"
    markdown_path = report_dir / "acceptance-report.md"
    assert report_path.is_file()
    assert markdown_path.is_file()
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["provider_mode"] == "recording"
    assert payload["all_passed"] is True
    assert payload["passed"] is True
    assert len(payload["scenarios"]) == 9
    assert all(item["status"] == "passed" for item in payload["scenarios"])
    assert all(item["passed"] is True for item in payload["scenarios"])

    first_run = next(
        item for item in payload["scenarios"] if item["id"] == "first-run-bundle"
    )
    runtime = first_run["details"]["runtime"]
    assert runtime["frozen"] is True
    assert runtime["source_or_frozen"] == "frozen"
    assert Path(runtime["executable"]).resolve() == packaged_executable.resolve()
    assert set(first_run["details"]["runtime_imports"]) >= {
        "PIL",
        "PySide6",
        "keyring",
        "platformdirs",
        "assetgen",
    }
    assert all(
        entry["available"] is True
        for entry in first_run["details"]["runtime_imports"].values()
    )
    assert first_run["details"]["format_help"]["available"] is True
    assert (
        first_run["details"]["format_help"]["bundled_data_available"] is True
    )

    # First-run configuration stays inside the report sandbox; the ambient XDG
    # config root is never created.
    assert not paths["config"].exists(), list(paths["config"].rglob("*"))
    isolated = first_run["details"]["isolated_config"]
    assert isolated["config_strategy"] == "report_isolated_config"
    assert isolated["settings_exists"] is True
    assert isolated["mode_owner_only"] is True
    assert isolated["no_secret_fields"] is True
    settings_file = Path(isolated["settings_file"])
    assert settings_file.is_file()
    assert settings_file.is_relative_to(report_dir)
    assert stat.S_IMODE(settings_file.stat().st_mode) & 0o077 == 0
    settings_text = settings_file.read_text(encoding="utf-8")
    assert "api_key" not in settings_text.lower()
    assert "secret" not in settings_text.lower()
    assert "sk-" not in settings_text
    settings = json.loads(settings_text)
    assert isinstance(settings, dict)
    assert "model_id" in settings and "theme" in settings

    # The generated valid LLM-authored inventory validates with both the
    # packaged executable and the production parser.
    artifact = Path(payload["artifacts"]["llm_inventory"])
    assert artifact.is_file()
    assert artifact.is_relative_to(report_dir)
    artifact_text = artifact.read_text(encoding="utf-8")
    assert parse_inventory(artifact_text).diagnostics == ()
    validated = _run(
        packaged_executable,
        ["validate", str(artifact)],
        env=env,
        cwd=paths["work"],
        timeout=60,
    )
    assert validated.returncode == 0, (validated.stdout, validated.stderr)
    assert "Valid:" in validated.stdout
    assert "diagnostic" not in validated.stdout.lower()

    # The public handoff validates and instantiates through the frozen CLI.
    public_template = ROOT / "examples" / "minimal.assetgen-template"
    template_validation = _run(
        packaged_executable,
        ["validate", str(public_template)],
        env=env,
        cwd=paths["work"],
        timeout=60,
    )
    assert template_validation.returncode == 0, (
        template_validation.stdout,
        template_validation.stderr,
    )
    assert "Valid template 'Example Game Assets': 2 assets, 1 group" in (
        template_validation.stdout
    )
    created_project = report_dir / "PublicExample.assetgen"
    template_creation = _run(
        packaged_executable,
        ["create", str(public_template), str(created_project)],
        env=env,
        cwd=paths["work"],
        timeout=60,
    )
    assert template_creation.returncode == 0, (
        template_creation.stdout,
        template_creation.stderr,
    )
    assert "Created project 'Example Game Assets'" in template_creation.stdout
    created_config = json.loads(
        (created_project / "project.json").read_text(encoding="utf-8")
    )
    assert created_config["name"] == "Example Game Assets"
    assert created_config["project_uuid"] != "00000000-0000-0000-0000-000000000000"
    created_state = json.loads(
        (created_project / "sets" / "original" / "state.json").read_text(
            encoding="utf-8"
        )
    )
    assert created_state["assets"] == {}
    assert (created_project / "events.jsonl").read_bytes() == b""

    # Bundled format help data lives inside the one-folder distribution, and
    # PyInstaller warnings do not report missing required runtime imports.
    bundled_docs = sorted(
        packaged_executable.parent.rglob("docs/project-format.md")
    )
    assert bundled_docs, "docs/project-format.md was not bundled"
    assert "# AssetGen Project Text Format" in bundled_docs[0].read_text(
        encoding="utf-8"
    )
    warnings_text = WARN_FILE.read_text(encoding="utf-8", errors="replace")
    missing_required = _missing_required_runtime_imports(warnings_text)
    assert missing_required == [], missing_required

    # No writes outside the isolated sandbox/report, no source checkout
    # changes, and no real home configuration changes.
    assert _git_status() == status_before
    assert _real_config_snapshot() == real_home_before
    assert not (paths["home"] / ".config" / "AssetGen").exists()
    unexpected = []
    allowed_roots = [report_dir]
    for path in sorted(tmp_path.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        if any(path.is_relative_to(root) for root in allowed_roots):
            continue
        unexpected.append(path.relative_to(tmp_path).as_posix())
    assert unexpected == []
