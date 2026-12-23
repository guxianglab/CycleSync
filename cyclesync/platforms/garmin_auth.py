"""Garmin Connect OAuth1/OAuth2 token authentication & browserless HTTP API client.

Implements the modern post-2026 community pattern:
1. One-time login in a real browser (bypasses Cloudflare TLS fingerprinting, CAPTCHA & MFA)
   to capture the SSO ticket (`ticket=ST-...`).
2. Exchange ticket -> OAuth1 token (HMAC-SHA1 signed, ~1 year lifetime) -> OAuth2 Bearer token.
3. Persist tokens to disk and silently auto-refresh OAuth2 for all future API calls
   (latest activity lookup + FIT/GPX/TCX upload) with NO browser popup required.

Zero new third-party dependencies: uses Python stdlib hmac/hashlib/base64 + lazy requests.
"""

import base64
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import time
import zipfile
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, urlencode

from cyclesync.errors import CycleSyncError, ErrorCode
from cyclesync.platforms.garmin import normalize_garmin_region
from cyclesync.state import (
    filter_pending_files,
    get_upload_state_file,
    load_json_state,
    record_uploaded_files,
    save_json_state,
)
from cyclesync.transform.fit_coord import cleanup_temp_file, get_strava_upload_path

logger = logging.getLogger(__name__)

OAUTH_CONSUMER_URL = "https://thegarth.s3.amazonaws.com/oauth_consumer.json"
GARMIN_MOBILE_USER_AGENT = "com.garmin.android.apps.connectmobile"
OAUTH2_REFRESH_MARGIN_SECONDS = 300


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


def _garmin_domain(region: str) -> str:
    return "garmin.cn" if normalize_garmin_region(region) == "cn" else "garmin.com"


def get_garmin_token_file(state_dir: str, region: str = "cn") -> str:
    norm = normalize_garmin_region(region)
    return os.path.join(state_dir, f"garmin_tokens_{norm}.json")


def get_garmin_consumer_cache_file(state_dir: str) -> str:
    return os.path.join(state_dir, "garmin_oauth_consumer.json")


def build_garmin_sso_embed_url(region: str = "cn") -> str:
    norm = normalize_garmin_region(region)
    domain = _garmin_domain(norm)
    sso = f"https://sso.{domain}/sso"
    embed = f"{sso}/embed"
    params = {
        "id": "gauth-widget",
        "embedWidget": "true",
        "gauthHost": sso,
        "clientId": "GarminConnect",
        "locale": "zh" if norm == "cn" else "en",
        "service": embed,
        "source": embed,
        "redirectAfterAccountLoginUrl": embed,
        "redirectAfterAccountCreationUrl": embed,
        "consumeServiceTicket": "false",
    }
    return f"{embed}?{urlencode(params)}"


def extract_ticket_from_text(raw: str) -> Optional[str]:
    """Extract a Garmin SSO ticket (ST-...) from a raw ticket, URL, or HTML snippet."""
    text = str(raw or "").strip()
    if not text:
        return None
    if re.fullmatch(r"ST-[A-Za-z0-9._-]+", text):
        return text
    match = re.search(r"[?&]ticket=(ST-[A-Za-z0-9._-]+)", text)
    if match:
        return match.group(1)
    match = re.search(r"\b(ST-[A-Za-z0-9._-]{10,})\b", text)
    if match:
        return match.group(1)
    return None


def _rfc3986_quote(value: str) -> str:
    return quote(str(value), safe="~-._")


