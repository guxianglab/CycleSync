"""Garmin Connect China platform adapter: browser login, usageIndicators, and chronological upload."""

import logging
import os
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from cyclesync.errors import CycleSyncError, ErrorCode
from cyclesync.platforms.common import (
    batch_files,
    extract_datetimes_from_text,
    parse_activity_time_from_filename,
)
from cyclesync.platforms.onelap import parse_onelap_activity_time
from cyclesync.state import load_json_state
from cyclesync.transform.fit_coord import cleanup_temp_file, get_strava_upload_path

logger = logging.getLogger(__name__)

GARMIN_REGIONS: Dict[str, str] = {
    "cn": "connect.garmin.cn",
    "global": "connect.garmin.com",
}
GARMIN_IMPORT_URL = "https://connect.garmin.cn/app/import-data"
GARMIN_ACTIVITIES_URL = "https://connect.garmin.cn/modern/activities"
GARMIN_USAGE_INDICATORS_API = "/gc-api/web-gateway/snapshot/usageIndicators"
GARMIN_LOGIN_WAIT_SECONDS = 180


def normalize_garmin_region(region: str = "cn") -> str:
    """Normalize Garmin region identifier to 'cn' or 'global'."""
    value = str(region or "cn").strip().lower()
    if value in ("cn", "china", "zh", "zh-cn"):
        return "cn"
    if value in ("global", "com", "intl", "international", "en", "us"):
        return "global"
    raise CycleSyncError(
        ErrorCode.CONFIG_INVALID,
        f"不支持的 Garmin 区域: {region}，可选值: cn, global",
        details={"region": region, "supported": ["cn", "global"]},
    )


def get_garmin_urls(region: str = "cn") -> Dict[str, str]:
    """Return Garmin Connect host and page URLs for the specified region."""
    normalized = normalize_garmin_region(region)
    host = GARMIN_REGIONS[normalized]
    return {
        "region": normalized,
        "host": host,
        "import_url": f"https://{host}/app/import-data",
        "activities_url": f"https://{host}/modern/activities",
    }


def is_garmin_logged_in(tab, region: str = "cn") -> bool:
    urls = get_garmin_urls(region)
    current_url = (tab.url or "").lower()
    if urls["host"] not in current_url:
        return False
    if any(marker in current_url for marker in ["signin", "login", "sso"]):
        return False
    try:
        if tab.ele("@type=password", timeout=1):
            return False
    except Exception:
        pass
    return ("/app/import-data" in current_url) or ("/modern/" in current_url)


def wait_garmin_login_success(tab, timeout: int = GARMIN_LOGIN_WAIT_SECONDS, region: str = "cn") -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if is_garmin_logged_in(tab, region=region):
            return True
        time.sleep(1)
    return False


def collect_garmin_login_hints(tab) -> List[str]:
    hints: List[str] = []
    for selector in [".error", ".alert", ".help-block", ".validation-message", "[role=alert]"]:
        try:
            for ele in tab.eles(selector):
                text = (ele.text or "").strip()
                if not text or len(text) > 120:
                    continue
                lowered = text.lower()
                if any(k in lowered for k in ["error", "invalid", "验证码", "验证", "错误", "密码", "code", "verify"]):
                    if text not in hints:
                        hints.append(text)
                if len(hints) >= 5:
                    return hints
        except Exception:
            continue
    return hints


