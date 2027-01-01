from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


ROOT = Path(__file__).resolve().parents[4]
SCRIPT = ROOT / "skills" / "ppt-master" / "scripts" / "check_uvx_repository.py"


def load_module():
    spec = importlib.util.spec_from_file_location("check_uvx_repository_under_test", SCRIPT)
    if spec is None or spec.loader is None:
        raise AssertionError("unable to load check_uvx_repository.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def run_git(repo: Path, *args: str) -> None:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr}")


class RepositoryUvxScanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module()

    def _new_repo(self, root: Path) -> Path:
        repo = root / "repo"
        repo.mkdir()
        run_git(repo, "init", "-b", "main")
        run_git(repo, "config", "user.name", "Scanner Test")
        run_git(repo, "config", "user.email", "scanner@example.invalid")
        cli = "COMMANDS = {'project': 'project_manager.py'}\nALIASES = {}\n"
        (repo / "cli.py").write_text(cli, encoding="utf-8")
        (repo / "skills" / "ppt-master").mkdir(parents=True)
        (repo / "skills" / "ppt-master" / "cli.py").write_text(cli, encoding="utf-8")
        return repo

    def _commit(self, repo: Path) -> None:
        run_git(repo, "add", ".")
        run_git(repo, "commit", "-m", "scanner fixture")

    def test_scans_root_examples_hidden_workflow_prompt_and_skill_documents(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = self._new_repo(Path(temporary))
            command = "python skills/ppt-master/scripts/project_manager.py\n"
            files = {
                "README.md": command,
                "examples/guide.md": command,
                ".github/workflows/hidden-gate.yml": f"run: {command.strip()}\n",
                ".opencode/command/release.md": command,
                "skills/ppt-master/README.md": command,
            }
            for relative, content in files.items():
                path = repo / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            self._commit(repo)

            violations = self.module.scan_repository(repo)

            self.assertEqual({violation.path for violation in violations}, set(files))
            self.assertTrue(all(violation.line == 1 for violation in violations))
            self.assertTrue(all(violation.rule == "python-script" for violation in violations))

    def test_exact_allowlist_is_path_and_rule_based_not_content_keyword_based(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = self._new_repo(Path(temporary))
            command = "upstream-sync python skills/ppt-master/scripts/project_manager.py\n"
            allowed = repo / "docs" / "zh" / "upstream-sync.md"
            unrelated = repo / "docs" / "other.md"
            allowed.parent.mkdir(parents=True)
            allowed.write_text(command, encoding="utf-8")
            unrelated.write_text(command, encoding="utf-8")
            self._commit(repo)
            before = {path: path.read_bytes() for path in (allowed, unrelated)}

            violations = self.module.scan_repository(repo)

            self.assertEqual({violation.path for violation in violations}, {"docs/other.md"})
            self.assertEqual(before[allowed], allowed.read_bytes())
            self.assertEqual(before[unrelated], unrelated.read_bytes())

    def test_untracked_files_are_not_scanned(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = self._new_repo(Path(temporary))
            self._commit(repo)
            untracked = repo / "README.md"
            untracked.write_text("python skills/ppt-master/scripts/project_manager.py\n", encoding="utf-8")

            self.assertEqual(self.module.scan_repository(repo), [])

    def test_migration_gate_allows_every_python_allowlisted_path(self) -> None:
        migration_path = ROOT / "skills" / "ppt-master" / "scripts" / "check_uvx_migration.py"
        spec = importlib.util.spec_from_file_location(
            "check_uvx_migration_under_test", migration_path
        )
        if spec is None or spec.loader is None:
            raise AssertionError("unable to load check_uvx_migration.py")
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        for relative, rules in self.module.EXPLICIT_ALLOWLIST.items():
            if "python-script" not in rules:
                continue
            covered = relative in migration.ALLOWED_FILES or any(
                relative == directory or relative.startswith(directory)
                for directory in migration.ALLOWED_DIRS
            )
            with self.subTest(relative=relative):
                self.assertTrue(
                    covered,
                    f"{relative} is python-script allowlisted by the scanner but not by the migration gate",
                )

    def test_allowlist_is_scoped_to_the_exact_rule(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = self._new_repo(Path(temporary))
            path = repo / "docs" / "superpowers" / "plans" / "2026-09-10-sync-upstream-ancestry.md"
            path.parent.mkdir(parents=True)
            path.write_text(
                "python skills/ppt-master/scripts/project_manager.py\n"
                "uv run skills/ppt-master/scripts/project_manager.py\n",
                encoding="utf-8",
            )
            self._commit(repo)

            violations = self.module.scan_repository(repo)

            self.assertEqual(len(violations), 1)
            self.assertEqual(violations[0].rule, "uv-run-script")

    def test_tracked_symlink_document_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = self._new_repo(Path(temporary))
            target = repo / "outside.md"
            target.write_text("python skills/ppt-master/scripts/project_manager.py\n", encoding="utf-8")
            link = repo / "README.md"
            try:
                os.symlink(target, link)
            except OSError as exc:
                self.skipTest(f"symlink creation unavailable: {exc}")
            self._commit(repo)

            with self.assertRaises(self.module.ScannerError):
                self.module.scan_repository(repo)

    def test_backslash_continuations_report_the_original_command_line(self) -> None:
        text = (
            "python \\\n"
            "  skills/ppt-master/scripts/project_manager.py\n"
            "uv run \\\n"
            "  skills/ppt-master/scripts/project_manager.py\n"
        )

        violations = self.module.scan_text("README.md", text)

        self.assertEqual([violation.line for violation in violations], [1, 3])
        self.assertEqual([violation.rule for violation in violations], ["python-script", "uv-run-script"])

    def test_windows_symlink_guard_is_covered_without_creating_a_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = self._new_repo(Path(temporary))
            readme = repo / "README.md"
            readme.write_text("python skills/ppt-master/scripts/project_manager.py\n", encoding="utf-8")
            self._commit(repo)
            real_lstat = self.module.os.lstat

            def fake_lstat(path: str | os.PathLike[str]) -> object:
                if Path(path) == readme:
                    return SimpleNamespace(st_mode=self.module.stat.S_IFLNK)
                return real_lstat(path)

            with mock.patch.object(self.module.os, "lstat", side_effect=fake_lstat):
                with self.assertRaises(self.module.ScannerError):
                    self.module.scan_repository(repo)

    def test_legacy_grammar_covers_windows_interpreters_and_uv_run_flags(self) -> None:
        cases = (
            ("python.exe skills/ppt-master/scripts/project_manager.py\n", "python-script"),
            ("python3.12 skills/ppt-master/scripts/project_manager.py\n", "python-script"),
            ("python ./scripts/project_manager.py\n", "python-script"),
            ("python3.12.exe scripts/project_manager.py\n", "python-script"),
            ("uv run --no-sync skills/ppt-master/scripts/project_manager.py\n", "uv-run-script"),
            ("uv run --python 3.12 scripts/project_manager.py\n", "uv-run-script"),
        )
        for text, expected_rule in cases:
            with self.subTest(text=text):
                violations = self.module.scan_text("README.md", text)
                self.assertEqual([violation.rule for violation in violations], [expected_rule])
                self.assertEqual([violation.line for violation in violations], [1])

    def test_legacy_grammar_keeps_first_line_for_flagged_continuations(self) -> None:
        text = (
            "python3.12 \\\n"
            "  skills/ppt-master/scripts/project_manager.py\n"
            "uv run --no-sync \\\n"
            "  ./skills/ppt-master/scripts/project_manager.py\n"
        )

        violations = self.module.scan_text("README.md", text)

        self.assertEqual([violation.line for violation in violations], [1, 3])
        self.assertEqual([violation.rule for violation in violations], ["python-script", "uv-run-script"])

    def test_new_document_roots_are_scanned(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = self._new_repo(Path(temporary))
            command = "python skills/ppt-master/scripts/project_manager.py\n"
            files = {
                ".claude-plugin/plugin.md": command,
                "projects/notes.md": command,
            }
            for relative, content in files.items():
                path = repo / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            self._commit(repo)

            violations = self.module.scan_repository(repo)

            self.assertEqual({violation.path for violation in violations}, set(files))

    def test_scanner_reuses_the_trusted_cli_parser(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = self._new_repo(Path(temporary))
            (repo / "cli.py").write_text(
                "COMMANDS = {'project': 'project_manager.py'}\n"
                "COMMANDS.update({'other': 'other.py'})\n"
                "ALIASES = {}\n",
                encoding="utf-8",
            )
            self._commit(repo)

            with self.assertRaises(self.module.ScannerError):
                self.module.scan_repository(repo)


class DocumentRenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = load_module()
        cls.script_to_command = cls.module.build_script_to_command(
            {
                "project": "project_manager.py",
                "pdf-to-md": "source_to_md/pdf_to_md.py",
                "total-md-split": "total_md_split.py",
            }
        )

    def render(self, text: str, path: str = "README.md") -> str:
        return self.module.render_document(text, path, self.script_to_command)

    def test_registered_forms_render_to_the_uvx_command(self) -> None:
        cases = {
            "python3 skills/ppt-master/scripts/total_md_split.py --input a.md":
                "uvx ppt-master total-md-split --input a.md",
            "python scripts/total_md_split.py": "uvx ppt-master total-md-split",
            # "./scripts/x.py" normalizes to "scripts/x.py", which the trusted
            # scanner (and therefore the renderer) treats as unregistered.
            "python3.12 ./scripts/total_md_split.py":
                "uv run ./scripts/total_md_split.py",
            "python.exe skills/ppt-master/scripts/total_md_split.py":
                "uvx ppt-master total-md-split",
            "python3 ${SKILL_DIR}/scripts/total_md_split.py":
                "uvx ppt-master total-md-split",
            "uv run scripts/total_md_split.py": "uvx ppt-master total-md-split",
            "uv run --with foo scripts/total_md_split.py": "uvx ppt-master total-md-split",
            "python3 skills/ppt-master/scripts/project_manager.py --help":
                "uvx ppt-master project --help",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(self.render(source), expected)

    def test_unregistered_python_forms_become_uv_run(self) -> None:
        self.assertEqual(
            self.render("Run python3 scripts/legacy_tool.py --flag now."),
            "Run uv run scripts/legacy_tool.py --flag now.",
        )
        self.assertEqual(
            self.render("python skills/ppt-master/scripts/legacy_tool.py"),
            "uv run skills/ppt-master/scripts/legacy_tool.py",
        )

    def test_unregistered_uv_run_stays_byte_identical(self) -> None:
        source = "uv run scripts/legacy_tool.py --flag\n"
        self.assertEqual(self.render(source), source)

    def test_allowlisted_paths_and_rules_are_never_rewritten(self) -> None:
        source = "python3 scripts/total_md_split.py\nuv run scripts/total_md_split.py\n"
        self.assertEqual(self.render(source, "docs/zh/upstream-sync.md"), source)
        partial_path = "docs/superpowers/plans/2026-08-03-test-report-fixes.md"
        self.assertEqual(
            self.render("python3 scripts/total_md_split.py", partial_path),
            "python3 scripts/total_md_split.py",
        )
        self.assertEqual(
            self.render("uv run scripts/total_md_split.py", partial_path),
            "uvx ppt-master total-md-split",
        )

    def test_render_is_idempotent(self) -> None:
        source = "python3 scripts/total_md_split.py\nuv run scripts/legacy_tool.py\n"
        once = self.render(source)
        self.assertEqual(self.render(once), once)

    def test_unsafe_registered_command_name_fails_closed(self) -> None:
        mapping = {"total_md_split.py": "Bad Command"}
        with self.assertRaises(self.module.ScannerError):
            self.module.render_document(
                "python3 scripts/total_md_split.py", "README.md", mapping
            )


if __name__ == "__main__":
    unittest.main()
