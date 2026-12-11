#!/usr/bin/env python3
"""Safe, option-based uninstaller for herdr-nvim-session (Linux & macOS).

Uses allowlist-only file matching and empty-only directory removal so foreign
user files can never be deleted even when custom directories are supplied.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

PLUGIN_ID = "tablerase.herdr-nvim-session"
MAX_SCAN_FILE_BYTES = 1_048_576
MAX_JSON_BYTES = 65_536
MAX_VIM_BYTES = 2_097_152
HERDR_TIMEOUT_S = 15.0

HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
PID_RE = re.compile(r"^[1-9][0-9]*$")
TMP_NAME_RE = re.compile(r"^[0-9a-f]{64}\.(?:json|vim)\.tmp\.[0-9a-zA-Z_]+$")
ACTIVE_TMP_NAME_RE = re.compile(r"^[1-9][0-9]*\.json\.tmp\.[0-9a-zA-Z_]+$")


def default_state_dir() -> Path:
    """Resolve the Neovim state directory used by herdr-nvim-session."""
    override = os.environ.get("HERDR_NVIM_STATE_DIR")
    if override:
        return Path(override)
    xdg_state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(xdg_state) / "nvim" / "herdr-nvim-session"


def default_nvim_config_dir() -> Path:
    """Resolve the user's Neovim config directory."""
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(xdg_cfg) / "nvim"


def default_herdr_config_dir() -> Path:
    """Resolve the user's Herdr config directory."""
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(xdg_cfg) / "herdr"


def _forbidden_roots() -> set[Path]:
    home = Path.home().resolve()
    xdg_state = Path(os.environ.get("XDG_STATE_HOME") or (home / ".local" / "state"))
    xdg_cfg = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config"))
    return {
        Path("/").resolve(),
        home,
        Path.cwd().resolve(),
        xdg_state.resolve(),
        xdg_cfg.resolve(),
        (xdg_state / "nvim").resolve(),
        (xdg_state / "nvim" / "sessions").resolve(),
        (xdg_cfg / "nvim").resolve(),
        (xdg_cfg / "herdr").resolve(),
    }


def validate_deletable_dir(
    target: Path,
    *,
    expected_parent: Path | None = None,
    expected_name: str | None = None,
) -> tuple[bool, str]:
    """Ensure target is a real, non-symlink directory safe for cleanup."""
    if target.is_symlink():
        return (False, f"refusing symlink deletion target: {target}")
    if not target.exists():
        return (True, "")
    if not target.is_dir():
        return (False, f"refusing non-directory deletion target: {target}")
    try:
        resolved = target.resolve(strict=True)
    except OSError as exc:
        return (False, f"cannot resolve {target}: {exc}")

    if len(resolved.parts) < 3 or resolved in _forbidden_roots():
        return (False, f"refusing unsafe deletion path: {resolved}")

    if expected_parent is not None:
        try:
            parent_resolved = expected_parent.resolve(strict=True)
        except OSError as exc:
            return (False, f"cannot resolve expected parent {expected_parent}: {exc}")
        if not resolved.is_relative_to(parent_resolved):
            return (False, f"refusing path outside {parent_resolved}: {resolved}")

    if expected_name is not None and resolved.name != expected_name:
        return (False, f"refusing unexpected directory name {resolved.name!r} (expected {expected_name!r})")

    return (True, "")


def _read_owned_regular_bytes(path: Path, max_bytes: int) -> bytes | None:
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
        return raw
    except OSError:
        return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def is_plugin_json_file(path: Path) -> bool:
    """Verify path is a non-symlink regular file matching herdr-nvim-session JSON metadata."""
    if not HEX64_RE.match(path.stem) or path.suffix != ".json":
        return False
    raw = _read_owned_regular_bytes(path, MAX_JSON_BYTES)
    if raw is None:
        return False
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    pane_id = data.get("pane_id")
    socket_path = data.get("socket_path")
    if not isinstance(pane_id, str) or not pane_id or not isinstance(socket_path, str) or not socket_path:
        return False
    expected_stem = hashlib.sha256(pane_id.encode("utf-8")).hexdigest()
    return path.stem == expected_stem


def is_plugin_vim_session_file(path: Path) -> bool:
    """Verify path is a non-symlink regular Neovim :mksession file."""
    if not HEX64_RE.match(path.stem) or path.suffix != ".vim":
        return False
    raw = _read_owned_regular_bytes(path, MAX_VIM_BYTES)
    if raw is None:
        return False
    first_line = raw.split(b"\n", 1)[0].rstrip(b"\r")
    return first_line == b"let SessionLoad = 1"


