# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) and other AI coding agents when working with this repository.

## Project overview

**CycleSync** is an AI-callable Python CLI, stdio MCP server, and multi-platform cycling workout sync toolkit. It downloads cycling workouts from OneLap (顽鹿) and syncs them to XOSS (行者), Giant (捷安特骑行), iGPSport, Garmin Connect China, and Strava, and also supports reverse incremental sync from iGPSport back to OneLap.

## Commands

```bash
# Install package & runtime dependencies
pip install -e .

# Run automated unit tests (stdlib unittest, no extra test deps required)
python3 -m unittest discover -s tests -v

# AI-callable CLI (always prefer --json --non-interactive for agent invocations)
cyclesync doctor --json
cyclesync status --json
cyclesync schema
cyclesync config validate --json
cyclesync sync --dry-run --json
cyclesync sync --targets strava --since 2026-07-01 --json
cyclesync download --since 2026-07-01 --json
cyclesync upload --targets strava ./downloads/ride.fit --json
cyclesync reverse-sync --dry-run --json
cyclesync strava test --json
cyclesync fit transform ./ride.fit --output ./ride_wgs84.fit --json

# Start stdio JSON-RPC 2.0 MCP server
cyclesync mcp

# Backward-compatible legacy invocations
python3 SyncOnelapToXoss.py
python3 SyncOnelapToXoss.py --strava-auth
python3 SyncOnelapToXoss.py --strava-test
python3 SyncOnelapToXoss.py --strava-upload-test /path/to/file.fit

# Build Windows/Linux single-file executable
pyinstaller -F SyncOnelapToXoss.py --name SyncOnelapToXoss --collect-submodules cyclesync --noconfirm
```

## Architecture

### Package layout (`cyclesync/`)

- `cyclesync/cli.py` & `cyclesync/__main__.py` — `cyclesync` CLI entrypoint (`argparse`, stdlib-only). Supports global flags (`--json`, `--non-interactive`, `--config`, `--headless`/`--no-headless`, `--log-level`) before or after subcommands.
- `cyclesync/schema.py` — Machine-readable CLI & error-code schema (`cyclesync schema` / `cyclesync --schema`).
- `cyclesync/mcp_server.py` — Zero-dependency stdio JSON-RPC 2.0 MCP server (`cyclesync mcp` / `cyclesync-mcp`) exposing 12 tools.
- `cyclesync/errors.py` & `cyclesync/output.py` — Structured [`ErrorCode`](cyclesync/errors.py) enum, exit-code map, JSON response envelope (`{ok, command, data, error, meta}`), and stderr-only logging.
- `cyclesync/config.py` — Typed `AppConfig`, INI load/save/init/validate, and automatic secret masking.
- `cyclesync/state.py` — Persistence for `onelap_download_state.json` and `strava_upload_state.json`.
- `cyclesync/browser.py` — DrissionPage `ChromiumPage` lifecycle context manager with lazy import.
- `cyclesync/transform/fit_coord.py` — Pure-stdlib in-place FIT binary coordinate patcher (GCJ-02 → WGS84) with FIT CRC-16 recalculation (no `garmin-fit-sdk` required).
- `cyclesync/platforms/` — Per-platform adapters:
  - `common.py` — Retry session, batching, datetime extraction, and stdlib `html.parser` text extraction (no `bs4` required).
  - `onelap.py` — Single source of truth for OneLap MD5 API signing, browser login, paginated listing, `.part`-protected FIT download, and `OneLapClient` direct upload.
  - `xoss.py` — XOSS browser login, stdlib `HTMLParser` latest-activity parser, and batched upload.
  - `giant.py` — Giant browser login, latest-activity parsing, and upload.
  - `igpsport.py` — iGPSport browser login/upload + `IGPSportClient` pure REST API client.
  - `garmin.py` — Garmin Connect China SSO login, `usageIndicators` interception, and chronological upload.
  - `strava.py` — Strava OAuth 2.0, token auto-refresh, duplicate handling, and pre-upload GCJ-02 → WGS84 conversion.
- `cyclesync/sync/` — Pipeline orchestrators:
  - `forward.py` — `run_forward_sync`, `run_download`, `run_upload` (benchmark priority chain: XOSS → iGPSport → Giant → Garmin → Strava).
  - `reverse.py` — `IncrementalSync` and `run_reverse_sync` (iGPSport → OneLap).
  - `diagnostics.py` — `collect_status` and `run_doctor`.

### Backward-compatible root wrappers

- `SyncOnelapToXoss.py` — Thin wrapper over `cyclesync.cli.run_cli` preserving default full sync and legacy `--strava-*` flags.
- `incremental_sync_v2.py` — Thin wrapper re-exporting `IncrementalSync`, `IGPSportClient`, `OneLapClient`, and signing helpers.
- `fit_coord_transform.py` — Thin wrapper re-exporting from `cyclesync.transform.fit_coord`.

### AI Agent integration

See [SKILL.md](SKILL.md) for the full agent invocation contract, error recovery table, and MCP client configuration.

### Dependencies

Only **2** runtime third-party dependencies (both lazy-imported so `status`, `doctor`, `config`, `fit`, `schema`, and `mcp` run on bare Python 3.8+):

- **DrissionPage** (`>=4.0.0`) — Chromium browser automation for browser-based platforms.
- **requests** (`>=2.25.0`) — HTTP client with retry adapter for OneLap and Strava APIs.

### Packaging, Docker, and gitignore

- `pyproject.toml` defines `cyclesync` and `cyclesync-mcp` console scripts.
- `.github/workflows/build-release.yml` builds Windows/Linux single-file executables via PyInstaller (`--collect-submodules cyclesync`) and publishes GitHub Releases on `v*` tags.
- `Dockerfile` + `docker-compose.yml` + `entrypoint.sh` provide a `selenium/standalone-chromium` + noVNC container with `cyclesync` preinstalled.
- Sensitive/runtime files (`settings.ini`, `settings.local.ini`, `onelap_download_state.json`, `strava_upload_state.json`, `downloads/`, `incremental_sync/`) are gitignored; formal tests live in `tests/test_*.py`.
