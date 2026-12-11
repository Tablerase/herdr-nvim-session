#!/usr/bin/env python3
"""Unit and safety regression tests for scripts/uninstall.py."""

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import uninstall  # noqa: E402


class TestDetectHerdrPluginMode(unittest.TestCase):
    def test_detects_github_local_and_missing(self):
        github_out = (
            "1 plugin installed:\n"
            "- tablerase.herdr-nvim-session (herdr-nvim-session) enabled [github:Tablerase/herdr-nvim-session@abc]\n"
        )
        local_out = (
            "1 plugin installed:\n"
            "- tablerase.herdr-nvim-session (herdr-nvim-session) enabled [local:/home/user/herdr-nvim-session]\n"
        )
        other_out = (
            "1 plugin installed:\n"
            "- someone.tablerase.herdr-nvim-session-fork (fork) enabled [github:foo/bar]\n"
        )
        empty_out = "No plugins installed.\n"

        with mock.patch("shutil.which", return_value="/usr/bin/herdr"):
            with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, github_out, "")):
                self.assertEqual(uninstall.detect_herdr_plugin_mode("herdr"), "github")

            with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, local_out, "")):
                self.assertEqual(uninstall.detect_herdr_plugin_mode("herdr"), "local")

            with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, other_out, "")):
                self.assertIsNone(uninstall.detect_herdr_plugin_mode("herdr"))

            with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, empty_out, "")):
                self.assertIsNone(uninstall.detect_herdr_plugin_mode("herdr"))

        with mock.patch("shutil.which", return_value=None):
            self.assertIsNone(uninstall.detect_herdr_plugin_mode("herdr"))


class TestFindNvimReferences(unittest.TestCase):
    def test_scans_only_relevant_config_files_and_skips_fifos(self):
        with tempfile.TemporaryDirectory() as tmp:
            nvim_dir = Path(tmp) / "nvim"
            (nvim_dir / "lua" / "plugins").mkdir(parents=True)
            (nvim_dir / "lua" / "lazy" / "ignored").mkdir(parents=True)

            init_lua = nvim_dir / "init.lua"
            init_lua.write_text("-- plain init\n", encoding="utf-8")

            plugin_spec = nvim_dir / "lua" / "plugins" / "persistence.lua"
            plugin_spec.write_text('return { "Tablerase/herdr-nvim-session", lazy = false }\n', encoding="utf-8")

            unrelated = nvim_dir / "lua" / "plugins" / "theme.lua"
            unrelated.write_text('return { "folke/tokyonight.nvim" }\n', encoding="utf-8")

            ignored = nvim_dir / "lua" / "lazy" / "ignored" / "foo.lua"
            ignored.write_text("-- herdr-nvim-session\n", encoding="utf-8")

            fifo_lua = nvim_dir / "lua" / "plugins" / "fifo.lua"
            os.mkfifo(fifo_lua)

            refs = uninstall.find_nvim_config_references(nvim_dir)
            self.assertEqual(refs, [plugin_spec])


