# quota-keeper

**English** · [简体中文](README.zh-CN.md)

[![CI](https://github.com/WEAKBOYLeo/quota-keeper/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/WEAKBOYLeo/quota-keeper/actions/workflows/ci.yml)

Check the 5-hour and weekly quotas for **OpenAI Codex** and **Google Antigravity** from one terminal. Quota checks send no model prompts. Optional warm-ups can start reset timers for full, idle windows.

| Quota pool | 5-hour switch | Weekly switch | Warm-up |
| --- | --- | --- | --- |
| Codex | `5h` | `weekly` | 1K, 5K, or 20K output target |
| Antigravity Gemini | `5h` | `weekly` | 1K, 5K, or 20K output target |
| Antigravity third-party models (`3p`) | `5h` | `weekly` | 1K, 5K, or 20K output target |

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
[codex]
warmup_tier = "low"

[codex.warmup_windows]
5h = true
weekly = true

[antigravity.warmup_windows.gemini]
5h = true
weekly = true

[antigravity.warmup_windows.3p]
5h = true
weekly = true

[antigravity.warmup_tiers]
gemini = "low"
3p = "low"
```

Set a switch to `false` to keep that window from independently triggering a warm-up. One request can affect both windows in its pool. All three pools use the same English-to-Simplified-Chinese transport notices at the same tier. The prompt asks for 24, 120, or 480 complete numbered lines for `low`, `medium`, and `high`, with approximate targets of 1,000, 5,000, and 20,000 output tokens. Older Codex configurations default to `low` and use the shared task in place of `general.warmup_prompt`.

If you accept the risk of a single request exceeding its estimate, set `allow_unbounded_warmups = true` under `[general]`. Each quota pool has its own rolling budgets of **50,000 tokens per 5 hours** and **100,000 tokens per 7 days**. The output target controls the translation length. The budget estimates the whole request before launch and uses reported usage afterward, including input and output as well as cache reads and thinking reported by Antigravity. An interrupted request or missing usage report holds the weekly budget for that pool. Unattributed entries from older versions count toward each pool until they expire.

Preview your configuration before scheduling:

```sh
quota-keeper config
quota-keeper check --dry-run
quota-keeper schedule install
quota-keeper schedule status
```

The scheduler defaults to every 5 minutes. It uses systemd user timers on Linux or launchd on macOS, with cron also available. Run `quota-keeper schedule uninstall` to stop and remove the job.

## Commands

| Command | Use it to |
| --- | --- |
| `quota-keeper config [--json]` | See the config path, six switches, task tiers, and token policy offline. |
| `quota-keeper status [--provider ...] [--pool ...] [--json]` | Query quota percentages, reset times, and timer state. |
| `quota-keeper check --dry-run` | See whether a warm-up would be sent and why it might be skipped. |
| `quota-keeper check` | Check quotas and run eligible warm-ups if configured. |
| `quota-keeper watch --dry-run` | Preview repeated checks in the foreground. |
| `quota-keeper doctor` | Check CLI paths, sign-in, model selection, and scheduler status. |
| `quota-keeper schedule print` | Preview the generated schedule. |

Pass `--config <path>` or `--state <path>` to use a different file. Keep the same state path across manual and scheduled checks so they share attempt history and token accounting. The default state directory is `~/.local/state/quota-keeper/`.

## Troubleshooting

- **Strict mode skipped a warm-up.** Check the policy with `quota-keeper config`. Strict mode continues monitoring and blocks requests whose total usage cannot be capped.
- **Quota reads 100%, but no warm-up runs.** A deadline close to the full window length needs two observations. After a request, the same tier waits until a running timer is observed and its window resets. `--force` bypasses cooldown and backoff only.
- **Provider binary or sign-in is missing.** Run `quota-keeper doctor`. Set `binary = "/path/to/cli"` under `[codex]` or `[antigravity]` if discovery fails.
- **Antigravity picked a different model than expected.** Run `agy models` and set the slug under `[antigravity.pool_models]`.

[MIT license](LICENSE)
