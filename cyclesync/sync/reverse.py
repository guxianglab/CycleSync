"""Reverse incremental sync pipeline (iGPSport -> OneLap)."""

import logging
import os
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from cyclesync.config import AppConfig, is_configured_credential
from cyclesync.errors import CycleSyncError, ErrorCode
from cyclesync.platforms.common import sanitize_filename_component
from cyclesync.platforms.igpsport import ActivityRecord, IGPSportClient
from cyclesync.platforms.onelap import OneLapClient

logger = logging.getLogger(__name__)


class IncrementalSync:
    """iGPSport -> OneLap 增量同步管理器（基于最新时间戳）。"""

    def __init__(self, config: Dict[str, Any]):
        self.config = config
        self.igpsport = IGPSportClient(
            config["igpsport"]["username"],
            config["igpsport"]["password"],
            state_dir=config.get("state_dir"),
        )
        onelap_cfg = config.get("onelap") or {}
        self.onelap = OneLapClient(
            onelap_cfg["username"],
            onelap_cfg["password"],
            tab=onelap_cfg.get("tab"),
            owns_tab=onelap_cfg.get("owns_tab", True),
            headless=onelap_cfg.get("headless", True),
            non_interactive=onelap_cfg.get("non_interactive", False),
        )
        self.download_dir = config.get("download_dir") or "./incremental_sync"
        os.makedirs(self.download_dir, exist_ok=True)
        self.last_report: Dict[str, Any] = {}

    def run_with_report(self, *, dry_run: bool = False, full: bool = False) -> Dict[str, Any]:
        """执行反向增量同步并返回结构化报告。"""
        logger.info("===== iGPSport → OneLap 增量同步 =====")

        if not self.igpsport.login():
            raise CycleSyncError(
                ErrorCode.AUTH_FAILED,
                "iGPSport API 登录失败",
                details={"platform": "igpsport"},
            )

        if not self.onelap.login():
            raise CycleSyncError(
                ErrorCode.AUTH_FAILED,
                "OneLap 登录失败",
                details={"platform": "onelap"},
            )

        igpsport_acts = self.igpsport.get_all_activities()
        if not igpsport_acts:
            report = {
                "ok": True,
                "dry_run": dry_run,
                "full": full,
                "igpsport_total": 0,
                "onelap_latest_time": None,
                "incremental_count": 0,
                "downloaded_count": 0,
                "uploaded_count": 0,
                "activities": [],
            }
            self.last_report = report
            return report

        latest_time = None if full else self.onelap.get_latest_activity_time()
        if not latest_time:
            incremental = list(igpsport_acts)
            incremental.sort(key=lambda x: x.start_time_obj or datetime.min, reverse=True)
        else:
            incremental = self._find_incremental_by_time(igpsport_acts, latest_time)

        activity_summaries = [
            {
                "ride_id": act.ride_id,
                "start_time": act.start_time,
                "distance_km": round(act.distance / 1000.0, 2),
                "duration_sec": act.duration,
            }
            for act in incremental
        ]

        if not incremental or dry_run:
            report = {
                "ok": True,
                "dry_run": dry_run,
                "full": full,
                "igpsport_total": len(igpsport_acts),
                "onelap_latest_time": latest_time.strftime("%Y-%m-%d %H:%M:%S") if latest_time else None,
                "incremental_count": len(incremental),
                "downloaded_count": 0,
                "uploaded_count": 0,
                "activities": activity_summaries,
            }
            self.last_report = report
            return report

        downloaded = self._download_incremental(incremental)
        if not downloaded:
            raise CycleSyncError(
                ErrorCode.DOWNLOAD_FAILED,
                "iGPSport 增量文件下载全部失败",
                details={"incremental_count": len(incremental)},
            )

        uploaded = self._upload_to_onelap(downloaded)
        report = {
            "ok": uploaded == len(downloaded),
            "dry_run": False,
            "full": full,
            "igpsport_total": len(igpsport_acts),
            "onelap_latest_time": latest_time.strftime("%Y-%m-%d %H:%M:%S") if latest_time else None,
            "incremental_count": len(incremental),
            "downloaded_count": len(downloaded),
            "uploaded_count": uploaded,
            "failed_count": len(downloaded) - uploaded,
            "activities": activity_summaries,
        }
        self.last_report = report
        return report

    def run(self, dry_run: bool = False) -> bool:
        """Backward-compatible boolean entrypoint."""
        try:
            report = self.run_with_report(dry_run=dry_run)
            return bool(report.get("ok"))
        except Exception as exc:
            logger.error("反向同步失败: %s", exc)
            return False

    def _find_incremental_by_time(self, source_list: List[ActivityRecord], latest_time: datetime) -> List[ActivityRecord]:
        incremental = [act for act in source_list if act.start_time_obj and act.start_time_obj > latest_time]
        incremental.sort(key=lambda x: x.start_time_obj or datetime.min, reverse=True)
        return incremental

    def _download_incremental(self, activities: List[ActivityRecord]):
        downloaded = []
        for idx, act in enumerate(activities, 1):
            logger.info("[%d/%d] 下载 iGPSport: %s (%.1fkm)", idx, len(activities), act.start_time, act.distance / 1000)
            safe_start = sanitize_filename_component(act.start_time)
            filepath = os.path.join(self.download_dir, f"{safe_start}-{act.ride_id}.fit")

            if os.path.exists(filepath):
                if os.path.getsize(filepath) > 0:
                    downloaded.append((act, filepath))
                    continue
                os.remove(filepath)

            part_path = f"{filepath}.part"
            if os.path.exists(part_path):
                os.remove(part_path)

            if self.igpsport.download_file(act.ride_id, filepath):
                downloaded.append((act, filepath))
            time.sleep(0.3)
        return downloaded

    def _upload_to_onelap(self, file_list) -> int:
        uploaded = 0
        for idx, (act, filepath) in enumerate(file_list, 1):
            logger.info("[%d/%d] 上传到 OneLap: %s", idx, len(file_list), os.path.basename(filepath))
            if self.onelap.upload_file(filepath, expected_time=act.start_time_obj):
                uploaded += 1
        return uploaded

    def cleanup(self) -> None:
        self.onelap.close()


