"""Zero-dependency stdio JSON-RPC 2.0 MCP Server for CycleSync.

Supports standard MCP methods:
- initialize
- notifications/initialized
- ping
- tools/list
- tools/call
"""

import configparser
import json
import logging
import os
import sys
from typing import Any, Dict, List, Optional

from cyclesync import __version__
from cyclesync.config import (
    load_config,
    mask_value,
    resolve_config_path,
    update_ini_values,
    validate_config,
)
from cyclesync.errors import CycleSyncError, ErrorCode
from cyclesync.output import configure_logging
from cyclesync.platforms.strava import (
    get_latest_activity_strava,
    refresh_strava_token_if_needed,
)
from cyclesync.sync.diagnostics import collect_status, run_doctor
from cyclesync.sync.forward import run_download, run_forward_sync, run_upload
from cyclesync.sync.reverse import run_reverse_sync
from cyclesync.transform.fit_coord import convert_fit_gcj02_to_wgs84

logger = logging.getLogger("cyclesync.mcp")

SUPPORTED_PROTOCOL_VERSION = "2024-11-05"


def get_mcp_tools() -> List[Dict[str, Any]]:
    """Return MCP tool definitions with JSON Schema inputSchema."""
    return [
        {
            "name": "cyclesync_status",
            "description": "Inspect CycleSync local configuration, enabled platforms, download/upload state, and optionally live Strava/iGPSport latest activity.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "config_path": {"type": "string", "description": "Optional path to settings.ini"},
                    "live": {"type": "boolean", "description": "Query Strava and iGPSport REST APIs for latest remote activity", "default": False},
                },
            },
        },
        {
            "name": "cyclesync_doctor",
            "description": "Run CycleSync environment and dependency health checks (Python, packages, Chromium, settings.ini, storage writability).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "config_path": {"type": "string", "description": "Optional path to settings.ini"},
                },
            },
        },
        {
            "name": "cyclesync_config_show",
            "description": "Show CycleSync settings.ini configuration with sensitive credentials masked.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "config_path": {"type": "string", "description": "Optional path to settings.ini"},
                },
            },
        },
        {
            "name": "cyclesync_config_validate",
            "description": "Validate settings.ini for missing or placeholder credentials and invalid values.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "config_path": {"type": "string", "description": "Optional path to settings.ini"},
                },
            },
        },
        {
            "name": "cyclesync_config_set",
            "description": "Update a single key in a section of settings.ini.",
            "inputSchema": {
                "type": "object",
                "required": ["section", "key", "value"],
                "properties": {
                    "config_path": {"type": "string", "description": "Optional path to settings.ini"},
                    "section": {"type": "string", "description": "INI section name (e.g. app, strava, sync)"},
                    "key": {"type": "string", "description": "Option key name"},
                    "value": {"type": "string", "description": "New value"},
                },
            },
        },
        {
            "name": "cyclesync_sync",
            "description": "Run OneLap -> multi-platform forward sync pipeline (and optional iGPSport -> OneLap reverse sync). Always runs non-interactively.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "config_path": {"type": "string"},
                    "targets": {"type": "array", "items": {"type": "string"}, "description": "Target platforms: xoss, igpsport, giant, garmin, strava"},
                    "since": {"type": "string", "description": "Override benchmark timestamp (YYYY-MM-DD or YYYY-MM-DD HH:MM:SS)"},
                    "full": {"type": "boolean", "default": False},
                    "dry_run": {"type": "boolean", "default": False},
                    "include_reverse": {"type": "boolean"},
                    "headless": {"type": "boolean", "default": True},
                },
            },
        },
        {
            "name": "cyclesync_download",
            "description": "Download FIT files from OneLap without uploading to downstream platforms.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "config_path": {"type": "string"},
                    "since": {"type": "string"},
                    "full": {"type": "boolean", "default": False},
                    "output_dir": {"type": "string"},
                    "limit": {"type": "integer"},
                    "dry_run": {"type": "boolean", "default": False},
                    "headless": {"type": "boolean", "default": True},
                },
            },
        },
        {
            "name": "cyclesync_upload",
            "description": "Upload local FIT/GPX/TCX files (or a directory) to one or more target platforms.",
            "inputSchema": {
                "type": "object",
                "required": ["targets", "files"],
                "properties": {
                    "config_path": {"type": "string"},
                    "targets": {"type": "array", "items": {"type": "string"}},
                    "files": {"type": "array", "items": {"type": "string"}},
                    "dry_run": {"type": "boolean", "default": False},
                    "headless": {"type": "boolean", "default": True},
                },
            },
        },
        {
            "name": "cyclesync_reverse_sync",
            "description": "Run iGPSport -> OneLap reverse incremental sync.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "config_path": {"type": "string"},
                    "dry_run": {"type": "boolean", "default": False},
                    "full": {"type": "boolean", "default": False},
                    "download_dir": {"type": "string"},
                    "headless": {"type": "boolean", "default": True},
                },
            },
        },
        {
            "name": "cyclesync_strava_test",
            "description": "Verify and refresh Strava OAuth token if needed.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "config_path": {"type": "string"},
                },
            },
        },
        {
            "name": "cyclesync_strava_latest",
            "description": "Fetch the latest activity timestamp from Strava.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "config_path": {"type": "string"},
                },
            },
        },
        {
            "name": "cyclesync_fit_transform",
            "description": "Convert a local FIT file's GPS coordinates from GCJ-02 to WGS84.",
            "inputSchema": {
                "type": "object",
                "required": ["input_path"],
                "properties": {
                    "input_path": {"type": "string", "description": "Input .fit file path"},
                    "output_path": {"type": "string", "description": "Optional output .fit file path"},
                },
            },
        },
    ]


