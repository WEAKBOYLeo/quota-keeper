# CLAUDE.md

Developer & agent guide for `quota-keeper`.

## Architecture

`quota-keeper` is a standalone, zero-dependency Python 3.11+ package (`src/quota_keeper/`) using Hatchling for packaging.

- `models.py`: Dataclasses (`WindowStatus`, `PoolQuota`, `ProviderReport`, `WarmupResult`, `RunSummary`).
- `config.py`: XDG paths (`~/.config/quota-keeper/config.toml`, `~/.local/state/quota-keeper/state.json`), TOML parsing via `tomllib`, and binary auto-discovery (`find_binary`).
- `detector.py`: Determines warm-up eligibility. Gemini's 5-hour window uses an exact 100% balance and the saved attempt marker. Other windows use reset-time detection with consecutive observations for rolling full-window countdowns.
- `providers/codex.py`:
  - `query`: Spawns `codex app-server --listen stdio://`, sends `initialize` + `initialized` + `account/rateLimits/read` JSON-RPC 2.0 requests, parses `rateLimitsByLimitId` / `rateLimits`, redacts `accountId`.
  - `warmup`: Runs `codex exec --ephemeral --skip-git-repo-check -s read-only -C <tmpdir> --json` in an isolated temporary directory.
- `providers/antigravity.py`:
  - `query`: Creates a temporary directory (`0700`) with a one-shot `statusLine` Python hook script passed via `agy --settings`, launches `agy` under a PTY (`pty.openpty()`), captures the live `quota` JSON (`gemini-5h`, `gemini-weekly`, `3p-5h`, `3p-weekly`), terminates the process group cleanly, and redacts `email`.
  - `list_models` / `resolve_model`: Parses `agy models` (handling `\r` spinner frames and ANSI escapes) and picks the lightest model matching the pool (`gemini` vs `3p`), never falling back to a Gemini model for `3p`.
  - `warmup`: Runs `agy -p <prompt> --output-format json --disable-slash-commands --model <slug>` in a temporary directory and optionally cleans up the conversation via `agy conversations clean --yes <id>`.
- `state.py`: Non-blocking `fcntl.flock` `RunLock`, atomic `0600` JSON `StateStore`, per-pool cooldown and exponential failure backoff.
- `runner.py`: Coordinates `status` (read-only), `check` (locked, stateful), and one-time pool warm-ups queued for scheduled checks.
- `scheduler.py`: Generates and installs/uninstalls `systemd --user` timers (Linux), `launchd` plists (macOS), and `cron` lines.
- `cli.py`: `argparse` CLI (`status`, `check`, `refresh`, `watch`, `init`, `config`, `doctor`, `schedule`).

## Development & Tests

```bash
python3 -m unittest discover -s tests -v
python3 -m compileall -q src tests
uv build
```

All tests mock subprocesses, PTYs, and system schedulers so `unittest` runs offline without touching real quotas or user state. Never commit `state.json`, `run.lock`, logs, or personal identifiers.
