# quota-keeper

**简体中文** · [English](README.md)

[![CI](https://github.com/WEAKBOYLeo/quota-keeper/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/WEAKBOYLeo/quota-keeper/actions/workflows/ci.yml)

在终端查看 **OpenAI Codex** 和 **Google Antigravity** 的 5 小时额度、周额度和重置时间。查询额度不消耗模型 Token。也可以为满额闲置的窗口配置预热，请求启动重置计时。

| 额度池 | 5 小时开关 | 周额度开关 | 预热任务 |
| --- | --- | --- | --- |
| Codex | `5h` | `weekly` | 约 1K、5K 或 20K 输出 Token |
| Antigravity Gemini | `5h` | `weekly` | 约 1K、5K 或 20K 输出 Token |
| Antigravity 第三方模型（`3p`） | `5h` | `weekly` | 约 1K、5K 或 20K 输出 Token |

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

设为 `false` 可关闭该窗口单独触发预热的能力。它仍可查询，也可能受同池另一个窗口触发的请求影响。三个额度池在同一档位翻译相同的英文公交公告，统一输出简体中文。`low`、`medium`、`high` 分别要求输出 24、120、480 条完整的带编号译文，对应约 1,000、5,000、20,000 个输出 Token。旧版 Codex 配置默认使用 `low`，统一任务取代了 `general.warmup_prompt`。

如果能接受单次请求超出估算，在 `[general]` 中设置 `allow_unbounded_warmups = true`。每个额度池独立计算**最近 5 小时 50,000 Token** 和**最近 7 天 100,000 Token** 两条滚动预算。输出目标控制译文长度，预算则按整次请求预估并在结束后根据报告记账，计入输入、输出以及 Antigravity 报告的缓存读取和思考。请求中断或缺少用量报告时，锁住该额度池的整周预算。旧版无法归属到具体额度池的记录在到期前计入每个池。

先演练，再启动定时检查：

```sh
quota-keeper config
quota-keeper check --dry-run
quota-keeper schedule install
quota-keeper schedule status
```

后台任务默认每 5 分钟检查一次。Linux 使用 systemd 用户定时器，macOS 使用 launchd，也支持 cron。运行 `quota-keeper schedule uninstall` 可停止并移除任务。

## 常用命令

| 命令 | 用途 |
| --- | --- |
| `quota-keeper config [--json]` | 离线查看配置路径、六个开关、任务档位和 Token 策略。 |
| `quota-keeper status [--provider ...] [--pool ...] [--json]` | 查询额度余额、重置时间和计时状态。 |
| `quota-keeper check --dry-run` | 演练预热并查看跳过原因。 |
| `quota-keeper check` | 检查额度，按配置发起符合条件的预热。 |
| `quota-keeper watch --dry-run` | 在前台连续演练。 |
| `quota-keeper doctor` | 检查命令路径、登录状态、模型选择和后台任务。 |
| `quota-keeper schedule print` | 预览生成的定时任务配置。 |

可用 `--config <路径>`、`--state <路径>` 指定文件。手动运行和后台任务应使用同一个状态文件，才能共享预热记录和 Token 预算。默认状态目录为 `~/.local/state/quota-keeper/`。

## 常见问题

- **提示严格模式拦住了预热。** 用 `quota-keeper config` 查看当前策略。严格模式下仍可查询额度。
- **额度显示 100%，但没发起预热。** 倒计时接近完整时长时，需要连续观察两次。已发过的同档任务会等到观察到计时运行并重置后才重新触发。`--force` 只跳过冷却和失败退避。
- **找不到命令或登录失败。** 运行 `quota-keeper doctor` 检查。自动检测失败时，可在 `[codex]` 或 `[antigravity]` 中设置 `binary = "/path/to/cli"`。
- **想指定 Antigravity 模型。** 先运行 `agy models` 查看名称，再在 `[antigravity.pool_models]` 中为对应池设置模型。

[MIT 许可证](LICENSE)
