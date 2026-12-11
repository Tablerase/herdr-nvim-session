#!/usr/bin/env python3
"""End-to-end test against a real isolated Herdr server (skipped if `herdr` is not installed).

Covers real host-shutdown (`SIGTERM`), hard crash (`SIGKILL`), multi-workspace/background-tab
restoration, `:cd <subdir>` inside Neovim, `open_dir` (`nvim .` with no open files),
`plugin.log.list` assertions, same-cwd isolation, Neo-tree cleanup, redirected-fd coexistence,
stale pane pruning, clean-quit cleanup, manual `nvim .`/`nvim`, and `COMMIT_EDITMSG` filtering.
"""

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


def stop_server(proc: subprocess.Popen | None = None, *, mode: str = "cli") -> None:
    """Stop the isolated Herdr server via 'cli', 'sigterm' (host shutdown), or 'sigkill' (hard crash)."""
    if mode == "sigterm" and proc is not None and proc.poll() is None:
        os.kill(proc.pid, signal.SIGTERM)
    elif mode == "sigkill" and proc is not None and proc.poll() is None:
        # Kill entire server process group to simulate sudden power loss / crash
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    else:
        subprocess.run(["herdr", "--session", SESSION_NAME, "server", "stop"], capture_output=True)

    if proc is not None:
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    time.sleep(0.5)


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


def wait_nvim_running(sock: Path, pane_id: str, timeout: float = 15.0) -> int:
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


def wait_pane_text(sock: Path, pane_id: str, needle: str, timeout: float = 12.0) -> str:
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        last = pane_visible(sock, pane_id)
        if needle in last:
            return last
        time.sleep(0.2)
    raise AssertionError(f"Expected {needle!r} in pane {pane_id}, got:\n{last}")


