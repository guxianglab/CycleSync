"""Logging and structured JSON/human output utilities for CycleSync."""

import json
import logging
import sys
import time
from datetime import datetime
from typing import Any, Dict, Optional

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

    # Remove existing StreamHandlers to avoid duplicate output across re-init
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

    if human_formatter is not None:
        text = human_formatter(envelope)
        if text is not None:
            sys.stdout.write(text.rstrip("\n") + "\n")
            sys.stdout.flush()
            return

    if envelope.get("ok"):
        data = envelope.get("data")
        if isinstance(data, str):
            sys.stdout.write(data + "\n")
        else:
            sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2, default=_json_default) + "\n")
    else:
        err = envelope.get("error") or {}
        code = err.get("code", "ERROR")
        msg = err.get("message", "Unknown error")
        sys.stdout.write(f"[{code}] {msg}\n")
    sys.stdout.flush()
