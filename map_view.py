# -*- coding: utf-8 -*-
"""
map_view.py - Anicrop Studio 高德地图照片地理视图引擎
"""

import hashlib
import json
import math
import os
import re
import struct
import threading
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from cache_layout import get_meta_dir, get_thumbs_dir

from PySide6.QtCore import Qt, QSettings, QThread, QTimer, QUrl, Signal, QObject
from PySide6.QtGui import QImage, QTransform, QPixmap
from cache_layout import get_meta_dir, get_thumbs_dir
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QFrame, QHBoxLayout, QLabel,
    QLineEdit, QPushButton, QVBoxLayout, QWidget
)

try:
    from PySide6.QtWebEngineWidgets import QWebEngineView
    HAS_WEBENGINE = True
except ImportError:
    HAS_WEBENGINE = False

VALID_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
RAW_IMAGE_EXTS = {".cr3", ".cr2", ".arw", ".nef", ".dng", ".orf", ".rw2"}


# ==============================================================================
# 0. 全国 34 省市离线经纬度边界库 (0ms 零网络秒判，绝不漏搜)
# ==============================================================================
PROVINCE_BOUNDS = [
    (30.67, 31.87, 120.85, 122.20, "中国 上海 上海市 浦东 虹桥 普陀 黄浦 静安 徐汇 杨浦 宝山 闵行 嘉定 金山 松江 青浦 奉贤 崇明"),
    (39.44, 41.06, 115.42, 117.51, "中国 北京 北京市 朝阳 海淀 丰台 西城 东城 昌平 通州 大兴 顺义 房山 门头沟 平谷 怀柔 密云 延庆"),
    (38.56, 40.25, 116.72, 118.06, "中国 天津 天津市 滨海新区 和平 河西 河东 南开"),
    (28.16, 32.20, 105.29, 110.19, "中国 重庆 重庆市 渝中 渝北 江北 沙坪坝 九龙坡 南岸"),
    (27.02, 31.18, 118.02, 123.16, "中国 浙江 杭州 宁波 嘉兴 温州 绍兴 湖州 金华 舟山 台州 丽水 衢州 乌镇 西塘 横店"),
    (30.76, 35.34, 116.36, 121.96, "中国 江苏 南京 苏州 无锡 常州 南通 扬州 镇江 泰州 徐州 连云港 盐城 淮安 宿迁 昆山"),
    (20.22, 25.52, 109.66, 117.32, "中国 广东 广州 深圳 珠海 佛山 东莞 中山 惠州 汕头 潮州 湛江 江门 茂名 肇庆 韶关 清远"),
    (21.14, 27.49, 104.45, 112.06, "中国 广西 南宁 桂林 柳州 北海 阳朔"),
    (23.55, 28.32, 115.84, 120.73, "中国 福建 福州 厦门 泉州 漳州 龙岩 鼓浪屿"),
    (29.39, 34.64, 114.88, 119.65, "中国 安徽 合肥 黄山 芜湖 蚌埠 宣城 安庆"),
    (24.49, 30.08, 113.57, 118.48, "中国 江西 南昌 九江 景德镇 赣州 上饶 庐山 婺源"),
    (34.38, 38.40, 114.80, 122.71, "中国 山东 济南 青岛 烟台 威海 潍坊 淄博 泰安 临沂 威海 泰山"),
    (31.38, 36.37, 110.35, 116.65, "中国 河南 郑州 洛阳 开封 安阳 焦作"),
    (29.03, 33.33, 108.35, 116.13, "中国 湖北 武汉 宜昌 襄阳 荆州 黄冈 十堰 神农架"),
    (24.63, 30.13, 108.78, 114.25, "中国 湖南 长沙 张家界 株洲 湘潭 衡阳 岳阳 凤凰"),
    (26.05, 34.32, 97.35, 108.55, "中国 四川 成都 绵阳 乐山 宜宾 泸州 南充 九寨沟 峨眉山 稻城亚丁"),
    (24.62, 29.22, 103.60, 109.58, "中国 贵州 贵阳 遵义 安顺 黔东南 黄果树"),
    (21.14, 29.25, 97.52, 106.19, "中国 云南 昆明 大理 丽江 西双版纳 玉溪 香格里拉 抚仙湖"),
    (31.70, 39.59, 105.48, 111.25, "中国 陕西 西安 咸阳 延安 汉中 宝鸡 华山"),
    (35.24, 42.79, 92.22, 108.71, "中国 甘肃 兰州 敦煌 嘉峪关 张掖 鸣沙山"),
    (31.60, 39.32, 89.40, 103.07, "中国 青海 西宁 柴达木 茶卡盐湖 青海湖"),
    (35.24, 39.38, 104.28, 107.65, "中国 宁夏 银川 中卫"),
    (34.37, 49.56, 73.67, 96.38, "中国 新疆 乌鲁木齐 伊犁 喀什 阿克苏 吐鲁番 赛里木湖 天山"),
    (26.86, 36.49, 78.42, 99.11, "中国 西藏 拉萨 林芝 日喀则 阿里 纳木错 珠峰"),
    (36.05, 42.67, 113.11, 119.85, "中国 河北 石家庄 唐山 保定 秦皇岛 雄安 承德 张家口 北戴河"),
    (34.57, 40.74, 110.24, 114.55, "中国 山西 太原 大同 运城 晋中 平遥 五台山"),
    (37.40, 53.39, 97.20, 126.07, "中国 内蒙古 呼和浩特 包头 呼伦贝尔 赤峰 鄂尔多斯 额济纳"),
    (38.72, 43.43, 118.88, 125.77, "中国 辽宁 沈阳 大连 鞍山 丹东 营口"),
    (40.87, 46.32, 121.63, 131.32, "中国 吉林 长春 吉林市 延边 白山 长白山"),
    (43.43, 53.56, 121.18, 135.09, "中国 黑龙江 哈尔滨 齐齐哈尔 牡丹江 佳木斯 漠河 亚布力 雪乡"),
    (3.86, 20.22, 108.62, 111.05, "中国 海南 海口 三亚 琼海 陵水 万宁 西沙"),
    (22.15, 22.56, 113.83, 114.44, "中国 香港 九龙 中环 旺角 尖沙咀"),
    (22.10, 22.22, 113.52, 113.60, "中国 澳门 氹仔 路环"),
    (21.90, 25.30, 119.30, 122.00, "中国 台湾 台北 高雄 台中 垦丁 花莲 日月潭")
]


def resolve_offline_location(lat: float, lon: float) -> str:
    """纯本地 0ms 匹配国家与省市中文关键词"""
    if _out_of_china(lat, lon):
        return "海外"
    for (min_lat, max_lat, min_lon, max_lon, names) in PROVINCE_BOUNDS:
        if min_lat <= lat <= max_lat and min_lon <= lon <= max_lon:
            return names
    return "中国"


def load_gps_cache(cache_dir: Path | None) -> dict:
    if not cache_dir:
        return {"files": {}, "geo": {}}
    cf = get_meta_dir(cache_dir) / "gps_cache.json"
    if not cf.exists():
        return {"files": {}, "geo": {}}
    try:
        data = json.loads(cf.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                "files": data.get("files", {}) if isinstance(data.get("files"), dict) else {},
                "geo": data.get("geo", {}) if isinstance(data.get("geo"), dict) else {},
            }
    except Exception:
        pass
    return {"files": {}, "geo": {}}


