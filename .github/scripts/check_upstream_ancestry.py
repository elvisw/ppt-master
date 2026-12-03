#!/usr/bin/env python3
"""PPT Master - CI upstream ancestry checker.

Validate the recorded upstream marker from Git commit objects only.  This is
an internal GitHub Actions helper, not a user-facing PPT Master command.

Usage:
    python .github/scripts/check_upstream_ancestry.py --head-sha SHA
    python .github/scripts/check_upstream_ancestry.py --base-sha SHA --head-sha SHA

Examples:
    python .github/scripts/check_upstream_ancestry.py --head-sha "$HEAD_SHA"
    python .github/scripts/check_upstream_ancestry.py --base-sha "$BASE_SHA" --head-sha "$HEAD_SHA"

Dependencies:
    None (only uses the Python standard library and Git).
"""

from __future__ import annotations

import argparse
import ast
import copy
import importlib.util
import json
import re
import subprocess
import sys
import tomllib
import types
from dataclasses import dataclass
from pathlib import Path


TARGET_FILE = ".github/upstream-main.sha"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
MARKER_CONTENT_RE = re.compile(rb"^[0-9a-f]{40}\n$")
PROTECTED_PATHS = frozenset(
    {
        ".github/scripts/check_upstream_ancestry.py",
        ".github/scripts/check_sync_candidate.py",
        ".github/scripts/check_release_gates.py",
        ".github/scripts/yaml.py",
        ".gitattributes",
        ".github/release-gate-requirements.in",
        ".github/release-gate-requirements.txt",
        ".github/release-build-requirements.in",
        ".github/release-build-requirements.txt",
        ".github/upstream-overlay-paths.txt",
        ".github/pull.yml",
        ".github/workflows/sync-upstream.yml",
        ".github/workflows/check-upstream-ancestry.yml",
        ".github/workflows/check-uvx-migration.yml",
        ".github/workflows/auto-tag.yml",
        ".github/workflows/publish-pypi.yml",
        ".opencode/command/sync-upstream.md",
        "cli.py",
        "skills/ppt-master/cli.py",
        "skills/ppt-master/scripts/check_cli_sync.py",
        "skills/ppt-master/scripts/check_deps_sync.py",
        "skills/ppt-master/scripts/check_uvx_migration.py",
        "skills/ppt-master/scripts/check_uvx_repository.py",
        "skills/ppt-master/scripts/attribution_guard.py",
        "skills/ppt-master/scripts/auto_fix_uvx.py",
        "skills/ppt-master/scripts/console_encoding.py",
        "skills/ppt-master/scripts/workflow_transcript.py",
        "skills/ppt-master/scripts/tests/test_check_upstream_ancestry.py",
        "skills/ppt-master/scripts/tests/test_check_cli_sync.py",
        "skills/ppt-master/scripts/tests/test_release_gates.py",
        "skills/ppt-master/scripts/tests/test_release_workflows.py",
        "skills/ppt-master/scripts/tests/test_sync_upstream_ownership.py",
        "skills/ppt-master/scripts/tests/test_sync_candidate.py",
        "skills/ppt-master/scripts/tests/test_uvx_repository_scan.py",
        "skills/ppt-master/scripts/tests/test_sync_upstream_workflow.py",
    }
)
OVERLAY_POLICY_FILE = ".github/upstream-overlay-paths.txt"
OVERLAY_MODES = frozenset({"merge", "retain-base"})
# The historical bootstrap repair merge predates the protected overlay policy file.
# Only this exact merge/target pair may fall back to the current trusted HEAD policy.
BOOTSTRAP_MERGE_SHA = "1fcf7154221d1162867248458048f88d863cd80d"
BOOTSTRAP_TARGET_SHA = "09ad58f0d58decc9d30799ca83374ff2604ef16b"
# The only paths a post-merge version-bump commit may change.
VERSION_BUMP_PATHS = frozenset(
    {
        "pyproject.toml",
        "skills/ppt-master/pyproject.toml",
        "uv.lock",
        "skills/ppt-master/uv.lock",
    }
)
PROTECTED_PATHSPECS = (".github/scripts/**", ".github/workflows/**")
# Class A: the two protected CLI mapping files may only gain the deterministic
# upstream command mappings inside the strict sync merge itself.
CLASS_A_CLI_PATHS = ("cli.py", "skills/ppt-master/cli.py")
CLASS_A_SCRIPT_PREFIX = "skills/ppt-master/scripts/"
CLASS_A_MAPPING_NAMES = ("COMMANDS", "COMMAND_DESCRIPTIONS")
MANIFEST_KEYS = frozenset({"base_sha", "target_sha", "verified_sha"})
VERSION_RE = re.compile(rb"(?m)^[ \t]*version[ \t]*=[ \t]*[\"'](\d+)\.(\d+)\.(\d+)[\"'][ \t]*$")


class CheckError(RuntimeError):
    """Represent a fail-closed ancestry check error."""


@dataclass(frozen=True)
class TreeEntry:
    mode: str
    object_type: str
    object_name: str


