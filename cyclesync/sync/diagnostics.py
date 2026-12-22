"""Diagnostics (`status` and `doctor`) for CycleSync."""

import importlib
import os
import platform
import sys
import time
from typing import Any, Dict, List

from cyclesync import __version__
from cyclesync.browser import detect_browser_binary
from cyclesync.config import AppConfig, is_configured_credential, validate_config
from cyclesync.platforms.garmin_auth import (
    get_garmin_token_status,
    get_latest_activity_garmin_api,
    has_garmin_tokens,
)
from cyclesync.platforms.igpsport import IGPSportClient
from cyclesync.platforms.strava import get_latest_activity_strava
from cyclesync.state import load_json_state


def _summarize_download_state(state_file: str) -> Dict[str, Any]:
    state = load_json_state(state_file)
    downloaded_items = [v for v in state.values() if isinstance(v, dict) and v.get("downloaded")]
    latest_time = None
    latest_file = None
    for item in downloaded_items:
        t = item.get("activity_time") or ""
        if t and (latest_time is None or t > latest_time):
            latest_time = t
            latest_file = item.get("filename")
    return {
        "state_file": state_file,
        "exists": os.path.exists(state_file),
        "total_records": len(state),
        "downloaded_records": len(downloaded_items),
        "latest_activity_time": latest_time,
        "latest_filename": latest_file,
    }


def _summarize_strava_state(cfg: AppConfig) -> Dict[str, Any]:
    state = load_json_state(cfg.strava_state_file)
    uploaded_items = [v for v in state.values() if isinstance(v, dict) and v.get("uploaded")]
    now_ts = int(time.time())
    expires_at = cfg.strava_expires_at or 0
    return {
        "state_file": cfg.strava_state_file,
        "exists": os.path.exists(cfg.strava_state_file),
        "uploaded_records": len(uploaded_items),
        "athlete_id": cfg.strava_athlete_id or None,
        "athlete_name": cfg.strava_athlete_name or None,
        "has_refresh_token": bool(cfg.strava_refresh_token),
        "token_expires_at": expires_at,
        "token_valid": bool(cfg.strava_access_token and expires_at > now_ts),
        "gcj02_to_wgs84": cfg.strava_gcj02_to_wgs84,
    }


def _summarize_storage_dir(cfg: AppConfig) -> Dict[str, Any]:
    storage_dir = cfg.resolved_storage_dir
    exists = os.path.isdir(storage_dir)
    supported_exts = tuple(ext.lower() for ext in cfg.supported_formats)
    file_count = 0
    if exists:
        for entry in os.listdir(storage_dir):
            full = os.path.join(storage_dir, entry)
            if os.path.isfile(full) and entry.lower().endswith(supported_exts):
                file_count += 1
    return {
        "path": storage_dir,
        "exists": exists,
        "activity_file_count": file_count,
    }