def save_gps_cache(cache_dir: Path | None, cache_data: dict):
    if not cache_dir:
        return
    try:
        Path(cache_dir).mkdir(parents=True, exist_ok=True)
        cf = get_meta_dir(cache_dir) / "gps_cache.json"
        cf.write_text(json.dumps(cache_data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def load_cached_locations(cache_dir: Path | None) -> dict[str, str]:
    data = load_gps_cache(cache_dir)
    files = data["files"]
    geo = data["geo"]
    out: dict[str, str] = {}
    for fp, rec in files.items():
        if isinstance(rec, list) and len(rec) >= 3 and rec[1] is not None and rec[2] is not None:
            w_lat, w_lon = float(rec[1]), float(rec[2])
            g_lat, g_lon = wgs84_to_gcj02(w_lat, w_lon)
            gkey = f"{g_lat:.3f},{g_lon:.3f}"
            base_name = resolve_offline_location(w_lat, w_lon)
            if gkey in geo:
                out[fp] = f"{base_name} {geo[gkey]}"
            else:
                out[fp] = base_name
    return out


# ==============================================================================
# 1. 纠偏算法
# ==============================================================================
def _out_of_china(lat: float, lon: float) -> bool:
    return not (72.004 <= lon <= 137.8347 and 0.8293 <= lat <= 55.8271)


def _transform_lat(x: float, y: float) -> float:
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * math.pi) + 320.0 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lon(x: float, y: float) -> float:
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    return ret


def wgs84_to_gcj02(lat: float, lon: float) -> tuple[float, float]:
    if _out_of_china(lat, lon):
        return lat, lon
    a = 6378245.0
    ee = 0.00669342162296594323
    d_lat = _transform_lat(lon - 105.0, lat - 35.0)
    d_lon = _transform_lon(lon - 105.0, lat - 35.0)
    rad_lat = lat / 180.0 * math.pi
    magic = math.sin(rad_lat)
    magic = 1.0 - ee * magic * magic
    sqrt_magic = math.sqrt(magic)
    d_lat = (d_lat * 180.0) / ((a * (1.0 - ee)) / (magic * sqrt_magic) * math.pi)
    d_lon = (d_lon * 180.0) / (a / sqrt_magic * math.cos(rad_lat) * math.pi)
    return lat + d_lat, lon + d_lon


# ==============================================================================
# 2. 极速二进制 EXIF / XMP GPS 提取器
# ==============================================================================
def _parse_gps_ifd_from_tiff(tiff: bytes, endian: str) -> tuple[float | None, float | None]:
    if len(tiff) < 8:
        return None, None
    try:
        ifd0_off = struct.unpack(endian + "I", tiff[4:8])[0]
        if ifd0_off <= 0 or ifd0_off + 2 > len(tiff):
            return None, None
        n0 = struct.unpack(endian + "H", tiff[ifd0_off:ifd0_off + 2])[0]
        gps_off = 0
        for i in range(min(n0, 150)):
            ep = ifd0_off + 2 + i * 12
            if ep + 12 > len(tiff):
                break
            tag = struct.unpack(endian + "H", tiff[ep:ep + 2])[0]
            if tag == 0x8825:
                gps_off = struct.unpack(endian + "I", tiff[ep + 8:ep + 12])[0]
                break
        if gps_off <= 0 or gps_off + 2 > len(tiff):
            return None, None

        ng = struct.unpack(endian + "H", tiff[gps_off:gps_off + 2])[0]
        lat_ref, lon_ref = "N", "E"
        lat_val, lon_val = None, None

        def _read_3_rationals(off: int) -> float | None:
            if off <= 0 or off + 24 > len(tiff):
                return None
            vals = []
            for k in range(3):
                num, den = struct.unpack(endian + "II", tiff[off + k * 8:off + k * 8 + 8])
                if den == 0:
                    return None
                vals.append(num / float(den))
            return vals[0] + vals[1] / 60.0 + vals[2] / 3600.0

        for i in range(min(ng, 60)):
            ep = gps_off + 2 + i * 12
            if ep + 12 > len(tiff):
                break
            tag, ftype, count = struct.unpack(endian + "HHI", tiff[ep:ep + 8])
            raw4 = tiff[ep + 8:ep + 12]
            if tag == 0x0001:
                ch = raw4[:1].decode("ascii", errors="ignore").upper()
                if ch in ("N", "S"):
                    lat_ref = ch
            elif tag == 0x0002 and count >= 3:
                off = struct.unpack(endian + "I", raw4)[0]
                lat_val = _read_3_rationals(off)
            elif tag == 0x0003:
                ch = raw4[:1].decode("ascii", errors="ignore").upper()
                if ch in ("E", "W"):
                    lon_ref = ch
            elif tag == 0x0004 and count >= 3:
                off = struct.unpack(endian + "I", raw4)[0]
                lon_val = _read_3_rationals(off)

        if lat_val is None or lon_val is None:
            return None, None
        if lat_ref == "S":
            lat_val = -abs(lat_val)
        if lon_ref == "W":
            lon_val = -abs(lon_val)
        if not (-90.0 <= lat_val <= 90.0 and -180.0 <= lon_val <= 180.0):
            return None, None
        if abs(lat_val) < 1e-6 and abs(lon_val) < 1e-6:
            return None, None
        return lat_val, lon_val
    except Exception:
        return None, None


def _parse_xmp_coord(raw: str) -> float | None:
    s = raw.strip()
    if not s:
        return None
    sign = 1.0
    if s[-1].upper() in ("S", "W"):
        sign = -1.0
        s = s[:-1]
    elif s[-1].upper() in ("N", "E"):
        s = s[:-1]
    try:
        if "," in s:
            parts = [float(x) for x in s.split(",") if x.strip()]
            if len(parts) == 2:
                return sign * (parts[0] + parts[1] / 60.0)
            if len(parts) >= 3:
                return sign * (parts[0] + parts[1] / 60.0 + parts[2] / 3600.0)
        return sign * float(s)
    except Exception:
        return None


def _gps_from_xmp_bytes(buf: bytes) -> tuple[float | None, float | None]:
    m_lat = (re.search(rb'exif:GPSLatitude\s*=\s*"([^"]+)"', buf) or
             re.search(rb'<exif:GPSLatitude>([^<]+)</exif:GPSLatitude>', buf))
    m_lon = (re.search(rb'exif:GPSLongitude\s*=\s*"([^"]+)"', buf) or
             re.search(rb'<exif:GPSLongitude>([^<]+)</exif:GPSLongitude>', buf))
    if not (m_lat and m_lon):
        return None, None
    lat = _parse_xmp_coord(m_lat.group(1).decode("utf-8", errors="ignore"))
    lon = _parse_xmp_coord(m_lon.group(1).decode("utf-8", errors="ignore"))
    if lat is None or lon is None:
        return None, None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None, None
    if abs(lat) < 1e-6 and abs(lon) < 1e-6:
        return None, None
    return lat, lon


def extract_photo_gps(file_path: str) -> tuple[float, float] | None:
    p = Path(file_path)
    if not p.exists():
        return None

    for sidecar in (p.with_suffix(".xmp"), p.with_suffix(".XMP"), p.parent / (p.name + ".xmp")):
        if sidecar.exists():
            try:
                lat, lon = _gps_from_xmp_bytes(sidecar.read_bytes())
                if lat is not None and lon is not None:
                    return lat, lon
            except Exception:
                pass

    ext = p.suffix.lower()
    try:
        if ext in (".jpg", ".jpeg"):
            with open(p, "rb") as f:
                head = f.read(131072)
            if len(head) >= 4 and head[:2] == b"\xff\xd8":
                idx = 2
                n = len(head)
                while idx < n - 4:
                    if head[idx] != 0xFF:
                        break
                    m = head[idx + 1]
                    if m in (0xD9, 0xDA):
                        break
                    ln = int.from_bytes(head[idx + 2:idx + 4], "big")
                    body = head[idx + 4:idx + 2 + ln]
                    if m == 0xE1 and body.startswith(b"Exif\x00\x00"):
                        tiff = body[6:]
                        en = "<" if tiff[:2] == b"II" else (">" if tiff[:2] == b"MM" else None)
                        if en:
                            lat, lon = _parse_gps_ifd_from_tiff(tiff, en)
                            if lat is not None and lon is not None:
                                return lat, lon
                    elif m == 0xE1 and b"<x:xmpmeta" in body:
                        lat, lon = _gps_from_xmp_bytes(body)
                        if lat is not None and lon is not None:
                            return lat, lon
                    idx += 2 + ln
                lat, lon = _gps_from_xmp_bytes(head)
                if lat is not None and lon is not None:
                    return lat, lon

        elif ext == ".cr3":
            fsize = os.path.getsize(p)
            with open(p, "rb") as f:
                pos = 0
                while pos + 8 <= fsize:
                    f.seek(pos)
                    hdr = f.read(8)
                    if len(hdr) < 8:
                        break
                    sz, bt = struct.unpack(">I4s", hdr)
                    hlen = 8
                    if sz == 1:
                        sz = struct.unpack(">Q", f.read(8))[0]
                        hlen = 16
                    elif sz == 0:
                        sz = fsize - pos
                    if sz < hlen or pos + sz > fsize + 16:
                        break
                    if bt == b"mdat":
                        break
                    if bt == b"uuid":
                        f.seek(pos + hlen)
                        probe = f.read(min(sz - hlen, 131072))
                        if b"<x:xmpmeta" in probe:
                            lat, lon = _gps_from_xmp_bytes(probe)
                            if lat is not None and lon is not None:
                                return lat, lon
                    elif bt == b"moov":
                        m_pos = pos + hlen
                        m_end = pos + sz
                        while m_pos + 8 <= m_end:
                            f.seek(m_pos)
                            h2 = f.read(8)
                            if len(h2) < 8:
                                break
                            s2, t2 = struct.unpack(">I4s", h2)
                            if s2 < 8:
                                break
                            if t2 == b"uuid":
                                c_pos = m_pos + 24
                                c_end = m_pos + s2
                                while c_pos + 8 <= c_end:
                                    f.seek(c_pos)
                                    h3 = f.read(8)
                                    if len(h3) < 8:
                                        break
                                    s3, t3 = struct.unpack(">I4s", h3)
                                    if s3 < 8:
                                        break
                                    if t3 == b"CMT1":
                                        f.seek(c_pos + 8)
                                        cmt1 = f.read(min(s3 - 8, 262144))
                                        en = "<" if cmt1[:2] == b"II" else (">" if cmt1[:2] == b"MM" else None)
                                        if en:
                                            lat, lon = _parse_gps_ifd_from_tiff(cmt1, en)
                                            if lat is not None and lon is not None:
                                                return lat, lon
                                    c_pos += s3
                            m_pos += s2
                    pos += sz

        elif ext in RAW_IMAGE_EXTS:
            with open(p, "rb") as f:
                head = f.read(524288)
            if len(head) > 8 and head[:4] in (b"II*\x00", b"MM\x00*"):
                en = "<" if head[:2] == b"II" else ">"
                lat, lon = _parse_gps_ifd_from_tiff(head, en)
                if lat is not None and lon is not None:
                    return lat, lon
            lat, lon = _gps_from_xmp_bytes(head)
            if lat is not None and lon is not None:
                return lat, lon
    except Exception:
        pass
    return None


# ==============================================================================
# 3. 后台实时 GPS 扫描线程 (mtime 增量缓存)
# ==============================================================================
class GpsScanWorker(QThread):
    sig_batch = Signal(list)
    sig_progress = Signal(int, int)
    sig_finished = Signal(int, int, dict)

    def __init__(self, photo_paths: list[str], cached_files: dict):
        super().__init__()
        self.photo_paths = list(photo_paths)
        self.cached_files = dict(cached_files)
        self._canceled = False

    def cancel(self):
        self._canceled = True

    def run(self):
        total = len(self.photo_paths)
        located = 0
        batch = []
        for i, fp in enumerate(self.photo_paths):
            if self._canceled:
                return
            try:
                mt = os.path.getmtime(fp)
            except OSError:
                continue

            rec = self.cached_files.get(fp)
            if isinstance(rec, list) and len(rec) >= 3 and rec[0] == mt:
                gps = (float(rec[1]), float(rec[2])) if (rec[1] is not None and rec[2] is not None) else None
            else:
                gps = extract_photo_gps(fp)
                if gps is not None:
                    self.cached_files[fp] = [mt, round(gps[0], 6), round(gps[1], 6)]
                else:
                    self.cached_files[fp] = [mt, None, None]

            if gps is not None:
                w_lat, w_lon = gps
                g_lat, g_lon = wgs84_to_gcj02(w_lat, w_lon)
                batch.append({
                    "idx": i,
                    "path": fp,
                    "name": Path(fp).name,
                    "wgs_lat": round(w_lat, 6),
                    "wgs_lon": round(w_lon, 6),
                    "lat": round(g_lat, 6),
                    "lon": round(g_lon, 6),
                    "gkey": f"{g_lat:.3f},{g_lon:.3f}",
                })
                located += 1
            if len(batch) >= 50:
                self.sig_batch.emit(batch)
                batch = []
            if (i + 1) % 40 == 0 or (i + 1) == total:
                self.sig_progress.emit(i + 1, total)

        if batch and not self._canceled:
            self.sig_batch.emit(batch)
        if not self._canceled:
            self.sig_finished.emit(located, total, self.cached_files)


# ==============================================================================
# 4. 本地 HTTP 回环服务 (高德 JS API 2.0 3D/日夜 + 模拟点击平滑冲刺放大)
# ==============================================================================
class MapThumbPrewarmWorker(QThread):
    """GPS 扫描完成后自动触发：按所属文件夹快速提取并缓存底片缩略图"""
    sig_progress = Signal(int, int)
    sig_thumb_ready = Signal(str, QImage)
    sig_finished = Signal(int)

    def __init__(self, photo_paths: list[str], path_cache_dirs: dict, default_cache_dir: Path):
        super().__init__()
        self.photo_paths = list(photo_paths)
        self.path_cache_dirs = dict(path_cache_dirs)
        self.default_cache_dir = default_cache_dir
        self._canceled = False

    def cancel(self):
        self._canceled = True

    def run(self):
        from album import is_raw_file, extract_raw_embedded_jpeg, raw_embedded_orientation
        total = len(self.photo_paths)
        ready_cnt = 0
        for i, fp in enumerate(self.photo_paths):
            if self._canceled:
                break
            if not os.path.exists(fp):
                continue
            try:
                cdir = self.path_cache_dirs.get(fp) or self.default_cache_dir
                if not cdir:
                    continue
                mt = os.path.getmtime(fp)
                ck = hashlib.md5(f"{fp}_{mt}".encode("utf-8")).hexdigest()
                cf = get_thumbs_dir(cdir) / f"{ck}.jpg"
                if cf.exists():
                    img = QImage(str(cf))
                    if not img.isNull():
                        self.sig_thumb_ready.emit(fp, img)
                        ready_cnt += 1
                        continue

                # 缺失缩略图的原图（RAW / JPG）：快速抽取机内预览并落盘
                qimg = None
                if is_raw_file(fp):
                    buf = extract_raw_embedded_jpeg(fp, light=True)
                    if buf:
                        raw_img = QImage.fromData(buf)
                        if not raw_img.isNull():
                            orient = raw_embedded_orientation(fp, buf, light=True)
                            if orient == 6:
                                raw_img = raw_img.transformed(QTransform().rotate(90.0))
                            elif orient == 8:
                                raw_img = raw_img.transformed(QTransform().rotate(-90.0))
                            elif orient == 3:
                                raw_img = raw_img.transformed(QTransform().rotate(180.0))
                            qimg = raw_img.scaled(256, 256, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                else:
                    from PySide6.QtGui import QImageReader
                    reader = QImageReader(fp)
                    reader.setAutoTransform(True)
                    sz = reader.size()
                    if sz.isValid():
                        reader.setScaledSize(sz.scaled(256, 256, Qt.KeepAspectRatio))
                    qimg = reader.read()

                if qimg is not None and not qimg.isNull():
                    try:
                        qimg.save(str(cf), "JPG", 85)
                    except Exception:
                        pass
                    self.sig_thumb_ready.emit(fp, qimg)
                    ready_cnt += 1
            except Exception:
                pass

            if (i + 1) % 15 == 0 or (i + 1) == total:
                self.sig_progress.emit(i + 1, total)

        self.sig_finished.emit(ready_cnt)

class _MapBridgeSignals(QObject):
    sig_cluster_clicked = Signal(list)
    sig_geo_resolved = Signal(dict)


_MAP_STATE = {
    "key": "",
    "sec": "",
    "init_style": "amap://styles/darkblue",
    "wheel_sens": 40,
    "photos": [],
    "cache_dir": None,
    "path_cache_dirs": {},
    "signals": _MapBridgeSignals(),
}


MAP_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Anicrop Map</title>
  <style>
    html, body, #container {
      width: 100%; height: 100%; margin: 0; padding: 0;
      background: #0b0b0e; overflow: hidden;
      font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    }
    .photo-pin {
      width: 50px; height: 50px; border-radius: 8px;
      border: 2px solid #38bdf8; background: #141418;
      overflow: hidden; cursor: pointer; position: relative;
      will-change: transform;
    }
    .photo-pin:hover { transform: scale(1.12); border-color: #facc15; z-index: 999; }
    .photo-pin img { width: 100%; height: 100%; object-fit: cover; display: block; }
    .cluster-pin {
      width: 58px; height: 58px; border-radius: 50%;
      border: 2.5px solid #38bdf8; background: #141418;
      overflow: visible; cursor: pointer; position: relative;
      will-change: transform;
    }
    .cluster-pin:hover { transform: scale(1.10); border-color: #facc15; }
    .cluster-pin img {
      width: 100%; height: 100%; border-radius: 50%;
      object-fit: cover; display: block;
    }
    .cluster-badge {
      position: absolute; top: -6px; right: -6px;
      background: #0284c7; color: #ffffff; border: 1.5px solid #e0f2fe;
      border-radius: 10px; padding: 1px 6px;
      font-size: 11px; font-weight: bold; line-height: 14px;
      box-shadow: 0 2px 6px rgba(0, 0, 0, 0.6);
    }
    #empty-tip {
      position: absolute; top: 50%; left: 50%; transform: translate(-50%, -50%);
      background: rgba(20, 20, 26, 0.88); border: 1px solid #3f3f46;
      border-radius: 10px; padding: 16px 26px; color: #a1a1aa;
      font-size: 13px; text-align: center; pointer-events: none;
      display: none; z-index: 500;
    }
  </style>
</head>
<body>
  <div id="container"></div>
  <div id="empty-tip">📍 当前目录暂未检测到包含 GPS 坐标的照片</div>

  <script type="text/javascript">
    window._AMapSecurityConfig = {
      securityJsCode: "__AMAP_SEC__"
    };
  </script>
  <script src="https://webapi.amap.com/maps?v=2.0&key=__AMAP_KEY__&plugin=AMap.MarkerCluster,AMap.Geocoder"></script>
  <script>
    let map = null;
    let cluster = null;
    let geocoder = null;
    let satLayer = null;
    let roadLayer = null;
    let isSat = false;
    let is3D = false;
    let wheelSens = __WHEEL_SENS__ / 100.0;
    let allPoints = [];
    let pointByIdx = {};

    function setWheelSensitivity(pct) {
      wheelSens = Math.max(0.1, Math.min(2.0, pct / 100.0));
    }

    function initMap() {
      if (typeof AMap === 'undefined') {
        document.getElementById('empty-tip').style.display = 'block';
        document.getElementById('empty-tip').innerHTML =
          '❌ 高德地图 JS API 加载失败<br><span style="font-size:11px;color:#71717a;">请检查网络连接或右侧「🔑 高德密钥」是否正确</span>';
        return;
      }
      map = new AMap.Map('container', {
        zoom: 5,
        center: [108.95, 34.26],
        mapStyle: '__INIT_STYLE__',
        viewMode: '3D',
        pitch: 0,
        rotation: 0,
        rotateEnable: true,
        pitchEnable: true,
        showBuildingBlock: false,
        buildingAnimation: false,
        scrollWheel: false
      });
      satLayer = new AMap.TileLayer.Satellite({ visible: false });
      roadLayer = new AMap.TileLayer.RoadNet({ visible: false });
      map.add([satLayer, roadLayer]);

      if (AMap.Geocoder) {
        geocoder = new AMap.Geocoder({ radius: 500, extensions: 'all' });
      } else if (AMap.plugin) {
        AMap.plugin('AMap.Geocoder', function() {
          geocoder = new AMap.Geocoder({ radius: 500, extensions: 'all' });
        });
      }

      const container = document.getElementById('container');
      let wheelRaf = 0;
      let pendingZoomDelta = 0;
      let pendingZoomPx = null;
      let pendingPanX = 0;
      let pendingPanY = 0;

      function flushWheel() {
        wheelRaf = 0;
        if (!map) return;

        if (Math.abs(pendingZoomDelta) > 0.001 && pendingZoomPx) {
          const before = map.containerToLngLat(pendingZoomPx);
          const curZ = map.getZoom();
          const nextZ = Math.max(3, Math.min(20, curZ + pendingZoomDelta));
          pendingZoomDelta = 0;
          if (Math.abs(nextZ - curZ) >= 0.005) {
            map.setZoom(nextZ, true);
            const after = map.containerToLngLat(pendingZoomPx);
            if (before && after) {
              const c = map.getCenter();
              map.setCenter([c.lng + (before.lng - after.lng), c.lat + (before.lat - after.lat)], true);
            }
          }
        } else {
          pendingZoomDelta = 0;
        }

        if (Math.abs(pendingPanX) > 0.1 || Math.abs(pendingPanY) > 0.1) {
          const px = pendingPanX;
          const py = pendingPanY;
          pendingPanX = 0;
          pendingPanY = 0;
          map.panBy(px, py);
        }
      }

      container.addEventListener('wheel', function(e) {
        if (!map) return;
        e.preventDefault();
        e.stopPropagation();

        if (e.ctrlKey) {
          const rawDelta = Math.max(-240, Math.min(240, e.deltaY));
          pendingZoomDelta += (-rawDelta / 120.0) * (0.65 * wheelSens);
          pendingZoomPx = new AMap.Pixel(e.offsetX, e.offsetY);
        } else if (e.shiftKey) {
          const delta = (e.deltaY || e.deltaX) * (0.75 * wheelSens);
          pendingPanX += -delta;
        } else {
          pendingPanX += -(e.deltaX || 0) * (0.75 * wheelSens);
          pendingPanY += -(e.deltaY || 0) * (0.75 * wheelSens);
        }

        if (!wheelRaf) {
          wheelRaf = requestAnimationFrame(flushWheel);
        }
      }, { passive: false, capture: true });
    }

    function clearPoints() {
      allPoints = [];
      pointByIdx = {};
      if (cluster) {
        cluster.setMap(null);
        cluster = null;
      }
      document.getElementById('empty-tip').style.display = 'none';
    }

    function appendPoints(pts) {
      if (!map || !pts || !pts.length) return;
      for (let i = 0; i < pts.length; i++) {
        const p = pts[i];
        const ptObj = {
          lnglat: [p.lon, p.lat],
          idx: p.idx,
          name: p.name
        };
        allPoints.push(ptObj);
        pointByIdx[p.idx] = ptObj;
      }
      rebuildCluster(false);
    }

    function finishPoints(fitNow) {
      if (!map) return;
      if (allPoints.length === 0) {
        document.getElementById('empty-tip').style.display = 'block';
        return;
      }
      document.getElementById('empty-tip').style.display = 'none';
      rebuildCluster();

      if (fitNow) {
        performUserSimulationZoom();
      }
    }

    function rebuildCluster() {
      if (!map) return;
      if (cluster) {
        cluster.setMap(null);
        cluster = null;
      }
      if (allPoints.length === 0) return;

      cluster = new AMap.MarkerCluster(map, allPoints, {
        gridSize: 64,
        maxZoom: 22,
        renderClusterMarker: function(ctx) {
          const count = ctx.count;
          const first = ctx.clusterData[0];
          const div = document.createElement('div');
          div.className = 'cluster-pin';
          div.innerHTML = `<img src="/thumb?idx=${first.idx}" loading="lazy" /><span class="cluster-badge">${count}</span>`;
          ctx.marker.setContent(div);
          ctx.marker.setOffset(new AMap.Pixel(-29, -29));
        },
        renderMarker: function(ctx) {
          const item = ctx.data[0];
          const div = document.createElement('div');
          div.className = 'photo-pin';
          div.title = item.name;
          div.innerHTML = `<img src="/thumb?idx=${item.idx}" loading="lazy" />`;
          ctx.marker.setContent(div);
          ctx.marker.setOffset(new AMap.Pixel(-25, -25));
        }
      });

      cluster.on('click', function(e) {
        const items = e.clusterData || [];
        const indices = items.map(x => x.idx);
        if (items.length > 1 && map.getZoom() < 16) {
          map.setZoomAndCenter(Math.min(17, map.getZoom() + 4), e.lnglat, false, 350);
        }
        fetch('/api/select', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ indices: indices })
        }).catch(() => {});
      });
    }

    // 核心实现：按你要求的“模拟缩最小聚成一个，然后模拟点击自动放大”
    function performUserSimulationZoom() {
      if (!map || allPoints.length === 0) return;

      let minLon = 999, maxLon = -999, minLat = 999, maxLat = -999;
      for (const p of allPoints) {
        const [lo, la] = p.lnglat;
        if (lo < minLon) minLon = lo;
        if (lo > maxLon) maxLon = lo;
        if (la < minLat) minLat = la;
        if (la > maxLat) maxLat = la;
      }
      const spanLon = maxLon - minLon;
      const spanLat = maxLat - minLat;
      const cLon = (minLon + maxLon) / 2.0;
      const cLat = (minLat + maxLat) / 2.0;

      // 1. 如果是搜“中国”或跨度极大覆盖全国：直接平滑回到打开软件时的默认大小
      if (spanLon > 10.0 || spanLat > 8.0) {
        map.setZoomAndCenter(5, [108.95, 34.26], false, 300);
        return;
      }

      // 2. 局部城市/地点：先瞬间缩到极小视口 (zoom=4)，所有点百分之百只剩一个聚合大球
      map.setZoomAndCenter(4, [cLon, cLat], true);

      // 3. 稍等 150ms 聚合气泡在内存生成后，模拟点击触发它自带的放大飞入！
      setTimeout(function() {
        if (!map || allPoints.length === 0) return;
        let finalZoom = 15;
        if (spanLon > 0.4 || spanLat > 0.4) finalZoom = 11;
        else if (spanLon > 0.1 || spanLat > 0.1) finalZoom = 13;
        else finalZoom = 16;

        // 带平滑动画飞入放大目标城市，炸开气泡！
        map.setZoomAndCenter(finalZoom, [cLon, cLat], false, 500);

        // 如果只有 1 张照片，自动向底部抽屉推送该照片
        if (allPoints.length === 1) {
          fetch('/api/select', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ indices: [allPoints[0].idx] })
          }).catch(() => {});
        }
      }, 150);
    }
    function panToPhoto(idx) {
      if (!map) return;
      const pt = pointByIdx[idx];
      if (!pt) return;
      const targetZoom = Math.max(map.getZoom(), 15);
      map.setZoomAndCenter(targetZoom, pt.lnglat, false, 300);
    }

    function resolveGeoBatch(gridItems) {
      if (!gridItems || gridItems.length === 0) return;
      if (!geocoder) {
        setTimeout(() => resolveGeoBatch(gridItems), 300);
        return;
      }
      let idx = 0;
      const resolved = {};
      function nextOne() {
        if (idx >= gridItems.length) {
          if (Object.keys(resolved).length > 0) {
            fetch('/api/geo_names', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ geo: resolved })
            }).catch(() => {});
          }
          return;
        }
        const item = gridItems[idx++];
        geocoder.getAddress([item.lon, item.lat], function(status, result) {
          if (status === 'complete' && result && result.regeocode) {
            const addr = result.regeocode.formattedAddress || '';
            const comp = result.regeocode.addressComponent || {};
            const pois = result.regeocode.pois || [];
            const poiName = (pois.length > 0 && pois[0].name) ? pois[0].name : '';
            const fullTxt = [comp.country, comp.province, comp.city, comp.district, comp.township, poiName, addr].filter(Boolean).join(' ');
            if (fullTxt) {
              resolved[item.gkey] = fullTxt;
            }
          }
          setTimeout(nextOne, 80);
        });
      }
      nextOne();
    }

    function toggleSatellite() {
      if (!map) return false;
      isSat = !isSat;
      if (isSat) {
        satLayer.show();
        roadLayer.show();
      } else {
        satLayer.hide();
        roadLayer.hide();
      }
      return isSat;
    }

    function toggle3D() {
      if (!map) return false;
      is3D = !is3D;
      if (is3D) {
        if (map.getZoom() < 15.5) {
          map.setZoom(16, false, 350);
        }
        map.setPitch(52, false, 350);
        map.setRotation(-18, false, 350);
      } else {
        map.setPitch(0, false, 350);
        map.setRotation(0, false, 350);
      }
      return is3D;
    }

    function setMapTheme(isDark) {
      if (!map) return;
      map.setMapStyle(isDark ? 'amap://styles/darkblue' : 'amap://styles/normal');
      document.body.style.background = isDark ? '#0b0b0e' : '#e5e7eb';
    }

    initMap();
  </script>
