"""Persistence helpers for OneLap download state and Strava upload state."""

import json
import logging
import os
from datetime import datetime
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


def load_json_state(state_file: str) -> Dict[str, Any]:
    """Load a JSON dict state file, returning an empty dict on missing/corrupt file."""
    try:
        if os.path.exists(state_file) and os.path.getsize(state_file) > 0:
            with open(state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
    except Exception as exc:
        logger.warning("读取状态文件失败 %s: %s", state_file, exc)
    return {}


def save_json_state(state: Dict[str, Any], state_file: str) -> None:
    """Persist a JSON dict state file atomically where possible."""
    try:
        parent = os.path.dirname(os.path.abspath(state_file))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(state_file, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as exc:
        logger.warning("保存状态文件失败 %s: %s", state_file, exc)


def update_onelap_download_state(
    state: Dict[str, Any],
    record_id: str,
    activity: Dict[str, Any],
    filename: str,
    fit_url: str,
    activity_time: Optional[datetime] = None,
    downloaded: bool = True,
) -> None:
    """Record a downloaded OneLap activity in the in-memory state dict."""
    if not record_id:
        return
    state[record_id] = {
        "downloaded": downloaded,
        "filename": filename or "",
        "fitUrl": fit_url or "",
        "activity_time": activity_time.strftime("%Y-%m-%d %H:%M:%S") if activity_time else "",
        "created_at": activity.get("created_at"),
        "downloaded_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S") if downloaded else "",
        "name": str(activity.get("name") or ""),
    }


def build_strava_file_signature(file_path: str) -> str:
    """Build a local deduplication signature for a file uploaded to Strava."""
    stat = os.stat(file_path)
    return f"{os.path.basename(file_path)}|{stat.st_size}|{int(stat.st_mtime)}"
