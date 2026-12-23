# AssetGen Authoring and Interchange Format Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Publish and enforce a version-1 authoring contract that upstream humans and agents can validate and turn into fresh AssetGen projects through GUI-independent workflows.

**Architecture:** Reuse the strict inventory codec and three-file template format. Add one read-only template loader shared by validation and instantiation, and one Qt-independent inventory project factory shared by the desktop launcher and CLI. Keep native state application-owned and distribute the canonical Markdown specification plus a validated example.

**Tech Stack:** Python 3.11+, argparse, dataclasses, pathlib, existing AssetGen domain/project services, pytest, setuptools, PyInstaller.

**Spec:** `docs/superpowers/specs/2026-12-22-authoring-interchange-format-design.md`

## Global Constraints

- Preserve `# AssetGen Inventory 1` and native `format_version: 1` behavior.
- Core modules outside `assetgen.ui` must remain Qt-independent.
- Add no runtime dependency and make no network, keyring, or paid-provider call.
- Do not author or copy native production state, secrets, or absolute external roots.
- Do not change the application version or create commits, tags, releases, or pushes.
- Keep `docs/project-format.md` as the canonical specification and bundled-help source.

## Review Focus

- Malformed templates must fail before destination creation; test in Tasks 1 and 3.
- Secret-looking keys and absolute roots must not enter a created project; test in Task 1.
- Standalone inventory diagnostics must retain source lines and create no project; test in Tasks 2 and 3.
- A non-empty destination must remain byte-for-byte untouched; test in Tasks 2 and 3.
- The public example and installed/packaged documentation must not drift away from executable behavior; test in Tasks 4 and 5.

---

### Task 1: Read-only whole-template loading

**Files:**
- Modify: `src/assetgen/project/templates.py`
- Modify: `src/assetgen/project/__init__.py`
- Test: `tests/project/test_templates.py`

**Interfaces:**
- Produces: `TemplateDefinition(manifest, config, assets, inventory_text)`, where `assets` is `tuple[AssetDefinition, ...]` and `inventory_text` is canonical text.
- Produces: `TemplateService.load(template_root: Path | str) -> TemplateDefinition`.
- Consumes: existing `TemplateManifest`, `ProjectConfig.from_dict`, strict `read_json`, and `parse_inventory`.

- [ ] **Step 1: Write failing loader tests.** Assert that loading a saved template returns its manifest/config/assets/canonical text without opening a project store. Assert malformed files, unknown config fields, duplicate group IDs, secret-looking keys, and absolute external roots are rejected before instantiation.
- [ ] **Step 2: Run the focused tests and confirm failure.** Run `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/project/test_templates.py -q`; expect missing `TemplateService.load`/`TemplateDefinition` failures.
- [ ] **Step 3: Implement the loader.** Extract the existing exact-file, manifest, config, and inventory checks from `instantiate` into `load`. Validate portable policy mappings with the existing sanitizer used when saving templates. Make `instantiate` consume the returned definition while still assigning a fresh UUID and empty `original` set. Export the new record from `assetgen.project`.
- [ ] **Step 4: Run template and UI template tests.** Run `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/project/test_templates.py tests/ui/inventory/test_templates.py -q`; expect all tests to pass.

### Task 2: Shared headless inventory project creation

**Files:**
- Create: `src/assetgen/project/factory.py`
- Modify: `src/assetgen/project/__init__.py`
- Modify: `src/assetgen/ui/launcher.py`
- Create: `tests/project/test_factory.py`

**Interfaces:**
- Produces: `create_project_from_inventory_text(path: Path | str, name: str, text: str, *, actor: str = "Operator") -> ProjectStore`.
- Consumes: `parse_inventory`, `write_inventory`, `ProjectStore.create`, and `InventoryService.replace_inventory`.

- [ ] **Step 1: Write failing factory tests.** Cover canonical creation, first-use derived groups, a fresh UUID/empty state, invalid text creating no destination, and refusal to alter a non-empty destination.
- [ ] **Step 2: Run the new tests and confirm failure.** Run `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/project/test_factory.py -q`; expect the missing factory import.
- [ ] **Step 3: Implement and share the factory.** Move the launcher's existing parse/canonicalize/create/group/history logic into the Qt-independent factory. Keep destination cleanup behavior and replace the launcher method body with a factory call followed by the existing attach/recent-project steps.
- [ ] **Step 4: Run factory and launcher integration tests.** Run `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/project/test_factory.py tests/ui/project/test_app_integration.py -q`; expect all tests to pass.

### Task 3: Template validation and project creation CLI

**Files:**
- Modify: `src/assetgen/cli.py`
- Test: `tests/test_cli.py`