def parse_garmin_usage_indicators(data: Any) -> Optional[Dict[str, Any]]:
    indicators = (
        (data or {})
        .get("performanceBasedIndicators", {})
        .get("activityIndicators", {})
    )
    if not isinstance(indicators, dict):
        return None

    cycling = indicators.get("cycling") or {}
    cycling_date = cycling.get("lastActivityDate") if isinstance(cycling, dict) else None
    if cycling_date:
        latest_time = datetime.fromisoformat(str(cycling_date).replace("Z", "+00:00")).replace(tzinfo=None)
        return {
            "platform": "garmin",
            "activity_date": latest_time.strftime("%Y-%m-%d %H:%M:%S"),
            "time_obj": latest_time,
            "activity_id": cycling.get("lastActivityId"),
            "source": "cycling",
        }

    fallback_times = []
    for activity_type, item in indicators.items():
        if not isinstance(item, dict) or not item.get("lastActivityDate"):
            continue
        try:
            parsed = datetime.fromisoformat(str(item["lastActivityDate"]).replace("Z", "+00:00")).replace(tzinfo=None)
            fallback_times.append((parsed, item.get("lastActivityId"), activity_type))
        except Exception:
            continue
    if fallback_times:
        latest_time, activity_id, activity_type = max(fallback_times, key=lambda x: x[0])
        return {
            "platform": "garmin",
            "activity_date": latest_time.strftime("%Y-%m-%d %H:%M:%S"),
            "time_obj": latest_time,
            "activity_id": activity_id,
            "source": activity_type,
        }
    return None


def input_garmin_field(tab, element, value: str, field_name: str) -> bool:
    try:
        element.click()
        element.clear()
        time.sleep(0.2)
        tab.actions.type(value)
        return True
    except Exception:
        try:
            element.click()
            element.clear()
            element.input(value)
            return True
        except Exception as exc:
            logger.error("输入 Garmin %s 失败: %s", field_name, exc)
            return False


def is_garmin_login_button_enabled(tab) -> bool:
    try:
        button_state = tab.run_js(
            """
            const buttons = [...document.querySelectorAll('button,input[type=submit]')];
            const btn = buttons.find(b => /sign in|log in/i.test((b.innerText || b.value || '')))
                || buttons.find(b => (b.type || '').toLowerCase() === 'submit');
            if (!btn) return {found: false, enabled: false, text: ''};
            const text = (btn.innerText || btn.value || '').trim();
            return {found: true, enabled: !btn.disabled, text};
            """,
            timeout=5,
        )
        return bool(isinstance(button_state, dict) and button_state.get("found") and button_state.get("enabled"))
    except Exception:
        return False


def wait_garmin_login_button_enabled(tab, timeout: int = 10) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if is_garmin_login_button_enabled(tab):
            return True
        time.sleep(0.5)
    return False


def login_garmin_browser(
    tab,
    account: str,
    password: str,
    *,
    region: str = "cn",
    non_interactive: bool = False,
    timeout: Optional[int] = None,
) -> Dict[str, str]:
    """使用现有浏览器标签页登录 Garmin Connect（中国区 cn / 国际区 global）。"""
    urls = get_garmin_urls(region)
    region_label = "中国区" if urls["region"] == "cn" else "国际区"
    logger.info("使用浏览器登录 Garmin Connect %s (%s)", region_label, urls["host"])
    wait_timeout = timeout if timeout is not None else (25 if non_interactive else GARMIN_LOGIN_WAIT_SECONDS)

    try:
        if is_garmin_logged_in(tab, region=urls["region"]):
            return {c["name"]: c["value"] for c in tab.cookies()}

        tab.get(urls["import_url"])
        time.sleep(4)
        if is_garmin_logged_in(tab, region=urls["region"]):
            return {c["name"]: c["value"] for c in tab.cookies()}

        username_input = None
        for selector in ["#username", "#email", "@name=username", "@name=email", "@name=login", "@type=email", "@type=text"]:
            try:
                username_input = tab.ele(selector, timeout=2)
                if username_input:
                    break
            except Exception:
                continue
        if username_input:
            input_garmin_field(tab, username_input, account, "账号")

        password_input = None
        for selector in ["#password", "@name=password", "@type=password"]:
            try:
                password_input = tab.ele(selector, timeout=2)
                if password_input:
                    break
            except Exception:
                continue
        if password_input:
            input_garmin_field(tab, password_input, password, "密码")

        if username_input and password_input:
            wait_garmin_login_button_enabled(tab)
            login_button = None
            for selector in ["@type=submit", "text:登录", "text:Log In", "text:Sign In", "text:登入"]:
                try:
                    login_button = tab.ele(selector, timeout=2)
                    if login_button:
                        break
                except Exception:
                    continue
            if login_button:
                try:
                    login_button.click(by_js=True)
                except Exception:
                    login_button.click()
                time.sleep(3)

        if not wait_garmin_login_success(tab, timeout=wait_timeout, region=urls["region"]):
            hints = collect_garmin_login_hints(tab)
            code = ErrorCode.CAPTCHA_REQUIRED if non_interactive else ErrorCode.AUTH_FAILED
            raise CycleSyncError(
                code,
                f"Garmin ({region_label}) 登录超时，可能需要验证码或二次验证",
                details={"platform": "garmin", "region": urls["region"], "url": tab.url, "hints": hints},
            )

        logger.info("Garmin %s 登录成功", region_label)
        return {c["name"]: c["value"] for c in tab.cookies()}
    except CycleSyncError:
        raise
    except Exception as exc:
        logger.error("Garmin 浏览器登录失败: %s", exc)
        raise CycleSyncError(
            ErrorCode.AUTH_FAILED,
            f"Garmin 浏览器登录失败: {exc}",
            details={"platform": "garmin", "region": urls["region"]},
        ) from exc