def run_reverse_sync(
    cfg: AppConfig,
    *,
    dry_run: bool = False,
    full: bool = False,
    download_dir: Optional[str] = None,
    tab=None,
    non_interactive: bool = False,
    headless: Optional[bool] = None,
) -> Dict[str, Any]:
    """Run iGPSport -> OneLap reverse sync using AppConfig."""
    if not (is_configured_credential(cfg.igpsport_username) and is_configured_credential(cfg.igpsport_password)):
        raise CycleSyncError(ErrorCode.CONFIG_INVALID, "反向同步需要配置有效的 [igpsport] 账号密码")
    if not (is_configured_credential(cfg.onelap_username) and is_configured_credential(cfg.onelap_password)):
        raise CycleSyncError(ErrorCode.CONFIG_INVALID, "反向同步需要配置有效的 [onelap] 账号密码")

    use_headless = cfg.headless_mode if headless is None else headless
    effective_dry_run = dry_run or (cfg.igpsport_to_onelap_mode == "preview" and not full)
    effective_full = full or (cfg.igpsport_to_onelap_mode == "full")

    from cyclesync.config import get_default_data_dir

    default_dl_dir = (
        os.path.join(get_default_data_dir(), "incremental_sync")
        if cfg._uses_xdg_layout
        else os.path.join(cfg.base_dir, "incremental_sync")
    )

    sync_config = {
        "igpsport": {
            "username": cfg.igpsport_username,
            "password": cfg.igpsport_password,
        },
        "onelap": {
            "username": cfg.onelap_username,
            "password": cfg.onelap_password,
            "tab": tab,
            "owns_tab": tab is None,
            "headless": use_headless,
            "non_interactive": non_interactive,
        },
        "download_dir": download_dir or default_dl_dir,
        "state_dir": cfg.state_dir,
    }

    sync = IncrementalSync(sync_config)
    try:
        return sync.run_with_report(dry_run=effective_dry_run, full=effective_full)
    finally:
        sync.cleanup()
