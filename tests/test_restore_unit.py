#!/usr/bin/env python3
"""Unit and security regression tests for scripts/restore.py."""

import hashlib
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import restore  # noqa: E402


class TestStateDirAndCommands(unittest.TestCase):
    def test_state_dir_for_socket_variants(self):
        sock = "/tmp/herdr-test/herdr.sock"
        expected_hash = hashlib.sha256(sock.encode()).hexdigest()

        with mock.patch.dict(os.environ, {"HERDR_NVIM_STATE_DIR": "/custom/state"}, clear=False):
            self.assertEqual(
                restore.state_dir_for_socket(sock),
                Path("/custom/state") / expected_hash,
            )

        # Reject relative or newline-tainted HERDR_NVIM_STATE_DIR
        with mock.patch.dict(
            os.environ,
            {"HERDR_NVIM_STATE_DIR": "relative/path", "XDG_STATE_HOME": "/tmp/xdg-state"},
            clear=False,
        ):
            self.assertEqual(
                restore.state_dir_for_socket(sock),
                Path("/tmp/xdg-state/nvim/herdr-nvim-session") / expected_hash,
            )
        with mock.patch.dict(
            os.environ,
            {"HERDR_NVIM_STATE_DIR": "/tmp/bad\npayload", "XDG_STATE_HOME": "/tmp/xdg-state"},
            clear=False,
        ):
            self.assertEqual(
                restore.state_dir_for_socket(sock),
                Path("/tmp/xdg-state/nvim/herdr-nvim-session") / expected_hash,
            )

        with mock.patch.dict(
            os.environ,
            {"HERDR_NVIM_STATE_DIR": "", "XDG_STATE_HOME": ""},
            clear=False,
        ):
            self.assertEqual(
                restore.state_dir_for_socket(sock),
                Path.home() / ".local/state/nvim/herdr-nvim-session" / expected_hash,
            )

    def test_build_restore_command_and_quoting(self):
        with tempfile.TemporaryDirectory() as tmp:
            dir_a = Path(tmp) / "proj a"
            dir_b = Path(tmp) / "proj b"
            dir_a.mkdir()
            dir_b.mkdir()

            cmd_same = restore.build_restore_command(
                {"cwd": str(dir_a), "session_file": "/tmp/s.vim", "open_dir": False},
                str(dir_a),
            )
            self.assertEqual(cmd_same, " HERDR_NVIM_RESTORE=1 nvim")

            cmd_diff = restore.build_restore_command(
                {"cwd": str(dir_a), "session_file": "/tmp/s.vim", "open_dir": False},
                str(dir_b),
            )
            self.assertEqual(cmd_diff, f" cd -- '{os.path.realpath(dir_a)}' && HERDR_NVIM_RESTORE=1 nvim")

            cmd_dir = restore.build_restore_command(
                {"cwd": str(dir_a), "session_file": None, "open_dir": True},
                str(dir_a),
            )
            self.assertEqual(cmd_dir, " HERDR_NVIM_RESTORE=1 nvim .")
            self.assertTrue(cmd_dir.startswith(" "))

    def test_rejects_control_chars_in_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            for bad in ["\x03", "\n", "\r", "\x1b", "\x7f"]:
                bad_dir = Path(tmp) / f"evil{bad}dir"
                bad_dir.mkdir()
                cmd = restore.build_restore_command(
                    {"cwd": str(bad_dir), "session_file": "/tmp/s.vim", "open_dir": False},
                    tmp,
                )
                # Control-character cwd must NOT be injected into PTY
                self.assertEqual(cmd, " HERDR_NVIM_RESTORE=1 nvim")

    def test_fish_quoting_escapes_backslash_and_single_quote(self):
        with tempfile.TemporaryDirectory() as tmp:
            tricky = Path(tmp) / r"a\'b;echo pwned"
            tricky.mkdir()
            cmd = restore.build_restore_command(
                {"cwd": str(tricky), "session_file": "/tmp/s.vim", "open_dir": False},
                tmp,
                shell_name="fish",
            )
            real = os.path.realpath(tricky)
            expected_quoted = "'" + real.replace("\\", "\\\\").replace("'", "\\'") + "'"
            self.assertEqual(cmd, f" cd -- {expected_quoted} && HERDR_NVIM_RESTORE=1 nvim")

    def test_unsupported_shell_raises(self):
        with self.assertRaises(ValueError):
            restore.build_restore_command({"cwd": "/tmp"}, "/tmp", shell_name="csh")


