#!/usr/bin/env python3
"""Herdr startup hook: reopen Neovim sessions in their original panes after restart."""

import glob
import hashlib
import json
import os
import shlex
import socket
import subprocess
import sys
import time
from pathlib import Path

POLL_INTERVAL_S = 0.10
IDLE_CONFIRM_S = 0.18
IDLE_NO_OUTPUT_FALLBACK_S = 0.80
MAX_WAIT_S = 10.0
SOCKET_TIMEOUT_S = 3.0
PS_TIMEOUT_S = 2.0


class HerdrClient:
    """Minimal Unix-socket JSON-RPC client for Herdr."""

    def __init__(self, socket_path: str) -> None:
        self.socket_path = socket_path
        self.seq = 0
        self.pid = os.getpid()

    def call(self, method: str, params: dict) -> dict:
        self.seq += 1
        req_id = f"herdr-nvim-session:{self.pid}:{self.seq}"
        payload = json.dumps({"id": req_id, "method": method, "params": params}).encode() + b"\n"

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(SOCKET_TIMEOUT_S)
            sock.connect(self.socket_path)
            sock.sendall(payload)
            chunks = []
            while True:
                data = sock.recv(65536)
                if not data:
                    break
                chunks.append(data)
                if b"\n" in data:
                    break

        raw = b"".join(chunks).split(b"\n", 1)[0]
        if not raw:
            raise RuntimeError(f"Empty response for {method}")
        resp = json.loads(raw.decode())
        if "error" in resp and resp["error"] is not None:
            raise RuntimeError(f"{method} failed: {resp['error']}")
        return resp.get("result", {})


def state_dir_for_socket(socket_path: str) -> Path:
    """Return the per-socket Neovim session state directory."""
    override = os.environ.get("HERDR_NVIM_STATE_DIR")
    if override:
        base = Path(override)
    else:
        xdg_state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
        base = Path(xdg_state) / "nvim" / "herdr-nvim"
    socket_hash = hashlib.sha256(socket_path.encode()).hexdigest()
    return base / socket_hash


def load_saved_panes(state_dir: Path) -> dict[str, tuple[Path, dict]]:
    """Load saved per-pane metadata records from state_dir."""
    records: dict[str, tuple[Path, dict]] = {}
    if not state_dir.is_dir():
        return records
    for path in sorted(state_dir.glob("*.json")):
        if ".tmp." in path.name:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            pane_id = data.get("pane_id")
            if isinstance(pane_id, str) and pane_id:
                records[pane_id] = (path, data)
        except Exception:
            continue
    return records


def remove_pane_files(meta_path: Path, data: dict) -> None:
    """Delete a pane's metadata file and its associated Vim session file."""
    try:
        meta_path.unlink(missing_ok=True)
    except OSError:
        pass
    session_file = data.get("session_file")
    if isinstance(session_file, str) and session_file:
        try:
            Path(session_file).unlink(missing_ok=True)
        except OSError:
            pass
    else:
        try:
            meta_path.with_suffix(".vim").unlink(missing_ok=True)
        except OSError:
            pass


def parse_linux_stat_pgrp(text: str) -> int | None:
    """Extract the process group ID from a Linux /proc/<pid>/stat line."""
    try:
        _, rest = text.rsplit(") ", 1)
        fields = rest.split()
        return int(fields[2])
    except Exception:
        return None


def parse_ps_has_children(output: str, parent_pid: int) -> bool:
    """Return True if any line of `ps -ax -o ppid=` matches parent_pid."""
    target = str(parent_pid)
    for line in output.splitlines():
        if line.strip() == target:
            return True
    return False


def _run_ps(args: list[str]) -> str | None:
    try:
        res = subprocess.run(
            ["ps", *args],
            capture_output=True,
            text=True,
            timeout=PS_TIMEOUT_S,
        )
        if res.returncode != 0:
            return None
        return res.stdout
    except Exception:
        return None