def is_plugin_tmp_file(path: Path) -> bool:
    """Verify path is a non-symlink regular temp file written by herdr-nvim-session."""
    if not TMP_NAME_RE.match(path.name):
        return False
    try:
        st = path.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        return False
    return True


def is_plugin_active_file(path: Path) -> bool:
    """Verify path is a non-symlink regular live-PID marker written by herdr-nvim-session."""
    if not PID_RE.match(path.stem) or path.suffix != ".json":
        return False
    raw = _read_owned_regular_bytes(path, MAX_JSON_BYTES)
    if raw is None:
        return False
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    pid = data.get("pid")
    cwd = data.get("cwd")
    if type(pid) is not int or str(pid) != path.stem:
        return False
    return isinstance(cwd, str) and os.path.isabs(cwd)


def is_plugin_active_tmp_file(path: Path) -> bool:
    """Verify path is a non-symlink regular temp file under active/."""
    if not ACTIVE_TMP_NAME_RE.match(path.name):
        return False
    try:
        st = path.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        return False
    return True


def collect_state_cleanup_items(state_dir: Path) -> tuple[list[Path], list[Path], list[Path]]:
    """Collect ONLY verified plugin artifacts inside state_dir.

    Returns (files_to_delete, subdirs_to_rmdir, skipped_foreign_entries).
    """
    files_to_delete: list[Path] = []
    subdirs_to_rmdir: list[Path] = []
    skipped_foreign: list[Path] = []

    if not state_dir.exists() or state_dir.is_symlink() or not state_dir.is_dir():
        return (files_to_delete, subdirs_to_rmdir, skipped_foreign)

    try:
        top_entries = sorted(state_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return (files_to_delete, subdirs_to_rmdir, skipped_foreign)

    for child in top_entries:
        try:
            st = child.lstat()
        except OSError:
            skipped_foreign.append(child)
            continue

        is_socket_dir = stat.S_ISDIR(st.st_mode) and bool(HEX64_RE.match(child.name))
        is_cwd_dir = stat.S_ISDIR(st.st_mode) and child.name == "cwd"
        is_active_dir = stat.S_ISDIR(st.st_mode) and child.name == "active"
        if not (is_socket_dir or is_cwd_dir or is_active_dir):
            skipped_foreign.append(child)
            continue

        try:
            inner_entries = sorted(child.iterdir(), key=lambda p: p.name)
        except OSError:
            skipped_foreign.append(child)
            continue

        for entry in inner_entries:
            try:
                est = entry.lstat()
            except OSError:
                skipped_foreign.append(entry)
                continue
            if not stat.S_ISREG(est.st_mode):
                skipped_foreign.append(entry)
                continue

            if is_socket_dir and (
                is_plugin_json_file(entry)
                or is_plugin_vim_session_file(entry)
                or is_plugin_tmp_file(entry)
            ):
                files_to_delete.append(entry)
            elif is_cwd_dir and (is_plugin_vim_session_file(entry) or is_plugin_tmp_file(entry)):
                files_to_delete.append(entry)
            elif is_active_dir and (is_plugin_active_file(entry) or is_plugin_active_tmp_file(entry)):
                files_to_delete.append(entry)
            else:
                skipped_foreign.append(entry)

        subdirs_to_rmdir.append(child)

    return (files_to_delete, subdirs_to_rmdir, skipped_foreign)


def detect_herdr_plugin_mode(herdr_bin: str | None = "herdr") -> str | None:
    """Return 'local', 'github', or None depending on how PLUGIN_ID is registered."""
    resolved_bin = shutil.which(herdr_bin) if herdr_bin else None
    if not resolved_bin:
        return None
    try:
        res = subprocess.run(
            [resolved_bin, "plugin", "list"],
            capture_output=True,
            text=True,
            timeout=HERDR_TIMEOUT_S,
        )
    except Exception:
        return None
    if res.returncode != 0:
        return None
    token_re = re.compile(rf"(?:^|\s){re.escape(PLUGIN_ID)}(?:\s|$)")
    for line in res.stdout.splitlines():
        if token_re.search(line):
            if "[local:" in line:
                return "local"
            return "github"
    return None


def find_nvim_config_references(nvim_config_dir: Path) -> list[Path]:
    """Scan Neovim config files (read-only) for references to herdr-nvim-session."""
    matches: list[Path] = []
    if not nvim_config_dir.is_dir():
        return matches

    candidates: list[Path] = []
    for top in ("init.lua", "init.vim"):
        candidates.append(nvim_config_dir / top)

    for sub in ("lua", "plugin"):
        sub_dir = nvim_config_dir / sub
        if not sub_dir.is_dir() or sub_dir.is_symlink():
            continue
        for root, dirs, files in os.walk(sub_dir, followlinks=False):
            dirs[:] = sorted(d for d in dirs if d not in {".git", "lazy"})
            for name in sorted(files):
                if name.endswith((".lua", ".vim")):
                    candidates.append(Path(root) / name)

    for path in candidates:
        try:
            st = path.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_SCAN_FILE_BYTES:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if "herdr-nvim-session" in text:
            matches.append(path)

    return matches


def build_plan(
    *,
    plugin_mode: str | None,
    keep_herdr_plugin: bool,
    purge_state: bool,
    state_dir: Path,
    plugin_config_dir: Path,
    herdr_config_dir: Path,
    nvim_references: list[Path],
) -> dict:
    """Compute a structured uninstall plan and validate any cleanup targets."""
    if keep_herdr_plugin or plugin_mode is None:
        herdr_action = "skip"
    elif plugin_mode == "local":
        herdr_action = "unlink"
    else:
        herdr_action = "uninstall"

    remove_state: Path | None = None
    state_files: list[Path] = []
    state_subdirs: list[Path] = []
    skipped_foreign: list[Path] = []
    remove_cfg: Path | None = None

    if purge_state:
        if state_dir.exists() or state_dir.is_symlink():
            ok, reason = validate_deletable_dir(state_dir)
            if not ok:
                raise ValueError(reason)
            remove_state = state_dir
            state_files, state_subdirs, skipped_foreign = collect_state_cleanup_items(state_dir)
        if plugin_config_dir.exists() or plugin_config_dir.is_symlink():
            ok, reason = validate_deletable_dir(
                plugin_config_dir,
                expected_parent=herdr_config_dir,
                expected_name=PLUGIN_ID,
            )
            if not ok:
                raise ValueError(reason)
            remove_cfg = plugin_config_dir

    return {
        "plugin_id": PLUGIN_ID,
        "plugin_mode": plugin_mode,
        "herdr_action": herdr_action,
        "remove_state_dir": remove_state,
        "state_files_to_delete": state_files,
        "state_subdirs_to_rmdir": state_subdirs,
        "skipped_foreign_entries": skipped_foreign,
        "remove_plugin_config_dir": remove_cfg,
        "state_dir": state_dir,
        "plugin_config_dir": plugin_config_dir,
        "herdr_config_dir": herdr_config_dir,
        "nvim_references": nvim_references,
    }


def format_plan(plan: dict) -> str:
    """Format an uninstall plan for terminal display."""
    lines = ["Uninstall plan for herdr-nvim-session:"]
    action = plan["herdr_action"]
    if action == "unlink":
        lines.append(f"  - Herdr plugin: unlink {plan['plugin_id']} (local link)")
    elif action == "uninstall":
        lines.append(f"  - Herdr plugin: uninstall {plan['plugin_id']}")
    else:
        reason = "kept by --keep-herdr-plugin" if plan["plugin_mode"] else "not registered in Herdr"
        lines.append(f"  - Herdr plugin: skip ({reason})")

    if plan["remove_state_dir"] is not None:
        count = len(plan["state_files_to_delete"])
        lines.append(
            f"  - Delete {count} plugin session file(s) under {plan['remove_state_dir']} "
            "(non-plugin files are never touched)"
        )
        if plan["skipped_foreign_entries"]:
            lines.append("  - Preserved non-plugin entries inside state dir:")
            for entry in plan["skipped_foreign_entries"]:
                lines.append(f"      * {entry}")
    elif plan["state_dir"].exists():
        lines.append(f"  - Keep saved state: {plan['state_dir']}")
    else:
        lines.append(f"  - Saved state: absent ({plan['state_dir']})")

    if plan["remove_plugin_config_dir"] is not None:
        lines.append(f"  - Remove plugin config dir only if empty: {plan['remove_plugin_config_dir']}")
    elif plan["plugin_config_dir"].exists():
        lines.append(f"  - Keep plugin config dir: {plan['plugin_config_dir']}")

    if plan["nvim_references"]:
        lines.append("  - Neovim config files referencing herdr-nvim-session (not modified automatically):")
        for ref in plan["nvim_references"]:
            lines.append(f"      * {ref}")
    else:
        lines.append("  - Neovim config references: none found")

    return "\n".join(lines)


def prompt_yes_no(question: str, *, default_yes: bool) -> bool:
    """Prompt the user on stdin; EOF aborts safely by returning False."""
    suffix = "[Y/n]" if default_yes else "[y/N]"
    while True:
        sys.stdout.write(f"{question} {suffix} ")
        sys.stdout.flush()
        answer = sys.stdin.readline()
        if not answer:
            return False
        norm = answer.strip().lower()
        if norm == "":
            return default_yes
        if norm in {"y", "yes"}:
            return True
        if norm in {"n", "no"}:
            return False


def _unlink_regular_only(path: Path) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return False
    try:
        path.unlink()
        return True
    except OSError:
        return False


def _rmdir_if_empty(path: Path) -> bool:
    try:
        os.rmdir(path)
        return True
    except OSError:
        return False


def execute_plan(plan: dict, *, herdr_bin: str = "herdr") -> list[str]:
    """Apply confirmed uninstall actions using allowlist-only file unlinking."""
    actions_done: list[str] = []

    if plan["herdr_action"] in {"unlink", "uninstall"}:
        resolved_bin = shutil.which(herdr_bin)
        if not resolved_bin:
            raise RuntimeError(f"Herdr binary {herdr_bin!r} not found on PATH")
        subcmd = plan["herdr_action"]
        subprocess.run(
            [resolved_bin, "plugin", subcmd, PLUGIN_ID],
            check=True,
            timeout=HERDR_TIMEOUT_S,
        )
        actions_done.append(f"herdr plugin {subcmd} {PLUGIN_ID}")

    state_target = plan["remove_state_dir"]
    if state_target is not None and (state_target.exists() or state_target.is_symlink()):
        ok, reason = validate_deletable_dir(state_target)
        if not ok:
            raise ValueError(reason)

        deleted_count = 0
        for file_path in plan["state_files_to_delete"]:
            if _unlink_regular_only(file_path):
                deleted_count += 1
        if deleted_count:
            actions_done.append(f"deleted {deleted_count} plugin session file(s) under {state_target}")

        for subdir in plan["state_subdirs_to_rmdir"]:
            _rmdir_if_empty(subdir)
        if _rmdir_if_empty(state_target):
            actions_done.append(f"removed empty directory {state_target}")
        elif state_target.exists():
            actions_done.append(f"preserved non-empty directory {state_target} (contains non-plugin files)")

    cfg_target = plan["remove_plugin_config_dir"]
    if cfg_target is not None and (cfg_target.exists() or cfg_target.is_symlink()):
        ok, reason = validate_deletable_dir(
            cfg_target,
            expected_parent=plan["herdr_config_dir"],
            expected_name=PLUGIN_ID,
        )
        if not ok:
            raise ValueError(reason)
        if _rmdir_if_empty(cfg_target):
            actions_done.append(f"removed empty directory {cfg_target}")
        else:
            actions_done.append(f"preserved non-empty directory {cfg_target} (contains user files)")

    return actions_done


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Uninstall herdr-nvim-session safely with optional state cleanup.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show the uninstall plan without making any changes.",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Apply without interactive prompts (keeps saved state unless --all/--purge-state is set).",
    )
    purge_group = parser.add_mutually_exclusive_group()
    purge_group.add_argument(
        "--all",
        "--purge-state",
        dest="purge_state",
        action="store_true",
        help="Also delete verified plugin session files and remove empty plugin dirs.",
    )
    purge_group.add_argument(
        "--keep-state",
        action="store_true",
        help="Keep saved Neovim pane state (default in --yes mode).",
    )
    parser.add_argument(
        "--keep-herdr-plugin",
        action="store_true",
        help="Do not unregister the plugin from Herdr (useful with --purge-state).",
    )
    parser.add_argument("--state-dir", type=Path, default=None, help="Override Neovim herdr-nvim-session state directory.")
    parser.add_argument("--nvim-config-dir", type=Path, default=None, help="Override Neovim config directory.")
    parser.add_argument("--herdr-config-dir", type=Path, default=None, help="Override Herdr config directory.")
    return parser.parse_args(argv)


