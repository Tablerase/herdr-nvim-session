#!/usr/bin/env python3
"""Unit and security regression tests for scripts/uninstall.py."""

import contextlib
import io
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
    def _setup_fixture(self, tmp: Path) -> dict[str, Path]:
        state_dir = tmp / "local_state" / "nvim" / "herdr-nvim"
        (state_dir / "sockhash").mkdir(parents=True)
        (state_dir / "sockhash" / "w1_p1.json").write_text("{}", encoding="utf-8")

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
        (plugin_cfg_dir / "settings.toml").write_text("# test\n", encoding="utf-8")

        return {
            "state_dir": state_dir,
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
                    self.assertTrue(fx["state_dir"].exists())
                    self.assertTrue(fx["plugin_cfg_dir"].exists())
                    self.assertTrue(fx["persistence_session"].exists())
                    self.assertTrue(fx["spec_file"].exists())

    def test_yes_all_purges_state_but_preserves_persistence_sessions(self):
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

    def test_refuses_unsafe_deletion_paths_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fx = self._setup_fixture(tmp_path)
            outside = tmp_path / "outside_important"
            outside.mkdir()
            (outside / "keep.txt").write_text("safe", encoding="utf-8")

            # 1. Symlinked state_dir
            sym_state = tmp_path / "sym_state"
            sym_state.symlink_to(outside)

            # 2. Symlinked parent escaping herdr_cfg_dir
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

            # Validate symlinked parent escaping herdr_cfg_dir is rejected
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
