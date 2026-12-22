"""iGPSport platform adapter: browser login/upload + REST API client for reverse sync."""

import json
import logging
import os
import re
import time
import urllib.parse
import urllib.request
from collections import namedtuple
from datetime import datetime
from typing import Any, Dict, List, Optional

from cyclesync.errors import CycleSyncError, ErrorCode
from cyclesync.state import load_json_state, save_json_state

logger = logging.getLogger(__name__)

IGPSPORT_LOGIN_URL = "https://login.passport.igpsport.cn/login?lang=zh-Hans"
IGPSPORT_RECORD_URL = "https://app.igpsport.cn/sport/record"

ActivityRecord = namedtuple(
    "ActivityRecord",
    ["ride_id", "start_time", "start_time_obj", "distance", "duration", "platform", "download_url"],
)


def parse_igpsport_activity_time(item: Any) -> Optional[datetime]:
    """Parse start datetime from an iGPSport API activity dict."""
    if not isinstance(item, dict):
        return None

    title = str(item.get("title") or "").strip()
    match = re.search(r"_(\d{10})(?:_|$)", title)
    if match:
        try:
            return datetime.fromtimestamp(int(match.group(1)))
        except Exception:
            pass

    start_time = str(item.get("startTime") or "").strip().replace(".", "-")
    if start_time:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(start_time, fmt)
            except Exception:
                continue
    return None


def get_igpsport_token_file(state_dir: str) -> str:
    return os.path.join(state_dir, "igpsport_tokens.json")


def load_igpsport_tokens(state_dir: str) -> Dict[str, Any]:
    if not state_dir:
        return {}
    return load_json_state(get_igpsport_token_file(state_dir))


