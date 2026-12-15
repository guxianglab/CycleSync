#!/usr/bin/env python3
"""Backward-compatible entrypoint for SyncOnelapToXoss.py.

Preserves all legacy invocations:
  - python SyncOnelapToXoss.py
  - python SyncOnelapToXoss.py --strava-auth
  - python SyncOnelapToXoss.py --strava-test
  - python SyncOnelapToXoss.py --strava-upload-test <file>

Also forwards any modern `cyclesync` subcommand directly.
"""

import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from cyclesync.cli import run_cli  # noqa: E402

MODERN_SUBCOMMANDS = {
    "sync",
    "download",
    "upload",
    "reverse-sync",
    "status",
    "doctor",
    "config",
    "strava",
    "fit",
    "schema",
    "mcp",
}


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    # Legacy flags translation
    if "--strava-auth" in args:
        return run_cli(["strava", "auth"])

    if "--strava-test" in args:
        code = run_cli(["strava", "test"])
        if code == 0:
            print("STRAVA_TEST_OK")
        return code

    if "--strava-upload-test" in args:
        idx = args.index("--strava-upload-test")
        if idx + 1 >= len(args):
            print("请在 --strava-upload-test 后面提供文件路径", file=sys.stderr)
            return 2
        code = run_cli(["strava", "upload-test", args[idx + 1]])
        if code == 0:
            print("STRAVA_UPLOAD_TEST_OK")
        return code

    # Forward modern subcommands or --help/--version/--schema directly
    if args and (args[0] in MODERN_SUBCOMMANDS or args[0] in ("-h", "--help", "--version", "--schema")):
        return run_cli(args)

    # Default legacy behavior: run full sync pipeline
    return run_cli(["sync"] + args)


if __name__ == "__main__":
    sys.exit(main())
