"""Zero-dependency local Web GUI backend for CycleSync (`cyclesync gui`).

Serves a minimalist monochrome single-page application on 127.0.0.1 using
Python's standard library ThreadingHTTPServer, and launches it in an
Edge/Chrome `--app` standalone window on Windows when available.
"""

import configparser
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

from cyclesync import __version__
from cyclesync.config import (
    SECRET_KEYS,
    init_config_file,
    load_config,
    mask_value,
    resolve_config_path,
    update_ini_values,
    validate_config,
)
from cyclesync.errors import CycleSyncError, ErrorCode
from cyclesync.output import configure_logging
from cyclesync.platforms.garmin_auth import (
    build_garmin_sso_embed_url,
    get_garmin_token_status,
    save_garmin_tokens_from_ticket,
)
from cyclesync.platforms.strava import (
    build_strava_auth_url,
    run_strava_auth_flow,
)
from cyclesync.sync.diagnostics import collect_status, run_doctor
from cyclesync.sync.forward import run_forward_sync
from cyclesync.sync.reverse import run_reverse_sync
from cyclesync.transform.fit_coord import convert_fit_gcj02_to_wgs84

logger = logging.getLogger("cyclesync.gui")

MAX_LOG_LINES = 500


def _get_static_asset_path(filename: str) -> str:
    """Resolve a file inside gui_static/ for both source and PyInstaller frozen builds."""
    candidates = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            candidates.append(os.path.join(meipass, "cyclesync", "gui_static", filename))
            candidates.append(os.path.join(meipass, "gui_static", filename))
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "gui_static", filename))
    here = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(here, "gui_static", filename))

    for path in candidates:
        if path and os.path.exists(path):
            return path
    raise FileNotFoundError(f"未找到 GUI 静态资源 {filename}，已查找: {candidates}")


def _get_static_index_path() -> str:
    return _get_static_asset_path("index.html")


class _GuiLogHandler(logging.Handler):
    """Logging handler that forwards log records into TaskManager's buffer."""

    def __init__(self, manager: "TaskManager") -> None:
        super().__init__()
        self._manager = manager
        self.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self._manager.append_log(msg)
        except Exception:
            pass


class TaskManager:
    """Runs at most one background sync task at a time and buffers incremental logs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running = False
        self._task_name: Optional[str] = None
        self._started_at: Optional[float] = None
        self._finished_at: Optional[float] = None
        self._result: Optional[Dict[str, Any]] = None
        self._error: Optional[Dict[str, Any]] = None
        self._logs: List[str] = []
        self._log_base_offset = 0
        self._log_handler: Optional[_GuiLogHandler] = None

    def append_log(self, line: str) -> None:
        with self._lock:
            self._logs.append(line)
            if len(self._logs) > MAX_LOG_LINES:
                overflow = len(self._logs) - MAX_LOG_LINES
                del self._logs[:overflow]
                self._log_base_offset += overflow

    def start_task(self, task_name: str, fn: Callable[[], Dict[str, Any]]) -> bool:
        with self._lock:
            if self._running:
                return False
            self._running = True
            self._task_name = task_name
            self._started_at = time.time()
            self._finished_at = None
            self._result = None
            self._error = None
            self._logs = []
            self._log_base_offset = 0

        handler = _GuiLogHandler(self)
        self._log_handler = handler
        root_logger = logging.getLogger()
        root_logger.addHandler(handler)

        def runner() -> None:
            try:
                res = fn()
                with self._lock:
                    self._result = res
            except CycleSyncError as exc:
                self.append_log(f"[ERROR] [{exc.code.value}] {exc.message}")
                with self._lock:
                    self._error = exc.to_dict()
            except Exception as exc:
                self.append_log(f"[ERROR] {exc}")
                with self._lock:
                    self._error = {"code": ErrorCode.INTERNAL_ERROR.value, "message": str(exc)}
            finally:
                root_logger.removeHandler(handler)
                with self._lock:
                    self._running = False
                    self._finished_at = time.time()

        thread = threading.Thread(target=runner, name=f"cyclesync-{task_name}", daemon=True)
        thread.start()
        return True

    def snapshot(self, since_offset: int = 0) -> Dict[str, Any]:
        with self._lock:
            total = self._log_base_offset + len(self._logs)
            if since_offset < self._log_base_offset:
                slice_logs = list(self._logs)
            else:
                start_idx = max(0, since_offset - self._log_base_offset)
                slice_logs = self._logs[start_idx:]
            return {
                "running": self._running,
                "task": self._task_name,
                "started_at": self._started_at,
                "finished_at": self._finished_at,
                "result": self._result,
                "error": self._error,
                "logs": slice_logs,
                "next_offset": total,
            }


def _save_gui_config_payload(config_path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Update settings.ini from a nested section->dict payload without clobbering masked secrets."""
    if not os.path.exists(config_path):
        init_config_file(config_path)

    allowed_sections = {
        "app",
        "onelap",
        "xoss",
        "giant",
        "igpsport",
        "garmin",
        "strava",
        "sync",
        "igpsport_to_onelap",
    }

    updated_fields = 0
    for section, values in payload.items():
        if section not in allowed_sections or not isinstance(values, dict):
            continue
        updates: Dict[str, Any] = {}
        for key, value in values.items():
            if key in ("configured", "resolved_storage_dir"):
                continue
            if value is None:
                continue
            text = str(value)
            # Never overwrite an existing secret with a masked placeholder or blank field
            if key.lower() in SECRET_KEYS:
                if text == "" or "****" in text:
                    continue
            if isinstance(value, bool):
                text = "true" if value else "false"
            elif isinstance(value, list):
                text = ",".join(str(v).strip() for v in value if str(v).strip())
            updates[key] = text
        if updates:
            update_ini_values(config_path, section, updates)
            updated_fields += len(updates)

    cfg = load_config(config_path)
    return {
        "saved": True,
        "updated_fields": updated_fields,
        "config_path": cfg.config_path,
        "config": cfg.to_masked_dict(),
        "validation": validate_config(cfg),
    }


