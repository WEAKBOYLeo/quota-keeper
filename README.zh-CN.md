# quota-keeper

**简体中文** · [English](README.md)

[![CI](https://github.com/WEAKBOYLeo/quota-keeper/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/WEAKBOYLeo/quota-keeper/actions/workflows/ci.yml)

在终端查看 **OpenAI Codex** 和 **Google Antigravity** 的 5 小时额度、周额度和重置时间。查询额度不消耗模型 Token。也可以为满额闲置的窗口配置预热，请求启动重置计时。

| 额度池 | 5 小时开关 | 周额度开关 | 预热任务 |
| --- | --- | --- | --- |
| Codex | `5h` | `weekly` | `standard` |
| Antigravity Gemini | `5h` | `weekly` | `standard` |
| Antigravity 第三方模型（`3p`） | `5h` | `weekly` | `standard` |

> [!IMPORTANT]
> 默认开启严格模式。当前两个服务的命令行工具无法为单次请求设定总 Token 硬上限，因此严格模式会拦住预热请求。额度查询和后台定时检查可以照常使用。

## 快速上手

适用于 Linux 和 macOS，需要 Python 3.11+。先登录至少一个服务（`codex login` 或 `agy`），再用 `uv` 安装：

```sh
uv tool install git+https://github.com/WEAKBOYLeo/quota-keeper.git
quota-keeper init
quota-keeper config
quota-keeper status
```

只使用一个服务时，把初始化命令换成 `quota-keeper init --provider codex` 或 `quota-keeper init --provider antigravity`。已有配置时，直接编辑 `quota-keeper config` 显示的文件。临时只查一个服务可用 `quota-keeper status --provider codex` 或 `quota-keeper status --provider antigravity`。

<details>
<summary>其他安装方式和更新命令</summary>

- 克隆仓库后，可运行 `./install.sh`、`uv tool install .` 或 `pipx install .`。
- 从 GitHub 安装的版本可用 `uv tool install --upgrade --force git+https://github.com/WEAKBOYLeo/quota-keeper.git` 更新。
- 安装后找不到命令时，运行 `uv tool update-shell` 并重开终端。

</details>

## 配置自动预热

编辑 `~/.config/quota-keeper/config.toml` 中的对应段落。自定义路径以 `quota-keeper config` 显示的结果为准。[完整配置示例](config.example.toml)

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

设为 `false` 可关闭该窗口单独触发预热的能力。它仍可查询，也可能受同池另一个窗口触发的请求影响。三个额度池统一使用固定的 `standard` 任务，沿用原 `test` 档的三条英文公交公告，翻译为简体中文。提示词约 100 Token，译文目标约 100 Token。客户端附加的上下文也会计入实际输入，按客户端报告的用量记账。旧配置文件可以继续使用，并可删去 `warmup_tier` 和 `warmup_tiers`。

Gemini 的 5 小时窗口在 Antigravity 报告额度恰好为 100% 时满足预热条件。发出一次请求后，需先读到低于 100%，再读到恢复 100%，才会重新满足条件。其他窗口按重置时间判断，也可以在复查时重试。

如果能接受单次请求超出估算，在 `[general]` 中设置 `allow_unbounded_warmups = true`。每个额度池独立计算**最近 5 小时 50,000 Token** 和**最近 7 天 100,000 Token** 两条滚动预算。输出目标控制译文长度，预算则按整次请求预估并在结束后根据报告记账，计入输入、输出以及 Antigravity 报告的缓存读取和思考。请求中断或缺少用量报告时，锁住该额度池的整周预算。旧版无法归属到具体额度池的记录在到期前计入每个池。

先演练，再启动定时检查：

```sh
quota-keeper config
quota-keeper check --dry-run
quota-keeper schedule install
quota-keeper schedule status
```

常规检查默认在本地时间每小时的 `:00`、`:05`、`:10` 等时刻运行。对于按重置时间判断的窗口，预热后等待 `recheck_interval_minutes`（默认 2 分钟），再在下一个分钟刻度复查。确认窗口仍闲置且预算充足时重发任务，确认计时后恢复常规频率。查询失败或结果待确认时只继续观察。Linux 使用 systemd 用户定时器，macOS 使用 launchd，也支持 cron。升级已有安装时重新运行 `quota-keeper schedule install` 应用新日程。运行 `quota-keeper schedule uninstall` 可停止并移除任务。

## 预约一次预热

```sh
quota-keeper refresh --provider codex --hours 2
quota-keeper refresh --provider antigravity --pool gemini --hours 1.5
quota-keeper refresh next --provider antigravity --pool 3p
```

`--hours` 到点后在下一轮分钟检查中尝试一次，即使该池正在计时。`next` 等待后台检查确认该池的 5 小时窗口已满额且闲置，再尝试一次。Gemini 按满额规则执行，额度达到 100% 且这一轮尚未预热时即可触发。窗口已满足条件时，可以在下次常规检查时执行。同一额度池的新预约会替换原预约。

两种预约都独立于 5 小时和周额度的自动预热开关，也不会修改这些开关。一次请求可能同时影响同池的两个窗口。服务级的预热开关、额度、用量预算和冷却规则仍然生效，预约也需要开启 `allow_unbounded_warmups`。结果可在检查日志的 `refresh_finished` 记录中查看。如果通过 `--config` 或 `--state` 指定了路径，预约与后台检查应使用同一组路径。

Codex 默认用 `gpt-6-luna` 执行自动和单次预热。可通过 `[codex]` 下的 `model` 指定其他模型。

### 检查日志

默认写入 `~/.local/state/quota-keeper/checks.jsonl`，实际路径可用 `quota-keeper config` 查看。每轮记录检查时间、各窗口额度和重置时间、发出的请求或跳过原因。`warmups` 里有目标输入、输出和实际用量，`rechecks` 里有仍闲置、待确认或开始倒计时的结果。`warmup_requested_at` 对应请求的 `requested_at`，可据此对照用量和启动结果。日志保留额度和用量数据，不保存提示词或回复。

## 常用命令

| 命令 | 用途 |
| --- | --- |
| `quota-keeper config [--json]` | 离线查看配置路径、六个开关、标准预热任务和 Token 策略。 |
| `quota-keeper status [--provider ...] [--pool ...] [--json]` | 查询额度余额、重置时间和计时状态。 |
| `quota-keeper check --dry-run` | 演练预热并查看跳过原因。 |
| `quota-keeper check` | 检查额度，按配置发起符合条件的预热。 |
| `quota-keeper watch --dry-run` | 在前台连续演练。 |
| `quota-keeper doctor` | 检查命令路径、登录状态、模型选择和后台任务。 |
| `quota-keeper schedule print` | 预览生成的定时任务配置。 |

可用 `--config <路径>`、`--state <路径>` 指定文件。手动运行和后台任务应使用同一个状态文件，才能共享预热记录和 Token 预算。默认状态目录为 `~/.local/state/quota-keeper/`。

## 常见问题

- **提示严格模式拦住了预热。** 用 `quota-keeper config` 查看当前策略。严格模式下仍可查询额度。
- **额度显示 100%，但没发起预热。** Gemini 的 5 小时窗口显示 `ATTEMPTED (FULL)` 时，表示这一轮满额已发出过请求。其他窗口的倒计时接近完整时长时，可能需要连续观察两次。查看日志里的跳过原因和复查结果。`--force` 只跳过冷却和失败退避。
- **找不到命令或登录失败。** 运行 `quota-keeper doctor` 检查。自动检测失败时，可在 `[codex]` 或 `[antigravity]` 中设置 `binary = "/path/to/cli"`。
- **想指定 Antigravity 模型。** 先运行 `agy models` 查看名称，再在 `[antigravity.pool_models]` 中为对应池设置模型。

[MIT 许可证](LICENSE)
