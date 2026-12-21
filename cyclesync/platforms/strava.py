"""Strava platform adapter: OAuth 2.0, token refresh, latest activity, and upload."""

import configparser
import hashlib
import json
import logging
import os
import re
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, urlparse

from cyclesync.config import update_ini_values
from cyclesync.errors import CycleSyncError, ErrorCode
from cyclesync.state import (
    build_strava_file_signature,
    compute_file_sha256,
    load_json_state,
    save_json_state,
)
from cyclesync.transform.fit_coord import cleanup_temp_file, get_strava_upload_path

logger = logging.getLogger(__name__)


def _requests():
    try:
        import requests

        return requests
    except ImportError as exc:
        raise CycleSyncError(
            ErrorCode.DEPENDENCY_MISSING,
            "缺少依赖 requests，请先安装: pip install requests",
            details={"package": "requests"},
        ) from exc


def build_strava_auth_url(
    client_id: str,
    redirect_uri: str,
    scope: str = "activity:write,activity:read_all",
) -> Tuple[str, str]:
    state = hashlib.md5(f"{client_id}-{time.time()}".encode("utf-8")).hexdigest()[:12]
    url = (
        f"https://www.strava.com/oauth/authorize?client_id={quote(str(client_id))}"
        f"&response_type=code"
        f"&redirect_uri={quote(redirect_uri, safe='')}"
        f"&approval_prompt=auto"
        f"&scope={quote(scope)}"
        f"&state={state}"
    )
    return url, state


def exchange_strava_code_for_token(client_id: str, client_secret: str, code: str) -> Dict[str, Any]:
    resp = _requests().post(
        "https://www.strava.com/oauth/token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "grant_type": "authorization_code",
        },
        timeout=20,
    )
    resp.raise_for_status()
    return resp.json()


def refresh_strava_token_if_needed(config_file: str, *, require_enabled: bool = True) -> Optional[str]:
    """Ensure a valid Strava access_token is available, refreshing if within 1 hour of expiry."""
    if not os.path.exists(config_file):
        raise CycleSyncError(ErrorCode.CONFIG_NOT_FOUND, f"配置文件不存在: {config_file}")

    config = configparser.ConfigParser()
    config.read(config_file, encoding="utf-8-sig")
    if not config.has_section("strava"):
        raise CycleSyncError(ErrorCode.CONFIG_INVALID, "未找到 [strava] 配置节")

    enabled = config.getboolean("strava", "enable_sync", fallback=False)
    if require_enabled and not enabled:
        return None

    client_id = config.get("strava", "client_id", fallback="").strip()
    client_secret = config.get("strava", "client_secret", fallback="").strip()
    access_token = config.get("strava", "access_token", fallback="").strip()
    refresh_token = config.get("strava", "refresh_token", fallback="").strip()
    expires_at = config.getint("strava", "expires_at", fallback=0)

    if not client_id or not client_secret:
        raise CycleSyncError(ErrorCode.CONFIG_INVALID, "Strava client_id/client_secret 未配置")
    if not refresh_token:
        raise CycleSyncError(ErrorCode.AUTH_REQUIRED, "Strava refresh_token 未配置，请先执行 `cyclesync strava auth`")

    now_ts = int(time.time())
    if access_token and expires_at and expires_at > now_ts + 3600:
        return access_token

    logger.info("[Strava] access_token 缺失或即将过期，开始刷新")
    resp = _requests().post(
        "https://www.strava.com/oauth/token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=20,
    )
    if resp.status_code in (400, 401):
        raise CycleSyncError(
            ErrorCode.AUTH_EXPIRED,
            f"Strava token 刷新失败 (HTTP {resp.status_code})，请重新执行 `cyclesync strava auth`",
            details={"status_code": resp.status_code, "body": resp.text[:300]},
        )
    resp.raise_for_status()
    data = resp.json()

    athlete = data.get("athlete") or {}
    update_ini_values(
        config_file,
        "strava",
        {
            "access_token": data.get("access_token", ""),
            "refresh_token": data.get("refresh_token", refresh_token),
            "expires_at": data.get("expires_at", 0),
            "athlete_id": athlete.get("id", ""),
            "athlete_name": athlete.get("username") or athlete.get("firstname") or "",
        },
    )
    logger.info("[Strava] token 刷新成功")
    return data.get("access_token", "")


