"""Forward sync, download-only, and upload-only pipelines."""

from contextlib import nullcontext
import logging
import os
import time
from typing import Any, Dict, List, Optional, Sequence

from cyclesync.browser import browser_session
from cyclesync.config import AppConfig, is_configured_credential
from cyclesync.errors import CycleSyncError, ErrorCode
from cyclesync.platforms import SUPPORTED_TARGETS
from cyclesync.platforms.common import create_retry_session, parse_user_datetime
from cyclesync.platforms.garmin import (
    get_latest_activity_garmin,
    login_garmin_browser,
    upload_files_to_garmin,
)
from cyclesync.platforms.garmin_auth import (
    download_fit_file_garmin_api,
    fetch_activities_garmin_api,
    get_garmin_download_state_file,
    get_latest_activity_garmin_api,
    has_garmin_tokens,
    parse_garmin_activity_time,
    upload_files_to_garmin_api,
)
from cyclesync.platforms.giant import (
    get_latest_activity_giant,
    login_giant_browser,
    upload_files_to_giant,
)
from cyclesync.platforms.igpsport import (
    get_latest_activity_igpsport,
    login_igpsport_browser,
    upload_files_to_igpsport,
)
from cyclesync.platforms.onelap import (
    build_onelap_api_session,
    download_fit_file,
    fetch_activities,
    get_onelap_record_id,
    is_onelap_token_valid,
    load_onelap_auth_context,
    login_onelap_browser,
    parse_onelap_activity_time,
    upload_files_to_onelap_api,
)
from cyclesync.platforms.strava import (
    get_latest_activity_strava,
    upload_files_to_strava,
)
from cyclesync.platforms.xoss import (
    get_xoss_latest_activity,
    login_xoss_browser,
    parse_xoss_latest_activity_from_html,
    upload_files_to_xoss,
    wait_xoss_activity_page_ready,
)
from cyclesync.state import (
    filter_pending_files,
    get_upload_state_file,
    load_json_state,
    record_uploaded_files,
)
from cyclesync.sync.reverse import run_reverse_sync

logger = logging.getLogger(__name__)


SUPPORTED_SOURCES = ("onelap", "garmin")
ALL_UPLOAD_TARGETS = SUPPORTED_TARGETS + ("onelap",)


def _normalize_source(source: Optional[str]) -> str:
    val = str(source or "onelap").strip().lower()
    if val not in SUPPORTED_SOURCES:
        raise CycleSyncError(
            ErrorCode.INVALID_ARGUMENT,
            f"不支持的数据源: {val}，可选值: {', '.join(SUPPORTED_SOURCES)}",
            details={"source": val, "supported": list(SUPPORTED_SOURCES)},
        )
    return val


def _normalize_targets(targets: Optional[Sequence[str]], cfg: AppConfig, *, source: str = "onelap") -> List[str]:
    if targets is None:
        base = cfg.enabled_forward_targets()
        return [t for t in base if t != source]
    normalized: List[str] = []
    for raw in targets:
        for item in str(raw).split(","):
            name = item.strip().lower()
            if not name:
                continue
            if name not in ALL_UPLOAD_TARGETS:
                raise CycleSyncError(
                    ErrorCode.INVALID_ARGUMENT,
                    f"不支持的目标平台: {name}，可选值: {', '.join(ALL_UPLOAD_TARGETS)}",
                    details={"target": name, "supported": list(ALL_UPLOAD_TARGETS)},
                )
            if name == source:
                continue
            if name not in normalized:
                normalized.append(name)
    return normalized


def _collect_local_files(files: Sequence[str], cfg: AppConfig) -> List[str]:
    collected: List[str] = []
    supported_exts = tuple(ext.lower() for ext in cfg.supported_formats)
    for raw in files:
        path = os.path.abspath(raw)
        if not os.path.exists(path):
            raise CycleSyncError(ErrorCode.FILE_NOT_FOUND, f"文件或目录不存在: {path}", details={"path": path})
        if os.path.isdir(path):
            for entry in sorted(os.listdir(path)):
                full = os.path.join(path, entry)
                if os.path.isfile(full) and full.lower().endswith(supported_exts):
                    collected.append(full)
        else:
            collected.append(path)
    return collected


