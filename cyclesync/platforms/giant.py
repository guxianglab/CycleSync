"""Giant (捷安特骑行) platform adapter: browser login, latest activity, and upload."""

import logging
import os
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from cyclesync.errors import CycleSyncError, ErrorCode
from cyclesync.platforms.common import batch_files

logger = logging.getLogger(__name__)

GIANT_LOGIN_URL = "https://ridelife.giant.com.cn/web/login.html"
GIANT_MAIN_FIT_URL = "https://ridelife.giant.com.cn/web/main_fit.html"


def login_giant_browser(tab, account: str, password: str) -> Dict[str, str]:
    """使用浏览器标签页登录捷安特骑行平台。"""
    logger.info("使用浏览器登录捷安特骑行平台")
    try:
        tab.get(GIANT_LOGIN_URL)
        time.sleep(1)

        username_input = tab.ele("@name=username", timeout=2)
        if not username_input:
            raise CycleSyncError(ErrorCode.AUTH_FAILED, "未找到捷安特用户名输入框", details={"platform": "giant"})
        username_input.clear()
        username_input.input(account)

        password_input = tab.ele("@name=password", timeout=2)
        if not password_input:
            raise CycleSyncError(ErrorCode.AUTH_FAILED, "未找到捷安特密码输入框", details={"platform": "giant"})
        password_input.clear()
        password_input.input(password)

        login_button = tab.ele(".btn btn_shadow btn_submit", timeout=2)
        if not login_button:
            raise CycleSyncError(ErrorCode.AUTH_FAILED, "未找到捷安特登录按钮", details={"platform": "giant"})
        login_button.click()
        time.sleep(2)

        current_url = tab.url or ""
        if "login.html" in current_url:
            raise CycleSyncError(
                ErrorCode.AUTH_FAILED,
                "捷安特登录失败，仍停留在登录页面",
                details={"platform": "giant", "url": current_url},
            )

        session_cookies = {c["name"]: c["value"] for c in tab.cookies()}
        logger.info("捷安特登录成功")
        return session_cookies
    except CycleSyncError:
        raise
    except Exception as exc:
        logger.error("捷安特浏览器登录失败: %s", exc)
        raise CycleSyncError(ErrorCode.AUTH_FAILED, f"捷安特浏览器登录失败: {exc}", details={"platform": "giant"}) from exc


def get_latest_activity_giant(tab) -> Optional[Dict[str, Any]]:
    """从 Giant 获取最新活动时间。"""
    logger.info("正在从 Giant 获取最新活动记录...")
    try:
        if "main_fit.html" not in (tab.url or ""):
            tab.get(GIANT_MAIN_FIT_URL)
            time.sleep(3)

        first_row_date = None
        for ele in tab.eles("tag:div"):
            text = ele.text
            if text and re.match(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", text):
                first_row_date = text
                break
            if text and re.match(r"\d{4}-\d{2}-\d{2}", text):
                first_row_date = text + " 00:00:00"
                break

        if first_row_date:
            latest_time = datetime.strptime(first_row_date, "%Y-%m-%d %H:%M:%S")
            logger.info("Giant 最新活动时间: %s", latest_time)
            return {
                "platform": "giant",
                "activity_date": first_row_date,
                "time_obj": latest_time,
            }
        logger.warning("无法从 Giant 页面中解析出时间")
        return None
    except Exception as exc:
        logger.error("获取 Giant 最新活动失败: %s", exc)
        return None


def upload_files_to_giant(tab, valid_files: List[str], *, max_files_per_batch: int = 5) -> bool:
    """上传文件到捷安特骑行平台。"""
    logger.info("===== 开始上传文件到捷安特平台 =====")
    try:
        tab.get(GIANT_MAIN_FIT_URL)
        time.sleep(3)

        upload_elements = tab.eles("#btn_upload")
        if not upload_elements:
            logger.warning("未找到捷安特平台的上传功能，跳过上传步骤")
            return False

        upload_elements[0].click()
        time.sleep(0.5)

        try:
            device_select = tab.ele("@name=device", timeout=3)
            if device_select:
                device_select.select.by_value("bike_computer")
        except Exception as exc:
            logger.warning("配置设备类型失败: %s", exc)

        try:
            brand_select = tab.ele("@name=brand", timeout=3)
            if brand_select:
                brand_select.select.by_value("onelap")
        except Exception as exc:
            logger.warning("配置品牌失败: %s", exc)

        time.sleep(1)

        for batch in batch_files(valid_files, 10 * max_files_per_batch):
            logger.info("[Giant] 正在上传批次文件，共 %d 个", len(batch))
            upload_element = tab.ele("#files", timeout=2)
            if not upload_element:
                logger.error("无法找到捷安特平台弹出窗体中的文件上传元素")
                return False

            file_paths = [os.path.abspath(p) for p in batch]
            try:
                if len(file_paths) == 1:
                    upload_element.click.to_upload(file_paths[0])
                else:
                    upload_element.click.to_upload("\n".join(file_paths))
            except Exception as exc:
                logger.error("捷安特批量选择文件失败: %s", exc)
                return False

            try:
                submit_button = tab.ele(".btn_submit form_btn btn btn_color_1 btn_shadow btn_round", timeout=2)
                if submit_button:
                    submit_button.click()
                    time.sleep(2)
                time.sleep(1)
                confirm_button = tab.ele(".btn ok", timeout=2)
                if confirm_button:
                    confirm_button.click()
            except Exception as exc:
                logger.warning("捷安特提交/确认按钮处理异常: %s", exc)

            time.sleep(1)

        logger.info("===== 捷安特平台文件上传完成 =====")
        return True
    except Exception as exc:
        logger.error("上传到捷安特平台失败: %s", exc)
        return False