def _is_secret_key(key: str) -> bool:
    return key.lower() in SECRET_KEYS


def _config_response(config_path: str) -> Dict[str, Any]:
    cfg = load_config(config_path)
    masked = cfg.to_masked_dict()
    # Attach which secrets are currently set without exposing raw values
    has_secrets: Dict[str, Dict[str, bool]] = {}
    parser = configparser.ConfigParser()
    if cfg.config_exists:
        parser.read(cfg.config_path, encoding="utf-8-sig")
    for section in ("onelap", "xoss", "giant", "igpsport", "garmin", "strava"):
        has_secrets[section] = {}
        for key in SECRET_KEYS:
            if parser.has_section(section) and parser.has_option(section, key):
                has_secrets[section][key] = bool(parser.get(section, key).strip())
            else:
                has_secrets[section][key] = False
    return {
        "config_path": cfg.config_path,
        "config_exists": cfg.config_exists,
        "config": masked,
        "has_secrets": has_secrets,
        "garmin_token_status": get_garmin_token_status(cfg.state_dir, cfg.garmin_region),
        "validation": validate_config(cfg),
    }


def _build_handler_class(config_path: str, task_manager: TaskManager):
    class CycleSyncGuiHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            logger.debug("HTTP %s", format % args)

        def _send_json(self, payload: Dict[str, Any], status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, html_bytes: bytes) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(html_bytes)))
            self.end_headers()
            self.wfile.write(html_bytes)

        def _read_json_body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}

        def _handle_error(self, exc: Exception) -> None:
            if isinstance(exc, CycleSyncError):
                status = 400 if exc.code in (ErrorCode.INVALID_ARGUMENT, ErrorCode.CONFIG_INVALID) else 500
                self._send_json({"ok": False, "error": exc.to_dict()}, status=status)
            else:
                self._send_json(
                    {"ok": False, "error": {"code": ErrorCode.INTERNAL_ERROR.value, "message": str(exc)}},
                    status=500,
                )

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            try:
                if path in ("/", "/index.html"):
                    index_path = _get_static_index_path()
                    with open(index_path, "rb") as f:
                        self._send_html(f.read())
                    return

                static_icons = {
                    "/icon.svg": ("icon.svg", "image/svg+xml"),
                    "/icon.png": ("icon.png", "image/png"),
                    "/icon.ico": ("icon.ico", "image/x-icon"),
                    "/favicon.ico": ("icon.ico", "image/x-icon"),
                }
                if path in static_icons:
                    fname, ctype = static_icons[path]
                    asset_path = _get_static_asset_path(fname)
                    with open(asset_path, "rb") as f:
                        blob = f.read()
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Cache-Control", "public, max-age=86400")
                    self.send_header("Content-Length", str(len(blob)))
                    self.end_headers()
                    self.wfile.write(blob)
                    return

                if path == "/api/meta":
                    self._send_json({"ok": True, "data": {"name": "CycleSync", "version": __version__, "config_path": config_path}})
                    return

                if path == "/api/status":
                    live = (qs.get("live", ["0"])[0]).lower() in ("1", "true", "yes")
                    cfg = load_config(config_path)
                    self._send_json({"ok": True, "data": collect_status(cfg, live=live)})
                    return

                if path == "/api/doctor":
                    cfg = load_config(config_path)
                    self._send_json({"ok": True, "data": run_doctor(cfg)})
                    return

                if path == "/api/config":
                    self._send_json({"ok": True, "data": _config_response(config_path)})
                    return

                if path == "/api/tasks/current":
                    offset = int((qs.get("offset", ["0"])[0]) or 0)
                    self._send_json({"ok": True, "data": task_manager.snapshot(since_offset=offset)})
                    return

                self._send_json({"ok": False, "error": {"code": "NOT_FOUND", "message": f"Unknown route: {path}"}}, status=404)
            except Exception as exc:
                self._handle_error(exc)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            try:
                body = self._read_json_body()

                if path == "/api/config":
                    data = _save_gui_config_payload(config_path, body.get("config") or body)
                    self._send_json({"ok": True, "data": data})
                    return

                if path == "/api/config/init":
                    created_path, created = init_config_file(config_path, force=bool(body.get("force", False)))
                    self._send_json({"ok": True, "data": {"config_path": created_path, "created": created, **_config_response(created_path)}})
                    return

                if path == "/api/garmin/auth-url":
                    cfg = load_config(config_path)
                    region = str(body.get("region") or cfg.garmin_region or "cn").strip().lower()
                    auth_url = build_garmin_sso_embed_url(region)
                    self._send_json({"ok": True, "data": {"auth_url": auth_url, "region": region}})
                    return

                if path == "/api/garmin/exchange":
                    cfg = load_config(config_path)
                    region = str(body.get("region") or cfg.garmin_region or "cn").strip().lower()
                    ticket = str(body.get("ticket") or "").strip()
                    if not ticket:
                        raise CycleSyncError(ErrorCode.INVALID_ARGUMENT, "请输入登录后的 URL 或 ticket (ST-...)")
                    res = save_garmin_tokens_from_ticket(cfg.state_dir, ticket, region=region)
                    self._send_json({"ok": True, "data": res})
                    return

                if path == "/api/strava/auth-url":
                    cfg = load_config(config_path)
                    client_id = str(body.get("client_id") or cfg.strava_client_id or "").strip()
                    port = int(body.get("redirect_port") or cfg.strava_redirect_port or 8765)
                    if not client_id:
                        raise CycleSyncError(ErrorCode.CONFIG_INVALID, "请先填写 Strava Client ID")
                    redirect_uri = f"http://127.0.0.1:{port}/callback"
                    auth_url, state = build_strava_auth_url(client_id, redirect_uri)
                    self._send_json({"ok": True, "data": {"auth_url": auth_url, "redirect_uri": redirect_uri, "state": state}})
                    return

                if path == "/api/strava/exchange":
                    code = str(body.get("code") or "").strip()
                    if not code:
                        raise CycleSyncError(ErrorCode.INVALID_ARGUMENT, "请输入回调 URL 或授权 code")
                    res = run_strava_auth_flow(config_path, code=code, non_interactive=True)
                    self._send_json({"ok": True, "data": res})
                    return

                if path == "/api/fit/transform":
                    input_path = os.path.abspath(str(body.get("input_path") or "").strip())
                    if not input_path or not os.path.exists(input_path):
                        raise CycleSyncError(ErrorCode.FILE_NOT_FOUND, f"输入文件不存在: {input_path}")
                    output_raw = str(body.get("output_path") or "").strip()
                    output_path = os.path.abspath(output_raw) if output_raw else None
                    result_path = convert_fit_gcj02_to_wgs84(input_path, output_path)
                    self._send_json(
                        {
                            "ok": True,
                            "data": {
                                "input_path": input_path,
                                "output_path": result_path,
                                "converted": result_path != input_path,
                            },
                        }
                    )
                    return

                if path == "/api/tasks/sync":
                    cfg = load_config(config_path, required=True)
                    source = str(body.get("source") or "onelap").strip().lower()
                    targets = body.get("targets") or None
                    since = str(body.get("since") or "").strip() or None
                    full = bool(body.get("full", False))
                    dry_run = bool(body.get("dry_run", False))
                    include_reverse = body.get("include_reverse")
                    headless = body.get("headless")

                    def _job() -> Dict[str, Any]:
                        return run_forward_sync(
                            cfg,
                            source=source,
                            targets=targets,
                            since=since,
                            full=full,
                            dry_run=dry_run,
                            include_reverse=include_reverse,
                            skip_verify=bool(body.get("skip_verify", False)),
                            non_interactive=True,
                            headless=headless,
                        )

                    if not task_manager.start_task("sync", _job):
                        self._send_json(
                            {"ok": False, "error": {"code": "TASK_RUNNING", "message": "已有任务正在运行，请等待完成"}},
                            status=409,
                        )
                        return
                    self._send_json({"ok": True, "data": {"started": True, "task": "sync"}})
                    return

                if path == "/api/tasks/reverse-sync":
                    cfg = load_config(config_path, required=True)
                    dry_run = bool(body.get("dry_run", False))
                    full = bool(body.get("full", False))
                    headless = body.get("headless")

                    def _job() -> Dict[str, Any]:
                        return run_reverse_sync(
                            cfg,
                            dry_run=dry_run,
                            full=full,
                            non_interactive=True,
                            headless=headless,
                        )

                    if not task_manager.start_task("reverse-sync", _job):
                        self._send_json(
                            {"ok": False, "error": {"code": "TASK_RUNNING", "message": "已有任务正在运行，请等待完成"}},
                            status=409,
                        )
                        return
                    self._send_json({"ok": True, "data": {"started": True, "task": "reverse-sync"}})
                    return

                self._send_json({"ok": False, "error": {"code": "NOT_FOUND", "message": f"Unknown route: {path}"}}, status=404)
            except Exception as exc:
                self._handle_error(exc)

    return CycleSyncGuiHandler


