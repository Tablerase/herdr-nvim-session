#!/usr/bin/env python3
"""Standalone PTY unit tests for the Neovim Lua module (no Herdr server required)."""

import fcntl
import hashlib
import json
import os
import pty
import select
import shutil
import signal
import struct
import subprocess
import tempfile
import termios
import threading
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


class NvimPtySession:
    """Runs Neovim in a real PTY with an isolated runtime & state dir."""

    def __init__(
        self,
        cwd: Path,
        state_dir: Path,
        args: list[str],
        env_extra: dict[str, str],
        cols: int = 120,
        rows: int = 40,
        call_setup: bool = True,
    ) -> None:
        self.cwd = cwd
        self.args = args
        self.master, slave = pty.openpty()
        winsize = struct.pack("HHHH", rows, cols, 0, 0)
        fcntl.ioctl(slave, termios.TIOCSWINSZ, winsize)

        setup_line = 'require("herdr-nvim-session").setup()' if call_setup else ""
        self.init_lua = cwd / f".init_test_{time.time_ns()}.lua"
        self.init_lua.write_text(
            f"""
vim.opt.swapfile = false
vim.opt.rtp:prepend({str(REPO_ROOT)!r})
vim.cmd("runtime plugin/herdr-nvim-session.lua")
{setup_line}
""",
            encoding="utf-8",
        )

        env = os.environ.copy()
        env["HERDR_NVIM_STATE_DIR"] = str(state_dir)
        env["TERM"] = "xterm-256color"
        env.update(env_extra)

        self._stop_drain = threading.Event()
        self._output = bytearray()
        self._lock = threading.Lock()
        self._drain_thread = threading.Thread(target=self._drain, daemon=True)
        self._drain_thread.start()

        self.proc = subprocess.Popen(
            ["nvim", "-u", str(self.init_lua), "-n", *args],
            cwd=str(cwd),
            env=env,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
        )
        os.close(slave)

    def _drain(self) -> None:
        while not self._stop_drain.is_set():
            try:
                r, _, _ = select.select([self.master], [], [], 0.05)
                if r:
                    chunk = os.read(self.master, 8192)
                    if not chunk:
                        break
                    with self._lock:
                        self._output.extend(chunk)
            except OSError:
                break

    def output_text(self) -> str:
        with self._lock:
            return self._output.decode("utf-8", errors="replace")

    def send_ex(self, cmd: str, wait_s: float = 0.2) -> None:
        if self.master < 0:
            raise RuntimeError("PTY master already closed")
        os.write(self.master, b"\x1b:" + cmd.encode("utf-8") + b"\r")
        time.sleep(wait_s)

    def wait_for_file(self, path: Path, timeout_s: float = 5.0) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if path.exists():
                return
            time.sleep(0.05)
        raise AssertionError(f"Timed out waiting for {path}; output:\n{self.output_text()}")

    def close_pty(self) -> None:
        self._stop_drain.set()
        self._drain_thread.join(timeout=1.0)
        if self.master >= 0:
            os.close(self.master)
            self.master = -1

    def wait_exit(self, timeout_s: float = 5.0) -> int:
        rc = self.proc.wait(timeout=timeout_s)
        self.close_pty()
        return rc

    def cleanup(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=3)
        self.close_pty()
        self.init_lua.unlink(missing_ok=True)


