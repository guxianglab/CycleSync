"""FIT 文件坐标系转换模块（纯 Python 标准库实现，零第三方依赖）

将 FIT 二进制文件中的 GPS 坐标从 GCJ-02（火星坐标系）原地转换为 WGS84（国际标准坐标系），
并自动重算 FIT CRC-16 校验和。

相比全量反序列化再重编码：
- 零第三方依赖（无需 garmin-fit-sdk）
- 原地修改 sint32 坐标字节，100% 无损保留所有未知字段、开发者扩展字段与原始文件结构
- 速度更快，兼容支持压缩时间戳头（Compressed Timestamp Header）与多段拼接 FIT 文件
"""

import logging
import math
import os
import struct
import tempfile
import traceback
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ============================================================
# GCJ-02 <-> WGS84 坐标转换算法
# 来源: coordTransform_py (wandergis/coordTransform_py) 标准实现
# ============================================================

pi = 3.1415926535897932384626
a = 6378245.0  # 长半轴
ee = 0.00669342162296594323  # 偏心率平方

# FIT 坐标单位转换常量
SEMICIRCLES_TO_DEGREES = 180.0 / (2 ** 31)
DEGREES_TO_SEMICIRCLES = (2 ** 31) / 180.0
FIT_SINT32_INVALID = 0x7FFFFFFF


def _out_of_china(lng: float, lat: float) -> bool:
    """判断是否在国内（粗略判断），不在国内不做偏移"""
    return not (73.66 < lng < 135.05 and 3.86 < lat < 53.55)


