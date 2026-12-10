#!/usr/bin/env python3
"""Herdr startup hook: reopen Neovim sessions in their original panes after restart."""

import glob
import hashlib
import json
import os
import shlex
import shutil
import socket
import stat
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
MAX_RESPONSE_BYTES = 1_048_576
MAX_META_BYTES = 65_536

SUPPORTED_SHELLS = frozenset({"bash", "zsh", "fish", "sh", "dash", "ksh"})


def _validate_socket_path(socket_path: str) -> None:
    try:
        st = os.stat(socket_path)
    except OSError as exc:
        raise RuntimeError(f"cannot stat Herdr socket: {exc}") from exc
    if not stat.S_ISSOCK(st.st_mode):
        raise RuntimeError("HERDR_SOCKET_PATH is not a Unix domain socket")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise RuntimeError("HERDR_SOCKET_PATH is not owned by the current user")


class HerdrClient:
    """Minimal Unix-socket JSON-RPC client for Herdr."""

    def __init__(self, socket_path: str) -> None:
        self.socket_path = socket_path
        self.seq = 0
        self.pid = os.getpid()

    def call(self, method: str, params: dict) -> dict:
        _validate_socket_path(self.socket_path)
        self.seq += 1
        req_id = f"herdr-nvim-session:{self.pid}:{self.seq}"
        payload = json.dumps({"id": req_id, "method": method, "params": params}).encode() + b"\n"
        deadline = time.monotonic() + SOCKET_TIMEOUT_S

        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(SOCKET_TIMEOUT_S)
                sock.connect(self.socket_path)
                sock.sendall(payload)
                chunks: list[bytes] = []
                total_bytes = 0
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise RuntimeError(f"Timeout waiting for {method} response")
                    sock.settimeout(remaining)
                    data = sock.recv(65536)
                    if not data:
                        break
                    total_bytes += len(data)
                    if total_bytes > MAX_RESPONSE_BYTES:
                        raise RuntimeError(f"Response for {method} exceeds {MAX_RESPONSE_BYTES} bytes")
                    chunks.append(data)
                    if b"\n" in data:
                        break
        except RuntimeError:
            raise
        except OSError as exc:
            raise RuntimeError(f"Socket communication failed for {method}: {exc}") from exc

        raw = b"".join(chunks).split(b"\n", 1)[0]
        if not raw:
            raise RuntimeError(f"Empty response for {method}")
        try:
            resp = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Invalid JSON response for {method}: {exc}") from exc

        if not isinstance(resp, dict):
            raise RuntimeError(f"Malformed response envelope for {method}")
        if resp.get("id") != req_id:
            raise RuntimeError(f"Mismatched response id for {method}")
        if resp.get("error") is not None:
            raise RuntimeError(f"{method} failed: {resp['error']}")
        result = resp.get("result")
        if result is None:
            return {}
        if not isinstance(result, dict):
            raise RuntimeError(f"Malformed result payload for {method}")
        return result


def pane_key_for_id(pane_id: str) -> str:
    """Return a deterministic collision-free filename stem for pane_id."""
    return hashlib.sha256(pane_id.encode("utf-8")).hexdigest()


def is_safe_dir(path: Path) -> bool:
    """Return True if path is a real non-symlink directory owned by uid without group/world write."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode):
        return False
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        return False
    if (st.st_mode & 0o022) != 0:
        return False
    return True


def state_dir_for_socket(socket_path: str) -> Path:
    """Return the per-socket Neovim session state directory."""
    override = os.environ.get("HERDR_NVIM_STATE_DIR")
    if override and os.path.isabs(override) and not any(ord(c) < 0x20 or ord(c) == 0x7F for c in override):
        base = Path(override)
    else:
        xdg_state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
        base = Path(xdg_state) / "nvim" / "herdr-nvim-session"
    socket_hash = hashlib.sha256(socket_path.encode()).hexdigest()
    return base / socket_hash


def _read_bounded_regular_file(path: Path, max_bytes: int = MAX_META_BYTES) -> str | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return None
        if (st.st_mode & 0o022) != 0:
            return None
        if st.st_size > max_bytes:
            return None
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(16384, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        if len(raw) > max_bytes:
            return None
        return raw.decode("utf-8")
    except Exception:
        return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def load_saved_panes(state_dir: Path) -> dict[str, tuple[Path, dict]]:
    """Load saved per-pane metadata records from state_dir safely."""
    records: dict[str, tuple[Path, dict]] = {}
    if not is_safe_dir(state_dir):
        return records
    for path in sorted(state_dir.glob("*.json")):
        if ".tmp." in path.name:
            continue
        text = _read_bounded_regular_file(path)
        if text is None:
            continue
        try:
            data = json.loads(text)
            if not isinstance(data, dict):
                continue
            pane_id = data.get("pane_id")
            if not isinstance(pane_id, str) or not pane_id:
                continue
            if path.stem != pane_key_for_id(pane_id):
                continue
            records[pane_id] = (path, data)
        except Exception:
            continue
    return records


def remove_pane_files(meta_path: Path, state_dir: Path) -> None:
    """Safely delete only the pane's metadata file and sibling .vim file inside state_dir."""
    if not is_safe_dir(state_dir):
        return
    if meta_path.parent != state_dir:
        return
    vim_path = meta_path.with_suffix(".vim")
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dir_fd = os.open(state_dir, dir_flags)
    except OSError:
        return
    try:
        for candidate in (meta_path, vim_path):
            name = candidate.name
            if not name or "/" in name or name in {".", ".."}:
                continue
            try:
                st = os.lstat(candidate)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                continue
            try:
                os.unlink(name, dir_fd=dir_fd)
            except OSError:
                pass
    finally:
        try:
            os.close(dir_fd)
        except OSError:
            pass


