#!/usr/bin/env python3
"""End-to-end test against a real isolated Herdr server (skipped if `herdr` is not installed)."""

import hashlib
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SESSION_NAME = f"herdr-nvim-session-e2e-{os.getpid()}-{int(time.time())}"


def pane_stem(pane_id: str) -> str:
    return hashlib.sha256(pane_id.encode("utf-8")).hexdigest()


def socket_path_for_session() -> Path:
    res = subprocess.run(["herdr", "session", "list", "--json"], capture_output=True, text=True, check=True)
    data = json.loads(res.stdout)
    for s in data.get("sessions", []):
        if s.get("name") == SESSION_NAME:
            return Path(s["socket_path"])
    raise RuntimeError(f"Session {SESSION_NAME} not found in: {res.stdout}")


def rpc(sock_path: Path, method: str, params: dict) -> dict:
    payload = json.dumps({"id": f"e2e:{time.time_ns()}", "method": method, "params": params}).encode() + b"\n"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(5.0)
        s.connect(str(sock_path))
        s.sendall(payload)
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    resp = json.loads(buf.split(b"\n", 1)[0].decode())
    if resp.get("error"):
        raise RuntimeError(f"RPC {method} error: {resp['error']}")
    return resp["result"]


def start_server() -> subprocess.Popen:
    proc = subprocess.Popen(
        ["herdr", "--session", SESSION_NAME, "server"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        try:
            sock = socket_path_for_session()
            if sock.exists():
                rpc(sock, "ping", {})
                return proc
        except Exception:
            pass
        if proc.poll() is not None:
            raise RuntimeError(f"herdr server exited early ({proc.returncode}): {proc.stderr.read().decode()}")
        time.sleep(0.15)
    raise RuntimeError("Timed out waiting for test herdr server")


def stop_server(proc: subprocess.Popen | None = None) -> None:
    subprocess.run(["herdr", "--session", SESSION_NAME, "server", "stop"], capture_output=True)
    if proc is not None:
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    time.sleep(0.4)


def pane_visible(sock: Path, pane_id: str) -> str:
    res = rpc(sock, "pane.read", {"pane_id": pane_id, "source": "visible"})
    read_obj = res.get("read") if isinstance(res.get("read"), dict) else res
    return read_obj.get("text") or ""


def wait_shell_idle(sock: Path, pane_id: str, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            info = rpc(sock, "pane.process_info", {"pane_id": pane_id})["process_info"]
            shell_pid = info.get("shell_pid")
            fg = info.get("foreground_processes") or []
            if shell_pid and len(fg) == 1 and fg[0].get("pid") == shell_pid:
                if pane_visible(sock, pane_id).strip():
                    time.sleep(0.25)
                    return
        except Exception:
            pass
        time.sleep(0.1)
    raise RuntimeError(f"Pane {pane_id} never became idle")


def wait_nvim_running(sock: Path, pane_id: str, timeout: float = 12.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            info = rpc(sock, "pane.process_info", {"pane_id": pane_id})["process_info"]
            for p in info.get("foreground_processes") or []:
                pid = p.get("pid")
                name = os.path.basename(str(p.get("name") or ""))
                argv0 = ""
                if isinstance(p.get("argv"), list) and p["argv"]:
                    argv0 = os.path.basename(str(p["argv"][0]))
                if pid and (name == "nvim" or argv0 == "nvim"):
                    return pid
        except Exception:
            pass
        time.sleep(0.15)
    raise RuntimeError(f"nvim not running in pane {pane_id}")


def wait_pane_text(sock: Path, pane_id: str, needle: str, timeout: float = 10.0) -> str:
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        last = pane_visible(sock, pane_id)
        if needle in last:
            return last
        time.sleep(0.2)
    raise AssertionError(f"Expected {needle!r} in pane {pane_id}, got:\n{last}")


def nvim_ex(sock: Path, pane_id: str, *cmds: str) -> None:
    for cmd in cmds:
        rpc(sock, "pane.send_keys", {"pane_id": pane_id, "keys": ["esc"]})
        time.sleep(0.08)
        rpc(sock, "pane.send_text", {"pane_id": pane_id, "text": f":{cmd}"})
        time.sleep(0.08)
        rpc(sock, "pane.send_keys", {"pane_id": pane_id, "keys": ["Enter"]})
        time.sleep(0.25)


def cleanup(sock_path: Path | None, proj_dir: Path) -> None:
    subprocess.run(["herdr", "session", "stop", SESSION_NAME], capture_output=True)
    time.sleep(0.3)
    subprocess.run(["herdr", "session", "delete", SESSION_NAME], capture_output=True)
    xdg_state = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
    base_state = Path(os.environ.get("HERDR_NVIM_STATE_DIR") or (xdg_state / "nvim" / "herdr-nvim-session"))
    if sock_path is not None:
        h = hashlib.sha256(str(sock_path).encode()).hexdigest()
        shutil.rmtree(base_state / h, ignore_errors=True)
    sess_dir = xdg_state / "nvim" / "sessions"
    if sess_dir.is_dir():
        for p in sess_dir.glob(f"*{proj_dir.name}*.vim"):
            p.unlink(missing_ok=True)


def main() -> int:
    if not shutil.which("herdr"):
        print("SKIP: `herdr` binary not found on PATH; skipping live Herdr E2E test.")
        return 0
    if not shutil.which("nvim"):
        print("SKIP: `nvim` binary not found on PATH; skipping live Herdr E2E test.")
        return 0

    with tempfile.TemporaryDirectory(prefix="herdr-nvim-e2e-") as tmp:
        proj_dir = Path(tmp)
        sock_path: Path | None = None
        proc: subprocess.Popen | None = None
        try:
            for name, marker in [("alpha.lua", "ALPH"), ("beta.lua", "BETA"), ("gamma.lua", "GAMM")]:
                lines = [f"-- {marker} {i:02d}" for i in range(1, 61)]
                (proj_dir / name).write_text("\n".join(lines) + "\n", encoding="utf-8")

            print("[1] Starting isolated Herdr test server...")
            proc = start_server()
            sock_path = socket_path_for_session()

            rpc(sock_path, "workspace.create", {"cwd": str(proj_dir)})
            snap = rpc(sock_path, "session.snapshot", {})["snapshot"]
            panes = [p for p in snap["panes"] if p.get("cwd") == str(proj_dir)] or snap["panes"]
            pane1 = panes[-1]["pane_id"]
            pane2 = rpc(sock_path, "pane.split", {"pane_id": pane1, "direction": "right", "cwd": str(proj_dir)})["pane"]["pane_id"]
            pane3 = rpc(sock_path, "pane.split", {"pane_id": pane2, "direction": "down", "cwd": str(proj_dir)})["pane"]["pane_id"]
            pane4 = rpc(sock_path, "pane.split", {"pane_id": pane1, "direction": "down", "cwd": str(proj_dir)})["pane"]["pane_id"]
            pane5 = rpc(sock_path, "pane.split", {"pane_id": pane4, "direction": "right", "cwd": str(proj_dir)})["pane"]["pane_id"]

            for p in (pane1, pane2, pane3, pane4, pane5):
                wait_shell_idle(sock_path, p)

            print("[2] Launching test editors and background panes...")
            rpc(sock_path, "pane.send_input", {"pane_id": pane1, "text": "nvim .", "keys": ["Enter"]})
            wait_nvim_running(sock_path, pane1)
            wait_pane_text(sock_path, pane1, "alpha.lua")
            nvim_ex(sock_path, pane1, "Neotree close", "edit alpha.lua", "25", "vsplit beta.lua", "40", "Neotree show")
            wait_pane_text(sock_path, pane1, "BETA 40")

            rpc(sock_path, "pane.send_input", {"pane_id": pane2, "text": "nvim gamma.lua", "keys": ["Enter"]})
            wait_nvim_running(sock_path, pane2)
            wait_pane_text(sock_path, pane2, "GAMM 01")
            nvim_ex(sock_path, pane2, "33")
            wait_pane_text(sock_path, pane2, "GAMM 33")

            dummy_log = shlex.quote(str(proj_dir / "dummy.log"))
            rpc(sock_path, "pane.send_input", {"pane_id": pane3, "text": f"sleep 600 >{dummy_log} 2>&1", "keys": ["Enter"]})
            time.sleep(0.4)

            rpc(sock_path, "pane.send_input", {"pane_id": pane4, "text": "nvim alpha.lua", "keys": ["Enter"]})
            wait_nvim_running(sock_path, pane4)
            wait_pane_text(sock_path, pane4, "ALPH 01")
            time.sleep(0.8)
            nvim_ex(sock_path, pane4, "qa")
            wait_shell_idle(sock_path, pane4)

            # Pane 5: save nvim session, then close the pane entirely so stale record must be pruned on next startup
            rpc(sock_path, "pane.send_input", {"pane_id": pane5, "text": "nvim beta.lua", "keys": ["Enter"]})
            wait_nvim_running(sock_path, pane5)
            wait_pane_text(sock_path, pane5, "BETA 01")
            time.sleep(0.8)
            rpc(sock_path, "pane.close", {"pane_id": pane5})
            time.sleep(0.5)

            xdg_state = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
            base_state = Path(os.environ.get("HERDR_NVIM_STATE_DIR") or (xdg_state / "nvim" / "herdr-nvim-session"))
            state_dir = base_state / hashlib.sha256(str(sock_path).encode()).hexdigest()
            saved_jsons = sorted(p.name for p in state_dir.glob("*.json")) if state_dir.exists() else []
            assert len(saved_jsons) == 3, f"Expected pane1, pane2, and closed pane5 state JSONs, got {saved_jsons}"

            pane2_pid = wait_nvim_running(sock_path, pane2)
            print(f"[3] Testing SIGKILL resilience on pane2 (pid={pane2_pid})...")
            os.kill(pane2_pid, signal.SIGKILL)
            time.sleep(0.5)

            print("[4] Stopping and restarting Herdr server...")
            stop_server(proc)
            proc = start_server()

            wait_nvim_running(sock_path, pane1, timeout=15.0)
            wait_nvim_running(sock_path, pane2, timeout=15.0)

            p1_text = wait_pane_text(sock_path, pane1, "BETA 40", timeout=10.0)
            assert "ALPH 25" in p1_text or "alpha.lua" in p1_text, f"pane1 missing alpha.lua:\n{p1_text}"
            assert "neo-tree filesystem" not in p1_text, f"pane1 has ghost neo-tree buffer:\n{p1_text}"
            print("    PASS: pane1 restored both alpha.lua and beta.lua (line 40) with no ghost neo-tree buffer!")

            p2_text = wait_pane_text(sock_path, pane2, "GAMM 33", timeout=10.0)
            assert "ALPH " not in p2_text, f"pane2 was clobbered by pane1:\n{p2_text}"
            print("    PASS: pane2 restored gamma.lua (line 33) independently!")

            assert not (state_dir / f"{pane_stem(pane5)}.json").exists(), "Stale closed pane5 state was not pruned!"
            print("    PASS: Stale closed pane5 record was pruned!")

            for label, pid_name in [("pane3 (redirected-fd)", pane3), ("pane4 (cleanly quit)", pane4)]:
                info = rpc(sock_path, "pane.process_info", {"pane_id": pid_name})["process_info"]
                shell_pid = info["shell_pid"]
                fg = info["foreground_processes"]
                assert len(fg) == 1 and fg[0]["pid"] == shell_pid, f"{label} should be idle shell, got {fg}"
                print(f"    PASS: {label} stayed an idle shell!")

            print("[5] Testing second consecutive server restart...")
            stop_server(proc)
            proc = start_server()
            wait_nvim_running(sock_path, pane1, timeout=15.0)
            wait_nvim_running(sock_path, pane2, timeout=15.0)
            wait_pane_text(sock_path, pane1, "BETA 40", timeout=10.0)
            wait_pane_text(sock_path, pane2, "GAMM 33", timeout=10.0)
            print("    PASS: Both pane1 and pane2 survived a second consecutive restart!")

            nvim_ex(sock_path, pane1, "qa")
            nvim_ex(sock_path, pane2, "qa")
            wait_shell_idle(sock_path, pane1)
            wait_shell_idle(sock_path, pane2)
            assert sorted(p.name for p in state_dir.glob("*.json")) == [], "Cleanly quitting pane1 & pane2 should remove state files!"
            print("    PASS: Cleanly quitting restored panes removed their state files!")

            print("[6] Testing manual `nvim .` and plain `nvim` auto-restore in pane4...")
            wait_shell_idle(sock_path, pane4)
            for cmd_label, launch_cmd in [("nvim .", "nvim ."), ("nvim", "nvim")]:
                rpc(sock_path, "pane.send_input", {"pane_id": pane4, "text": launch_cmd, "keys": ["Enter"]})
                wait_nvim_running(sock_path, pane4, timeout=10.0)
                time.sleep(2.5)
                p4_text = pane_visible(sock_path, pane4)
                assert any(tok in p4_text for tok in ("BETA ", "GAMM ", "ALPH ", "beta.lua")), (
                    f"Manual `{cmd_label}` did not auto-restore:\n{p4_text}"
                )
                print(f"    PASS: Manual `{cmd_label}` auto-restored saved session!")
                nvim_ex(sock_path, pane4, "qa")
                wait_shell_idle(sock_path, pane4)

            print("[7] Testing transient COMMIT_EDITMSG is ignored...")
            (proj_dir / "COMMIT_EDITMSG").write_text("# test commit\n", encoding="utf-8")
            rpc(sock_path, "pane.send_input", {"pane_id": pane4, "text": "nvim COMMIT_EDITMSG", "keys": ["Enter"]})
            wait_nvim_running(sock_path, pane4, timeout=10.0)
            time.sleep(1.5)
            assert not (state_dir / f"{pane_stem(pane4)}.json").exists(), "COMMIT_EDITMSG should NOT create a state file!"
            print("    PASS: Transient COMMIT_EDITMSG was ignored!")

            print("\nALL E2E TESTS PASSED!")
            return 0
        finally:
            print("[cleanup] Stopping and deleting isolated test session...")
            if proc is not None:
                stop_server(proc)
            cleanup(sock_path, proj_dir)


if __name__ == "__main__":
    raise SystemExit(main())
