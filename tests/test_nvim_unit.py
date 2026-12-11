#!/usr/bin/env python3
"""Standalone PTY unit and security regression tests for the Neovim Lua module."""

import fcntl
import hashlib
import json
import os
import pty
import select
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import termios
import threading
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def pane_stem(pane_id: str) -> str:
    return hashlib.sha256(pane_id.encode("utf-8")).hexdigest()


class NvimPtySession:
    """Runs Neovim in a real PTY with fully isolated XDG/runtime/state directories."""

    def __init__(
        self,
        cwd: Path,
        tmp_root: Path,
        state_dir: Path,
        args: list[str],
        env_extra: dict[str, str],
        cols: int = 120,
        rows: int = 40,
        call_setup: bool = True,
        shada_arg: str | None = "DEFAULT_ISOLATED",
    ) -> None:
        self.cwd = cwd
        self.args = args
        self.master = -1
        self.proc: subprocess.Popen | None = None
        self.init_lua = cwd / f".init_test_{time.time_ns()}.lua"
        self._stop_drain = threading.Event()
        self._output = bytearray()
        self._lock = threading.Lock()
        self._drain_thread: threading.Thread | None = None

        slave = -1
        try:
            self.master, slave = pty.openpty()
            winsize = struct.pack("HHHH", rows, cols, 0, 0)
            fcntl.ioctl(slave, termios.TIOCSWINSZ, winsize)

            setup_line = 'require("herdr-nvim-session").setup()' if call_setup else ""
            self.init_lua.write_text(
                f"""
vim.o.background = "dark"
vim.opt.swapfile = false
vim.opt.rtp:prepend({json.dumps(str(REPO_ROOT))})
vim.cmd("runtime plugin/herdr-nvim-session.lua")
{setup_line}
""",
                encoding="utf-8",
            )

            xdg_root = tmp_root / "xdg"
            for sub in ("config", "data", "state", "cache"):
                (xdg_root / sub).mkdir(parents=True, exist_ok=True)

            env = os.environ.copy()
            env["XDG_CONFIG_HOME"] = str(xdg_root / "config")
            env["XDG_DATA_HOME"] = str(xdg_root / "data")
            env["XDG_STATE_HOME"] = str(xdg_root / "state")
            env["XDG_CACHE_HOME"] = str(xdg_root / "cache")
            env["HERDR_NVIM_STATE_DIR"] = str(state_dir)
            env["TERM"] = "xterm-256color"
            env.pop("NVIM", None)
            env.update(env_extra)

            self._drain_thread = threading.Thread(target=self._drain, daemon=True)
            self._drain_thread.start()

            cmd = ["nvim", "-u", str(self.init_lua), "-n"]
            if shada_arg == "DEFAULT_ISOLATED":
                cmd.extend(["-i", str(xdg_root / "state" / "test.shada")])
            elif shada_arg is not None:
                cmd.extend(["-i", shada_arg])
            cmd.extend(args)

            self.proc = subprocess.Popen(
                cmd,
                cwd=str(cwd),
                env=env,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                start_new_session=True,
            )
        except Exception:
            self.close_pty()
            self.init_lua.unlink(missing_ok=True)
            raise
        finally:
            if slave >= 0:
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
        if self._drain_thread is not None:
            self._drain_thread.join(timeout=1.0)
        if self.master >= 0:
            os.close(self.master)
            self.master = -1

    def wait_exit(self, timeout_s: float = 5.0) -> int:
        assert self.proc is not None
        rc = self.proc.wait(timeout=timeout_s)
        self.close_pty()
        return rc

    def cleanup(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=3)
        self.close_pty()
        self.init_lua.unlink(missing_ok=True)