def _is_valid_pid(pid: object) -> bool:
    return type(pid) is int and pid > 0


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


def _ps_executable() -> str | None:
    if os.path.isfile("/bin/ps") and os.access("/bin/ps", os.X_OK):
        return "/bin/ps"
    return shutil.which("ps")


def _run_ps(args: list[str]) -> str | None:
    ps_bin = _ps_executable()
    if not ps_bin:
        return None
    try:
        res = subprocess.run(
            [ps_bin, *args],
            capture_output=True,
            text=True,
            errors="surrogateescape",
            timeout=PS_TIMEOUT_S,
        )
        if res.returncode != 0:
            return None
        return res.stdout
    except Exception:
        return None


def read_proc_pgrp(pid: int) -> int | None:
    """Return the process group ID for pid across Linux and macOS/POSIX."""
    if not _is_valid_pid(pid):
        return None
    try:
        return os.getpgid(pid)
    except OSError:
        return None


def shell_has_children(shell_pid: int) -> bool | None:
    """Return True if shell_pid has child processes, False if none, None on error."""
    if not _is_valid_pid(shell_pid):
        return None
    if sys.platform.startswith("linux"):
        try:
            task_children = glob.glob(f"/proc/{shell_pid}/task/*/children")
            if not task_children:
                return None
            for child_file in task_children:
                with open(child_file, "r", encoding="utf-8", errors="surrogateescape") as fh:
                    if fh.read().strip():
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
    if not _is_valid_pid(pid):
        return ""
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{pid}/comm", "r", encoding="utf-8", errors="surrogateescape") as fh:
                return fh.read().strip()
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
    if _is_valid_pid(pid) and proc_comm(pid) == "nvim":
        return True
    return False


def _detect_shell_name(proc: dict, shell_pid: int) -> str | None:
    candidates: list[str] = []
    name = proc.get("name")
    if isinstance(name, str) and name:
        candidates.append(os.path.basename(name).lstrip("-"))
    argv = proc.get("argv")
    if isinstance(argv, list) and argv and isinstance(argv[0], str) and argv[0]:
        candidates.append(os.path.basename(argv[0]).lstrip("-"))
    comm = proc_comm(shell_pid)
    if comm:
        candidates.append(os.path.basename(comm).lstrip("-"))
    if not candidates:
        return None
    if not all(cand in SUPPORTED_SHELLS for cand in candidates):
        return None
    return candidates[0]


def check_pane_state(client: HerdrClient, pane_id: str) -> tuple[str, str | None]:
    """Return ('idle' | 'nvim_running' | 'busy', shell_name | None)."""
    try:
        res = client.call("pane.process_info", {"pane_id": pane_id})
    except Exception:
        return ("busy", None)

    info = res.get("process_info")
    if not isinstance(info, dict):
        return ("busy", None)
    shell_pid = info.get("shell_pid")
    fg_pgid = info.get("foreground_process_group_id")
    fg_procs = info.get("foreground_processes")

    if not _is_valid_pid(shell_pid) or not _is_valid_pid(fg_pgid) or not isinstance(fg_procs, list) or not fg_procs:
        return ("busy", None)

    for proc in fg_procs:
        if isinstance(proc, dict) and _is_nvim_proc(proc):
            return ("nvim_running", None)

    if not all(isinstance(proc, dict) and proc.get("pid") == shell_pid for proc in fg_procs):
        return ("busy", None)

    shell_name = _detect_shell_name(fg_procs[0], shell_pid)
    if shell_name is None:
        return ("busy", None)

    shell_pgrp = read_proc_pgrp(shell_pid)
    if shell_pgrp is None or shell_pgrp != fg_pgid:
        return ("busy", None)

    has_children = shell_has_children(shell_pid)
    if has_children is not False:
        return ("busy", None)

    return ("idle", shell_name)


