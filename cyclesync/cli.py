"""AI-ready CLI entrypoint for CycleSync (`cyclesync`)."""

import argparse
import configparser
import os
import sys
import time
from typing import Any, Dict, List, Optional, Sequence

from cyclesync import __version__
from cyclesync.config import (
    get_ini_value,
    init_config_file,
    load_config,
    mask_value,
    resolve_config_path,
    update_ini_values,
    validate_config,
)
from cyclesync.errors import CycleSyncError, ErrorCode
from cyclesync.output import build_error_response, build_response, configure_logging, emit_output
from cyclesync.platforms.garmin_auth import (
    get_garmin_token_status,
    get_latest_activity_garmin_api,
    get_valid_garmin_access_token,
    run_garmin_browser_auth_flow,
)
from cyclesync.platforms.strava import (
    get_latest_activity_strava,
    refresh_strava_token_if_needed,
    run_strava_auth_flow,
    upload_files_to_strava,
)
from cyclesync.schema import get_cli_schema
from cyclesync.sync.diagnostics import collect_status, run_doctor
from cyclesync.sync.forward import run_download, run_forward_sync, run_upload
from cyclesync.sync.reverse import run_reverse_sync
from cyclesync.transform.fit_coord import convert_fit_gcj02_to_wgs84


def _add_common_options(parser: argparse.ArgumentParser, *, is_subparser: bool = False) -> None:
    """Attach global options to both root parser and subparsers so flag order doesn't matter."""
    default = argparse.SUPPRESS if is_subparser else None
    parser.add_argument("-c", "--config", default=default, help="Path to settings.ini (or set CYCLESYNC_CONFIG)")
    parser.add_argument("--json", dest="json_mode", action="store_true", default=argparse.SUPPRESS if is_subparser else False, help="Emit structured JSON envelope to stdout (or set CYCLESYNC_OUTPUT=json)")
    parser.add_argument("--non-interactive", dest="non_interactive", action="store_true", default=argparse.SUPPRESS if is_subparser else False, help="Never block on stdin or manual browser waits")
    parser.add_argument("--headless", dest="headless", action="store_true", default=argparse.SUPPRESS if is_subparser else None, help="Force headless browser mode")
    parser.add_argument("--no-headless", dest="headless", action="store_false", default=argparse.SUPPRESS if is_subparser else None, help="Force visible browser mode")
    parser.add_argument("-v", "--verbose", dest="verbose", action="store_true", default=argparse.SUPPRESS if is_subparser else False, help="Enable DEBUG logging to stderr")
    parser.add_argument("-q", "--quiet", dest="quiet", action="store_true", default=argparse.SUPPRESS if is_subparser else False, help="Suppress non-error logs on stderr")
    parser.add_argument("--log-level", dest="log_level", default=default, choices=["DEBUG", "INFO", "WARNING", "ERROR"], help="Override log level (logs go to stderr)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cyclesync",
        description="CycleSync: AI-callable CLI & MCP server for multi-platform cycling workout sync.",
    )
    parser.add_argument("-V", "--version", action="version", version=f"cyclesync {__version__}")
    parser.add_argument("--schema", action="store_true", default=False, help="Print machine-readable CLI schema as JSON and exit")
    _add_common_options(parser, is_subparser=False)

    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")

    # sync
    p_sync = subparsers.add_parser("sync", help="Run full forward sync (OneLap or Garmin -> targets) and optional reverse sync")
    _add_common_options(p_sync, is_subparser=True)
    p_sync.add_argument("--source", choices=["onelap", "garmin"], default="onelap", help="Source platform to pull activities from (default: onelap)")
    p_sync.add_argument("--targets", help="Comma-separated target platforms (xoss,igpsport,giant,garmin,strava,onelap)")
    p_sync.add_argument("--since", help="Override benchmark timestamp (YYYY-MM-DD or YYYY-MM-DD HH:MM:SS)")
    p_sync.add_argument("--full", action="store_true", help="Ignore benchmark and sync all source activities")
    p_sync.add_argument("--dry-run", action="store_true", help="Discover benchmark & list matched activities without downloading/uploading")
    p_sync.add_argument("--with-reverse", dest="include_reverse", action="store_true", default=None, help="Force enable iGPSport -> OneLap reverse sync")
    p_sync.add_argument("--no-reverse", dest="include_reverse", action="store_false", default=None, help="Skip iGPSport -> OneLap reverse sync")
    p_sync.add_argument("--skip-verify", action="store_true", help="Skip post-upload verification")

    # download
    p_dl = subparsers.add_parser("download", help="Download FIT files from OneLap or Garmin only")
    _add_common_options(p_dl, is_subparser=True)
    p_dl.add_argument("--source", choices=["onelap", "garmin"], default="onelap", help="Source platform to download from (default: onelap)")
    p_dl.add_argument("--since", help="Only download activities newer than this timestamp")
    p_dl.add_argument("--full", action="store_true", help="Download all activities ignoring local state")
    p_dl.add_argument("--output-dir", help="Override storage_dir")
    p_dl.add_argument("--limit", type=int, help="Limit maximum number of activities to download")
    p_dl.add_argument("--dry-run", action="store_true", help="List matched activities without downloading")

    # upload
    p_up = subparsers.add_parser("upload", help="Upload local FIT/GPX/TCX files to specified target platforms")
    _add_common_options(p_up, is_subparser=True)
    p_up.add_argument("--targets", required=True, help="Comma-separated target platforms (xoss,igpsport,giant,garmin,strava)")
    p_up.add_argument("files", nargs="+", help="Local FIT/GPX/TCX file(s) or directory")
    p_up.add_argument("--dry-run", action="store_true", help="Validate files and return upload plan without uploading")

    # reverse-sync
    p_rev = subparsers.add_parser("reverse-sync", help="Run iGPSport -> OneLap reverse incremental sync")
    _add_common_options(p_rev, is_subparser=True)
    p_rev.add_argument("--dry-run", action="store_true", help="Preview incremental records without downloading/uploading")
    p_rev.add_argument("--full", action="store_true", help="Ignore OneLap latest timestamp and sync all iGPSport activities")
    p_rev.add_argument("--download-dir", help="Override reverse sync download directory")

    # status
    p_status = subparsers.add_parser("status", help="Show local sync state, config readiness, and optional live remote timestamps")
    _add_common_options(p_status, is_subparser=True)
    p_status.add_argument("--live", action="store_true", help="Also query Strava & iGPSport REST APIs")

    # doctor
    p_doc = subparsers.add_parser("doctor", help="Check Python environment, dependencies, Chromium, and config health")
    _add_common_options(p_doc, is_subparser=True)

    # config
    p_cfg = subparsers.add_parser("config", help="Inspect, validate, initialize, or modify settings.ini")
    _add_common_options(p_cfg, is_subparser=True)
    cfg_sub = p_cfg.add_subparsers(dest="config_command", metavar="ACTION")

    p_cfg_show = cfg_sub.add_parser("show", help="Show config with secrets masked")
    _add_common_options(p_cfg_show, is_subparser=True)

    p_cfg_get = cfg_sub.add_parser("get", help="Get a single config value")
    _add_common_options(p_cfg_get, is_subparser=True)
    p_cfg_get.add_argument("section", help="Section name")
    p_cfg_get.add_argument("key", help="Key name")
    p_cfg_get.add_argument("--raw", action="store_true", help="Do not mask secret values")

    p_cfg_set = cfg_sub.add_parser("set", help="Set a single config value")
    _add_common_options(p_cfg_set, is_subparser=True)
    p_cfg_set.add_argument("section", help="Section name")
    p_cfg_set.add_argument("key", help="Key name")
    p_cfg_set.add_argument("value", help="Value to set")

    p_cfg_val = cfg_sub.add_parser("validate", help="Validate settings.ini")
    _add_common_options(p_cfg_val, is_subparser=True)

    p_cfg_init = cfg_sub.add_parser("init", help="Create settings.ini from template")
    _add_common_options(p_cfg_init, is_subparser=True)
    p_cfg_init.add_argument("--force", action="store_true", help="Overwrite existing settings.ini")

    # garmin
    p_garmin = subparsers.add_parser("garmin", help="Garmin Connect OAuth token and API utilities")
    _add_common_options(p_garmin, is_subparser=True)
    garmin_sub = p_garmin.add_subparsers(dest="garmin_command", metavar="ACTION")

    p_gm_auth = garmin_sub.add_parser("auth", help="Run one-time browser auth to save persistent Garmin OAuth tokens")
    _add_common_options(p_gm_auth, is_subparser=True)
    p_gm_auth.add_argument("--ticket", help="Garmin SSO ticket (ST-...) or redirect URL")
    p_gm_auth.add_argument("--region", choices=["cn", "global"], help="Override [garmin] region (cn or global)")

    p_gm_test = garmin_sub.add_parser("test", help="Verify and refresh saved Garmin OAuth tokens")
    _add_common_options(p_gm_test, is_subparser=True)
    p_gm_test.add_argument("--region", choices=["cn", "global"], help="Override [garmin] region (cn or global)")

    p_gm_latest = garmin_sub.add_parser("latest", help="Fetch latest Garmin activity via HTTP API (no browser)")
    _add_common_options(p_gm_latest, is_subparser=True)
    p_gm_latest.add_argument("--region", choices=["cn", "global"], help="Override [garmin] region (cn or global)")

    # strava
    p_strava = subparsers.add_parser("strava", help="Strava OAuth and testing utilities")
    _add_common_options(p_strava, is_subparser=True)
    strava_sub = p_strava.add_subparsers(dest="strava_command", metavar="ACTION")

    p_st_auth = strava_sub.add_parser("auth", help="Run Strava OAuth 2.0 authorization")
    _add_common_options(p_st_auth, is_subparser=True)
    p_st_auth.add_argument("--code", help="OAuth authorization code or callback URL")

    p_st_test = strava_sub.add_parser("test", help="Test and refresh Strava token")
    _add_common_options(p_st_test, is_subparser=True)

    p_st_latest = strava_sub.add_parser("latest", help="Fetch latest Strava activity")
    _add_common_options(p_st_latest, is_subparser=True)

    p_st_up = strava_sub.add_parser("upload-test", help="Upload a single activity file to Strava")
    _add_common_options(p_st_up, is_subparser=True)
    p_st_up.add_argument("file", help="Path to FIT/GPX/TCX file")

    # fit
    p_fit = subparsers.add_parser("fit", help="FIT file utilities")
    _add_common_options(p_fit, is_subparser=True)
    fit_sub = p_fit.add_subparsers(dest="fit_command", metavar="ACTION")

    p_fit_tf = fit_sub.add_parser("transform", help="Convert FIT coordinates from GCJ-02 to WGS84")
    _add_common_options(p_fit_tf, is_subparser=True)
    p_fit_tf.add_argument("input", help="Input .fit file path")
    p_fit_tf.add_argument("--output", help="Optional output .fit file path")

    # schema
    p_schema = subparsers.add_parser("schema", help="Print machine-readable CLI schema as JSON")
    _add_common_options(p_schema, is_subparser=True)

    # mcp
    p_mcp = subparsers.add_parser("mcp", help="Start stdio JSON-RPC 2.0 MCP server")
    _add_common_options(p_mcp, is_subparser=True)

    # gui
    p_gui = subparsers.add_parser("gui", help="Launch minimalist local Web GUI (standalone window on Windows)")
    _add_common_options(p_gui, is_subparser=True)
    p_gui.add_argument("--port", type=int, default=0, help="Port to bind on 127.0.0.1 (0 = auto free port)")
    p_gui.add_argument("--no-browser", action="store_true", help="Start server without opening a browser window")

    return parser


