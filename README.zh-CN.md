# quota-keeper

**简体中文** · [English](README.md)

[![CI](https://github.com/WEAKBOYLeo/quota-keeper/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/WEAKBOYLeo/quota-keeper/actions/workflows/ci.yml)
[![MIT 许可证](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

在终端查看 **OpenAI Codex** 和 **Google Antigravity** 的剩余额度与重置时间。

- 跟踪 Codex、Antigravity Gemini 和第三方模型（`3p`）的 5 小时额度与周额度。
- 用 `status` 查询额度。需要在脚本中使用结果时，加上 `--json`。
- 可选发出一条简短的预热请求来启动额度窗口，支持自动触发或预约一次。

## 快速上手

需要 Linux 或 macOS、Python 3.11+、Git、[uv](https://docs.astral.sh/uv/getting-started/installation/)，以及至少一个已登录的服务。安装 [Codex CLI](https://github.com/openai/codex#quickstart) 后运行 `codex login`，或安装 [Antigravity CLI](https://antigravity.google/docs/getting-started?tab=cli) 后运行 `agy` 并按提示登录。

从 GitHub 的默认分支安装，并确认命令可用：

```sh
uv tool install git+https://github.com/WEAKBOYLeo/quota-keeper.git
quota-keeper --version
```

按所用服务初始化配置，再查询额度：

```sh
quota-keeper init --provider codex
quota-keeper status
```

要查询 Gemini 和 `3p`，初始化时用 `--provider antigravity`。同时使用两个服务时，直接运行 `quota-keeper init`。已有配置时，可用 `quota-keeper config` 找到配置文件并编辑。若终端找不到安装后的命令，运行 `uv tool update-shell` 后打开新终端。

示例输出：

```text
PROVIDER  POOL   WINDOW  REMAINING  RESETS AT                        STATE
--------  -----  ------  ---------  -------------------------------  ------
codex     codex  5h      82.50%     2026-11-01 12:30 (in 2h 15m)     ACTIVE
codex     codex  weekly  64.25%     2026-11-04 16:00 (in 3d 5h 45m)  ACTIVE
```

`status` 不向模型发送消息。默认配置会拦住所有预热请求，安装后台定时任务后也是如此。

## 可选的预热功能

预热会通过服务的命令行工具发送一条简短的翻译任务，消耗模型额度。要启用预热，打开 `quota-keeper config` 显示的配置文件，在现有的 `[general]` 段中设定 `allow_unbounded_warmups = true`。服务的命令行工具无法限制单次请求的总 Token 数。quota-keeper 为每个额度池检查两条滚动预算：最近 5 小时 50,000 Token，最近 7 天 100,000 Token。实际用量包括服务附带的上下文，可能超出估算。无法确认用量的请求会占用该池的周预算。

每个额度池有独立的 `5h` 和 `weekly` 自动预热开关。例如，让 Gemini 只有周额度窗口可以自动触发预热：

```toml
[antigravity.warmup_windows.gemini]
5h = false
weekly = true
```

一次请求可能同时影响同池的两个窗口。Gemini 的 5 小时额度达到实际 100% 时可触发一次。后续需先读到额度低于 100%，再恢复满额，才能再次触发。其他窗口按重置时间判断，并可能在复查时重试。[完整配置示例](config.example.toml)列出了所有额度池、模型和时间设置。

### 后台定时运行

先预览哪些额度会触发，再安装定时任务：

```sh
quota-keeper check --dry-run
quota-keeper schedule install
quota-keeper schedule status
```

Linux 自动安装 systemd 用户定时器，macOS 自动安装 launchd 后台任务。使用 cron 时，运行 `quota-keeper schedule print --backend cron`，将生成的条目添加到用户 crontab。常规检查默认每 5 分钟运行一次。

### 预约一次预热

预约由已启用的后台任务执行。预约命令和后台任务需要使用同一套配置和状态文件。

```sh
quota-keeper refresh --provider codex --hours 2
quota-keeper refresh next --provider antigravity --pool 3p
```

`--hours` 支持小数，到点后尝试一次。`next` 等待下一次符合条件的 5 小时窗口，Gemini 仍按 100% 余额判断。同一额度池的新预约会替换旧预约。两种预约都可在自动预热开关关闭时执行，也不会改动开关。服务级预热设置、冷却时间、额度和 Token 预算仍然生效。

## 从源码安装、更新与卸载

克隆仓库后，运行 `./install.sh`、`uv tool install .` 或 `pipx install .`。安装脚本会选择 uv 或 pipx，将工具装在独立环境中。运行 `./install.sh --help` 可查看后台定时和可编辑安装选项。

用 uv 从 GitHub 安装后，可运行 `uv tool upgrade quota-keeper` 更新。如果已经配置后台任务，再运行一次 `quota-keeper schedule install` 应用新的定时规则。

卸载时先停止定时任务，再用安装时的工具卸载命令：

```sh
quota-keeper schedule uninstall
uv tool uninstall quota-keeper
```

用 pipx 安装时，第二条改为 `pipx uninstall quota-keeper`。如果手动添加了 cron 条目，请先从用户 crontab 删除那一行。卸载会保留配置和历史记录。

## 常用命令与排查

| 命令 | 用途 |
| --- | --- |
| `quota-keeper status --provider antigravity --pool gemini` | 只查询指定额度池。加 `--json` 可输出 JSON。 |
| `quota-keeper config` | 查看配置、状态和日志路径，以及当前设置。 |
| `quota-keeper check --dry-run` | 预览预热，并查看跳过原因。 |
| `quota-keeper watch --dry-run` | 在前台预览多轮检查。 |
| `quota-keeper doctor` | 排查命令行工具、登录、模型选择和定时任务。 |

默认日志是 `~/.local/state/quota-keeper/checks.jsonl`，记录额度、预热尝试和跳过原因。预约结果可查看 `refresh_finished` 事件。实际使用的路径以 `quota-keeper config` 为准。

## 参与开发

克隆后可运行 `python3 -m unittest discover -s tests -v`。测试使用模拟数据，无需登录服务。报告问题时，请在 [GitHub Issues](https://github.com/WEAKBOYLeo/quota-keeper/issues) 中附上命令、版本和脱敏后的错误信息。

项目采用 [MIT 许可证](LICENSE)。
