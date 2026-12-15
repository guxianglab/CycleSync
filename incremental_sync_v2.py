#!/usr/bin/env python3
"""Backward-compatible wrapper for iGPSport -> OneLap reverse incremental sync."""

import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from cyclesync.config import load_config  # noqa: E402
from cyclesync.output import configure_logging  # noqa: E402
from cyclesync.platforms.common import sanitize_filename_component  # noqa: E402
from cyclesync.platforms.igpsport import (  # noqa: E402
    ActivityRecord,
    IGPSportClient,
    parse_igpsport_activity_time,
)
from cyclesync.platforms.onelap import (  # noqa: E402
    OneLapClient,
    build_onelap_api_session,
    generate_onelap_sign_headers,
    get_onelap_auth_context,
    parse_onelap_activity_time,
    process_sign_params,
    rand_nonce,
    replace_empty_with_none,
    wait_for_onelap_login_result,
)
from cyclesync.sync.reverse import IncrementalSync, run_reverse_sync  # noqa: E402

__all__ = [
    "ActivityRecord",
    "IGPSportClient",
    "OneLapClient",
    "IncrementalSync",
    "run_reverse_sync",
    "generate_onelap_sign_headers",
    "process_sign_params",
    "rand_nonce",
    "replace_empty_with_none",
    "wait_for_onelap_login_result",
    "get_onelap_auth_context",
    "build_onelap_api_session",
    "parse_onelap_activity_time",
    "parse_igpsport_activity_time",
    "sanitize_filename_component",
]


def main() -> None:
    configure_logging("INFO")
    cfg = load_config()
    if not cfg.igpsport_username or not cfg.onelap_username:
        print("请在 settings.ini 中配置账号密码", file=sys.stderr)
        sys.exit(2)

    print("\n选择运行模式:")
    print("1. 预览模式（只比对，不下载不上传）")
    print("2. 完整同步（下载并上传增量）")
    choice = input("\n请输入选项 (1/2): ").strip()
    dry_run = choice == "1"

    report = run_reverse_sync(cfg, dry_run=dry_run)
    print("\n同步完成！" if report.get("ok") else "\n同步遇到问题")


if __name__ == "__main__":
    main()