def _is_json_mode(args: argparse.Namespace) -> bool:
    if getattr(args, "json_mode", False):
        return True
    if os.environ.get("CYCLESYNC_OUTPUT", "").strip().lower() == "json":
        return True
    return False


def _is_non_interactive(args: argparse.Namespace) -> bool:
    if getattr(args, "non_interactive", False):
        return True
    if os.environ.get("CYCLESYNC_NON_INTERACTIVE", "").strip().lower() in ("1", "true", "yes"):
        return True
    if _is_json_mode(args):
        return True
    try:
        if not sys.stdin.isatty():
            return True
    except Exception:
        return True
    return False


def _resolve_log_level(args: argparse.Namespace, json_mode: bool) -> str:
    if getattr(args, "log_level", None):
        return str(args.log_level)
    if getattr(args, "verbose", False):
        return "DEBUG"
    if getattr(args, "quiet", False):
        return "ERROR"
    return "WARNING" if json_mode else "INFO"


def _execute_command(args: argparse.Namespace) -> tuple[str, Any]:
    cmd = args.command
    config_path = getattr(args, "config", None)
    non_interactive = _is_non_interactive(args)
    headless = getattr(args, "headless", None)

    if cmd == "schema" or getattr(args, "schema", False):
        return "schema", get_cli_schema()

    if cmd == "status":
        cfg = load_config(config_path)
        return "status", collect_status(cfg, live=bool(args.live))

    if cmd == "doctor":
        cfg = load_config(config_path)
        return "doctor", run_doctor(cfg)

    if cmd == "config":
        sub = args.config_command
        if sub == "show":
            cfg = load_config(config_path)
            return "config show", {"config_path": cfg.config_path, "config_exists": cfg.config_exists, "config": cfg.to_masked_dict()}
        if sub == "get":
            resolved = resolve_config_path(config_path)
            raw_val = get_ini_value(resolved, args.section, args.key)
            val = raw_val if args.raw else mask_value(args.key, raw_val)
            return "config get", {"config_path": resolved, "section": args.section, "key": args.key, "value": val}
        if sub == "set":
            resolved = resolve_config_path(config_path)
            update_ini_values(resolved, args.section, {args.key: args.value})
            return "config set", {
                "config_path": resolved,
                "section": args.section,
                "key": args.key,
                "value": mask_value(args.key, args.value),
                "updated": True,
            }
        if sub == "validate":
            cfg = load_config(config_path)
            return "config validate", validate_config(cfg)
        if sub == "init":
            resolved = resolve_config_path(config_path)
            path, created = init_config_file(resolved, force=bool(args.force))
            return "config init", {"config_path": path, "created": created}
        raise CycleSyncError(ErrorCode.INVALID_ARGUMENT, "请指定 config 子命令: show | get | set | validate | init")

    if cmd == "garmin":
        sub = args.garmin_command
        cfg = load_config(config_path)
        region = getattr(args, "region", None) or cfg.garmin_region
        if sub == "auth":
            res = run_garmin_browser_auth_flow(
                cfg.state_dir,
                region=region,
                ticket=args.ticket,
                non_interactive=non_interactive,
                headless=False if headless is None else headless,
            )
            return "garmin auth", res
        if sub == "test":
            get_valid_garmin_access_token(cfg.state_dir, region)
            status = get_garmin_token_status(cfg.state_dir, region)
            status["ok"] = True
            return "garmin test", status
        if sub == "latest":
            latest = get_latest_activity_garmin_api(cfg.state_dir, region=region)
            return "garmin latest", {"region": region, "latest": latest}
        raise CycleSyncError(ErrorCode.INVALID_ARGUMENT, "请指定 garmin 子命令: auth | test | latest")

    if cmd == "strava":
        sub = args.strava_command
        if sub == "auth":
            resolved = resolve_config_path(config_path)
            if not os.path.exists(resolved):
                raise CycleSyncError(ErrorCode.CONFIG_NOT_FOUND, f"配置文件不存在: {resolved}")
            cfg = load_config(resolved)
            res = run_strava_auth_flow(
                resolved,
                code=args.code,
                non_interactive=non_interactive,
                headless=cfg.headless_mode if headless is None else headless,
            )
            return "strava auth", res
        if sub == "test":
            cfg = load_config(config_path, required=True)
            token = refresh_strava_token_if_needed(cfg.config_path, require_enabled=False)
            parser = configparser.ConfigParser()
            parser.read(cfg.config_path, encoding="utf-8-sig")
            return "strava test", {
                "ok": bool(token),
                "athlete_id": parser.get("strava", "athlete_id", fallback="").strip(),
                "athlete_name": parser.get("strava", "athlete_name", fallback="").strip(),
                "expires_at": parser.getint("strava", "expires_at", fallback=0),
            }
        if sub == "latest":
            cfg = load_config(config_path, required=True)
            latest = get_latest_activity_strava(cfg.config_path, require_enabled=False)
            if not latest:
                return "strava latest", {"latest": None}
            return "strava latest", {
                "latest": {
                    "platform": "strava",
                    "activity_date": latest["activity_date"],
                    "activity_id": latest.get("activity_id"),
                    "name": latest.get("name", ""),
                }
            }
        if sub == "upload-test":
            cfg = load_config(config_path, required=True)
            test_file = os.path.abspath(args.file)
            if not os.path.exists(test_file):
                raise CycleSyncError(ErrorCode.FILE_NOT_FOUND, f"测试文件不存在: {test_file}", details={"path": test_file})
            res = upload_files_to_strava([test_file], cfg.config_path, state_file=cfg.strava_state_file, require_enabled=False)
            if not res.get("ok"):
                raise CycleSyncError(ErrorCode.UPLOAD_FAILED, "Strava 单文件上传测试失败", details=res)
            return "strava upload-test", res
        raise CycleSyncError(ErrorCode.INVALID_ARGUMENT, "请指定 strava 子命令: auth | test | latest | upload-test")

    if cmd == "fit":
        sub = args.fit_command
        if sub == "transform":
            input_path = os.path.abspath(args.input)
            if not os.path.exists(input_path):
                raise CycleSyncError(ErrorCode.FILE_NOT_FOUND, f"输入文件不存在: {input_path}", details={"path": input_path})
            output_path = os.path.abspath(args.output) if args.output else None
            result_path = convert_fit_gcj02_to_wgs84(input_path, output_path)
            return "fit transform", {
                "input_path": input_path,
                "output_path": result_path,
                "converted": result_path != input_path,
            }
        raise CycleSyncError(ErrorCode.INVALID_ARGUMENT, "请指定 fit 子命令: transform")

    if cmd == "sync":
        cfg = load_config(config_path, required=True)
        targets = [args.targets] if args.targets else None
        res = run_forward_sync(
            cfg,
            source=args.source,
            targets=targets,
            since=args.since,
            full=bool(args.full),
            dry_run=bool(args.dry_run),
            include_reverse=args.include_reverse,
            skip_verify=bool(args.skip_verify),
            non_interactive=non_interactive,
            headless=headless,
        )
        return "sync", res

    if cmd == "download":
        cfg = load_config(config_path, required=True)
        res = run_download(
            cfg,
            source=args.source,
            since=args.since,
            full=bool(args.full),
            output_dir=args.output_dir,
            limit=args.limit,
            dry_run=bool(args.dry_run),
            non_interactive=non_interactive,
            headless=headless,
        )
        return "download", res

    if cmd == "upload":
        cfg = load_config(config_path, required=True)
        res = run_upload(
            cfg,
            targets=[args.targets],
            files=args.files,
            dry_run=bool(args.dry_run),
            non_interactive=non_interactive,
            headless=headless,
        )
        return "upload", res

    if cmd == "reverse-sync":
        cfg = load_config(config_path, required=True)
        res = run_reverse_sync(
            cfg,
            dry_run=bool(args.dry_run),
            full=bool(args.full),
            download_dir=args.download_dir,
            non_interactive=non_interactive,
            headless=headless,
        )
        return "reverse-sync", res

    raise CycleSyncError(ErrorCode.INVALID_ARGUMENT, f"未知命令: {cmd}")