def run_uninstall(
    argv: list[str] | None = None,
    *,
    herdr_bin: str = "herdr",
    is_tty: bool | None = None,
) -> int:
    args = parse_args(argv)
    state_dir = args.state_dir if args.state_dir is not None else default_state_dir()
    nvim_cfg_dir = args.nvim_config_dir if args.nvim_config_dir is not None else default_nvim_config_dir()
    herdr_cfg_dir = args.herdr_config_dir if args.herdr_config_dir is not None else default_herdr_config_dir()
    plugin_cfg_dir = herdr_cfg_dir / "plugins" / "config" / PLUGIN_ID

    resolved_herdr = shutil.which(herdr_bin)
    plugin_mode = detect_herdr_plugin_mode(resolved_herdr)
    nvim_refs = find_nvim_config_references(nvim_cfg_dir)

    try:
        if args.dry_run:
            plan = build_plan(
                plugin_mode=plugin_mode,
                keep_herdr_plugin=args.keep_herdr_plugin,
                purge_state=args.purge_state,
                state_dir=state_dir,
                plugin_config_dir=plugin_cfg_dir,
                herdr_config_dir=herdr_cfg_dir,
                nvim_references=nvim_refs,
            )
            print(format_plan(plan))
            print("\nDry run only: no changes were made.")
            return 0

        tty = sys.stdin.isatty() if is_tty is None else is_tty
        if not args.yes and not tty:
            plan = build_plan(
                plugin_mode=plugin_mode,
                keep_herdr_plugin=args.keep_herdr_plugin,
                purge_state=args.purge_state,
                state_dir=state_dir,
                plugin_config_dir=plugin_cfg_dir,
                herdr_config_dir=herdr_cfg_dir,
                nvim_references=nvim_refs,
            )
            print(format_plan(plan))
            print("Not a terminal: pass --yes to apply or --dry-run to preview.", file=sys.stderr)
            return 2

        keep_herdr = args.keep_herdr_plugin
        purge_state = args.purge_state

        if not args.yes:
            initial_plan = build_plan(
                plugin_mode=plugin_mode,
                keep_herdr_plugin=keep_herdr,
                purge_state=purge_state,
                state_dir=state_dir,
                plugin_config_dir=plugin_cfg_dir,
                herdr_config_dir=herdr_cfg_dir,
                nvim_references=nvim_refs,
            )
            print(format_plan(initial_plan))
            print()
            if not keep_herdr and plugin_mode is not None:
                if not prompt_yes_no(f"Remove Herdr plugin '{PLUGIN_ID}'?", default_yes=True):
                    keep_herdr = True
            if not args.purge_state and not args.keep_state and (state_dir.exists() or plugin_cfg_dir.exists()):
                targets_desc = []
                if state_dir.exists():
                    targets_desc.append(str(state_dir))
                if plugin_cfg_dir.exists():
                    targets_desc.append(str(plugin_cfg_dir))
                purge_state = prompt_yes_no(
                    f"Also delete verified plugin session files in ({', '.join(targets_desc)})?",
                    default_yes=False,
                )

        final_plan = build_plan(
            plugin_mode=plugin_mode,
            keep_herdr_plugin=keep_herdr,
            purge_state=purge_state,
            state_dir=state_dir,
            plugin_config_dir=plugin_cfg_dir,
            herdr_config_dir=herdr_cfg_dir,
            nvim_references=nvim_refs,
        )

        actions_done = execute_plan(final_plan, herdr_bin=resolved_herdr or herdr_bin)
    except (ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Uninstall aborted: {exc}", file=sys.stderr)
        return 1

    if actions_done:
        print("Completed:")
        for item in actions_done:
            print(f"  - {item}")
    else:
        print("Nothing to remove.")

    if final_plan["nvim_references"]:
        print("\nNext step in Neovim:")
        print("  Remove the 'herdr-nvim-session' entry from:")
        for ref in final_plan["nvim_references"]:
            print(f"    - {ref}")
        print("  Then run `:Lazy clean` inside Neovim if you use lazy.nvim.")

    print("\nNote: folke/persistence.nvim sessions under ~/.local/state/nvim/sessions/ were not touched.")
    return 0


def main() -> int:
    return run_uninstall()


if __name__ == "__main__":
    raise SystemExit(main())
