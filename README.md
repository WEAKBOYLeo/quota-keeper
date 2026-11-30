# quota-keeper

**English** | [简体中文](README.zh-CN.md)

A lightweight, zero-dependency CLI tool and background scheduler that monitors **Antigravity (`agy`)** and **OpenAI Codex (`codex`)** 5-hour and weekly subscription quotas, and automatically triggers a minimal warm-up prompt whenever a quota pool is full and its reset clock has not started yet.

## Why?

Both Antigravity and Codex subscriptions start their 5-hour rolling reset window (and in some pools, their weekly window) only when you make your first request after a reset. If a window resets while you are away and stays idle at 100%, you lose hours of reset timer progress before your next coding session.

`quota-keeper` solves this cleanly:
1. **Zero-token quota probing every 5 minutes** using official local interfaces:
   - **Codex (`codex`)**: queries `codex app-server --listen stdio://` via JSON-RPC `account/rateLimits/read` (0 tokens consumed).
   - **Antigravity (`agy`)**: spawns `agy` briefly in a PTY with a temporary `--settings` `statusLine` hook to capture the live `quota` JSON payload (0 tokens consumed), including both `gemini` (`gemini-5h`, `gemini-weekly`) and third-party `3p` (`3p-5h`, `3p-weekly`) pools.
2. **Smart idle-window detection**:
   - Detects `remaining_fraction >= 0.999` paired with an unset/epoch-zero/expired reset timestamp, or a rolling full-window countdown (`reset_in_seconds >= window_seconds - tolerance`).
   - Guardrails against false triggers: tracks pinned reset timestamps across polls, enforces per-pool cooldowns (`900s` default) and exponential failure backoff, and uses an exclusive `flock` run lock.
3. **Minimal, isolated warm-up**:
   - **Codex**: runs `codex exec --ephemeral --skip-git-repo-check -s read-only -C <tmpdir> "Reply with OK only."`.
   - **Antigravity**: auto-picks the lightest model for each idle pool (e.g., `gemini-3.8-flash-low` for `gemini`, `claude-sonnet-...-low` or `gpt-oss-...` for `3p`), runs `agy -p "Reply with OK only." --output-format json --disable-slash-commands`, and optionally cleans up the temporary conversation via `agy conversations clean`.

## Requirements

- Python **3.11+** (zero external runtime dependencies — standard library only)
- One or both CLIs installed and authenticated interactively at least once:
  - `codex` (`codex login`)
  - `agy` (`agy` or `agy acp --login`)

## Installation

### Option 1: `uv` (Recommended)

From a local clone:
```bash
uv tool install .
```

Directly from GitHub:
```bash
uv tool install git+https://github.com/WEAKBOYLeo/quota-keeper.git
```

### Option 2: `pipx` or `pip`

```bash
pipx install .
# or
python3 -m pip install --user .
```

### Option 3: One-step installer script

```bash
git clone https://github.com/WEAKBOYLeo/quota-keeper.git
cd quota-keeper
./install.sh              # installs CLI via uv / pipx / pip
./install.sh --schedule   # also installs and starts the 5-minute background timer
```

## Quick Start

1. Check binaries, authentication, and model discovery:
   ```bash
   quota-keeper doctor
   ```

2. Inspect live 5-hour and weekly quotas (0 tokens consumed):
   ```bash
   quota-keeper status
   quota-keeper status --json
   ```

3. Dry-run the auto-trigger logic safely:
   ```bash
   quota-keeper check --dry-run
   ```

4. Generate default configuration (optional):
   ```bash
   quota-keeper init
   ```

5. Enable automatic 5-minute background checks:
   ```bash
   # Linux (systemd --user) or macOS (launchd)
   quota-keeper schedule install

   # Inspect timer status
   quota-keeper schedule status

   # Or print units / cron line without installing
   quota-keeper schedule print
   ```

## CLI Reference

| Command | Description |
|---|---|
| `quota-keeper status [--provider all\|codex\|antigravity] [--pool NAME] [--json]` | Query current quotas and show whether each window is `ACTIVE` or `IDLE (FULL)`. |
| `quota-keeper check [--dry-run] [--force] [--provider ...] [--pool ...] [--json]` | Check quotas and run at most one minimal warm-up per idle pool (respecting cooldowns unless `--force`). |
| `quota-keeper watch [--interval SEC] [--dry-run] [--once]` | Foreground polling loop. |
| `quota-keeper init [--force]` | Write `~/.config/quota-keeper/config.toml`. |
| `quota-keeper doctor [--json]` | Verify Python version, CLI paths, auth status, model resolution, and scheduler status. |
| `quota-keeper schedule {install,uninstall,status,print}` | Manage `systemd --user` (Linux), `launchd` (macOS), or `cron` scheduling. |

Global options: `--config <path>`, `--state <path>`, `-v`/`--verbose`, `--version`.

## Configuration

Configuration lives at `~/.config/quota-keeper/config.toml` (override with `--config` or `QUOTA_KEEPER_CONFIG`). See [config.example.toml](config.example.toml) for all options:

- `[general]`: `interval_minutes`, `cooldown_seconds`, `failure_backoff_base_seconds`, `failure_backoff_max_seconds`, `full_remaining_threshold`, `full_window_tolerance_seconds`, `full_weekly_tolerance_seconds`, `warmup_prompt`, `log_file`.
- `[codex]`: `enabled`, `binary`, `query_timeout_seconds`, `warmup_enabled`, `warmup_timeout_seconds`, `model`, `limit_ids`, `extra_exec_args`.
- `[antigravity]`: `enabled`, `binary`, `query_timeout_seconds`, `warmup_enabled`, `warmup_timeout_seconds`, `cleanup_conversation`, `pools`.
- `[antigravity.pool_models]`: explicit model slugs for `gemini`, `3p`, or custom pools (empty auto-selects the lightest model).

Runtime state (`state.json`, `run.lock`, and `quota-keeper.log`) is stored in `~/.local/state/quota-keeper/` with `0600` file permissions. Account identifiers (`email`, `accountId`) are redacted from output.

## Troubleshooting

- **`agy` binary not found in systemd/cron**: `quota-keeper` automatically searches `~/.local/bin/agy`, `~/.gemini/bin/agy`, `/usr/local/bin/agy`, and `/opt/homebrew/bin/agy`. You can also set `binary = "/path/to/agy"` in `config.toml` or export `QUOTA_KEEPER_AGY_BIN`.
- **`Antigravity CLI is not signed in`**: Run `agy` (or `agy acp --login`) once interactively to cache CLI credentials.
- **No `3p` model found**: Set `3p = "<model-slug>"` under `[antigravity.pool_models]` (run `agy models` to see available slugs). `quota-keeper` deliberately refuses to warm up `3p` using a Gemini model.

## License

[MIT](LICENSE)