def save_igpsport_tokens(state_dir: str, token_data: Dict[str, Any]) -> str:
    token_file = get_igpsport_token_file(state_dir)
    payload = {
        "access_token": str((token_data or {}).get("access_token") or "").strip(),
        "refresh_token": str((token_data or {}).get("refresh_token") or "").strip(),
        "token_type": str((token_data or {}).get("token_type") or "Bearer").strip(),
        "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    save_json_state(payload, token_file)
    logger.info("[iGPSport] Token 已保存至: %s", token_file)
    return token_file


class IGPSportClient:
    """iGPSport REST API client (used by reverse sync & live status checks)."""

    BASE_URL = "https://prod.zh.igpsport.com/service"

    def __init__(self, username: str, password: str, *, state_dir: Optional[str] = None):
        self.username = username
        self.password = password
        self.state_dir = state_dir
        self.token: Optional[str] = None
        if state_dir:
            cached = load_igpsport_tokens(state_dir)
            if cached.get("access_token"):
                self.token = str(cached["access_token"])

    def login(self, *, force_refresh: bool = False) -> bool:
        if not force_refresh and self.token:
            try:
                self.get_activities_page(page=1, page_size=1)
                logger.info("[iGPSport] 复用本地缓存 Token 成功")
                return True
            except Exception as exc:
                logger.info("[iGPSport] 缓存 Token 已失效，重新登录: %s", exc)
                self.token = None

        logger.info("[iGPSport] REST API 登录中...")
        url = f"{self.BASE_URL}/auth/account/login"
        payload = json.dumps(
            {"username": self.username, "password": self.password, "appId": "igpsport-web"}
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json;charset=UTF-8",
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://app.igpsport.cn",
            "Referer": "https://app.igpsport.cn/",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
            "Connection": "close",
        }

        for attempt in range(1, 4):
            req = urllib.request.Request(url, data=payload, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=30) as response:
                    resp_data = json.loads(response.read().decode("utf-8"))
                    if resp_data.get("code") != 0:
                        logger.error("[iGPSport] 登录失败: %s", resp_data.get("message"))
                        return False
                    self.token = resp_data["data"]["access_token"]
                    if self.state_dir:
                        save_igpsport_tokens(self.state_dir, resp_data["data"])
                    logger.info("[iGPSport] REST API 登录成功")
                    return True
            except Exception as exc:
                logger.error("[iGPSport] 登录异常(第%d/3次): %s", attempt, exc)
                if attempt < 3:
                    time.sleep(attempt)
        return False

    def get_activities_page(self, page: int = 1, page_size: int = 20) -> Dict[str, Any]:
        if not self.token:
            return {"rows": [], "totalPage": 0}
        query_string = urllib.parse.urlencode({"pageNo": page, "pageSize": page_size, "reqType": 0, "sort": 1})
        url = f"{self.BASE_URL}/web-gateway/web-analyze/activity/queryMyActivity?{query_string}"
        req = urllib.request.Request(url)
        req.add_header("Authorization", f"Bearer {self.token}")
        with urllib.request.urlopen(req, timeout=30) as response:
            resp_data = json.loads(response.read().decode())
        if resp_data.get("code") != 0:
            raise RuntimeError(f"iGPSport 获取列表失败: {resp_data.get('message')}")
        return resp_data.get("data") or {}

    def get_latest_activity_api(self) -> Optional[Dict[str, Any]]:
        """Fetch the single latest activity via REST API (fast, no browser needed)."""
        if not self.token and not self.login():
            return None
        data = self.get_activities_page(page=1, page_size=1)
        rows = data.get("rows") or []
        if not rows:
            return {"platform": "igpsport", "activity_date": None, "time_obj": None, "is_empty": True}
        dt = parse_igpsport_activity_time(rows[0])
        if not dt:
            return None
        return {
            "platform": "igpsport",
            "activity_date": dt.strftime("%Y-%m-%d %H:%M:%S"),
            "time_obj": dt,
            "ride_id": str(rows[0].get("rideId", "")),
        }

    def get_all_activities(self) -> List[ActivityRecord]:
        if not self.token:
            logger.error("[iGPSport] 未登录")
            return []

        all_activities: List[ActivityRecord] = []
        page = 1
        total_pages = 1

        logger.info("[iGPSport] 获取活动列表...")
        while page <= total_pages:
            try:
                data = self.get_activities_page(page=page, page_size=20)
                rows = data.get("rows", [])
                total_pages = data.get("totalPage", 1)

                for item in rows:
                    start_time_obj = parse_igpsport_activity_time(item)
                    start_time = start_time_obj.strftime("%Y-%m-%d %H:%M:%S") if start_time_obj else ""
                    if not start_time:
                        raw_start = str(item.get("startTime") or "").strip()
                        start_time = raw_start.replace(".", "-") if raw_start else "Unknown"

                    all_activities.append(
                        ActivityRecord(
                            ride_id=str(item.get("rideId", "")),
                            start_time=start_time,
                            start_time_obj=start_time_obj,
                            distance=float(item.get("rideDistance", 0) or 0),
                            duration=int(item.get("totalMovingTime", 0) or 0),
                            platform="igpsport",
                            download_url=item.get("durl", ""),
                        )
                    )

                logger.info("[iGPSport] 第 %d/%d 页: %d 条记录", page, total_pages, len(rows))
                if not rows:
                    break
                page += 1
                time.sleep(0.3)
            except Exception as exc:
                logger.error("[iGPSport] 获取列表异常: %s", exc)
                break

        logger.info("[iGPSport] 共获取 %d 条记录", len(all_activities))
        return all_activities

    def download_file(self, ride_id: str, output_path: str) -> bool:
        if not self.token:
            return False

        part_path = f"{output_path}.part"
        if os.path.exists(part_path):
            os.remove(part_path)

        for attempt in range(1, 4):
            url = f"{self.BASE_URL}/web-gateway/web-analyze/activity/getDownloadUrl/{ride_id}"
            req = urllib.request.Request(url)
            req.add_header("Authorization", f"Bearer {self.token}")
            try:
                with urllib.request.urlopen(req, timeout=30) as response:
                    resp_data = json.loads(response.read().decode())
                    if resp_data.get("code") != 0:
                        logger.error("[iGPSport] 获取下载地址失败: %s", resp_data.get("message"))
                        return False
                    download_url = resp_data.get("data")
                    if not download_url:
                        logger.error("[iGPSport] 下载地址为空")
                        return False

                req2 = urllib.request.Request(download_url)
                req2.add_header("Authorization", f"Bearer {self.token}")
                with urllib.request.urlopen(req2, timeout=120) as resp, open(part_path, "wb") as out_file:
                    while True:
                        chunk = resp.read(1024 * 256)
                        if not chunk:
                            break
                        out_file.write(chunk)

                if not os.path.exists(part_path) or os.path.getsize(part_path) <= 0:
                    raise RuntimeError("下载结果为空文件")

                os.replace(part_path, output_path)
                return True
            except Exception as exc:
                if os.path.exists(part_path):
                    os.remove(part_path)
                logger.error("[iGPSport] 下载失败(第%d/3次): %s", attempt, exc)
                if attempt < 3:
                    time.sleep(attempt)
        return False


# ---------------------------------------------------------------------------
# Browser automation (forward sync to iGPSport)
# ---------------------------------------------------------------------------


def login_igpsport_browser(tab, account: str, password: str) -> Dict[str, str]:
    """使用浏览器登录 iGPSport 平台。"""
    logger.info("使用浏览器登录 iGPSport 平台")
    try:
        current_url = tab.url or ""
        if ("app.igpsport.cn/user/home" in current_url) or ("app.igpsport.cn/sport/record" in current_url):
            return {c["name"]: c["value"] for c in tab.cookies()}
        if "app.igpsport.cn/" in current_url and "/login" not in current_url:
            return {c["name"]: c["value"] for c in tab.cookies()}

        # Try reusing persistent browser profile session before filling credentials
        tab.get(IGPSPORT_RECORD_URL)
        time.sleep(2)
        reused_url = tab.url or ""
        if "app.igpsport.cn/" in reused_url and "/login" not in reused_url and "passport" not in reused_url:
            logger.info("iGPSport 浏览器已处于登录态，直接复用会话")
            return {c["name"]: c["value"] for c in tab.cookies()}

        tab.get(IGPSPORT_LOGIN_URL)
        time.sleep(3)

        try:
            pwd_tab = tab.ele("text:密码登录", timeout=2)
            if pwd_tab:
                pwd_tab.click()
                time.sleep(0.5)
        except Exception:
            pass

        username_input = None
        for selector in ["#username", "#basic_username", "@id=username", "@name=username", "@type=text", "@placeholder=请输入正确的手机号/邮箱"]:
            try:
                username_input = tab.ele(selector, timeout=2)
                if username_input:
                    break
            except Exception:
                continue
        if not username_input:
            raise CycleSyncError(ErrorCode.AUTH_FAILED, "未找到 iGPSport 用户名输入框", details={"platform": "igpsport"})
        username_input.click()
        username_input.clear()
        username_input.input(account)

        password_input = None
        for selector in ["#password", "#basic_password", "@id=password", "@name=password", "@type=password", "@placeholder=请输入密码"]:
            try:
                password_input = tab.ele(selector, timeout=2)
                if password_input:
                    break
            except Exception:
                continue
        if not password_input:
            raise CycleSyncError(ErrorCode.AUTH_FAILED, "未找到 iGPSport 密码输入框", details={"platform": "igpsport"})
        password_input.click()
        password_input.clear()
        password_input.input(password)

        try:
            tab.listen.start("service/auth/account/login")
        except Exception:
            pass

        login_button = None
        for selector in ["@type=submit", ".submit", ".ant-btn-primary"]:
            try:
                login_button = tab.ele(selector, timeout=2)
                if login_button:
                    break
            except Exception:
                continue
        if not login_button:
            raise CycleSyncError(ErrorCode.AUTH_FAILED, "未找到 iGPSport 登录按钮", details={"platform": "igpsport"})
        login_button.click(by_js=False)

        login_ok = False
        session_cookies: Dict[str, str] = {}
        try:
            for pkt in list(tab.listen.steps(timeout=8)):
                if "service/auth/account/login" not in pkt.url:
                    continue
                body = getattr(pkt.response, "body", None)
                if isinstance(body, dict) and body.get("code") == 0 and body.get("data", {}).get("access_token"):
                    token_type = body["data"].get("token_type", "Bearer")
                    access_token = body["data"].get("access_token")
                    refresh_token = body["data"].get("refresh_token")
                    try:
                        tab.run_js(f"localStorage.setItem('token_type', {token_type!r});")
                        tab.run_js(f"localStorage.setItem('access_token', {access_token!r});")
                        if refresh_token:
                            tab.run_js(f"localStorage.setItem('refresh_token', {refresh_token!r});")
                    except Exception:
                        pass
                    session_cookies = {"token_type": token_type, "access_token": access_token}
                    if refresh_token:
                        session_cookies["refresh_token"] = refresh_token
                    login_ok = True
                    break
        except Exception:
            pass

        time.sleep(2)
        current_url = tab.url or ""
        if not login_ok:
            try:
                for cookie in tab.cookies():
                    session_cookies[cookie["name"]] = cookie["value"]
                if session_cookies and "login" not in current_url.lower():
                    login_ok = True
            except Exception:
                pass

        if not login_ok:
            raise CycleSyncError(
                ErrorCode.AUTH_FAILED,
                "iGPSport 登录请求已发送，但未建立可用登录态",
                details={"platform": "igpsport", "url": current_url},
            )

        logger.info("iGPSport 浏览器登录成功")
        return session_cookies
    except CycleSyncError:
        raise
    except Exception as exc:
        logger.error("iGPSport 浏览器登录失败: %s", exc)
        raise CycleSyncError(ErrorCode.AUTH_FAILED, f"iGPSport 浏览器登录失败: {exc}", details={"platform": "igpsport"}) from exc


def _parse_date_from_text(text: str) -> Optional[datetime]:
    if not text:
        return None
    m_full = re.search(r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})", text)
    if m_full:
        return datetime.strptime(m_full.group(1), "%Y-%m-%d %H:%M:%S")
    m_dot = re.search(r"(\d{4})\.(\d{2})\.(\d{2})", text)
    if m_dot:
        return datetime.strptime(f"{m_dot.group(1)}-{m_dot.group(2)}-{m_dot.group(3)}", "%Y-%m-%d")
    m_dash = re.search(r"(\d{4}-\d{2}-\d{2})", text)
    if m_dash:
        return datetime.strptime(m_dash.group(1), "%Y-%m-%d")
    return None