class TestProcessParsing(unittest.TestCase):
    def test_parse_linux_stat_pgrp_normal_and_spaces_parens(self):
        normal = "1234 (bash) S 1000 1234 1234 34816 1234 4194304 100 0 0 0 1 0 0 0 20 0 1 0 999 0 0"
        self.assertEqual(restore.parse_linux_stat_pgrp(normal), 1234)

        tricky = "5678 (my ) weird proc) S 1000 9876 5678 34816 9876 4194304 0"
        self.assertEqual(restore.parse_linux_stat_pgrp(tricky), 9876)

        self.assertIsNone(restore.parse_linux_stat_pgrp("malformed"))

    def test_parse_ps_has_children(self):
        ps_out = "  PPID\n     1\n   420\n  4200\n"
        self.assertTrue(restore.parse_ps_has_children(ps_out, 420))
        self.assertFalse(restore.parse_ps_has_children(ps_out, 42))

    def test_macos_ps_fallbacks_mocked(self):
        with mock.patch.object(restore.sys, "platform", "darwin"):
            with mock.patch.object(restore, "_run_ps", return_value="  1\n  100\n"):
                self.assertTrue(restore.shell_has_children(100))

            with mock.patch.object(restore, "_run_ps", return_value="  1\n  999\n"):
                self.assertFalse(restore.shell_has_children(100))

            with mock.patch.object(restore, "_run_ps", return_value="/opt/homebrew/bin/nvim\n"):
                self.assertEqual(restore.proc_comm(200), "nvim")

    def test_real_host_current_process_inspection(self):
        pid = os.getpid()
        pgrp = restore.read_proc_pgrp(pid)
        self.assertIsInstance(pgrp, int)
        self.assertGreater(pgrp, 0)
        comm = restore.proc_comm(pid)
        self.assertTrue(len(comm) > 0)
        self.assertIsNone(restore.read_proc_pgrp(True))  # type: ignore[arg-type]
        self.assertIsNone(restore.read_proc_pgrp(-1))


class MockHerdrServer:
    """In-process Unix domain socket mock implementing Herdr JSON-RPC methods."""

    def __init__(
        self,
        sock_path: Path,
        panes: list[dict],
        proc_infos: dict[str, dict],
        reads: dict[str, str | Exception],
    ):
        self.sock_path = sock_path
        self.panes = panes
        self.proc_infos = proc_infos
        self.reads = reads
        self.sent_inputs: list[dict] = []
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(sock_path))
        self._sock.listen(16)
        self._sock.settimeout(0.1)
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self):
        self._thread.start()

    def close(self):
        self._stop.set()
        self._thread.join(timeout=2)
        self._sock.close()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                buf = b""
                while b"\n" not in buf:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                if not buf:
                    continue
                req = json.loads(buf.split(b"\n", 1)[0].decode())
                req_id = req["id"]
                method = req["method"]
                params = req.get("params", {})
                if method == "session.snapshot":
                    resp = {"id": req_id, "result": {"type": "session_snapshot", "snapshot": {"panes": self.panes}}}
                elif method == "pane.get":
                    pid = params["pane_id"]
                    pane = next((p for p in self.panes if p["pane_id"] == pid), None)
                    resp = {"id": req_id, "result": {"type": "pane_info", "pane": pane}}
                elif method == "pane.process_info":
                    pid = params["pane_id"]
                    resp = {"id": req_id, "result": {"type": "pane_process_info", "process_info": self.proc_infos[pid]}}
                elif method == "pane.read":
                    pid = params["pane_id"]
                    val = self.reads.get(pid, "")
                    if isinstance(val, Exception):
                        resp = {"id": req_id, "error": {"code": "read_err", "message": str(val)}}
                    else:
                        resp = {"id": req_id, "result": {"type": "pane_read", "read": {"pane_id": pid, "text": val}}}
                elif method == "pane.send_input":
                    self.sent_inputs.append(params)
                    resp = {"id": req_id, "result": {"type": "ok"}}
                else:
                    resp = {"id": req_id, "result": {"type": "ok"}}
                conn.sendall((json.dumps(resp) + "\n").encode())


