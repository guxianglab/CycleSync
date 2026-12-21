"""Logging and structured JSON/human output utilities for CycleSync."""

import json
import logging
import sys
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from cyclesync import __version__
from cyclesync.errors import CycleSyncError, ErrorCode


def configure_logging(level: str = "INFO", json_mode: bool = False) -> logging.Logger:
    """Configure root/cyclesync logging so all logs go strictly to stderr.

    Keeping logs on stderr ensures stdout remains clean for machine-readable
    JSON responses when invoked by AI agents or pipelines.
    """
    numeric_level = getattr(logging, str(level or "INFO").upper(), logging.INFO)
    root_logger = logging.getLogger()
    root_logger.setLevel(numeric_level)

    for handler in list(root_logger.handlers):
        root_logger.removeHandler(handler)

    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(numeric_level)
    fmt = "%(asctime)s - %(levelname)s - %(name)s - %(message)s"
    if json_mode:
        fmt = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    handler.setFormatter(logging.Formatter(fmt))
    root_logger.addHandler(handler)

    return logging.getLogger("cyclesync")


def _json_default(obj: Any) -> Any:
    if isinstance(obj, datetime):
        return obj.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(obj, set):
        return sorted(obj)
    return str(obj)


def build_response(
    *,
    ok: bool,
    command: str,
    data: Any = None,
    error: Optional[Dict[str, Any]] = None,
    started_at: Optional[float] = None,
    warnings: Optional[list] = None,
) -> Dict[str, Any]:
    """Build a consistent structured response envelope."""
    duration_ms = int((time.time() - started_at) * 1000) if started_at is not None else 0
    envelope: Dict[str, Any] = {
        "ok": ok,
        "command": command,
        "data": data,
        "error": error,
        "meta": {
            "version": __version__,
            "timestamp": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            "duration_ms": duration_ms,
        },
    }
    if warnings:
        envelope["warnings"] = warnings
    return envelope


def build_error_response(
    command: str,
    exc: Exception,
    started_at: Optional[float] = None,
) -> Dict[str, Any]:
    """Build a structured error envelope from an exception."""
    if isinstance(exc, CycleSyncError):
        err_dict = exc.to_dict()
    else:
        err_dict = {
            "code": ErrorCode.INTERNAL_ERROR.value,
            "message": str(exc),
            "details": {"exception_type": type(exc).__name__},
        }
    return build_response(ok=False, command=command, data=None, error=err_dict, started_at=started_at)


