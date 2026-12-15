# Release Notes

## v2.0.0

CycleSync 首个独立版本（基于 `moruoxian/SyncOnelapToXoss` Fork 并全面重构为 AI-native CLI 与 MCP Server）。

### 新特性
- **模块化包结构**：拆分为 `cyclesync/`（`platforms` / `sync` / `transform` / `cli` / `schema` / `mcp_server`）。
- **AI-Native CLI（`cyclesync`）**：
  - 统一 `--json` 结构化信封输出（日志走 `stderr`），`--non-interactive` 防阻塞模式与标准错误码。
  - 支持完整同步与分步控制：`sync`、`download`、`upload`、`reverse-sync`、`status`、`doctor`、`config`、`strava`、`fit transform`、`schema`。
- **内置零依赖 MCP Server（`cyclesync mcp` / `cyclesync-mcp`）**：基于标准库实现 stdio JSON-RPC 2.0，暴露 12 个工具，附带 `SKILL.md`。
- **极简依赖**：移除 `bs4` 与 `garmin-fit-sdk`，采用 Python 标准库实现 HTML 解析与无损 FIT 二进制原地坐标转换（GCJ-02 → WGS84 + CRC-16 重算），仅剩 `DrissionPage` 和 `requests` 两个运行依赖。
- **自动化测试**：新增 `tests/` 单元测试套件（`python3 -m unittest discover -s tests -v`）。