@unittest.skipUnless(shutil.which("nvim"), "nvim executable is required")
class TestNvimModuleUnit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="herdr-nvim-unit-"))
        self.proj = self.tmp / "proj"
        self.proj.mkdir()
        self.state_dir = self.tmp / "state"
        self.sock_path = str(self.tmp / "herdr.sock")
        self.sock_hash = hashlib.sha256(self.sock_path.encode()).hexdigest()
        self.pane_dir = self.state_dir / self.sock_hash

        for name, marker in [("alpha.lua", "ALPH"), ("beta.lua", "BETA"), ("gamma.lua", "GAMM")]:
            lines = [f"-- {marker} {i:02d}" for i in range(1, 61)]
            (self.proj / name).write_text("\n".join(lines) + "\n", encoding="utf-8")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def herdr_env(self, pane_id: str, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {
            "HERDR_ENV": "1",
            "HERDR_PANE_ID": pane_id,
            "HERDR_SOCKET_PATH": self.sock_path,
        }
        if extra:
            env.update(extra)
        return env

    def test_sighup_sigterm_sigkill_and_restore(self):
        # 1. Pane 1 saves alpha.lua (line 25) + vsplit beta.lua (line 40) and exits via SIGHUP (PTY close)
        s1 = NvimPtySession(self.proj, self.state_dir, ["alpha.lua"], self.herdr_env("w1:p1"))
        try:
            meta1 = self.pane_dir / "w1_p1.json"
            s1.wait_for_file(meta1)
            s1.send_ex("25")
            s1.send_ex("vsplit beta.lua")
            s1.send_ex("40")
            time.sleep(0.8)  # debounce save
            s1.close_pty()  # SIGHUP
            s1.wait_exit()
            self.assertTrue(meta1.exists())
            self.assertTrue((self.pane_dir / "w1_p1.vim").exists())
        finally:
            s1.cleanup()

        # 2. Pane 2 in SAME cwd saves gamma.lua (line 33) and exits via SIGTERM
        s2 = NvimPtySession(self.proj, self.state_dir, ["gamma.lua"], self.herdr_env("w1:p2"))
        try:
            meta2 = self.pane_dir / "w1_p2.json"
            s2.wait_for_file(meta2)
            s2.send_ex("33")
            time.sleep(0.2)
            os.killpg(s2.proc.pid, signal.SIGTERM)
            s2.wait_exit()
            self.assertTrue(meta2.exists())
            self.assertTrue((self.pane_dir / "w1_p2.vim").exists())
        finally:
            s2.cleanup()

        # 3. Pane 3 in SAME cwd runs SIGKILL after debounced save
        s3 = NvimPtySession(self.proj, self.state_dir, ["alpha.lua"], self.herdr_env("w1:p3"))
        try:
            meta3 = self.pane_dir / "w1_p3.json"
            s3.wait_for_file(meta3)
            time.sleep(0.8)
            os.kill(s3.proc.pid, signal.SIGKILL)
            s3.wait_exit()
            self.assertTrue(meta3.exists())
            self.assertTrue((self.pane_dir / "w1_p3.vim").exists())
        finally:
            s3.cleanup()

        # 4. Restore Pane 1 with HERDR_NVIM_RESTORE=1 and verify exact buffers & cursor lines
        r1 = NvimPtySession(
            self.proj,
            self.state_dir,
            [],
            self.herdr_env("w1:p1", {"HERDR_NVIM_RESTORE": "1"}),
        )
        try:
            probe1 = self.tmp / "probe1.txt"
            time.sleep(0.6)
            r1.send_ex(
                f"lua vim.fn.writefile({{vim.fn.fnamemodify(vim.api.nvim_buf_get_name(0), ':t') .. ':' .. vim.api.nvim_win_get_cursor(0)[1]}}, {str(probe1)!r})"
            )
            r1.wait_for_file(probe1)
            self.assertEqual(probe1.read_text(encoding="utf-8").strip(), "beta.lua:40")
            # Clean quit deletes pane 1 state
            r1.send_ex("qa!")
            r1.wait_exit()
            self.assertFalse((self.pane_dir / "w1_p1.json").exists())
            self.assertFalse((self.pane_dir / "w1_p1.vim").exists())
        finally:
            r1.cleanup()

        # 5. Restore Pane 2 independently (not clobbered by Pane 1!)
        r2 = NvimPtySession(
            self.proj,
            self.state_dir,
            [],
            self.herdr_env("w1:p2", {"HERDR_NVIM_RESTORE": "1"}),
        )
        try:
            probe2 = self.tmp / "probe2.txt"
            time.sleep(0.6)
            r2.send_ex(
                f"lua vim.fn.writefile({{vim.fn.fnamemodify(vim.api.nvim_buf_get_name(0), ':t') .. ':' .. vim.api.nvim_win_get_cursor(0)[1]}}, {str(probe2)!r})"
            )
            r2.wait_for_file(probe2)
            self.assertEqual(probe2.read_text(encoding="utf-8").strip(), "gamma.lua:33")
            r2.send_ex("qa!")
            r2.wait_exit()
        finally:
            r2.cleanup()

    def test_manual_auto_restore_dir_and_plain(self):
        # Save a session first in proj
        s = NvimPtySession(self.proj, self.state_dir, ["beta.lua"], self.herdr_env("w1:p1"))
        try:
            s.wait_for_file(self.pane_dir / "w1_p1.json")
            s.send_ex("22")
            time.sleep(0.8)
            s.send_ex("qa!")
            s.wait_exit()
            self.assertFalse((self.pane_dir / "w1_p1.json").exists())
        finally:
            s.cleanup()

        # Manual `nvim .` restores standalone cwd session
        r_dir = NvimPtySession(self.proj, self.state_dir, ["."], self.herdr_env("w1:p4"))
        try:
            probe = self.tmp / "probe_dir.txt"
            time.sleep(0.6)
            r_dir.send_ex(
                f"lua vim.fn.writefile({{vim.fn.fnamemodify(vim.api.nvim_buf_get_name(0), ':t') .. ':' .. vim.api.nvim_win_get_cursor(0)[1]}}, {str(probe)!r})"
            )
            r_dir.wait_for_file(probe)
            self.assertEqual(probe.read_text(encoding="utf-8").strip(), "beta.lua:22")
            r_dir.send_ex("qa!")
            r_dir.wait_exit()
        finally:
            r_dir.cleanup()

        # Manual plain `nvim` restores standalone cwd session
        r_plain = NvimPtySession(self.proj, self.state_dir, [], self.herdr_env("w1:p4"))
        try:
            probe = self.tmp / "probe_plain.txt"
            time.sleep(0.6)
            r_plain.send_ex(
                f"lua vim.fn.writefile({{vim.fn.fnamemodify(vim.api.nvim_buf_get_name(0), ':t') .. ':' .. vim.api.nvim_win_get_cursor(0)[1]}}, {str(probe)!r})"
            )
            r_plain.wait_for_file(probe)
            self.assertEqual(probe.read_text(encoding="utf-8").strip(), "beta.lua:22")
            r_plain.send_ex("qa!")
            r_plain.wait_exit()
        finally:
            r_plain.cleanup()

    def test_transient_commit_and_user_commands(self):
        commit = self.proj / "COMMIT_EDITMSG"
        commit.write_text("# commit\n", encoding="utf-8")
        sc = NvimPtySession(self.proj, self.state_dir, ["COMMIT_EDITMSG"], self.herdr_env("w1:p5"))
        try:
            time.sleep(0.8)
            self.assertFalse((self.pane_dir / "w1_p5.json").exists())
            sc.send_ex("qa!")
            sc.wait_exit()
        finally:
            sc.cleanup()

        # :HerdrSessionStatus and :HerdrSessionStop work cleanly
        su = NvimPtySession(self.proj, self.state_dir, ["alpha.lua"], self.herdr_env("w1:p6"))
        try:
            meta6 = self.pane_dir / "w1_p6.json"
            su.wait_for_file(meta6)
            su.send_ex("HerdrSessionStatus")
            su.send_ex("HerdrSessionStop")
            time.sleep(0.3)
            self.assertFalse(meta6.exists())
            su.send_ex("qa!")
            su.wait_exit()
        finally:
            su.cleanup()

    def test_zero_config_auto_setup(self):
        # Save without calling require("herdr-nvim-session").setup()
        s = NvimPtySession(self.proj, self.state_dir, ["gamma.lua"], self.herdr_env("w1:p7"), call_setup=False)
        try:
            meta7 = self.pane_dir / "w1_p7.json"
            s.wait_for_file(meta7)
            s.send_ex("42")
            time.sleep(0.2)
            os.killpg(s.proc.pid, signal.SIGTERM)
            s.wait_exit()
            self.assertTrue(meta7.exists())
            self.assertTrue((self.pane_dir / "w1_p7.vim").exists())
        finally:
            s.cleanup()

        # Restore without calling require("herdr-nvim-session").setup()
        r = NvimPtySession(
            self.proj,
            self.state_dir,
            [],
            self.herdr_env("w1:p7", {"HERDR_NVIM_RESTORE": "1"}),
            call_setup=False,
        )
        try:
            probe = self.tmp / "probe_zero_cfg.txt"
            time.sleep(0.6)
            r.send_ex(
                f"lua vim.fn.writefile({{vim.fn.fnamemodify(vim.api.nvim_buf_get_name(0), ':t') .. ':' .. vim.api.nvim_win_get_cursor(0)[1]}}, {str(probe)!r})"
            )
            r.wait_for_file(probe)
            self.assertEqual(probe.read_text(encoding="utf-8").strip(), "gamma.lua:42")
            r.send_ex("qa!")
            r.wait_exit()
            self.assertFalse((self.pane_dir / "w1_p7.json").exists())
            self.assertFalse((self.pane_dir / "w1_p7.vim").exists())
        finally:
            r.cleanup()


if __name__ == "__main__":
    unittest.main()