def run_cli(argv: Optional[Sequence[str]] = None) -> int:
    started_at = time.time()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "mcp":
        from cyclesync.mcp_server import run_mcp_stdio_server

        return run_mcp_stdio_server(log_level=getattr(args, "log_level", None) or "WARNING")

    if args.command == "gui":
        from cyclesync.gui import run_gui_server

        return run_gui_server(
            config_path=getattr(args, "config", None),
            port=int(getattr(args, "port", 0) or 0),
            open_browser=not bool(getattr(args, "no_browser", False)),
            log_level=getattr(args, "log_level", None) or ("DEBUG" if getattr(args, "verbose", False) else "INFO"),
        )

    if not args.command and not args.schema:
        parser.print_help()
        return 0

    json_mode = _is_json_mode(args) or args.command == "schema" or bool(args.schema)
    log_level = _resolve_log_level(args, json_mode)
    configure_logging(level=log_level, json_mode=json_mode)

    command_label = args.command or ("schema" if args.schema else "cyclesync")
    try:
        command_label, data = _execute_command(args)
        if command_label == "schema" and not _is_json_mode(args):
            import json as _json

            sys.stdout.write(_json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            sys.stdout.flush()
            return 0

        envelope = build_response(ok=True, command=command_label, data=data, started_at=started_at)
        emit_output(envelope, json_mode=json_mode)
        if command_label == "doctor" and isinstance(data, dict) and not data.get("healthy", True):
            return 1
        if command_label == "config validate" and isinstance(data, dict) and not data.get("valid", True):
            return 2
        return 0
    except CycleSyncError as exc:
        envelope = build_error_response(command_label, exc, started_at=started_at)
        emit_output(envelope, json_mode=json_mode)
        return exc.exit_code
    except ValueError as exc:
        err = CycleSyncError(ErrorCode.INVALID_ARGUMENT, str(exc))
        envelope = build_error_response(command_label, err, started_at=started_at)
        emit_output(envelope, json_mode=json_mode)
        return err.exit_code
    except Exception as exc:
        envelope = build_error_response(command_label, exc, started_at=started_at)
        emit_output(envelope, json_mode=json_mode)
        return 1


def main() -> None:
    sys.exit(run_cli())