def poll_strava_upload_status(upload_id: Any, access_token: str, timeout_seconds: int = 60) -> Optional[Dict[str, Any]]:
    headers = {"Authorization": f"Bearer {access_token}"}
    end_at = time.time() + timeout_seconds
    last_data = None
    while time.time() < end_at:
        resp = _requests().get(f"https://www.strava.com/api/v3/uploads/{upload_id}", headers=headers, timeout=20)
        resp.raise_for_status()
        data = resp.json()
        last_data = data
        status_text = str(data.get("status", "") or "")
        error_text = str(data.get("error", "") or "")
        if error_text and error_text.lower() not in ("none", "null", ""):
            raise RuntimeError(f"Strava 上传失败: {error_text}")
        if data.get("activity_id"):
            return data
        if "ready" in status_text.lower():
            return data
        time.sleep(2)
    return last_data


def upload_file_to_strava(file_path: str, access_token: str) -> Dict[str, Any]:
    headers = {"Authorization": f"Bearer {access_token}"}
    external_id = os.path.basename(file_path)
    ext = os.path.splitext(file_path)[1].lower().lstrip(".") or "fit"
    with open(file_path, "rb") as f:
        resp = _requests().post(
            "https://www.strava.com/api/v3/uploads",
            headers=headers,
            data={
                "data_type": ext,
                "sport_type": "Ride",
                "external_id": external_id,
            },
            files={"file": (os.path.basename(file_path), f, "application/octet-stream")},
            timeout=60,
        )
    resp.raise_for_status()
    data = resp.json()
    if data.get("error"):
        raise RuntimeError(f"Strava 上传接口返回错误: {data.get('error')}")
    return data


def classify_strava_error(err_text: str) -> Tuple[str, str]:
    text = (err_text or "").lower()
    if "duplicate of" in text:
        return "duplicate", "检测到重复活动，已跳过"
    if "401" in text or "unauthorized" in text or "access token" in text:
        return "auth", "授权失效或 token 不可用，请重新执行 `cyclesync strava auth`"
    if "403" in text or "scope" in text or "permission" in text:
        return "permission", "权限不足，请确认 Strava 授权包含 activity:write"
    if "malformed" in text or "unprocessable" in text or "invalid" in text:
        return "file", "活动文件格式异常，Strava 无法处理该文件"
    if "rate limit" in text or "429" in text or "too many requests" in text:
        return "rate_limit", "请求过于频繁，稍后再试"
    return "unknown", err_text