def get_latest_activity_garmin(tab, *, region: str = "cn") -> Optional[Dict[str, Any]]:
    """从 Garmin Connect（中国区 cn / 国际区 global）获取最新活动时间。"""
    urls = get_garmin_urls(region)
    logger.info("正在从 Garmin Connect (%s) 获取最新活动记录...", urls["host"])
    try:
        if not is_garmin_logged_in(tab, region=urls["region"]):
            tab.get(urls["activities_url"])
            time.sleep(4)
            if not is_garmin_logged_in(tab, region=urls["region"]):
                return None
        elif "/modern/activities" not in (tab.url or ""):
            tab.get(urls["activities_url"])
            time.sleep(4)

        try:
            tab.listen.start("usageIndicators")
            tab.get(urls["import_url"])
            for pkt in list(tab.listen.steps(timeout=15)):
                if "usageIndicators" not in (pkt.url or ""):
                    continue
                body = getattr(pkt.response, "body", None)
                if isinstance(body, dict):
                    parsed = parse_garmin_usage_indicators(body)
                    if parsed:
                        return parsed
        except Exception as exc:
            logger.warning("监听 Garmin usageIndicators 失败，尝试 fetch 回退: %s", exc)

        try:
            usage_data = tab.run_js(
                f"""
                return (async () => {{
                    const response = await fetch({GARMIN_USAGE_INDICATORS_API!r}, {{
                        credentials: 'include',
                        headers: {{ 'Accept': 'application/json' }}
                    }});
                    if (!response.ok) {{
                        return {{ ok: false, status: response.status, text: await response.text() }};
                    }}
                    return {{ ok: true, data: await response.json() }};
                }})();
                """,
                timeout=30,
            )
            if isinstance(usage_data, dict) and usage_data.get("ok"):
                parsed = parse_garmin_usage_indicators(usage_data.get("data", {}))
                if parsed:
                    return parsed
        except Exception as exc:
            logger.warning("Garmin usageIndicators fetch 失败: %s", exc)

        from cyclesync.platforms.common import html_to_text

        page_text = html_to_text(tab.html or "")
        parsed_times = extract_datetimes_from_text(page_text)
        if not parsed_times:
            return None
        latest_time = max(parsed_times)
        return {
            "platform": "garmin",
            "activity_date": latest_time.strftime("%Y-%m-%d %H:%M:%S"),
            "time_obj": latest_time,
        }
    except Exception as exc:
        logger.error("获取 Garmin 最新活动失败: %s", exc)
        return None