def build_oauth1_auth_header(
    method: str,
    url: str,
    consumer_key: str,
    consumer_secret: str,
    *,
    query_params: Optional[Dict[str, str]] = None,
    body_params: Optional[Dict[str, str]] = None,
    token: Optional[str] = None,
    token_secret: Optional[str] = None,
    nonce: Optional[str] = None,
    timestamp: Optional[str] = None,
) -> str:
    """Build an RFC 5849 OAuth 1.0 HMAC-SHA1 Authorization header using stdlib only."""
    oauth_params: Dict[str, str] = {
        "oauth_consumer_key": consumer_key,
        "oauth_nonce": nonce or secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": timestamp or str(int(time.time())),
        "oauth_version": "1.0",
    }
    if token:
        oauth_params["oauth_token"] = token

    all_params: List[Tuple[str, str]] = []
    for source in (query_params or {}, body_params or {}, oauth_params):
        for k, v in source.items():
            all_params.append((_rfc3986_quote(k), _rfc3986_quote(v)))
    all_params.sort()

    param_str = "&".join(f"{k}={v}" for k, v in all_params)
    base_string = "&".join(
        [
            method.upper(),
            _rfc3986_quote(url),
            _rfc3986_quote(param_str),
        ]
    )
    signing_key = f"{_rfc3986_quote(consumer_secret)}&{_rfc3986_quote(token_secret or '')}"
    digest = hmac.new(signing_key.encode("utf-8"), base_string.encode("utf-8"), hashlib.sha1).digest()
    signature = base64.b64encode(digest).decode("ascii")
    oauth_params["oauth_signature"] = signature

    header_parts = [f'{_rfc3986_quote(k)}="{_rfc3986_quote(v)}"' for k, v in sorted(oauth_params.items())]
    return "OAuth " + ", ".join(header_parts)


