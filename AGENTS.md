# Agent Instructions & Project Rules for `herdr-nvim-session`

## Branching & Release Lifecycle
- **`main` (Production Branch)**:
  - Holds verified, stable release versions tracked by end-users (`herdr plugin install`, `herdr plugin update`).
  - Do not commit work-in-progress directly to `main`.
- **`develop` (Integration Trunk)**:
  - Default base branch for ongoing feature and bugfix work.
  - Create short-lived `feat/*` and `fix/*` branches off `develop`, validate locally, and merge back into `develop`.
- **Release Cadence**:
  1. Update `version` in `herdr-plugin.toml` and move entries from `[Unreleased]` to `[X.Y.Z] - YYYY-MM-DD` in `CHANGELOG.md`.
  2. Run full local validation (unit tests + live Herdr E2E + uninstall dry-run).
  3. Merge `develop` into `main` and push `main`.
  4. Tag `vX.Y.Z` on `main` and push the tag — `.github/workflows/ci.yml` verifies `herdr-plugin.toml` matches the tag, runs Linux + macOS unit tests, and publishes the GitHub Release using the matching `CHANGELOG.md` section (falling back to `--generate-notes`).
- **Emergency Hotfixes**:
  - Branch off `main` (`fix/<issue>`), validate, merge to `main`, tag patch version, and back-merge into `develop`.

## Commit & Agent Guardrails
- **Commit Signing**: Sign local commits with SSH (`git commit -S -m "..."`). Check `ssh-add -l` before running signed commits so automation never hangs on passphrase prompts.
- **No Unrequested Remote Tags or Pushes**: Do not create or push `v*` release tags (or push to `origin`) unless explicitly asked by the user.
- **Keep It Thin & Dependency-Free**: Python scripts (`scripts/restore.py`, `scripts/uninstall.py`) must remain stdlib-only and work under `python3 -I`.
- **Safety Invariants**:
  - Never delete or modify Neovim swapfiles (`.swp`/`.swo`/`.swn`).
  - Never use recursive deletion (`shutil.rmtree` / `rm -rf`) in `scripts/uninstall.py` (enforced by unit tests).
  - Never touch `folke/persistence.nvim` sessions under `~/.local/state/nvim/sessions/`.
  - Never stop, kill, or mutate the user's running `default` Herdr session; E2E tests must always use an isolated `--session`.

## Test Tiers

| Tier | Command | Needs | Runs in CI |
| --- | --- | --- | --- |
| Unit & Security (Python + Neovim PTY) | `python3 -B -m unittest discover -s tests -p 'test_*_unit.py' -v` | `python3`, `nvim` | Yes (`ubuntu-latest`, `macos-latest`) |
| Live Herdr E2E | `python3 -B tests/test_herdr_e2e.py` | `herdr`, `nvim`, plugin linked/installed | No (local-only; `herdr` binary not on GitHub runners) |
| Uninstaller Preview | `python3 -B scripts/uninstall.py --dry-run --all` | `python3` | No (local smoke check) |

### No Silent Skips in CI
- Under `CI=1`, prerequisites expected in CI (such as `nvim` in `tests/test_nvim_unit.py`) must **fail** rather than silently skip.
- Local-only tests (`tests/test_herdr_e2e.py`) skip cleanly when `herdr` is unavailable.
