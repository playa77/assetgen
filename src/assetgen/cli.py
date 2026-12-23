"""Command-line interface for AssetGen."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from assetgen.domain.errors import AssetGenError, ValidationFailed
from assetgen.domain.models import Diagnostic, GroupDefinition
from assetgen.formats.inventory import parse_inventory
from assetgen.project.factory import create_project_from_inventory_text
from assetgen.project.templates import TemplateService


def _load_groups(project_path: Path) -> tuple[GroupDefinition, ...]:
    data = json.loads(project_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("project.json must contain a JSON object")
    raw_groups = data.get("groups", data.get("group_definitions", []))
    if isinstance(raw_groups, list):
        items = raw_groups
    elif isinstance(raw_groups, dict):
        items = []
        for group_id, value in raw_groups.items():
            if not isinstance(value, dict):
                raise ValueError(
                    f"group {group_id!r} definition must be a JSON object"
                )
            item = dict(value)
            item.setdefault("id", group_id)
            items.append(item)
    else:
        raise ValueError("project.json 'groups' must be a list or object")

    groups: list[GroupDefinition] = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("group definition must be a JSON object")
        group_id = item.get("id")
        display_name = item.get("display_name", item.get("displayName", item.get("name")))
        aliases = item.get("aliases", [])
        description = item.get("description", "")
        if not isinstance(group_id, str) or not group_id:
            raise ValueError("group definition requires a non-empty string 'id'")
        if not isinstance(display_name, str) or not display_name:
            raise ValueError(
                f"group {group_id!r} requires a non-empty string 'display_name'"
            )
        if not isinstance(aliases, (list, tuple)) or any(
            not isinstance(alias, str) for alias in aliases
        ):
            raise ValueError(f"group {group_id!r} 'aliases' must be a list of strings")
        if not isinstance(description, str):
            raise ValueError(f"group {group_id!r} 'description' must be a string")
        try:
            groups.append(
                GroupDefinition(
                    id=group_id,
                    display_name=display_name,
                    aliases=tuple(aliases),
                    description=description,
                )
            )
        except ValidationFailed as exc:
            raise ValueError(str(exc)) from exc
    return tuple(groups)


def _format_diagnostic(diagnostic: Diagnostic) -> str:
    location = f"line {diagnostic.line}" if diagnostic.line is not None else "document"
    details = [location]
    if diagnostic.asset_id is not None:
        details.append(f"asset {diagnostic.asset_id}")
    if diagnostic.field is not None:
        details.append(f"field {diagnostic.field}")
    return f"{' '.join(details)}: [{diagnostic.code}] {diagnostic.message}"


def _print_inventory_diagnostics(diagnostics: Sequence[Diagnostic]) -> None:
    for diagnostic in diagnostics:
        print(_format_diagnostic(diagnostic))
    count = len(diagnostics)
    print(f"{count} diagnostic{'s' if count != 1 else ''} found.")


def _count_label(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _validate_template_command(path: Path) -> int:
    try:
        definition = TemplateService.load(path)
    except (AssetGenError, OSError, UnicodeError, ValueError) as exc:
        print(f"error: cannot validate template {path}: {exc}", file=sys.stderr)
        return 2
    print(
        f"Valid template {definition.manifest.name!r}: "
        f"{_count_label(len(definition.assets), 'asset')}, "
        f"{_count_label(len(definition.config.groups), 'group')}"
    )
    return 0


def _validate_command(path: Path) -> int:
    if path.is_dir() and (path / "template.json").exists():
        return _validate_template_command(path)
    if path.is_dir():
        inventory_path = path / "inventory.txt"
        project_path = path / "project.json"
    else:
        inventory_path = path
        project_path = path.parent / "project.json"

    try:
        text = inventory_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        print(f"error: cannot read inventory {inventory_path}: {exc}", file=sys.stderr)
        return 2

    groups: tuple[GroupDefinition, ...] | None = None
    deferred = True
    if project_path.exists():
        try:
            groups = _load_groups(project_path)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, ValidationFailed) as exc:
            print(
                f"error: cannot load group definitions from {project_path}: {exc}",
                file=sys.stderr,
            )
            return 2
        deferred = False

    result = parse_inventory(text, groups=groups)
    if result.diagnostics:
        _print_inventory_diagnostics(result.diagnostics)
        return 1

    count = len(result.assets)
    print(f"Valid: {count} asset{'s' if count != 1 else ''}")
    if deferred:
        print("Group-existence validation deferred: no project.json found.")
    return 0


def _create_command(source: Path, destination: Path, name: str | None) -> int:
    source = source.expanduser()
    destination = destination.expanduser()
    if source.is_dir():
        try:
            definition = TemplateService.load(source)
            project_name = name if name is not None else definition.manifest.name
            store = TemplateService.instantiate(source, destination, project_name)
        except (AssetGenError, OSError, UnicodeError, ValueError) as exc:
            print(f"error: cannot create project from {source}: {exc}", file=sys.stderr)
            return 2
        asset_count = len(definition.assets)
    elif source.is_file():
        try:
            text = source.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            print(f"error: cannot read inventory {source}: {exc}", file=sys.stderr)
            return 2
        result = parse_inventory(text)
        if result.diagnostics:
            _print_inventory_diagnostics(result.diagnostics)
            return 1
        project_name = name if name is not None else destination.stem
        try:
            store = create_project_from_inventory_text(
                destination,
                project_name,
                text,
            )
        except (AssetGenError, OSError, UnicodeError, ValueError) as exc:
            print(f"error: cannot create project from {source}: {exc}", file=sys.stderr)
            return 2
        asset_count = len(result.assets)
    else:
        print(
            f"error: source {source} is not an inventory file or template directory",
            file=sys.stderr,
        )
        return 2

    try:
        print(
            f"Created project {project_name!r} at {store.root}: "
            f"{_count_label(asset_count, 'asset')}"
        )
    finally:
        store.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="assetgen",
        description="AssetGen command-line interface and desktop shell launcher.",
    )
    parser.add_argument(
        "--smoke-test",
        action="store_true",
        help=(
            "Create the desktop shell with isolated temporary settings, "
            "process events, and exit 0 without opening a project."
        ),
    )
    parser.add_argument(
        "--acceptance-report",
        metavar="DIR",
        type=Path,
        help=(
            "Run the nine isolated acceptance scenarios with the local "
            "recording provider and write JSON/Markdown reports to DIR."
        ),
    )
    subparsers = parser.add_subparsers(dest="command")
    validate_parser = subparsers.add_parser(
        "validate",
        help="Validate an inventory file, template, or project directory.",
    )
    validate_parser.add_argument(
        "path",
        type=Path,
        metavar="PATH",
        help="Template/project directory or inventory file to validate.",
    )
    create_parser = subparsers.add_parser(
        "create",
        help="Create a fresh project from a template directory or inventory file.",
    )
    create_parser.add_argument(
        "source",
        type=Path,
        metavar="SOURCE",
        help="Portable .assetgen-template directory or authored inventory file.",
    )
    create_parser.add_argument(
        "destination",
        type=Path,
        metavar="DESTINATION",
        help="New or empty destination directory, conventionally ending .assetgen.",
    )
    create_parser.add_argument(
        "--name",
        help=(
            "Project display name; defaults to the template name or the "
            "destination folder stem."
        ),
    )
    subparsers.add_parser(
        "gui",
        help="Launch the AssetGen desktop shell.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "validate":
        return _validate_command(args.path)
    if args.command == "create":
        return _create_command(args.source, args.destination, args.name)
    if argv is None:
        display_argv = list(sys.argv)
    else:
        display_argv = ["assetgen", *argv]
    if args.acceptance_report is not None:
        # Import Qt lazily so core CLI validation remains Qt-independent.
        from assetgen.acceptance import RecordingImageProvider, run_acceptance
        from assetgen.ui.application import create_application

        create_application(display_argv)
        report = run_acceptance(
            args.acceptance_report, RecordingImageProvider()
        )
        for scenario in report.scenarios:
            print(
                f"{scenario.status.upper()}: {scenario.scenario_id} — "
                f"{scenario.title}"
            )
            if scenario.error:
                print(f"  {scenario.error}")
        json_path = Path(report.report_dir) / "acceptance-report.json"
        print(f"Acceptance report: {json_path}")
        if report.all_passed:
            print("All 9 acceptance scenarios passed.")
            return 0
        failed = [s for s in report.scenarios if not s.passed]
        print(
            f"Acceptance failed: {len(failed)} of {len(report.scenarios)} "
            "scenarios failed.",
            file=sys.stderr,
        )
        return 1
    # Import Qt lazily so core CLI validation remains Qt-independent.
    from assetgen.ui.application import launch_gui, run_smoke_test

    if args.smoke_test:
        return run_smoke_test(display_argv)
    if args.command == "gui" or args.command is None:
        return launch_gui(display_argv)
    parser.error(f"unknown command {args.command!r}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
