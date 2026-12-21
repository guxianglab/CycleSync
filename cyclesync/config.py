"""Configuration loading, saving, masking, and validation for CycleSync."""

import configparser
import os
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from cyclesync.errors import CycleSyncError, ErrorCode

PLACEHOLDER_VALUES = {
    "",
    "13800138000",
    "139xxxxxx",
    "xxxxxx",
    "your_password_here",
    "your_password",
}

SECRET_KEYS = {
    "password",
    "client_secret",
    "access_token",
    "refresh_token",
}

DEFAULT_SETTINGS_TEMPLATE = """# OneLap到多平台数据同步工具配置文件

[app]
name = OneLap到多平台数据同步工具
version = 2.0.0
log_level = INFO
headless_mode = false
debug_mode = false

[onelap]
username =
password =

[xoss]
username =
password =
enable_sync = false

[giant]
username =
password =
enable_sync = false

[igpsport]
username =
password =
enable_sync = false

[garmin]
username =
password =
enable_sync = false
# 区域：cn（中国区 connect.garmin.cn）或 global（国际区 connect.garmin.com）
region = cn
# 留空时自动按区域决定（global 默认 true，cn 默认 false）
# gcj02_to_wgs84 = false
# Garmin 每批最多上传文件数；0 表示使用 [sync] max_files_per_batch
max_upload_files = 0

[strava]
enable_sync = false
client_id =
client_secret =
access_token =
refresh_token =
expires_at = 0
redirect_port = 8765
athlete_id =
athlete_name =
# OneLap FIT 使用 GCJ-02 坐标系，Strava 需要 WGS84；启用后上传前自动转换
gcj02_to_wgs84 = true

[sync]
storage_dir = ./downloads
supported_formats = .fit,.gpx,.tcx
max_file_size_mb = 50
max_files_per_batch = 5
# OneLap 是否强制全量下载 (true=全量下载并忽略各平台基准, false=按基准增量下载)
onelap_full_sync = false

[igpsport_to_onelap]
enable = false
mode = auto
strategy = time_based
"""


def get_default_config_dir() -> str:
    """Return OS-standard user configuration directory (XDG on Unix/macOS, APPDATA on Windows)."""
    if os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
        return os.path.join(base, "cyclesync")
    base = os.environ.get("XDG_CONFIG_HOME", "").strip() or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "cyclesync")


def get_default_state_dir() -> str:
    """Return OS-standard user state directory (XDG_STATE_HOME on Unix/macOS, LOCALAPPDATA on Windows)."""
    env_override = os.environ.get("CYCLESYNC_STATE_DIR", "").strip()
    if env_override:
        return os.path.abspath(env_override)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
        return os.path.join(base, "cyclesync", "state")
    base = os.environ.get("XDG_STATE_HOME", "").strip() or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "cyclesync")


def get_default_data_dir() -> str:
    """Return OS-standard user data directory (XDG_DATA_HOME on Unix/macOS, LOCALAPPDATA on Windows)."""
    env_override = os.environ.get("CYCLESYNC_DATA_DIR", "").strip()
    if env_override:
        return os.path.abspath(env_override)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
        return os.path.join(base, "cyclesync", "data")
    base = os.environ.get("XDG_DATA_HOME", "").strip() or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "cyclesync")