**Interfaces:**
- Consumes: Task 1 `TemplateService.load/instantiate` and Task 2 `create_project_from_inventory_text`.
- Produces: `assetgen create SOURCE DESTINATION [--name NAME]`; `assetgen validate PATH` gains full template-directory handling.

- [ ] **Step 1: Write failing CLI tests.** Validate the shipped-style template shape; reject malformed template metadata; create from inventory and template with default/explicit names; preserve line-level invalid-inventory diagnostics; return nonzero without modifying occupied destinations; verify created stores reopen after the CLI closes them.
- [ ] **Step 2: Run CLI tests and confirm failure.** Run `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/test_cli.py -q`; expect missing `create` parser/command and full-template validation failures.
- [ ] **Step 3: Implement the commands.** Detect template directories by `template.json`. Keep existing inventory/project behavior and exit codes. Read inventory as strict UTF-8, print existing located diagnostics before creation, derive default names, close created stores in `finally`, and keep all Qt imports lazy.
- [ ] **Step 4: Run CLI and core regression tests.** Run `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/test_cli.py tests/project/test_templates.py tests/project/test_factory.py -q`; expect all tests to pass.

### Task 4: Public specification, copy-ready example, and project guidance

**Files:**
- Rewrite: `docs/project-format.md`
- Create: `examples/minimal.assetgen-template/template.json`
- Create: `examples/minimal.assetgen-template/project.json`
- Create: `examples/minimal.assetgen-template/inventory.txt`
- Create: `tests/test_public_format.py`
- Modify: `README.md`
- Modify: `docs/development.md`
- Modify: `AGENTS.md`
- Modify: `src/assetgen/ui/inventory/raw_editor.py`

**Interfaces:**
- The example must load through Task 1 and create through Task 3.
- Public commands must exactly match the argparse implementation.

- [ ] **Step 1: Write failing public-example tests.** Assert the example contains exactly the three required regular files, `TemplateService.load` returns two assets, `assetgen validate` succeeds, and creation produces a fresh UUID plus empty `original` state. Verify the specification through these consumers rather than grepping its prose.
- [ ] **Step 2: Run the public-example tests and confirm failure.** Run `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/test_public_format.py -q`; expect missing example/specification failures.
- [ ] **Step 3: Add the example and write the specification.** Document conformance terms, standalone/template/native roles, exact inventory and JSON grammars, compatibility allowances, security/portability rules, diagnostics, GUI/CLI workflows, and a delivery checklist. Keep the existing document title. Add no fourth file to the example template.
- [ ] **Step 4: Update discovery and help.** Add a prominent download/install/validate/create quick start and specification/example links to README; update development and agent guidance; mention template/create help in the raw-editor fallback.
- [ ] **Step 5: Run documentation-backed tests.** Run `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/test_public_format.py tests/ui/inventory/test_raw_editor.py tests/test_cli.py -q`; expect all tests to pass.

### Task 5: Distribution metadata and end-to-end verification

**Files:**
- Modify: `pyproject.toml`
- Create: `MANIFEST.in`
- Modify: `src/assetgen/ui/inventory/raw_editor.py`
- Modify: `tests/e2e/test_packaged.py`
- Modify: `packaging/assetgen.spec` only if example data is bundled
- Modify: `packaging/assetgen-standalone.spec` only if example data is bundled

**Interfaces:**
- Wheel/sdist include `docs/project-format.md` and all three example files.
- Installed format help checks `sysconfig.get_path("data")/share/doc/assetgen/project-format.md` after repository/frozen candidates.

- [ ] **Step 1: Add distribution assertions and packaged CLI coverage.** Extend the packaged gate to validate the public template and create a project beneath its report sandbox. Include example mtimes when deciding whether to rebuild.
- [ ] **Step 2: Add package metadata.** Set `readme = "README.md"`, project repository/documentation/release/issue URLs, explicit sdist includes, and shared data files for the spec/example. Add the installed-doc fallback without changing frozen lookup behavior or the application version.
- [ ] **Step 3: Run focused and full source verification.** Run `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q` and the source acceptance harness; expect the full suite and 9/9 scenarios to pass.
- [ ] **Step 4: Verify built distributions.** Build a wheel and sdist into the scratch directory, inspect their member lists for the spec/example, install the wheel into an isolated scratch target, and validate/create from the installed example.
- [ ] **Step 5: Run the packaged gate.** Run `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/e2e/test_packaged.py -q`; expect a fresh bundle, successful public-template validate/create, 9/9 acceptance scenarios, and no source/home writes.
- [ ] **Step 6: Review the final diff.** Check exact scope, links, documented commands, canonical example bytes, and `git status`; do not commit or publish.
