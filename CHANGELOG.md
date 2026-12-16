# Changelog

All notable changes to **herdr-nvim-session** (`tablerase.herdr-nvim-session`) will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

### Added
- *Upcoming additions will be listed here.*

### Changed
- *Upcoming changes will be listed here.*

### Fixed
- *Upcoming bug fixes will be listed here.*

---

## [0.1.0] - 2026-12-16

> **Initial Public Release: Zero-Config Neovim Session Persistence for Herdr (Linux & macOS).**
>
> Thin, zero-dependency glue wrapper pairing Herdr's startup hook API with Neovim `:mksession!` (and optional `folke/persistence.nvim` interop) so every Neovim pane automatically reopens where you left off after a reboot or server restart.

### Added
- **Zero-Config Neovim & Herdr Integration**:
  - Automatic setup on `VimEnter` with `herdr plugin install Tablerase/herdr-nvim-session` and a one-line Neovim plugin spec.
  - Per-pane isolated session storage (`~/.local/state/nvim/herdr-nvim-session/<socket_hash>/<pane_hash>.{json,vim}`) with optional delegation to `folke/persistence.nvim` and standalone `:mksession!` fallback.
  - User commands: `:HerdrSessionStatus`, `:HerdrSessionSave`, and `:HerdrSessionStop`.
- **Crash, Reboot & Multi-Instance Resilience**:
  - Debounced atomic writes (`tmp` + `fsync` + `rename`) plus synchronous `VimLeavePre` flushing survive `SIGHUP`, `SIGTERM`, and `SIGKILL`.
  - Clean quits (`:q`, `:qa`, `:wq`, `ZZ`) remove the pane marker so intentionally closed editors stay closed.
  - Live-instance PID tracking (`active/<pid>.json`, `skip_cwd_restore_if_active = true`) skips shared directory auto-restore when another live `nvim` is already running in the same root, preventing `E325` swapfile collisions without ever touching user swapfiles.
  - Per-pane Neo-tree directory capture and restoration (`restore_neotree = true`) plus stray `./` directory buffer and ghost Neo-tree buffer cleanup.
- **Cross-Platform Startup Hook (`scripts/restore.py`)**:
  - Stdlib-only Python (`python3 -I`) supporting Linux (`/proc`) and macOS (`ps` fallback).
  - Waits for each saved non-agent pane's shell prompt (`bash`, `zsh`, `fish`, `sh`, `dash`, `ksh`) to become idle, prunes closed panes, and prefixes commands with a leading space to stay out of shell history.
- **Security Hardening & Safe Uninstaller (`scripts/uninstall.py`)**:
  - `0700` state directories, `0600` files, `O_NOFOLLOW`/uid/mode validation, nested `$NVIM` skip, privacy flag detection (`nvim -n -i NONE`), sensitive `sessionoptions` stripping (`terminal`, `globals`), and shell-safe quoting (including `fish`).
  - Interactive and flag-based uninstaller (`--dry-run`, `--yes`, `--keep-state`, `--all`/`--purge-state`, `--keep-herdr-plugin`) using allowlist-only file unlinking and empty-only `os.rmdir()` (never `rmtree`), leaving `folke/persistence.nvim` sessions untouched.
- **Automated Test Suite & CI**:
  - Unit tests for Python restore logic, Neovim PTY lifecycle/security, and safe uninstaller running on `ubuntu-latest` and `macos-latest` in GitHub Actions, plus a live isolated Herdr E2E test suite.
