"""Machine-readable CLI and tool schema for AI agent discovery."""

from typing import Any, Dict

from cyclesync import __version__
from cyclesync.errors import EXIT_CODE_MAP, ErrorCode
from cyclesync.platforms import SUPPORTED_TARGETS


def get_cli_schema() -> Dict[str, Any]:
    """Return a JSON-serializable schema describing all CycleSync commands, flags, and error codes."""
    return {
        "name": "cyclesync",
        "version": __version__,
        "description": "AI-callable CLI and MCP server for syncing cycling workouts between OneLap, XOSS, Giant, iGPSport, Garmin Connect (CN/Global), and Strava.",
        "conventions": {
            "json_output_flag": "--json",
            "json_output_env": "CYCLESYNC_OUTPUT=json",
            "non_interactive_flag": "--non-interactive",
            "non_interactive_auto": "Enabled automatically when --json is set, CYCLESYNC_NON_INTERACTIVE=1, or stdin is not a TTY.",
            "config_resolution": "1. -c/--config  2. CYCLESYNC_CONFIG  3. ./settings.ini (if exists)  4. XDG config (~/.config/cyclesync/settings.ini)",
            "stdout_contract": "When --json is enabled, stdout emits a single JSON object {ok, command, data, error, meta}. All logs go to stderr.",
            "supported_targets": list(SUPPORTED_TARGETS),
        },
        "global_options": {
            "-c, --config": {"type": "string", "description": "Path to settings.ini (or set CYCLESYNC_CONFIG)"},
            "--json": {"type": "boolean", "description": "Emit structured JSON envelope to stdout (or set CYCLESYNC_OUTPUT=json)"},
            "--non-interactive": {"type": "boolean", "description": "Never block on stdin/manual browser waits; fail fast with structured error codes"},
            "--headless": {"type": "boolean", "description": "Force headless Chromium browser"},
            "--no-headless": {"type": "boolean", "description": "Force visible Chromium browser"},
            "-v, --verbose": {"type": "boolean", "description": "Enable DEBUG logging to stderr"},
            "-q, --quiet": {"type": "boolean", "description": "Suppress non-error logs on stderr"},
            "--log-level": {"type": "string", "enum": ["DEBUG", "INFO", "WARNING", "ERROR"]},
            "-V, --version": {"type": "boolean", "description": "Show version and exit"},
            "--schema": {"type": "boolean", "description": "Print this machine-readable schema and exit"},
        },
        "commands": {
            "sync": {
                "description": "Run forward sync pipeline (OneLap or Garmin -> target platforms) and optional reverse sync.",
                "options": {
                    "--source": {"type": "string", "enum": ["onelap", "garmin"], "description": "Source platform (default: onelap)"},
                    "--targets": {"type": "string", "description": "Comma-separated targets (xoss,igpsport,giant,garmin,strava,onelap)"},
                    "--since": {"type": "string", "description": "Override benchmark timestamp (YYYY-MM-DD or YYYY-MM-DD HH:MM:SS)"},
                    "--full": {"type": "boolean", "description": "Ignore benchmark and sync all source activities"},
                    "--dry-run": {"type": "boolean", "description": "Discover benchmark & list matched activities without downloading/uploading"},
                    "--with-reverse": {"type": "boolean", "description": "Force enable iGPSport -> OneLap reverse sync"},
                    "--no-reverse": {"type": "boolean", "description": "Skip iGPSport -> OneLap reverse sync"},
                    "--skip-verify": {"type": "boolean", "description": "Skip post-upload verification"},
                },
            },
            "download": {
                "description": "Download FIT files from OneLap or Garmin without uploading.",
                "options": {
                    "--source": {"type": "string", "enum": ["onelap", "garmin"], "description": "Source platform (default: onelap)"},
                    "--since": {"type": "string", "description": "Only download activities newer than this timestamp"},
                    "--full": {"type": "boolean", "description": "Download all activities ignoring local state"},
                    "--output-dir": {"type": "string", "description": "Override download directory"},
                    "--limit": {"type": "integer", "description": "Maximum number of activities to download"},
                    "--dry-run": {"type": "boolean", "description": "List matched activities without downloading"},
                },
            },
            "upload": {
                "description": "Upload local FIT/GPX/TCX files (or directory) to specified target platforms.",
                "options": {
                    "--targets": {"type": "string", "required": True, "description": "Comma-separated targets"},
                    "files": {"type": "array", "items": {"type": "string"}, "required": True, "description": "File or directory paths"},
                    "--dry-run": {"type": "boolean", "description": "Validate files and return upload plan without uploading"},
                },
            },
            "reverse-sync": {
                "description": "Run iGPSport -> OneLap reverse incremental sync.",
                "options": {
                    "--dry-run": {"type": "boolean", "description": "Preview incremental activities without downloading/uploading"},
                    "--full": {"type": "boolean", "description": "Ignore OneLap latest timestamp and sync all iGPSport activities"},
                    "--download-dir": {"type": "string", "description": "Override reverse sync download directory"},
                },
            },
            "status": {
                "description": "Inspect local sync state, enabled platforms, and optional live remote activity timestamps.",
                "options": {
                    "--live": {"type": "boolean", "description": "Also query Garmin (if OAuth token saved), Strava, and iGPSport REST APIs for latest remote activity"},
                },
            },
            "doctor": {
                "description": "Check Python environment, dependencies, Chromium browser detection, config validity, and storage writability.",
                "options": {},
            },
            "config": {
                "description": "Inspect, validate, initialize, or update settings.ini.",
                "subcommands": {
                    "show": {"description": "Display configuration with secrets masked"},
                    "get": {"args": ["section", "key"], "options": {"--raw": {"type": "boolean"}}},
                    "set": {"args": ["section", "key", "value"]},
                    "validate": {"description": "Validate settings.ini for missing/placeholder credentials"},
                    "init": {"options": {"--force": {"type": "boolean"}}},
                },
            },
            "garmin": {
                "description": "Garmin Connect OAuth1/OAuth2 token auth and browserless API utilities (cn/global).",
                "subcommands": {
                    "auth": {
                        "options": {
                            "--ticket": {"type": "string", "description": "SSO ticket (ST-...) or redirect URL"},
                            "--region": {"type": "string", "enum": ["cn", "global"], "description": "Override [garmin] region"},
                        },
                        "description": "One-time real-browser auth to persist OAuth tokens",
                    },
                    "test": {
                        "options": {"--region": {"type": "string", "enum": ["cn", "global"]}},
                        "description": "Verify and auto-refresh saved Garmin OAuth tokens",
                    },
                    "latest": {
                        "options": {"--region": {"type": "string", "enum": ["cn", "global"]}},
                        "description": "Fetch latest Garmin activity via HTTP API without a browser",
                    },
                },
            },
            "strava": {
                "description": "Strava OAuth and utility commands.",
                "subcommands": {
                    "auth": {"options": {"--code": {"type": "string", "description": "Authorization code or callback URL"}}},
                    "test": {"description": "Verify/refresh Strava OAuth token"},
                    "latest": {"description": "Fetch latest Strava activity timestamp"},
                    "upload-test": {"args": ["file"], "description": "Upload a single FIT/GPX/TCX file to Strava"},
                },
            },
            "fit": {
                "description": "FIT file utilities.",
                "subcommands": {
                    "transform": {
                        "args": ["input"],
                        "options": {"--output": {"type": "string", "description": "Output FIT file path"}},
                        "description": "Convert FIT GPS coordinates from GCJ-02 to WGS84",
                    }
                },
            },
            "schema": {"description": "Print this machine-readable CLI schema as JSON."},
            "mcp": {"description": "Start stdio JSON-RPC 2.0 MCP server for AI clients."},
            "gui": {
                "description": "Launch minimalist monochrome local Web GUI (standalone Edge/Chrome app window on Windows).",
                "options": {
                    "--port": {"type": "integer", "description": "Bind port on 127.0.0.1 (0 = auto free port)"},
                    "--no-browser": {"type": "boolean", "description": "Do not auto-open browser window"},
                },
            },
        },
        "error_codes": {code.value: EXIT_CODE_MAP.get(code, 1) for code in ErrorCode},
    }
