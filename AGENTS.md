# AssetGen — Project Notes for Agents

## Project

AssetGen is a local desktop application and CLI validator for authoring,
generating, reviewing, and exporting game art assets. Core modules stay
Qt-independent; only modules under `src/assetgen/ui` may import Qt. Project
metadata is plain UTF-8 text. The application version lives in `pyproject.toml`
and `src/assetgen/__init__.py` (currently `0.1.0`).

## Release requirements (mandatory)

- **Always build the executable for a release.** Run the PyInstaller build
  below from the release commit and include the built artifact in release
  verification.
- **Always publish a standalone executable on every release.** Currently the
  standalone executable is Linux x86_64 only. Publish it as the **single**
  binary asset on the GitHub Release, named `assetgen-<tag>-linux-x86_64`
  (for example `assetgen-v0.1.0-linux-x86_64`). Do **not** also publish a
  one-folder bundle or tarball — one clear download, no duplicate/ambiguous
  artifacts. The one-folder spec (`packaging/assetgen.spec`) remains for the
  local packaged test gate only and is not a release asset.
- Write release notes to `docs/releases/<tag>/RELEASE-NOTES.md` and use them as
  the GitHub Release body. The notes must list the standalone executable with
  its SHA-256 checksum, size, and run instructions, and must not reference a
  bundle/tarball release asset.
- Build and verify the artifact before publishing:
  - run `--smoke-test` (exit 0) with an isolated temporary
    `XDG_CONFIG_HOME`/`XDG_DATA_HOME`;
  - run `--acceptance-report DIR` (all 9 scenarios passed);
  - after uploading, download the release asset back from GitHub and confirm
    its SHA-256 matches the local build.
- Never commit `build/` or `dist/` (git-ignored). Do not move or force-push a
  published release tag without explicit approval; release-note edits are
  applied to the GitHub Release body.

### Build commands

```bash
# Release artifact: standalone single-file Linux executable
.venv/bin/python -m PyInstaller --clean --noconfirm \
  --distpath dist/standalone --workpath build/standalone \
  packaging/assetgen-standalone.spec

# One-folder Linux bundle (local packaged test gate only; not released)
.venv/bin/python -m PyInstaller --clean --noconfirm packaging/assetgen.spec
```

Outputs:
- release artifact: `dist/standalone/assetgen` (single self-contained file)
- packaged-test bundle: `dist/assetgen/assetgen` plus `dist/assetgen/_internal/`

Verification (run against the artifact path you built, e.g.
`dist/standalone/assetgen`):

```bash
tmp="$(mktemp -d)"
QT_QPA_PLATFORM=offscreen XDG_CONFIG_HOME="$tmp/config" XDG_DATA_HOME="$tmp/data" \
  <artifact> --smoke-test
QT_QPA_PLATFORM=offscreen XDG_CONFIG_HOME="$tmp/config" XDG_DATA_HOME="$tmp/data" \
  <artifact> --acceptance-report "$tmp/report"
```

### Release publish checklist

1. Full offscreen suite: `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q`
2. Acceptance harness: `QT_QPA_PLATFORM=offscreen .venv/bin/python -m assetgen --acceptance-report <dir>` (9/9)
3. Packaged gate: `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/e2e/test_packaged.py -q`
4. Build the standalone executable with `packaging/assetgen-standalone.spec`; verify it.
5. Commit release notes; create/push the annotated tag; publish the GitHub Release
   with the notes file and the **standalone executable as the single binary
   asset** (`assetgen-<tag>-linux-x86_64`) attached.
6. Download the published asset and verify its SHA-256.

## Development commands

```bash
# Full verification (offscreen; no network/keyring/paid calls)
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q

# Focused UI production suite
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest tests/ui/production -q
```

- Preserve plain-text project metadata and the primary-image-only approval
  rule (only image index 0 of an attempt can be approved).
- Keep `docs/project-format.md`, the three-file
  `examples/minimal.assetgen-template/`, `TemplateService.load`, and the
  `assetgen validate`/`assetgen create` workflows synchronized. Upstream
  producers author standalone inventory or portable templates only; they must
  not synthesize native sets, events, attempts, approvals, history, secrets, or
  machine-specific roots. Run `tests/test_public_format.py` after format changes.
- Palette: neutral stone/charcoal surfaces with muted sage accents in light
  and dark themes; avoid blue-dominant themes.
- Read-only project windows must keep every mutating action disabled.
- Design/plan docs for completed features live under `docs/superpowers/`.