class TestRestoreSessionMock(unittest.TestCase):
    def _write_pane(
        self,
        state_dir: Path,
        sock_path: Path,
        pane_id: str,
        proj_dir: Path,
        *,
        session_file: str | None = None,
        stem_override: str | None = None,
    ) -> tuple[Path, Path]:
        key = stem_override or restore.pane_key_for_id(pane_id)
        meta = state_dir / f"{key}.json"
        vim = state_dir / f"{key}.vim"
        vim.write_text("let SessionLoad = 1\n", encoding="utf-8")
        os.chmod(vim, 0o600)
        meta.write_text(
            json.dumps(
                {
                    "pane_id": pane_id,
                    "socket_path": str(sock_path),
                    "cwd": str(proj_dir),
                    "session_file": session_file if session_file is not None else str(vim),
                    "open_dir": False,
                }
            ),
            encoding="utf-8",
        )
        os.chmod(meta, 0o600)
        return meta, vim

    def test_empty_state_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = restore.restore_session(str(Path(tmp) / "missing.sock"), state_dir=Path(tmp) / "state")
            self.assertEqual(res, {"status": "nothing_to_restore"})

    def test_restore_prunes_skips_and_restores(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            sock_path = tmp_path / "herdr.sock"
            sock_hash = hashlib.sha256(str(sock_path).encode()).hexdigest()
            state_dir = tmp_path / "state" / sock_hash
            state_dir.mkdir(parents=True, mode=0o700)

            proj_dir = tmp_path / "proj"
            proj_dir.mkdir()

            # Outside victim file that must NEVER be deleted even if crafted in session_file
            victim = tmp_path / "victim.txt"
            victim.write_text("do not delete", encoding="utf-8")

            self._write_pane(state_dir, sock_path, "w1:p1", proj_dir)
            self._write_pane(state_dir, sock_path, "w1:p2", proj_dir)
            self._write_pane(state_dir, sock_path, "w1:p3", proj_dir)
            self._write_pane(state_dir, sock_path, "w1:p4", proj_dir)
            # Non-shell foreground process (exec sudo / python3) must be treated as busy
            self._write_pane(state_dir, sock_path, "w1:p5", proj_dir)
            # Pane whose pane.read errors must fail closed (never fallback-inject)
            self._write_pane(state_dir, sock_path, "w1:p6", proj_dir)
            # Stale closed pane with crafted external session_file
            p99_meta, p99_vim = self._write_pane(
                state_dir, sock_path, "w1:p99", proj_dir, session_file=str(victim)
            )
            # Hijacked filename whose stem doesn't match sha256(pane_id) must be ignored
            hijack_meta, _ = self._write_pane(
                state_dir, sock_path, "w1:p1", proj_dir, stem_override="zzz_hijack"
            )
            hijack_meta.write_text(
                json.dumps({"pane_id": "w1:p1", "cwd": "/tmp/wrong"}), encoding="utf-8"
            )

            panes = [
                {"pane_id": "w1:p1", "cwd": str(proj_dir)},
                {"pane_id": "w1:p2", "cwd": str(proj_dir), "agent": "agy"},
                {"pane_id": "w1:p3", "cwd": str(proj_dir)},
                {"pane_id": "w1:p4", "cwd": str(proj_dir)},
                {"pane_id": "w1:p5", "cwd": str(proj_dir)},
                {"pane_id": "w1:p6", "cwd": str(proj_dir)},
            ]
            proc_infos = {
                "w1:p1": {
                    "pane_id": "w1:p1",
                    "shell_pid": 1001,
                    "foreground_process_group_id": 1001,
                    "foreground_processes": [{"pid": 1001, "name": "bash", "argv": ["/bin/bash"]}],
                },
                "w1:p3": {
                    "pane_id": "w1:p3",
                    "shell_pid": 1003,
                    "foreground_process_group_id": 2003,
                    "foreground_processes": [{"pid": 2003, "name": "nvim", "argv": ["nvim"]}],
                },
                "w1:p4": {
                    "pane_id": "w1:p4",
                    "shell_pid": 1004,
                    "foreground_process_group_id": 2004,
                    "foreground_processes": [{"pid": 2004, "name": "python3", "argv": ["python3"]}],
                },
                "w1:p5": {
                    "pane_id": "w1:p5",
                    "shell_pid": 1005,
                    "foreground_process_group_id": 1005,
                    "foreground_processes": [{"pid": 1005, "name": "sudo", "argv": ["sudo", "-i"]}],
                },
                "w1:p6": {
                    "pane_id": "w1:p6",
                    "shell_pid": 1006,
                    "foreground_process_group_id": 1006,
                    "foreground_processes": [{"pid": 1006, "name": "bash", "argv": ["/bin/bash"]}],
                },
            }
            reads: dict[str, str | Exception] = {
                "w1:p1": "$ ",
                "w1:p5": "# ",
                "w1:p6": RuntimeError("read failed"),
            }

            server = MockHerdrServer(sock_path, panes, proc_infos, reads)
            server.start()
            try:
                with (
                    mock.patch.object(restore, "read_proc_pgrp", side_effect=lambda pid: pid),
                    mock.patch.object(restore, "shell_has_children", return_value=False),
                    mock.patch.object(restore, "proc_comm", side_effect=lambda pid: "sudo" if pid == 1005 else "bash"),
                ):
                    result = restore.restore_session(
                        str(sock_path),
                        state_dir=state_dir,
                        max_wait_s=0.35,
                        idle_confirm_s=0.05,
                        idle_no_output_fallback_s=0.1,
                        poll_interval_s=0.02,
                    )
            finally:
                server.close()

            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["restored"], ["w1:p1"])
            self.assertEqual(result["already_running"], ["w1:p3"])
            self.assertEqual(result["skipped_busy"], ["w1:p4", "w1:p5", "w1:p6"])
            self.assertEqual(result["skipped_agents"], ["w1:p2"])
            self.assertEqual(result["pruned"], ["w1:p99"])
            self.assertFalse(p99_meta.exists())
            self.assertFalse(p99_vim.exists())
            # Victim external file MUST survive
            self.assertTrue(victim.exists())
            self.assertEqual(len(server.sent_inputs), 1)
            self.assertEqual(server.sent_inputs[0]["pane_id"], "w1:p1")
            self.assertEqual(server.sent_inputs[0]["text"], " HERDR_NVIM_RESTORE=1 nvim")

    def test_refuses_symlink_json_and_world_writable_state_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            state_dir.mkdir(mode=0o700)
            target = tmp_path / "real.json"
            target.write_text('{"pane_id": "w1:p1"}', encoding="utf-8")
            link = state_dir / f"{restore.pane_key_for_id('w1:p1')}.json"
            link.symlink_to(target)

            self.assertEqual(restore.load_saved_panes(state_dir), {})

            os.chmod(state_dir, 0o777)
            self.assertFalse(restore.is_safe_dir(state_dir))
            self.assertEqual(restore.load_saved_panes(state_dir), {})


if __name__ == "__main__":
    unittest.main()