def get_latest_activity_igpsport(tab) -> Optional[Dict[str, Any]]:
    """从 iGPSport 运动记录页面获取最新活动时间。"""
    logger.info("正在从 iGPSport 获取最新活动记录...")
    empty_result = {"platform": "igpsport", "activity_date": None, "time_obj": None, "is_empty": True}
    try:
        if "/sport/record" not in (tab.url or ""):
            tab.get(IGPSPORT_RECORD_URL)

        if not tab.wait.eles_loaded("css:.ant-table-row", timeout=10):
            if tab.ele("text:暂无数据", timeout=1):
                return empty_result
            return None

        table_rows = tab.eles("css:.ant-table-row") or tab.eles("css:.ant-table-tbody > tr")
        if not table_rows:
            if tab.ele("text:暂无数据", timeout=1):
                return empty_result
            return None

        first_row = table_rows[0]
        if "暂无数据" in (first_row.text or ""):
            time.sleep(3)
            table_rows = tab.eles("css:.ant-table-row")
            if not table_rows or "暂无数据" in (table_rows[0].text or ""):
                return empty_result
            first_row = table_rows[0]

        try:
            date_td = first_row.ele("css:td.ant-table-column-sort", timeout=1)
        except Exception:
            date_td = None
        if date_td and (date_td.text or "").strip():
            dt = _parse_date_from_text(date_td.text.strip())
            if dt:
                return {"platform": "igpsport", "activity_date": dt.strftime("%Y-%m-%d %H:%M:%S"), "time_obj": dt}

        dt = _parse_date_from_text(first_row.text or "")
        if dt:
            return {"platform": "igpsport", "activity_date": dt.strftime("%Y-%m-%d %H:%M:%S"), "time_obj": dt}

        for cell in first_row.eles("css:td"):
            dt = _parse_date_from_text((cell.text or "").strip())
            if dt:
                return {"platform": "igpsport", "activity_date": dt.strftime("%Y-%m-%d %H:%M:%S"), "time_obj": dt}
        return None
    except Exception as exc:
        logger.error("获取 iGPSport 最新活动失败: %s", exc)
        return None