def pane_visible_state(client: HerdrClient, pane_id: str) -> str:
    """Return 'non_empty', 'empty', or 'error' for the pane's visible buffer."""
    try:
        res = client.call("pane.read", {"pane_id": pane_id, "source": "visible"})
    except Exception:
        return "error"
    read_obj = res.get("read") if isinstance(res.get("read"), dict) else res
    text = read_obj.get("text") or read_obj.get("content") or ""
    if isinstance(text, str):
        return "non_empty" if text.strip() else "empty"
    return "empty"


def is_safe_cwd(cwd: str) -> bool:
    """Reject empty, relative, or control-character paths before PTY keystroke injection."""
    if not isinstance(cwd, str) or not cwd or not os.path.isabs(cwd):
        return False
    for ch in cwd:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or not ch.isprintable() or ch in "\x85\u2028\u2029":
            return False
    return True


def quote_for_shell(value: str, shell_name: str) -> str:
    """Quote a path safely for the detected shell."""
    if shell_name == "fish":
        return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"
    if shell_name in SUPPORTED_SHELLS:
        return shlex.quote(value)
    raise ValueError(f"Unsupported shell: {shell_name}")


def build_restore_command(record: dict, pane_cwd: str | None, shell_name: str = "bash") -> str:
    """Build the shell command that restores Neovim inside a Herdr pane."""
    if shell_name not in SUPPORTED_SHELLS:
        raise ValueError(f"Unsupported shell: {shell_name}")

    session_file = record.get("session_file")
    open_dir = bool(record.get("open_dir")) and not session_file
    nvim_cmd = "HERDR_NVIM_RESTORE=1 nvim ." if open_dir else "HERDR_NVIM_RESTORE=1 nvim"

    target_cwd = record.get("cwd")
    if isinstance(target_cwd, str) and is_safe_cwd(target_cwd) and os.path.isdir(target_cwd):
        real_target = os.path.realpath(target_cwd)
        if is_safe_cwd(real_target):
            same_cwd = False
            if isinstance(pane_cwd, str) and is_safe_cwd(pane_cwd) and os.path.isdir(pane_cwd):
                same_cwd = real_target == os.path.realpath(pane_cwd)
            if not same_cwd:
                quoted = quote_for_shell(real_target, shell_name)
                return f" cd -- {quoted} && {nvim_cmd}"
    # Leading space keeps command out of shell history (bash HISTCONTROL=ignorespace/ignoreboth, zsh HIST_IGNORE_SPACE, fish)
    return f" {nvim_cmd}"


def _fresh_pane_if_safe(client: HerdrClient, pane_id: str) -> dict | None:
    try:
        res = client.call("pane.get", {"pane_id": pane_id})
    except Exception:
        return None
    pane = res.get("pane")
    if not isinstance(pane, dict):
        return None
    if pane.get("agent") or pane.get("agent_session"):
        return None
    return pane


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
            if isinstance(snapshot, dict):
                break
        except Exception:
            time.sleep(0.1)

    if not isinstance(snapshot, dict):
        raise RuntimeError("snapshot_unavailable")

    live_panes = {
        p["pane_id"]: p
        for p in snapshot.get("panes", [])
        if isinstance(p, dict) and isinstance(p.get("pane_id"), str)
    }

    pending: dict[str, dict] = {}
    pruned: list[str] = []
    skipped_agents: list[str] = []

    for pane_id, (meta_path, record) in saved.items():
        pane = live_panes.get(pane_id)
        if pane is None:
            remove_pane_files(meta_path, resolved_dir)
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
            state, shell_name = check_pane_state(client, pane_id)
            if state == "nvim_running":
                already_running.append(pane_id)
                del pending[pane_id]
                idle_since.pop(pane_id, None)
                continue
            if state != "idle" or shell_name is None:
                idle_since.pop(pane_id, None)
                continue

            first_idle = idle_since.setdefault(pane_id, now)
            idle_elapsed = now - first_idle
            vis_state = pane_visible_state(client, pane_id)
            if vis_state == "error":
                # Fail closed when pane.read fails
                continue
            ready = (
                (idle_elapsed >= idle_confirm_s and vis_state == "non_empty")
                or (idle_elapsed >= idle_no_output_fallback_s and vis_state == "empty")
            )
            if not ready:
                continue

            # Re-verify agent status, fresh cwd, and idle shell state right before sending input
            fresh_pane = _fresh_pane_if_safe(client, pane_id)
            if fresh_pane is None:
                skipped_agents.append(pane_id)
                del pending[pane_id]
                idle_since.pop(pane_id, None)
                continue
            recheck_state, recheck_shell = check_pane_state(client, pane_id)
            if recheck_state != "idle" or recheck_shell is None:
                idle_since.pop(pane_id, None)
                continue

            cmd = build_restore_command(pending[pane_id], fresh_pane.get("cwd"), recheck_shell)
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
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        print(json.dumps({"status": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