</body>
</html>
"""


class _MapHttpHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/":
            html = (MAP_HTML_TEMPLATE
                    .replace("__AMAP_KEY__", _MAP_STATE["key"])
                    .replace("__AMAP_SEC__", _MAP_STATE["sec"])
                    .replace("__INIT_STYLE__", _MAP_STATE["init_style"])
                    .replace("__WHEEL_SENS__", str(_MAP_STATE["wheel_sens"])))
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/thumb":
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                idx = int(qs.get("idx", ["-1"])[0])
                photos = _MAP_STATE["photos"]
                if not (0 <= idx < len(photos)):
                    raise IndexError()
                fp = photos[idx]
                cache_dir = _MAP_STATE.get("path_cache_dirs", {}).get(fp) or _MAP_STATE["cache_dir"]
                img_bytes = b""
                cf = None
                if cache_dir is not None:
                    mt = os.path.getmtime(fp)
                    ck = hashlib.md5(f"{fp}_{mt}".encode("utf-8")).hexdigest()
                    cf = get_thumbs_dir(cache_dir) / f"{ck}.jpg"
                    if cf.exists():
                        img_bytes = cf.read_bytes()

                # 未预热过或为 RAW：走轻量解码抽出 128px 缩略图并写进 thumbs 仓
                if not img_bytes and os.path.exists(fp):
                    from album import load_photo_qimage
                    qimg = load_photo_qimage(fp, light=True)
                    if not qimg.isNull():
                        sc = qimg.scaled(128, 128, Qt.KeepAspectRatio, Qt.FastTransformation)
                        from PySide6.QtCore import QBuffer, QIODevice
                        buf = QBuffer()
                        buf.open(QIODevice.WriteOnly)
                        sc.save(buf, "JPG", 80)
                        img_bytes = bytes(buf.data())
                        if cf is not None:
                            try:
                                cf.write_bytes(img_bytes)
                            except Exception:
                                pass

                if img_bytes:
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Cache-Control", "max-age=3600")
                    self.send_header("Content-Length", str(len(img_bytes)))
                    self.end_headers()
                    self.wfile.write(img_bytes)
                    return
            except Exception:
                pass
            self.send_response(404)
            self.end_headers()
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/select":
            try:
                ln = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(ln)
                data = json.loads(raw.decode("utf-8"))
                indices = [int(x) for x in data.get("indices", [])]
                _MAP_STATE["signals"].sig_cluster_clicked.emit(indices)
            except Exception:
                pass
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')
            return

        if parsed.path == "/api/geo_names":
            try:
                ln = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(ln)
                data = json.loads(raw.decode("utf-8"))
                geo_map = data.get("geo", {})
                if isinstance(geo_map, dict) and geo_map:
                    _MAP_STATE["signals"].sig_geo_resolved.emit(geo_map)
            except Exception:
                pass
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')
            return

        self.send_response(404)
        self.end_headers()


# ==============================================================================
# 5. 纯标准库本地加密 & 高德密钥快速配置弹窗 (零 ctypes，防杀软误报)
# ==============================================================================
def _machine_key_bytes(salt: bytes) -> bytes:
    import uuid
    seed = f"{uuid.getnode()}|{os.environ.get('COMPUTERNAME', '')}|{os.environ.get('USERNAME', '')}|AnicropMap"
    return hashlib.pbkdf2_hmac("sha256", seed.encode("utf-8"), salt, 10000, dklen=32)


def _encrypt_secret(plain: str) -> str:
    if not plain:
        return ""
    import hmac
    import secrets
    salt = secrets.token_bytes(16)
    key = _machine_key_bytes(salt)
    raw = plain.encode("utf-8")
    stream = bytearray()
    blk_idx = 0
    while len(stream) < len(raw):
        stream.extend(hashlib.sha256(key + blk_idx.to_bytes(4, "big")).digest())
        blk_idx += 1
    cipher = bytes(a ^ b for a, b in zip(raw, stream[:len(raw)]))
    mac = hmac.new(key, salt + cipher, hashlib.sha256).digest()[:16]
    return "enc2:" + (salt + mac + cipher).hex()


def _decrypt_secret(cipher_txt: str) -> str:
    if not cipher_txt:
        return ""
    if cipher_txt.startswith("enc2:"):
        try:
            import hmac
            blob = bytes.fromhex(cipher_txt[5:])
            if len(blob) < 32:
                return ""
            salt, mac, cipher = blob[:16], blob[16:32], blob[32:]
            key = _machine_key_bytes(salt)
            expected_mac = hmac.new(key, salt + cipher, hashlib.sha256).digest()[:16]
            if not hmac.compare_digest(mac, expected_mac):
                return ""
            stream = bytearray()
            blk_idx = 0
            while len(stream) < len(cipher):
                stream.extend(hashlib.sha256(key + blk_idx.to_bytes(4, "big")).digest())
                blk_idx += 1
            plain = bytes(a ^ b for a, b in zip(cipher, stream[:len(cipher)]))
            return plain.decode("utf-8")
        except Exception:
            return ""
    if cipher_txt.startswith("dpapi:"):
        return ""
    return cipher_txt


class AmapKeyDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("🔑 配置高德 Web JS API 密钥 (已加密存储)")
        self.resize(460, 210)
        self.setStyleSheet("""
            QDialog { background-color: #141418; color: #e4e4e7; }
            QLineEdit { background-color: #1c1c22; border: 1px solid #3f3f46; border-radius: 4px; padding: 6px; color: #fff; font-family: Consolas; }
            QLineEdit:focus { border: 1px solid #38bdf8; }
            QPushButton { background-color: #27272a; border: 1px solid #3f3f46; border-radius: 4px; padding: 6px 14px; font-weight: bold; }
            QPushButton#SaveBtn { background-color: #0284c7; border: none; color: #fff; }
        """)
        st = QSettings("AnicropGeeks", "AnicropStudio")
        v = QVBoxLayout(self)
        v.setSpacing(10)

        v.addWidget(QLabel("高德 Web端(JS API) Key (已隐藏掩码):"))
        self.edit_key = QLineEdit(_decrypt_secret(str(st.value("amap_js_key", ""))))
        self.edit_key.setEchoMode(QLineEdit.Password)
        self.edit_key.setPlaceholderText("填入高德控制台申请的 Key...")
        v.addWidget(self.edit_key)

        v.addWidget(QLabel("高德安全密钥 (securityJsCode 已隐藏掩码):"))
        self.edit_sec = QLineEdit(_decrypt_secret(str(st.value("amap_js_sec", ""))))
        self.edit_sec.setEchoMode(QLineEdit.Password)
        self.edit_sec.setPlaceholderText("填入对应的安全密钥 jscode...")
        v.addWidget(self.edit_sec)

        btns = QHBoxLayout()
        btns.addStretch()
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        btns.addWidget(btn_cancel)
        btn_save = QPushButton("加密保存并刷新地图")
        btn_save.setObjectName("SaveBtn")
        btn_save.clicked.connect(self._on_save)
        btns.addWidget(btn_save)
        v.addLayout(btns)

    def _on_save(self):
        st = QSettings("AnicropGeeks", "AnicropStudio")
        st.setValue("amap_js_key", _encrypt_secret(self.edit_key.text().strip()))
        st.setValue("amap_js_sec", _encrypt_secret(self.edit_sec.text().strip()))
        self.accept()


# ==============================================================================
# 6. MapGalleryWidget 主组件
# ==============================================================================
class MapGalleryWidget(QWidget):
    sig_open_photo = Signal(str)
    sig_locations_updated = Signal(dict)

    _server: ThreadingHTTPServer | None = None
    _server_port: int = 0

    def __init__(self, parent=None):
        super().__init__(parent)
        self._photo_list: list[str] = []
        self._path_to_idx: dict[str, int] = {}
        self._thumb_cache: dict = {}
        self._cache_dir: Path | None = None
        self._gps_cache: dict = {"files": {}, "geo": {}}
        self._pending_geo_grids: dict[str, dict] = {}
        self._path_gkey: dict[str, str] = {}
        self._scan_worker: GpsScanWorker | None = None
        self._page_ready = False
        self._pending_batches: list[list[dict]] = []
        self._pending_fit = False

        st = QSettings("AnicropGeeks", "AnicropStudio")
        saved_theme = str(st.value("map_theme_mode", "auto"))
        self._theme_mode = saved_theme if saved_theme in ("auto", "dark", "light") else "auto"

        self._ensure_server()
        self._init_ui()
        _MAP_STATE["signals"].sig_cluster_clicked.connect(self._on_cluster_clicked)
        _MAP_STATE["signals"].sig_geo_resolved.connect(self._on_geo_resolved)

        self._theme_timer = QTimer(self)
        self._theme_timer.timeout.connect(self._apply_theme_tick)
        self._theme_timer.start(60000)

    @classmethod
    def _ensure_server(cls):
        if cls._server is not None:
            return
        cls._server = ThreadingHTTPServer(("127.0.0.1", 0), _MapHttpHandler)
        cls._server_port = cls._server.server_address[1]
        t = threading.Thread(target=cls._server.serve_forever, daemon=True)
        t.start()

    def _is_dark_now(self) -> bool:
        if self._theme_mode == "dark":
            return True
        if self._theme_mode == "light":
            return False
        hour = datetime.now().hour
        return hour < 6 or hour >= 18

    def _init_ui(self):
        from album import FilmstripDelegate, FilmstripListView, PhotoListModel

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.map_container = QWidget(self)
        mc_l = QVBoxLayout(self.map_container)
        mc_l.setContentsMargins(0, 0, 0, 0)
        mc_l.setSpacing(0)

        if HAS_WEBENGINE:
            self.web_view = QWebEngineView(self.map_container)
            # 开启控制台监听，把浏览器和高德的全部 JS 报错直接喷到终端
            self.web_view.page().javaScriptConsoleMessage = lambda level, msg, line, src: print(f"🌐 [Map JS:{line}]: {msg}")
            self.web_view.setZoomFactor(1.0)
            self.web_view.loadFinished.connect(self._on_web_loaded)
            mc_l.addWidget(self.web_view)
        else:
            self.web_view = None
            lbl_err = QLabel("❌ 未检测到 PySide6.QtWebEngineWidgets，无法渲染高德地图")
            lbl_err.setAlignment(Qt.AlignCenter)
            lbl_err.setStyleSheet("color: #f87171; font-size: 14px;")
            mc_l.addWidget(lbl_err)

        root.addWidget(self.map_container, stretch=1)

        self.strip_drawer = QFrame(self)
        self.strip_drawer.setVisible(False)
        self.strip_drawer.setStyleSheet("QFrame { background-color: rgba(10, 10, 12, 245); border-top: 1px solid #27272a; }")
        sd_l = QVBoxLayout(self.strip_drawer)
        sd_l.setContentsMargins(0, 0, 0, 0)
        sd_l.setSpacing(0)

        sd_head = QFrame(self.strip_drawer)
        sd_head.setFixedHeight(26)
        sd_head.setStyleSheet("QFrame { background-color: #141418; border: none; border-bottom: 1px solid #27272a; }")
        sd_head_l = QHBoxLayout(sd_head)
        sd_head_l.setContentsMargins(10, 0, 8, 0)

        self.lbl_strip_title = QLabel("🎞️ 该区域底片 (0 张) — 单击地图定位 / 双击进大图")
        self.lbl_strip_title.setStyleSheet("color: #38bdf8; font-weight: bold; font-size: 11px; border: none;")
        sd_head_l.addWidget(self.lbl_strip_title)
        sd_head_l.addStretch()

        btn_close_strip = QPushButton("✕ 收起")
        btn_close_strip.setFocusPolicy(Qt.NoFocus)
        btn_close_strip.setStyleSheet("QPushButton { background: transparent; border: 1px solid #3f3f46; border-radius: 3px; padding: 1px 8px; font-size: 11px; color: #a1a1aa; } QPushButton:hover { border-color: #38bdf8; color: #ffffff; }")
        btn_close_strip.clicked.connect(lambda: self.strip_drawer.setVisible(False))
        sd_head_l.addWidget(btn_close_strip)
        sd_l.addWidget(sd_head)

        self.filmstrip_view = FilmstripListView(self.strip_drawer)
        self.filmstrip_model = PhotoListModel()
        self.filmstrip_view.setModel(self.filmstrip_model)
        self.filmstrip_delegate = FilmstripDelegate(self.filmstrip_view, thumb_cache=self._thumb_cache)
        self.filmstrip_view.setItemDelegate(self.filmstrip_delegate)
        self.filmstrip_view.clicked.connect(self._on_strip_clicked)
        self.filmstrip_view.doubleClicked.connect(self._on_strip_double_clicked)
        sd_l.addWidget(self.filmstrip_view)

        root.addWidget(self.strip_drawer)

        self.lbl_status = QLabel("📍 准备就绪", self.map_container)
        self.lbl_status.setStyleSheet("background-color: rgba(18, 18, 22, 230); color: #38bdf8; border: 1px solid #0369a1; border-radius: 14px; padding: 4px 12px; font-size: 11px; font-weight: bold;")
        self.lbl_status.move(14, 14)

        self.float_bar = QFrame(self.map_container)
        self.float_bar.setStyleSheet(
            "QFrame { background-color: rgba(18, 18, 22, 232); border: 1px solid #2e2e36; border-radius: 8px; padding: 4px; }"
            "QPushButton { background-color: transparent; border: 1px solid transparent; border-radius: 5px; padding: 6px 10px; font-size: 11px; font-weight: bold; color: #e4e4e7; text-align: left; }"
            "QPushButton:hover { background-color: #27272a; color: #38bdf8; }"
        )
        fb_l = QVBoxLayout(self.float_bar)
        fb_l.setContentsMargins(4, 6, 4, 6)
        fb_l.setSpacing(4)

        self.btn_3d = QPushButton("🏙️ 3D 街道")
        self.btn_3d.clicked.connect(self._toggle_3d)
        fb_l.addWidget(self.btn_3d)

        self.btn_theme = QPushButton("")
        self.btn_theme.clicked.connect(self._cycle_theme_mode)
        self._refresh_theme_btn()
        fb_l.addWidget(self.btn_theme)

        self.btn_sat = QPushButton("🛰️ 卫星图")
        self.btn_sat.clicked.connect(self._toggle_satellite)
        fb_l.addWidget(self.btn_sat)

        btn_refresh = QPushButton("🔄 实时刷新")
        btn_refresh.clicked.connect(self.refresh_live)
        fb_l.addWidget(btn_refresh)

        btn_sync_gps = QPushButton("🛰️ 轨迹写 GPS")
        btn_sync_gps.clicked.connect(self._open_gps_sync_dialog)
        fb_l.addWidget(btn_sync_gps)

        btn_key = QPushButton("🔑 高德密钥")
        btn_key.clicked.connect(self._config_amap_key)
        fb_l.addWidget(btn_key)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._relayout_floating()

    def _relayout_floating(self):
        self.lbl_status.adjustSize()
        self.lbl_status.move(14, 14)
        self.float_bar.adjustSize()
        fx = max(14, self.map_container.width() - self.float_bar.width() - 14)
        fy = max(14, (self.map_container.height() - self.float_bar.height()) // 2)
        self.float_bar.move(fx, fy)
        self.lbl_status.raise_()
        self.float_bar.raise_()

    def apply_wheel_sensitivity(self, val: int):
        _MAP_STATE["wheel_sens"] = int(val)
        if self._page_ready and self.web_view is not None:
            self.web_view.page().runJavaScript(f"setWheelSensitivity({int(val)});")

    def _refresh_theme_btn(self):
        labels = {
            "auto": f"🌓 自动({'夜' if self._is_dark_now() else '日'})",
            "dark": "🌙 夜间模式",
            "light": "☀️ 日间模式",
        }
        self.btn_theme.setText(labels.get(self._theme_mode, "🌓 自动"))

    def _cycle_theme_mode(self):
        order = ["auto", "dark", "light"]
        self._theme_mode = order[(order.index(self._theme_mode) + 1) % len(order)]
        QSettings("AnicropGeeks", "AnicropStudio").setValue("map_theme_mode", self._theme_mode)
        self._refresh_theme_btn()
        self._apply_theme_tick()

    def _apply_theme_tick(self):
        self._refresh_theme_btn()
        is_dark = self._is_dark_now()
        _MAP_STATE["init_style"] = "amap://styles/darkblue" if is_dark else "amap://styles/normal"
        if self._page_ready and self.web_view is not None:
            self.web_view.page().runJavaScript(f"setMapTheme({'true' if is_dark else 'false'});")

    def _load_map_page(self):
        if self.web_view is None:
            return
        st = QSettings("AnicropGeeks", "AnicropStudio")
        key = _decrypt_secret(str(st.value("amap_js_key", "")).strip())
        sec = _decrypt_secret(str(st.value("amap_js_sec", "")).strip())
        _MAP_STATE["key"] = key
        _MAP_STATE["sec"] = sec
        _MAP_STATE["wheel_sens"] = int(st.value("map_wheel_sensitivity", 40))
        _MAP_STATE["init_style"] = "amap://styles/darkblue" if self._is_dark_now() else "amap://styles/normal"
        self._page_ready = False
        self.web_view.setUrl(QUrl(f"http://127.0.0.1:{self._server_port}/?t={int(os.getpid())}"))

    def load_photos(
        self,
        photo_paths: list[str],
        thumb_cache: dict,
        cache_dir: Path | None,
        extra_gps_cache: dict | None = None,
        path_cache_dirs: dict | None = None,
    ):
        self._photo_list = list(photo_paths)
        self._path_to_idx = {p: i for i, p in enumerate(self._photo_list)}
        self._thumb_cache = thumb_cache
        self.filmstrip_delegate.thumb_cache = thumb_cache
        self._cache_dir = cache_dir
        self._gps_cache = load_gps_cache(cache_dir)
        if extra_gps_cache:
            self._gps_cache.setdefault("files", {}).update(extra_gps_cache.get("files", {}))
            self._gps_cache.setdefault("geo", {}).update(extra_gps_cache.get("geo", {}))

        _MAP_STATE["photos"] = self._photo_list
        _MAP_STATE["cache_dir"] = cache_dir
        _MAP_STATE["path_cache_dirs"] = path_cache_dirs or {}

        self.strip_drawer.setVisible(False)
        st = QSettings("AnicropGeeks", "AnicropStudio")
        cur_key = _decrypt_secret(str(st.value("amap_js_key", "")).strip())
        cur_sec = _decrypt_secret(str(st.value("amap_js_sec", "")).strip())

        if self.web_view is not None and (not self._page_ready or cur_key != _MAP_STATE["key"] or cur_sec != _MAP_STATE["sec"]):
            self._load_map_page()
        elif self._page_ready and self.web_view is not None:
            self.web_view.page().runJavaScript("clearPoints();")
            self._apply_theme_tick()

        self.refresh_live()

    def refresh_live(self):
        if hasattr(self, "_prewarm_worker") and self._prewarm_worker and self._prewarm_worker.isRunning():
            self._prewarm_worker.cancel()
            self._prewarm_worker.wait(100)

    def refresh_live(self):
        if self._scan_worker is not None and self._scan_worker.isRunning():
            self._scan_worker.cancel()
            self._scan_worker.wait(300)

        self._pending_batches.clear()
        self._pending_fit = False
        self._pending_geo_grids.clear()
        self._path_gkey.clear()

        if self._page_ready and self.web_view is not None:
            self.web_view.page().runJavaScript("clearPoints();")

        if not self._photo_list:
            self.lbl_status.setText("📍 当前列表无照片")
            self._relayout_floating()
            return

        self.lbl_status.setText(f"📡 正在实时扫描坐标 0/{len(self._photo_list)}...")
        self._relayout_floating()

        self._scan_worker = GpsScanWorker(self._photo_list, self._gps_cache.get("files", {}))
        self._scan_worker.sig_batch.connect(self._on_scan_batch)
        self._scan_worker.sig_progress.connect(self._on_scan_progress)
        self._scan_worker.sig_finished.connect(self._on_scan_finished)
        self._scan_worker.start()

    def _on_web_loaded(self, ok: bool):
        self._page_ready = True
        if not ok or self.web_view is None:
            return
        self.web_view.setZoomFactor(1.0)
        for b in self._pending_batches:
            self.web_view.page().runJavaScript(f"appendPoints({json.dumps(b, ensure_ascii=False)});")
        self._pending_batches.clear()
        if self._pending_fit:
            self._pending_fit = False
            self.web_view.page().runJavaScript("finishPoints(true);")
            self._dispatch_geo_resolve()

    def _on_scan_batch(self, batch: list[dict]):
        geo_dict = self._gps_cache.get("geo", {})
        for pt in batch:
            gk = pt["gkey"]
            self._path_gkey[pt["path"]] = gk
            if gk not in geo_dict and gk not in self._pending_geo_grids:
                self._pending_geo_grids[gk] = {"gkey": gk, "lat": pt["lat"], "lon": pt["lon"]}

        if self._page_ready and self.web_view is not None:
            self.web_view.page().runJavaScript(f"appendPoints({json.dumps(batch, ensure_ascii=False)});")
        else:
            self._pending_batches.append(batch)

    def _on_scan_progress(self, done: int, total: int):
        self.lbl_status.setText(f"📡 正在实时扫描坐标 {done}/{total}...")
        self._relayout_floating()

    def _on_scan_finished(self, located: int, total: int, updated_files: dict):
        self._gps_cache["files"] = updated_files
        save_gps_cache(self._cache_dir, self._gps_cache)
        self._emit_locations()

        self.lbl_status.setText(f"📍 实时定位: {located} / {total} 张")
        self._relayout_floating()
        if self._page_ready and self.web_view is not None:
            self.web_view.page().runJavaScript("finishPoints(true);")
            self._dispatch_geo_resolve()
        else:
            self._pending_fit = True

        # 【核心：第二阶段点火】GPS 扫完后，提取所有有坐标的底片，自动对齐所属文件夹预热缩略图！
        located_photos = [
            fp for fp, rec in updated_files.items()
            if isinstance(rec, list) and len(rec) >= 3 and rec[1] is not None and rec[2] is not None and os.path.exists(fp)
        ]
        if located_photos:
            if hasattr(self, "_prewarm_worker") and self._prewarm_worker and self._prewarm_worker.isRunning():
                self._prewarm_worker.cancel()
                self._prewarm_worker.wait(200)

            path_cdirs = getattr(self, "_path_cache_dirs", {}) or _MAP_STATE.get("path_cache_dirs", {})
            self._prewarm_worker = MapThumbPrewarmWorker(located_photos, path_cdirs, self._cache_dir)
            self._prewarm_worker.sig_progress.connect(
                lambda cur, tot, loc=located, t=total: (
                    self.lbl_status.setText(f"📍 定位: {loc}/{t} | 🖼️ 预热底片: {cur}/{tot}"),
                    self._relayout_floating()
                )
            )
            self._prewarm_worker.sig_thumb_ready.connect(self._on_map_thumb_ready)
            self._prewarm_worker.sig_finished.connect(
                lambda ready, loc=located, t=total: (
                    self.lbl_status.setText(f"📍 实时定位: {loc}/{t} 张 (底片已就绪)"),
                    self._relayout_floating()
                )
            )
            self._prewarm_worker.start()

    def _on_map_thumb_ready(self, fp: str, qimg: QImage):
        if not qimg.isNull():
            self._thumb_cache[fp] = QPixmap.fromImage(qimg)
            if self.strip_drawer.isVisible():
                if not hasattr(self, "_strip_repaint_timer"):
                    self._strip_repaint_timer = QTimer(self)
                    self._strip_repaint_timer.setSingleShot(True)
                    self._strip_repaint_timer.setInterval(60)
                    self._strip_repaint_timer.timeout.connect(self.filmstrip_view.viewport().update)
                if not self._strip_repaint_timer.isActive():
                    self._strip_repaint_timer.start()

    def _dispatch_geo_resolve(self):
        if self._page_ready and self.web_view is not None and self._pending_geo_grids:
            items = list(self._pending_geo_grids.values())[:60]
            self._pending_geo_grids.clear()
            self.web_view.page().runJavaScript(f"resolveGeoBatch({json.dumps(items, ensure_ascii=False)});")

    def _on_geo_resolved(self, geo_map: dict):
        self._gps_cache.setdefault("geo", {}).update(geo_map)
        save_gps_cache(self._cache_dir, self._gps_cache)
        self._emit_locations()

    def _emit_locations(self):
        geo = self._gps_cache.get("geo", {})
        loc_map = {}
        for fp, rec in self._gps_cache.get("files", {}).items():
            if isinstance(rec, list) and len(rec) >= 3 and rec[1] is not None and rec[2] is not None:
                w_lat, w_lon = float(rec[1]), float(rec[2])
                g_lat, g_lon = wgs84_to_gcj02(w_lat, w_lon)
                gk = f"{g_lat:.3f},{g_lon:.3f}"
                base = resolve_offline_location(w_lat, w_lon)
                if gk in geo:
                    loc_map[fp] = f"{base} {geo[gk]}"
                else:
                    loc_map[fp] = base
        if loc_map:
            self.sig_locations_updated.emit(loc_map)

    def _on_cluster_clicked(self, indices: list[int]):
        if not indices:
            return
        valid_paths = [self._photo_list[idx] for idx in indices if 0 <= idx < len(self._photo_list)]
        if not valid_paths:
            return

        if not hasattr(self, "_strip_tasks"):
            self._strip_tasks = set()
        if not hasattr(self, "_strip_repaint_timer"):
            self._strip_repaint_timer = QTimer(self)
            self._strip_repaint_timer.setSingleShot(True)
            self._strip_repaint_timer.setInterval(60)
            self._strip_repaint_timer.timeout.connect(self.filmstrip_view.viewport().update)

        path_cdirs = _MAP_STATE.get("path_cache_dirs", {})
        missing_thumbs = []

        # 1. 先秒读已有磁盘缓存（新老两代路径全兼容）
        for fp in valid_paths:
            if fp in self._thumb_cache:
                continue
            cdir = path_cdirs.get(fp) or self._cache_dir
            loaded = False
            if cdir and os.path.exists(fp):
                try:
                    mt = os.path.getmtime(fp)
                    ck = hashlib.md5(f"{fp}_{mt}".encode("utf-8")).hexdigest()
                    cf1 = get_thumbs_dir(cdir) / f"{ck}.jpg"
                    cf2 = Path(cdir) / f"{ck}.jpg"
                    target_cf = cf1 if cf1.exists() else (cf2 if cf2.exists() else None)
                    if target_cf:
                        self._thumb_cache[fp] = QPixmap(str(target_cf))
                        loaded = True
                except Exception:
                    pass
            if not loaded and os.path.exists(fp):
                missing_thumbs.append((fp, cdir))

        # 2. 绑定模型并立即展开底栏
        self.filmstrip_delegate.thumb_cache = self._thumb_cache
        self.filmstrip_model.set_photos(valid_paths)
        self.filmstrip_view.doItemsLayout()
        first_idx = self.filmstrip_model.index(0, 0)
        self.filmstrip_view.setCurrentIndex(first_idx)
        self.filmstrip_view.scrollTo(first_idx, QAbstractItemView.EnsureVisible)
        self.lbl_strip_title.setText(f"🎞️ 该区域底片 ({len(valid_paths)} 张) — 单击地图定位 / 双击进大图")
        self.strip_drawer.setVisible(True)
        self.filmstrip_view.viewport().update()

        # 3. 针对未缓存的照片，后台并发极速抽取机内内嵌缩略图（50ms 批量刷上屏幕）
        if missing_thumbs:
            from album import ThumbnailTask
            from PySide6.QtCore import QThreadPool
            pool = QThreadPool.globalInstance()

            def _on_loaded(file_path: str, qimg: QImage):
                if not qimg.isNull():
                    self._thumb_cache[file_path] = QPixmap.fromImage(qimg)
                    if not self._strip_repaint_timer.isActive():
                        self._strip_repaint_timer.start()

            for fp, cdir in missing_thumbs:
                if not cdir:
                    continue
                t = ThumbnailTask(fp, cdir, provisional_ok=True, skip_meta=True)
                t.setAutoDelete(False)
                self._strip_tasks.add(t)
                t.signals.loaded.connect(_on_loaded)
                t.signals.task_done.connect(lambda p, task=t: self._strip_tasks.discard(task))
                pool.start(t)

    def _on_strip_clicked(self, index):
        if not index.isValid():
            return
        fp = index.data(Qt.UserRole)
        orig_idx = self._path_to_idx.get(fp, -1)
        if orig_idx >= 0 and self._page_ready and self.web_view is not None:
            self.web_view.page().runJavaScript(f"panToPhoto({orig_idx});")

    def _on_strip_double_clicked(self, index):
        if not index.isValid():
            return
        fp = index.data(Qt.UserRole)
        if fp:
            self.sig_open_photo.emit(fp)

    def _toggle_3d(self):
        if self._page_ready and self.web_view is not None:
            def _cb(is_3d):
                self.btn_3d.setText("📐 2D 俯视" if is_3d else "🏙️ 3D 街道")
                self.btn_3d.setStyleSheet(
                    "background-color: #0c4a6e; border: 1px solid #0284c7; color: #38bdf8;" if is_3d else ""
                )
            self.web_view.page().runJavaScript("toggle3D();", _cb)

    def _toggle_satellite(self):
        if self._page_ready and self.web_view is not None:
            self.web_view.page().runJavaScript(
                "toggleSatellite();",
                lambda is_sat: self.btn_sat.setText("🗺️ 街道图" if is_sat else "🛰️ 卫星图")
            )

    def _open_gps_sync_dialog(self):
        from track_syncer import GpsSyncDialog
        dlg = GpsSyncDialog(self._photo_list, parent=self)
        if dlg.exec() == QDialog.Accepted or dlg.did_sync:
            self.refresh_live()

    def _config_amap_key(self):
        dlg = AmapKeyDialog(self)
        if dlg.exec() == QDialog.Accepted:
            self._load_map_page()
            self.refresh_live()