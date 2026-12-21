"""Dedicated standalone GUI launcher entrypoint (used for cyclesync-gui.exe --noconsole)."""

import sys

from cyclesync.gui import run_gui_server


def main() -> int:
    return run_gui_server(open_browser=True)


if __name__ == "__main__":
    sys.exit(main())
