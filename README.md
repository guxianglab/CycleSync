# CycleSync

> 面向 **AI Agent** 与 **开发者/骑行爱好者** 的多平台骑行数据同步工具——提供结构化 CLI（`cyclesync`）与零依赖 stdio MCP Server（`cyclesync mcp`）。

本项目基于 [moruoxian/SyncOnelapToXoss](https://github.com/moruoxian/SyncOnelapToXoss) Fork 并进行了彻底的模块化重构与 AI-native 改造。

---

## 核心特性

- **多平台增量同步**
  - **正向同步**：从 **OneLap（顽鹿）** 拉取运动记录，按基准时间增量同步至 **行者（XOSS）**、**捷安特骑行（Giant）**、**iGPSport**、**Garmin Connect（中国区 `cn` / 国际区 `global`）**、**Strava**。
  - **反向同步**：支持 **iGPSport → OneLap** 增量补录。
  - **分步控制**：支持单独执行下载（`download`）、上传本地文件（`upload`）、指定目标平台（`--targets`）、自定义基准时间（`--since`）及预览模式（`--dry-run`）。
- **AI-Native CLI（`cyclesync`）**
  - **结构化 JSON 输出**：`--json` 在 `stdout` 输出统一信封 `{ok, command, data, error, meta}`，所有运行日志严格走 `stderr`。
  - **非交互安全模式**：`--non-interactive`（使用 `--json` 时自动启用）绝不阻塞等待终端输入或人工观察；遇到验证码或 OAuth 授权时立即返回明确错误码（如 `CAPTCHA_REQUIRED`、`AUTH_REQUIRED` + `auth_url`）。
  - **自描述与 Skill**：支持 `cyclesync schema` 导出完整机器可读命令定义，并附带 [SKILL.md](./SKILL.md) 供 Claude Code / Codex / Cursor / Antigravity 等 Agent 直接发现调用。
- **内置零依赖 MCP Server（`cyclesync mcp`）**
  - 基于 Python 标准库实现 stdio JSON-RPC 2.0 MCP 协议，无需额外安装 MCP SDK，开箱即用，暴露 12 个工具。
- **极简依赖与纯标准库核心**
  - 仅依赖 `DrissionPage` 和 `requests` 两个第三方库（均采用延迟导入）。
  - HTML 解析采用标准库 `html.parser`（无 `bs4`）；FIT 坐标系 **GCJ-02 → WGS84** 转换采用纯标准库二进制原地改写并自动重算 CRC-16（无 `garmin-fit-sdk`，无损保留所有未知字段与 Developer Fields）。
  - `status`、`doctor`、`config`、`fit`、`schema`、`mcp` 等命令在裸 Python 3.8+ 环境下即可零依赖运行。

---

## 快速开始

### 1. 安装

环境要求：Python 3.8+；如需同步浏览器自动化平台，还需本机已安装 Chrome / Chromium。

```bash
git clone https://github.com/guxianglab/CycleSync.git
cd CycleSync
pip install -e .
```

安装完成后即可直接使用 `cyclesync` 和 `cyclesync-mcp` 命令（也可通过 `python3 -m cyclesync` 调用）。

### 2. 初始化并校验配置

```bash
# 从模板生成 settings.ini
cyclesync config init

# 编辑 settings.ini 填入各平台账号后，校验配置与运行环境
cyclesync config validate --json
cyclesync doctor --json
```

### 3. 预览并执行同步

```bash
# 预览将要同步的活动（不下载、不上传）
cyclesync sync --dry-run --json

# 仅同步到 Strava，并指定起始时间
cyclesync sync --targets strava --since 2026-07-01 --json

# 执行完整同步（按 settings.ini 中启用的平台）
cyclesync sync
```

---

## CLI 命令速查

全局选项（放在子命令前后均可）：`-c/--config <PATH>`、`--json`（或环境变量 `CYCLESYNC_OUTPUT=json`）、`--non-interactive`（非 TTY 管道下自动启用）、`--headless` / `--no-headless`、`-v/--verbose`、`-q/--quiet`、`--log-level <LEVEL>`、`--schema`、`-V/--version`。

| 命令 | 说明 | 示例 |
| :--- | :--- | :--- |
| `cyclesync sync` | 执行正向同步（及可选反向同步） | `cyclesync sync --targets xoss,strava --dry-run --json` |
| `cyclesync download` | 仅从 OneLap 下载 FIT 文件 | `cyclesync download --since 2026-07-01 --limit 5 --json` |
| `cyclesync upload` | 上传本地 FIT/GPX/TCX 文件或目录 | `cyclesync upload --targets strava ./downloads/ride.fit --json` |
| `cyclesync reverse-sync` | 执行 iGPSport → OneLap 反向增量同步 | `cyclesync reverse-sync --dry-run --json` |
| `cyclesync status` | 查看本地同步状态与配置摘要（`--live` 查远端 API） | `cyclesync status --live --json` |
| `cyclesync doctor` | 诊断 Python、依赖、浏览器、配置和目录权限 | `cyclesync doctor --json` |
| `cyclesync config` | 管理配置：`show` / `get` / `set` / `validate` / `init` | `cyclesync config show --json`（自动脱敏密码与 token） |
| `cyclesync strava` | Strava 工具：`auth` / `test` / `latest` / `upload-test` | `cyclesync strava auth --code <CODE> --json` |
| `cyclesync fit transform` | 将本地 FIT 文件坐标从 GCJ-02 转为 WGS84 | `cyclesync fit transform ./ride.fit --output ./ride_wgs84.fit --json` |
| `cyclesync schema` | 导出所有子命令、参数和错误码的 JSON Schema | `cyclesync schema` |
| `cyclesync mcp` | 启动 stdio JSON-RPC 2.0 MCP Server | `cyclesync mcp` |
| `cyclesync gui` | 启动极简黑白本地 Web GUI（Windows 自动用 Edge/Chrome 独立窗口打开） | `cyclesync gui` |

---

## AI Agent 与 MCP 集成

### 作为 MCP Server 接入

在 Claude Desktop、Claude Code、Cursor 等支持 MCP 的客户端配置中加入：

```json
{
  "mcpServers": {
    "cyclesync": {
      "command": "cyclesync",
      "args": ["mcp"]
    }
  }
}
```

暴露的工具包括：`cyclesync_status`、`cyclesync_doctor`、`cyclesync_config_show`、`cyclesync_config_validate`、`cyclesync_config_set`、`cyclesync_sync`、`cyclesync_download`、`cyclesync_upload`、`cyclesync_reverse_sync`、`cyclesync_strava_test`、`cyclesync_strava_latest`、`cyclesync_fit_transform`。

### 作为 CLI Skill 被 Agent 调用

仓库根目录自带 [SKILL.md](./SKILL.md)，约定了标准调用方式与结构化错误恢复策略。常见错误码：

| 错误码 | 退出码 | 含义 |
| :--- | :---: | :--- |
| `CONFIG_NOT_FOUND` / `CONFIG_INVALID` | 2 | 缺少 `settings.ini` 或启用了平台但未填有效凭据 |
| `DEPENDENCY_MISSING` | 3 | 缺少 `DrissionPage` 或 `requests` |
| `BROWSER_INIT_FAILED` | 4 | Chrome / Chromium 启动失败 |
| `AUTH_FAILED` | 10 | 平台登录失败 |
| `CAPTCHA_REQUIRED` | 11 | 登录触发验证码/二次验证，需切换可视化模式（`--no-headless`）手动处理 |
| `AUTH_EXPIRED` / `AUTH_REQUIRED` | 12 / 13 | Strava OAuth token 失效或尚未授权（返回 `auth_url`） |
| `NO_BENCHMARK` | 20 | 未能从任何下游平台获取到基准时间，需显式传入 `--since` 或 `--full` |

---

## 配置说明

配置文件查找遵循标准 **XDG Base Directory** 优先级（配置模板见 [settings.ini.example](./settings.ini.example)）：

1. 显式参数 `-c` / `--config <PATH>`
2. 环境变量 `CYCLESYNC_CONFIG`
3. 当前目录下已存在的 `./settings.ini`
4. 系统标准配置目录：Linux/macOS 为 `~/.config/cyclesync/settings.ini`（尊重 `$XDG_CONFIG_HOME`），Windows 为 `%APPDATA%\cyclesync\settings.ini`

采用默认 XDG 目录时，状态文件自动存放于 `~/.local/state/cyclesync/`，下载目录默认存放于 `~/.local/share/cyclesync/downloads/`，全局安装后可在任意目录直接调用而不污染安装目录。

### 增量同步基准优先级

未指定 `--since` 或 `--full` 时，正向同步按固定优先级链查找下游最新活动时间，触及基准后即停止翻页：

1. **XOSS（行者）**
2. **iGPSport**
3. **Giant（捷安特）**
4. **Garmin Connect（中国区 `cn` / 国际区 `global`）**（在 `[garmin]` 配置 `region = global` 时默认自动将 FIT 坐标从 GCJ-02 转为 WGS84）
5. **Strava**

### Strava OAuth 2.0 授权

1. 在 Strava Developers 创建应用，回调地址填 `http://127.0.0.1:8765/callback`（端口可在 `[strava] redirect_port` 修改）。
2. 写入 `client_id` 与 `client_secret`：
   ```bash
   cyclesync config set strava client_id <YOUR_CLIENT_ID>
   cyclesync config set strava client_secret <YOUR_CLIENT_SECRET>
   ```
3. 执行授权：
   - 交互模式：`cyclesync strava auth`（自动打开浏览器并监听本地回调）
   - 非交互 / AI 模式：`cyclesync strava auth --json` 获取 `auth_url`，用户在浏览器授权后将回调 `code` 传入 `cyclesync strava auth --code <CODE> --json`。
4. 授权成功后 token 会自动写入 `settings.ini` 并在后续运行时自动刷新；上传 FIT 前默认自动执行 GCJ-02 → WGS84 坐标转换（可通过 `[strava] gcj02_to_wgs84 = false` 关闭）。

> **安全提示**：`settings.ini`、`onelap_download_state.json`、`strava_upload_state.json` 均已加入 `.gitignore`，切勿将真实密码或 OAuth token 提交到公开仓库。

---

## 项目结构与开发

```text
CycleSync/
├── cyclesync/
│   ├── cli.py                 # CLI 入口（argparse）
│   ├── mcp_server.py          # 零依赖 stdio JSON-RPC 2.0 MCP Server
│   ├── schema.py              # 机器可读 CLI Schema
│   ├── config.py              # INI 配置加载、脱敏与校验
│   ├── errors.py / output.py  # 结构化错误码与 JSON 信封输出
│   ├── state.py / browser.py  # 状态持久化与 DrissionPage 浏览器管理
│   ├── transform/fit_coord.py # 纯标准库 FIT 原地坐标转换 + CRC-16
│   ├── platforms/             # onelap / xoss / giant / igpsport / garmin / strava
│   └── sync/                  # forward / reverse / diagnostics
├── tests/                     # unittest 单元测试
├── settings.ini.example       # 配置模板
├── SKILL.md                   # AI Agent Skill 文档
└── pyproject.toml             # 包配置与控制台脚本定义
```

运行单元测试：

```bash
python3 -m unittest discover -s tests -v
```

打包单文件可执行程序（GitHub Actions 也会在 push / tag 时自动构建 Windows 与 Linux 产物）：

```bash
pyinstaller -F cyclesync/__main__.py --name cyclesync --collect-submodules cyclesync --noconfirm
```

---

## 来源与致谢

本项目 Fork 自 [@moruoxian](https://github.com/moruoxian) 的开源项目 **[SyncOnelapToXoss](https://github.com/moruoxian/SyncOnelapToXoss)**，由衷感谢原作者在多平台同步链路、OneLap 签名接口逆向以及 Garmin/Strava 适配上的扎实积累。

在原项目的基础上，**CycleSync** 重点进行了以下演进：
- 将单体脚本重构为职责清晰的 `cyclesync/` 模块化 Python 包；
- 设计面向 AI Agent 的 `cyclesync` CLI（`--json`、`--non-interactive`、结构化错误码、`--dry-run`、分步控制、配置脱敏管理与 `schema` 自描述）；
- 新增零依赖 stdio MCP Server（`cyclesync mcp`）与 [SKILL.md](./SKILL.md)；
- 移除 `bs4` 与 `garmin-fit-sdk` 依赖，改用 Python 标准库实现 HTML 解析与无损 FIT 二进制原地坐标转换，并补充自动化单元测试。