def read_proc_pgrp(pid: int) -> int | None:
    """Return the process group ID for pid across Linux and macOS/POSIX."""
    if sys.platform.startswith("linux"):
        try:
            text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
            return parse_linux_stat_pgrp(text)
        except Exception:
            return None
    out = _run_ps(["-o", "pgid=", "-p", str(pid)])
    if out is None:
        return None
    try:
        return int(out.strip())
    except ValueError:
        return None


def shell_has_children(shell_pid: int) -> bool | None:
    """Return True if shell_pid has child processes, False if none, None on error."""
    if sys.platform.startswith("linux"):
        try:
            task_children = glob.glob(f"/proc/{shell_pid}/task/*/children")
            if not task_children:
                return None
            for child_file in task_children:
                if Path(child_file).read_text(encoding="utf-8").strip():
                    return True
            return False
        except Exception:
            return None
    out = _run_ps(["-ax", "-o", "ppid="])
    if out is None:
        return None
    return parse_ps_has_children(out, shell_pid)


def proc_comm(pid: int) -> str:
    """Return the executable basename for pid across Linux and macOS/POSIX."""
    if sys.platform.startswith("linux"):
        try:
            return Path(f"/proc/{pid}/comm").read_text(encoding="utf-8").strip()
        except Exception:
            return ""
    out = _run_ps(["-o", "comm=", "-p", str(pid)])
    if not out:
        return ""
    return os.path.basename(out.strip())


def _is_nvim_proc(proc: dict) -> bool:
    name = proc.get("name")
    if isinstance(name, str) and os.path.basename(name) == "nvim":
        return True
    argv = proc.get("argv")
    if isinstance(argv, list) and argv and isinstance(argv[0], str):
        if os.path.basename(argv[0]) == "nvim":
            return True
    pid = proc.get("pid")
    if isinstance(pid, int) and proc_comm(pid) == "nvim":
        return True
    return False


def check_pane_state(client: HerdrClient, pane_id: str) -> str:
    """Return 'idle', 'nvim_running', or 'busy'."""
    try:
        res = client.call("pane.process_info", {"pane_id": pane_id})
    except Exception:
        return "busy"

    info = res.get("process_info") or {}
    shell_pid = info.get("shell_pid")
    fg_pgid = info.get("foreground_process_group_id")
    fg_procs = info.get("foreground_processes") or []

    if not shell_pid or not fg_procs:
        return "busy"

    for proc in fg_procs:
        if isinstance(proc, dict) and _is_nvim_proc(proc):
            return "nvim_running"

    if not all(proc.get("pid") == shell_pid for proc in fg_procs):
        return "busy"

    shell_pgrp = read_proc_pgrp(shell_pid)
    if shell_pgrp is None or shell_pgrp != fg_pgid:
        return "busy"

    has_children = shell_has_children(shell_pid)
    if has_children is not False:
        return "busy"

    return "idle"


def pane_has_visible_output(client: HerdrClient, pane_id: str) -> bool:
    """Return True if the pane already rendered visible prompt/output text."""
    try:
        res = client.call("pane.read", {"pane_id": pane_id, "source": "visible"})
    except Exception:
        return False
    read_obj = res.get("read") if isinstance(res.get("read"), dict) else res
    text = read_obj.get("text") or read_obj.get("content") or ""
    if isinstance(text, str):
        return bool(text.strip())
    return False


