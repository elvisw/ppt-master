#!/usr/bin/env python3
"""PPT Master project management helpers.

Usage:
    uvx ppt-master project init <project_name> [--format <registered_format>] [--dir <path>]
    uvx ppt-master project import-sources <project_path> <source1> [<source2> ...] [--move | --copy]
    uvx ppt-master project scaffold-spec <project_path>
    uvx ppt-master project scaffold-lock <project_path>
    uvx ppt-master project validate <project_path>
    uvx ppt-master project info <project_path>
    uvx ppt-master project page-context <project_path> P07 [--record-usage]
    uvx ppt-master project page-context-report <project_path>
    uvx ppt-master project next-commands <project_path> [--stage STAGE]

Examples:
    uvx ppt-master project init demo
    uvx ppt-master project init widescreen --format ppt169
    uvx ppt-master project validate projects/demo

Dependencies:
    Same as project_management.cli.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from attribution_guard import require_skill_integrity  # noqa: E402
from console_encoding import configure_utf8_stdio  # noqa: E402

configure_utf8_stdio()

from project_management.cli import (  # noqa: E402
    BITMAP_IMAGE_SUFFIXES,
    IMAGE_ASSET_SUFFIXES,
    SOURCE_DIRNAME,
    SOURCE_TO_MD_TOOLS_DIR,
    TABLE_TEXT_SUFFIXES,
    TEXT_SOURCE_SUFFIXES,
    TOOLS_DIR,
    ProjectManager,
    build_parser,
    derive_url_basename,
    is_url,
    is_within_path,
    main,
    sanitize_name,
)
from project_management.paths import (  # noqa: E402
    REPO_ROOT,
    SKILL_DIR,
    projects_root,
)

PROJECTS_ROOT = projects_root()

__all__ = [
    "BITMAP_IMAGE_SUFFIXES",
    "IMAGE_ASSET_SUFFIXES",
    "PROJECTS_ROOT",
    "REPO_ROOT",
    "SKILL_DIR",
    "SOURCE_DIRNAME",
    "SOURCE_TO_MD_TOOLS_DIR",
    "TABLE_TEXT_SUFFIXES",
    "TEXT_SOURCE_SUFFIXES",
    "TOOLS_DIR",
    "ProjectManager",
    "build_parser",
    "derive_url_basename",
    "is_url",
    "is_within_path",
    "main",
    "projects_root",
    "sanitize_name",
]


if __name__ == "__main__":
    require_skill_integrity()
    raise SystemExit(main())