def find_garmin_file_input(tab):
    for selector in ['css:input[type="file"]', "@type=file"]:
        try:
            file_input = tab.ele(selector, timeout=3)
            if file_input:
                try:
                    file_input.run_js('this.style.display="block"; this.style.visibility="visible"; this.style.opacity="1"; this.style.zIndex="9999";')
                except Exception:
                    pass
                return file_input
        except Exception:
            continue

    for ele in tab.eles("tag:input"):
        try:
            e_type = ele.attr("type") or ""
            e_name = ele.attr("name") or ""
            e_accept = ele.attr("accept") or ""
            if e_type == "file" or ".fit" in e_accept or ".gpx" in e_accept or ".tcx" in e_accept or e_name == "file":
                try:
                    ele.run_js('this.style.display="block"; this.style.visibility="visible"; this.style.opacity="1"; this.style.zIndex="9999";')
                except Exception:
                    pass
                return ele
        except Exception:
            continue
    return None


def click_garmin_confirm_button(tab) -> bool:
    candidate_texts = ["继续", "导入", "导入数据", "开始导入", "上传", "确认", "Continue", "Next", "Import", "Import Data", "Upload"]
    candidate_keywords = ["继续", "导入", "上传", "continue", "import", "upload"]

    for preferred_text in ["继续", "Continue", "Next"]:
        for selector in ["tag:button", "tag:a", "tag:div", "tag:span"]:
            try:
                for ele in tab.eles(selector):
                    if (ele.text or "").strip() != preferred_text:
                        continue
                    tag = str(ele.tag or "").lower()
                    role = (ele.attr("role") or "").lower()
                    class_name = (ele.attr("class") or "").lower()
                    if not (tag in ("button", "a") or role == "button" or "button" in class_name or "btn" in class_name):
                        continue
                    try:
                        ele.click(by_js=True)
                    except Exception:
                        ele.click()
                    return True
            except Exception:
                continue

    for selector in ["tag:button", "tag:a", "tag:div", "tag:span"]:
        try:
            for ele in tab.eles(selector):
                text = (ele.text or "").strip()
                if not text:
                    continue
                if not (text in candidate_texts or any(k in text.lower() for k in candidate_keywords)):
                    continue
                tag = str(ele.tag or "").lower()
                role = (ele.attr("role") or "").lower()
                class_name = (ele.attr("class") or "").lower()
                if not (tag in ("button", "a") or role == "button" or "button" in class_name or "btn" in class_name):
                    continue
                try:
                    ele.click(by_js=True)
                except Exception:
                    ele.click()
                return True
        except Exception:
            continue
    return False


def wait_garmin_import_result(tab, timeout: int = 180) -> str:
    success_keywords = ["导入完成", "导入成功", "上传成功", "已导入", "完成", "successfully imported", "import complete"]
    failure_keywords = ["导入失败", "上传失败", "无法导入", "错误", "失败", "failed", "error", "unable to import"]
    processing_keywords = ["正在导入", "正在上传", "处理中", "请稍候", "processing", "importing", "uploading"]
    end = time.time() + timeout

    while time.time() < end:
        try:
            body = tab.ele("tag:body", timeout=2)
            text = re.sub(r"\s+", " ", (body.text or "")).strip()
            lowered = text.lower()
            if any(k in lowered for k in failure_keywords):
                return "failed"
            if any(k in lowered for k in success_keywords):
                return "success"
            has_processing = any(k in lowered for k in processing_keywords)
            has_file_input = bool(tab.ele('css:input[type="file"]', timeout=1))
            if not has_processing and not has_file_input and "import-data" not in (tab.url or ""):
                return "success"
        except Exception:
            pass
        time.sleep(3)
    return "unknown"


