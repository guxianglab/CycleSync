"""Backward-compatible wrapper for FIT GCJ-02 -> WGS84 coordinate conversion."""

from cyclesync.transform.fit_coord import (
    cleanup_temp_file,
    convert_fit_gcj02_to_wgs84,
    gcj02_to_wgs84,
    get_strava_upload_path,
)

__all__ = [
    "gcj02_to_wgs84",
    "convert_fit_gcj02_to_wgs84",
    "get_strava_upload_path",
    "cleanup_temp_file",
]