@unittest.skipUnless(shutil.which("nvim"), "nvim executable is required")
class TestNvimModuleUnit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="herdr-nvim-unit-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.proj = self.tmp / "proj"
        self.proj.mkdir()
        self.state_dir = self.tmp / "state"

        # Bind a real user-owned Unix domain socket so herdr_context() validates it strictly
        self.sock_path = str(self.tmp / "herdr.sock")
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(self.sock_path)
        self._sock.listen(1)
        self.addCleanup(self._sock.close)

        self.sock_hash = hashlib.sha256(self.sock_path.encode()).hexdigest()
        self.pane_dir = self.state_dir / self.sock_hash

        for name, marker in [("alpha.lua", "ALPH"), ("beta.lua", "BETA"), ("gamma.lua", "GAMM")]:
            lines = [f"-- {marker} {i:02d}" for i in range(1, 61)]
            (self.proj / name).write_text("\n".join(lines) + "\n", encoding="utf-8")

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
        p1_stem = pane_stem("w1:p1")
        p2_stem = pane_stem("w1:p2")
        p3_stem = pane_stem("w1:p3")

        s1 = NvimPtySession(self.proj, self.tmp, self.state_dir, ["alpha.lua"], self.herdr_env("w1:p1"))
        try:
            meta1 = self.pane_dir / f"{p1_stem}.json"
            s1.wait_for_file(meta1)
            s1.send_ex("25")
            s1.send_ex("vsplit beta.lua")
            s1.send_ex("40")
            time.sleep(0.8)
            s1.close_pty()  # SIGHUP
            s1.wait_exit()
            self.assertTrue(meta1.exists())
            self.assertTrue((self.pane_dir / f"{p1_stem}.vim").exists())
            self.assertEqual(self.pane_dir.stat().st_mode & 0o777, 0o700)
            self.assertEqual(meta1.stat().st_mode & 0o777, 0o600)
        finally:
            s1.cleanup()

        s2 = NvimPtySession(self.proj, self.tmp, self.state_dir, ["gamma.lua"], self.herdr_env("w1:p2"))
        try:
            meta2 = self.pane_dir / f"{p2_stem}.json"
            s2.wait_for_file(meta2)
            s2.send_ex("33")
            time.sleep(0.2)
            assert s2.proc is not None
            os.killpg(s2.proc.pid, signal.SIGTERM)
            s2.wait_exit()
            self.assertTrue(meta2.exists())
            self.assertTrue((self.pane_dir / f"{p2_stem}.vim").exists())
        finally:
            s2.cleanup()

        s3 = NvimPtySession(self.proj, self.tmp, self.state_dir, ["alpha.lua"], self.herdr_env("w1:p3"))
        try:
            meta3 = self.pane_dir / f"{p3_stem}.json"
            s3.wait_for_file(meta3)
            time.sleep(0.8)
            assert s3.proc is not None
            os.kill(s3.proc.pid, signal.SIGKILL)
            s3.wait_exit()
            self.assertTrue(meta3.exists())
            self.assertTrue((self.pane_dir / f"{p3_stem}.vim").exists())
        finally:
            s3.cleanup()

        r1 = NvimPtySession(
            self.proj,
            self.tmp,
            self.state_dir,
            [],
            self.herdr_env("w1:p1", {"HERDR_NVIM_RESTORE": "1"}),
        )
        try:
            probe1 = self.tmp / "probe1.txt"
            time.sleep(0.6)
            r1.send_ex(
                f"lua vim.fn.writefile({{vim.fn.fnamemodify(vim.api.nvim_buf_get_name(0), ':t') .. ':' .. vim.api.nvim_win_get_cursor(0)[1]}}, {json.dumps(str(probe1))})"
            )
            r1.wait_for_file(probe1)
            self.assertEqual(probe1.read_text(encoding="utf-8").strip(), "beta.lua:40")
            r1.send_ex("qa!")
            r1.wait_exit()
            self.assertFalse((self.pane_dir / f"{p1_stem}.json").exists())
            self.assertFalse((self.pane_dir / f"{p1_stem}.vim").exists())
        finally:
            r1.cleanup()

        r2 = NvimPtySession(
            self.proj,
            self.tmp,
            self.state_dir,
            [],
            self.herdr_env("w1:p2", {"HERDR_NVIM_RESTORE": "1"}),
        )
        try:
            probe2 = self.tmp / "probe2.txt"
            time.sleep(0.6)
            r2.send_ex(
                f"lua vim.fn.writefile({{vim.fn.fnamemodify(vim.api.nvim_buf_get_name(0), ':t') .. ':' .. vim.api.nvim_win_get_cursor(0)[1]}}, {json.dumps(str(probe2))})"
            )
            r2.wait_for_file(probe2)
            self.assertEqual(probe2.read_text(encoding="utf-8").strip(), "gamma.lua:33")
            r2.send_ex("qa!")
            r2.wait_exit()
        finally:
            r2.cleanup()

    def test_manual_auto_restore_dir_and_plain(self):
        p1_stem = pane_stem("w1:p1")
        s = NvimPtySession(self.proj, self.tmp, self.state_dir, ["beta.lua"], self.herdr_env("w1:p1"))
        try:
            s.wait_for_file(self.pane_dir / f"{p1_stem}.json")
            s.send_ex("22")
            time.sleep(0.8)
            s.send_ex("qa!")
            s.wait_exit()
            self.assertFalse((self.pane_dir / f"{p1_stem}.json").exists())
        finally:
            s.cleanup()

        r_dir = NvimPtySession(self.proj, self.tmp, self.state_dir, ["."], self.herdr_env("w1:p4"))
        try:
            probe = self.tmp / "probe_dir.txt"
            time.sleep(0.6)
            r_dir.send_ex(
                f"lua vim.fn.writefile({{vim.fn.fnamemodify(vim.api.nvim_buf_get_name(0), ':t') .. ':' .. vim.api.nvim_win_get_cursor(0)[1]}}, {json.dumps(str(probe))})"
            )
            r_dir.wait_for_file(probe)
            self.assertEqual(probe.read_text(encoding="utf-8").strip(), "beta.lua:22")
            r_dir.send_ex("qa!")
            r_dir.wait_exit()
        finally:
            r_dir.cleanup()

        r_plain = NvimPtySession(self.proj, self.tmp, self.state_dir, [], self.herdr_env("w1:p4"))
        try:
            probe = self.tmp / "probe_plain.txt"
            time.sleep(0.6)
            r_plain.send_ex(
                f"lua vim.fn.writefile({{vim.fn.fnamemodify(vim.api.nvim_buf_get_name(0), ':t') .. ':' .. vim.api.nvim_win_get_cursor(0)[1]}}, {json.dumps(str(probe))})"
            )
            r_plain.wait_for_file(probe)
            self.assertEqual(probe.read_text(encoding="utf-8").strip(), "beta.lua:22")
            r_plain.send_ex("qa!")
            r_plain.wait_exit()
        finally:
            r_plain.cleanup()

    def test_transient_commit_and_user_commands(self):
        p5_stem = pane_stem("w1:p5")
        p6_stem = pane_stem("w1:p6")

        commit = self.proj / "COMMIT_EDITMSG"
        commit.write_text("# commit\n", encoding="utf-8")
        sc = NvimPtySession(self.proj, self.tmp, self.state_dir, ["COMMIT_EDITMSG"], self.herdr_env("w1:p5"))
        try:
            time.sleep(0.8)
            self.assertFalse((self.pane_dir / f"{p5_stem}.json").exists())
            sc.send_ex("qa!")
            sc.wait_exit()
        finally:
            sc.cleanup()

        su = NvimPtySession(self.proj, self.tmp, self.state_dir, ["alpha.lua"], self.herdr_env("w1:p6"))
        try:
            meta6 = self.pane_dir / f"{p6_stem}.json"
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
        p7_stem = pane_stem("w1:p7")
        s = NvimPtySession(
            self.proj,
            self.tmp,
            self.state_dir,
            ["gamma.lua"],
            self.herdr_env("w1:p7"),
            call_setup=False,
        )
        try:
            meta7 = self.pane_dir / f"{p7_stem}.json"
            s.wait_for_file(meta7)
            s.send_ex("42")
            time.sleep(0.2)
            assert s.proc is not None
            os.killpg(s.proc.pid, signal.SIGTERM)
            s.wait_exit()
            self.assertTrue(meta7.exists())
            self.assertTrue((self.pane_dir / f"{p7_stem}.vim").exists())
        finally:
            s.cleanup()

        r = NvimPtySession(
            self.proj,
            self.tmp,
            self.state_dir,
            [],
            self.herdr_env("w1:p7", {"HERDR_NVIM_RESTORE": "1"}),
            call_setup=False,
        )
        try:
            probe = self.tmp / "probe_zero_cfg.txt"
            time.sleep(0.6)
            r.send_ex(
                f"lua vim.fn.writefile({{vim.fn.fnamemodify(vim.api.nvim_buf_get_name(0), ':t') .. ':' .. vim.api.nvim_win_get_cursor(0)[1]}}, {json.dumps(str(probe))})"
            )
            r.wait_for_file(probe)
            self.assertEqual(probe.read_text(encoding="utf-8").strip(), "gamma.lua:42")
            r.send_ex("qa!")
            r.wait_exit()
            self.assertFalse((self.pane_dir / f"{p7_stem}.json").exists())
            self.assertFalse((self.pane_dir / f"{p7_stem}.vim").exists())
        finally:
            r.cleanup()

    def test_security_symlink_and_world_writable_refused(self):
        p8_stem = pane_stem("w1:p8")
        self.pane_dir.mkdir(parents=True, mode=0o700)
        marker = self.tmp / "pwned_symlink.txt"
        evil = self.tmp / "evil.vim"
        evil.write_text(
            f'lua vim.fn.writefile({{"pwned"}}, {json.dumps(str(marker))})\n',
            encoding="utf-8",
        )
        sess_link = self.pane_dir / f"{p8_stem}.vim"
        sess_link.symlink_to(evil)

        r1 = NvimPtySession(
            self.proj,
            self.tmp,
            self.state_dir,
            [],
            self.herdr_env("w1:p8", {"HERDR_NVIM_RESTORE": "1"}),
        )
        try:
            time.sleep(0.7)
            self.assertFalse(marker.exists(), "Symlinked session file must NEVER be sourced!")
            r1.send_ex("qa!")
            r1.wait_exit()
        finally:
            r1.cleanup()

        # Now replace symlink with a real file, but make pane_dir world-writable (0777)
        sess_link.unlink(missing_ok=True)
        sess_link.write_text(
            f'lua vim.fn.writefile({{"pwned"}}, {json.dumps(str(marker))})\n',
            encoding="utf-8",
        )
        os.chmod(self.pane_dir, 0o777)
        r2 = NvimPtySession(
            self.proj,
            self.tmp,
            self.state_dir,
            [],
            self.herdr_env("w1:p8", {"HERDR_NVIM_RESTORE": "1"}),
        )
        try:
            time.sleep(0.7)
            self.assertFalse(marker.exists(), "Session inside 0777 dir must NEVER be sourced!")
            r2.send_ex("qa!")
            r2.wait_exit()
        finally:
            r2.cleanup()

    def test_security_nested_nvim_privacy_flags_sessionoptions_and_newline_env(self):
        p9_stem = pane_stem("w1:p9")
        outer = NvimPtySession(self.proj, self.tmp, self.state_dir, ["alpha.lua"], self.herdr_env("w1:p9"))
        try:
            meta9 = self.pane_dir / f"{p9_stem}.json"
            vim9 = self.pane_dir / f"{p9_stem}.vim"
            outer.wait_for_file(meta9)

            # Set a global secret and verify strip_sensitive_sessionoptions excludes globals
            outer.send_ex("let g:SECRET_TOKEN = 'super_secret_123'")
            outer.send_ex("HerdrSessionSave")
            time.sleep(0.3)
            self.assertNotIn("SECRET_TOKEN", vim9.read_text(encoding="utf-8"))

            # Nested Neovim (NVIM env set) in same pane must NOT overwrite or delete outer state on clean quit
            nested = NvimPtySession(
                self.proj,
                self.tmp,
                self.state_dir,
                ["gamma.lua"],
                self.herdr_env("w1:p9", {"NVIM": "/tmp/fake-outer.sock"}),
            )
            try:
                time.sleep(0.7)
                nested.send_ex("qa!")
                nested.wait_exit()
            finally:
                nested.cleanup()

            self.assertTrue(meta9.exists(), "Nested nvim clean quit deleted outer pane state!")
            self.assertTrue(vim9.exists(), "Nested nvim clean quit deleted outer pane session!")
            self.assertIn("alpha.lua", vim9.read_text(encoding="utf-8"))
            self.assertNotIn("gamma.lua", vim9.read_text(encoding="utf-8"))

            outer.send_ex("qa!")
            outer.wait_exit()
        finally:
            outer.cleanup()

        # Privacy flags (-n + -i NONE => swapfile=false and shada="") must skip saving
        p10_stem = pane_stem("w1:p10")
        priv = NvimPtySession(
            self.proj,
            self.tmp,
            self.state_dir,
            ["alpha.lua"],
            self.herdr_env("w1:p10"),
            shada_arg="NONE",
        )
        try:
            time.sleep(0.8)
            self.assertFalse((self.pane_dir / f"{p10_stem}.json").exists())
            priv.send_ex("qa!")
            priv.wait_exit()
        finally:
            priv.cleanup()

        # Newline in HERDR_NVIM_STATE_DIR must be rejected (no Vimscript command injection)
        pwn_marker = self.tmp / "newline_pwned.txt"
        evil_state_dir = f"/tmp/evil\nlua vim.fn.writefile({{'pwned'}}, {json.dumps(str(pwn_marker))})"
        bad_env = NvimPtySession(
            self.proj,
            self.tmp,
            Path(evil_state_dir),
            ["alpha.lua"],
            self.herdr_env("w1:p11"),
        )
        try:
            time.sleep(0.7)
            self.assertFalse(pwn_marker.exists(), "Newline in HERDR_NVIM_STATE_DIR executed Vimscript!")
            bad_env.send_ex("qa!")
            bad_env.wait_exit()
        finally:
            bad_env.cleanup()

    def test_second_instance_same_cwd_skips_shared_restore_no_swap_conflict(self):
        p20_stem = pane_stem("w1:p20")
        p21_stem = pane_stem("w1:p21")

        s1 = NvimPtySession(self.proj, self.tmp, self.state_dir, ["alpha.lua"], self.herdr_env("w1:p20"))
        s2 = None
        try:
            meta1 = self.pane_dir / f"{p20_stem}.json"
            s1.wait_for_file(meta1)
            pid1 = json.loads(meta1.read_text(encoding="utf-8"))["pid"]
            active1 = self.state_dir / "active" / f"{pid1}.json"
            s1.wait_for_file(active1)
            s1.send_ex("25")
            s1.send_ex("HerdrSessionSave")
            time.sleep(0.3)

            # While s1 is STILL LIVE in self.proj, launch s2 with `nvim .` at the SAME cwd
            s2 = NvimPtySession(self.proj, self.tmp, self.state_dir, ["."], self.herdr_env("w1:p21"))
            time.sleep(0.8)
            probe_s2_init = self.tmp / "probe_s2_init.txt"
            s2.send_ex(
                "lua local names={}; "
                "for _,b in ipairs(vim.api.nvim_list_bufs()) do "
                "if vim.api.nvim_buf_is_valid(b) and vim.bo[b].buflisted then "
                "names[#names+1]=vim.fn.fnamemodify(vim.api.nvim_buf_get_name(b), ':t') "
                "end end; "
                f"vim.fn.writefile({{table.concat(names, ',')}}, {json.dumps(str(probe_s2_init))})"
            )
            s2.wait_for_file(probe_s2_init)
            loaded_in_s2 = probe_s2_init.read_text(encoding="utf-8").strip()
            self.assertNotIn("alpha.lua", loaded_in_s2, f"Second live instance wrongly loaded s1 buffer: {loaded_in_s2}")

            # Open beta.lua in s2 and save both before SIGTERM
            s2.send_ex("edit beta.lua")
            s2.send_ex("30")
            s2.send_ex("HerdrSessionSave")
            meta2 = self.pane_dir / f"{p21_stem}.json"
            s2.wait_for_file(meta2)
            time.sleep(0.3)
            pid2 = json.loads(meta2.read_text(encoding="utf-8"))["pid"]
            active2 = self.state_dir / "active" / f"{pid2}.json"
            self.assertTrue(active2.exists())
            assert s1.proc is not None and s2.proc is not None

            os.killpg(s1.proc.pid, signal.SIGTERM)
            os.killpg(s2.proc.pid, signal.SIGTERM)
            s1.wait_exit()
            s2.wait_exit()

            # Active markers removed on exit, per-pane state preserved on SIGTERM
            self.assertFalse(active1.exists())
            self.assertFalse(active2.exists())
            self.assertTrue(meta1.exists())
            self.assertTrue(meta2.exists())
        finally:
            s1.cleanup()
            if s2 is not None:
                s2.cleanup()

        # Restore BOTH panes simultaneously via HERDR_NVIM_RESTORE=1
        r1 = NvimPtySession(
            self.proj,
            self.tmp,
            self.state_dir,
            [],
            self.herdr_env("w1:p20", {"HERDR_NVIM_RESTORE": "1"}),
        )
        r2 = NvimPtySession(
            self.proj,
            self.tmp,
            self.state_dir,
            [],
            self.herdr_env("w1:p21", {"HERDR_NVIM_RESTORE": "1"}),
        )
        try:
            time.sleep(0.8)
            p1_probe = self.tmp / "probe_r1_multi.txt"
            p2_probe = self.tmp / "probe_r2_multi.txt"
            r1.send_ex(
                f"lua vim.fn.writefile({{vim.fn.fnamemodify(vim.api.nvim_buf_get_name(0), ':t') .. ':' .. vim.api.nvim_win_get_cursor(0)[1]}}, {json.dumps(str(p1_probe))})"
            )
            r2.send_ex(
                f"lua vim.fn.writefile({{vim.fn.fnamemodify(vim.api.nvim_buf_get_name(0), ':t') .. ':' .. vim.api.nvim_win_get_cursor(0)[1]}}, {json.dumps(str(p2_probe))})"
            )
            r1.wait_for_file(p1_probe)
            r2.wait_for_file(p2_probe)
            self.assertEqual(p1_probe.read_text(encoding="utf-8").strip(), "alpha.lua:25")
            self.assertEqual(p2_probe.read_text(encoding="utf-8").strip(), "beta.lua:30")
            r1.send_ex("qa!")
            r2.send_ex("qa!")
            r1.wait_exit()
            r2.wait_exit()
        finally:
            r1.cleanup()
            r2.cleanup()

        # After both quit, manual `nvim .` DOES auto-restore again
        r3 = NvimPtySession(self.proj, self.tmp, self.state_dir, ["."], self.herdr_env("w1:p22"))
        try:
            time.sleep(0.7)
            p3_probe = self.tmp / "probe_r3_after_quit.txt"
            r3.send_ex(
                f"lua vim.fn.writefile({{vim.fn.fnamemodify(vim.api.nvim_buf_get_name(0), ':t')}}, {json.dumps(str(p3_probe))})"
            )
            r3.wait_for_file(p3_probe)
            self.assertIn(p3_probe.read_text(encoding="utf-8").strip(), {"alpha.lua", "beta.lua"})
            r3.send_ex("qa!")
            r3.wait_exit()
        finally:
            r3.cleanup()

    def test_dead_active_pid_cleaned_and_allows_restore(self):
        s = NvimPtySession(self.proj, self.tmp, self.state_dir, ["gamma.lua"], self.herdr_env("w1:p23"))
        try:
            s.wait_for_file(self.pane_dir / f"{pane_stem('w1:p23')}.json")
            s.send_ex("19")
            s.send_ex("HerdrSessionSave")
            time.sleep(0.3)
            s.send_ex("qa!")
            s.wait_exit()
        finally:
            s.cleanup()

        active_dir = self.state_dir / "active"
        active_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(active_dir, 0o700)
        stale_pid_file = active_dir / "99999999.json"
        stale_pid_file.write_text(
            json.dumps({"pid": 99999999, "cwd": str(self.proj.resolve()), "updated_at": 1}) + "\n",
            encoding="utf-8",
        )
        os.chmod(stale_pid_file, 0o600)

        r = NvimPtySession(self.proj, self.tmp, self.state_dir, ["."], self.herdr_env("w1:p24"))
        try:
            time.sleep(0.7)
            probe = self.tmp / "probe_dead_pid.txt"
            r.send_ex(
                f"lua vim.fn.writefile({{vim.fn.fnamemodify(vim.api.nvim_buf_get_name(0), ':t') .. ':' .. vim.api.nvim_win_get_cursor(0)[1]}}, {json.dumps(str(probe))})"
            )
            r.wait_for_file(probe)
            self.assertEqual(probe.read_text(encoding="utf-8").strip(), "gamma.lua:19")
            self.assertFalse(stale_pid_file.exists(), "Stale dead PID marker should have been pruned!")
            r.send_ex("qa!")
            r.wait_exit()
        finally:
            r.cleanup()


if __name__ == "__main__":
    unittest.main()
