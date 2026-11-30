# quota-keeper

[English](README.md) | **简体中文**

一个零外部依赖的轻量命令行工具与后台定时任务，用于监控 **Antigravity (`agy`)** 和 **OpenAI Codex (`codex`)** 的 5 小时额度与周额度及重置时间；当检测到额度是满的且重置计时尚未开始时，自动发起一次极简请求消耗极少量额度，从而提前启动重置倒计时。

## 为什么需要它？

Antigravity 和 Codex 的订阅重置窗口通常只在重置后**第一次发起请求**时才开始计时。如果额度重置后长时间不使用（窗口保持 100% 满额闲置），重置计时器就不会走动，等真正开始写代码时才发现必须重新等待完整的 5 小时或周重置周期。

`quota-keeper` 通过以下方式自动解决这个问题：
1. **每 5 分钟零消耗查询额度**：
   - **Codex (`codex`)**：通过官方 `codex app-server --listen stdio://` 的 JSON-RPC 方法 `account/rateLimits/read` 读取 5 小时与周额度及精确重置时间戳（不消耗模型额度）。
   - **Antigravity (`agy`)**：在伪终端（PTY）中通过临时 `--settings` 注入 `statusLine` 钩子短暂启动 `agy` 获取实时 `quota` JSON（不发送对话消息，不消耗额度），同时覆盖 `gemini`（`gemini-5h` / `gemini-weekly`）与第三方 `3p`（`3p-5h` / `3p-weekly`）两个额度池。
2. **精准判断“未开始计算重置时间”**：
   - 当剩余额度满额（`remaining_fraction >= 0.999`）且重置时间为空、`1970-01-01T00:00:00Z`（epoch 0）、已过期，或剩余倒计时接近完整窗口时长（如 `>= 5h - 60s`）时，判定为 `IDLE (FULL)`。
   - **防抖与防循环刷额度**：记录上一次观察到的重置时间戳，若计时器已固定并正常递减则跳过；内置每池冷却时间（默认 `900s`）、失败指数退避和 `flock` 并发文件锁。
3. **极简保活触发与隔离**：
   - **Codex**：在临时空目录中执行 `codex exec --ephemeral --skip-git-repo-check -s read-only "Reply with OK only."`，不留会话记录、不读取项目文件。
   - **Antigravity**：按额度池自动挑选最轻量的模型（如 `gemini` 优先选 `flash-low`，`3p` 优先选 `claude-sonnet-...-low` / `gpt-oss-...`，且绝不用 Gemini 冒充 `3p`），执行 `agy -p "Reply with OK only." --output-format json --disable-slash-commands`，并在结束后自动清理临时会话（`agy conversations clean`）。

## 前置条件

- **Python 3.11+**（仅使用标准库，无需额外第三方依赖）
- 本地已安装并完成过一次交互式登录：
  - `codex`（`codex login`）
  - `agy`（运行一次 `agy` 或 `agy acp --login`）

## 安装方式

### 方式一：`uv` 安装（推荐）

本地仓库安装：
```bash
uv tool install .
```

或从 GitHub 直接安装：
```bash
uv tool install git+https://github.com/<your-org>/quota-keeper.git
```

### 方式二：`pipx` 或 `pip` 安装

```bash
pipx install .
# 或者
python3 -m pip install --user .
```

### 方式三：一键安装脚本

```bash
git clone https://github.com/<your-org>/quota-keeper.git
cd quota-keeper
./install.sh              # 安装 CLI
./install.sh --schedule   # 安装 CLI 并启用每 5 分钟后台定时任务
```

## 快速上手

1. 体检二进制路径、登录态和自动模型选择：
   ```bash
   quota-keeper doctor
   ```

2. 查看当前 5 小时和周额度及重置时间（0 额度消耗）：
   ```bash
   quota-keeper status
   quota-keeper status --json
   ```

3. 演练检测与触发计划（不实际发模型请求）：
   ```bash
   quota-keeper check --dry-run
   ```

4. 生成默认配置文件（可选）：
   ```bash
   quota-keeper init
   ```

5. 安装并启动每 5 分钟一次的后台定时检查：
   ```bash
   # Linux (systemd --user) 或 macOS (launchd)
   quota-keeper schedule install

   # 查看定时器状态
   quota-keeper schedule status

   # 仅打印配置（包括 cron 示例），不写入系统
   quota-keeper schedule print
   ```

卸载命令：
```bash
quota-keeper schedule uninstall
# 或在仓库目录执行 ./uninstall.sh
```

## 常用命令

| 命令 | 说明 |
|---|---|
| `quota-keeper status [--provider all\|codex\|antigravity] [--pool NAME] [--json]` | 只读查询当前额度和窗口状态（`ACTIVE` / `IDLE (FULL)`）。 |
| `quota-keeper check [--dry-run] [--force] [--provider ...] [--pool ...] [--json]` | 检查并在必要时为每个闲置池触发一次极简保活任务。 |
| `quota-keeper watch [--interval SEC] [--dry-run] [--once]` | 前台循环轮询。 |
| `quota-keeper init [--force]` | 生成默认配置文件 `~/.config/quota-keeper/config.toml`。 |
| `quota-keeper doctor [--json]` | 检查环境、CLI 可用性、登录态、模型映射和定时任务状态。 |
| `quota-keeper schedule {install,uninstall,status,print}` | 管理 `systemd --user`、`launchd` 或生成 `cron` 配置。 |

全局参数：`--config <路径>`、`--state <路径>`、`-v`/`--verbose`、`--version`。

## 配置与状态文件

- 配置文件：`~/.config/quota-keeper/config.toml`（完整注释见 [config.example.toml](config.example.toml)），支持通过 `--config` 或 `QUOTA_KEEPER_CONFIG` 覆盖。
- 状态与日志：`~/.local/state/quota-keeper/` 下的 `state.json`（权限 `0600`）、`run.lock` 和 `quota-keeper.log`。
- 隐私保护：所有输出和日志都会自动脱敏 `email` 与 `accountId`。

## 常见问题

- **后台定时器找不到 `agy` 或 `codex`**：`quota-keeper` 会自动检索 `~/.local/bin`、`~/.gemini/bin`、`~/.codex/packages/standalone/current/bin`、`/usr/local/bin` 和 `/opt/homebrew/bin`。也可在 `config.toml` 中显式设置 `binary = "..."` 或配置环境变量 `QUOTA_KEEPER_AGY_BIN` / `QUOTA_KEEPER_CODEX_BIN`。
- **提示 `Antigravity CLI is not signed in`**：说明 `agy` CLI 尚未缓存登录凭据，运行一次 `agy`（或 `agy acp --login`）完成浏览器登录即可。
- **如果只想让 Gemini 或 Codex 自动启动计时，不想触发 `3p`**：可以在 `config.toml` 的 `[antigravity]` 中设置 `pools = ["gemini"]`。

## 开源协议

[MIT](LICENSE)
