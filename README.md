# quota-keeper

**English** · [简体中文](README.zh-CN.md)

[![CI](https://github.com/WEAKBOYLeo/quota-keeper/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/WEAKBOYLeo/quota-keeper/actions/workflows/ci.yml)
[![MIT license](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

Check remaining quota and reset times for **OpenAI Codex** and **Google Antigravity** from your terminal.

- Track 5-hour and weekly windows for Codex, Antigravity Gemini, and Antigravity third-party models (`3p`).
- Use `status` for a read-only check or add `--json` for scripts.
- Optionally start a new quota window with an automatic or one-time warm-up request.

## Quick start

Requires Linux or macOS, Python 3.11+, Git, [uv](https://docs.astral.sh/uv/getting-started/installation/), and at least one signed-in provider CLI. Install [Codex CLI](https://github.com/openai/codex#quickstart) and sign in with `codex login`, or install [Antigravity CLI](https://antigravity.google/docs/getting-started?tab=cli) and run `agy` interactively to sign in.

Install from the default branch on GitHub and confirm the command is available:

```sh
uv tool install git+https://github.com/WEAKBOYLeo/quota-keeper.git
quota-keeper --version
```

Create a configuration for your provider and check its quotas:

```sh
quota-keeper init --provider codex
quota-keeper status
```

Use `--provider antigravity` for Gemini and `3p`, or omit `--provider` during initialization to enable both services. For an existing installation, `quota-keeper config` shows which file to edit. If your shell cannot find the installed command, run `uv tool update-shell` and open a new terminal.

Example output:

```text
PROVIDER  POOL   WINDOW  REMAINING  RESETS AT                        STATE
--------  -----  ------  ---------  -------------------------------  ------
codex     codex  5h      82.50%     2026-11-01 12:30 (in 2h 15m)     ACTIVE
codex     codex  weekly  64.25%     2026-11-04 16:00 (in 3d 5h 45m)  ACTIVE
```

`status` sends no model prompts. The default configuration blocks all warm-up requests, including when a timer is installed.

## Optional warm-ups

A warm-up sends one short translation task through the provider CLI and consumes quota. To allow it, open the file shown by `quota-keeper config` and set `allow_unbounded_warmups = true` in the existing `[general]` section. The provider CLIs have no hard total-token limit per request. quota-keeper checks a rolling budget of 50,000 tokens per 5 hours and 100,000 per week for each pool. Actual usage includes provider-supplied context and can exceed the estimate. An unmeasured request holds the pool's weekly budget.

Each pool has independent `5h` and `weekly` switches. For example, to let only the weekly window trigger automatic Gemini warm-ups:

```toml
[antigravity.warmup_windows.gemini]
5h = false
weekly = true
```

A request can affect both windows in the same pool. Gemini's 5-hour window can trigger once when the provider reports exactly 100%. A later check must see the balance drop below 100% before it can trigger again. Other windows use their reset time and may retry after a follow-up check. See the [configuration reference](config.example.toml) for all pools, model overrides, and timing options.

### Run in the background

Preview eligible warm-ups and then install the timer:

```sh
quota-keeper check --dry-run
quota-keeper schedule install
quota-keeper schedule status
```

Automatic installation uses a systemd user timer on Linux or a launchd agent on macOS. For cron, use `quota-keeper schedule print --backend cron` and add the generated line to your user crontab. Regular checks run every five minutes by default.

### Schedule one request

Use an active background schedule and the same configuration and state paths when booking a request.

```sh
quota-keeper refresh --provider codex --hours 2
quota-keeper refresh next --provider antigravity --pool 3p
```

`--hours` accepts fractional hours and makes one attempt when due. `next` waits for an eligible 5-hour window. Gemini uses the 100% balance rule above. A new booking replaces the pending one for the same pool. Both forms work with the pool's automatic window switches off and leave those settings as configured. The provider's warm-up setting, cooldown, quota, and token budget still apply.

## Install from source, update, or remove

From a local clone, run `./install.sh`, or use `uv tool install .` or `pipx install .`. The script picks uv or pipx and installs into an isolated environment. Use `./install.sh --help` for schedule and editable-install options.

For an installation made from GitHub with uv, run `uv tool upgrade quota-keeper`. If a background schedule is in use, run `quota-keeper schedule install` again to apply any scheduler changes.

To uninstall, stop the schedule first, then remove the CLI using the installer you used:

```sh
quota-keeper schedule uninstall
uv tool uninstall quota-keeper
```

For pipx, use `pipx uninstall quota-keeper` for the second command. If you added a cron entry, remove that line from your crontab before removing the CLI. Your configuration and history remain on disk.

## Commands and troubleshooting

| Command | When to use it |
| --- | --- |
| `quota-keeper status --provider antigravity --pool gemini` | Query a single pool. Add `--json` for machine-readable results. |
| `quota-keeper config` | Find the config, state, and log paths and check the current settings. |
| `quota-keeper check --dry-run` | Preview a warm-up and see why it would be skipped. |
| `quota-keeper watch --dry-run` | Preview repeated checks in the foreground. |
| `quota-keeper doctor` | Diagnose a missing provider CLI, sign-in, model selection, or timer. |

The JSON Lines history defaults to `~/.local/state/quota-keeper/checks.jsonl`. It records quota observations, warm-up attempts, and skip reasons. Look for `refresh_finished` for a booked request. Run `quota-keeper config` to find the active paths.

## Contributing

Run `python3 -m unittest discover -s tests -v` from a clone. The tests use simulated provider responses and can run without provider accounts. For bugs, include the command, version, and a redacted error message in a [GitHub issue](https://github.com/WEAKBOYLeo/quota-keeper/issues).

Released under the [MIT license](LICENSE).
