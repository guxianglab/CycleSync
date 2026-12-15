"""XOSS (行者) platform adapter: browser login, latest activity parsing, and FIT upload."""

import logging
import os
import re
import time
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple

from cyclesync.platforms.common import batch_files, extract_datetimes_from_text

logger = logging.getLogger(__name__)

XOSS_LOGIN_URL = "https://www.imxingzhe.com/login"
XOSS_WORKOUTS_URL = "https://www.imxingzhe.com/workouts/list"
XOSS_UPLOAD_URL = "https://www.imxingzhe.com/upload/fit"


class _XossHTMLParser(HTMLParser):
    """Lightweight stdlib HTML parser for extracting XOSS workout list rows and text."""

    _CONTAINER_KEYWORDS = ("table", "list", "workout", "record")
    _ITEM_KEYWORDS = ("item", "card")

    def __init__(self) -> None:
        super().__init__()
        self._stack: List[Tuple[str, str]] = []  # (tag, class_str)
        self._skip_depth = 0
        self._in_table_box_depth = 0
        self._current_tr_cells: Optional[List[List[str]]] = None
        self._current_td_parts: Optional[List[str]] = None
        self.table_box_rows: List[str] = []
        self.all_text_parts: List[str] = []
        self._active_candidates: List[Tuple[int, List[str]]] = []  # (stack_depth, parts)
        self.candidate_texts: List[str] = []

    def _is_candidate_node(self, tag: str, cls_lower: str) -> bool:
        if tag == "tr":
            return True
        in_container = any(any(k in parent_cls for k in self._CONTAINER_KEYWORDS) for _, parent_cls in self._stack)
        if not in_container:
            return False
        if tag == "li":
            return True
        return any(k in cls_lower for k in self._ITEM_KEYWORDS)

    def handle_starttag(self, tag: str, attrs) -> None:
        tag_l = tag.lower()
        attr_map = dict(attrs)
        cls_lower = str(attr_map.get("class") or "").lower()
        classes = cls_lower.split()

        if tag_l in ("script", "style"):
            self._skip_depth += 1

        if "table_box" in classes:
            self._in_table_box_depth += 1

        if self._in_table_box_depth > 0:
            if tag_l == "tr":
                self._current_tr_cells = []
            elif tag_l == "td" and self._current_tr_cells is not None:
                self._current_td_parts = []

        if self._skip_depth == 0 and self._is_candidate_node(tag_l, cls_lower):
            self._active_candidates.append((len(self._stack) + 1, []))

        self._stack.append((tag_l, cls_lower))

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1

        if self._in_table_box_depth > 0:
            if tag_l == "td" and self._current_td_parts is not None and self._current_tr_cells is not None:
                self._current_tr_cells.append(self._current_td_parts)
                self._current_td_parts = None
            elif tag_l == "tr" and self._current_tr_cells is not None:
                if self._current_tr_cells:
                    cell_texts = [" ".join(parts).strip() for parts in self._current_tr_cells]
                    row_text = " ".join(t for t in cell_texts if t).strip()
                    if row_text:
                        self.table_box_rows.append(row_text)
                self._current_tr_cells = None

        current_depth = len(self._stack)
        while self._active_candidates and self._active_candidates[-1][0] >= current_depth:
            _, parts = self._active_candidates.pop()
            text = " ".join(parts).strip()
            if text:
                self.candidate_texts.append(text)

        if self._stack:
            _, popped_cls = self._stack.pop()
            if "table_box" in popped_cls.split() and self._in_table_box_depth > 0:
                self._in_table_box_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        text = data.strip()
        if not text:
            return
        self.all_text_parts.append(text)
        if self._current_td_parts is not None:
            self._current_td_parts.append(text)
        for _, parts in self._active_candidates:
            parts.append(text)