def _run_git(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=repo,
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise CheckError("Unable to execute Git for the ancestry check") from exc


def _validate_sha(value: str, label: str) -> None:
    if not SHA_RE.fullmatch(value):
        raise CheckError(f"{label} must be a 40-character lowercase SHA")


def _reject_duplicate_manifest_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise CheckError("The manifest contains duplicate keys")
        result[key] = value
    return result


def validate_manifest(
    manifest_path: Path,
    *,
    expected_base_sha: str,
    expected_target_sha: str,
    expected_verified_sha: str,
) -> None:
    """Validate the exact immutable manifest exchanged between sync jobs."""
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise CheckError("The sync manifest is unavailable or is a symlink")
    try:
        raw = manifest_path.read_bytes()
    except OSError as exc:
        raise CheckError("Unable to read the sync manifest") from exc
    try:
        parsed = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_manifest_keys,
            parse_constant=lambda value: (_ for _ in ()).throw(
                CheckError("The manifest contains a non-finite JSON value")
            ),
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CheckError("The sync manifest is not valid UTF-8 JSON") from exc
    if not isinstance(parsed, dict) or set(parsed) != MANIFEST_KEYS:
        raise CheckError("The sync manifest must contain exactly base_sha, target_sha, and verified_sha")

    expected = {
        "base_sha": expected_base_sha,
        "target_sha": expected_target_sha,
        "verified_sha": expected_verified_sha,
    }
    for key in sorted(MANIFEST_KEYS):
        value = parsed[key]
        if not isinstance(value, str):
            raise CheckError(f"The manifest field {key} must be a SHA string")
        _validate_sha(value, f"manifest {key}")
        _validate_sha(expected[key], f"expected {key}")
        if value != expected[key]:
            raise CheckError(f"The manifest field {key} does not match the trusted value")


def _read_project_version(repo: Path, commit_sha: str, path: str, label: str) -> tuple[int, int, int] | None:
    result = _run_git(repo, "show", f"{commit_sha}:{path}")
    if result.returncode != 0:
        return None
    matches = VERSION_RE.findall(result.stdout)
    if len(matches) != 1:
        raise CheckError(f"The {label} package version is missing or ambiguous")
    try:
        return int(matches[0][0]), int(matches[0][1]), int(matches[0][2])
    except ValueError as exc:
        raise CheckError(f"The {label} package version is invalid") from exc


def _verify_version_bump(repo: Path, base_sha: str, head_sha: str) -> None:
    paths = (
        ("pyproject.toml", "root"),
        ("skills/ppt-master/pyproject.toml", "skill"),
    )
    base_versions = [_read_project_version(repo, base_sha, path, label) for path, label in paths]
    head_versions = [_read_project_version(repo, head_sha, path, label) for path, label in paths]
    if not any(version is not None for version in base_versions + head_versions):
        return
    if any(version is None for version in base_versions + head_versions):
        raise CheckError("Both fork package manifests must carry a single semantic version")
    base_root, base_skill = base_versions
    head_root, head_skill = head_versions
    if base_root is None or base_skill is None or head_root is None or head_skill is None:
        raise CheckError("Both fork package manifests must carry a single semantic version")
    if head_root != head_skill:
        raise CheckError("The two fork package versions must match in the sync candidate")
    if head_root <= base_root or head_skill <= base_skill:
        raise CheckError("The sync candidate must bump both fork package versions")


def _require_commit(repo: Path, value: str, label: str) -> None:
    _validate_sha(value, label)
    result = _run_git(repo, "cat-file", "-e", f"{value}^{{commit}}")
    if result.returncode != 0:
        raise CheckError(f"{label} commit object is unavailable")


def _read_path_entry(repo: Path, commit_sha: str, path: str, label: str) -> TreeEntry | None:
    """Read one exact tree entry from a commit object, or None when absent."""
    result = _run_git(repo, "ls-tree", "-z", "--full-tree", commit_sha, "--", path)
    if result.returncode != 0:
        raise CheckError(f"Unable to inspect the {label} commit object")

    records = [record for record in result.stdout.split(b"\0") if record]
    if not records:
        return None
    if len(records) != 1:
        raise CheckError(f"The {label} path is ambiguous in the commit object")

    try:
        metadata, record_path = records[0].split(b"\t", 1)
        mode, object_type, object_name = metadata.decode("ascii").split()
        path_text = record_path.decode("utf-8")
    except (UnicodeDecodeError, ValueError) as exc:
        raise CheckError(f"The {label} tree entry is malformed") from exc
    if path_text != path:
        raise CheckError(f"The {label} tree entry is malformed")
    return TreeEntry(mode, object_type, object_name)


def _read_tree_entry(repo: Path, commit_sha: str, label: str) -> TreeEntry | None:
    return _read_path_entry(repo, commit_sha, TARGET_FILE, label)


def parse_overlay_policy(text: str) -> dict[str, str]:
    """Parse the reviewed exact overlay policy for upstream sync content."""
    policy: dict[str, str] = {}
    for number, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        fields = line.split(None, 2)
        if len(fields) != 3:
            raise CheckError(
                f"The overlay policy line {number} must contain an exact path, mode, and reason"
            )
        path, mode, reason = fields
        if mode not in OVERLAY_MODES:
            raise CheckError(f"The overlay policy mode on line {number} is not approved")
        if (
            not path
            or path.startswith("/")
            or path.startswith("./")
            or path.endswith("/")
            or "\\" in path
            or any(character in path for character in "*?[]")
            or ".." in Path(path).parts
            or not reason.strip()
        ):
            raise CheckError(f"The overlay policy entry on line {number} is not an exact file path")
        if path in policy:
            raise CheckError(f"The overlay policy path on line {number} is duplicated")
        policy[path] = mode
    return policy


def verify_overlay_policy(repo: Path, commit_sha: str) -> dict[str, str]:
    """Require the protected overlay policy at one commit object and parse it."""
    _require_commit(repo, commit_sha, "overlay policy")
    entry = _read_path_entry(repo, commit_sha, OVERLAY_POLICY_FILE, "overlay policy")
    if entry is None:
        raise CheckError("The protected upstream overlay policy is missing")
    _require_regular_blob(entry, "overlay policy")
    result = _run_git(repo, "show", f"{commit_sha}:{OVERLAY_POLICY_FILE}")
    if result.returncode != 0:
        raise CheckError("Unable to read the protected upstream overlay policy")
    try:
        text = result.stdout.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CheckError("The protected upstream overlay policy is not valid UTF-8") from exc
    return parse_overlay_policy(text)


def _read_overlay_policy(repo: Path, commit_sha: str) -> dict[str, str]:
    return verify_overlay_policy(repo, commit_sha)


def _require_regular_blob(entry: TreeEntry, label: str) -> None:
    if entry.mode != "100644" or entry.object_type != "blob":
        raise CheckError(f"The {label} marker entry must be a regular 100644 blob")


def _read_marker(repo: Path, commit_sha: str, label: str) -> str:
    result = _run_git(repo, "show", f"{commit_sha}:{TARGET_FILE}")
    if result.returncode != 0 or not MARKER_CONTENT_RE.fullmatch(result.stdout):
        raise CheckError(
            f"The {label} marker content is invalid; expected one lowercase 40-character SHA"
        )
    return result.stdout.rstrip(b"\n").decode("ascii")


def _is_ancestor(repo: Path, ancestor: str, descendant: str, message: str) -> None:
    result = _run_git(repo, "merge-base", "--is-ancestor", ancestor, descendant)
    if result.returncode == 0:
        return
    if result.returncode == 1:
        raise CheckError(message)
    raise CheckError("Git could not evaluate the required ancestry relationship")


def _verify_target_ancestry(repo: Path, target: str, head_sha: str, upstream_ref: str) -> None:
    _is_ancestor(repo, target, upstream_ref, "The recorded upstream target is not in upstream/main history")
    _is_ancestor(repo, target, head_sha, "The recorded upstream target is not an ancestor of the checked commit")


def _verify_strict_merge(repo: Path, base_sha: str, head_sha: str, target: str) -> str:
    result = _run_git(repo, "rev-list", "--merges", "--parents", f"{base_sha}..{head_sha}")
    if result.returncode != 0:
        raise CheckError("Unable to enumerate merge commits after the PR base")

    matches = []
    for line in result.stdout.decode("ascii", errors="replace").splitlines():
        fields = line.split()
        if len(fields) == 3 and fields[1] == base_sha and fields[2] == target:
            matches.append(fields[0])
    if len(matches) != 1:
        raise CheckError(
            "Expected exactly one two-parent merge with the base as first parent "
            "and the recorded upstream target as second parent"
        )
    return matches[0]


def _tree_snapshot(repo: Path, commit_sha: str, label: str) -> dict[str, TreeEntry]:
    """Return every blob/tree entry in one commit tree, keyed by exact path."""
    result = _run_git(repo, "ls-tree", "-r", "-z", "--full-tree", commit_sha)
    if result.returncode != 0:
        raise CheckError(f"Unable to inspect the {label} tree for content verification")
    snapshot: dict[str, TreeEntry] = {}
    for record in result.stdout.split(b"\0"):
        if not record:
            continue
        try:
            metadata, path = record.split(b"\t", 1)
            mode, object_type, object_name = metadata.decode("ascii").split()
            decoded = path.decode("utf-8")
        except (UnicodeDecodeError, ValueError) as exc:
            raise CheckError(f"The {label} tree contains a malformed entry") from exc
        snapshot[decoded] = TreeEntry(mode, object_type, object_name)
    return snapshot


def _changed_paths(repo: Path, old_sha: str, new_sha: str, *, label: str) -> list[str]:
    """Enumerate every changed path between two immutable commits."""
    result = _run_git(
        repo,
        "diff",
        "--name-only",
        "-z",
        "--no-renames",
        "--no-ext-diff",
        old_sha,
        new_sha,
    )
    if result.returncode != 0:
        raise CheckError(f"Unable to enumerate {label} paths for content verification")
    try:
        return [path.decode("utf-8") for path in result.stdout.split(b"\0") if path]
    except UnicodeDecodeError as exc:
        raise CheckError(f"The {label} diff contains a non-UTF-8 path") from exc


def _merge_base(repo: Path, first_parent: str, target: str) -> str:
    result = _run_git(repo, "merge-base", first_parent, target)
    if result.returncode != 0:
        raise CheckError("Unable to compute the upstream base for content verification")
    value = result.stdout.decode("ascii", errors="replace").strip()
    _validate_sha(value, "computed upstream base")
    return value


def _upstream_changed_paths(
    repo: Path,
    merge_commit: str,
    first_parent: str,
    target: str,
) -> tuple[list[str], str]:
    """Return upstream changes plus the immutable base shared with the fork."""
    upstream_base = _merge_base(repo, first_parent, target)
    return _changed_paths(repo, upstream_base, target, label="upstream"), upstream_base


# Predicate B: deterministic document rendering.  A non-overlay `.md` path may
# differ from the upstream target only by the exact uvx rendering the trusted
# repository scanner derives from the same immutable bytes.
DOCUMENT_RENDERER_PATH = "skills/ppt-master/scripts/check_uvx_repository.py"


def _load_document_renderer(repo: Path, first_parent: str):
    """Load the trusted renderer from the immutable first-parent blob."""
    entry = _read_path_entry(repo, first_parent, DOCUMENT_RENDERER_PATH, "trusted renderer")
    if entry is None or entry.object_type != "blob":
        return None
    source = _read_blob(repo, first_parent, DOCUMENT_RENDERER_PATH, "trusted renderer")
    try:
        code = compile(source, DOCUMENT_RENDERER_PATH, "exec")
    except (SyntaxError, ValueError):
        return None
    module = types.ModuleType("trusted_document_renderer")
    module.__file__ = DOCUMENT_RENDERER_PATH
    sys.modules["trusted_document_renderer"] = module
    exec(code, module.__dict__)  # noqa: S102 - trusted first-parent blob
    return module


def _renderable_document_path(path: str, renderer) -> bool:
    """Return whether predicate B owns one changed path."""
    if not path.endswith(".md"):
        return False
    if path in PROTECTED_PATHS or path.startswith(".github/"):
        return False
    if renderer is None:
        return False
    return not renderer.allowed_rules_for_path(path)


def _merge_cli_commands(repo: Path, merge_commit: str) -> dict[str, str] | None:
    """Read the deterministic command mapping from the sync merge itself."""
    entry = _read_path_entry(repo, merge_commit, "cli.py", "merge CLI mapping")
    if entry is None or entry.object_type != "blob":
        return None
    module = _parse_module(
        _read_blob(repo, merge_commit, "cli.py", "merge CLI mapping"), "cli.py"
    )
    try:
        return _literal_string_mapping(module, "COMMANDS", "merge CLI mapping")
    except CheckError:
        return None


def _rendered_document_blob(
    repo: Path,
    merge_commit: str,
    target: str,
    path: str,
    renderer,
) -> bytes | None:
    """Recompute the exact document bytes the sync merge must carry."""
    commands = _merge_cli_commands(repo, merge_commit)
    if commands is None:
        return None
    target_bytes = _read_blob(repo, target, path, "upstream document")
    try:
        text = target_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CheckError(f"The upstream document {path} is not valid UTF-8") from exc
    try:
        rendered = renderer.render_document(
            text, path, renderer.build_script_to_command(commands)
        )
    except renderer.ScannerError as exc:
        raise CheckError(
            f"The deterministic document rendering for {path} is unavailable: {exc}"
        ) from exc
    return rendered.encode("utf-8")


def _verify_content_boundary(
    repo: Path,
    merge_commit: str,
    first_parent: str,
    target: str,
    policy: dict[str, str],
) -> str:
    """Prove the sync merge carries upstream content or a reviewed overlay resolution."""
    changed, upstream_base = _upstream_changed_paths(repo, merge_commit, first_parent, target)
    if not changed:
        return f"Verified upstream content boundary {merge_commit} (no upstream changes)"
    fork_changed = set(_changed_paths(repo, upstream_base, first_parent, label="fork"))
    diverged = set(changed) & fork_changed
    merge_tree = _tree_snapshot(repo, merge_commit, "sync merge")
    target_tree = _tree_snapshot(repo, target, "upstream target")
    first_tree = _tree_snapshot(repo, first_parent, "fork base")
    renderer = None
    for path in changed:
        merge_entry = merge_tree.get(path)
        target_entry = target_tree.get(path)
        first_entry = first_tree.get(path)
        mode = policy.get(path)
        if mode is None:
            if path in diverged:
                if first_entry == target_entry:
                    if merge_entry != target_entry:
                        raise CheckError(
                            f"The diverged path {path} does not carry the converged upstream content"
                        )
                    continue
                if merge_entry == first_entry:
                    raise CheckError(
                        f"The diverged path {path} silently kept fork content instead of a reviewed resolution"
                    )
                continue
            if merge_entry != target_entry:
                if renderer is None:
                    renderer = _load_document_renderer(repo, first_parent)
                if _renderable_document_path(path, renderer):
                    expected = _rendered_document_blob(
                        repo, merge_commit, target, path, renderer
                    )
                    merge_blob = _read_blob(
                        repo, merge_commit, path, "sync merge document"
                    )
                    if expected is not None and merge_blob == expected:
                        continue
                    raise CheckError(
                        "The sync merge does not carry the deterministic document "
                        f"rendering for the non-overlay path {path}"
                    )
                raise CheckError(
                    f"The sync merge does not carry the upstream content for the non-overlay path {path}"
                )
            continue
        if first_entry == target_entry:
            if merge_entry != target_entry:
                raise CheckError(
                    f"The overlay path {path} must equal upstream content when no adaptation is needed"
                )
            continue
        if mode == "retain-base":
            if merge_entry != first_entry:
                raise CheckError(f"The retain-base overlay path {path} was not kept from the fork base")
        elif merge_entry == first_entry:
            raise CheckError(
                f"The overlay path {path} silently kept fork content instead of a reviewed resolution"
            )
    return f"Verified upstream content boundary {merge_commit} ({len(changed)} upstream paths)"


def _read_blob(repo: Path, commit_sha: str, path: str, label: str) -> bytes:
    result = _run_git(repo, "cat-file", "blob", f"{commit_sha}:{path}")
    if result.returncode != 0:
        raise CheckError(f"The {label} blob {path} is unavailable")
    return result.stdout


def _parse_toml(data: bytes, path: str) -> dict:
    try:
        parsed = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise CheckError(f"The version path {path} is not valid TOML") from exc
    if not isinstance(parsed, dict):
        raise CheckError(f"The version path {path} must contain a TOML table")
    return parsed


def _lock_without_project_version(data: dict, path: str) -> dict:
    packages = data.get("package")
    if not isinstance(packages, list):
        raise CheckError(f"The lock file {path} has no package table")
    roots = []
    for index, package in enumerate(packages):
        if not isinstance(package, dict):
            raise CheckError(f"The lock file {path} has a malformed package entry")
        source = package.get("source")
        if isinstance(source, dict) and set(source) & {"virtual", "editable", "directory"}:
            roots.append(index)
    if len(roots) != 1:
        raise CheckError(f"The lock file {path} must contain exactly one root project package")
    copied = dict(data)
    copied_packages = list(packages)
    root = dict(copied_packages[roots[0]])
    root.pop("version", None)
    copied_packages[roots[0]] = root
    copied["package"] = copied_packages
    return copied


def _verify_version_only_drift(
    repo: Path,
    merge_commit: str,
    head_sha: str,
    path: str,
) -> None:
    """Bound M..HEAD changes for a version path that upstream also changed."""
    merge_data = _parse_toml(_read_blob(repo, merge_commit, path, "merge"), path)
    head_data = _parse_toml(_read_blob(repo, head_sha, path, "candidate head"), path)
    if path.endswith("pyproject.toml"):
        merge_project = merge_data.get("project")
        head_project = head_data.get("project")
        if not isinstance(merge_project, dict) or not isinstance(head_project, dict):
            raise CheckError(f"The pyproject path {path} must define a project table")
        merge_version = merge_project.get("version")
        head_version = head_project.get("version")
        if not isinstance(merge_version, str) or not isinstance(head_version, str):
            raise CheckError(f"The pyproject path {path} must define a string project version")
        merge_project = dict(merge_project)
        head_project = dict(head_project)
        del merge_project["version"]
        del head_project["version"]
        merge_data["project"] = merge_project
        head_data["project"] = head_project
        if merge_data != head_data:
            raise CheckError(
                f"The version path {path} changed beyond the project version field"
            )
        return
    if path.endswith("uv.lock"):
        if _lock_without_project_version(merge_data, path) != _lock_without_project_version(
            head_data, path
        ):
            raise CheckError(
                f"The lock version path {path} changed beyond the root project version"
            )
        return
    raise CheckError(f"The version path {path} has no approved version-only contract")


def _verify_post_merge_drift(
    repo: Path,
    merge_commit: str,
    head_sha: str,
    upstream_changed: list[str],
) -> str:
    """Reject candidate commits after the sync merge that drift from its tree.

    Version paths may differ between the strict merge and the candidate head
    only when upstream did not change them; when upstream did change one, the
    change is constrained to the project version by _verify_version_only_drift.
    Every other upstream-changed path is compared exactly, so a candidate
    commit cannot smuggle a rollback of any resolved path.
    """
    merge_tree = _tree_snapshot(repo, merge_commit, "sync merge")
    head_tree = _tree_snapshot(repo, head_sha, "candidate head")
    changed = set(upstream_changed)
    for path in sorted(changed):
        if path in VERSION_BUMP_PATHS:
            _verify_version_only_drift(repo, merge_commit, head_sha, path)
            continue
        if merge_tree.get(path) != head_tree.get(path):
            raise CheckError(
                f"The candidate changed the upstream path {path} after the sync merge"
            )
    for path in sorted(set(merge_tree) | set(head_tree)):
        if path in changed or path in VERSION_BUMP_PATHS:
            continue
        if merge_tree.get(path) != head_tree.get(path):
            raise CheckError(
                f"The candidate changed the non-version path {path} after the sync merge"
            )
    return f"Verified no post-merge drift on {len(changed)} upstream paths"


def _find_sync_merge(repo: Path, head_sha: str, target: str) -> tuple[str, str]:
    """Locate the unique merge whose second parent is the upstream target."""
    result = _run_git(repo, "rev-list", "--merges", "--parents", head_sha)
    if result.returncode != 0:
        raise CheckError("Unable to enumerate merge commits for content verification")
    matches = []
    for line in result.stdout.decode("ascii", errors="replace").splitlines():
        fields = line.split()
        if len(fields) == 3 and fields[2] == target:
            matches.append((fields[0], fields[1]))
    if len(matches) != 1:
        raise CheckError(
            "Expected exactly one upstream sync merge with the recorded target as second parent"
        )
    return matches[0]


def _policy_from_first_parent(
    repo: Path,
    merge_commit: str,
    first_parent: str,
    target: str,
    fallback_commit: str,
) -> dict[str, str]:
    """Read the overlay policy from the trusted first parent of the sync merge.

    The merge's own policy entry must equal the first-parent entry, so a
    candidate cannot resolve content under a policy of its own choosing.  Only
    the documented bootstrap merge may fall back to the current trusted HEAD
    when the first parent predates the protected policy file.
    """
    first_entry = _read_path_entry(
        repo, first_parent, OVERLAY_POLICY_FILE, "first-parent overlay policy"
    )
    if first_entry is None:
        if merge_commit == BOOTSTRAP_MERGE_SHA and target == BOOTSTRAP_TARGET_SHA:
            print(
                "Notice: bootstrap repair merge 1fcf7154 predates the protected overlay "
                "policy; reading the current trusted HEAD policy once"
            )
            return _read_overlay_policy(repo, fallback_commit)
        raise CheckError(
            "The first parent of the sync merge has no protected upstream overlay policy"
        )
    _require_regular_blob(first_entry, "first-parent overlay policy")
    merge_entry = _read_path_entry(repo, merge_commit, OVERLAY_POLICY_FILE, "merge overlay policy")
    if merge_entry != first_entry:
        raise CheckError("The sync merge changes the protected upstream overlay policy")
    return _read_overlay_policy(repo, first_parent)


def _protected_path_is_carried_from_upstream(
    repo: Path,
    merge_commit: str,
    path: str,
    upstream_target: str,
) -> bool:
    """Return whether one sync merge stores exactly the immutable upstream entry.

    The allowance is limited to paths the immutable upstream target owns, so a
    candidate cannot use it for a fork-only protected file, a deletion, or a
    fork-authored resolution.  Every input is a Git object name: the decision is
    deterministic and cannot read the worktree, the environment, or a policy the
    candidate could edit.
    """
    target_entry = _read_path_entry(repo, upstream_target, path, "upstream target")
    if target_entry is None:
        return False
    merge_entry = _read_path_entry(repo, merge_commit, path, "sync merge")
    return merge_entry == target_entry


@dataclass(frozen=True)
class CliExpectation:
    """Deterministic class-A allowance for one protected CLI mapping file."""

    path: str
    allowed_values: frozenset[str]
    base_commands: tuple[tuple[str, str], ...]
    base_descriptions: tuple[tuple[str, str], ...]
    base_aliases: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class ExemptionPlan:
    """Immutable class-A plan re-derived from Git objects only."""

    cli_expectations: tuple[CliExpectation, ...]
    new_commands: tuple[tuple[str, str], ...]


def _class_a_mismatch(path: str, commit: str) -> CheckError:
    return CheckError(
        f"The protected CLI mapping file {path} in commit {commit} "
        "does not match the deterministic command mapping"
    )


def _parse_module(data: bytes, label: str) -> ast.Module:
    """Parse one immutable blob as Python without touching the worktree."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CheckError(f"The {label} is not valid UTF-8") from exc
    try:
        return ast.parse(text, filename=label)
    except SyntaxError as exc:
        raise CheckError(f"The {label} is not valid Python") from exc


def _literal_string_mapping(module: ast.Module, name: str, label: str) -> dict[str, str]:
    """Read one single top-level literal mapping of string pairs."""
    assignments = [
        node
        for node in module.body
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == name
    ]
    if len(assignments) != 1:
        raise CheckError(f"The {label} must assign {name} exactly once at module level")
    value = assignments[0].value
    if not isinstance(value, ast.Dict):
        raise CheckError(f"The {label} {name} must be a literal dictionary")
    mapping: dict[str, str] = {}
    for key_node, value_node in zip(value.keys, value.values):
        if (
            not isinstance(key_node, ast.Constant)
            or not isinstance(key_node.value, str)
            or not isinstance(value_node, ast.Constant)
            or not isinstance(value_node.value, str)
        ):
            raise CheckError(f"The {label} {name} must contain only string literal pairs")
        if key_node.value in mapping:
            raise CheckError(f"The {label} {name} must not repeat a key")
        mapping[key_node.value] = value_node.value
    return mapping


def _masked_ast_dump(module: ast.Module) -> str:
    """Serialize the module with the two class-A dictionaries masked out."""
    clone = copy.deepcopy(module)
    for statement in clone.body:
        if (
            isinstance(statement, ast.Assign)
            and len(statement.targets) == 1
            and isinstance(statement.targets[0], ast.Name)
            and statement.targets[0].id in CLASS_A_MAPPING_NAMES
        ):
            statement.value = ast.Constant(value="<class-a-mapping>")
    return ast.dump(clone, include_attributes=False)


def _has_main_function(module: ast.Module) -> bool:
    return any(
        isinstance(node, ast.FunctionDef) and node.name == "main" for node in ast.walk(module)
    )


def _class_a_script_relative(path: str) -> str | None:
    """Apply the check_cli_sync.py discovery scope to one changed path."""
    if not path.startswith(CLASS_A_SCRIPT_PREFIX) or not path.endswith(".py"):
        return None
    relative = path[len(CLASS_A_SCRIPT_PREFIX):]
    parts = relative.split("/")
    if any(part.startswith("_") or part == "__pycache__" for part in parts[:-1]):
        return None
    if parts[-1].startswith("__"):
        return None
    return relative


def _class_a_command_hint(script_path: str) -> str:
    """Derive the workflow hint only; the checker never treats it as a contract."""
    relative = script_path[len(CLASS_A_SCRIPT_PREFIX):]
    parts = relative[:-3].split("/")
    if parts[-1] == "server" and len(parts) > 1:
        parts = parts[:-1]
    return parts[-1].replace("_", "-")


def _upstream_added_main_scripts(
    repo: Path,
    upstream_base: str,
    target: str,
) -> frozenset[str]:
    """Return upstream-added scripts that define ``main``; deletions fail closed."""
    result = _run_git(
        repo,
        "diff",
        "--name-status",
        "-z",
        "--no-renames",
        "--no-ext-diff",
        upstream_base,
        target,
    )
    if result.returncode != 0:
        raise CheckError("Unable to enumerate upstream script changes for the CLI exemption")
    tokens = [token for token in result.stdout.split(b"\0") if token]
    if len(tokens) % 2 != 0:
        raise CheckError("The upstream script diff is malformed")
    added: set[str] = set()
    for status_bytes, path_bytes in zip(tokens[0::2], tokens[1::2]):
        try:
            status = status_bytes.decode("ascii")
            path = path_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CheckError("The upstream script diff contains a non-UTF-8 path") from exc
        if _class_a_script_relative(path) is None:
            continue
        if status == "A":
            module = _parse_module(_read_blob(repo, target, path, "upstream script"), path)
            if _has_main_function(module):
                added.add(path)
        elif status == "D":
            entry = _read_path_entry(repo, upstream_base, path, "upstream base script")
            if entry is None or entry.object_type != "blob":
                continue
            module = _parse_module(
                _read_blob(repo, upstream_base, path, "upstream base script"), path
            )
            if _has_main_function(module):
                raise CheckError(
                    "The upstream target deletes or renames a command script; "
                    "the protected CLI mapping cannot be updated deterministically"
                )
    return frozenset(added)


def build_exemption_plan(
    repo: Path,
    base_sha: str,
    merge_commit: str,
    target_sha: str,
) -> ExemptionPlan:
    """Derive the deterministic class-A allowance from immutable Git objects.

    The plan depends only on ``(base_sha, merge_commit, target_sha)``: the
    first-parent ``cli.py`` blobs, the merged target, and the upstream diff are
    read by object name, so repeated runs always produce the same judgment.
    """
    _validate_sha(base_sha, "first parent")
    _validate_sha(target_sha, "upstream target")
    upstream_base = _merge_base(repo, base_sha, target_sha)
    added_scripts = _upstream_added_main_scripts(repo, upstream_base, target_sha)
    expected_values = frozenset(
        path[len(CLASS_A_SCRIPT_PREFIX):] for path in added_scripts
    )
    new_commands = tuple(
        sorted((_class_a_command_hint(path), path[len(CLASS_A_SCRIPT_PREFIX):])
               for path in added_scripts)
    )
    expectations: list[CliExpectation] = []
    for path in CLASS_A_CLI_PATHS:
        entry = _read_path_entry(repo, base_sha, path, "first-parent CLI mapping")
        if entry is None:
            # Synthetic or minimal histories may not ship the fork CLI files;
            # without a first-parent mapping there is nothing to extend, and a
            # merge that introduces the file is still rejected as unprotected.
            continue
        _require_regular_blob(entry, "first-parent CLI mapping")
        module = _parse_module(
            _read_blob(repo, base_sha, path, "first-parent CLI mapping"), path
        )
        expectations.append(
            CliExpectation(
                path=path,
                allowed_values=expected_values,
                base_commands=tuple(
                    sorted(_literal_string_mapping(module, "COMMANDS", path).items())
                ),
                base_descriptions=tuple(
                    sorted(
                        _literal_string_mapping(module, "COMMAND_DESCRIPTIONS", path).items()
                    )
                ),
                base_aliases=tuple(
                    sorted(_literal_string_mapping(module, "ALIASES", path).items())
                ),
            )
        )
    return ExemptionPlan(cli_expectations=tuple(expectations), new_commands=new_commands)


def _verify_class_a_cli_change(
    repo: Path,
    first_parent: str,
    merge_commit: str,
    expectation: CliExpectation,
) -> tuple[dict[str, str], dict[str, str]]:
    """Prove one cli.py change is exactly the deterministic mapping increment."""
    path = expectation.path
    base_module = _parse_module(
        _read_blob(repo, first_parent, path, "first-parent CLI mapping"), path
    )
    merge_module = _parse_module(
        _read_blob(repo, merge_commit, path, "sync merge CLI mapping"), path
    )
    if _masked_ast_dump(base_module) != _masked_ast_dump(merge_module):
        raise _class_a_mismatch(path, merge_commit)
    base_commands = dict(expectation.base_commands)
    base_descriptions = dict(expectation.base_descriptions)
    base_aliases = dict(expectation.base_aliases)
    merge_commands = _literal_string_mapping(merge_module, "COMMANDS", path)
    merge_descriptions = _literal_string_mapping(merge_module, "COMMAND_DESCRIPTIONS", path)
    for key, value in base_commands.items():
        if merge_commands.get(key) != value:
            raise _class_a_mismatch(path, merge_commit)
    for key, value in base_descriptions.items():
        if merge_descriptions.get(key) != value:
            raise _class_a_mismatch(path, merge_commit)
    added_commands = {
        key: value for key, value in merge_commands.items() if key not in base_commands
    }
    added_descriptions = {
        key: value for key, value in merge_descriptions.items() if key not in base_descriptions
    }
    for key, value in added_commands.items():
        if value not in expectation.allowed_values or key in base_aliases:
            raise _class_a_mismatch(path, merge_commit)
    for value in added_descriptions.values():
        if not value.strip():
            raise _class_a_mismatch(path, merge_commit)
    return added_commands, added_descriptions


def _verify_class_a_changes(
    repo: Path,
    first_parent: str,
    merge_commit: str,
    plan: ExemptionPlan | None,
) -> None:
    """Validate both protected cli.py files against one deterministic plan."""
    expectations = (
        {expectation.path: expectation for expectation in plan.cli_expectations}
        if plan is not None
        else {}
    )
    additions = {}
    for path in CLASS_A_CLI_PATHS:
        expectation = expectations.get(path)
        if expectation is None:
            raise _class_a_mismatch(path, merge_commit)
        additions[path] = _verify_class_a_cli_change(
            repo, first_parent, merge_commit, expectation
        )
    root_commands, root_descriptions = additions["cli.py"]
    skill_commands, skill_descriptions = additions["skills/ppt-master/cli.py"]
    if root_commands != skill_commands:
        raise _class_a_mismatch("cli.py", merge_commit)
    if set(root_descriptions) != set(skill_descriptions):
        raise _class_a_mismatch("cli.py", merge_commit)


def _assert_no_protected_changes(
    repo: Path,
    base_sha: str,
    head_sha: str,
    *,
    excluded_ancestors: tuple[str, ...] = (),
    upstream_target: str | None = None,
    exemption_plan: ExemptionPlan | None = None,
) -> None:
    """Reject any commit in the range whose first-parent diff touches a protected path.

    The endpoint diff is insufficient: an intermediate commit could modify a
    protected file and a later commit could restore it.  Each commit is
    therefore compared against its own first parent, merge commits included.
    Commits that are ancestors of the trusted upstream target are not
    candidate-controlled and are excluded when a target is known.

    The single strict sync merge may carry an upstream-owned protected path
    verbatim: each allowed entry then equals the immutable upstream target
    entry for that path, so upstream content is trusted while any fork-authored
    resolution, deletion, or partial edit stays rejected.

    The same strict merge may also extend the two protected CLI mapping files
    with the deterministic class-A command mappings: ``_verify_class_a_changes``
    re-derives that allowance from the immutable first parent and target, so a
    fork-authored mapping edit outside the plan stays rejected.
    """
    arguments = ["rev-list", "--parents", f"{base_sha}..{head_sha}"]
    if excluded_ancestors:
        arguments.append("--not")
        arguments.extend(excluded_ancestors)
    result = _run_git(repo, *arguments)
    if result.returncode != 0:
        raise CheckError("Unable to enumerate PR commits for protected CI file inspection")
    for line in result.stdout.decode("ascii", errors="replace").splitlines():
        fields = line.split()
        if len(fields) < 2:
            continue
        commit, first_parent = fields[0], fields[1]
        is_strict_sync_merge = (
            upstream_target is not None
            and len(fields) == 3
            and first_parent == base_sha
            and fields[2] == upstream_target
        )
        diff = _run_git(
            repo,
            "diff",
            "--no-renames",
            "--name-only",
            "-z",
            first_parent,
            commit,
            "--",
            *sorted(PROTECTED_PATHS),
            *PROTECTED_PATHSPECS,
        )
        if diff.returncode != 0:
            raise CheckError("Unable to inspect protected CI files in the PR diff")
        try:
            changed = [path.decode("utf-8") for path in diff.stdout.split(b"\0") if path]
        except UnicodeDecodeError as exc:
            raise CheckError("The protected CI file diff contains a non-UTF-8 path") from exc
        if not changed:
            continue
        if is_strict_sync_merge and upstream_target is not None:
            class_a_paths = [path for path in changed if path in CLASS_A_CLI_PATHS]
            other_paths = [path for path in changed if path not in CLASS_A_CLI_PATHS]
            if not all(
                _protected_path_is_carried_from_upstream(repo, commit, path, upstream_target)
                for path in other_paths
            ):
                raise CheckError(
                    f"The PR changes a protected CI gate file in commit {commit}"
                )
            if class_a_paths:
                _verify_class_a_changes(repo, first_parent, commit, exemption_plan)
            continue
        raise CheckError(f"The PR changes a protected CI gate file in commit {commit}")


def verify_head_commit(
    repo: Path,
    head_sha: str,
    upstream_ref: str,
    *,
    expected_target_sha: str | None = None,
) -> str:
    """Verify a recorded marker in one commit object and its ancestry."""
    _require_commit(repo, head_sha, "HEAD")
    head_entry = _read_tree_entry(repo, head_sha, "HEAD")
    if head_entry is None:
        raise CheckError("The HEAD marker is missing")
    _require_regular_blob(head_entry, "HEAD")
    target = _read_marker(repo, head_sha, "HEAD")
    if expected_target_sha is not None:
        _validate_sha(expected_target_sha, "expected target")
        if target != expected_target_sha:
            raise CheckError("The recorded upstream target differs from the immutable expected target")
    _verify_target_ancestry(repo, target, head_sha, upstream_ref)
    verify_overlay_policy(repo, head_sha)
    merge_commit, first_parent = _find_sync_merge(repo, head_sha, target)
    policy = _policy_from_first_parent(repo, merge_commit, first_parent, target, head_sha)
    boundary = _verify_content_boundary(repo, merge_commit, first_parent, target, policy)
    return f"Verified recorded upstream ancestry; {boundary}"


def verify_pull_request(
    repo: Path,
    base_sha: str,
    head_sha: str,
    upstream_ref: str,
    *,
    expected_target_sha: str | None = None,
    require_version_bump: bool = False,
    allow_protected_changes: bool = False,
) -> str:
    """Verify the marker transition and strict merge ancestry for a PR."""
    _require_commit(repo, base_sha, "base")
    _require_commit(repo, head_sha, "head")
    base_entry = _read_tree_entry(repo, base_sha, "base")
    head_entry = _read_tree_entry(repo, head_sha, "head")

    sync_mode = expected_target_sha is not None or require_version_bump
    if base_entry is None and head_entry is None:
        if not allow_protected_changes:
            _assert_no_protected_changes(repo, base_sha, head_sha)
        if sync_mode:
            raise CheckError("The sync candidate marker is missing at both ends")
        return "Recorded upstream marker absent at both ends; ordinary PR skipped"
    if base_entry is not None:
        _require_regular_blob(base_entry, "base")
    if head_entry is None:
        raise CheckError("The head marker is deleted")
    _require_regular_blob(head_entry, "head")

    if base_entry is not None and base_entry.object_name == head_entry.object_name:
        if not allow_protected_changes:
            _assert_no_protected_changes(repo, base_sha, head_sha)
        if sync_mode:
            raise CheckError("The sync candidate marker is unchanged")
        return "Recorded upstream marker unchanged; ordinary PR skipped"

    target = _read_marker(repo, head_sha, "head")
    if expected_target_sha is not None:
        _validate_sha(expected_target_sha, "expected target")
        if target != expected_target_sha:
            raise CheckError("The recorded upstream target differs from the immutable expected target")
    _verify_target_ancestry(repo, target, head_sha, upstream_ref)
    merge_commit = _verify_strict_merge(repo, base_sha, head_sha, target)
    if require_version_bump:
        _verify_version_bump(repo, base_sha, head_sha)
    if not allow_protected_changes:
        exemption_plan = build_exemption_plan(repo, base_sha, merge_commit, target)
        _assert_no_protected_changes(
            repo,
            base_sha,
            head_sha,
            excluded_ancestors=(target,),
            upstream_target=target,
            exemption_plan=exemption_plan,
        )
    policy = _policy_from_first_parent(repo, merge_commit, base_sha, target, head_sha)
    boundary = _verify_content_boundary(repo, merge_commit, base_sha, target, policy)
    changed, upstream_base = _upstream_changed_paths(repo, merge_commit, base_sha, target)
    drift = _verify_post_merge_drift(repo, merge_commit, head_sha, changed)
    return f"Verified two-parent merge commit {merge_commit}; {boundary}; {drift}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Internal CI upstream ancestry check.")
    parser.add_argument(
        "--repo",
        default=".",
        help="Git repository containing the objects to inspect (default: current directory)",
    )
    parser.add_argument("--head-sha", help="Commit object to verify")
    parser.add_argument("--base-sha", help="PR base commit; enables marker transition checks")
    parser.add_argument(
        "--upstream-ref",
        help="Fetched upstream ref containing the recorded target, e.g. upstream/main",
    )
    parser.add_argument("--manifest", help="Manifest JSON exchanged between sync jobs")
    parser.add_argument("--expected-base-sha", help="Trusted base SHA for manifest mode")
    parser.add_argument(
        "--expected-target-sha",
        help="Trusted upstream target SHA for manifest or ancestry mode",
    )
    parser.add_argument("--expected-verified-sha", help="Trusted candidate tip SHA for manifest mode")
    parser.add_argument(
        "--require-version-bump",
        action="store_true",
        help="Require both fork package manifests to advance together",
    )
    parser.add_argument(
        "--allow-protected-changes",
        action="store_true",
        help="Allow maintainer-approved CI gate changes while retaining ancestry/content checks",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        repo = Path(args.repo).resolve()
        if not repo.is_dir():
            raise CheckError("The Git repository path is unavailable")
        if args.manifest is not None:
            expected_values = (
                args.expected_base_sha,
                args.expected_target_sha,
                args.expected_verified_sha,
            )
            if any(value is None for value in expected_values):
                raise CheckError("Manifest mode requires all three expected SHA values")
            validate_manifest(
                Path(args.manifest),
                expected_base_sha=args.expected_base_sha,
                expected_target_sha=args.expected_target_sha,
                expected_verified_sha=args.expected_verified_sha,
            )
            print("Verified exact sync manifest")
            return 0
        if args.head_sha is None or args.upstream_ref is None:
            raise CheckError("Ancestry mode requires --head-sha and --upstream-ref")
        if args.require_version_bump and args.base_sha is None:
            raise CheckError("--require-version-bump requires --base-sha")
        if args.base_sha is not None:
            if not args.base_sha:
                raise CheckError("--base-sha was provided with an empty value")
            message = verify_pull_request(
                repo,
                args.base_sha,
                args.head_sha,
                args.upstream_ref,
                expected_target_sha=args.expected_target_sha,
                require_version_bump=args.require_version_bump,
                allow_protected_changes=args.allow_protected_changes,
            )
        else:
            message = verify_head_commit(
                repo,
                args.head_sha,
                args.upstream_ref,
                expected_target_sha=args.expected_target_sha,
            )
    except CheckError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    print(message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