def build_restore_command(record: dict, pane_cwd: str | None) -> str:
    """Build the shell command that restores Neovim inside a Herdr pane."""
    session_file = record.get("session_file")
    open_dir = bool(record.get("open_dir")) and not session_file
    nvim_cmd = "HERDR_NVIM_RESTORE=1 nvim ." if open_dir else "HERDR_NVIM_RESTORE=1 nvim"

    target_cwd = record.get("cwd")
    if isinstance(target_cwd, str) and target_cwd and os.path.isdir(target_cwd):
        same_cwd = False
        if isinstance(pane_cwd, str) and pane_cwd and os.path.isdir(pane_cwd):
            same_cwd = os.path.realpath(target_cwd) == os.path.realpath(pane_cwd)
        if not same_cwd:
            return f" cd {shlex.quote(target_cwd)} && {nvim_cmd}"
    # Leading space keeps command out of shell history (bash HISTCONTROL=ignoreboth, zsh HIST_IGNORE_SPACE, fish)
    return f" {nvim_cmd}"


def restore_session(
    socket_path: str,
    *,
    state_dir: Path | None = None,
    max_wait_s: float = MAX_WAIT_S,
    idle_confirm_s: float = IDLE_CONFIRM_S,
    idle_no_output_fallback_s: float = IDLE_NO_OUTPUT_FALLBACK_S,
    poll_interval_s: float = POLL_INTERVAL_S,
) -> dict:
    """Restore saved Neovim panes for the Herdr server at socket_path."""
    resolved_dir = state_dir if state_dir is not None else state_dir_for_socket(socket_path)
    saved = load_saved_panes(resolved_dir)
    if not saved:
        return {"status": "nothing_to_restore"}

    client = HerdrClient(socket_path)

    snapshot = None
    for _ in range(20):
        try:
            res = client.call("session.snapshot", {})
            snapshot = res.get("snapshot")
            if snapshot is not None:
                break
        except Exception:
            time.sleep(0.1)

    if snapshot is None:
        raise RuntimeError("snapshot_unavailable")

    live_panes = {p["pane_id"]: p for p in snapshot.get("panes", []) if "pane_id" in p}

    pending: dict[str, dict] = {}
    pruned: list[str] = []
    skipped_agents: list[str] = []

    for pane_id, (meta_path, record) in saved.items():
        pane = live_panes.get(pane_id)
        if pane is None:
            remove_pane_files(meta_path, record)
            pruned.append(pane_id)
            continue
        if pane.get("agent") or pane.get("agent_session"):
            skipped_agents.append(pane_id)
            continue
        pending[pane_id] = record

    restored: list[str] = []
    already_running: list[str] = []
    idle_since: dict[str, float] = {}
    deadline = time.monotonic() + max_wait_s

    while pending and time.monotonic() < deadline:
        now = time.monotonic()
        for pane_id in list(pending.keys()):
            state = check_pane_state(client, pane_id)
            if state == "nvim_running":
                already_running.append(pane_id)
                del pending[pane_id]
                idle_since.pop(pane_id, None)
                continue
            if state != "idle":
                idle_since.pop(pane_id, None)
                continue

            first_idle = idle_since.setdefault(pane_id, now)
            idle_elapsed = now - first_idle
            ready = (
                (idle_elapsed >= idle_confirm_s and pane_has_visible_output(client, pane_id))
                or idle_elapsed >= idle_no_output_fallback_s
            )
            if not ready:
                continue

            cmd = build_restore_command(pending[pane_id], live_panes[pane_id].get("cwd"))
            try:
                client.call("pane.send_input", {"pane_id": pane_id, "text": cmd, "keys": ["Enter"]})
                restored.append(pane_id)
            except Exception as exc:
                print(f"failed to restore {pane_id}: {exc}", file=sys.stderr)
            del pending[pane_id]
            idle_since.pop(pane_id, None)

        if pending:
            time.sleep(poll_interval_s)

    return {
        "status": "ok",
        "restored": restored,
        "already_running": already_running,
        "skipped_busy": sorted(pending.keys()),
        "skipped_agents": skipped_agents,
        "pruned": pruned,
    }


def main() -> int:
    socket_path = os.environ.get("HERDR_SOCKET_PATH")
    if not socket_path:
        return 0
    try:
        result = restore_session(socket_path)
    except RuntimeError as exc:
        print(json.dumps({"status": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