def parse_xoss_latest_activity_from_html(page_html: str) -> Optional[Dict[str, Any]]:
    """Parse the latest workout timestamp from XOSS workouts list HTML (stdlib only)."""
    if not page_html:
        return None

    parser = _XossHTMLParser()
    parser.feed(page_html)
    parser.close()

    for row_text in parser.table_box_rows:
        parsed_times = extract_datetimes_from_text(row_text)
        if parsed_times:
            first_time = parsed_times[0]
            return {
                "platform": "xoss",
                "activity_date": first_time.strftime("%Y-%m-%d %H:%M:%S"),
                "time_obj": first_time,
                "source_text": row_text,
            }

    compact_text = re.sub(r"\s+", " ", " ".join(parser.all_text_parts))
    mobile_patterns = [
        r"(20\d{2}-\d{2}-\d{2}-(?:上午|下午|晚上|中午|凌晨)?-[^ ]+?)\s+\d+(?:\.\d+)?\s*公里",
        r"(20\d{2}-\d{2}-\d{2}-(?:上午|下午|晚上|中午|凌晨)?-[^ ]+?)\s+\d+(?:\.\d+)?\s*km",
    ]
    for pattern in mobile_patterns:
        match = re.search(pattern, compact_text)
        if not match:
            continue
        row_text = match.group(0)
        parsed_times = extract_datetimes_from_text(match.group(1))
        if parsed_times:
            first_time = parsed_times[0]
            return {
                "platform": "xoss",
                "activity_date": first_time.strftime("%Y-%m-%d %H:%M:%S"),
                "time_obj": first_time,
                "source_text": row_text,
            }

    filtered_candidates: List[str] = []
    seen_texts = set()
    for text in parser.candidate_texts:
        if not text or text in seen_texts or "20" not in text or len(text) > 160:
            continue
        if text.count("Created with Sketch") >= 1:
            continue
        if text.count("@2x") >= 2 or text.count("@3x") >= 2 or text.count("|") >= 6:
            continue
        if any(k in text for k in ["用户协议", "隐私条款", "帮助中心", "商城", "联系客服"]):
            continue
        seen_texts.add(text)
        filtered_candidates.append(text)

    latest_time = None
    latest_text = None
    for text in filtered_candidates[:80]:
        for parsed in extract_datetimes_from_text(text):
            if latest_time is None or parsed > latest_time:
                latest_time = parsed
                latest_text = text

    if latest_time is None:
        return None

    return {
        "platform": "xoss",
        "activity_date": latest_time.strftime("%Y-%m-%d %H:%M:%S"),
        "time_obj": latest_time,
        "source_text": latest_text,
    }


def wait_xoss_activity_page_ready(tab, timeout: int = 12) -> bool:
    end_time = time.time() + timeout
    while time.time() < end_time:
        try:
            page_html = tab.html or ""
            if "table_box" in page_html and re.search(r"20\d{2}-\d{2}-\d{2}", page_html):
                return True
        except Exception:
            pass
        try:
            if tab.ele("css:.table_box", timeout=1):
                return True
        except Exception:
            pass
        try:
            rows = tab.eles("tag:tr")
            if rows and len(rows) > 1:
                return True
        except Exception:
            pass
        try:
            cards = tab.eles(
                'css:[class*="workout"] [class*="item"], [class*="record"] [class*="item"], [class*="list"] [class*="item"]'
            )
            if cards:
                return True
        except Exception:
            pass
        try:
            if tab.ele("text:暂无数据", timeout=1):
                return True
        except Exception:
            pass
        time.sleep(1)
    return False


def is_xoss_login_page(tab) -> bool:
    try:
        current_url = (tab.url or "").lower()
    except Exception:
        current_url = ""
    try:
        page_title = (tab.title or "").strip()
    except Exception:
        page_title = ""

    if "login" in current_url or "登录" in page_title:
        return True
    try:
        if tab.ele("@name=account", timeout=1) and tab.ele("@name=password", timeout=1):
            return True
    except Exception:
        pass
    return False


def click_xoss_login_button(tab) -> Optional[str]:
    selectors = [
        "css:button.login_btn_box.login_btn.van-button.van-button--primary.van-button--normal.van-button--block",
        'css:button[type="submit"]',
        "text:登录",
    ]
    for selector in selectors:
        try:
            btn = tab.ele(selector, timeout=2)
            if btn:
                btn.click()
                return selector
        except Exception:
            continue

    try:
        for btn in tab.eles("tag:button"):
            btn_text = (btn.text or "").strip()
            if "登录" in btn_text:
                btn.click()
                return f"tag:button:{btn_text}"
    except Exception:
        pass
    return None


