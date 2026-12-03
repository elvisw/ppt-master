import pathlib
import sys

SKILL_SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
if str(SKILL_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_SCRIPTS_DIR))

from check_cli_sync import parse_literal_mapping  # noqa: E402
from check_uvx_repository import (  # noqa: E402
    ScannerError,
    build_script_to_command,
    is_document_path,
    render_document,
    tracked_paths,
)


def _document_targets(root: pathlib.Path) -> list[str]:
    """List tracked documents plus any workspace project markdown."""
    targets = [
        path
        for path in tracked_paths(root)
        if path.endswith(".md") and is_document_path(path)
    ]
    for extra in sorted(root.glob("projects/**/*.md")):
        relative = extra.relative_to(root).as_posix()
        if relative not in targets:
            targets.append(relative)
    return sorted(targets)


def main() -> int:
    if str(SKILL_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SKILL_SCRIPTS_DIR))
    try:
        commands = parse_literal_mapping("cli.py", "COMMANDS")
    except ValueError as exc:
        print(f"ERROR: Could not parse COMMANDS dict from cli.py: {exc}", file=sys.stderr)
        return 1
    if not commands:
        print("ERROR: Could not parse COMMANDS dict from cli.py", file=sys.stderr)
        return 1

    script_to_command = build_script_to_command(commands)
    if not script_to_command:
        print("ERROR: Could not parse COMMANDS dict from cli.py", file=sys.stderr)
        return 1

    root = pathlib.Path(".")
    try:
        targets = _document_targets(root)
    except ScannerError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    fixed = 0
    for relative in targets:
        fp = root / relative
        if not fp.exists():
            continue
        try:
            content = fp.read_text(encoding="utf-8")
        except Exception:
            print(f"WARNING: Could not read {fp}", file=sys.stderr)
            continue
        try:
            rendered = render_document(content, relative, script_to_command)
        except ScannerError as exc:
            print(f"ERROR: {relative}: {exc}", file=sys.stderr)
            return 1
        if rendered != content:
            try:
                fp.write_text(rendered, encoding="utf-8")
            except Exception:
                print(f"ERROR: Could not write {fp}", file=sys.stderr)
                return 1
            fixed += 1
            print(f"Fixed: {fp}")

    print(f"Total files auto-fixed: {fixed}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