class TestUninstallExecution(unittest.TestCase):
    def _write_valid_plugin_artifacts(self, state_dir: Path) -> tuple[Path, Path, Path, Path]:
        sock_path = "/tmp/test/herdr.sock"
        sock_hash = hashlib.sha256(sock_path.encode("utf-8")).hexdigest()
        pane_id = "w1:p1"
        pane_hash = hashlib.sha256(pane_id.encode("utf-8")).hexdigest()
        cwd_hash = hashlib.sha256(b"/tmp/proj").hexdigest()

        sock_dir = state_dir / sock_hash
        sock_dir.mkdir(parents=True)
        meta = sock_dir / f"{pane_hash}.json"
        meta.write_text(
            json.dumps({"pane_id": pane_id, "socket_path": sock_path, "cwd": "/tmp/proj"}),
            encoding="utf-8",
        )
        pane_vim = sock_dir / f"{pane_hash}.vim"
        pane_vim.write_text("let SessionLoad = 1\nset shortmess+=aoO\n", encoding="utf-8")

        cwd_dir = state_dir / "cwd"
        cwd_dir.mkdir(parents=True)
        cwd_vim = cwd_dir / f"{cwd_hash}.vim"
        cwd_vim.write_text("let SessionLoad = 1\n", encoding="utf-8")

        active_dir = state_dir / "active"
        active_dir.mkdir(parents=True)
        active_pid = active_dir / "12345.json"
        active_pid.write_text(json.dumps({"pid": 12345, "cwd": "/tmp/proj", "updated_at": 1}), encoding="utf-8")

        return meta, pane_vim, cwd_vim, active_pid

    def _setup_fixture(self, tmp: Path) -> dict[str, Path]:
        state_dir = tmp / "local_state" / "nvim" / "herdr-nvim-session"
        meta, pane_vim, cwd_vim, active_pid = self._write_valid_plugin_artifacts(state_dir)

        persistence_dir = tmp / "local_state" / "nvim" / "sessions"
        persistence_dir.mkdir(parents=True)
        persistence_session = persistence_dir / "%tmp%proj.vim"
        persistence_session.write_text("let SessionLoad = 1\n", encoding="utf-8")

        nvim_dir = tmp / "config" / "nvim"
        (nvim_dir / "lua" / "plugins").mkdir(parents=True)
        spec_file = nvim_dir / "lua" / "plugins" / "herdr.lua"
        spec_file.write_text('return { "Tablerase/herdr-nvim-session" }\n', encoding="utf-8")

        herdr_dir = tmp / "config" / "herdr"
        plugin_cfg_dir = herdr_dir / "plugins" / "config" / uninstall.PLUGIN_ID
        plugin_cfg_dir.mkdir(parents=True)

        return {
            "state_dir": state_dir,
            "meta": meta,
            "pane_vim": pane_vim,
            "cwd_vim": cwd_vim,
            "active_pid": active_pid,
            "persistence_dir": persistence_dir,
            "persistence_session": persistence_session,
            "nvim_dir": nvim_dir,
            "spec_file": spec_file,
            "herdr_dir": herdr_dir,
            "plugin_cfg_dir": plugin_cfg_dir,
        }

    def _base_args(self, fx: dict[str, Path]) -> list[str]:
        return [
            "--state-dir",
            str(fx["state_dir"]),
            "--nvim-config-dir",
            str(fx["nvim_dir"]),
            "--herdr-config-dir",
            str(fx["herdr_dir"]),
        ]

    def test_no_rmtree_anywhere_in_uninstaller(self):
        source = (REPO_ROOT / "scripts" / "uninstall.py").read_text(encoding="utf-8")
        self.assertNotIn("rmtree", source)

    def test_dry_run_makes_no_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = self._setup_fixture(Path(tmp))
            stdout = io.StringIO()
            with (
                mock.patch("shutil.which", return_value="/usr/bin/herdr"),
                mock.patch.object(uninstall, "detect_herdr_plugin_mode", return_value="local"),
                mock.patch("subprocess.run") as mock_run,
                contextlib.redirect_stdout(stdout),
            ):
                rc = uninstall.run_uninstall([*self._base_args(fx), "--dry-run", "--all"], is_tty=False)

            self.assertEqual(rc, 0)
            mock_run.assert_not_called()
            self.assertTrue(fx["state_dir"].exists())
            self.assertTrue(fx["plugin_cfg_dir"].exists())
            self.assertTrue(fx["spec_file"].exists())
            self.assertIn("unlink tablerase.herdr-nvim-session", stdout.getvalue())
            self.assertIn("Delete 4 plugin session file(s)", stdout.getvalue())

    def test_non_tty_without_yes_or_dry_run_exits_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = self._setup_fixture(Path(tmp))
            stdout, stderr = io.StringIO(), io.StringIO()
            with (
                mock.patch("shutil.which", return_value="/usr/bin/herdr"),
                mock.patch.object(uninstall, "detect_herdr_plugin_mode", return_value="github"),
                mock.patch("subprocess.run") as mock_run,
                contextlib.redirect_stdout(stdout),
                contextlib.redirect_stderr(stderr),
            ):
                rc = uninstall.run_uninstall(self._base_args(fx), is_tty=False)

            self.assertEqual(rc, 2)
            mock_run.assert_not_called()
            self.assertTrue(fx["state_dir"].exists())
            self.assertIn("--yes", stderr.getvalue())

    def test_yes_default_keeps_state_and_unregisters_plugin(self):
        for mode, expected_subcmd in [("local", "unlink"), ("github", "uninstall")]:
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory() as tmp:
                    fx = self._setup_fixture(Path(tmp))
                    stdout = io.StringIO()
                    with (
                        mock.patch("shutil.which", return_value="/usr/bin/herdr"),
                        mock.patch.object(uninstall, "detect_herdr_plugin_mode", return_value=mode),
                        mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as mock_run,
                        contextlib.redirect_stdout(stdout),
                    ):
                        rc = uninstall.run_uninstall([*self._base_args(fx), "--yes"], is_tty=False)

                    self.assertEqual(rc, 0)
                    mock_run.assert_called_once_with(
                        ["/usr/bin/herdr", "plugin", expected_subcmd, uninstall.PLUGIN_ID],
                        check=True,
                        timeout=uninstall.HERDR_TIMEOUT_S,
                    )
                    self.assertTrue(fx["meta"].exists())
                    self.assertTrue(fx["pane_vim"].exists())
                    self.assertTrue(fx["cwd_vim"].exists())
                    self.assertTrue(fx["plugin_cfg_dir"].exists())
                    self.assertTrue(fx["persistence_session"].exists())
                    self.assertTrue(fx["spec_file"].exists())

    def test_yes_all_purges_verified_state_and_empty_dirs_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = self._setup_fixture(Path(tmp))
            stdout = io.StringIO()
            with (
                mock.patch("shutil.which", return_value="/usr/bin/herdr"),
                mock.patch.object(uninstall, "detect_herdr_plugin_mode", return_value="github"),
                mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as mock_run,
                contextlib.redirect_stdout(stdout),
            ):
                rc = uninstall.run_uninstall([*self._base_args(fx), "--yes", "--all"], is_tty=False)

            self.assertEqual(rc, 0)
            mock_run.assert_called_once_with(
                ["/usr/bin/herdr", "plugin", "uninstall", uninstall.PLUGIN_ID],
                check=True,
                timeout=uninstall.HERDR_TIMEOUT_S,
            )
            self.assertFalse(fx["state_dir"].exists())
            self.assertFalse(fx["plugin_cfg_dir"].exists())
            self.assertTrue(fx["persistence_session"].exists())
            self.assertTrue(fx["spec_file"].exists())

    def test_keep_herdr_plugin_with_purge_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = self._setup_fixture(Path(tmp))
            stdout = io.StringIO()
            with (
                mock.patch("shutil.which", return_value="/usr/bin/herdr"),
                mock.patch.object(uninstall, "detect_herdr_plugin_mode", return_value="local"),
                mock.patch("subprocess.run") as mock_run,
                contextlib.redirect_stdout(stdout),
            ):
                rc = uninstall.run_uninstall(
                    [*self._base_args(fx), "--yes", "--keep-herdr-plugin", "--purge-state"],
                    is_tty=False,
                )

            self.assertEqual(rc, 0)
            mock_run.assert_not_called()
            self.assertFalse(fx["state_dir"].exists())
            self.assertFalse(fx["plugin_cfg_dir"].exists())
            self.assertTrue(fx["persistence_session"].exists())

    def test_preserves_foreign_user_files_inside_state_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # Simulate user mistakenly pointing --state-dir at a folder containing personal documents!
            docs_dir = tmp_path / "Documents"
            docs_dir.mkdir()
            meta, pane_vim, cwd_vim, active_pid = self._write_valid_plugin_artifacts(docs_dir)

            foreign_active = docs_dir / "active" / "99999.json"
            foreign_active.write_text('{"unrelated": true}\n', encoding="utf-8")

            notes = docs_dir / "notes.txt"
            notes.write_text("important personal notes", encoding="utf-8")
            subdir = docs_dir / "my-project"
            subdir.mkdir()
            doc_md = subdir / "doc.md"
            doc_md.write_text("# important project\n", encoding="utf-8")

            # Foreign 64-hex .vim file WITHOUT 'let SessionLoad = 1' header
            fake_hex = hashlib.sha256(b"user-script").hexdigest()
            foreign_vim = docs_dir / "cwd" / f"{fake_hex}.vim"
            foreign_vim.write_text('" user vimscript, not a session\n', encoding="utf-8")

            # Symlink inside state dir pointing outside
            outside = tmp_path / "outside.txt"
            outside.write_text("untouched", encoding="utf-8")
            sym_inside = docs_dir / "cwd" / "link.vim"
            sym_inside.symlink_to(outside)

            nvim_dir = tmp_path / "nvim"
            nvim_dir.mkdir()
            herdr_dir = tmp_path / "herdr"
            herdr_dir.mkdir()

            stdout = io.StringIO()
            with (
                mock.patch("shutil.which", return_value="/usr/bin/herdr"),
                mock.patch.object(uninstall, "detect_herdr_plugin_mode", return_value=None),
                contextlib.redirect_stdout(stdout),
            ):
                rc = uninstall.run_uninstall(
                    [
                        "--state-dir",
                        str(docs_dir),
                        "--nvim-config-dir",
                        str(nvim_dir),
                        "--herdr-config-dir",
                        str(herdr_dir),
                        "--yes",
                        "--all",
                    ],
                    is_tty=False,
                )

            self.assertEqual(rc, 0)
            # Verified plugin files were removed:
            self.assertFalse(meta.exists())
            self.assertFalse(pane_vim.exists())
            self.assertFalse(cwd_vim.exists())
            self.assertFalse(active_pid.exists())
            # ALL user files, directories, and symlinks survived untouched:
            self.assertTrue(docs_dir.exists())
            self.assertEqual(foreign_active.read_text(encoding="utf-8"), '{"unrelated": true}\n')
            self.assertEqual(notes.read_text(encoding="utf-8"), "important personal notes")
            self.assertEqual(doc_md.read_text(encoding="utf-8"), "# important project\n")
            self.assertEqual(foreign_vim.read_text(encoding="utf-8"), '" user vimscript, not a session\n')
            self.assertTrue(sym_inside.is_symlink())
            self.assertEqual(outside.read_text(encoding="utf-8"), "untouched")

    def test_preserves_non_empty_plugin_config_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = self._setup_fixture(Path(tmp))
            user_cfg = fx["plugin_cfg_dir"] / "custom.toml"
            user_cfg.write_text("# user file\n", encoding="utf-8")

            stdout = io.StringIO()
            with (
                mock.patch("shutil.which", return_value="/usr/bin/herdr"),
                mock.patch.object(uninstall, "detect_herdr_plugin_mode", return_value=None),
                contextlib.redirect_stdout(stdout),
            ):
                rc = uninstall.run_uninstall([*self._base_args(fx), "--yes", "--all"], is_tty=False)

            self.assertEqual(rc, 0)
            self.assertTrue(fx["plugin_cfg_dir"].exists())
            self.assertTrue(user_cfg.exists())
            self.assertIn("preserved non-empty directory", stdout.getvalue())

    def test_refuses_unsafe_deletion_paths_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fx = self._setup_fixture(tmp_path)
            outside = tmp_path / "outside_important"
            outside.mkdir()
            (outside / "keep.txt").write_text("safe", encoding="utf-8")

            sym_state = tmp_path / "sym_state"
            sym_state.symlink_to(outside)

            escaped_cfg_parent = tmp_path / "escaped_herdr_cfg"
            escaped_cfg_parent.mkdir()
            (escaped_cfg_parent / "plugins").mkdir()
            (escaped_cfg_parent / "plugins" / "config").symlink_to(outside)

            unsafe_targets = [
                Path("/"),
                Path.home(),
                sym_state,
                Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state")) / "nvim" / "sessions",
            ]
            for bad_state in unsafe_targets:
                if not bad_state.exists() and not bad_state.is_symlink():
                    continue
                stderr = io.StringIO()
                with (
                    mock.patch("shutil.which", return_value="/usr/bin/herdr"),
                    mock.patch.object(uninstall, "detect_herdr_plugin_mode", return_value=None),
                    contextlib.redirect_stderr(stderr),
                ):
                    rc = uninstall.run_uninstall(
                        [
                            "--state-dir",
                            str(bad_state),
                            "--nvim-config-dir",
                            str(fx["nvim_dir"]),
                            "--herdr-config-dir",
                            str(fx["herdr_dir"]),
                            "--yes",
                            "--all",
                        ],
                        is_tty=False,
                    )
                self.assertEqual(rc, 1, f"Expected refusal for {bad_state}")
            self.assertTrue((outside / "keep.txt").exists())

            (outside / uninstall.PLUGIN_ID).mkdir()
            ok, reason = uninstall.validate_deletable_dir(
                escaped_cfg_parent / "plugins" / "config" / uninstall.PLUGIN_ID,
                expected_parent=escaped_cfg_parent,
                expected_name=uninstall.PLUGIN_ID,
            )
            self.assertFalse(ok)
            self.assertIn("outside", reason)

    def test_eof_on_interactive_prompt_aborts_safely(self):
        with mock.patch("sys.stdin", io.StringIO("")):
            self.assertFalse(uninstall.prompt_yes_no("Delete?", default_yes=True))


if __name__ == "__main__":
    unittest.main()
