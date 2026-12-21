"""DrissionPage ChromiumPage lifecycle management."""

import logging
import os
import shutil
import sys
from contextlib import contextmanager
from typing import Iterator, List, Optional

from cyclesync.errors import CycleSyncError, ErrorCode

logger = logging.getLogger(__name__)


def _detect_windows_registry_browsers() -> List[str]:
    """Query Windows Registry App Paths for Chrome/Edge binaries."""
    found: List[str] = []
    if os.name != "nt":
        return found
    try:
        import winreg

        for exe_name in ("chrome.exe", "msedge.exe"):
            subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
            for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    with winreg.OpenKey(root, subkey) as key:
                        val, _ = winreg.QueryValueEx(key, "")
                        if val and isinstance(val, str):
                            found.append(val.strip().strip('"'))
                except OSError:
                    continue
    except Exception:
        pass
    return found


def detect_browser_binary() -> Optional[str]:
    """Locate an installed Chrome/Chromium/Edge binary across Windows, macOS, and Linux."""
    candidates: List[str] = [
        os.environ.get("CHROME_BIN", "").strip(),
        os.environ.get("CHROMIUM_BIN", "").strip(),
        shutil.which("google-chrome") or "",
        shutil.which("chrome") or "",
        shutil.which("chromium") or "",
        shutil.which("chromium-browser") or "",
        shutil.which("msedge") or "",
    ]

    if os.name == "nt":
        program_files = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        program_files_x86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        local_appdata = os.environ.get("LOCALAPPDATA", "")
        win_roots = [p for p in (program_files, program_files_x86, local_appdata) if p]
        for base in win_roots:
            candidates.append(os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"))
        for base in win_roots:
            candidates.append(os.path.join(base, "Chromium", "Application", "chrome.exe"))
        for base in win_roots:
            candidates.append(os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"))
        candidates.extend(_detect_windows_registry_browsers())
    elif sys.platform == "darwin":
        candidates.extend(
            [
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Chromium.app/Contents/MacOS/Chromium",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                os.path.expanduser("~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            ]
        )
    else:
        candidates.extend(
            [
                "/usr/bin/google-chrome",
                "/usr/bin/google-chrome-stable",
                "/usr/bin/chromium",
                "/usr/bin/chromium-browser",
                "/usr/bin/microsoft-edge",
            ]
        )

    for path in candidates:
        if path and os.path.exists(path):
            return path
    return None


def _compute_window_geometry(headless: bool) -> tuple[int, int, int]:
    """Compute browser window size and position; avoid tkinter in headless mode."""
    if headless:
        return 1920, 1080, 0
    try:
        import tkinter as tk

        root = tk.Tk()
        screen_width = root.winfo_screenwidth()
        screen_height = root.winfo_screenheight()
        root.destroy()
        half_width = screen_width // 2
        return half_width, screen_height, half_width
    except Exception:
        return 960, 1080, 960


def create_browser_page(headless: bool = False):
    """Create and configure a DrissionPage ChromiumPage instance."""
    try:
        from DrissionPage import ChromiumOptions, ChromiumPage
    except ImportError as exc:
        raise CycleSyncError(
            ErrorCode.DEPENDENCY_MISSING,
            "缺少依赖 DrissionPage，请先安装: pip install DrissionPage",
            details={"package": "DrissionPage"},
        ) from exc

    width, height, x_pos = _compute_window_geometry(headless)

    options = ChromiumOptions()
    options.incognito()
    options.set_argument("--no-sandbox")
    options.set_argument("--disable-dev-shm-usage")
    options.set_argument("--disable-web-security")
    options.set_argument("--disable-features=VizDisplayCompositor")
    options.set_argument("--disable-blink-features=AutomationControlled")
    options.set_argument("--disable-extensions")
    options.auto_port()
    options.set_argument(f"--window-size={width},{height}")
    if not headless:
        options.set_argument(f"--window-position={x_pos},0")
    options.set_argument("--force-device-scale-factor=1")

    if os.name != "nt":
        browser_path = detect_browser_binary()
        if browser_path:
            options.set_paths(browser_path=browser_path)

    if headless:
        options.headless()
        logger.info("启用无头模式运行浏览器")
    else:
        logger.info("启用可视化模式运行浏览器")

    try:
        tab = ChromiumPage(options)
        logger.info("ChromiumPage 已启动")
        return tab
    except Exception as exc:
        raise CycleSyncError(
            ErrorCode.BROWSER_INIT_FAILED,
            f"启动 Chromium 浏览器失败: {exc}",
            details={"headless": headless},
        ) from exc


@contextmanager
def browser_session(headless: bool = False) -> Iterator[object]:
    """Context manager that guarantees ChromiumPage cleanup."""
    tab = create_browser_page(headless=headless)
    try:
        yield tab
    finally:
        try:
            tab.close()
            logger.info("浏览器已关闭")
        except Exception:
            pass
