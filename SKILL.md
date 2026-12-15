---
name: cyclesync
description: Sync cycling workout data between OneLap (顽鹿), XOSS (行者), Giant (捷安特), iGPSport, Garmin Connect China, and Strava via the `cyclesync` CLI or MCP server. Use when the user asks to sync rides, check sync status, validate cycling platform configs, convert FIT GCJ-02 coordinates to WGS84, or run iGPSport -> OneLap reverse sync.
---

# CycleSync AI Agent Guide

`cyclesync` is an AI-friendly CLI and stdio MCP server for syncing cycling workout files across OneLap, XOSS, Giant, iGPSport, Garmin Connect China, and Strava.

## Agent Invocation Rules

1. **Always pass `--json` and `--non-interactive`** when invoking via shell:
   - `stdout` emits a single JSON envelope: `{"ok": true|false, "command": "...", "data": ..., "error": {"code": "...", "message": "...", "details": ...}, "meta": {...}}`.
   - All human logs go strictly to `stderr`.
   - In `--non-interactive` mode (auto-enabled by `--json`), commands never hang waiting for `stdin` or manual browser viewing.
2. **Inspect before mutating**:
   - Start with `cyclesync doctor --json` or `cyclesync status --json` to check config & environment readiness.
   - Use `--dry-run` on `sync`, `download`, `upload`, or `reverse-sync` when the user wants to preview what will be synced.
3. **Self-discovery**:
   - Run `cyclesync schema` (or `cyclesync --schema`) to inspect all commands, flags, and error codes as JSON.
4. **Never leak secrets**:
   - `cyclesync config show --json` automatically masks passwords, `client_secret`, and OAuth tokens. Do not pass `--raw` on secret keys unless explicitly needed.

## Common CLI Commands

```bash
# 1. Health check & local status
cyclesync doctor --json
cyclesync status --json
cyclesync status --live --json

# 2. Config management (masked by default)
cyclesync config init --json
cyclesync config validate --json
cyclesync config show --json
cyclesync config set strava gcj02_to_wgs84 true --json

# 3. Preview & run forward sync (OneLap -> targets)
cyclesync sync --dry-run --json
cyclesync sync --targets strava --since 2026-07-01 --json
cyclesync sync --targets xoss,strava --headless --no-reverse --json

# 4. Split download / upload
cyclesync download --since 2026-07-01 --limit 5 --json
cyclesync upload --targets strava ./downloads/ride.fit --json

# 5. Reverse incremental sync (iGPSport -> OneLap)
cyclesync reverse-sync --dry-run --json
cyclesync reverse-sync --json

# 6. Strava OAuth & utilities
cyclesync strava test --json
cyclesync strava latest --json
cyclesync strava auth --json                  # returns AUTH_REQUIRED + auth_url
cyclesync strava auth --code <CODE> --json    # exchanges code for tokens
cyclesync strava upload-test ./ride.fit --json

# 7. FIT coordinate conversion (GCJ-02 -> WGS84)
cyclesync fit transform ./ride.fit --output ./ride_wgs84.fit --json
```

## Error Codes & Recovery

| Code | Exit | Meaning & Recommended Agent Action |
|------|------|------------------------------------|
| `CONFIG_NOT_FOUND` | 2 | `settings.ini` missing. Run `cyclesync config init` or pass `--config <path>`. |
| `CONFIG_INVALID` | 2 | Missing/placeholder credentials. Run `cyclesync config validate --json` and guide user to fill fields. |
| `DEPENDENCY_MISSING` | 3 | Python package missing. Run `pip install -e .` or `pip install -r requirements.txt`. |
| `BROWSER_INIT_FAILED` | 4 | Chrome/Chromium failed to start. Check `cyclesync doctor --json`. |
| `CAPTCHA_REQUIRED` | 11 | Platform login needs manual CAPTCHA/2FA. Inform user to run with `--no-headless` (or via Docker noVNC). |
| `AUTH_REQUIRED` | 13 | Strava OAuth needed. Present `error.details.auth_url` to user, then run `cyclesync strava auth --code <CODE>`. |
| `AUTH_EXPIRED` | 12 | Strava token expired/revoked. Re-run Strava OAuth flow. |
| `NO_BENCHMARK` | 20 | Could not find latest activity on any target. Ask user whether to pass `--since YYYY-MM-DD` or `--full`. |

## MCP Server Configuration

`cyclesync` ships with a zero-dependency stdio MCP server (`cyclesync mcp` or `cyclesync-mcp`).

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

Exposed MCP tools:
`cyclesync_status`, `cyclesync_doctor`, `cyclesync_config_show`, `cyclesync_config_validate`, `cyclesync_config_set`, `cyclesync_sync`, `cyclesync_download`, `cyclesync_upload`, `cyclesync_reverse_sync`, `cyclesync_strava_test`, `cyclesync_strava_latest`, `cyclesync_fit_transform`.