def _summarize_onelap_activities(activities: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    summaries = []
    for act in activities:
        dt = parse_onelap_activity_time(act)
        summaries.append(
            {
                "record_id": get_onelap_record_id(act),
                "name": str(act.get("name") or ""),
                "activity_time": dt.strftime("%Y-%m-%d %H:%M:%S") if dt else None,
                "distance_km": round(float(act.get("totalDistance") or 0) / 1000.0, 2),
                "elevation_m": act.get("elevation", 0),
            }
        )
    return summaries


def _summarize_garmin_activities(activities: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    summaries = []
    for act in activities:
        dt = parse_garmin_activity_time(act)
        summaries.append(
            {
                "record_id": str(act.get("activityId") or act.get("id") or ""),
                "name": str(act.get("activityName") or ""),
                "activity_time": dt.strftime("%Y-%m-%d %H:%M:%S") if dt else None,
                "distance_km": round(float(act.get("distance") or 0) / 1000.0, 2),
                "elevation_m": act.get("elevationGain", 0),
            }
        )
    return summaries


def _determine_benchmark(
    tab,
    cfg: AppConfig,
    targets: List[str],
    *,
    since: Optional[str] = None,
    full: bool = False,
    non_interactive: bool = False,
) -> Dict[str, Any]:
    """Determine benchmark timestamp using explicit --since/--full or priority chain."""
    if full or cfg.onelap_full_sync:
        return {
            "platform": "full",
            "latest_activity": None,
            "xoss_login_ok": False,
            "garmin_login_ok": False,
            "igpsport_empty_confirmed": False,
        }

    if since:
        dt = parse_user_datetime(since)
        return {
            "platform": "manual_since",
            "latest_activity": {
                "platform": "manual_since",
                "activity_date": dt.strftime("%Y-%m-%d %H:%M:%S"),
                "time_obj": dt,
            },
            "xoss_login_ok": False,
            "garmin_login_ok": False,
            "igpsport_empty_confirmed": False,
        }

    latest_sync_activity = None
    benchmark_platform = None
    xoss_login_ok = False
    garmin_login_ok = False
    igpsport_empty_confirmed = False

    # Priority 1: XOSS
    if "xoss" in targets and is_configured_credential(cfg.xoss_username) and is_configured_credential(cfg.xoss_password):
        logger.info("尝试使用行者(XOSS)作为同步基准...")
        try:
            xoss_login_ok = login_xoss_browser(tab, cfg.xoss_username, cfg.xoss_password)
            if xoss_login_ok:
                parsed = get_xoss_latest_activity(tab)
                if parsed:
                    latest_sync_activity = parsed
                    benchmark_platform = "xoss"
        except Exception as exc:
            logger.error("行者获取基准失败: %s", exc)
            xoss_login_ok = False

    # Priority 2: iGPSport
    if not latest_sync_activity and "igpsport" in targets and is_configured_credential(cfg.igpsport_username) and is_configured_credential(cfg.igpsport_password):
        logger.info("尝试使用 iGPSport 作为同步基准...")
        try:
            login_igpsport_browser(tab, cfg.igpsport_username, cfg.igpsport_password)
            result = get_latest_activity_igpsport(tab)
            if result:
                if result.get("is_empty"):
                    igpsport_empty_confirmed = True
                else:
                    latest_sync_activity = result
                    benchmark_platform = "igpsport"
        except Exception as exc:
            logger.error("iGPSport 获取基准失败: %s", exc)

    # Priority 3: Giant
    if not latest_sync_activity and "giant" in targets and is_configured_credential(cfg.giant_username) and is_configured_credential(cfg.giant_password):
        logger.info("尝试使用 Giant 作为同步基准...")
        try:
            login_giant_browser(tab, cfg.giant_username, cfg.giant_password)
            result = get_latest_activity_giant(tab)
            if result:
                latest_sync_activity = result
                benchmark_platform = "giant"
        except Exception as exc:
            logger.error("Giant 获取基准失败: %s", exc)

    # Priority 4: Garmin (prefer browserless OAuth API when tokens exist)
    if not latest_sync_activity and "garmin" in targets:
        if has_garmin_tokens(cfg.state_dir, cfg.garmin_region):
            logger.info("尝试使用 Garmin OAuth API 作为同步基准...")
            try:
                result = get_latest_activity_garmin_api(cfg.state_dir, region=cfg.garmin_region)
                if result:
                    latest_sync_activity = result
                    benchmark_platform = "garmin"
            except Exception as exc:
                logger.warning("Garmin API 获取基准失败，将回退浏览器方式: %s", exc)
        if not latest_sync_activity and is_configured_credential(cfg.garmin_username) and is_configured_credential(cfg.garmin_password):
            logger.info("尝试使用 Garmin 浏览器登录作为同步基准...")
            try:
                login_garmin_browser(
                    tab,
                    cfg.garmin_username,
                    cfg.garmin_password,
                    region=cfg.garmin_region,
                    non_interactive=non_interactive,
                )
                garmin_login_ok = True
                result = get_latest_activity_garmin(tab, region=cfg.garmin_region)
                if result:
                    latest_sync_activity = result
                    benchmark_platform = "garmin"
            except Exception as exc:
                logger.error("Garmin 获取基准失败: %s", exc)
                garmin_login_ok = False

    # Priority 5: Strava
    if not latest_sync_activity and "strava" in targets and cfg.strava_client_id and cfg.strava_client_secret and cfg.strava_refresh_token:
        logger.info("尝试使用 Strava 作为同步基准...")
        try:
            result = get_latest_activity_strava(cfg.config_path, require_enabled=False)
            if result:
                latest_sync_activity = result
                benchmark_platform = "strava"
        except Exception as exc:
            logger.error("Strava 获取基准失败: %s", exc)

    if not latest_sync_activity and not igpsport_empty_confirmed:
        raise CycleSyncError(
            ErrorCode.NO_BENCHMARK,
            "未能从任何平台获取最新活动记录，且未启用 --full 或 --since；为避免误触发全量同步，已中止。",
            details={"targets": targets},
        )

    return {
        "platform": benchmark_platform or ("igpsport_empty" if igpsport_empty_confirmed else None),
        "latest_activity": latest_sync_activity,
        "xoss_login_ok": xoss_login_ok,
        "garmin_login_ok": garmin_login_ok,
        "igpsport_empty_confirmed": igpsport_empty_confirmed,
    }


def _upload_to_targets(
    tab,
    cfg: AppConfig,
    targets: List[str],
    valid_files: List[str],
    *,
    xoss_login_ok: bool = False,
    garmin_login_ok: bool = False,
    non_interactive: bool = False,
) -> Dict[str, Any]:
    results: Dict[str, Any] = {}

    for target in targets:
        if target == "xoss":
            if not (is_configured_credential(cfg.xoss_username) and is_configured_credential(cfg.xoss_password)):
                results["xoss"] = {"status": "skipped", "reason": "not_configured"}
                continue
            up_file = get_upload_state_file(cfg.state_dir, "xoss")
            up_state = load_json_state(up_file)
            pending, dup_files = filter_pending_files(valid_files, up_state)
            if not pending:
                results["xoss"] = {"status": "ok", "skipped": len(dup_files), "success": 0, "reason": "all_duplicates"}
                continue
            try:
                if not xoss_login_ok:
                    xoss_login_ok = login_xoss_browser(tab, cfg.xoss_username, cfg.xoss_password)
                if not xoss_login_ok:
                    results["xoss"] = {"status": "failed", "error": "XOSS 登录失败"}
                else:
                    res = upload_files_to_xoss(tab, pending, batch_size=cfg.max_files_per_batch)
                    if res["ok"]:
                        record_uploaded_files(up_state, up_file, pending)
                    results["xoss"] = {"status": "ok" if res["ok"] else "failed", "skipped": len(dup_files), **res}
            except Exception as exc:
                results["xoss"] = {"status": "failed", "error": str(exc)}

        elif target == "giant":
            if not (is_configured_credential(cfg.giant_username) and is_configured_credential(cfg.giant_password)):
                results["giant"] = {"status": "skipped", "reason": "not_configured"}
                continue
            up_file = get_upload_state_file(cfg.state_dir, "giant")
            up_state = load_json_state(up_file)
            pending, dup_files = filter_pending_files(valid_files, up_state)
            if not pending:
                results["giant"] = {"status": "ok", "skipped": len(dup_files), "files": 0, "reason": "all_duplicates"}
                continue
            try:
                login_giant_browser(tab, cfg.giant_username, cfg.giant_password)
                ok = upload_files_to_giant(tab, pending, max_files_per_batch=cfg.max_files_per_batch)
                if ok:
                    record_uploaded_files(up_state, up_file, pending)
                results["giant"] = {"status": "ok" if ok else "failed", "files": len(pending), "skipped": len(dup_files)}
            except Exception as exc:
                results["giant"] = {"status": "failed", "error": str(exc)}

        elif target == "igpsport":
            if not (is_configured_credential(cfg.igpsport_username) and is_configured_credential(cfg.igpsport_password)):
                results["igpsport"] = {"status": "skipped", "reason": "not_configured"}
                continue
            up_file = get_upload_state_file(cfg.state_dir, "igpsport")
            up_state = load_json_state(up_file)
            pending, dup_files = filter_pending_files(valid_files, up_state)
            if not pending:
                results["igpsport"] = {"status": "ok", "skipped": len(dup_files), "files": 0, "reason": "all_duplicates"}
                continue
            try:
                login_igpsport_browser(tab, cfg.igpsport_username, cfg.igpsport_password)
                ok = upload_files_to_igpsport(tab, pending)
                if ok:
                    record_uploaded_files(up_state, up_file, pending)
                results["igpsport"] = {"status": "ok" if ok else "failed", "files": len(pending), "skipped": len(dup_files)}
            except Exception as exc:
                results["igpsport"] = {"status": "failed", "error": str(exc)}

        elif target == "garmin":
            if has_garmin_tokens(cfg.state_dir, cfg.garmin_region):
                try:
                    res = upload_files_to_garmin_api(
                        valid_files,
                        cfg.state_dir,
                        region=cfg.garmin_region,
                        gcj02_to_wgs84=cfg.garmin_gcj02_to_wgs84,
                    )
                    results["garmin"] = {"status": "ok" if res.get("ok") else "failed", **res}
                    continue
                except Exception as exc:
                    logger.warning("Garmin API 上传失败，尝试回退浏览器方式: %s", exc)
                    if tab is None:
                        results["garmin"] = {"status": "failed", "error": str(exc)}
                        continue
            if not (is_configured_credential(cfg.garmin_username) and is_configured_credential(cfg.garmin_password)):
                results["garmin"] = {"status": "skipped", "reason": "not_configured"}
                continue
            up_file = get_upload_state_file(cfg.state_dir, f"garmin_{cfg.garmin_region}")
            up_state = load_json_state(up_file)
            pending, dup_files = filter_pending_files(valid_files, up_state)
            if not pending:
                results["garmin"] = {"status": "ok", "skipped": len(dup_files), "files": 0, "mode": "browser", "reason": "all_duplicates"}
                continue
            try:
                if not garmin_login_ok:
                    login_garmin_browser(
                        tab,
                        cfg.garmin_username,
                        cfg.garmin_password,
                        region=cfg.garmin_region,
                        non_interactive=non_interactive,
                    )
                    garmin_login_ok = True
                ok = upload_files_to_garmin(
                    tab,
                    pending,
                    account=cfg.garmin_username,
                    password=cfg.garmin_password,
                    region=cfg.garmin_region,
                    gcj02_to_wgs84=cfg.garmin_gcj02_to_wgs84,
                    max_upload_files=cfg.garmin_max_upload_files,
                    default_batch_size=cfg.max_files_per_batch,
                    state_file=cfg.onelap_download_state_file,
                    non_interactive=non_interactive,
                )
                if ok:
                    record_uploaded_files(up_state, up_file, pending)
                results["garmin"] = {"status": "ok" if ok else "failed", "files": len(pending), "skipped": len(dup_files), "mode": "browser"}
            except Exception as exc:
                results["garmin"] = {"status": "failed", "error": str(exc)}

        elif target == "strava":
            if not (cfg.strava_client_id and cfg.strava_client_secret):
                results["strava"] = {"status": "skipped", "reason": "not_configured"}
                continue
            try:
                res = upload_files_to_strava(
                    valid_files,
                    cfg.config_path,
                    state_file=cfg.strava_state_file,
                    require_enabled=False,
                )
                results["strava"] = {"status": "ok" if res.get("ok") else "failed", **res}
            except Exception as exc:
                results["strava"] = {"status": "failed", "error": str(exc)}

        elif target == "onelap":
            up_file = get_upload_state_file(cfg.state_dir, "onelap")
            up_state = load_json_state(up_file)
            pending, dup_files = filter_pending_files(valid_files, up_state)
            if not pending:
                results["onelap"] = {"status": "ok", "skipped": len(dup_files), "success": 0, "reason": "all_duplicates"}
                continue
            try:
                cached = load_onelap_auth_context(cfg.state_dir)
                auth_ctx = None
                if cached:
                    probe_sess = create_retry_session()
                    try:
                        if is_onelap_token_valid(probe_sess, cached):
                            auth_ctx = cached
                    finally:
                        probe_sess.close()
                if not auth_ctx:
                    if tab is None:
                        results["onelap"] = {"status": "failed", "error": "OneLap 缓存 token 无效且无可用浏览器会话"}
                        continue
                    auth_ctx = login_onelap_browser(
                        tab,
                        cfg.onelap_username,
                        cfg.onelap_password,
                        non_interactive=non_interactive,
                        state_dir=cfg.state_dir,
                    )
                res = upload_files_to_onelap_api(pending, auth_ctx)
                if res.get("ok"):
                    record_uploaded_files(up_state, up_file, pending)
                results["onelap"] = {"status": "ok" if res.get("ok") else "failed", "skipped": len(dup_files), **res}
            except Exception as exc:
                results["onelap"] = {"status": "failed", "error": str(exc)}

    return results


def run_download(
    cfg: AppConfig,
    *,
    source: str = "onelap",
    since: Optional[str] = None,
    full: bool = False,
    output_dir: Optional[str] = None,
    limit: Optional[int] = None,
    dry_run: bool = False,
    non_interactive: bool = False,
    headless: Optional[bool] = None,
) -> Dict[str, Any]:
    """Download FIT files from OneLap or Garmin Connect without uploading to downstream platforms."""
    src = _normalize_source(source)
    storage_dir = os.path.abspath(output_dir) if output_dir else cfg.resolved_storage_dir

    if src == "garmin":
        if not has_garmin_tokens(cfg.state_dir, cfg.garmin_region):
            raise CycleSyncError(
                ErrorCode.AUTH_REQUIRED,
                f"尚未完成 Garmin ({cfg.garmin_region}) OAuth 授权，请先运行 `cyclesync garmin auth --region {cfg.garmin_region}`",
            )
        state_file = get_garmin_download_state_file(cfg.state_dir, cfg.garmin_region)
        latest_sync_activity = None
        if since and not full:
            dt = parse_user_datetime(since)
            latest_sync_activity = {"activity_date": dt.strftime("%Y-%m-%d %H:%M:%S"), "time_obj": dt}
        elif not full:
            state = load_json_state(state_file)
            times = [parse_garmin_activity_time(item) for item in state.values() if isinstance(item, dict) and item.get("downloaded")]
            times = [t for t in times if t]
            if times:
                max_dt = max(times)
                latest_sync_activity = {"activity_date": max_dt.strftime("%Y-%m-%d %H:%M:%S"), "time_obj": max_dt}

        activities = fetch_activities_garmin_api(
            cfg.state_dir,
            region=cfg.garmin_region,
            latest_sync_activity=latest_sync_activity,
            limit=limit,
        )
        summaries = _summarize_garmin_activities(activities)
        if dry_run:
            return {
                "dry_run": True,
                "source": "garmin",
                "region": cfg.garmin_region,
                "storage_dir": storage_dir,
                "benchmark": latest_sync_activity["activity_date"] if latest_sync_activity else None,
                "matched_count": len(activities),
                "downloaded_count": 0,
                "files": [],
                "activities": summaries,
            }

        state = load_json_state(state_file)
        downloaded_files: List[str] = []
        for act in activities:
            fp = download_fit_file_garmin_api(
                act,
                state,
                storage_dir=storage_dir,
                state_file=state_file,
                state_dir=cfg.state_dir,
                region=cfg.garmin_region,
            )
            if fp and fp not in downloaded_files:
                downloaded_files.append(fp)

        return {
            "dry_run": False,
            "source": "garmin",
            "region": cfg.garmin_region,
            "storage_dir": storage_dir,
            "benchmark": latest_sync_activity["activity_date"] if latest_sync_activity else None,
            "matched_count": len(activities),
            "downloaded_count": len(downloaded_files),
            "files": downloaded_files,
            "activities": summaries,
        }

    if not (is_configured_credential(cfg.onelap_username) and is_configured_credential(cfg.onelap_password)):
        raise CycleSyncError(ErrorCode.CONFIG_INVALID, "请先在 settings.ini 中配置有效的 [onelap] 账号和密码")

    latest_sync_activity = None
    if since and not full:
        dt = parse_user_datetime(since)
        latest_sync_activity = {"activity_date": dt.strftime("%Y-%m-%d %H:%M:%S"), "time_obj": dt}
    elif not full:
        # Use local download state's latest activity_time as default incremental marker if present
        state = load_json_state(cfg.onelap_download_state_file)
        times = []
        for item in state.values():
            if isinstance(item, dict) and item.get("downloaded"):
                dt = parse_onelap_activity_time(item)
                if dt:
                    times.append(dt)
        if times:
            max_dt = max(times)
            latest_sync_activity = {"activity_date": max_dt.strftime("%Y-%m-%d %H:%M:%S"), "time_obj": max_dt}

    use_headless = cfg.headless_mode if headless is None else headless

    session = create_retry_session()
    try:
        cached_auth = load_onelap_auth_context(cfg.state_dir)
        auth_context: Optional[Dict[str, Any]] = None
        if cached_auth and is_onelap_token_valid(session, cached_auth):
            logger.info("[OneLap] 复用本地缓存 Token，跳过浏览器启动")
            auth_context = cached_auth

        ctx = nullcontext(None) if auth_context else browser_session(headless=use_headless)
        with ctx as tab:
            if not auth_context:
                auth_context = login_onelap_browser(
                    tab,
                    cfg.onelap_username,
                    cfg.onelap_password,
                    non_interactive=non_interactive,
                    state_dir=cfg.state_dir,
                )
            session = build_onelap_api_session(auth_context.get("token", ""), auth_context.get("cookies", {}), session=session)
            activities = fetch_activities(session, auth_context, latest_sync_activity, limit=limit)
            summaries = _summarize_onelap_activities(activities)

            if dry_run:
                return {
                    "dry_run": True,
                    "source": "onelap",
                    "storage_dir": storage_dir,
                    "benchmark": latest_sync_activity["activity_date"] if latest_sync_activity else None,
                    "matched_count": len(activities),
                    "downloaded_count": 0,
                    "files": [],
                    "activities": summaries,
                }

            state = load_json_state(cfg.onelap_download_state_file)
            downloaded_files: List[str] = []
            for act in activities:
                fp = download_fit_file(
                    session,
                    act,
                    state,
                    storage_dir=storage_dir,
                    state_file=cfg.onelap_download_state_file,
                )
                if fp and fp not in downloaded_files:
                    downloaded_files.append(fp)

            return {
                "dry_run": False,
                "source": "onelap",
                "storage_dir": storage_dir,
                "benchmark": latest_sync_activity["activity_date"] if latest_sync_activity else None,
                "matched_count": len(activities),
                "downloaded_count": len(downloaded_files),
                "files": downloaded_files,
                "activities": summaries,
            }
    finally:
        session.close()


def run_upload(
    cfg: AppConfig,
    *,
    targets: Sequence[str],
    files: Sequence[str],
    dry_run: bool = False,
    non_interactive: bool = False,
    headless: Optional[bool] = None,
) -> Dict[str, Any]:
    """Upload local FIT/GPX/TCX files to one or more target platforms."""
    target_list = _normalize_targets(targets, cfg)
    if not target_list:
        raise CycleSyncError(ErrorCode.INVALID_ARGUMENT, "请至少指定一个目标平台 (--targets)")

    valid_files = _collect_local_files(files, cfg)
    if not valid_files:
        raise CycleSyncError(ErrorCode.FILE_NOT_FOUND, "未找到符合条件的可上传文件")

    if dry_run:
        return {
            "dry_run": True,
            "targets": target_list,
            "file_count": len(valid_files),
            "files": valid_files,
            "results": {},
        }

    needs_browser = any(
        t != "strava" and not (t == "garmin" and has_garmin_tokens(cfg.state_dir, cfg.garmin_region))
        for t in target_list
    )
    use_headless = cfg.headless_mode if headless is None else headless

    if needs_browser:
        with browser_session(headless=use_headless) as tab:
            results = _upload_to_targets(tab, cfg, target_list, valid_files, non_interactive=non_interactive)
    else:
        results = _upload_to_targets(None, cfg, target_list, valid_files, non_interactive=non_interactive)

    all_ok = all(item.get("status") in ("ok", "skipped") for item in results.values())
    return {
        "dry_run": False,
        "ok": all_ok,
        "targets": target_list,
        "file_count": len(valid_files),
        "files": valid_files,
        "results": results,
    }


def run_forward_sync(
    cfg: AppConfig,
    *,
    source: str = "onelap",
    targets: Optional[Sequence[str]] = None,
    since: Optional[str] = None,
    full: bool = False,
    dry_run: bool = False,
    include_reverse: Optional[bool] = None,
    skip_verify: bool = False,
    non_interactive: bool = False,
    headless: Optional[bool] = None,
) -> Dict[str, Any]:
    """Run the forward sync pipeline (OneLap or Garmin -> target platforms) with structured reporting."""
    src = _normalize_source(source)
    if src == "onelap":
        if not (is_configured_credential(cfg.onelap_username) and is_configured_credential(cfg.onelap_password)):
            raise CycleSyncError(ErrorCode.CONFIG_INVALID, "请先在 settings.ini 中配置有效的 [onelap] 账号和密码")
    elif src == "garmin":
        if not has_garmin_tokens(cfg.state_dir, cfg.garmin_region):
            raise CycleSyncError(
                ErrorCode.AUTH_REQUIRED,
                f"尚未完成 Garmin ({cfg.garmin_region}) OAuth 授权，请先运行 `cyclesync garmin auth --region {cfg.garmin_region}`",
            )

    target_list = _normalize_targets(targets, cfg, source=src)
    use_headless = cfg.headless_mode if headless is None else headless
    do_reverse = (cfg.igpsport_to_onelap_enable if include_reverse is None else include_reverse) if src == "onelap" else bool(include_reverse)

    session = create_retry_session()
    try:
        auth_context: Optional[Dict[str, Any]] = None
        if src == "onelap":
            cached_auth = load_onelap_auth_context(cfg.state_dir)
            if cached_auth and is_onelap_token_valid(session, cached_auth):
                logger.info("[OneLap] 复用本地缓存 Token")
                auth_context = cached_auth

        targets_need_browser = any(
            t != "strava"
            and not (t == "garmin" and has_garmin_tokens(cfg.state_dir, cfg.garmin_region))
            and not (t == "onelap" and load_onelap_auth_context(cfg.state_dir))
            for t in target_list
        )
        source_needs_browser = (src == "onelap" and auth_context is None)
        needs_browser = source_needs_browser or targets_need_browser or bool(do_reverse)
        if not needs_browser:
            logger.info("[CycleSync] 数据源(%s)与全部目标平台均已具备有效 Token，全程免浏览器执行", src)

        ctx = browser_session(headless=use_headless) if needs_browser else nullcontext(None)
        with ctx as tab:
            # Step 1: Authenticate source (OneLap browser only if cache missed/expired; Garmin uses OAuth token)
            if src == "onelap":
                if not auth_context:
                    auth_context = login_onelap_browser(
                        tab,
                        cfg.onelap_username,
                        cfg.onelap_password,
                        non_interactive=non_interactive,
                        state_dir=cfg.state_dir,
                    )
                session = build_onelap_api_session(auth_context.get("token", ""), auth_context.get("cookies", {}), session=session)

            # Step 2: Determine benchmark
            bench = _determine_benchmark(
                tab,
                cfg,
                target_list,
                since=since,
                full=full,
                non_interactive=non_interactive,
            )
            latest_sync_activity = bench["latest_activity"]

            # Step 3: Fetch (& download) activities
            downloaded_files: List[str] = []
            storage_dir = cfg.resolved_storage_dir
            if src == "garmin":
                activities = fetch_activities_garmin_api(
                    cfg.state_dir,
                    region=cfg.garmin_region,
                    latest_sync_activity=latest_sync_activity,
                )
                summaries = _summarize_garmin_activities(activities)
                if not dry_run:
                    gm_state_file = get_garmin_download_state_file(cfg.state_dir, cfg.garmin_region)
                    state = load_json_state(gm_state_file)
                    os.makedirs(storage_dir, exist_ok=True)
                    for act in activities:
                        fp = download_fit_file_garmin_api(
                            act,
                            state,
                            storage_dir=storage_dir,
                            state_file=gm_state_file,
                            state_dir=cfg.state_dir,
                            region=cfg.garmin_region,
                        )
                        if fp and fp not in downloaded_files:
                            downloaded_files.append(fp)
            else:
                activities = fetch_activities(session, auth_context, latest_sync_activity)
                summaries = _summarize_onelap_activities(activities)
                if not dry_run:
                    state = load_json_state(cfg.onelap_download_state_file)
                    os.makedirs(storage_dir, exist_ok=True)
                    for act in activities:
                        fp = download_fit_file(
                            session,
                            act,
                            state,
                            storage_dir=storage_dir,
                            state_file=cfg.onelap_download_state_file,
                        )
                        if fp and fp not in downloaded_files:
                            downloaded_files.append(fp)

            # Steps 4-8: Upload to targets
            upload_results: Dict[str, Any] = {}
            if not dry_run and downloaded_files:
                upload_results = _upload_to_targets(
                    tab,
                    cfg,
                    target_list,
                    downloaded_files,
                    xoss_login_ok=bench["xoss_login_ok"],
                    garmin_login_ok=bench["garmin_login_ok"],
                    non_interactive=non_interactive,
                )

            # Step 9: Verification (fast & non-blocking in non-interactive mode)
            verification: Dict[str, Any] = {"skipped": True}
            if not dry_run and not skip_verify and downloaded_files:
                verification = {"skipped": False}
                if "xoss" in target_list and bench["xoss_login_ok"]:
                    try:
                        tab.get("https://www.imxingzhe.com/workouts/list")
                        wait_xoss_activity_page_ready(tab, timeout=12)
                        parsed = parse_xoss_latest_activity_from_html(tab.html or "")
                        verification["xoss"] = parsed["activity_date"] if parsed else None
                        if not non_interactive:
                            time.sleep(15)
                    except Exception as exc:
                        verification["xoss_error"] = str(exc)
                elif "igpsport" in target_list:
                    latest_igp = get_latest_activity_igpsport(tab)
                    verification["igpsport"] = latest_igp.get("activity_date") if latest_igp else None
                elif "garmin" in target_list:
                    if has_garmin_tokens(cfg.state_dir, cfg.garmin_region):
                        latest_garmin = get_latest_activity_garmin_api(cfg.state_dir, region=cfg.garmin_region)
                    else:
                        latest_garmin = get_latest_activity_garmin(tab, region=cfg.garmin_region)
                    verification["garmin"] = latest_garmin.get("activity_date") if latest_garmin else None

            # Step 10: Reverse sync (iGPSport -> OneLap)
            reverse_result: Optional[Dict[str, Any]] = None
            if do_reverse:
                try:
                    reverse_result = run_reverse_sync(
                        cfg,
                        dry_run=dry_run,
                        tab=tab,
                        non_interactive=non_interactive,
                        headless=use_headless,
                    )
                except Exception as exc:
                    logger.error("反向同步失败: %s", exc)
                    reverse_result = {"ok": False, "error": str(exc)}

            uploads_ok = all(item.get("status") in ("ok", "skipped") for item in upload_results.values())
            reverse_ok = True if reverse_result is None else bool(reverse_result.get("ok"))

            return {
                "ok": uploads_ok and reverse_ok,
                "source": src,
                "dry_run": dry_run,
                "targets": target_list,
                "benchmark": {
                    "platform": bench["platform"],
                    "activity_date": latest_sync_activity["activity_date"] if latest_sync_activity else None,
                },
                "matched_activities": len(activities),
                "downloaded_count": len(downloaded_files),
                "downloaded_files": downloaded_files,
                "activities": summaries,
                "uploads": upload_results,
                "verification": verification,
                "reverse_sync": reverse_result,
            }
    finally:
        session.close()