def dispatch_mcp_tool(name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Execute a CycleSync MCP tool and return a JSON-serializable result dict."""
    args = arguments or {}
    config_path = args.get("config_path")

    if name == "cyclesync_status":
        cfg = load_config(config_path)
        return collect_status(cfg, live=bool(args.get("live", False)))

    if name == "cyclesync_doctor":
        cfg = load_config(config_path)
        return run_doctor(cfg)

    if name == "cyclesync_config_show":
        cfg = load_config(config_path)
        return {"config_path": cfg.config_path, "config_exists": cfg.config_exists, "config": cfg.to_masked_dict()}

    if name == "cyclesync_config_validate":
        cfg = load_config(config_path)
        return validate_config(cfg)

    if name == "cyclesync_config_set":
        resolved = resolve_config_path(config_path)
        section = str(args["section"]).strip()
        key = str(args["key"]).strip()
        value = str(args["value"])
        update_ini_values(resolved, section, {key: value})
        return {"config_path": resolved, "section": section, "key": key, "value": mask_value(key, value), "updated": True}

    if name == "cyclesync_sync":
        cfg = load_config(config_path, required=True)
        return run_forward_sync(
            cfg,
            targets=args.get("targets"),
            since=args.get("since"),
            full=bool(args.get("full", False)),
            dry_run=bool(args.get("dry_run", False)),
            include_reverse=args.get("include_reverse"),
            skip_verify=True,
            non_interactive=True,
            headless=args.get("headless", True),
        )

    if name == "cyclesync_download":
        cfg = load_config(config_path, required=True)
        return run_download(
            cfg,
            since=args.get("since"),
            full=bool(args.get("full", False)),
            output_dir=args.get("output_dir"),
            limit=args.get("limit"),
            dry_run=bool(args.get("dry_run", False)),
            non_interactive=True,
            headless=args.get("headless", True),
        )

    if name == "cyclesync_upload":
        cfg = load_config(config_path, required=True)
        return run_upload(
            cfg,
            targets=args["targets"],
            files=args["files"],
            dry_run=bool(args.get("dry_run", False)),
            non_interactive=True,
            headless=args.get("headless", True),
        )

    if name == "cyclesync_reverse_sync":
        cfg = load_config(config_path, required=True)
        return run_reverse_sync(
            cfg,
            dry_run=bool(args.get("dry_run", False)),
            full=bool(args.get("full", False)),
            download_dir=args.get("download_dir"),
            non_interactive=True,
            headless=args.get("headless", True),
        )

    if name == "cyclesync_strava_test":
        cfg = load_config(config_path, required=True)
        token = refresh_strava_token_if_needed(cfg.config_path, require_enabled=False)
        parser = configparser.ConfigParser()
        parser.read(cfg.config_path, encoding="utf-8-sig")
        return {
            "ok": bool(token),
            "athlete_id": parser.get("strava", "athlete_id", fallback="").strip(),
            "athlete_name": parser.get("strava", "athlete_name", fallback="").strip(),
            "expires_at": parser.getint("strava", "expires_at", fallback=0),
        }

    if name == "cyclesync_strava_latest":
        cfg = load_config(config_path, required=True)
        latest = get_latest_activity_strava(cfg.config_path, require_enabled=False)
        if not latest:
            return {"latest": None}
        return {
            "latest": {
                "platform": "strava",
                "activity_date": latest["activity_date"],
                "activity_id": latest.get("activity_id"),
                "name": latest.get("name", ""),
            }
        }

    if name == "cyclesync_fit_transform":
        input_path = os.path.abspath(str(args["input_path"]))
        if not os.path.exists(input_path):
            raise CycleSyncError(ErrorCode.FILE_NOT_FOUND, f"输入文件不存在: {input_path}")
        output_path = os.path.abspath(str(args["output_path"])) if args.get("output_path") else None
        result_path = convert_fit_gcj02_to_wgs84(input_path, output_path)
        return {
            "input_path": input_path,
            "output_path": result_path,
            "converted": result_path != input_path,
        }

    raise CycleSyncError(ErrorCode.INVALID_ARGUMENT, f"未知 MCP 工具: {name}")


def handle_jsonrpc_message(message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Process a single JSON-RPC 2.0 request/notification and return a response or None."""
    method = message.get("method")
    msg_id = message.get("id")
    params = message.get("params") or {}

    # Notifications have no id and expect no response
    if msg_id is None:
        return None

    if method == "initialize":
        client_version = params.get("protocolVersion") or SUPPORTED_PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": client_version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "cyclesync", "version": __version__},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": get_mcp_tools()}}

    if method == "tools/call":
        tool_name = params.get("name", "")
        tool_args = params.get("arguments") or {}
        try:
            payload = dispatch_mcp_tool(tool_name, tool_args)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                    "isError": False,
                },
            }
        except CycleSyncError as exc:
            err_payload = {"ok": False, "error": exc.to_dict()}
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(err_payload, ensure_ascii=False, indent=2)}],
                    "isError": True,
                },
            }
        except Exception as exc:
            err_payload = {
                "ok": False,
                "error": {"code": ErrorCode.INTERNAL_ERROR.value, "message": str(exc)},
            }
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(err_payload, ensure_ascii=False, indent=2)}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def run_mcp_stdio_server(log_level: str = "WARNING") -> int:
    """Run the MCP server over stdin/stdout (newline-delimited JSON-RPC 2.0)."""
    configure_logging(level=log_level, json_mode=True)
    logger.info("CycleSync MCP stdio server started (v%s)", __version__)

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        response = handle_jsonrpc_message(message)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()

    return 0


def main() -> None:
    sys.exit(run_mcp_stdio_server())
