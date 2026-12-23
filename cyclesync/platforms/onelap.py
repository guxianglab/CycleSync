"""OneLap (顽鹿) platform adapter: unified signing, browser login, download, and upload."""

import base64
import hashlib
import json
import logging
import os
import random
import re
import string
import time
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.parse import unquote, urlparse

from cyclesync.errors import CycleSyncError, ErrorCode
from cyclesync.platforms.common import create_retry_session
from cyclesync.state import load_json_state, save_json_state, update_onelap_download_state

logger = logging.getLogger(__name__)

ONELAP_BASE_WEB_URL = "https://www.onelap.cn"
ONELAP_BASE_APP_URL = "https://u.onelap.cn"
ONELAP_RECORD_PAGE_URL = f"{ONELAP_BASE_APP_URL}/recordPage"
ONELAP_LIST_API = f"{ONELAP_BASE_APP_URL}/api/otm/ride_record/list"
ONELAP_DETAIL_API = f"{ONELAP_BASE_APP_URL}/api/otm/ride_record/analysis/{{record_id}}"
ONELAP_DOWNLOAD_API = f"{ONELAP_BASE_APP_URL}/api/otm/ride_record/analysis/fit_content/{{fit_key}}"
ONELAP_UPLOAD_API = f"{ONELAP_BASE_APP_URL}/api/otm/ride_record/upload/fit"
ONELAP_SIGN_KEY = "fe9f8382418fcdeb136461cac6acae7b"
ONELAP_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"
)


# ---------------------------------------------------------------------------
# OneLap API signing (single source of truth for forward & reverse sync)
# ---------------------------------------------------------------------------


def rand_nonce(length: int = 16) -> str:
    chars = string.ascii_letters + string.digits
    return "".join(random.choice(chars) for _ in range(length))


def replace_empty_with_none(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: replace_empty_with_none(v) for k, v in value.items()}
    if isinstance(value, list):
        return [replace_empty_with_none(v) for v in value]
    if value == "":
        return None
    return value


