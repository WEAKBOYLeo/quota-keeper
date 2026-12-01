# quota-keeper

**English** · [简体中文](README.zh-CN.md)

[![CI](https://github.com/WEAKBOYLeo/quota-keeper/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/WEAKBOYLeo/quota-keeper/actions/workflows/ci.yml)

Check the 5-hour and weekly quotas for **OpenAI Codex** and **Google Antigravity** from one terminal. Quota checks send no model prompts. Optional warm-ups can start reset timers for full, idle windows.

| Quota pool | 5-hour switch | Weekly switch | Warm-up |
| --- | --- | --- | --- |
| Codex | `5h` | `weekly` | `standard` |
| Antigravity Gemini | `5h` | `weekly` | `standard` |
| Antigravity third-party models (`3p`) | `5h` | `weekly` | `standard` |

> [!IMPORTANT]
> Strict mode is on by default. The installed provider CLIs cannot enforce a total token cap per request, so strict mode blocks warm-ups. Quota checks and scheduling work in this mode.

## Quick start

On Linux or macOS, install Python 3.11+ and sign in to at least one provider CLI (`codex login` or `agy`). Install with `uv`:

```sh
uv tool install git+https://github.com/WEAKBOYLeo/quota-keeper.git
quota-keeper init
quota-keeper config
quota-keeper status
```

For a single provider, use `quota-keeper init --provider codex` or `quota-keeper init --provider antigravity`. If a config already exists, edit it at the path shown by `quota-keeper config`. To check one provider without changing the config, use `quota-keeper status --provider codex` or `quota-keeper status --provider antigravity`.

Example status output with sample values:

```text
PROVIDER     POOL    WINDOW  REMAINING  RESETS AT              STATE
codex        codex   5h       82.50%    2027-01-10 12:30       ACTIVE
antigravity  gemini  weekly   64.25%    2027-01-15 16:00       ACTIVE
antigravity  3p      5h      100.00%    epoch 0 (not started)  IDLE (FULL: reset_time_epoch_zero)
```

<details>
<summary>Other installation methods and upgrades</summary>

- From a local clone, run `./install.sh`, `uv tool install .`, or `pipx install .`.
- To refresh the GitHub installation, run `uv tool install --upgrade --force git+https://github.com/WEAKBOYLeo/quota-keeper.git`.
- If the installed command is missing from your shell, run `uv tool update-shell` and reopen your terminal.

</details>

## Configure automatic warm-ups

Edit the sections shown below in `~/.config/quota-keeper/config.toml`, or use the path shown by `quota-keeper config`. The [full configuration example](config.example.toml) lists all settings.

```toml
[codex.warmup_windows]
5h = true
weekly = true

[antigravity.warmup_windows.gemini]
5h = true
weekly = true

[antigravity.warmup_windows.3p]
5h = true
weekly = true
```

Set a switch to `false` to keep that window from independently triggering a warm-up. One request can affect both windows in its pool. All three pools use the fixed `standard` task, which translates three short English transit notices into Simplified Chinese. It uses the same prompt as the former `test` tier, with roughly 100 prompt tokens and a target of roughly 100 output tokens. Client-supplied context contributes to actual input usage. Existing config files still load, and the old `warmup_tier` and `warmup_tiers` settings can be removed.

Gemini's 5-hour window is ready when Antigravity reports exactly 100% quota, regardless of the reset time. After one request, it becomes eligible again when a check sees the quota drop below 100% and a later check sees it return to 100%. The other windows use reset-time detection and may retry in a follow-up check.

If you accept the risk of a single request exceeding its estimate, set `allow_unbounded_warmups = true` under `[general]`. Each quota pool has its own rolling budgets of **50,000 tokens per 5 hours** and **100,000 tokens per 7 days**. The output target controls the translation length. The budget estimates the whole request before launch and uses reported usage afterward, including input and output as well as cache reads and thinking reported by Antigravity. An interrupted request or missing usage report holds the weekly budget for that pool. Unattributed entries from older versions count toward each pool until they expire.

Preview your configuration before scheduling:

```sh
quota-keeper config
quota-keeper check --dry-run
quota-keeper schedule install
quota-keeper schedule status
```

Regular checks run at local clock minutes `:00`, `:05`, `:10`, and so on by default. For windows that use reset-time detection, the scheduler waits `recheck_interval_minutes` (2 by default) after a warm-up and rechecks on the next minute boundary. If the window is still idle and its budget allows, the scheduler retries the task. A running countdown returns the window to regular checks. Query failures and inconclusive results continue observation. The scheduler uses systemd user timers on Linux or launchd on macOS, with cron also available. Re-run `quota-keeper schedule install` after upgrading an existing schedule. Run `quota-keeper schedule uninstall` to stop and remove the job.

## Schedule a one-time warm-up

```sh
quota-keeper refresh --provider codex --hours 2
quota-keeper refresh --provider antigravity --pool gemini --hours 1.5
quota-keeper refresh next --provider antigravity --pool 3p
```

`--hours` attempts a warm-up on the first minute check at or after the deadline, even if the pool is already counting down. `next` waits for the scheduler to confirm that the pool's 5-hour window is full and idle. For Gemini, it waits for a 100% balance that has not already been warmed up. An eligible window can be warmed up at the next regular check. Scheduling again replaces the pending request for that pool.

Both forms run independently of the automatic 5-hour and weekly switches and leave their values as configured. One request may affect both windows in the pool. Provider warm-up settings, quota, token budgets, and cooldowns still apply. Scheduling requires `allow_unbounded_warmups`. Look for `refresh_finished` in the check history for the result. Use the same config and state paths for `refresh` and the background scheduler.

Codex warm-ups use `gpt-6-luna` by default. Set `model` under `[codex]` to override it.

### Check history

`quota-keeper config` shows the JSON Lines log path, which defaults to `~/.local/state/quota-keeper/checks.jsonl`. Each check records its time, window balances and deadlines, and any warm-ups or skip reasons. The `warmups` entries contain target and reported token usage. The `rechecks` entries say whether the timer started, stayed idle, or needs another observation. Match a recheck's `warmup_requested_at` to a request's `requested_at` to compare the result with its token usage. The log stores quota and usage metadata only.

## Commands

| Command | Use it to |
| --- | --- |
| `quota-keeper config [--json]` | See the config path, six switches, standard task, and token policy offline. |
| `quota-keeper status [--provider ...] [--pool ...] [--json]` | Query quota percentages, reset times, and timer state. |
| `quota-keeper check --dry-run` | See whether a warm-up would be sent and why it might be skipped. |
| `quota-keeper check` | Check quotas and run eligible warm-ups if configured. |
| `quota-keeper watch --dry-run` | Preview repeated checks in the foreground. |
| `quota-keeper doctor` | Check CLI paths, sign-in, model selection, and scheduler status. |
| `quota-keeper schedule print` | Preview the generated schedule. |

Pass `--config <path>` or `--state <path>` to use a different file. Keep the same state path across manual and scheduled checks so they share attempt history and token accounting. The default state directory is `~/.local/state/quota-keeper/`.

## Troubleshooting

- **Strict mode skipped a warm-up.** Check the policy with `quota-keeper config`. Strict mode continues monitoring and blocks requests whose total usage cannot be capped.
- **Quota reads 100%, but no warm-up runs.** For Gemini's 5-hour window, `ATTEMPTED (FULL)` means a request has already been sent at the current full balance. For the other windows, a deadline close to the full window length can need two observations. Check the logged skip reason and recheck outcome. `--force` bypasses cooldown and backoff only.
- **Provider binary or sign-in is missing.** Run `quota-keeper doctor`. Set `binary = "/path/to/cli"` under `[codex]` or `[antigravity]` if discovery fails.
- **Antigravity picked a different model than expected.** Run `agy models` and set the slug under `[antigravity.pool_models]`.

[MIT license](LICENSE)