def _find_free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


def _open_app_window(url: str) -> None:
    """Open URL in a standalone Edge/Chrome --app window on Windows when available."""
    if os.name == "nt":
        edge_candidates = [
            shutil.which("msedge") or "",
            os.path.join(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"), "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(os.environ.get("PROGRAMFILES", r"C:\Program Files"), "Microsoft", "Edge", "Application", "msedge.exe"),
        ]
        chrome_candidates = [
            shutil.which("chrome") or "",
            os.path.join(os.environ.get("PROGRAMFILES", r"C:\Program Files"), "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"), "Google", "Chrome", "Application", "chrome.exe"),
        ]
        for exe in edge_candidates + chrome_candidates:
            if exe and os.path.exists(exe):
                try:
                    subprocess.Popen([exe, f"--app={url}", "--window-size=1120,760"], close_fds=True)
                    return
                except Exception:
                    continue
    try:
        webbrowser.open(url)
    except Exception:
        pass


def create_gui_server(config_path: Optional[str] = None, host: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer for testing or direct execution."""
    resolved_cfg = resolve_config_path(config_path)
    actual_port = port if port and port > 0 else _find_free_port(host)
    task_manager = TaskManager()
    handler_cls = _build_handler_class(resolved_cfg, task_manager)
    return ThreadingHTTPServer((host, actual_port), handler_cls)


def run_gui_server(
    config_path: Optional[str] = None,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    open_browser: bool = True,
    log_level: str = "INFO",
) -> int:
    """Run the local CycleSync Web GUI server until interrupted."""
    # In PyInstaller --noconsole/--windowed builds on Windows, stdout/stderr are None.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

    configure_logging(level=log_level, json_mode=False)
    server = create_gui_server(config_path=config_path, host=host, port=port)
    actual_host, actual_port = server.server_address
    url = f"http://{actual_host}:{actual_port}"
    print(f"CycleSync GUI running at {url}")
    print("Press Ctrl+C to stop.")

    if open_browser:
        threading.Timer(0.4, lambda: _open_app_window(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nCycleSync GUI stopped.")
    finally:
        server.server_close()
    return 0


def main() -> None:
    sys.exit(run_gui_server())
