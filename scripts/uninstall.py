#!/usr/bin/env python3
"""Safe, option-based uninstaller for herdr-nvim-session (Linux & macOS)."""

import argparse
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

PLUGIN_ID = "tablerase.herdr-nvim-session"
MAX_SCAN_FILE_BYTES = 1_048_576
HERDR_TIMEOUT_S = 15.0


def default_state_dir() -> Path:
    """Resolve the Neovim state directory used by herdr-nvim-session."""
    override = os.environ.get("HERDR_NVIM_STATE_DIR")
    if override:
        return Path(override)
    xdg_state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(xdg_state) / "nvim" / "herdr-nvim"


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
    roots = {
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
    return roots


def validate_deletable_dir(
    target: Path,
    *,
    expected_parent: Path | None = None,
    expected_name: str | None = None,
) -> tuple[bool, str]:
    """Ensure target is a real, non-symlink directory safe for recursive deletion."""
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
        p = nvim_config_dir / top
        candidates.append(p)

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
    """Compute a structured uninstall plan and validate any deletion targets."""
    if keep_herdr_plugin or plugin_mode is None:
        herdr_action = "skip"
    elif plugin_mode == "local":
        herdr_action = "unlink"
    else:
        herdr_action = "uninstall"

    remove_state: Path | None = None
    remove_cfg: Path | None = None
    if purge_state:
        if state_dir.exists() or state_dir.is_symlink():
            ok, reason = validate_deletable_dir(state_dir)
            if not ok:
                raise ValueError(reason)
            remove_state = state_dir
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
        lines.append(f"  - Delete saved state: {plan['remove_state_dir']}")
    elif plan["state_dir"].exists():
        lines.append(f"  - Keep saved state: {plan['state_dir']}")
    else:
        lines.append(f"  - Saved state: absent ({plan['state_dir']})")

    if plan["remove_plugin_config_dir"] is not None:
        lines.append(f"  - Delete plugin config dir: {plan['remove_plugin_config_dir']}")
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


def execute_plan(plan: dict, *, herdr_bin: str = "herdr") -> list[str]:
    """Apply the confirmed uninstall actions and return a summary list."""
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
        shutil.rmtree(state_target)
        actions_done.append(f"removed {state_target}")

    cfg_target = plan["remove_plugin_config_dir"]
    if cfg_target is not None and (cfg_target.exists() or cfg_target.is_symlink()):
        ok, reason = validate_deletable_dir(
            cfg_target,
            expected_parent=plan["herdr_config_dir"],
            expected_name=PLUGIN_ID,
        )
        if not ok:
            raise ValueError(reason)
        shutil.rmtree(cfg_target)
        actions_done.append(f"removed {cfg_target}")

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
        help="Also delete saved Neovim pane state and Herdr plugin config directory.",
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
    parser.add_argument("--state-dir", type=Path, default=None, help="Override Neovim herdr-nvim state directory.")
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
                    f"Also delete saved session state & plugin config ({', '.join(targets_desc)})?",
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
