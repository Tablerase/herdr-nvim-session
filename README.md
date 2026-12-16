# herdr-nvim-session

<img src="./assets/banner.svg" alt="Herdr Nvim Session Banner" title="Herdr Nvim Session Banner" width="100%">

> [!Note]
> **Thin Wrapper / Glue Plugin:**
> `herdr-nvim-session` does **not** reinvent terminal multiplexing or Neovim session storage.
>
> It is a small **glue wrapper** (zero third-party runtime dependencies) that wires together existing, battle-tested work by other authors
> so Neovim automatically reopens in its original Herdr panes after a reboot or server restart.

---

## Built on Others' Work

All of the heavy lifting is done by these upstream projects:

- **[Herdr](https://herdr.dev)** — handles workspaces, tabs, split layouts, working directories, native AI coding agent session resume, and the plugin/Unix-socket API (`session.snapshot`, `pane.process_info`, `pane.read`, `pane.send_input`).
- **[Neovim](https://neovim.io)** — provides built-in `:mksession!` serialization and exit/signal lifecycle state (`VimEnter`, `VimLeavePre`, `VimLeave`, `v:exiting`).
- **[`folke/persistence.nvim`](https://github.com/folke/persistence.nvim)** (by Folke Lemaitre, bundled with **[LazyVim](https://www.lazyvim.org/)**) — handles directory- and Git-branch-aware session management whenever installed. (When absent, `herdr-nvim-session` falls back to native `:mksession!`.)
- **Inspired by [`cantona/herdr-revive`](https://github.com/cantona/herdr-revive) and `tmux-resurrect` / `tmux-continuum`** — `herdr-revive` inspired the Herdr pane-relaunch idea; this wrapper focuses strictly on Neovim session files so it stays tiny, daemon-free, and unaffected by panes whose processes redirect stdio (such as `agy`).

---

## Quick Setup (Zero Config)

Two steps — **one command in Herdr, one line in Neovim**. No `setup()` call or `opts = {}` required.

### 1. Install in Herdr

```sh
herdr plugin install Tablerase/herdr-nvim-session
```

*(For local development from a clone: `herdr plugin link /path/to/herdr-nvim-session`)*

### 2. Enable in Neovim

It auto-initializes at `VimEnter` with sensible defaults. Pick whichever matches your config:

- **LazyVim / `lazy.nvim`** (create e.g. `~/.config/nvim/lua/plugins/herdr-nvim-session.lua`):

  ```lua
  return { "Tablerase/herdr-nvim-session", lazy = false }
  ```

- **Neovim 0.12+ built-in `vim.pack`**:

  ```lua
  vim.pack.add({ "https://github.com/Tablerase/herdr-nvim-session" })
  ```

- **`vim-plug`**:

  ```vim
  Plug 'Tablerase/herdr-nvim-session'
  ```

- **Plain `init.lua` (no plugin manager)**:

  ```lua
  vim.opt.rtp:prepend("/path/to/herdr-nvim-session")
  ```

That's it. Next time your PC shuts down or Herdr restarts, simply run `herdr` — every pane where Neovim was open will reopen Neovim at your last buffers, splits, and cursor positions.

---

## What It Handles Automatically

- **Per-pane isolation & swapfile collision avoidance:** Multiple `nvim` panes open in the same root folder keep independent sessions (`<socket_hash>/<pane_id>.{json,vim}`), preserve each pane's own Neo-tree directory location across restarts, and skip shared directory auto-restore when another live `nvim` is already running in that folder (preventing `E325` swapfile collisions without ever deleting user swapfiles).
- **Crash & reboot safe:** Debounced saves + atomic writes (`tmp` + `rename`) survive `SIGHUP` (Herdr stop / PTY close), `SIGTERM` (PC shutdown), and `SIGKILL`.
- **Clean quit stays closed:** Quitting normally (`:q`, `:qa`, `:wq`, `ZZ` → `vim.v.exiting == 0`) deletes that pane's marker so closed editors don't reopen on reboot.
- **Manual launch auto-restore too:** Starting `nvim` or `nvim .` manually restores the saved session for that directory when no other live `nvim` is already open there (cleaning up Neo-tree directory hijacks and ghost buffers).
- **Safe around agents & shells:** Ignores piped stdin and transient Git edits (`COMMIT_EDITMSG`, `MERGE_MSG`, `git-rebase-todo`), skips AI agent panes and busy panes, prunes closed panes, and prefixes shell commands with a leading space to stay out of shell history (`bash`, `zsh`, `fish`).

## Requirements

- **Herdr** `>= 0.9.1`
- **Neovim** `>= 0.10`
- **Python** `>= 3.10` (stdlib only, zero third-party packages)
- **OS:** Linux (`/proc`) and macOS (`ps` fallback; macOS behavior is CI-tested on `macos-latest`)

## Optional Configuration

You only need `opts = { ... }` or `require("herdr-nvim-session").setup({ ... })` if you want to override defaults:

| Option | Default | Description |
| --- | --- | --- |
| `auto_restore` | `true` | Auto-restore cwd session when starting plain `nvim`. |
| `auto_restore_on_dir` | `true` | Auto-restore cwd session when starting `nvim .` or `nvim <dir>`. |
| `skip_cwd_restore_if_active` | `true` | Skip shared cwd auto-restore on manual `nvim` / `nvim .` when another live `nvim` is already running in the same directory (prevents swapfile collisions). |
| `restore_neotree` | `true` | Reopen Neo-tree at each pane's last directory location on Herdr restore. |
| `debounce_ms` | `500` | Debounce delay (ms) for saves on buffer, window, tab, write, and focus events. |
| `cursor_hold_debounce_ms` | `2000` | Debounce delay (ms) for periodic saves on `CursorHold`. |
| `cleanup_neotree` | `true` | Close scheduled Neo-tree hijacks on restore and wipe ghost `neo-tree` buffers. |
| `use_persistence_nvim` | `true` | Delegate cwd session saving/loading to `folke/persistence.nvim` when available. |
| `ignored_filetypes` | `{ "gitcommit", "gitrebase", "jj", "crontab", "sudoers", "pass" }` | Filetypes excluded from session persistence. |
| `ignored_basenames` | `{ "COMMIT_EDITMSG", "MERGE_MSG", "git-rebase-todo" }` | Transient filenames excluded from session persistence. |
| `ignored_path_prefixes` | `{ "/dev/shm/" }` | Path prefixes excluded from session persistence. |
| `respect_privacy_flags` | `true` | Skip saving when Neovim is launched with `noswapfile` and empty `shada`. |
| `strip_sensitive_sessionoptions` | `true` | Strip `terminal` and `globals` from `sessionoptions` during save. |
| `state_dir` | `nil` | Override state directory (must be absolute; defaults to `$HERDR_NVIM_STATE_DIR` or `stdpath("state") .. "/herdr-nvim-session"`). |

To opt out of automatic setup on `VimEnter`, set `vim.g.herdr_nvim_session_disable_auto_setup = true` before startup.

## Updating

- **Herdr plugin:** Run `herdr plugin update` (or `herdr plugin update tablerase.herdr-nvim-session`). To pin a specific release tag instead of tracking `main`, install with `herdr plugin install --ref v0.1.0 Tablerase/herdr-nvim-session`.
- **Neovim plugin:** Update via your plugin manager (`:Lazy update` in LazyVim/`lazy.nvim`, `:lua vim.pack.update()` in Neovim 0.12+, or `:PlugUpdate`).
- **Release notes:** See [CHANGELOG.md](CHANGELOG.md) and GitHub Releases (`v*` SemVer tags).

## Uninstall

### Quick manual uninstall

1. Remove the Herdr plugin:

   ```sh
   herdr plugin uninstall tablerase.herdr-nvim-session
   ```

   *(If you linked a local clone, run `herdr plugin unlink tablerase.herdr-nvim-session` instead.)*
2. Remove the `herdr-nvim-session` line from your Neovim config (and run `:Lazy clean` if using `lazy.nvim`).
3. *(Optional)* Delete saved per-pane session files:

   ```sh
   rm -rf ~/.local/state/nvim/herdr-nvim-session
   ```

### Guided / option-based uninstall script

`scripts/uninstall.py` previews what will be removed, unregisters either GitHub or local Herdr plugins automatically, never modifies your Neovim dotfiles directly, and lets you choose whether to keep or purge saved session state:

```sh
# Preview what would be removed without changing anything
python3 scripts/uninstall.py --dry-run

# Interactive mode (prompts before removing plugin / state)
python3 scripts/uninstall.py

# Non-interactive: unregister Herdr plugin, keep saved state
python3 scripts/uninstall.py --yes --keep-state

# Non-interactive: unregister Herdr plugin AND delete saved state + plugin config dir
python3 scripts/uninstall.py --yes --all

# Only clear saved state while keeping the Herdr plugin registered
python3 scripts/uninstall.py --yes --keep-herdr-plugin --purge-state
```

> **Note:** `scripts/uninstall.py` never uses recursive `rm -rf`/`rmtree` — it only deletes verified plugin session files (`.json`/`.vim`) and removes directories only when empty, so foreign user files and `folke/persistence.nvim` sessions under `~/.local/state/nvim/sessions/` are never touched.

## User Commands

- `:HerdrSessionStatus` — Show active state, Herdr pane ID, backend (`persistence.nvim` or `standalone`), and session file paths.
- `:HerdrSessionSave` — Force an immediate save of the current session and pane metadata.
- `:HerdrSessionStop` — Stop session persistence for the current Neovim instance and delete its Herdr pane marker.

## Security & Trust Boundaries

- **Session files execute Vimscript on restore:** Both Neovim's `:source` and `herdr-nvim-session` load `.vim` session files automatically (`auto_restore = true`). State directories are created with mode `0700` and files with `0600` using exclusive atomic writes; symlinks, non-user-owned files, and group/world-writable directories or files are rejected. Keep `state_dir` / `HERDR_NVIM_STATE_DIR` strictly user-private (never point it at a shared or untrusted directory).
- **Privacy & sensitive editors:** `terminal` and `globals` are stripped from `'sessionoptions'` during saves, nested Neovim (`$NVIM`) is skipped so it cannot clobber or delete the outer pane's state, and privacy invocations (`nvim -n -i NONE`) plus `/dev/shm/` and transient filetypes (`gitcommit`, `crontab`, `sudoers`, `pass`) are ignored.
- **Shell injection & timing caveats:** `scripts/restore.py` verifies `HERDR_SOCKET_PATH` ownership, inspects only verified supported interactive shells (`bash`, `zsh`, `fish`, `sh`, `dash`, `ksh`), rejects `cwd` values containing control characters, applies shell-specific quoting (including `fish`), and re-verifies pane state right before calling `pane.send_input`. Still, keystroke injection into a live PTY has a brief check/send race if you type at the exact instant of restore, and shell history suppression requires `HISTCONTROL=ignorespace`/`ignoreboth` in Bash or `HIST_IGNORE_SPACE` in Zsh.
- **Safe uninstallation:** `scripts/uninstall.py` never performs recursive directory deletion; it refuses symlinks, root/home/cwd paths, and `folke/persistence.nvim`'s `sessions/` directory, only unlinks verified plugin `.json`/`.vim` session files, and only removes directories when empty.

## How It Works

1. **Inside a Herdr pane (`HERDR_ENV=1`):** Neovim verifies `$HERDR_SOCKET_PATH` and skips nested `$NVIM` instances, saving `<state_dir>/<sha256(socket_path)>/<sha256(pane_id)>.{json,vim}` alongside the directory session (`folke/persistence.nvim` or `<state_dir>/cwd/<sha256(cwd)>.vim`).
2. **On exit:** Clean quits (`vim.v.exiting == 0 and vim.v.dying == 0`) remove the pane marker; signals (`SIGHUP`, `SIGTERM`) flush a final save and keep the marker intact.
3. **On Herdr startup:** Herdr's `[[startup]]` hook runs `python3 -I scripts/restore.py` once, checks `session.snapshot` and `pane.process_info` over Herdr's Unix socket, waits for each saved non-agent pane's shell prompt to become idle, and runs `HERDR_NVIM_RESTORE=1 nvim`.

## Running Tests

### Unit tests (no Herdr server required)

Runs Python unit tests (mock Unix socket + Linux/macOS process helpers) and standalone Neovim PTY tests (zero-config auto-setup, `SIGHUP`, `SIGTERM`, `SIGKILL`, clean quit, same-cwd multi-pane isolation, manual `nvim .` / `nvim`, `COMMIT_EDITMSG`, and user commands):

```sh
python3 -m unittest discover -s tests -p 'test_*_unit.py' -v
```

### Live Herdr end-to-end test

Requires `herdr` and `nvim` on `PATH` and `tablerase.herdr-nvim-session` linked/installed in Herdr. Runs in an isolated temporary session (`herdr --session herdr-nvim-session-e2e`) without touching your `default` session:

```sh
python3 tests/test_herdr_e2e.py
```

## License

[MIT](LICENSE)