def upload_files_to_igpsport(tab, valid_files: List[str]) -> bool:
    """上传文件到 iGPSport 平台（每批最多 9 个）。"""
    logger.info("===== 开始上传文件到 iGPSport 平台 =====")

    def ensure_record_page() -> None:
        url = tab.url or ""
        if "/user/home" in url:
            tab.ele("text:运动记录", timeout=3).click()
            time.sleep(4)
        elif "/sport/record" not in url:
            tab.get(IGPSPORT_RECORD_URL)
            time.sleep(4)

    def open_import_modal_and_get_input():
        ensure_record_page()
        import_btn = tab.ele("text:导入运动记录", timeout=5)
        import_btn.click(by_js=True)
        time.sleep(4)
        tab.ele("text:批量导入运动", timeout=5)

        file_input = None
        for selector in ['css:input[type="file"]', 'css:input[name="file"]', "tag:input"]:
            try:
                if selector.startswith("css:"):
                    ele = tab.ele(selector, timeout=2)
                else:
                    ele = None
                    for e in tab.eles(selector):
                        if (e.attr("type") or "") == "file" or (e.attr("name") or "") == "file" or ".fit" in (e.attr("accept") or ""):
                            ele = e
                            break
                if ele:
                    try:
                        ele.run_js('this.style.display="block"; this.style.visibility="visible"; this.style.opacity="1"; this.style.zIndex="9999";')
                    except Exception:
                        pass
                    file_input = ele
                    break
            except Exception:
                continue

        if not file_input:
            raise RuntimeError("未找到 iGPSport 文件上传输入框")
        return file_input

    try:
        max_files_per_batch = 9
        for batch_start in range(0, len(valid_files), max_files_per_batch):
            batch = valid_files[batch_start : batch_start + max_files_per_batch]
            logger.info("[iGPSport] 处理批次 %d，共 %d 个文件", batch_start // max_files_per_batch + 1, len(batch))
            file_input = open_import_modal_and_get_input()
            abs_paths = [os.path.abspath(p) for p in batch]
            file_input.input("\n".join(abs_paths))
            time.sleep(2)

            upload_confirm_btn = None
            for selector in ["tag:button", "tag:div", "tag:span"]:
                try:
                    for ele in tab.eles(selector):
                        if (ele.text or "").strip() in ("确认", "上传"):
                            upload_confirm_btn = ele
                            break
                    if upload_confirm_btn:
                        break
                except Exception:
                    continue

            if not upload_confirm_btn:
                logger.warning("未找到 iGPSport 最终确认按钮（确认/上传）")
                return False

            try:
                upload_confirm_btn.click(by_js=True)
            except Exception:
                upload_confirm_btn.click()
            time.sleep(8)
            time.sleep(3)

            if batch_start + max_files_per_batch < len(valid_files):
                tab.get(IGPSPORT_RECORD_URL)
                time.sleep(3)

        logger.info("===== iGPSport 上传流程完成 =====")
        return True
    except Exception as exc:
        logger.error("上传到 iGPSport 失败: %s", exc)
        return False