def fetch_oauth_consumer(state_dir: str, *, force_refresh: bool = False) -> Dict[str, str]:
    """Fetch Garmin OAuth1 consumer key/secret (cached locally under state_dir)."""
    cache_file = get_garmin_consumer_cache_file(state_dir)
    if not force_refresh:
        cached = load_json_state(cache_file)
        if cached.get("consumer_key") and cached.get("consumer_secret"):
            return cached

    resp = _requests().get(OAUTH_CONSUMER_URL, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    if not data.get("consumer_key") or not data.get("consumer_secret"):
        raise CycleSyncError(ErrorCode.PLATFORM_ERROR, "获取 Garmin OAuth consumer 凭据失败")
    save_json_state(data, cache_file)
    return data


def exchange_ticket_for_oauth1(ticket: str, region: str, consumer: Dict[str, str]) -> Dict[str, Any]:
    """Exchange a Garmin SSO ticket for a long-lived OAuth1 token."""
    domain = _garmin_domain(region)
    base_url = f"https://connectapi.{domain}/oauth-service/oauth/preauthorized"
    query = {
        "ticket": ticket,
        "login-url": f"https://sso.{domain}/sso/embed",
        "accepts-mfa-tokens": "true",
    }
    auth_header = build_oauth1_auth_header(
        "GET",
        base_url,
        consumer["consumer_key"],
        consumer["consumer_secret"],
        query_params=query,
    )
    resp = _requests().get(
        base_url,
        params=query,
        headers={
            "Authorization": auth_header,
            "User-Agent": GARMIN_MOBILE_USER_AGENT,
        },
        timeout=20,
    )
    if resp.status_code != 200:
        raise CycleSyncError(
            ErrorCode.AUTH_FAILED,
            f"Garmin ticket 换取 OAuth1 Token 失败 (HTTP {resp.status_code})",
            details={"status_code": resp.status_code, "body": resp.text[:300]},
        )
    parsed = parse_qs(resp.text)
    oauth_token = (parsed.get("oauth_token") or [""])[0]
    oauth_token_secret = (parsed.get("oauth_token_secret") or [""])[0]
    if not oauth_token or not oauth_token_secret:
        raise CycleSyncError(
            ErrorCode.AUTH_FAILED,
            "Garmin OAuth1 响应缺少 token 字段",
            details={"body": resp.text[:300]},
        )
    token_data: Dict[str, Any] = {
        "oauth_token": oauth_token,
        "oauth_token_secret": oauth_token_secret,
        "domain": domain,
    }
    mfa_token = (parsed.get("mfa_token") or [""])[0]
    if mfa_token:
        token_data["mfa_token"] = mfa_token
    return token_data


def exchange_oauth1_for_oauth2(oauth1: Dict[str, Any], region: str, consumer: Dict[str, str]) -> Dict[str, Any]:
    """Exchange a saved OAuth1 token for a fresh OAuth2 Bearer token."""
    domain = _garmin_domain(region)
    url = f"https://connectapi.{domain}/oauth-service/oauth/exchange/user/2.0"
    body_params: Dict[str, str] = {}
    if oauth1.get("mfa_token"):
        body_params["mfa_token"] = str(oauth1["mfa_token"])

    auth_header = build_oauth1_auth_header(
        "POST",
        url,
        consumer["consumer_key"],
        consumer["consumer_secret"],
        body_params=body_params,
        token=oauth1["oauth_token"],
        token_secret=oauth1["oauth_token_secret"],
    )
    resp = _requests().post(
        url,
        data=body_params if body_params else None,
        headers={
            "Authorization": auth_header,
            "User-Agent": GARMIN_MOBILE_USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
        },
        timeout=20,
    )
    if resp.status_code in (401, 403):
        raise CycleSyncError(
            ErrorCode.AUTH_EXPIRED,
            f"Garmin OAuth1 Token 已失效 (HTTP {resp.status_code})，请重新执行 `cyclesync garmin auth`",
            details={"status_code": resp.status_code, "region": region},
        )
    resp.raise_for_status()
    data = resp.json()
    now = int(time.time())
    expires_in = int(data.get("expires_in") or 3600)
    data["expires_at"] = now + expires_in
    if data.get("refresh_token_expires_in"):
        data["refresh_token_expires_at"] = now + int(data["refresh_token_expires_in"])
    return data


def has_garmin_tokens(state_dir: str, region: str = "cn") -> bool:
    token_file = get_garmin_token_file(state_dir, region)
    data = load_json_state(token_file)
    oauth1 = data.get("oauth1") or {}
    return bool(oauth1.get("oauth_token") and oauth1.get("oauth_token_secret"))


def get_garmin_token_status(state_dir: str, region: str = "cn") -> Dict[str, Any]:
    token_file = get_garmin_token_file(state_dir, region)
    data = load_json_state(token_file)
    oauth1 = data.get("oauth1") or {}
    oauth2 = data.get("oauth2") or {}
    now = int(time.time())
    expires_at = int(oauth2.get("expires_at") or 0)
    return {
        "token_file": token_file,
        "region": normalize_garmin_region(region),
        "has_oauth1": bool(oauth1.get("oauth_token") and oauth1.get("oauth_token_secret")),
        "oauth2_valid": bool(oauth2.get("access_token") and expires_at > now),
        "oauth2_expires_at": expires_at,
        "saved_at": data.get("saved_at"),
    }


def get_valid_garmin_access_token(state_dir: str, region: str = "cn") -> str:
    """Return a valid OAuth2 Bearer access token, auto-refreshing via OAuth1 if needed."""
    norm_region = normalize_garmin_region(region)
    token_file = get_garmin_token_file(state_dir, norm_region)
    data = load_json_state(token_file)
    oauth1 = data.get("oauth1") or {}
    oauth2 = data.get("oauth2") or {}

    if not (oauth1.get("oauth_token") and oauth1.get("oauth_token_secret")):
        raise CycleSyncError(
            ErrorCode.AUTH_REQUIRED,
            "尚未完成 Garmin OAuth 授权，请先运行 `cyclesync garmin auth`",
            details={"region": norm_region, "token_file": token_file},
        )

    now = int(time.time())
    if oauth2.get("access_token") and int(oauth2.get("expires_at") or 0) > now + OAUTH2_REFRESH_MARGIN_SECONDS:
        return str(oauth2["access_token"])

    logger.info("[Garmin API] OAuth2 token 缺失或即将过期，正在使用 OAuth1 自动刷新...")
    consumer = fetch_oauth_consumer(state_dir)
    new_oauth2 = exchange_oauth1_for_oauth2(oauth1, norm_region, consumer)
    data["oauth2"] = new_oauth2
    data["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    save_json_state(data, token_file)
    return str(new_oauth2["access_token"])


def save_garmin_tokens_from_ticket(state_dir: str, ticket: str, region: str = "cn") -> Dict[str, Any]:
    """Exchange a captured SSO ticket into OAuth1 + OAuth2 tokens and persist them."""
    norm_region = normalize_garmin_region(region)
    clean_ticket = extract_ticket_from_text(ticket)
    if not clean_ticket:
        raise CycleSyncError(ErrorCode.INVALID_ARGUMENT, "未能识别有效的 Garmin SSO ticket (ST-...)")

    consumer = fetch_oauth_consumer(state_dir)
    oauth1 = exchange_ticket_for_oauth1(clean_ticket, norm_region, consumer)
    oauth2 = exchange_oauth1_for_oauth2(oauth1, norm_region, consumer)

    token_file = get_garmin_token_file(state_dir, norm_region)
    payload = {
        "region": norm_region,
        "domain": _garmin_domain(norm_region),
        "oauth1": oauth1,
        "oauth2": oauth2,
        "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    save_json_state(payload, token_file)
    logger.info("[Garmin API] OAuth Token 已保存至: %s", token_file)
    return {
        "authorized": True,
        "region": norm_region,
        "token_file": token_file,
        "expires_at": oauth2.get("expires_at", 0),
    }


def run_garmin_browser_auth_flow(
    state_dir: str,
    *,
    region: str = "cn",
    ticket: Optional[str] = None,
    non_interactive: bool = False,
    headless: bool = False,
    timeout: int = 180,
) -> Dict[str, Any]:
    """Perform one-time real-browser Garmin SSO login to obtain persistent OAuth tokens."""
    norm_region = normalize_garmin_region(region)
    if ticket:
        return save_garmin_tokens_from_ticket(state_dir, ticket, region=norm_region)

    auth_url = build_garmin_sso_embed_url(norm_region)
    if non_interactive:
        raise CycleSyncError(
            ErrorCode.AUTH_REQUIRED,
            "非交互模式下无法弹出浏览器完成 Garmin 首次授权；请运行 `cyclesync garmin auth`（或传入 --ticket ST-...）",
            details={"region": norm_region, "auth_url": auth_url},
        )

    from cyclesync.browser import browser_session

    captured_ticket: Optional[str] = None
    with browser_session(headless=headless) as tab:
        logger.info("[Garmin Auth] 请在打开的浏览器窗口中完成 Garmin (%s) 登录（含验证码/2FA）...", norm_region)
        tab.get(auth_url)
        end_at = time.time() + timeout
        while time.time() < end_at:
            try:
                cur_url = getattr(tab, "url", "") or ""
                captured_ticket = extract_ticket_from_text(cur_url)
                if captured_ticket:
                    break
                html_text = getattr(tab, "html", "") or ""
                if "ticket=ST-" in html_text:
                    captured_ticket = extract_ticket_from_text(html_text)
                    if captured_ticket:
                        break
            except Exception:
                pass
            time.sleep(1)

    if not captured_ticket:
        raise CycleSyncError(
            ErrorCode.AUTH_FAILED,
            "Garmin 授权超时，未捕获到 SSO ticket",
            details={"region": norm_region},
        )

    return save_garmin_tokens_from_ticket(state_dir, captured_ticket, region=norm_region)


def get_latest_activity_garmin_api(state_dir: str, *, region: str = "cn") -> Optional[Dict[str, Any]]:
    """Fetch the latest activity from Garmin Connect via OAuth2 Bearer API (no browser)."""
    norm_region = normalize_garmin_region(region)
    domain = _garmin_domain(norm_region)
    access_token = get_valid_garmin_access_token(state_dir, norm_region)
    url = f"https://connectapi.{domain}/activitylist-service/activities/search/activities?start=0&limit=1"
    resp = _requests().get(
        url,
        headers={
            "Authorization": f"Bearer {access_token}",
            "User-Agent": GARMIN_MOBILE_USER_AGENT,
            "Accept": "application/json",
        },
        timeout=20,
    )
    resp.raise_for_status()
    items = resp.json()
    if not items or not isinstance(items, list):
        return None
    latest = items[0]
    time_str = latest.get("startTimeLocal") or latest.get("startTimeGMT")
    if not time_str:
        return None
    latest_time = datetime.fromisoformat(str(time_str).replace("Z", "+00:00").replace(" ", "T")).replace(tzinfo=None)
    return {
        "platform": "garmin",
        "region": norm_region,
        "activity_date": latest_time.strftime("%Y-%m-%d %H:%M:%S"),
        "time_obj": latest_time,
        "activity_id": latest.get("activityId"),
        "name": latest.get("activityName", ""),
    }


def upload_files_to_garmin_api(
    valid_files: List[str],
    state_dir: str,
    *,
    region: str = "cn",
    gcj02_to_wgs84: Optional[bool] = None,
) -> Dict[str, Any]:
    """Upload FIT/GPX/TCX files directly via Garmin Connect HTTP API (no browser)."""
    norm_region = normalize_garmin_region(region)
    domain = _garmin_domain(norm_region)
    convert_coords = (norm_region == "global") if gcj02_to_wgs84 is None else bool(gcj02_to_wgs84)

    if not valid_files:
        return {"ok": True, "success": 0, "skipped": 0, "failed": 0, "items": [], "mode": "api"}

    upload_state_file = get_upload_state_file(state_dir, f"garmin_{norm_region}")
    upload_state = load_json_state(upload_state_file)
    pending_files, dup_files = filter_pending_files(valid_files, upload_state)

    success = 0
    skipped = len(dup_files)
    failed = 0
    items: List[Dict[str, Any]] = [
        {"file": os.path.basename(fp), "status": "skipped", "reason": "local_dedup"}
        for fp in dup_files
    ]
    if dup_files:
        logger.info("[Garmin API] 本地去重跳过 %d 个重复文件", len(dup_files))

    if not pending_files:
        return {
            "ok": True,
            "success": 0,
            "skipped": skipped,
            "failed": 0,
            "items": items,
            "mode": "api",
        }

    access_token = get_valid_garmin_access_token(state_dir, norm_region)

    for file_path in pending_files:
        upload_path = file_path
        filename = os.path.basename(file_path)
        ext = os.path.splitext(filename)[1].lower().lstrip(".") or "fit"
        if ext not in ("fit", "gpx", "tcx"):
            ext = "fit"
        url = f"https://connectapi.{domain}/upload-service/upload/.{ext}"
        try:
            if convert_coords and ext == "fit":
                upload_path = get_strava_upload_path(file_path, enable_conversion=True)

            logger.info("[Garmin API] 上传: %s -> %s", filename, domain)
            with open(upload_path, "rb") as f:
                resp = _requests().post(
                    url,
                    headers={
                        "Authorization": f"Bearer {access_token}",
                        "User-Agent": GARMIN_MOBILE_USER_AGENT,
                    },
                    files={"file": (filename, f, "application/octet-stream")},
                    timeout=60,
                )

            if resp.status_code == 409:
                record_uploaded_files(upload_state, upload_state_file, [file_path], note="duplicate acknowledged by garmin")
                skipped += 1
                items.append({"file": filename, "status": "skipped", "reason": "remote_duplicate"})
                continue

            if resp.status_code not in (200, 201, 202):
                failed += 1
                items.append({"file": filename, "status": "failed", "status_code": resp.status_code, "error": resp.text[:200]})
                continue

            body = resp.json() if resp.text else {}
            detailed = (body.get("detailedImportResult") or {}) if isinstance(body, dict) else {}
            failures = detailed.get("failures") or []
            if failures:
                first_msg = str((failures[0].get("messages") or [{}])[0].get("content", ""))
                if "duplicate" in first_msg.lower() or "already exists" in first_msg.lower():
                    record_uploaded_files(upload_state, upload_state_file, [file_path], note="duplicate acknowledged by garmin")
                    skipped += 1
                    items.append({"file": filename, "status": "skipped", "reason": "remote_duplicate"})
                else:
                    failed += 1
                    items.append({"file": filename, "status": "failed", "error": first_msg})
            else:
                record_uploaded_files(upload_state, upload_state_file, [file_path])
                success += 1
                items.append({"file": filename, "status": "uploaded"})
        except Exception as exc:
            failed += 1
            logger.error("[Garmin API] 上传失败 %s: %s", filename, exc)
            items.append({"file": filename, "status": "failed", "error": str(exc)})
        finally:
            if upload_path != file_path:
                cleanup_temp_file(upload_path, file_path)

    return {
        "ok": failed == 0,
        "success": success,
        "skipped": skipped,
        "failed": failed,
        "items": items,
        "mode": "api",
    }


def get_garmin_download_state_file(state_dir: str, region: str = "global") -> str:
    norm = normalize_garmin_region(region)
    return os.path.join(state_dir, f"garmin_download_state_{norm}.json")


def parse_garmin_activity_time(activity: Any) -> Optional[datetime]:
    """Parse local start datetime from a Garmin Connect activity dict."""
    if not isinstance(activity, dict):
        return None
    time_str = activity.get("startTimeLocal") or activity.get("startTimeGMT") or activity.get("activity_time")
    if not time_str:
        return None
    try:
        return datetime.fromisoformat(str(time_str).replace("Z", "+00:00").replace(" ", "T")).replace(tzinfo=None)
    except Exception:
        return None


def fetch_activities_garmin_api(
    state_dir: str,
    *,
    region: str = "global",
    latest_sync_activity: Optional[Dict[str, Any]] = None,
    limit: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Paginate Garmin Connect activities via OAuth2 Bearer API, stopping at benchmark_time."""
    norm_region = normalize_garmin_region(region)
    domain = _garmin_domain(norm_region)
    access_token = get_valid_garmin_access_token(state_dir, norm_region)
    benchmark_time = latest_sync_activity.get("time_obj") if latest_sync_activity else None

    headers = {
        "Authorization": f"Bearer {access_token}",
        "User-Agent": GARMIN_MOBILE_USER_AGENT,
        "Accept": "application/json",
    }

    start = 0
    page_size = 20
    collected: List[Dict[str, Any]] = []

    while True:
        url = f"https://connectapi.{domain}/activitylist-service/activities/search/activities?start={start}&limit={page_size}"
        resp = _requests().get(url, headers=headers, timeout=20)
        resp.raise_for_status()
        items = resp.json()
        if not items or not isinstance(items, list):
            break

        stop_paging = False
        for act in items:
            if not isinstance(act, dict):
                continue
            dt = parse_garmin_activity_time(act)
            if benchmark_time and dt and dt <= benchmark_time:
                stop_paging = True
                continue
            collected.append(act)
            if limit and len(collected) >= limit:
                stop_paging = True
                break

        logger.info("[Garmin API] 拉取start=%d，本页 %d 条，累计待处理 %d 条", start, len(items), len(collected))
        if stop_paging or len(items) < page_size:
            break
        start += len(items)

    return collected


def _extract_fit_from_garmin_bytes(raw_bytes: bytes, fallback_name: str) -> Tuple[str, bytes]:
    """Extract the first .fit file from a Garmin download zip payload, or return raw bytes."""
    if raw_bytes[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            names = [n for n in zf.namelist() if not n.endswith("/")]
            fit_names = [n for n in names if n.lower().endswith(".fit")]
            chosen = fit_names[0] if fit_names else (names[0] if names else "")
            if chosen:
                return os.path.basename(chosen), zf.read(chosen)
    return fallback_name, raw_bytes


def download_fit_file_garmin_api(
    activity: Dict[str, Any],
    state: Dict[str, Any],
    *,
    storage_dir: str,
    state_file: str,
    state_dir: str,
    region: str = "global",
) -> Optional[str]:
    """Download an activity's original FIT file via Garmin Connect API and update state."""
    activity_id = str(activity.get("activityId") or activity.get("id") or "").strip()
    if not activity_id:
        return None

    os.makedirs(storage_dir, exist_ok=True)
    existing = state.get(activity_id)
    if isinstance(existing, dict) and existing.get("downloaded"):
        saved_name = existing.get("filename") or ""
        saved_path = os.path.join(storage_dir, saved_name) if saved_name else ""
        if saved_path and os.path.isfile(saved_path) and os.path.getsize(saved_path) > 0:
            logger.info("[Garmin API] 跳过已下载活动: %s (%s)", activity_id, saved_name)
            return saved_path

    norm_region = normalize_garmin_region(region)
    domain = _garmin_domain(norm_region)
    access_token = get_valid_garmin_access_token(state_dir, norm_region)
    url = f"https://connectapi.{domain}/download-service/files/activity/{activity_id}"

    resp = _requests().get(
        url,
        headers={
            "Authorization": f"Bearer {access_token}",
            "User-Agent": GARMIN_MOBILE_USER_AGENT,
        },
        timeout=60,
    )
    resp.raise_for_status()

    dt = parse_garmin_activity_time(activity)
    time_prefix = dt.strftime("%Y%m%d_%H%M%S") if dt else "activity"
    fallback_name = f"garmin_{time_prefix}_{activity_id}.fit"
    inner_name, content = _extract_fit_from_garmin_bytes(resp.content, fallback_name)
    out_name = fallback_name if not inner_name.lower().endswith(".fit") else f"garmin_{time_prefix}_{activity_id}.fit"
    out_path = os.path.join(storage_dir, out_name)

    with open(out_path, "wb") as f:
        f.write(content)

    state[activity_id] = {
        "downloaded": True,
        "filename": out_name,
        "activity_id": activity_id,
        "activity_time": dt.strftime("%Y-%m-%d %H:%M:%S") if dt else "",
        "downloaded_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "name": str(activity.get("activityName") or ""),
    }
    save_json_state(state, state_file)
    logger.info("[Garmin API] 下载完成: %s (%d bytes)", out_name, len(content))
    return out_path