def sort_garmin_upload_files_chronologically(valid_files: List[str], *, state_file: Optional[str] = None) -> List[str]:
    """Sort upload files oldest-first so Garmin's benchmark advances cleanly on partial failure."""
    files = list(valid_files)
    if len(files) <= 1:
        return files

    state = load_json_state(state_file) if state_file else {}
    filename_times: Dict[str, datetime] = {}
    for item in state.values():
        if not isinstance(item, dict):
            continue
        filename = str(item.get("filename") or "").strip()
        if not filename:
            continue
        act_time = parse_onelap_activity_time(item) or parse_activity_time_from_filename(filename)
        if act_time:
            filename_times[filename] = act_time

    indexed_files = []
    missing_count = 0
    for idx, file_path in enumerate(files):
        filename = os.path.basename(file_path)
        act_time = filename_times.get(filename) or parse_activity_time_from_filename(filename)
        if not act_time:
            missing_count += 1
        indexed_files.append((idx, file_path, act_time))

    if missing_count == len(indexed_files):
        return list(reversed(files))

    sorted_items = sorted(indexed_files, key=lambda item: (item[2] is None, item[2] or datetime.max, item[0]))
    return [item[1] for item in sorted_items]


def upload_files_to_garmin(
    tab,
    valid_files: List[str],
    *,
    account: str = "",
    password: str = "",
    region: str = "cn",
    gcj02_to_wgs84: Optional[bool] = None,
    max_upload_files: int = 0,
    default_batch_size: int = 5,
    state_file: Optional[str] = None,
    non_interactive: bool = False,
) -> bool:
    """上传文件到 Garmin Connect（中国区 cn / 国际区 global）。

    国际区默认自动将 OneLap FIT 坐标从 GCJ-02 转换为 WGS84。
    """
    urls = get_garmin_urls(region)
    convert_coords = (urls["region"] == "global") if gcj02_to_wgs84 is None else bool(gcj02_to_wgs84)
    logger.info("===== 开始上传文件到 Garmin Connect (%s) =====", urls["host"])
    temp_pairs: List[tuple[str, str]] = []
    try:
        if not is_garmin_logged_in(tab, region=urls["region"]):
            login_garmin_browser(tab, account, password, region=urls["region"], non_interactive=non_interactive)

        ordered_files = sort_garmin_upload_files_chronologically(valid_files, state_file=state_file)
        upload_files: List[str] = []
        for original_path in ordered_files:
            if convert_coords and original_path.lower().endswith(".fit"):
                converted_path = get_strava_upload_path(original_path, enable_conversion=True)
                if converted_path != original_path:
                    logger.info("[Garmin] 已转换 WGS84 坐标: %s", os.path.basename(original_path))
                    temp_pairs.append((converted_path, original_path))
                upload_files.append(converted_path)
            else:
                upload_files.append(original_path)

        batch_size = max_upload_files if max_upload_files and max_upload_files > 0 else default_batch_size

        for batch in batch_files(upload_files, batch_size):
            tab.get(urls["import_url"])
            time.sleep(4)
            file_input = find_garmin_file_input(tab)
            if not file_input:
                logger.error("无法找到 Garmin 文件上传输入框")
                return False

            abs_paths = [os.path.abspath(p) for p in batch]
            try:
                file_input.input("\n".join(abs_paths))
            except Exception:
                try:
                    file_input.click.to_upload(abs_paths[0] if len(abs_paths) == 1 else "\n".join(abs_paths))
                except Exception as exc:
                    logger.error("Garmin 文件选择失败: %s", exc)
                    return False

            time.sleep(3)
            click_garmin_confirm_button(tab)
            result = wait_garmin_import_result(tab, timeout=180)
            if result != "success":
                return False

        logger.info("===== Garmin Connect (%s) 文件上传流程完成 =====", urls["host"])
        return True
    except Exception as exc:
        logger.error("上传到 Garmin Connect 失败: %s", exc)
        return False
    finally:
        for temp_path, original_path in temp_pairs:
            cleanup_temp_file(temp_path, original_path)