def _transform_lat(lng: float, lat: float) -> float:
    ret = (
        -100.0
        + 2.0 * lng
        + 3.0 * lat
        + 0.2 * lat * lat
        + 0.1 * lng * lat
        + 0.2 * math.sqrt(math.fabs(lng))
    )
    ret += (20.0 * math.sin(6.0 * lng * pi) + 20.0 * math.sin(2.0 * lng * pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(lat * pi) + 40.0 * math.sin(lat / 3.0 * pi)) * 2.0 / 3.0
    ret += (160.0 * math.sin(lat / 12.0 * pi) + 320 * math.sin(lat * pi / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lng(lng: float, lat: float) -> float:
    ret = (
        300.0
        + lng
        + 2.0 * lat
        + 0.1 * lng * lng
        + 0.1 * lng * lat
        + 0.1 * math.sqrt(math.fabs(lng))
    )
    ret += (20.0 * math.sin(6.0 * lng * pi) + 20.0 * math.sin(2.0 * lng * pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(lng * pi) + 40.0 * math.sin(lng / 3.0 * pi)) * 2.0 / 3.0
    ret += (150.0 * math.sin(lng / 12.0 * pi) + 300.0 * math.sin(lng / 30.0 * pi)) * 2.0 / 3.0
    return ret


def gcj02_to_wgs84(lng: float, lat: float) -> Tuple[float, float]:
    """GCJ-02 坐标转 WGS84 坐标（经度, 纬度）"""
    if _out_of_china(lng, lat):
        return lng, lat
    dlat = _transform_lat(lng - 105.0, lat - 35.0)
    dlng = _transform_lng(lng - 105.0, lat - 35.0)
    radlat = lat / 180.0 * pi
    magic = math.sin(radlat)
    magic = 1 - ee * magic * magic
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((a * (1 - ee)) / (magic * sqrtmagic) * pi)
    dlng = (dlng * 180.0) / (a / sqrtmagic * math.cos(radlat) * pi)
    mglat = lat + dlat
    mglng = lng + dlng
    return lng * 2 - mglng, lat * 2 - mglat


def _semicircles_to_degrees(semicircles: int) -> float:
    return semicircles * SEMICIRCLES_TO_DEGREES


def _degrees_to_semicircles(degrees: float) -> int:
    return int(round(degrees * DEGREES_TO_SEMICIRCLES))


def _convert_position_pair(lat_semi: Optional[int], lng_semi: Optional[int]) -> Optional[Tuple[int, int]]:
    """转换单个坐标对：semicircles(GCJ-02) -> semicircles(WGS84)"""
    if lat_semi is None or lng_semi is None:
        return None
    if lat_semi == FIT_SINT32_INVALID or lng_semi == FIT_SINT32_INVALID:
        return None
    lat_deg = _semicircles_to_degrees(lat_semi)
    lng_deg = _semicircles_to_degrees(lng_semi)
    if not (-90.0 <= lat_deg <= 90.0 and -180.0 <= lng_deg <= 180.0):
        return None
    wgs_lng, wgs_lat = gcj02_to_wgs84(lng_deg, lat_deg)
    return _degrees_to_semicircles(wgs_lat), _degrees_to_semicircles(wgs_lng)


# ============================================================
# FIT 二进制协议 CRC-16 与原地坐标改写
# ============================================================

_CRC_TABLE = (
    0x0000, 0xCC01, 0xD801, 0x1400, 0xF001, 0x3C00, 0x2800, 0xE401,
    0xA001, 0x6C00, 0x7800, 0xB401, 0x5000, 0x9C01, 0x8801, 0x4400,
)

# FIT 全局消息号 -> [(lat_field_def_num, lng_field_def_num), ...]
# 依据 Garmin FIT Profile 官方定义（均为 sint32, base_type 0x85, 4 bytes）
MESG_NUM_SESSION = 18
MESG_NUM_LAP = 19
MESG_NUM_RECORD = 20
MESG_NUM_COURSE_POINT = 32

POSITION_FIELD_NUM_PAIRS: Dict[int, List[Tuple[int, int]]] = {
    MESG_NUM_RECORD: [
        (0, 1),    # position_lat, position_long
    ],
    MESG_NUM_LAP: [
        (3, 4),    # start_position_lat, start_position_long
        (5, 6),    # end_position_lat, end_position_long
    ],
    MESG_NUM_SESSION: [
        (3, 4),    # start_position_lat, start_position_long
        (29, 30),  # nec_lat, nec_long
        (31, 32),  # swc_lat, swc_long
        (38, 39),  # end_position_lat, end_position_long
    ],
    MESG_NUM_COURSE_POINT: [
        (2, 3),    # position_lat, position_long
    ],
}


def compute_fit_crc16(data: bytes) -> int:
    """计算标准 Garmin FIT CRC-16 校验和。"""
    crc = 0
    for byte in data:
        tmp = _CRC_TABLE[crc & 0xF]
        crc = (crc >> 4) & 0x0FFF
        crc = crc ^ tmp ^ _CRC_TABLE[byte & 0xF]
        tmp = _CRC_TABLE[crc & 0xF]
        crc = (crc >> 4) & 0x0FFF
        crc = crc ^ tmp ^ _CRC_TABLE[(byte >> 4) & 0xF]
    return crc


def transform_fit_bytes_gcj02_to_wgs84(raw_bytes: bytes) -> Tuple[bytes, int, int]:
    """原地将 FIT 字节流中的中国境内坐标从 GCJ-02 转换为 WGS84。

    Returns:
        (new_bytes, converted_count, skipped_count)
    """
    buf = bytearray(raw_bytes)
    total_len = len(buf)
    if total_len < 14:
        raise ValueError("FIT 文件过短")

    converted_count = 0
    skipped_count = 0
    file_offset = 0

    while file_offset < total_len:
        if file_offset + 12 > total_len:
            raise ValueError(f"FIT 文件头不完整 (offset={file_offset})")

        header_size = buf[file_offset]
        if header_size < 12 or file_offset + header_size > total_len:
            raise ValueError(f"无效的 FIT header_size={header_size}")

        data_size = struct.unpack_from("<I", buf, file_offset + 4)[0]
        magic = bytes(buf[file_offset + 8 : file_offset + 12])
        if magic != b".FIT":
            raise ValueError(f"无效的 FIT 魔数: {magic!r}")

        data_start = file_offset + header_size
        data_end = data_start + data_size
        if data_end + 2 > total_len:
            raise ValueError(f"FIT 数据区越界: data_end={data_end}, total_len={total_len}")

        header_crc = struct.unpack_from("<H", buf, file_offset + 12)[0] if header_size >= 14 else 0

        # local_mesg_num -> (endian_char, total_msg_size, [(lat_offset, lng_offset), ...])
        local_defs: Dict[int, Tuple[str, int, List[Tuple[int, int]]]] = {}
        pos = data_start
        chunk_converted = 0

        while pos < data_end:
            rec_header = buf[pos]
            pos += 1

            if rec_header & 0x80:
                # Compressed Timestamp Data Message
                local_num = (rec_header >> 5) & 0x03
                is_definition = False
                has_dev_data = False
            else:
                local_num = rec_header & 0x0F
                is_definition = bool(rec_header & 0x40)
                has_dev_data = bool(rec_header & 0x20)

            if is_definition:
                if pos + 5 > data_end:
                    raise ValueError("FIT Definition Message 不完整")
                architecture = buf[pos + 1]
                endian = ">" if architecture == 1 else "<"
                global_mesg_num = struct.unpack_from(f"{endian}H", buf, pos + 2)[0]
                num_fields = buf[pos + 4]
                pos += 5

                if pos + num_fields * 3 > data_end:
                    raise ValueError("FIT Definition 字段表越界")

                field_offsets: Dict[int, Tuple[int, int, int]] = {}
                msg_size = 0
                for _ in range(num_fields):
                    f_num = buf[pos]
                    f_size = buf[pos + 1]
                    f_type = buf[pos + 2]
                    field_offsets[f_num] = (msg_size, f_size, f_type)
                    msg_size += f_size
                    pos += 3

                if has_dev_data:
                    if pos >= data_end:
                        raise ValueError("FIT Developer 字段数量越界")
                    num_dev_fields = buf[pos]
                    pos += 1
                    if pos + num_dev_fields * 3 > data_end:
                        raise ValueError("FIT Developer 字段表越界")
                    for _ in range(num_dev_fields):
                        dev_size = buf[pos + 1]
                        msg_size += dev_size
                        pos += 3

                coord_pairs: List[Tuple[int, int]] = []
                for lat_fnum, lng_fnum in POSITION_FIELD_NUM_PAIRS.get(global_mesg_num, ()):
                    if lat_fnum in field_offsets and lng_fnum in field_offsets:
                        lat_off, lat_sz, lat_type = field_offsets[lat_fnum]
                        lng_off, lng_sz, lng_type = field_offsets[lng_fnum]
                        # sint32: size == 4, base type number == 5 (0x85)
                        if lat_sz == 4 and lng_sz == 4 and (lat_type & 0x1F) == 5 and (lng_type & 0x1F) == 5:
                            coord_pairs.append((lat_off, lng_off))

                local_defs[local_num] = (endian, msg_size, coord_pairs)
            else:
                if local_num not in local_defs:
                    raise ValueError(f"遇到未定义的 local_mesg_num={local_num} (pos={pos})")
                endian, msg_size, coord_pairs = local_defs[local_num]
                if pos + msg_size > data_end:
                    raise ValueError(f"FIT Data Message 越界 (pos={pos}, size={msg_size})")

                if coord_pairs:
                    fmt = f"{endian}i"
                    for lat_off, lng_off in coord_pairs:
                        lat_val = struct.unpack_from(fmt, buf, pos + lat_off)[0]
                        lng_val = struct.unpack_from(fmt, buf, pos + lng_off)[0]
                        new_pos = _convert_position_pair(lat_val, lng_val)
                        if new_pos is not None:
                            new_lat, new_lng = new_pos
                            if new_lat != lat_val or new_lng != lng_val:
                                struct.pack_into(fmt, buf, pos + lat_off, new_lat)
                                struct.pack_into(fmt, buf, pos + lng_off, new_lng)
                                converted_count += 1
                                chunk_converted += 1
                            else:
                                skipped_count += 1

                pos += msg_size

        if chunk_converted > 0:
            # 重算该 FIT 段的末尾 CRC-16
            crc_start = data_start if (header_size >= 14 and header_crc != 0) else file_offset
            new_crc = compute_fit_crc16(memoryview(buf)[crc_start:data_end])
            struct.pack_into("<H", buf, data_end, new_crc)

        file_offset = data_end + 2

    return bytes(buf), converted_count, skipped_count


def convert_fit_gcj02_to_wgs84(input_path: str, output_path: Optional[str] = None) -> str:
    """将 FIT 文件中的坐标从 GCJ-02 转换为 WGS84。

    Returns:
        str: 转换后的文件路径，如果转换失败或不需要转换则返回 input_path。
    """
    if not input_path.lower().endswith(".fit"):
        logger.debug("[FitTransform] 非 FIT 文件，跳过转换: %s", os.path.basename(input_path))
        return input_path

    if output_path is None:
        input_dir = os.path.dirname(input_path)
        input_name = os.path.basename(input_path)
        name, ext = os.path.splitext(input_name)
        output_path = os.path.join(input_dir, f"{name}_wgs84{ext}")

    try:
        with open(input_path, "rb") as f:
            raw_bytes = f.read()

        output_data, converted_count, skipped_count = transform_fit_bytes_gcj02_to_wgs84(raw_bytes)

        if converted_count == 0:
            logger.info("[FitTransform] 文件内无中国境内坐标需要转换: %s", os.path.basename(input_path))
            return input_path

        logger.info(
            "[FitTransform] 坐标转换完成: %s 转换 %d 个点, 境外跳过 %d 个点",
            os.path.basename(input_path),
            converted_count,
            skipped_count,
        )

        with open(output_path, "wb") as f:
            f.write(output_data)

        logger.debug("[FitTransform] 转换后文件: %s (%d bytes)", output_path, len(output_data))
        return output_path

    except Exception as exc:
        logger.error("[FitTransform] FIT 坐标转换失败: %s", exc)
        logger.debug(traceback.format_exc())
        return input_path


def get_strava_upload_path(file_path: str, enable_conversion: bool = True) -> str:
    """获取 Strava 上传用的文件路径（按需转换坐标）"""
    if not enable_conversion:
        return file_path
    if not file_path.lower().endswith(".fit"):
        return file_path

    temp_dir = tempfile.gettempdir()
    base_name = os.path.basename(file_path)
    name, ext = os.path.splitext(base_name)
    temp_output = os.path.join(temp_dir, f"{name}_wgs84{ext}")
    return convert_fit_gcj02_to_wgs84(file_path, temp_output)


def cleanup_temp_file(file_path: str, original_path: str) -> None:
    """清理转换产生的临时文件（如果 file_path 与 original_path 不同）"""
    if file_path != original_path and os.path.exists(file_path):
        try:
            os.remove(file_path)
            logger.debug("[FitTransform] 已清理临时文件: %s", os.path.basename(file_path))
        except Exception:
            pass