def wait_startup_plugin_log(
    sock: Path,
    expected_restored: set[str],
    expected_pruned: set[str] | None = None,
    timeout: float = 15.0,
) -> dict:
    """Wait for tablerase.herdr-nvim-session startup log and assert clean execution."""
    deadline = time.monotonic() + timeout
    last_logs: list[dict] = []
    while time.monotonic() < deadline:
        res = rpc(sock, "plugin.log.list", {})
        logs = res.get("logs") or []
        last_logs = logs
        matching = [
            entry
            for entry in logs
            if entry.get("plugin_id") == "tablerase.herdr-nvim-session" and entry.get("event") == "startup"
        ]
        if matching:
            entry = matching[-1]
            if entry.get("status") in {"succeeded", "failed"}:
                assert entry.get("command") == ["python3", "-I", "scripts/restore.py"], (
                    f"Unexpected startup command: {entry.get('command')}"
                )
                assert entry.get("status") == "succeeded", f"Startup plugin failed: {entry}"
                assert entry.get("exit_code") == 0, f"Non-zero exit code: {entry}"
                assert entry.get("stderr") == "", f"Unexpected stderr from startup plugin: {entry}"
                payload = json.loads(entry.get("stdout") or "{}")
                assert payload.get("status") == "ok", f"Unexpected restore status: {payload}"
                assert set(payload.get("restored") or []) == expected_restored, (
                    f"Expected restored={expected_restored}, got {payload}"
                )
                if expected_pruned is not None:
                    assert set(payload.get("pruned") or []) == expected_pruned, (
                        f"Expected pruned={expected_pruned}, got {payload}"
                    )
                assert payload.get("skipped_busy") == [], f"Unexpected skipped_busy panes: {payload}"
                return payload
        time.sleep(0.15)
    raise AssertionError(f"Timed out waiting for startup plugin log; saw: {last_logs}")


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
        sub_dir = proj_dir / "nested_sub"
        sub_dir.mkdir()
        dir_only = proj_dir / "browse_only"
        dir_only.mkdir()
        (dir_only / "readme.txt").write_text("browse_only\n", encoding="utf-8")
        dir_a = proj_dir / "dir_a"
        dir_a.mkdir()
        (dir_a / "a_only.lua").write_text("\n".join(f"-- AAAA {i:02d}" for i in range(1, 31)) + "\n", encoding="utf-8")
        dir_b = proj_dir / "dir_b"
        dir_b.mkdir()
        (dir_b / "b_only.lua").write_text("\n".join(f"-- BBBB {i:02d}" for i in range(1, 31)) + "\n", encoding="utf-8")

        sock_path: Path | None = None
        proc: subprocess.Popen | None = None
        try:
            for name, marker in [("alpha.lua", "ALPH"), ("beta.lua", "BETA"), ("gamma.lua", "GAMM")]:
                lines = [f"-- {marker} {i:02d}" for i in range(1, 61)]
                (proj_dir / name).write_text("\n".join(lines) + "\n", encoding="utf-8")
            (sub_dir / "sub.lua").write_text(
                "\n".join(f"-- SUBM {i:02d}" for i in range(1, 41)) + "\n",
                encoding="utf-8",
            )

            print("[1] Starting isolated Herdr test server with 2 workspaces & multiple tabs...")
            proc = start_server()
            sock_path = socket_path_for_session()

            # Workspace 1 (proj_dir): pane1..pane5
            ws1_res = rpc(sock_path, "workspace.create", {"cwd": str(proj_dir)})
            ws1_id = ws1_res["workspace"]["workspace_id"]
            snap = rpc(sock_path, "session.snapshot", {})["snapshot"]
            ws1_panes = [p for p in snap["panes"] if p.get("workspace_id") == ws1_id]
            pane1 = ws1_panes[-1]["pane_id"]
            pane2 = rpc(sock_path, "pane.split", {"pane_id": pane1, "direction": "right", "cwd": str(proj_dir)})["pane"]["pane_id"]
            pane3 = rpc(sock_path, "pane.split", {"pane_id": pane2, "direction": "down", "cwd": str(proj_dir)})["pane"]["pane_id"]
            pane4 = rpc(sock_path, "pane.split", {"pane_id": pane1, "direction": "down", "cwd": str(proj_dir)})["pane"]["pane_id"]
            pane5 = rpc(sock_path, "pane.split", {"pane_id": pane4, "direction": "right", "cwd": str(proj_dir)})["pane"]["pane_id"]

            # Workspace 2 (unfocused background workspace with 2 tabs!):
            # - bg_cd_pane: starts in proj_dir, then runs `:cd nested_sub` inside Neovim
            # - bg_dir_pane (2nd tab): runs `nvim .` in dir_only with NO files opened (`open_dir = true`)
            ws2_res = rpc(sock_path, "workspace.create", {"cwd": str(proj_dir)})
            ws2_id = ws2_res["workspace"]["workspace_id"]
            snap = rpc(sock_path, "session.snapshot", {})["snapshot"]
            ws2_panes = [p for p in snap["panes"] if p.get("workspace_id") == ws2_id]
            bg_cd_pane = ws2_panes[-1]["pane_id"]

            tab2_res = rpc(sock_path, "tab.create", {"workspace_id": ws2_id, "cwd": str(dir_only)})
            tab2_id = tab2_res["tab"]["tab_id"]
            snap = rpc(sock_path, "session.snapshot", {})["snapshot"]
            bg_dir_pane = next(p["pane_id"] for p in snap["panes"] if p.get("tab_id") == tab2_id)

            all_panes = (pane1, pane2, pane3, pane4, pane5, bg_cd_pane, bg_dir_pane)
            for p in all_panes:
                wait_shell_idle(sock_path, p)

            print("[2] Launching test editors across foreground & background workspaces/tabs...")
            # pane1: `nvim .`, open alpha.lua + vsplit beta.lua + keep Neo-tree open
            rpc(sock_path, "pane.send_input", {"pane_id": pane1, "text": "nvim .", "keys": ["Enter"]})
            wait_nvim_running(sock_path, pane1)
            wait_pane_text(sock_path, pane1, "alpha.lua")
            nvim_ex(sock_path, pane1, "Neotree close", "edit alpha.lua", "25", "vsplit beta.lua", "40", "Neotree show")
            wait_pane_text(sock_path, pane1, "BETA 40")

            # pane2: same cwd as pane1, open gamma.lua at line 33 (later SIGKILLed)
            rpc(sock_path, "pane.send_input", {"pane_id": pane2, "text": "nvim gamma.lua", "keys": ["Enter"]})
            wait_nvim_running(sock_path, pane2)
            wait_pane_text(sock_path, pane2, "GAMM 01")
            nvim_ex(sock_path, pane2, "33")
            wait_pane_text(sock_path, pane2, "GAMM 33")

            # pane3: redirected-fd background command (simulating `agy`)
            dummy_log = shlex.quote(str(proj_dir / "dummy.log"))
            rpc(sock_path, "pane.send_input", {"pane_id": pane3, "text": f"sleep 600 >{dummy_log} 2>&1", "keys": ["Enter"]})
            time.sleep(0.4)

            # pane4: launch nvim then cleanly quit (:qa) -> must NOT reopen on reboot
            rpc(sock_path, "pane.send_input", {"pane_id": pane4, "text": "nvim alpha.lua", "keys": ["Enter"]})
            wait_nvim_running(sock_path, pane4)
            wait_pane_text(sock_path, pane4, "ALPH 01")
            time.sleep(0.8)
            nvim_ex(sock_path, pane4, "qa")
            wait_shell_idle(sock_path, pane4)

            # pane5: save nvim session then close pane -> stale record must be pruned on next startup
            rpc(sock_path, "pane.send_input", {"pane_id": pane5, "text": "nvim beta.lua", "keys": ["Enter"]})
            wait_nvim_running(sock_path, pane5)
            wait_pane_text(sock_path, pane5, "BETA 01")
            time.sleep(0.8)
            rpc(sock_path, "pane.close", {"pane_id": pane5})
            time.sleep(0.5)

            # bg_cd_pane (background workspace, tab 1): starts in proj_dir, then `:cd nested_sub` + edit sub.lua!
            rpc(sock_path, "pane.send_input", {"pane_id": bg_cd_pane, "text": "nvim", "keys": ["Enter"]})
            wait_nvim_running(sock_path, bg_cd_pane)
            time.sleep(1.0)
            nvim_ex(sock_path, bg_cd_pane, f"cd {sub_dir}", "edit sub.lua", "18")
            wait_pane_text(sock_path, bg_cd_pane, "SUBM 18")

            # bg_dir_pane (background workspace, tab 2): `nvim .` with NO file opened (`open_dir = true`)
            rpc(sock_path, "pane.send_input", {"pane_id": bg_dir_pane, "text": "nvim .", "keys": ["Enter"]})
            wait_nvim_running(sock_path, bg_dir_pane)
            wait_pane_text(sock_path, bg_dir_pane, "readme.txt")

            # Focus workspace 1 so workspace 2 (bg_cd_pane & bg_dir_pane) is unfocused at shutdown!
            rpc(sock_path, "workspace.focus", {"workspace_id": ws1_id})
            time.sleep(1.0)

            xdg_state = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
            base_state = Path(os.environ.get("HERDR_NVIM_STATE_DIR") or (xdg_state / "nvim" / "herdr-nvim-session"))
            state_dir = base_state / hashlib.sha256(str(sock_path).encode()).hexdigest()
            saved_jsons = sorted(p.name for p in state_dir.glob("*.json")) if state_dir.exists() else []
            assert len(saved_jsons) == 5, (
                f"Expected 5 state JSONs (pane1, pane2, closed pane5, bg_cd_pane, bg_dir_pane), got {saved_jsons}"
            )

            # Verify SIGKILL resilience on pane2 BEFORE host shutdown
            pane2_pid = wait_nvim_running(sock_path, pane2)
            print(f"[3] Testing SIGKILL resilience on pane2 (pid={pane2_pid})...")
            os.kill(pane2_pid, signal.SIGKILL)
            time.sleep(0.5)

            # Immediate cursor move in bg_cd_pane right BEFORE host SIGTERM (faster than 2s CursorHold debounce!)
            # Proves VimLeavePre synchronously flushes the latest cursor line on host shutdown SIGHUP.
            print("[4] Moving cursor in bg_cd_pane to line 35 right before SIGTERM host shutdown...")
            nvim_ex(sock_path, bg_cd_pane, "35")
            wait_pane_text(sock_path, bg_cd_pane, "SUBM 35")
            stop_server(proc, mode="sigterm")

            print("[5] Restarting Herdr server after SIGTERM host shutdown and asserting plugin log...")
            proc = start_server()

            expected_active = {pane1, pane2, bg_cd_pane, bg_dir_pane}
            wait_startup_plugin_log(sock_path, expected_restored=expected_active, expected_pruned={pane5})
            print("    PASS: startup plugin log verified (`python3 -I`, exit 0, exact restored & pruned sets)!")

            for p in expected_active:
                wait_nvim_running(sock_path, p, timeout=15.0)

            p1_text = wait_pane_text(sock_path, pane1, "40:1", timeout=12.0)
            assert "beta.lua" in p1_text, f"pane1 missing beta.lua:\n{p1_text}"
            assert "alpha.lua" in p1_text or "ALPH" in p1_text, f"pane1 missing alpha.lua:\n{p1_text}"
            assert "neo-tree filesystem" not in p1_text, f"pane1 has ghost neo-tree buffer:\n{p1_text}"
            print("    PASS: pane1 restored alpha.lua, beta.lua (line 40), and live Neo-tree with no ghost buffer!")

            p2_text = wait_pane_text(sock_path, pane2, "GAMM 33", timeout=12.0)
            assert "ALPH " not in p2_text, f"pane2 was clobbered by pane1:\n{p2_text}"
            print("    PASS: pane2 restored gamma.lua (line 33) independently after SIGKILL!")

            bg_cd_text = wait_pane_text(sock_path, bg_cd_pane, "SUBM 35", timeout=12.0)
            assert "sub.lua" in bg_cd_text or "SUBM 35" in bg_cd_text, f"bg_cd_pane failed to restore: {bg_cd_text}"
            print("    PASS: unfocused bg_cd_pane restored :cd subdir and flushed line 35 on SIGTERM!")

            bg_dir_text = wait_pane_text(sock_path, bg_dir_pane, "readme.txt", timeout=12.0)
            assert "readme.txt" in bg_dir_text, f"bg_dir_pane failed to restore nvim .: {bg_dir_text}"
            print("    PASS: unfocused bg_dir_pane restored directory-only `nvim .` (open_dir=true)!")

            assert not (state_dir / f"{pane_stem(pane5)}.json").exists(), "Stale closed pane5 state was not pruned!"
            print("    PASS: Stale closed pane5 record was pruned!")

            for label, pid_name in [("pane3 (redirected-fd)", pane3), ("pane4 (cleanly quit)", pane4)]:
                info = rpc(sock_path, "pane.process_info", {"pane_id": pid_name})["process_info"]
                shell_pid = info["shell_pid"]
                fg = info["foreground_processes"]
                assert len(fg) == 1 and fg[0]["pid"] == shell_pid, f"{label} should be idle shell, got {fg}"
                print(f"    PASS: {label} stayed an idle shell!")

            print("[6] Testing sudden hard server crash (SIGKILL to herdr server, simulating power loss)...")
            time.sleep(1.0)  # allow debounced post-restore state refresh
            stop_server(proc, mode="sigkill")
            proc = start_server()
            wait_startup_plugin_log(sock_path, expected_restored=expected_active, expected_pruned=set())
            for p in expected_active:
                wait_nvim_running(sock_path, p, timeout=15.0)
            wait_pane_text(sock_path, pane1, "beta.lua", timeout=12.0)
            wait_pane_text(sock_path, pane2, "GAMM 33", timeout=12.0)
            wait_pane_text(sock_path, bg_cd_pane, "SUBM 35", timeout=12.0)
            wait_pane_text(sock_path, bg_dir_pane, "readme.txt", timeout=12.0)
            print("    PASS: All 4 panes across both workspaces survived a hard server SIGKILL!")

            for p in expected_active:
                nvim_ex(sock_path, p, "qa")
                wait_shell_idle(sock_path, p)
            assert sorted(p.name for p in state_dir.glob("*.json")) == [], "Cleanly quitting restored panes should remove state files!"
            print("    PASS: Cleanly quitting all restored panes removed their state files!")

            print("[7] Testing same-root multi-instance swapfile avoidance + independent Neo-tree locations...")
            # Start pane1 at proj_dir, open dir_a/a_only.lua + Neo-tree at dir_a
            rpc(sock_path, "pane.send_input", {"pane_id": pane1, "text": "nvim .", "keys": ["Enter"]})
            wait_nvim_running(sock_path, pane1, timeout=10.0)
            time.sleep(1.5)
            nvim_ex(sock_path, pane1, "Neotree close", "edit dir_a/a_only.lua", "12", f"Neotree show dir={dir_a}")
            wait_pane_text(sock_path, pane1, "AAAA 12", timeout=10.0)
            time.sleep(1.0)

            # While pane1 is STILL LIVE at proj_dir, launch `nvim .` in pane2 at the EXACT SAME proj_dir!
            # Must skip shared cwd auto-restore -> NO E325 swapfile prompt, NO a_only.lua loaded!
            rpc(sock_path, "pane.send_input", {"pane_id": pane2, "text": "nvim .", "keys": ["Enter"]})
            wait_nvim_running(sock_path, pane2, timeout=10.0)
            time.sleep(2.0)
            p2_fresh = pane_visible(sock_path, pane2)
            for bad_tok in ("E325", "W325", "Swap file", "ATTENTION", "AAAA "):
                assert bad_tok not in p2_fresh, (
                    f"Second live instance at same root triggered collision ({bad_tok!r}):\n{p2_fresh}"
                )
            print("    PASS: Second live `nvim .` at same root skipped shared restore with ZERO swapfile collision!")

            # Now open dir_b/b_only.lua + Neo-tree at dir_b in pane2
            nvim_ex(sock_path, pane2, "Neotree close", "edit dir_b/b_only.lua", "17", f"Neotree show dir={dir_b}")
            wait_pane_text(sock_path, pane2, "BBBB 17", timeout=10.0)
            time.sleep(1.0)
            p1_pre = json.loads((state_dir / f"{pane_stem(pane1)}.json").read_text(encoding="utf-8"))
            p2_pre = json.loads((state_dir / f"{pane_stem(pane2)}.json").read_text(encoding="utf-8"))
            assert p1_pre.get("session_file") and p1_pre.get("neotree_open") is True and p1_pre.get("neotree_dir") == str(dir_a.resolve()), (
                f"pane1 debounced meta not updated before shutdown: {p1_pre}"
            )
            assert p2_pre.get("session_file") and p2_pre.get("neotree_open") is True and p2_pre.get("neotree_dir") == str(dir_b.resolve()), (
                f"pane2 debounced meta not updated before shutdown: {p2_pre}"
            )

            # SIGTERM host shutdown & restart -> both panes must restore independently with their own Neo-tree dirs!
            stop_server(proc, mode="sigterm")
            proc = start_server()
            wait_startup_plugin_log(sock_path, expected_restored={pane1, pane2}, expected_pruned=set())
            wait_nvim_running(sock_path, pane1, timeout=15.0)
            wait_nvim_running(sock_path, pane2, timeout=15.0)
            p1_multi = wait_pane_text(sock_path, pane1, "AAAA 12", timeout=12.0)
            p2_multi = wait_pane_text(sock_path, pane2, "BBBB 17", timeout=12.0)
            for label, txt in [("pane1", p1_multi), ("pane2", p2_multi)]:
                for bad_tok in ("E325", "W325", "Swap file", "ATTENTION"):
                    assert bad_tok not in txt, f"{label} had swapfile warning on multi-instance restore:\n{txt}"
            assert "BBBB " not in p1_multi and "AAAA " not in p2_multi, "Same-root panes leaked buffers into each other!"

            # Probe live Neo-tree window state.path in both panes to verify exact Neo-tree directories!
            nt_probe1 = proj_dir / ".nt_probe1.txt"
            nt_probe2 = proj_dir / ".nt_probe2.txt"
            probe_lua_tpl = (
                "lua local st=require('herdr-nvim-session').status(); "
                "vim.fn.writefile({tostring(st.neotree_open) .. '|' .. tostring(st.neotree_dir)}, %s)"
            )
            time.sleep(1.0)
            nvim_ex(sock_path, pane1, probe_lua_tpl % json.dumps(str(nt_probe1)))
            nvim_ex(sock_path, pane2, probe_lua_tpl % json.dumps(str(nt_probe2)))
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline and not (nt_probe1.exists() and nt_probe2.exists()):
                time.sleep(0.1)
            assert nt_probe1.exists() and nt_probe2.exists(), "Failed to probe restored Neo-tree state"
            nt1_val = nt_probe1.read_text(encoding="utf-8").strip()
            nt2_val = nt_probe2.read_text(encoding="utf-8").strip()
            assert nt1_val == f"true|{dir_a.resolve()}", f"pane1 Neo-tree dir mismatch: {nt1_val!r}"
            assert nt2_val == f"true|{dir_b.resolve()}", f"pane2 Neo-tree dir mismatch: {nt2_val!r}"
            print(f"    PASS: Both same-root panes restored independent Neo-tree dirs ({dir_a.name} vs {dir_b.name}) with ZERO swapfile errors!")

            for p in (pane1, pane2):
                nvim_ex(sock_path, p, "qa")
                wait_shell_idle(sock_path, p)

            print("[8] Testing manual `nvim .` and plain `nvim` auto-restore in pane4 (when no other live nvim)...")
            wait_shell_idle(sock_path, pane4)
            for cmd_label, launch_cmd in [("nvim .", "nvim ."), ("nvim", "nvim")]:
                rpc(sock_path, "pane.send_input", {"pane_id": pane4, "text": launch_cmd, "keys": ["Enter"]})
                wait_nvim_running(sock_path, pane4, timeout=10.0)
                time.sleep(2.5)
                p4_text = pane_visible(sock_path, pane4)
                assert any(tok in p4_text for tok in ("BETA ", "GAMM ", "ALPH ", "AAAA ", "BBBB ", "beta.lua")), (
                    f"Manual `{cmd_label}` did not auto-restore:\n{p4_text}"
                )
                print(f"    PASS: Manual `{cmd_label}` auto-restored saved session!")
                nvim_ex(sock_path, pane4, "qa")
                wait_shell_idle(sock_path, pane4)

            print("[9] Testing transient COMMIT_EDITMSG is ignored...")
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
                stop_server(proc, mode="cli")
            cleanup(sock_path, proj_dir)


if __name__ == "__main__":
    raise SystemExit(main())