def format_human_envelope(envelope: Dict[str, Any]) -> str:
    """Format a CycleSync response envelope into concise, readable terminal text."""
    if not envelope.get("ok"):
        err = envelope.get("error") or {}
        code = err.get("code", "ERROR")
        msg = err.get("message", "Unknown error")
        lines = [f"[{code}] {msg}"]
        details = err.get("details") or {}
        if details.get("auth_url"):
            lines.append(f"Auth URL: {details['auth_url']}")
        if details.get("config_path"):
            lines.append(f"Config:   {details['config_path']}")
        return "\n".join(lines)

    cmd = envelope.get("command", "")
    data = envelope.get("data")
    if not isinstance(data, dict):
        return str(data) if data is not None else "OK"

    if cmd == "doctor":
        lines = [f"CycleSync Doctor ({'HEALTHY' if data.get('healthy') else 'ISSUES FOUND'})"]
        for chk in data.get("checks", []):
            tag = "[OK]" if chk.get("ok") else ("[FAIL]" if chk.get("required", True) else "[WARN]")
            lines.append(f"  {tag:6s} {chk.get('name')}: {chk.get('detail')}")
        return "\n".join(lines)

    if cmd == "status":
        targets = ", ".join(data.get("enabled_forward_targets") or []) or "(none)"
        dl = data.get("onelap_download_state") or {}
        st = data.get("strava_state") or {}
        gm = ((data.get("platforms") or {}).get("garmin") or {}).get("oauth") or {}
        storage = data.get("storage") or {}
        lines = [
            f"CycleSync v{data.get('version', __version__)}",
            f"  Config:   {data.get('config_path')} ({'found' if data.get('config_exists') else 'missing'}, {'valid' if data.get('config_valid') else 'invalid'})",
            f"  Targets:  {targets}",
            f"  Reverse:  {'enabled' if (data.get('reverse_sync') or {}).get('enabled') else 'disabled'}",
            f"  Storage:  {storage.get('path')} ({storage.get('activity_file_count', 0)} files)",
            f"  OneLap:   {dl.get('downloaded_records', 0)} downloaded (latest: {dl.get('latest_activity_time') or 'N/A'})",
            f"  Garmin:   region={((data.get('platforms') or {}).get('garmin') or {}).get('region', 'cn')} (token: {'ready' if gm.get('has_oauth1') else 'not ready'})",
            f"  Strava:   {st.get('uploaded_records', 0)} uploaded (token: {'valid' if st.get('token_valid') else 'not ready'})",
        ]
        if data.get("live"):
            lines.append("  Live:")
            for plat, info in data["live"].items():
                if info.get("ok"):
                    lines.append(f"    {plat}: latest {info.get('latest_activity_date') or 'N/A'}")
                else:
                    lines.append(f"    {plat}: ERROR {info.get('error')}")
        return "\n".join(lines)

    if cmd == "config validate":
        lines = [f"Config validation: {'VALID' if data.get('valid') else 'INVALID'} ({data.get('config_path')})"]
        for item in data.get("errors", []):
            lines.append(f"  [ERROR] [{item.get('section')}] {item.get('message')}")
        for item in data.get("warnings", []):
            lines.append(f"  [WARN]  [{item.get('section')}] {item.get('message')}")
        return "\n".join(lines)

    if cmd == "config show":
        lines = [f"# {data.get('config_path')} ({'exists' if data.get('config_exists') else 'defaults'})"]
        for section, values in (data.get("config") or {}).items():
            lines.append(f"[{section}]")
            if isinstance(values, dict):
                for k, v in values.items():
                    lines.append(f"  {k} = {v}")
        return "\n".join(lines)

    if cmd == "config init":
        action = "Created" if data.get("created") else "Already exists"
        return f"{action}: {data.get('config_path')}"

    if cmd == "config set":
        return f"Updated [{data.get('section')}] {data.get('key')} = {data.get('value')} ({data.get('config_path')})"

    if cmd == "config get":
        return f"[{data.get('section')}] {data.get('key')} = {data.get('value')}"

    if cmd in ("sync", "download", "upload", "reverse-sync"):
        lines: List[str] = [f"Command: {cmd} ({'DRY-RUN' if data.get('dry_run') else 'DONE'})"]
        if "benchmark" in data and isinstance(data["benchmark"], dict):
            b = data["benchmark"]
            lines.append(f"  Benchmark:  {b.get('platform') or 'none'} @ {b.get('activity_date') or 'N/A'}")
        if "matched_activities" in data:
            lines.append(f"  Matched:    {data.get('matched_activities')} activities")
        if "matched_count" in data:
            lines.append(f"  Matched:    {data.get('matched_count')} activities")
        if "downloaded_count" in data:
            lines.append(f"  Downloaded: {data.get('downloaded_count')} files")
        if "file_count" in data:
            lines.append(f"  Files:      {data.get('file_count')}")
        if "incremental_count" in data:
            lines.append(f"  Incremental:{data.get('incremental_count')} (uploaded: {data.get('uploaded_count', 0)})")
        uploads = data.get("uploads") or data.get("results") or {}
        if uploads:
            lines.append("  Uploads:")
            for plat, info in uploads.items():
                lines.append(f"    {plat}: {info.get('status')} {info.get('error', '')}".rstrip())
        return "\n".join(lines)

    if cmd == "fit transform":
        if data.get("converted"):
            return f"Converted: {data.get('input_path')} -> {data.get('output_path')}"
        return f"Unchanged (no China coordinates): {data.get('input_path')}"

    if cmd == "garmin auth":
        return f"Garmin OAuth authorized (region: {data.get('region')}, token saved: {data.get('token_file')})"

    if cmd == "garmin test":
        return f"Garmin OAuth token OK (region: {data.get('region')}, oauth2_valid: {data.get('oauth2_valid')})"

    if cmd == "garmin latest":
        latest = data.get("latest")
        if not latest:
            return f"Garmin latest activity ({data.get('region', 'cn')}): none"
        return f"Garmin latest activity ({data.get('region', 'cn')}): {latest.get('activity_date')} ({latest.get('name', '')})"

    if cmd == "strava test":
        return f"Strava token OK (athlete: {data.get('athlete_name') or data.get('athlete_id') or 'unknown'})"

    if cmd == "strava latest":
        latest = data.get("latest")
        if not latest:
            return "Strava latest activity: none"
        return f"Strava latest activity: {latest.get('activity_date')} ({latest.get('name', '')})"

    return json.dumps(data, ensure_ascii=False, indent=2, default=_json_default)


def emit_output(
    envelope: Dict[str, Any],
    json_mode: bool = False,
    human_formatter: Optional[Any] = None,
) -> None:
    """Write formatted output to stdout."""
    if json_mode:
        sys.stdout.write(json.dumps(envelope, ensure_ascii=False, indent=2, default=_json_default) + "\n")
        sys.stdout.flush()
        return

    formatter = human_formatter or format_human_envelope
    text = formatter(envelope)
    if text is not None:
        sys.stdout.write(text.rstrip("\n") + "\n")
        sys.stdout.flush()