def get_app_dir() -> str:
    """Return runtime base directory: exe directory in frozen mode, repo root otherwise."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def resolve_config_path(config_path: Optional[str] = None) -> str:
    """Resolve settings.ini path following standard CLI & XDG precedence:

    1. Explicit --config argument
    2. CYCLESYNC_CONFIG environment variable
    3. Local ./settings.ini in CWD (only if it already exists)
    4. Standard XDG config path (~/.config/cyclesync/settings.ini)
    """
    if config_path:
        return os.path.abspath(config_path)
    env_path = os.environ.get("CYCLESYNC_CONFIG", "").strip()
    if env_path:
        return os.path.abspath(env_path)
    cwd_candidate = os.path.abspath("settings.ini")
    if os.path.exists(cwd_candidate):
        return cwd_candidate
    if getattr(sys, "frozen", False):
        frozen_candidate = os.path.join(get_app_dir(), "settings.ini")
        if os.path.exists(frozen_candidate):
            return frozen_candidate
    return os.path.join(get_default_config_dir(), "settings.ini")


def is_configured_credential(value: str) -> bool:
    """Return True if a credential value is present and not a template placeholder."""
    cleaned = (value or "").strip()
    return bool(cleaned) and cleaned not in PLACEHOLDER_VALUES


def mask_value(key: str, value: Any) -> Any:
    """Mask sensitive values for safe display to AI agents and logs."""
    if key.lower() not in SECRET_KEYS:
        return value
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= 4:
        return "****"
    return f"{text[:2]}****{text[-2:]}"


@dataclass
class AppConfig:
    """Typed runtime configuration loaded from settings.ini."""

    config_path: str = ""
    config_exists: bool = False

    # [app]
    log_level: str = "INFO"
    headless_mode: bool = False
    debug_mode: bool = False

    # [onelap]
    onelap_username: str = ""
    onelap_password: str = ""

    # [xoss]
    xoss_username: str = ""
    xoss_password: str = ""
    xoss_enable_sync: bool = True

    # [giant]
    giant_username: str = ""
    giant_password: str = ""
    giant_enable_sync: bool = False

    # [igpsport]
    igpsport_username: str = ""
    igpsport_password: str = ""
    igpsport_enable_sync: bool = False

    # [garmin]
    garmin_username: str = ""
    garmin_password: str = ""
    garmin_enable_sync: bool = False
    garmin_region: str = "cn"
    garmin_gcj02_to_wgs84: Optional[bool] = None
    garmin_max_upload_files: int = 0

    # [strava]
    strava_enable_sync: bool = False
    strava_client_id: str = ""
    strava_client_secret: str = ""
    strava_access_token: str = ""
    strava_refresh_token: str = ""
    strava_expires_at: int = 0
    strava_redirect_port: int = 8765
    strava_athlete_id: str = ""
    strava_athlete_name: str = ""
    strava_gcj02_to_wgs84: bool = True

    # [sync]
    storage_dir: str = "./downloads"
    supported_formats: List[str] = field(default_factory=lambda: [".fit", ".gpx", ".tcx"])
    max_file_size_mb: int = 50
    max_files_per_batch: int = 5
    onelap_full_sync: bool = False

    # [igpsport_to_onelap]
    igpsport_to_onelap_enable: bool = False
    igpsport_to_onelap_mode: str = "auto"
    igpsport_to_onelap_strategy: str = "time_based"

    @property
    def _uses_xdg_layout(self) -> bool:
        if not self.config_path:
            return True
        cfg_dir = os.path.abspath(os.path.dirname(os.path.abspath(self.config_path)))
        return cfg_dir == os.path.abspath(get_default_config_dir())

    @property
    def base_dir(self) -> str:
        if self.config_path:
            return os.path.dirname(os.path.abspath(self.config_path))
        return get_default_config_dir()

    @property
    def state_dir(self) -> str:
        if os.environ.get("CYCLESYNC_STATE_DIR", "").strip() or self._uses_xdg_layout:
            return get_default_state_dir()
        return self.base_dir

    @property
    def max_file_size_bytes(self) -> int:
        return self.max_file_size_mb * 1024 * 1024

    @property
    def onelap_download_state_file(self) -> str:
        return os.path.join(self.state_dir, "onelap_download_state.json")

    @property
    def strava_state_file(self) -> str:
        return os.path.join(self.state_dir, "strava_upload_state.json")

    @property
    def resolved_storage_dir(self) -> str:
        if os.path.isabs(self.storage_dir):
            return self.storage_dir
        if self._uses_xdg_layout and self.storage_dir in ("./downloads", "downloads", ""):
            return os.path.join(get_default_data_dir(), "downloads")
        return os.path.abspath(os.path.join(self.base_dir, self.storage_dir))

    def enabled_forward_targets(self) -> List[str]:
        """Return forward sync targets enabled in config, in priority order."""
        targets: List[str] = []
        if self.xoss_enable_sync and is_configured_credential(self.xoss_username) and is_configured_credential(self.xoss_password):
            targets.append("xoss")
        if self.igpsport_enable_sync and is_configured_credential(self.igpsport_username) and is_configured_credential(self.igpsport_password):
            targets.append("igpsport")
        if self.giant_enable_sync and is_configured_credential(self.giant_username) and is_configured_credential(self.giant_password):
            targets.append("giant")
        if self.garmin_enable_sync and is_configured_credential(self.garmin_username) and is_configured_credential(self.garmin_password):
            targets.append("garmin")
        if self.strava_enable_sync and self.strava_client_id and self.strava_client_secret:
            targets.append("strava")
        return targets

    def to_masked_dict(self) -> Dict[str, Dict[str, Any]]:
        """Serialize configuration with secrets masked."""
        return {
            "app": {
                "log_level": self.log_level,
                "headless_mode": self.headless_mode,
                "debug_mode": self.debug_mode,
            },
            "onelap": {
                "username": self.onelap_username,
                "password": mask_value("password", self.onelap_password),
                "configured": is_configured_credential(self.onelap_username) and is_configured_credential(self.onelap_password),
            },
            "xoss": {
                "enable_sync": self.xoss_enable_sync,
                "username": self.xoss_username,
                "password": mask_value("password", self.xoss_password),
                "configured": is_configured_credential(self.xoss_username) and is_configured_credential(self.xoss_password),
            },
            "giant": {
                "enable_sync": self.giant_enable_sync,
                "username": self.giant_username,
                "password": mask_value("password", self.giant_password),
                "configured": is_configured_credential(self.giant_username) and is_configured_credential(self.giant_password),
            },
            "igpsport": {
                "enable_sync": self.igpsport_enable_sync,
                "username": self.igpsport_username,
                "password": mask_value("password", self.igpsport_password),
                "configured": is_configured_credential(self.igpsport_username) and is_configured_credential(self.igpsport_password),
            },
            "garmin": {
                "enable_sync": self.garmin_enable_sync,
                "region": self.garmin_region,
                "gcj02_to_wgs84": (self.garmin_region == "global") if self.garmin_gcj02_to_wgs84 is None else self.garmin_gcj02_to_wgs84,
                "username": self.garmin_username,
                "password": mask_value("password", self.garmin_password),
                "max_upload_files": self.garmin_max_upload_files,
                "configured": is_configured_credential(self.garmin_username) and is_configured_credential(self.garmin_password),
            },
            "strava": {
                "enable_sync": self.strava_enable_sync,
                "client_id": self.strava_client_id,
                "client_secret": mask_value("client_secret", self.strava_client_secret),
                "access_token": mask_value("access_token", self.strava_access_token),
                "refresh_token": mask_value("refresh_token", self.strava_refresh_token),
                "expires_at": self.strava_expires_at,
                "redirect_port": self.strava_redirect_port,
                "athlete_id": self.strava_athlete_id,
                "athlete_name": self.strava_athlete_name,
                "gcj02_to_wgs84": self.strava_gcj02_to_wgs84,
                "configured": bool(self.strava_client_id and self.strava_client_secret and self.strava_refresh_token),
            },
            "sync": {
                "storage_dir": self.storage_dir,
                "resolved_storage_dir": self.resolved_storage_dir,
                "supported_formats": self.supported_formats,
                "max_file_size_mb": self.max_file_size_mb,
                "max_files_per_batch": self.max_files_per_batch,
                "onelap_full_sync": self.onelap_full_sync,
            },
            "igpsport_to_onelap": {
                "enable": self.igpsport_to_onelap_enable,
                "mode": self.igpsport_to_onelap_mode,
                "strategy": self.igpsport_to_onelap_strategy,
            },
        }


def load_config(config_path: Optional[str] = None, required: bool = False) -> AppConfig:
    """Load AppConfig from INI file, falling back to defaults when not required."""
    resolved = resolve_config_path(config_path)
    cfg = AppConfig(config_path=resolved, config_exists=os.path.exists(resolved))

    if not cfg.config_exists:
        if required:
            raise CycleSyncError(
                ErrorCode.CONFIG_NOT_FOUND,
                f"配置文件不存在: {resolved}",
                details={"config_path": resolved},
            )
        return cfg

    parser = configparser.ConfigParser()
    try:
        parser.read(resolved, encoding="utf-8-sig")
    except Exception as exc:
        raise CycleSyncError(
            ErrorCode.CONFIG_INVALID,
            f"解析配置文件失败: {exc}",
            details={"config_path": resolved},
        ) from exc

    cfg.log_level = parser.get("app", "log_level", fallback="INFO").strip()
    cfg.headless_mode = parser.getboolean("app", "headless_mode", fallback=False)
    cfg.debug_mode = parser.getboolean("app", "debug_mode", fallback=False)

    cfg.onelap_username = parser.get("onelap", "username", fallback="").strip()
    cfg.onelap_password = parser.get("onelap", "password", fallback="").strip()

    cfg.xoss_username = parser.get("xoss", "username", fallback="").strip()
    cfg.xoss_password = parser.get("xoss", "password", fallback="").strip()
    cfg.xoss_enable_sync = parser.getboolean("xoss", "enable_sync", fallback=True)

    cfg.giant_username = parser.get("giant", "username", fallback="").strip()
    cfg.giant_password = parser.get("giant", "password", fallback="").strip()
    cfg.giant_enable_sync = parser.getboolean("giant", "enable_sync", fallback=False)

    cfg.igpsport_username = parser.get("igpsport", "username", fallback="").strip()
    cfg.igpsport_password = parser.get("igpsport", "password", fallback="").strip()
    cfg.igpsport_enable_sync = parser.getboolean("igpsport", "enable_sync", fallback=False)

    cfg.garmin_username = parser.get("garmin", "username", fallback="").strip()
    cfg.garmin_password = parser.get("garmin", "password", fallback="").strip()
    cfg.garmin_enable_sync = parser.getboolean("garmin", "enable_sync", fallback=False)
    raw_garmin_region = parser.get("garmin", "region", fallback="cn").strip().lower()
    if raw_garmin_region in ("global", "com", "intl", "international", "en", "us"):
        cfg.garmin_region = "global"
    elif raw_garmin_region in ("", "cn", "china", "zh", "zh-cn"):
        cfg.garmin_region = "cn"
    else:
        cfg.garmin_region = raw_garmin_region
    if parser.has_option("garmin", "gcj02_to_wgs84") and parser.get("garmin", "gcj02_to_wgs84").strip():
        cfg.garmin_gcj02_to_wgs84 = parser.getboolean("garmin", "gcj02_to_wgs84")
    else:
        cfg.garmin_gcj02_to_wgs84 = None
    cfg.garmin_max_upload_files = parser.getint("garmin", "max_upload_files", fallback=0)

    cfg.strava_enable_sync = parser.getboolean("strava", "enable_sync", fallback=False)
    cfg.strava_client_id = parser.get("strava", "client_id", fallback="").strip()
    cfg.strava_client_secret = parser.get("strava", "client_secret", fallback="").strip()
    cfg.strava_access_token = parser.get("strava", "access_token", fallback="").strip()
    cfg.strava_refresh_token = parser.get("strava", "refresh_token", fallback="").strip()
    cfg.strava_expires_at = parser.getint("strava", "expires_at", fallback=0)
    cfg.strava_redirect_port = parser.getint("strava", "redirect_port", fallback=8765)
    cfg.strava_athlete_id = parser.get("strava", "athlete_id", fallback="").strip()
    cfg.strava_athlete_name = parser.get("strava", "athlete_name", fallback="").strip()
    cfg.strava_gcj02_to_wgs84 = parser.getboolean("strava", "gcj02_to_wgs84", fallback=True)

    cfg.storage_dir = parser.get("sync", "storage_dir", fallback="./downloads").strip()
    formats_str = parser.get("sync", "supported_formats", fallback=".fit,.gpx,.tcx")
    cfg.supported_formats = [fmt.strip().lower() for fmt in formats_str.split(",") if fmt.strip()]
    cfg.max_file_size_mb = parser.getint("sync", "max_file_size_mb", fallback=50)
    cfg.max_files_per_batch = parser.getint("sync", "max_files_per_batch", fallback=5)
    cfg.onelap_full_sync = parser.getboolean("sync", "onelap_full_sync", fallback=False)

    cfg.igpsport_to_onelap_enable = parser.getboolean("igpsport_to_onelap", "enable", fallback=False)
    cfg.igpsport_to_onelap_mode = parser.get("igpsport_to_onelap", "mode", fallback="auto").strip()
    cfg.igpsport_to_onelap_strategy = parser.get("igpsport_to_onelap", "strategy", fallback="time_based").strip()

    return cfg


def update_ini_values(config_path: str, section: str, updates: Dict[str, Any]) -> None:
    """Update keys in a section of settings.ini, creating section/file if needed."""
    if not updates:
        return
    parser = configparser.ConfigParser()
    if os.path.exists(config_path):
        parser.read(config_path, encoding="utf-8-sig")
    if not parser.has_section(section):
        parser.add_section(section)
    for key, value in updates.items():
        parser.set(section, key, "" if value is None else str(value))
    parent = os.path.dirname(os.path.abspath(config_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(config_path, "w", encoding="utf-8") as f:
        parser.write(f)


def get_ini_value(config_path: str, section: str, key: str) -> Optional[str]:
    """Read a raw key from settings.ini."""
    if not os.path.exists(config_path):
        raise CycleSyncError(
            ErrorCode.CONFIG_NOT_FOUND,
            f"配置文件不存在: {config_path}",
            details={"config_path": config_path},
        )
    parser = configparser.ConfigParser()
    parser.read(config_path, encoding="utf-8-sig")
    if not parser.has_section(section) or not parser.has_option(section, key):
        return None
    return parser.get(section, key)


def init_config_file(config_path: str, force: bool = False) -> Tuple[str, bool]:
    """Create settings.ini from settings.ini.example or built-in template.

    Returns:
        (config_path, created)
    """
    resolved = os.path.abspath(config_path)
    if os.path.exists(resolved) and not force:
        return resolved, False

    parent = os.path.dirname(resolved)
    if parent:
        os.makedirs(parent, exist_ok=True)

    example_path = os.path.join(get_app_dir(), "settings.ini.example")
    if os.path.exists(example_path):
        with open(example_path, "r", encoding="utf-8-sig") as src:
            content = src.read()
    else:
        content = DEFAULT_SETTINGS_TEMPLATE

    with open(resolved, "w", encoding="utf-8") as dst:
        dst.write(content)
    return resolved, True


def validate_config(cfg: AppConfig) -> Dict[str, Any]:
    """Validate an AppConfig and return structured issues & warnings."""
    errors: List[Dict[str, str]] = []
    warnings: List[Dict[str, str]] = []

    if not cfg.config_exists:
        errors.append({
            "section": "file",
            "field": "settings.ini",
            "message": f"配置文件不存在: {cfg.config_path}",
        })
        return {"valid": False, "errors": errors, "warnings": warnings}

    if not is_configured_credential(cfg.onelap_username) or not is_configured_credential(cfg.onelap_password):
        warnings.append({
            "section": "onelap",
            "field": "username/password",
            "message": "OneLap 账号或密码未配置或仍为示例占位值",
        })

    for section, enabled, user, pwd in [
        ("xoss", cfg.xoss_enable_sync, cfg.xoss_username, cfg.xoss_password),
        ("giant", cfg.giant_enable_sync, cfg.giant_username, cfg.giant_password),
        ("igpsport", cfg.igpsport_enable_sync, cfg.igpsport_username, cfg.igpsport_password),
        ("garmin", cfg.garmin_enable_sync, cfg.garmin_username, cfg.garmin_password),
    ]:
        if enabled:
            if not is_configured_credential(user) or not is_configured_credential(pwd):
                errors.append({
                    "section": section,
                    "field": "username/password",
                    "message": f"[{section}] 已启用同步，但账号或密码未配置/仍为占位值",
                })

    if cfg.garmin_region not in ("cn", "global"):
        errors.append({
            "section": "garmin",
            "field": "region",
            "message": f"[garmin] region 无效: {cfg.garmin_region}，可选值: cn, global",
        })

    if cfg.strava_enable_sync:
        if not cfg.strava_client_id or not cfg.strava_client_secret:
            errors.append({
                "section": "strava",
                "field": "client_id/client_secret",
                "message": "[strava] 已启用同步，但缺少 client_id 或 client_secret",
            })
        if not cfg.strava_refresh_token:
            warnings.append({
                "section": "strava",
                "field": "refresh_token",
                "message": "[strava] 尚未完成 OAuth 授权，请运行 `cyclesync strava auth`",
            })

    if cfg.igpsport_to_onelap_enable:
        if not is_configured_credential(cfg.igpsport_username) or not is_configured_credential(cfg.igpsport_password):
            errors.append({
                "section": "igpsport_to_onelap",
                "field": "igpsport.username/password",
                "message": "反向同步已启用，但 [igpsport] 账号密码未配置",
            })
        if not is_configured_credential(cfg.onelap_username) or not is_configured_credential(cfg.onelap_password):
            errors.append({
                "section": "igpsport_to_onelap",
                "field": "onelap.username/password",
                "message": "反向同步已启用，但 [onelap] 账号密码未配置",
            })

    if cfg.max_files_per_batch <= 0:
        errors.append({
            "section": "sync",
            "field": "max_files_per_batch",
            "message": "max_files_per_batch 必须大于 0",
        })

    if cfg.max_file_size_mb <= 0:
        errors.append({
            "section": "sync",
            "field": "max_file_size_mb",
            "message": "max_file_size_mb 必须大于 0",
        })

    return {
        "valid": len(errors) == 0,
        "config_path": cfg.config_path,
        "enabled_forward_targets": cfg.enabled_forward_targets(),
        "reverse_sync_enabled": cfg.igpsport_to_onelap_enable,
        "errors": errors,
        "warnings": warnings,
    }