def process_sign_params(params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for key, value in (params or {}).items():
        if isinstance(value, list):
            if value and isinstance(value[0], dict):
                result[key] = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            else:
                result[key] = ",".join(str(v) for v in value)
        elif isinstance(value, dict):
            result[key] = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        else:
            result[key] = value
    return result


def generate_onelap_sign_headers(
    params: Optional[Dict[str, Any]],
    *,
    nonce: Optional[str] = None,
    timestamp: Optional[str] = None,
) -> Dict[str, str]:
    nonce = nonce or rand_nonce(16)
    timestamp = timestamp or str(int(time.time()))
    normalized = process_sign_params(replace_empty_with_none(params or {}))
    all_params = {**normalized, "nonce": nonce, "timestamp": timestamp}
    parts = []
    for key in sorted(all_params.keys()):
        value = all_params[key]
        if value is not None:
            parts.append(f"{key}={value}")
    string_to_sign = "&".join(parts) + f"&key={ONELAP_SIGN_KEY}"
    sign = hashlib.md5(string_to_sign.encode("utf-8")).hexdigest()
    return {"nonce": nonce, "timestamp": timestamp, "sign": sign}


# ---------------------------------------------------------------------------
# Browser login & auth context
# ---------------------------------------------------------------------------


def get_onelap_auth_context(tab) -> Dict[str, Any]:
    token = tab.run_js("return localStorage.getItem('token');")
    user_info_raw = tab.run_js("return localStorage.getItem('userInfo');")
    user_info = None
    if user_info_raw:
        try:
            user_info = json.loads(user_info_raw)
        except Exception:
            user_info = None

    if not token and isinstance(user_info, list) and user_info and isinstance(user_info[0], dict):
        token = user_info[0].get("token")
    if not token and isinstance(user_info, dict):
        token = user_info.get("token")

    cookies = {}
    for cookie in tab.cookies():
        cookies[cookie["name"]] = cookie["value"]

    return {"token": token or "", "cookies": cookies, "user_info": user_info}


def wait_for_onelap_login_result(tab, timeout: int = 90) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        auth_context = get_onelap_auth_context(tab)
        if auth_context.get("token"):
            return True
        current_url = tab.url or ""
        if "u.onelap.cn" in current_url and "login.html" not in current_url and "/login" not in current_url:
            return True
        try:
            user_info = tab.run_js("return localStorage.getItem('userInfo');")
            if user_info:
                return True
        except Exception:
            pass
        time.sleep(1)
    return False


def get_onelap_auth_file(state_dir: str) -> str:
    return os.path.join(state_dir, "onelap_auth.json")


def load_onelap_auth_context(state_dir: str) -> Optional[Dict[str, Any]]:
    """Load persisted OneLap token/cookies if present."""
    if not state_dir:
        return None
    data = load_json_state(get_onelap_auth_file(state_dir))
    token = str(data.get("token") or "").strip()
    if not token:
        return None
    return {
        "token": token,
        "cookies": data.get("cookies") if isinstance(data.get("cookies"), dict) else {},
        "user_info": data.get("user_info"),
        "saved_at": data.get("saved_at"),
    }


def save_onelap_auth_context(state_dir: str, auth_context: Dict[str, Any]) -> str:
    """Persist OneLap token/cookies for browserless reuse across runs."""
    auth_file = get_onelap_auth_file(state_dir)
    payload = {
        "token": str((auth_context or {}).get("token") or "").strip(),
        "cookies": (auth_context or {}).get("cookies") or {},
        "user_info": (auth_context or {}).get("user_info"),
        "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    save_json_state(payload, auth_file)
    logger.info("[OneLap] 登录态 Token 已保存至: %s", auth_file)
    return auth_file


def is_onelap_token_valid(session, auth_context: Dict[str, Any]) -> bool:
    """Probe OneLap list API (limit=1) to verify a cached token/cookie context is still valid."""
    token = str((auth_context or {}).get("token") or "").strip()
    if not token:
        return False
    try:
        build_onelap_api_session(token, (auth_context or {}).get("cookies") or {}, session=session)
        payload = {"page": 1, "limit": 1}
        headers = generate_onelap_sign_headers(payload)
        resp = session.post(ONELAP_LIST_API, json=payload, headers=headers, timeout=15)
        if resp.status_code in (401, 403):
            return False
        if resp.status_code != 200:
            return False
        data = resp.json()
        if not isinstance(data, dict):
            return False
        code = data.get("code")
        if code in (401, 403, -1):
            return False
        msg = str(data.get("msg") or data.get("message") or "").lower()
        if any(k in msg for k in ("未登录", "过期", "invalid token", "unauthorized", "token")):
            return False
        return isinstance(data.get("data"), dict)
    except Exception as exc:
        logger.debug("[OneLap] 探测缓存 token 有效性失败: %s", exc)
        return False


def login_onelap_browser(
    tab,
    account: str,
    password: str,
    *,
    non_interactive: bool = False,
    timeout: Optional[int] = None,
    state_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """使用浏览器标签页登录顽鹿账号，并返回 token/cookies 上下文。"""
    logger.info("使用浏览器登录顽鹿账号")
    wait_timeout = timeout if timeout is not None else (20 if non_interactive else 90)

    try:
        logger.info("正在访问顽鹿记录页检查登录态...")
        tab.get(ONELAP_RECORD_PAGE_URL)
        time.sleep(2)
        existing = get_onelap_auth_context(tab)
        if existing.get("token") and "/login" not in (tab.url or ""):
            logger.info("顽鹿浏览器已处于登录态，直接复用 token（长度: %d）", len(existing["token"]))
            if state_dir:
                save_onelap_auth_context(state_dir, existing)
            return existing

        logger.info("正在访问顽鹿登录页面...")
        tab.get(f"{ONELAP_BASE_APP_URL}/login")
        time.sleep(3)

        username_input = (
            tab.ele("@@placeholder=账号 / 手机号 / 邮箱", timeout=3)
            or tab.ele("@type=text", timeout=2)
            or tab.ele(".from1 login_1", timeout=2)
        )
        if not username_input:
            raise CycleSyncError(ErrorCode.AUTH_FAILED, "未找到顽鹿用户名输入框")
        username_input.clear()
        username_input.input(account)

        password_input = (
            tab.ele("@@placeholder=请输入密码", timeout=3)
            or tab.ele("@@data-role=password", timeout=2)
            or tab.ele(".from1 login_password ", timeout=2)
            or tab.ele("@type=password", timeout=2)
        )
        if not password_input:
            raise CycleSyncError(ErrorCode.AUTH_FAILED, "未找到顽鹿密码输入框")
        password_input.clear()
        password_input.input(password)

        login_btn = (
            tab.ele("@@data-role=submit-login", timeout=3)
            or tab.ele("@class=btn-primary", timeout=2)
            or tab.ele(".from_yellow_btn", timeout=2)
        )
        if not login_btn:
            raise CycleSyncError(ErrorCode.AUTH_FAILED, "未找到顽鹿登录按钮")
        login_btn.click()
        logger.info("已点击顽鹿登录按钮")
        if not non_interactive:
            logger.info("如果出现验证码/二次确认，请在浏览器中手动完成")

        if not wait_for_onelap_login_result(tab, timeout=wait_timeout):
            code = ErrorCode.CAPTCHA_REQUIRED if non_interactive else ErrorCode.AUTH_FAILED
            raise CycleSyncError(
                code,
                f"顽鹿登录失败或需要验证码确认，当前URL: {tab.url}",
                details={"platform": "onelap", "url": tab.url, "non_interactive": non_interactive},
            )

        auth_context = get_onelap_auth_context(tab)
        if not auth_context.get("token"):
            raise CycleSyncError(
                ErrorCode.AUTH_FAILED,
                "顽鹿登录后未能从 localStorage 读取 token",
                details={"platform": "onelap", "url": tab.url},
            )

        logger.info("顽鹿登录成功，token长度: %d", len(auth_context["token"]))
        if state_dir:
            save_onelap_auth_context(state_dir, auth_context)
        return auth_context

    except CycleSyncError:
        raise
    except Exception as exc:
        logger.error("顽鹿浏览器登录失败: %s", exc)
        raise CycleSyncError(
            ErrorCode.AUTH_FAILED,
            f"顽鹿浏览器登录失败: {exc}",
            details={"platform": "onelap"},
        ) from exc


def build_onelap_api_session(token: str, cookies_dict: Optional[Dict[str, str]], session=None, referer: str = ONELAP_RECORD_PAGE_URL):
    session = session or create_retry_session()
    session.headers.update(
        {
            "User-Agent": ONELAP_USER_AGENT,
            "Authorization": token,
            "Origin": ONELAP_BASE_APP_URL,
            "Referer": referer,
        }
    )
    if cookies_dict:
        session.cookies.update(cookies_dict)
    return session


# ---------------------------------------------------------------------------
# Activity parsing & download
# ---------------------------------------------------------------------------


def get_onelap_record_id(activity: Dict[str, Any]) -> str:
    return str(activity.get("_id") or activity.get("id") or activity.get("record_id") or "").strip()


def parse_onelap_activity_time(activity: Any) -> Optional[datetime]:
    candidates = []
    if isinstance(activity, dict):
        candidates.extend(
            [
                activity.get("activity_time"),
                activity.get("start_riding_time"),
                activity.get("startTime"),
                activity.get("created_at"),
                activity.get("updated_at"),
                activity.get("date"),
            ]
        )

    def parse_candidate(value: Any) -> Optional[datetime]:
        if isinstance(value, (int, float)):
            if value <= 0:
                return None
            timestamp = value / 1000 if value > 10**11 else value
            dt = datetime.fromtimestamp(timestamp)
            return dt if dt.year >= 2000 else None
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
                try:
                    dt = datetime.strptime(text, fmt)
                    return dt if dt.year >= 2000 else None
                except Exception:
                    pass
            try:
                dt = datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
                return dt if dt.year >= 2000 else None
            except Exception:
                return None
        return None

    for candidate in candidates:
        parsed = parse_candidate(candidate)
        if parsed:
            return parsed
    return None


def extract_onelap_fit_key(detail_data: Any, record: Any) -> str:
    candidates = []

    def add_candidate(value: Any, priority: int) -> None:
        if value is None:
            return
        text = str(value).strip()
        if text:
            candidates.append((priority, text))

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                key_lower = str(key).lower()
                if key_lower in {"fiturl", "fit_url"}:
                    add_candidate(item, 0)
                elif key_lower in {"fit", "fitkey", "filekey", "file_key"}:
                    add_candidate(item, 1)
                elif key_lower in {"url", "path"}:
                    add_candidate(item, 2)
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(record)
    walk(detail_data)

    seen = set()
    for _, value in sorted(candidates, key=lambda item: item[0]):
        if value in seen:
            continue
        seen.add(value)
        return value
    return ""


def build_onelap_fit_download_candidates(fit_url: str) -> List[str]:
    candidates: List[str] = []
    seen = set()

    def add_candidate(value: Any) -> None:
        if value is None:
            return
        text = str(value).strip()
        if not text or text in seen:
            return
        seen.add(text)
        candidates.append(text)

    add_candidate(fit_url)
    add_candidate(unquote(fit_url))

    if fit_url.startswith("http://") or fit_url.startswith("https://"):
        parsed = urlparse(fit_url)
        add_candidate(parsed.path)
        if parsed.path:
            add_candidate(parsed.path.rsplit("/", 1)[-1])
    elif "/" in fit_url:
        add_candidate(fit_url.rsplit("/", 1)[-1])

    return candidates


def fetch_onelap_record_detail(session, record_id: str) -> Dict[str, Any]:
    response = session.get(ONELAP_DETAIL_API.format(record_id=record_id), timeout=30)
    response.raise_for_status()
    return response.json()


def fetch_activities(
    session,
    auth_context: Dict[str, Any],
    latest_sync_activity: Optional[Dict[str, Any]] = None,
    *,
    limit: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """分页获取 OneLap 活动列表，触及基准时间后停止翻页。"""
    logger.info("获取 OneLap 活动列表数据")

    cookies_dict = (auth_context or {}).get("cookies") or {}
    token = str((auth_context or {}).get("token") or "").strip()
    if cookies_dict:
        session.cookies.update(cookies_dict)
    session.headers.update(
        {
            "User-Agent": ONELAP_USER_AGENT,
            "Origin": ONELAP_BASE_APP_URL,
            "Referer": ONELAP_RECORD_PAGE_URL,
        }
    )
    if token:
        session.headers["Authorization"] = token

    benchmark_time = latest_sync_activity.get("time_obj") if latest_sync_activity else None
    page = 1
    page_size = 20
    collected: List[Dict[str, Any]] = []

    while True:
        payload = {"page": page, "limit": page_size}
        headers = generate_onelap_sign_headers(payload)
        response = session.post(ONELAP_LIST_API, json=payload, headers=headers, timeout=30)
        response.raise_for_status()
        data = response.json()
        page_data = (data.get("data") or {}) if isinstance(data, dict) else {}
        items = page_data.get("list") or []

        if not items:
            break

        stop_paging = False
        for activity in items:
            if benchmark_time:
                activity_time = parse_onelap_activity_time(activity)
                if activity_time and activity_time <= benchmark_time:
                    stop_paging = True
                    continue
            collected.append(activity)
            if limit and len(collected) >= limit:
                stop_paging = True
                break

        logger.info("[OneLap] 第 %d 页获取 %d 条，待处理累计 %d 条", page, len(items), len(collected))

        total = int(page_data.get("total") or 0)
        total_pages = int(page_data.get("pages") or 0)
        if stop_paging:
            logger.info("[OneLap] 已触及同步基准或数量上限，停止继续翻页")
            break
        if total_pages and page >= total_pages:
            break
        if total and page * page_size >= total:
            break
        page += 1
        time.sleep(0.2)

    if benchmark_time:
        logger.info("筛选到 %d 个比基准时间更新的 OneLap 活动", len(collected))
    else:
        logger.info("没有同步基准记录，返回 %d 个 OneLap 活动", len(collected))
    return collected


def infer_onelap_filename(activity: Dict[str, Any], response, record_id: str) -> str:
    content_disposition = (
        response.headers.get("Content-Disposition")
        or response.headers.get("content-disposition")
        or ""
    )
    if content_disposition:
        match = re.search(
            r"filename\*=UTF-8''([^;]+)|filename=\"?([^\";]+)\"?",
            content_disposition,
            flags=re.IGNORECASE,
        )
        if match:
            filename = unquote(match.group(1) or match.group(2))
            if filename:
                safe_name = re.sub(r'[<>:"/\\|?*]+', "_", filename).strip().strip(".")
                return safe_name if safe_name.lower().endswith(".fit") else f"{safe_name}.fit"

    name = activity.get("name") or activity.get("start_riding_time") or record_id or "activity"
    safe_name = re.sub(r'[<>:"/\\|?*]+', "_", str(name)).strip().strip(".")
    return safe_name if safe_name.lower().endswith(".fit") else f"{safe_name}.fit"


def download_fit_file(
    session,
    activity: Dict[str, Any],
    state: Dict[str, Any],
    *,
    storage_dir: str,
    state_file: str,
) -> Optional[str]:
    """下载单个 OneLap FIT 文件，带状态去重与 .part 原子写入保护。"""
    os.makedirs(storage_dir, exist_ok=True)

    record_id = get_onelap_record_id(activity)
    if not record_id:
        logger.warning("[OneLap] 跳过无 record_id 的活动")
        return None

    state_item = state.get(record_id) or {}
    existing_name = state_item.get("filename") or ""
    if existing_name:
        existing_path = os.path.join(storage_dir, existing_name)
        if state_item.get("downloaded") and os.path.exists(existing_path) and os.path.getsize(existing_path) > 0:
            logger.info("[OneLap] 已在状态中标记且文件存在，跳过下载: %s", existing_name)
            return existing_path

    detail_data = fetch_onelap_record_detail(session, record_id)
    fit_url = extract_onelap_fit_key(detail_data, activity)
    if not fit_url:
        raise CycleSyncError(
            ErrorCode.DOWNLOAD_FAILED,
            f"未找到活动 {record_id} 的 fitUrl",
            details={"record_id": record_id},
        )

    response = None
    last_error = None
    used_fit_key_source = ""
    for fit_key_source in build_onelap_fit_download_candidates(fit_url):
        fit_key = base64.b64encode(fit_key_source.encode("utf-8")).decode("ascii")
        try:
            response = session.get(ONELAP_DOWNLOAD_API.format(fit_key=fit_key), timeout=60, stream=True)
            response.raise_for_status()
            used_fit_key_source = fit_key_source
            break
        except Exception as exc:
            last_error = exc
            logger.warning("[OneLap] 下载参数失败，尝试下一个候选: %s (%s)", fit_key_source, exc)
            try:
                if response is not None:
                    response.close()
            except Exception:
                pass
            response = None

    if response is None:
        raise CycleSyncError(
            ErrorCode.DOWNLOAD_FAILED,
            f"活动 {record_id} 下载失败，fitUrl={fit_url}，最后错误: {last_error}",
            details={"record_id": record_id, "fit_url": fit_url},
        )

    filename = infer_onelap_filename(activity, response, record_id)
    final_path = os.path.join(storage_dir, filename)
    part_path = f"{final_path}.part"
    act_time = parse_onelap_activity_time(activity)

    if os.path.exists(final_path) and os.path.getsize(final_path) > 0:
        logger.info("[OneLap] 文件已存在，跳过下载: %s", filename)
        update_onelap_download_state(state, record_id, activity, filename, fit_url, activity_time=act_time, downloaded=True)
        save_json_state(state, state_file)
        response.close()
        return final_path

    if os.path.exists(part_path):
        os.remove(part_path)

    logger.info("[OneLap] 开始下载: %s (源: %s)", filename, used_fit_key_source)
    try:
        with open(part_path, "wb") as f:
            for chunk in response.iter_content(chunk_size=8192):
                if chunk:
                    f.write(chunk)
        os.replace(part_path, final_path)
    except Exception:
        if os.path.exists(part_path):
            os.remove(part_path)
        raise
    finally:
        response.close()

    update_onelap_download_state(state, record_id, activity, filename, fit_url, activity_time=act_time, downloaded=True)
    save_json_state(state, state_file)
    logger.info("[OneLap] 文件下载完成: %s", final_path)
    return final_path


# ---------------------------------------------------------------------------
# OneLapClient (used by reverse sync iGPSport -> OneLap)
# ---------------------------------------------------------------------------


class OneLapClient:
    """OneLap 平台客户端（支持反向同步查询最新时间与直传 FIT 文件）。"""

    def __init__(self, username: str, password: str, tab=None, owns_tab: bool = True, headless: bool = True, non_interactive: bool = False):
        self.username = username
        self.password = password
        self.tab = tab
        self.owns_tab = owns_tab
        self.headless = headless
        self.non_interactive = non_interactive
        self.auth_context: Optional[Dict[str, Any]] = None

    def login(self) -> bool:
        if self.tab:
            logger.info("[OneLap] 复用已有浏览器实例")
            self.auth_context = get_onelap_auth_context(self.tab)
            if self.auth_context.get("token"):
                return True
            try:
                self.tab.get(f"{ONELAP_BASE_APP_URL}/analysis")
                time.sleep(3)
            except Exception:
                pass
            self.auth_context = get_onelap_auth_context(self.tab)
            if self.auth_context.get("token"):
                return True
            try:
                self.auth_context = login_onelap_browser(
                    self.tab,
                    self.username,
                    self.password,
                    non_interactive=self.non_interactive,
                )
                return bool(self.auth_context.get("token"))
            except Exception as exc:
                logger.error("[OneLap] 复用浏览器重新登录失败: %s", exc)
                return False

        from cyclesync.browser import create_browser_page

        try:
            self.tab = create_browser_page(headless=self.headless)
            self.owns_tab = True
        except Exception as exc:
            logger.error("[OneLap] 浏览器启动失败: %s", exc)
            return False

        try:
            self.auth_context = login_onelap_browser(
                self.tab,
                self.username,
                self.password,
                non_interactive=self.non_interactive,
            )
            return bool(self.auth_context.get("token"))
        except Exception as exc:
            logger.error("[OneLap] 登录失败: %s", exc)
            return False

    def _create_api_session(self):
        if not self.tab:
            raise RuntimeError("OneLap 浏览器未初始化")
        self.auth_context = get_onelap_auth_context(self.tab)
        token = str((self.auth_context or {}).get("token") or "").strip()
        cookies = (self.auth_context or {}).get("cookies") or {}
        if not token:
            try:
                self.tab.get(f"{ONELAP_BASE_APP_URL}/analysis")
                time.sleep(3)
            except Exception:
                pass
            self.auth_context = get_onelap_auth_context(self.tab)
            token = str((self.auth_context or {}).get("token") or "").strip()
            cookies = (self.auth_context or {}).get("cookies") or {}
        if not token:
            raise RuntimeError("未获取到 OneLap token")
        return build_onelap_api_session(token, cookies, referer=f"{ONELAP_BASE_APP_URL}/analysis")

    def get_latest_activity_time(self) -> Optional[datetime]:
        if not self.tab:
            logger.error("[OneLap] 未登录")
            return None
        logger.info("[OneLap] 获取最新记录时间...")
        try:
            session = self._create_api_session()
            try:
                payload = {"page": 1, "limit": 1}
                headers = generate_onelap_sign_headers(payload)
                response = session.post(ONELAP_LIST_API, json=payload, headers=headers, timeout=30)
                response.raise_for_status()
                data = response.json()
            finally:
                session.close()

            page_data = (data.get("data") or {}) if isinstance(data, dict) else {}
            items = page_data.get("list") or []
            if not items:
                logger.info("[OneLap] 当前无记录")
                return None

            latest_time = parse_onelap_activity_time(items[0])
            if latest_time:
                logger.info("[OneLap] 最新记录时间: %s", latest_time.strftime("%Y-%m-%d %H:%M:%S"))
            return latest_time
        except Exception as exc:
            logger.error("[OneLap] 获取最新时间异常: %s", exc)
            return None

    def _count_activities_with_time(self, expected_time: Optional[datetime], max_pages: int = 5, page_size: int = 20) -> int:
        if not expected_time:
            return 0
        session = self._create_api_session()
        try:
            matched = 0
            for page in range(1, max_pages + 1):
                payload = {"page": page, "limit": page_size}
                headers = generate_onelap_sign_headers(payload)
                response = session.post(ONELAP_LIST_API, json=payload, headers=headers, timeout=30)
                response.raise_for_status()
                data = response.json()
                page_data = (data.get("data") or {}) if isinstance(data, dict) else {}
                items = page_data.get("list") or []
                if not items:
                    break
                for activity in items:
                    if parse_onelap_activity_time(activity) == expected_time:
                        matched += 1
                if len(items) < page_size:
                    break
            return matched
        finally:
            session.close()

    def _wait_for_uploaded_activity(self, expected_time: Optional[datetime], baseline_count: int = 0, timeout: int = 120, interval: int = 5) -> bool:
        if not expected_time:
            return False
        end_time = time.time() + timeout
        while time.time() < end_time:
            try:
                current_count = self._count_activities_with_time(expected_time)
            except Exception as exc:
                logger.warning("[OneLap] 上传结果校验查询失败: %s", exc)
                time.sleep(interval)
                continue
            if current_count > baseline_count:
                logger.info(
                    "[OneLap] 已确认活动入库: %s (%d -> %d)",
                    expected_time.strftime("%Y-%m-%d %H:%M:%S"),
                    baseline_count,
                    current_count,
                )
                return True
            time.sleep(interval)
        return False

    def _direct_upload_file(self, file_path: str) -> bool:
        session = self._create_api_session()
        try:
            filename = os.path.basename(file_path)
            with open(file_path, "rb") as f:
                response = session.post(
                    ONELAP_UPLOAD_API,
                    files={"jilu0": (filename, f, "application/octet-stream")},
                    timeout=120,
                )
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise RuntimeError(f"上传返回异常: {response.text[:500]}")
            if data.get("code") != 200:
                raise RuntimeError(f"上传失败: code={data.get('code')} message={data.get('message')}")
            payload = data.get("data") or {}
            failed_count = int(payload.get("failed_count") or 0)
            success_count = int(payload.get("success_count") or 0)
            if failed_count > 0 or success_count <= 0:
                raise RuntimeError(f"上传未成功入队: {json.dumps(data, ensure_ascii=False)}")
            logger.info("[OneLap] 直传接口返回成功: success_count=%d", success_count)
            return True
        finally:
            session.close()

    def upload_file(self, file_path: str, expected_time: Optional[datetime] = None) -> bool:
        if not self.tab:
            return False
        try:
            baseline_count = 0
            if expected_time:
                baseline_count = self._count_activities_with_time(expected_time)
            self._direct_upload_file(file_path)
            if expected_time:
                return self._wait_for_uploaded_activity(expected_time, baseline_count=baseline_count, timeout=120, interval=5)
            time.sleep(3)
            return True
        except Exception as exc:
            logger.error("[OneLap] 上传失败: %s", exc)
            return False

    def close(self) -> None:
        if self.tab and self.owns_tab:
            try:
                self.tab.close()
            except Exception:
                pass


def upload_files_to_onelap_api(
    valid_files: List[str],
    auth_context: Dict[str, Any],
) -> Dict[str, Any]:
    """Upload FIT files directly to OneLap via HTTP API using a valid token/cookies context."""
    token = str((auth_context or {}).get("token") or "").strip()
    if not token:
        return {"ok": False, "success": 0, "failed": len(valid_files), "items": [], "error": "缺少 OneLap token"}
    if not valid_files:
        return {"ok": True, "success": 0, "failed": 0, "items": []}

    session = build_onelap_api_session(token, (auth_context or {}).get("cookies") or {}, referer=f"{ONELAP_BASE_APP_URL}/analysis")
    success = 0
    failed = 0
    items: List[Dict[str, Any]] = []
    try:
        for file_path in valid_files:
            filename = os.path.basename(file_path)
            try:
                with open(file_path, "rb") as f:
                    resp = session.post(
                        ONELAP_UPLOAD_API,
                        files={"jilu0": (filename, f, "application/octet-stream")},
                        timeout=120,
                    )
                resp.raise_for_status()
                data = resp.json()
                payload = (data.get("data") or {}) if isinstance(data, dict) else {}
                if isinstance(data, dict) and data.get("code") == 200 and int(payload.get("failed_count") or 0) == 0 and int(payload.get("success_count") or 0) > 0:
                    success += 1
                    items.append({"file": filename, "status": "uploaded"})
                else:
                    msg = data.get("message") if isinstance(data, dict) else resp.text[:200]
                    failed += 1
                    items.append({"file": filename, "status": "failed", "error": str(msg)})
            except Exception as exc:
                failed += 1
                items.append({"file": filename, "status": "failed", "error": str(exc)})
    finally:
        session.close()

    return {"ok": failed == 0, "success": success, "failed": failed, "items": items, "mode": "api"}