def get_latest_activity_strava(config_file: str, *, require_enabled: bool = True) -> Optional[Dict[str, Any]]:
    access_token = refresh_strava_token_if_needed(config_file, require_enabled=require_enabled)
    if not access_token:
        return None
    headers = {"Authorization": f"Bearer {access_token}"}
    resp = _requests().get("https://www.strava.com/api/v3/athlete/activities?per_page=1&page=1", headers=headers, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    if not data:
        return None
    latest = data[0]
    time_str = latest.get("start_date_local") or latest.get("start_date")
    if not time_str:
        return None
    latest_time = datetime.fromisoformat(time_str.replace("Z", "+00:00")).replace(tzinfo=None)
    return {
        "platform": "strava",
        "activity_date": latest_time.strftime("%Y-%m-%d %H:%M:%S"),
        "time_obj": latest_time,
        "activity_id": latest.get("id"),
        "name": latest.get("name", ""),
    }


def upload_files_to_strava(
    valid_files: List[str],
    config_file: str,
    *,
    state_file: Optional[str] = None,
    require_enabled: bool = True,
) -> Dict[str, Any]:
    if not valid_files:
        return {"ok": True, "success": 0, "skipped": 0, "failed": 0, "items": []}

    access_token = refresh_strava_token_if_needed(config_file, require_enabled=require_enabled)
    if not access_token:
        return {"ok": False, "success": 0, "skipped": 0, "failed": len(valid_files), "items": []}

    gcj02_to_wgs84_enabled = True
    try:
        cfg = configparser.ConfigParser()
        cfg.read(config_file, encoding="utf-8-sig")
        if cfg.has_section("strava"):
            gcj02_to_wgs84_enabled = cfg.getboolean("strava", "gcj02_to_wgs84", fallback=True)
    except Exception:
        pass

    resolved_state_file = state_file or os.path.join(os.path.dirname(os.path.abspath(config_file)), "strava_upload_state.json")
    state = load_json_state(resolved_state_file)

    success_count = 0
    skipped_count = 0
    failed_count = 0
    items: List[Dict[str, Any]] = []

    for file_path in valid_files:
        upload_path = file_path
        filename = os.path.basename(file_path)
        try:
            signature = build_strava_file_signature(file_path)
            file_hash = compute_file_sha256(file_path)
            state_item = state.get(signature) or state.get(file_hash) or {}
            if state_item.get("uploaded"):
                logger.info("[Strava] 跳过重复文件: %s", filename)
                skipped_count += 1
                items.append({"file": filename, "status": "skipped", "reason": "local_dedup"})
                continue

            if gcj02_to_wgs84_enabled:
                upload_path = get_strava_upload_path(file_path, enable_conversion=True)

            logger.info("[Strava] 开始上传: %s", filename)
            upload_data = upload_file_to_strava(upload_path, access_token)
            upload_id = upload_data.get("id") or upload_data.get("id_str")
            result = poll_strava_upload_status(upload_id, access_token) if upload_id else None
            activity_id = str((result or {}).get("activity_id", ""))

            entry = {
                "uploaded": True,
                "file": filename,
                "sha256": file_hash,
                "upload_id": str(upload_id or ""),
                "activity_id": activity_id,
                "uploaded_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            state[signature] = entry
            state[file_hash] = entry
            save_json_state(state, resolved_state_file)
            success_count += 1
            items.append({"file": filename, "status": "uploaded", "upload_id": str(upload_id or ""), "activity_id": activity_id})
        except Exception as exc:
            err_text = str(exc)
            category, friendly = classify_strava_error(err_text)
            if category == "duplicate":
                dup_id = ""
                m = re.search(r"/activities/(\d+)", err_text)
                if m:
                    dup_id = m.group(1)
                entry = {
                    "uploaded": True,
                    "file": filename,
                    "sha256": file_hash,
                    "upload_id": "",
                    "activity_id": dup_id,
                    "uploaded_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "note": "duplicate acknowledged by strava",
                }
                state[signature] = entry
                state[file_hash] = entry
                save_json_state(state, resolved_state_file)
                skipped_count += 1
                items.append({"file": filename, "status": "skipped", "reason": "remote_duplicate", "activity_id": dup_id})
            else:
                failed_count += 1
                logger.error("[Strava] 上传失败 %s [%s]: %s", filename, category, friendly)
                items.append({"file": filename, "status": "failed", "category": category, "error": friendly})
        finally:
            if upload_path != file_path:
                cleanup_temp_file(upload_path, file_path)

    return {
        "ok": failed_count == 0,
        "success": success_count,
        "skipped": skipped_count,
        "failed": failed_count,
        "items": items,
    }


def run_strava_auth_flow(
    config_file: str,
    *,
    code: Optional[str] = None,
    non_interactive: bool = False,
    headless: bool = False,
) -> Dict[str, Any]:
    """Run Strava OAuth 2.0 authorization flow.

    In non-interactive mode:
    - If `code` (or a callback URL containing `code=...`) is passed, exchanges it immediately.
    - Otherwise raises CycleSyncError(AUTH_REQUIRED) with `auth_url` and `redirect_uri`
      so an AI agent can present the URL to the user and then pass `--code` on a follow-up call.
    """
    config = configparser.ConfigParser()
    if os.path.exists(config_file):
        config.read(config_file, encoding="utf-8-sig")

    client_id = config.get("strava", "client_id", fallback="").strip() if config.has_section("strava") else ""
    client_secret = config.get("strava", "client_secret", fallback="").strip() if config.has_section("strava") else ""
    port = config.getint("strava", "redirect_port", fallback=8765) if config.has_section("strava") else 8765

    if not client_id or not client_secret:
        raise CycleSyncError(
            ErrorCode.CONFIG_INVALID,
            "请先在 settings.ini 的 [strava] 中配置 client_id 和 client_secret",
        )

    redirect_uri = f"http://127.0.0.1:{port}/callback"
    auth_url, expected_state = build_strava_auth_url(client_id, redirect_uri)

    auth_code = None
    if code:
        raw = code.strip()
        if "code=" in raw:
            qs = parse_qs(urlparse(raw).query)
            auth_code = (qs.get("code") or [None])[0]
        else:
            auth_code = raw
    elif non_interactive:
        raise CycleSyncError(
            ErrorCode.AUTH_REQUIRED,
            "非交互模式下无法自动完成 Strava OAuth，请打开授权链接获取 code 后运行 `cyclesync strava auth --code <CODE>`",
            details={"auth_url": auth_url, "redirect_uri": redirect_uri},
        )
    else:
        auth_result: Dict[str, Optional[str]] = {"code": None, "error": None, "state": None}

        class CallbackHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                parsed = urlparse(self.path)
                query = parse_qs(parsed.query) if "?" in self.path else {}
                auth_result["code"] = (query.get("code") or [None])[0]
                auth_result["error"] = (query.get("error") or [None])[0]
                auth_result["state"] = (query.get("state") or [None])[0]
                self.send_response(200)
                self.send_header("Content-type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write("Strava 授权已接收，你可以关闭此页面并返回程序。".encode("utf-8"))

            def log_message(self, format, *args):
                return

        httpd = HTTPServer(("127.0.0.1", port), CallbackHandler)
        threading.Thread(target=httpd.handle_request, daemon=True).start()
        logger.info("[Strava] 请在浏览器中完成授权: %s", auth_url)

        auth_tab = None
        try:
            from cyclesync.browser import create_browser_page

            auth_tab = create_browser_page(headless=headless)
            auth_tab.get(auth_url)
        except Exception:
            try:
                webbrowser.open(auth_url)
            except Exception:
                pass

        wait_until = time.time() + 180
        while time.time() < wait_until and not auth_result.get("code") and not auth_result.get("error"):
            try:
                if auth_tab:
                    current_url = getattr(auth_tab, "url", "") or ""
                    if "code=" in current_url:
                        qs = parse_qs(urlparse(current_url).query)
                        auth_result["code"] = (qs.get("code") or [None])[0]
                        auth_result["state"] = (qs.get("state") or [None])[0]
                        break
                    if "error=" in current_url:
                        qs = parse_qs(urlparse(current_url).query)
                        auth_result["error"] = (qs.get("error") or [None])[0]
                        break
            except Exception:
                pass
            time.sleep(1)

        httpd.server_close()
        if auth_tab:
            try:
                auth_tab.close()
            except Exception:
                pass

        if auth_result.get("error"):
            raise CycleSyncError(ErrorCode.AUTH_FAILED, f"Strava 授权失败: {auth_result['error']}")

        if not auth_result.get("code"):
            manual_input = input("请输入完整回调 URL 或直接输入 code（留空则取消）: ").strip()
            if not manual_input:
                raise CycleSyncError(ErrorCode.AUTH_FAILED, "Strava 授权超时且未提供手动 code")
            if "code=" in manual_input:
                qs = parse_qs(urlparse(manual_input).query)
                auth_result["code"] = (qs.get("code") or [None])[0]
                auth_result["state"] = (qs.get("state") or [None])[0]
            else:
                auth_result["code"] = manual_input

        if auth_result.get("state") and auth_result.get("state") != expected_state:
            raise CycleSyncError(ErrorCode.AUTH_FAILED, "Strava 授权 state 校验失败")
        auth_code = auth_result.get("code")

    if not auth_code:
        raise CycleSyncError(ErrorCode.AUTH_FAILED, "Strava 授权失败，未获取到 code")

    token_data = exchange_strava_code_for_token(client_id, client_secret, auth_code)
    athlete = token_data.get("athlete") or {}
    athlete_name = athlete.get("username") or athlete.get("firstname") or ""
    update_ini_values(
        config_file,
        "strava",
        {
            "enable_sync": "true",
            "access_token": token_data.get("access_token", ""),
            "refresh_token": token_data.get("refresh_token", ""),
            "expires_at": token_data.get("expires_at", 0),
            "athlete_id": athlete.get("id", ""),
            "athlete_name": athlete_name,
        },
    )
    logger.info("[Strava] 授权成功，已绑定账号: %s", athlete_name or athlete.get("id", ""))
    return {
        "authorized": True,
        "athlete_id": str(athlete.get("id", "")),
        "athlete_name": athlete_name,
        "expires_at": token_data.get("expires_at", 0),
    }