def collect_status(cfg: AppConfig, *, live: bool = False) -> Dict[str, Any]:
    """Collect local sync status and optional live remote activity timestamps."""
    validation = validate_config(cfg)
    result: Dict[str, Any] = {
        "version": __version__,
        "config_path": cfg.config_path,
        "config_exists": cfg.config_exists,
        "config_valid": validation["valid"],
        "enabled_forward_targets": cfg.enabled_forward_targets(),
        "reverse_sync": {
            "enabled": cfg.igpsport_to_onelap_enable,
            "mode": cfg.igpsport_to_onelap_mode,
            "strategy": cfg.igpsport_to_onelap_strategy,
        },
        "platforms": {
            "onelap": {"configured": is_configured_credential(cfg.onelap_username) and is_configured_credential(cfg.onelap_password)},
            "xoss": {"enabled": cfg.xoss_enable_sync, "configured": is_configured_credential(cfg.xoss_username) and is_configured_credential(cfg.xoss_password)},
            "giant": {"enabled": cfg.giant_enable_sync, "configured": is_configured_credential(cfg.giant_username) and is_configured_credential(cfg.giant_password)},
            "igpsport": {"enabled": cfg.igpsport_enable_sync, "configured": is_configured_credential(cfg.igpsport_username) and is_configured_credential(cfg.igpsport_password)},
            "garmin": {
                "enabled": cfg.garmin_enable_sync,
                "region": cfg.garmin_region,
                "configured": (
                    (is_configured_credential(cfg.garmin_username) and is_configured_credential(cfg.garmin_password))
                    or has_garmin_tokens(cfg.state_dir, cfg.garmin_region)
                ),
                "oauth": get_garmin_token_status(cfg.state_dir, cfg.garmin_region),
            },
            "strava": {"enabled": cfg.strava_enable_sync, "configured": bool(cfg.strava_client_id and cfg.strava_client_secret and cfg.strava_refresh_token)},
        },
        "storage": _summarize_storage_dir(cfg),
        "onelap_download_state": _summarize_download_state(cfg.onelap_download_state_file),
        "strava_state": _summarize_strava_state(cfg),
    }

    if live:
        live_checks: Dict[str, Any] = {}
        if has_garmin_tokens(cfg.state_dir, cfg.garmin_region):
            try:
                latest = get_latest_activity_garmin_api(cfg.state_dir, region=cfg.garmin_region)
                live_checks["garmin"] = {
                    "ok": True,
                    "region": cfg.garmin_region,
                    "latest_activity_date": latest["activity_date"] if latest else None,
                    "activity_name": latest.get("name") if latest else None,
                }
            except Exception as exc:
                live_checks["garmin"] = {"ok": False, "region": cfg.garmin_region, "error": str(exc)}

        if cfg.strava_client_id and cfg.strava_client_secret and cfg.strava_refresh_token:
            try:
                latest = get_latest_activity_strava(cfg.config_path, require_enabled=False)
                live_checks["strava"] = {
                    "ok": True,
                    "latest_activity_date": latest["activity_date"] if latest else None,
                    "activity_name": latest.get("name") if latest else None,
                }
            except Exception as exc:
                live_checks["strava"] = {"ok": False, "error": str(exc)}

        if is_configured_credential(cfg.igpsport_username) and is_configured_credential(cfg.igpsport_password):
            try:
                client = IGPSportClient(cfg.igpsport_username, cfg.igpsport_password, state_dir=cfg.state_dir)
                latest = client.get_latest_activity_api()
                live_checks["igpsport"] = {
                    "ok": latest is not None,
                    "latest_activity_date": latest.get("activity_date") if latest else None,
                    "is_empty": bool(latest.get("is_empty")) if latest else None,
                }
            except Exception as exc:
                live_checks["igpsport"] = {"ok": False, "error": str(exc)}

        result["live"] = live_checks

    return result


def run_doctor(cfg: AppConfig) -> Dict[str, Any]:
    """Run environment, dependency, browser, and configuration diagnostics."""
    checks: List[Dict[str, Any]] = []

    checks.append(
        {
            "name": "python",
            "ok": sys.version_info >= (3, 8),
            "detail": f"{platform.python_version()} ({platform.system()} {platform.release()})",
        }
    )

    for pkg_name, import_name, required in [
        ("DrissionPage", "DrissionPage", True),
        ("requests", "requests", True),
    ]:
        try:
            mod = importlib.import_module(import_name)
            ver = getattr(mod, "__version__", "installed")
            checks.append({"name": f"package:{pkg_name}", "ok": True, "required": required, "detail": str(ver)})
        except ImportError:
            checks.append(
                {
                    "name": f"package:{pkg_name}",
                    "ok": False,
                    "required": required,
                    "detail": f"未安装 (pip install {pkg_name})",
                }
            )

    browser_path = detect_browser_binary()
    checks.append(
        {
            "name": "chromium_browser",
            "ok": bool(browser_path),
            "required": False,
            "detail": browser_path or "未检测到系统 Chrome/Chromium（若仅使用 Strava API 可忽略）",
        }
    )

    validation = validate_config(cfg)
    checks.append(
        {
            "name": "config",
            "ok": validation["valid"],
            "required": True,
            "detail": cfg.config_path if validation["valid"] else "; ".join(e["message"] for e in validation["errors"]),
        }
    )

    storage_dir = cfg.resolved_storage_dir
    probe = storage_dir
    while probe and not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    writable = bool(probe and os.access(probe, os.W_OK))
    checks.append(
        {
            "name": "storage_dir_writable",
            "ok": writable,
            "required": True,
            "detail": storage_dir,
        }
    )

    overall_ok = all(c["ok"] for c in checks if c.get("required", True))
    return {
        "healthy": overall_ok,
        "checks": checks,
        "config_validation": validation,
    }
