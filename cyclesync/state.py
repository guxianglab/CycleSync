"""Persistence helpers for OneLap download state and Strava upload state."""

import hashlib
import json
import logging
import os
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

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


def compute_file_sha256(file_path: str) -> str:
    """Compute SHA-256 hex digest of a file for content-based deduplication."""
    digest = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def get_upload_state_file(state_dir: str, platform: str) -> str:
    """Return the per-platform upload deduplication state file path."""
    safe = "".join(ch for ch in str(platform).lower() if ch.isalnum() or ch in ("_", "-"))
    return os.path.join(state_dir, f"upload_state_{safe}.json")


def filter_pending_files(valid_files: List[str], state: Dict[str, Any]) -> Tuple[List[str], List[str]]:
    """Split files into (pending_files, skipped_duplicate_files) using SHA-256 content hashes.

    Also deduplicates identical files appearing multiple times within the same batch.
    """
    pending: List[str] = []
    skipped: List[str] = []
    seen_in_batch = set()

    for file_path in valid_files:
        try:
            file_hash = compute_file_sha256(file_path)
        except OSError:
            pending.append(file_path)
            continue

        entry = state.get(file_hash)
        already_uploaded = isinstance(entry, dict) and bool(entry.get("uploaded"))
        if already_uploaded or file_hash in seen_in_batch:
            skipped.append(file_path)
            continue

        seen_in_batch.add(file_hash)
        pending.append(file_path)

    return pending, skipped


def record_uploaded_files(
    state: Dict[str, Any],
    state_file: str,
    files: List[str],
    *,
    note: str = "",
) -> None:
    """Record uploaded file hashes in a platform's deduplication state file."""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    changed = False
    for file_path in files:
        try:
            file_hash = compute_file_sha256(file_path)
        except OSError:
            continue
        state[file_hash] = {
            "uploaded": True,
            "file": os.path.basename(file_path),
            "size": os.path.getsize(file_path),
            "uploaded_at": now_str,
            **({"note": note} if note else {}),
        }
        changed = True
    if changed:
        save_json_state(state, state_file)


def build_strava_file_signature(file_path: str) -> str:
    """Build a local deduplication signature for a file uploaded to Strava."""
    stat = os.stat(file_path)
    return f"{os.path.basename(file_path)}|{stat.st_size}|{int(stat.st_mtime)}"
