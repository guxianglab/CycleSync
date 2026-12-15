"""Structured error codes and exception hierarchy for CycleSync."""

from enum import Enum
from typing import Any, Dict, Optional


class ErrorCode(str, Enum):
    """Machine-readable error codes for CLI JSON output and MCP responses."""

    CONFIG_NOT_FOUND = "CONFIG_NOT_FOUND"
    CONFIG_INVALID = "CONFIG_INVALID"
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    DEPENDENCY_MISSING = "DEPENDENCY_MISSING"
    BROWSER_INIT_FAILED = "BROWSER_INIT_FAILED"
    AUTH_FAILED = "AUTH_FAILED"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    AUTH_EXPIRED = "AUTH_EXPIRED"
    CAPTCHA_REQUIRED = "CAPTCHA_REQUIRED"
    NO_BENCHMARK = "NO_BENCHMARK"
    PLATFORM_ERROR = "PLATFORM_ERROR"
    DOWNLOAD_FAILED = "DOWNLOAD_FAILED"
    UPLOAD_FAILED = "UPLOAD_FAILED"
    FILE_NOT_FOUND = "FILE_NOT_FOUND"
    INTERNAL_ERROR = "INTERNAL_ERROR"


EXIT_CODE_MAP: Dict[ErrorCode, int] = {
    ErrorCode.CONFIG_NOT_FOUND: 2,
    ErrorCode.CONFIG_INVALID: 2,
    ErrorCode.INVALID_ARGUMENT: 2,
    ErrorCode.DEPENDENCY_MISSING: 3,
    ErrorCode.BROWSER_INIT_FAILED: 4,
    ErrorCode.AUTH_FAILED: 10,
    ErrorCode.CAPTCHA_REQUIRED: 11,
    ErrorCode.AUTH_EXPIRED: 12,
    ErrorCode.AUTH_REQUIRED: 13,
    ErrorCode.NO_BENCHMARK: 20,
    ErrorCode.PLATFORM_ERROR: 21,
    ErrorCode.UPLOAD_FAILED: 22,
    ErrorCode.DOWNLOAD_FAILED: 23,
    ErrorCode.FILE_NOT_FOUND: 30,
    ErrorCode.INTERNAL_ERROR: 1,
}


class CycleSyncError(Exception):
    """Base structured exception carrying an ErrorCode and optional details."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        details: Optional[Dict[str, Any]] = None,
        exit_code: Optional[int] = None,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        self.exit_code = exit_code if exit_code is not None else EXIT_CODE_MAP.get(code, 1)

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "code": self.code.value,
            "message": self.message,
        }
        if self.details:
            payload["details"] = self.details
        return payload