def wait_xoss_login_success(tab, timeout: int = 12) -> bool:
    end_time = time.time() + timeout
    while time.time() < end_time:
        if not is_xoss_login_page(tab):
            return True
        try:
            current_url = (tab.url or "").lower()
            current_title = (tab.title or "").strip()
            if "dashboard" in current_url or "运动能力" in current_title:
                return True
        except Exception:
            pass
        time.sleep(1)
    return False


def login_xoss_browser(tab, account: str, password: str, *, timeout: int = 12) -> bool:
    """Log into XOSS via browser tab."""
    logger.info("正在登录行者(XOSS)...")
    tab.get(XOSS_LOGIN_URL)
    try:
        checkbox = tab.ele(".van-checkbox", timeout=1)
        if checkbox:
            checkbox.click()
    except Exception:
        pass

    tab.ele("@name=account").clear()
    tab.ele("@name=account").input(account)
    tab.ele("@name=password").clear()
    tab.ele("@name=password").input(password)

    clicked_selector = click_xoss_login_button(tab)
    logger.debug("行者登录按钮点击方式: %s", clicked_selector)
    ok = wait_xoss_login_success(tab, timeout=timeout)
    if not ok:
        logger.warning("行者登录提交后未检测到成功登录态")
    return ok


def get_xoss_latest_activity(tab) -> Optional[Dict[str, Any]]:
    """Fetch latest XOSS workout from an already logged-in browser tab."""
    try:
        tab.get(XOSS_WORKOUTS_URL)
        wait_xoss_activity_page_ready(tab, timeout=20)
        for attempt in range(4):
            parsed = parse_xoss_latest_activity_from_html(tab.html or "")
            if parsed:
                return parsed
            if attempt == 1:
                tab.get(XOSS_WORKOUTS_URL)
            time.sleep(2)
        return None
    except Exception as exc:
        logger.warning("行者页面基准提取失败: %s", exc)
        return None


def upload_files_to_xoss(tab, valid_files: List[str], *, batch_size: int = 5) -> Dict[str, Any]:
    """Upload FIT/GPX/TCX files to XOSS in batches."""
    if not valid_files:
        return {"ok": True, "uploaded": 0, "failed": 0}

    tab.get(XOSS_UPLOAD_URL)
    time.sleep(2)

    uploaded = 0
    failed = 0

    for batch in batch_files(valid_files, batch_size):
        logger.info("[XOSS] 正在上传批次文件，共 %d 个", len(batch))
        try:
            upload_element = None
            for selector in [".van-uploader__input", "@type=file"]:
                try:
                    upload_element = tab.ele(selector, timeout=3)
                    if upload_element:
                        break
                except Exception:
                    continue

            if not upload_element:
                logger.error("[XOSS] 无法找到文件上传元素")
                failed += len(batch)
                continue

            batch_ok = 0
            for file_path in batch:
                try:
                    logger.info("[XOSS] 正在选择文件: %s", os.path.basename(file_path))
                    if hasattr(upload_element, "click") and hasattr(upload_element.click, "to_upload"):
                        upload_element.click.to_upload(file_path)
                    else:
                        upload_element.input(file_path)
                    time.sleep(0.5)
                    batch_ok += 1
                except Exception as exc:
                    logger.error("[XOSS] 选择文件失败 %s: %s", file_path, exc)
                    failed += 1

            try:
                upload_btn = tab.ele(".fit_btn van-button van-button--primary van-button--normal", index=2)
                if upload_btn:
                    upload_btn.click()
                    logger.info("[XOSS] 已点击上传按钮")
                    time.sleep(2)
                    uploaded += batch_ok
                else:
                    logger.error("[XOSS] 无法找到上传确认按钮")
                    failed += batch_ok
            except Exception as exc:
                logger.error("[XOSS] 查找上传按钮失败: %s", exc)
                failed += batch_ok

        except Exception as exc:
            logger.error("[XOSS] 批次上传失败: %s", exc)
            failed += len(batch)

        time.sleep(2)

    return {"ok": failed == 0, "uploaded": uploaded, "failed": failed}
