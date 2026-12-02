# -*- coding: utf-8 -*-
"""
track_syncer.py - Anicrop Studio 相机-手机 GPS 时间轴自动对撞引擎 (本地零 .xmp 污染版)
特性:
  1. 严格解析 EXIF 0x9003 DateTimeOriginal (支持 JPG/CR3 CMT2/ARW/CR2/NEF/DNG)，彻底杜绝误用修改日期；
  2. 兼容模式: 超出轨迹间隔或首尾边缘的照片，自动吸附到时间距离最近的 GPS 轨迹点；
  3. 性能模式: 同目录存在同名 JPG 时，按去前缀文件名直接把 JPG 的 GPS 写入对应 RAW；
  4. 多线程进度条 + 独立可视化写入弹窗，绝不阻塞界面。
"""

import os
import re
import struct
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, QSettings, QThread, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFileDialog, QFrame,
    QHBoxLayout, QLabel, QLineEdit, QMessageBox, QProgressBar, QPushButton,
    QVBoxLayout
)

from map_view import extract_photo_gps, load_gps_cache, save_gps_cache
from rating_writer import (
    XMP_PACKET_HEADER, XMP_UUID, _atomic_write, _walk_top_boxes
)

JPG_EXTS = {".jpg", ".jpeg"}
RAW_EXTS = {".cr3", ".cr2", ".arw", ".nef", ".dng", ".orf", ".rw2"}


class TrackPoint:
    __slots__ = ("timestamp", "lat", "lon", "alt")

    def __init__(self, timestamp: float, lat: float, lon: float, alt: float = 0.0):
        self.timestamp = timestamp
        self.lat = lat
        self.lon = lon
        self.alt = alt


def normalize_stem(stem: str) -> str:
    """抹平相机色彩空间前缀差异 (IMG_/_MG_/DSC0/_DSC)"""
    lower = stem.lower()
    if lower.startswith("img_") or lower.startswith("_mg_"):
        return lower[4:]
    if lower.startswith("dsc0") or lower.startswith("_dsc"):
        return lower[4:]
    return lower


def parse_gpx_file(gpx_path: str) -> list[TrackPoint]:
    p = Path(gpx_path)
    if not p.exists():
        return []

    points = []
    try:
        tree = ET.parse(str(p))
        root = tree.getroot()
        ns_match = re.match(r"\{.*\}", root.tag)
        ns = ns_match.group(0) if ns_match else ""

        for trkpt in root.iter(f"{ns}trkpt"):
            lat = float(trkpt.attrib.get("lat", 0.0))
            lon = float(trkpt.attrib.get("lon", 0.0))
            ele_node = trkpt.find(f"{ns}ele")
            alt = float(ele_node.text) if ele_node is not None and ele_node.text else 0.0
            time_node = trkpt.find(f"{ns}time")

            if time_node is not None and time_node.text:
                clean_time = time_node.text.strip().replace("Z", "+00:00")
                ts = datetime.fromisoformat(clean_time).timestamp()
                points.append(TrackPoint(ts, lat, lon, alt))
    except Exception as e:
        print(f"❌ GPX 解析异常: {e}")
        return []

    points.sort(key=lambda x: x.timestamp)
    return points


def interpolate_gps(
    points: list[TrackPoint],
    target_ts: float,
    max_gap_sec: float = 300.0,
    compat_mode: bool = False,
) -> tuple[float, float, float, str] | None:
    """
    返回: (lat, lon, alt, match_kind)
      match_kind: "exact" (精确插值/60s内) | "compat" (兼容模式最近点吸附)
    """
    if not points:
        return None

    # 1. 早于轨迹起点
    if target_ts <= points[0].timestamp:
        diff = points[0].timestamp - target_ts
        if diff <= 60.0:
            p = points[0]
            return (p.lat, p.lon, p.alt, "exact")
        if compat_mode and diff <= 86400.0:
            p = points[0]
            return (p.lat, p.lon, p.alt, "compat")
        return None

    # 2. 晚于轨迹终点
    if target_ts >= points[-1].timestamp:
        diff = target_ts - points[-1].timestamp
        if diff <= 60.0:
            p = points[-1]
            return (p.lat, p.lon, p.alt, "exact")
        if compat_mode and diff <= 86400.0:
            p = points[-1]
            return (p.lat, p.lon, p.alt, "compat")
        return None

    # 3. 轨迹区间内二分查找
    low, high = 0, len(points) - 1
    while low <= high:
        mid = (low + high) // 2
        if points[mid].timestamp < target_ts:
            low = mid + 1
        else:
            high = mid - 1

    idx2 = min(len(points) - 1, low)
    idx1 = max(0, idx2 - 1)
    p1, p2 = points[idx1], points[idx2]
    gap = p2.timestamp - p1.timestamp

    if gap > max_gap_sec:
        if compat_mode:
            nearest = p1 if abs(target_ts - p1.timestamp) <= abs(p2.timestamp - target_ts) else p2
            return (nearest.lat, nearest.lon, nearest.alt, "compat")
        return None

    if gap < 0.001:
        return (p1.lat, p1.lon, p1.alt, "exact")

    ratio = (target_ts - p1.timestamp) / gap
    return (
        p1.lat + (p2.lat - p1.lat) * ratio,
        p1.lon + (p2.lon - p1.lon) * ratio,
        p1.alt + (p2.alt - p1.alt) * ratio,
        "exact",
    )


def _parse_tiff_capture_ts(tiff: bytes, endian: str) -> float | None:
    """
    严格从 TIFF IFD 读取真实拍摄时间:
      优先级: 0x9003 (DateTimeOriginal) > 0x9004 (DateTimeDigitized)
      绝不采信 0x0132 (ModifyDate 修改日期)!
    """
    if len(tiff) < 8:
        return None
    ts_orig = 0.0
    ts_digi = 0.0
    subsec = 0.0
    try:
        ifd0_off = struct.unpack(endian + "I", tiff[4:8])[0]
        if ifd0_off <= 0 or ifd0_off + 2 > len(tiff):
            return None

        def _scan_ifd(ifd_off: int):
            nonlocal ts_orig, ts_digi, subsec
            exif_sub = 0
            if ifd_off <= 0 or ifd_off + 2 > len(tiff):
                return 0
            cnt = struct.unpack(endian + "H", tiff[ifd_off : ifd_off + 2])[0]
            for i in range(min(cnt, 200)):
                ep = ifd_off + 2 + i * 12
                if ep + 12 > len(tiff):
                    break
                tag, _ftype, count = struct.unpack(endian + "HHI", tiff[ep : ep + 8])
                raw4 = tiff[ep + 8 : ep + 12]
                if tag == 0x8769:
                    exif_sub = struct.unpack(endian + "I", raw4)[0]
                elif tag == 0x9003 and ts_orig <= 0.0:
                    off = struct.unpack(endian + "I", raw4)[0]
                    if off + 19 <= len(tiff):
                        try:
                            s = tiff[off : off + 19].decode("ascii", errors="ignore")
                            ts_orig = datetime.strptime(s, "%Y:%m:%d %H:%M:%S").timestamp()
                        except Exception:
                            pass
                elif tag == 0x9004 and ts_digi <= 0.0:
                    off = struct.unpack(endian + "I", raw4)[0]
                    if off + 19 <= len(tiff):
                        try:
                            s = tiff[off : off + 19].decode("ascii", errors="ignore")
                            ts_digi = datetime.strptime(s, "%Y:%m:%d %H:%M:%S").timestamp()
                        except Exception:
                            pass
                elif tag == 0x9291 and subsec <= 0.0:
                    try:
                        off = struct.unpack(endian + "I", raw4)[0] if count > 4 else ep + 8
                        if off + count <= len(tiff):
                            s_str = tiff[off : off + count].decode("ascii", errors="ignore").split("\x00")[0].strip()
                            if s_str.isdigit():
                                subsec = float("0." + s_str)
                    except Exception:
                        pass
            return exif_sub

        exif_off = _scan_ifd(ifd0_off)
        if exif_off:
            _scan_ifd(exif_off)
    except Exception:
        pass

    base_ts = ts_orig if ts_orig > 0.0 else ts_digi
    return (base_ts + subsec) if base_ts > 0.0 else None


def _cr3_capture_ts(file_path: str) -> float | None:
    """走读 CR3 moov -> uuid -> CMT2/CMT1 盒，精准提取 0x9003 拍摄时间"""
    try:
        fsize = os.path.getsize(file_path)
        with open(file_path, "rb") as f:
            def walk(start, end):
                pos = start
                while pos + 8 <= min(end, fsize):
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
                    yield bt, pos + hlen, sz - hlen
                    pos += sz

            for bt, off, blen in walk(0, fsize):
                if bt == b"mdat":
                    break
                if bt != b"moov":
                    continue
                for t2, o2, l2 in walk(off, off + blen):
                    if t2 != b"uuid":
                        continue
                    cmts = {}
                    for t3, o3, l3 in walk(o2 + 16, o2 + l2):
                        if t3 in (b"CMT1", b"CMT2") and l3 > 16:
                            f.seek(o3)
                            cmts[t3.decode("ascii")] = f.read(min(l3, 4 * 1024 * 1024))
                    for name in ("CMT2", "CMT1"):
                        blk = cmts.get(name)
                        if blk and len(blk) >= 8:
                            en = "<" if blk[:2] == b"II" else (">" if blk[:2] == b"MM" else None)
                            if en:
                                ts = _parse_tiff_capture_ts(blk, en)
                                if ts is not None:
                                    return ts
                    if cmts:
                        return None
    except Exception:
        pass
    return None


def extract_photo_capture_timestamp(file_path: str) -> float | None:
    """
    精准提取照片拍摄时间戳:
      1. 优先解析 EXIF 0x9003 (DateTimeOriginal) / 0x9004 (DateTimeDigitized)
      2. 其次解析 XMP exif:DateTimeOriginal / xmp:CreateDate
      3. 彻底无 EXIF/XMP 时，才兜底文件创建日期 (min(st_ctime, st_mtime))
    """
    p = Path(file_path)
    if not p.exists():
        return None

    ext = p.suffix.lower()
    if ext == ".cr3":
        ts = _cr3_capture_ts(file_path)
        if ts is not None:
            return ts

    head = b""
    try:
        with open(p, "rb") as f:
            head = f.read(524288)
    except Exception:
        head = b""

    if len(head) > 4 and head[:2] == b"\xff\xd8":
        idx = 2
        n = len(head)
        while idx < n - 4:
            if head[idx] != 0xFF:
                break
            m = head[idx + 1]
            if m in (0xD9, 0xDA):
                break
            ln = int.from_bytes(head[idx + 2 : idx + 4], "big")
            if m == 0xE1:
                body = head[idx + 4 : idx + 2 + ln]
                if body.startswith(b"Exif\x00\x00"):
                    tiff = body[6:]
                    en = "<" if tiff[:2] == b"II" else (">" if tiff[:2] == b"MM" else None)
                    if en:
                        ts = _parse_tiff_capture_ts(tiff, en)
                        if ts is not None:
                            return ts
            idx += 2 + ln
    elif len(head) > 8 and head[:4] in (b"II*\x00", b"MM\x00*"):
        en = "<" if head[:2] == b"II" else ">"
        ts = _parse_tiff_capture_ts(head, en)
        if ts is not None:
            return ts

    if head:
        m_xmp = re.search(
            rb'(?:exif:DateTimeOriginal|xmp:CreateDate)[=>"\s]{1,4}(\d{4})[-:](\d{2})[-:](\d{2})[T ](\d{2}):(\d{2}):(\d{2})',
            head,
        )
        if m_xmp:
            try:
                y, mo, d, hh, mm, ss = (int(x) for x in m_xmp.groups())
                return datetime(y, mo, d, hh, mm, ss).timestamp()
            except Exception:
                pass

    # 最末级兜底：优先使用文件创建日期而非被改动过的修改日期
    try:
        st = p.stat()
        return min(st.st_ctime, st.st_mtime)
    except OSError:
        return None


def _format_xmp_gps_attrs(lat: float, lon: float, alt: float = 0.0) -> tuple[str, str, str, str]:
    lat_ref = "N" if lat >= 0 else "S"
    lon_ref = "E" if lon >= 0 else "W"
    abs_lat, abs_lon = abs(lat), abs(lon)
    lat_d = int(abs_lat)
    lon_d = int(abs_lon)
    lat_str = f"{lat_d},{(abs_lat - lat_d) * 60.0:.4f}{lat_ref}"
    lon_str = f"{lon_d},{(abs_lon - lon_d) * 60.0:.4f}{lon_ref}"
    alt_ref = "0" if alt >= 0 else "1"
    alt_str = f"{abs(alt):.1f}/1"
    return lat_str, lon_str, alt_ref, alt_str


def build_xmp_packet(rating: int = 0, gps: tuple[float, float, float] | None = None) -> bytes:
    """生成同时包含星级与 GPS 的合规 XMP 包（仅用于嵌入文件内部或导出到交付目录）"""
    attrs = []
    if rating > 0:
        attrs.append(f'xmp:Rating="{int(rating)}"')
    if gps is not None:
        lat_s, lon_s, alt_r, alt_s = _format_xmp_gps_attrs(gps[0], gps[1], gps[2] if len(gps) > 2 else 0.0)
        attrs.append(f'exif:GPSLatitude="{lat_s}"')
        attrs.append(f'exif:GPSLongitude="{lon_s}"')
        attrs.append(f'exif:GPSAltitudeRef="{alt_r}"')
        attrs.append(f'exif:GPSAltitude="{alt_s}"')
    attr_str = (" " + " ".join(attrs)) if attrs else ""
    return (
        '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="AnicropStudio">\n'
        ' <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n'
        '  <rdf:Description rdf:about="" xmlns:xmp="http://ns.adobe.com/xap/1.0/" '
        f'xmlns:exif="http://ns.adobe.com/exif/1.0/"{attr_str}/>\n'
        ' </rdf:RDF>\n'
        '</x:xmpmeta>\n'
        '<?xpacket end="w"?>'
    ).encode("utf-8")


def _patch_xmp_gps(packet: bytes, lat: float, lon: float, alt: float = 0.0) -> bytes | None:
    lat_s, lon_s, alt_r, alt_s = _format_xmp_gps_attrs(lat, lon, alt)
    out = packet
    for tag, val in (
        ("exif:GPSLatitude", lat_s),
        ("exif:GPSLongitude", lon_s),
        ("exif:GPSAltitudeRef", alt_r),
        ("exif:GPSAltitude", alt_s),
    ):
        pat_attr = re.compile(rf'({tag}\s*=\s*")([^"]*)(")'.encode("ascii"))
        pat_elem = re.compile(rf'(<{tag}>)([^<]*)(</{tag}>)'.encode("ascii"))
        val_b = val.encode("ascii")
        if pat_attr.search(out):
            out = pat_attr.sub(rb"\g<1>" + val_b + rb"\g<3>", out, count=1)
        elif pat_elem.search(out):
            out = pat_elem.sub(rb"\g<1>" + val_b + rb"\g<3>", out, count=1)
        else:
            m = re.search(rb"<rdf:Description\b", out)
            if not m:
                return None
            if b"xmlns:exif" not in out:
                tag_end0 = out.find(b">", m.end())
                if tag_end0 < 0:
                    return None
                ins0 = tag_end0 - 1 if out[tag_end0 - 1 : tag_end0] == b"/" else tag_end0
                out = out[:ins0] + b' xmlns:exif="http://ns.adobe.com/exif/1.0/"' + out[ins0:]
                m = re.search(rb"<rdf:Description\b", out)
            if not m:
                return None
            tag_end = out.find(b">", m.end())
            if tag_end < 0:
                return None
            insert_at = tag_end - 1 if out[tag_end - 1:tag_end] == b"/" else tag_end
            inj = f' {tag}="{val}"'.encode("ascii")
            out = out[:insert_at] + inj + out[insert_at:]
    return out


def _embed_gps_into_jpg(path: Path, lat: float, lon: float, alt: float) -> bool:
    data = path.read_bytes()
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return False
    idx, insert_pos = 2, 2
    while idx < len(data) - 4:
        if data[idx] != 0xFF:
            break
        marker = data[idx + 1]
        if marker in (0xD9, 0xDA):
            break
        length = int.from_bytes(data[idx + 2:idx + 4], "big")
        seg_start, seg_end = idx, idx + 2 + length
        body = data[idx + 4:seg_end]
        if marker == 0xE1 and body.startswith(XMP_PACKET_HEADER):
            packet = body[len(XMP_PACKET_HEADER):]
            new_pkt = _patch_xmp_gps(packet, lat, lon, alt) or build_xmp_packet(0, (lat, lon, alt))
            new_body = XMP_PACKET_HEADER + new_pkt
            if len(new_body) + 2 > 65533:
                return False
            new_seg = b"\xff\xe1" + (len(new_body) + 2).to_bytes(2, "big") + new_body
            ok, _ = _atomic_write(path, data[:seg_start] + new_seg + data[seg_end:])
            return ok
        idx = seg_end
        if marker in (0xE0, 0xE1, 0xE2, 0xEE):
            insert_pos = seg_end
    body = XMP_PACKET_HEADER + build_xmp_packet(0, (lat, lon, alt))
    seg = b"\xff\xe1" + (len(body) + 2).to_bytes(2, "big") + body
    ok, _ = _atomic_write(path, data[:insert_pos] + seg + data[insert_pos:])
    return ok


def _embed_gps_into_cr3(path: Path, lat: float, lon: float, alt: float) -> bool:
    from rating_writer import _fit_xmp_exact_len
    data = path.read_bytes()
    if len(data) < 16 or data[4:8] not in (b"ftyp", b"wide", b"moov", b"mdat", b"uuid", b"free"):
        return False
    for off, hdr, size, typ in _walk_top_boxes(data):
        if typ == b"uuid" and data[off + hdr:off + hdr + 16] == XMP_UUID:
            packet = data[off + hdr + 16:off + size]
            new_pkt = _patch_xmp_gps(packet, lat, lon, alt) or build_xmp_packet(0, (lat, lon, alt))
            fitted = _fit_xmp_exact_len(packet, new_pkt)
            if fitted is None:
                return False
            new_box = data[off : off + hdr + 16] + fitted
            ok, _ = _atomic_write(path, data[:off] + new_box + data[off + size:])
            return ok
    # 无预留 XMP 填充区时绝不向 CR3 尾部追加盒，仅依赖 gps_cache.json 与导出伴生 .xmp
    return False


def _resolve_cache_dir_for_folder(folder: Path) -> Path:
    from album import get_app_cache_root
    cache_root = get_app_cache_root()
    folder_name = folder.name.strip() or "Unnamed"
    candidate = cache_root / folder_name
    meta_file = candidate / ".source_meta"
    idx = 1
    while candidate.exists():
        if meta_file.exists():
            try:
                if meta_file.read_text(encoding="utf-8").strip() == str(folder.resolve()):
                    return candidate
            except Exception:
                pass
        candidate = cache_root / f"{folder_name}_{idx:03d}"
        meta_file = candidate / ".source_meta"
        idx += 1
    candidate.mkdir(parents=True, exist_ok=True)
    try:
        meta_file.write_text(str(folder.resolve()), encoding="utf-8")
    except Exception:
        pass
    return candidate


def _write_gps_to_file(p: Path, lat: float, lon: float, alt: float, embed_into_jpg_cr3: bool):
    if not embed_into_jpg_cr3:
        return
    ext = p.suffix.lower()
    try:
        if ext in JPG_EXTS:
            _embed_gps_into_jpg(p, lat, lon, alt)
        elif ext in (".cr3", ".cr2"):
            _embed_gps_into_cr3(p, lat, lon, alt)
    except Exception:
        pass


def batch_sync_photos_with_track(
    photo_paths: list[str],
    gpx_path: str,
    time_offset_sec: float = 0.0,
    embed_into_jpg_cr3: bool = True,
    compat_mode: bool = False,
    perf_mode: bool = False,
    progress_cb=None,
    cancel_cb=None,
) -> dict:
    """
    批量对撞总入口（本地绝不产生 .xmp 残尸）:
      - compat_mode: 未精确命中时，自动兼容吸附到时间距离最近的 GPS 轨迹点
      - perf_mode  : 同目录存在同名 JPG 时，跳过 RAW 时间戳与轨迹计算，直接把 JPG 的 GPS 写入 RAW
    """
    points = parse_gpx_file(gpx_path) if gpx_path else []
    if not points and not perf_mode:
        return {"success": False, "msg": "GPX 轨迹文件中未提取到有效点"}

    total = len(photo_paths)
    exact_cnt = 0
    compat_cnt = 0
    perf_raw_cnt = 0
    skipped = 0
    done = 0
    by_folder: dict[Path, list[tuple[str, float, float, float]]] = {}

    def _emit_prog(fp_str: str):
        if progress_cb:
            progress_cb(done, total, Path(fp_str).name)

    def _match_by_track(fp_str: str) -> tuple[float, float, float, str] | None:
        if not points:
            return None
        cap_ts = extract_photo_capture_timestamp(fp_str)
        if cap_ts is None:
            return None
        return interpolate_gps(points, cap_ts + time_offset_sec, compat_mode=compat_mode)

    if perf_mode:
        # 按 (目录, 去前缀编号) 分组，优先跑 JPG，RAW 直接按名字抄同名 JPG 的 GPS
        groups: dict[tuple[Path, str], dict[str, list[str]]] = {}
        for fp in photo_paths:
            p = Path(fp)
            key = (p.parent, normalize_stem(p.stem))
            bucket = groups.setdefault(key, {"jpg": [], "raw": []})
            if p.suffix.lower() in JPG_EXTS:
                bucket["jpg"].append(fp)
            else:
                bucket["raw"].append(fp)

        for _key, bucket in groups.items():
            if cancel_cb and cancel_cb():
                break

            group_geo: tuple[float, float, float] | None = None

            # 1. 先处理同组 JPG（先对撞 GPX；无 GPX 或未命中时尝试读取 JPG 自带 GPS）
            for j_fp in bucket["jpg"]:
                if cancel_cb and cancel_cb():
                    break
                p = Path(j_fp)
                geo_res = _match_by_track(j_fp)
                if geo_res is not None:
                    lat, lon, alt, kind = geo_res
                    _write_gps_to_file(p, lat, lon, alt, embed_into_jpg_cr3)
                    by_folder.setdefault(p.parent, []).append((j_fp, lat, lon, alt))
                    group_geo = (lat, lon, alt)
                    if kind == "compat":
                        compat_cnt += 1
                    else:
                        exact_cnt += 1
                else:
                    existing = extract_photo_gps(j_fp)
                    if existing is not None:
                        group_geo = (existing[0], existing[1], 0.0)
                        by_folder.setdefault(p.parent, []).append((j_fp, existing[0], existing[1], 0.0))
                        exact_cnt += 1
                    else:
                        skipped += 1
                done += 1
                _emit_prog(j_fp)

            # 2. 同名 RAW：若 JPG 已有 GPS，直接透传写入 RAW；否则孤儿 RAW 回退走轨迹对撞
            for r_fp in bucket["raw"]:
                if cancel_cb and cancel_cb():
                    break
                p = Path(r_fp)
                if group_geo is not None:
                    lat, lon, alt = group_geo
                    _write_gps_to_file(p, lat, lon, alt, embed_into_jpg_cr3)
                    by_folder.setdefault(p.parent, []).append((r_fp, lat, lon, alt))
                    perf_raw_cnt += 1
                else:
                    geo_res = _match_by_track(r_fp)
                    if geo_res is not None:
                        lat, lon, alt, kind = geo_res
                        _write_gps_to_file(p, lat, lon, alt, embed_into_jpg_cr3)
                        by_folder.setdefault(p.parent, []).append((r_fp, lat, lon, alt))
                        if kind == "compat":
                            compat_cnt += 1
                        else:
                            exact_cnt += 1
                    else:
                        skipped += 1
                done += 1
                _emit_prog(r_fp)
    else:
        for fp in photo_paths:
            if cancel_cb and cancel_cb():
                break
            p = Path(fp)
            geo_res = _match_by_track(fp)
            if geo_res is not None:
                lat, lon, alt, kind = geo_res
                _write_gps_to_file(p, lat, lon, alt, embed_into_jpg_cr3)
                by_folder.setdefault(p.parent, []).append((fp, lat, lon, alt))
                if kind == "compat":
                    compat_cnt += 1
                else:
                    exact_cnt += 1
            else:
                skipped += 1
            done += 1
            _emit_prog(fp)

    # 统一写入对应目录的 .cache/gps_cache.json
    for folder, items in by_folder.items():
        cdir = _resolve_cache_dir_for_folder(folder)
        cache_data = load_gps_cache(cdir)
        files_map = cache_data.setdefault("files", {})
        for fp, lat, lon, _alt in items:
            try:
                mt = os.path.getmtime(fp)
                files_map[fp] = [mt, round(lat, 6), round(lon, 6)]
            except OSError:
                pass
        save_gps_cache(cdir, cache_data)

    matched = exact_cnt + compat_cnt + perf_raw_cnt
    return {
        "success": True,
        "canceled": bool(cancel_cb and cancel_cb()),
        "total": total,
        "matched": matched,
        "exact_count": exact_cnt,
        "compat_count": compat_cnt,
        "perf_raw_count": perf_raw_cnt,
        "skipped": skipped,
    }


class GpsSyncWorker(QThread):
    sig_progress = Signal(int, int, str)
    sig_finished = Signal(dict)

    def __init__(
        self,
        photo_paths: list[str],
        gpx_path: str,
        time_offset_sec: float = 0.0,
        compat_mode: bool = False,
        perf_mode: bool = False,
    ):
        super().__init__()
        self.photo_paths = list(photo_paths)
        self.gpx_path = gpx_path
        self.time_offset_sec = time_offset_sec
        self.compat_mode = compat_mode
        self.perf_mode = perf_mode
        self._canceled = False

    def cancel(self):
        self._canceled = True

    def run(self):
        res = batch_sync_photos_with_track(
            photo_paths=self.photo_paths,
            gpx_path=self.gpx_path,
            time_offset_sec=self.time_offset_sec,
            embed_into_jpg_cr3=True,
            compat_mode=self.compat_mode,
            perf_mode=self.perf_mode,
            progress_cb=lambda cur, tot, name: self.sig_progress.emit(cur, tot, name),
            cancel_cb=lambda: self._canceled,
        )
        self.sig_finished.emit(res)


class GpsSyncDialog(QDialog):
    """GPX 轨迹批量写入 GPS 工作台（支持进度条、兼容模式、性能模式）"""

    def __init__(self, photo_paths: list[str], parent=None):
        super().__init__(parent)
        self.photo_paths = list(photo_paths)
        self.worker: GpsSyncWorker | None = None
        self.did_sync = False
        self.st = QSettings("AnicropGeeks", "AnicropStudio")

        self.setWindowTitle("🛰️ GPX 轨迹写入照片 GPS 坐标")
        self.resize(560, 400)
        self.setAcceptDrops(True)
        self.setStyleSheet("""
            QDialog { background-color: #141418; color: #e4e4e7; }
            QLabel { color: #e4e4e7; font-size: 12px; }
            QLineEdit, QDoubleSpinBox, QComboBox {
                background-color: #1c1c22; border: 1px solid #3f3f46;
                border-radius: 5px; padding: 6px 8px; color: #ffffff;
            }
            QLineEdit:focus, QDoubleSpinBox:focus { border-color: #38bdf8; }
            QPushButton {
                background-color: #27272a; border: 1px solid #3f3f46;
                border-radius: 5px; padding: 6px 14px; font-weight: bold; color: #e4e4e7;
            }
            QPushButton:hover { border-color: #38bdf8; color: #38bdf8; }
            QPushButton#StartBtn { background-color: #0284c7; border: none; color: #ffffff; padding: 8px 20px; }
            QPushButton#StartBtn:hover { background-color: #0369a1; }
            QPushButton#StartBtn:disabled { background-color: #27272a; color: #52525b; }
            QPushButton#CancelBtn { background-color: #991b1b; border: none; color: #ffffff; }
            QProgressBar {
                background-color: #1f1f24; border: 1px solid #3f3f46; border-radius: 5px;
                text-align: center; color: #f4f4f5; font-weight: bold; height: 18px;
            }
            QProgressBar::chunk { background-color: #0284c7; border-radius: 4px; }
        """)
        self._init_ui()

    def _init_ui(self):
        v = QVBoxLayout(self)
        v.setContentsMargins(18, 18, 18, 18)
        v.setSpacing(12)

        v.addWidget(QLabel("📍 1. 选择 GPX 轨迹文件（支持直接将 .gpx 文件拖入窗口）:"))
        h_gpx = QHBoxLayout()
        self.edit_gpx = QLineEdit(str(self.st.value("last_gpx_path", "")))
        self.edit_gpx.setPlaceholderText("选择手机导出的 .gpx 轨迹文件...")
        h_gpx.addWidget(self.edit_gpx, stretch=1)
        self.btn_browse_gpx = QPushButton("浏览...")
        self.btn_browse_gpx.clicked.connect(self._browse_gpx)
        h_gpx.addWidget(self.btn_browse_gpx)
        v.addLayout(h_gpx)

        h_scope = QHBoxLayout()
        h_scope.addWidget(QLabel("📂 2. 目标照片范围:"))
        self.combo_scope = QComboBox()
        self.combo_scope.addItem(f"当前列表全部照片 ({len(self.photo_paths)} 张)", "current")
        self.combo_scope.addItem("自定义扫描文件夹...", "folder")
        self.combo_scope.currentIndexChanged.connect(self._on_scope_changed)
        h_scope.addWidget(self.combo_scope, stretch=1)
        v.addLayout(h_scope)

        self.folder_box = QFrame()
        self.folder_box.setVisible(False)
        fb_l = QHBoxLayout(self.folder_box)
        fb_l.setContentsMargins(0, 0, 0, 0)
        self.edit_folder = QLineEdit()
        self.edit_folder.setPlaceholderText("选择要批量写入 GPS 的照片目录...")
        fb_l.addWidget(self.edit_folder, stretch=1)
        btn_b_dir = QPushButton("浏览...")
        btn_b_dir.clicked.connect(self._browse_folder)
        fb_l.addWidget(btn_b_dir)
        v.addWidget(self.folder_box)

        h_off = QHBoxLayout()
        h_off.addWidget(QLabel("⏱️ 3. 相机时钟偏差补偿 (秒，正数=相机慢了需加秒):"))
        self.spin_offset = QDoubleSpinBox()
        self.spin_offset.setRange(-86400.0, 86400.0)
        self.spin_offset.setDecimals(1)
        self.spin_offset.setSingleStep(1.0)
        self.spin_offset.setValue(float(self.st.value("gps_time_offset", 0.0)))
        self.spin_offset.setFixedWidth(110)
        h_off.addWidget(self.spin_offset)
        h_off.addStretch()
        v.addLayout(h_off)

        opt_box = QFrame()
        opt_box.setStyleSheet("QFrame { background-color: #18181e; border: 1px solid #27272f; border-radius: 6px; padding: 8px; }")
        ob_l = QVBoxLayout(opt_box)
        ob_l.setSpacing(6)

        self.cb_compat = QCheckBox("🧲 兼容模式（未精确命中轨迹时，自动兼容吸附到时间最近的 GPS 点）")
        self.cb_compat.setChecked(self.st.value("gps_sync_compat_mode", True, type=bool))
        self.cb_compat.setStyleSheet("color: #38bdf8; font-weight: bold;")
        ob_l.addWidget(self.cb_compat)

        self.cb_perf = QCheckBox("⚡ 性能模式（存在同名 JPG 时直接按文件名将 JPG 的 GPS 写入 RAW）")
        self.cb_perf.setChecked(self.st.value("gps_sync_perf_mode", False, type=bool))
        self.cb_perf.setStyleSheet("color: #4ade80; font-weight: bold;")
        ob_l.addWidget(self.cb_perf)

        v.addWidget(opt_box)

        self.progress_bar = QProgressBar()
        self.progress_bar.setValue(0)
        v.addWidget(self.progress_bar)

        self.lbl_status = QLabel("就绪：等待开始写入 GPS")
        self.lbl_status.setStyleSheet("color: #a1a1aa; font-family: Consolas, 'Segoe UI', sans-serif; font-size: 11px;")
        v.addWidget(self.lbl_status)

        v.addStretch()

        btns = QHBoxLayout()
        btns.addStretch()
        self.btn_stop = QPushButton("中止")
        self.btn_stop.setObjectName("CancelBtn")
        self.btn_stop.setVisible(False)
        self.btn_stop.clicked.connect(self._on_stop)
        btns.addWidget(self.btn_stop)

        self.btn_close = QPushButton("关闭")
        self.btn_close.clicked.connect(self.reject)
        btns.addWidget(self.btn_close)

        self.btn_start = QPushButton("🚀 开始写入 GPS")
        self.btn_start.setObjectName("StartBtn")
        self.btn_start.clicked.connect(self._on_start)
        btns.addWidget(self.btn_start)
        v.addLayout(btns)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        if urls:
            lp = urls[0].toLocalFile()
            if lp.lower().endswith(".gpx"):
                self.edit_gpx.setText(lp)
                event.acceptProposedAction()

    def _browse_gpx(self):
        f, _ = QFileDialog.getOpenFileName(self, "选择 GPX 轨迹文件", self.edit_gpx.text() or "", "GPX 轨迹 (*.gpx);;所有文件 (*.*)")
        if f:
            self.edit_gpx.setText(f)

    def _browse_folder(self):
        d = QFileDialog.getExistingDirectory(self, "选择目标照片文件夹", self.edit_folder.text() or "")
        if d:
            self.edit_folder.setText(d)

    def _on_scope_changed(self):
        self.folder_box.setVisible(self.combo_scope.currentData() == "folder")

    def _on_start(self):
        gpx_path = self.edit_gpx.text().strip()
        perf = self.cb_perf.isChecked()
        compat = self.cb_compat.isChecked()

        if not gpx_path or not os.path.isfile(gpx_path):
            if not perf:
                QMessageBox.warning(self, "缺少轨迹", "请先选择有效的 .gpx 轨迹文件！")
                return
            gpx_path = ""

        if self.combo_scope.currentData() == "folder":
            folder = self.edit_folder.text().strip()
            if not folder or not os.path.isdir(folder):
                QMessageBox.warning(self, "目录无效", "请选择有效的照片文件夹！")
                return
            valid_exts = JPG_EXTS | RAW_EXTS
            targets = [str(f) for f in Path(folder).iterdir() if f.is_file() and f.suffix.lower() in valid_exts]
        else:
            targets = list(self.photo_paths)

        if not targets:
            QMessageBox.information(self, "无照片", "当前范围内没有可写入的照片。")
            return

        if gpx_path:
            self.st.setValue("last_gpx_path", gpx_path)
        self.st.setValue("gps_time_offset", self.spin_offset.value())
        self.st.setValue("gps_sync_compat_mode", compat)
        self.st.setValue("gps_sync_perf_mode", perf)

        self.progress_bar.setValue(0)
        self.lbl_status.setText(f"正在准备处理 {len(targets)} 张照片...")
        self.btn_start.setEnabled(False)
        self.btn_close.setEnabled(False)
        self.btn_stop.setVisible(True)

        self.worker = GpsSyncWorker(
            photo_paths=targets,
            gpx_path=gpx_path,
            time_offset_sec=self.spin_offset.value(),
            compat_mode=compat,
            perf_mode=perf,
        )
        self.worker.sig_progress.connect(self._on_progress)
        self.worker.sig_finished.connect(self._on_finished)
        self.worker.start()

    def _on_stop(self):
        if self.worker and self.worker.isRunning():
            self.worker.cancel()
            self.btn_stop.setEnabled(False)
            self.lbl_status.setText("正在安全中止...")

    def _on_progress(self, cur: int, tot: int, name: str):
        pct = int((cur / tot) * 100) if tot > 0 else 100
        self.progress_bar.setValue(pct)
        self.lbl_status.setText(f"[{cur}/{tot}] ({pct}%) 正在处理: {name}")

    def _on_finished(self, res: dict):
        self.btn_start.setEnabled(True)
        self.btn_close.setEnabled(True)
        self.btn_stop.setVisible(False)
        self.btn_stop.setEnabled(True)

        if not res.get("success", False):
            self.lbl_status.setText(f"❌ 失败: {res.get('msg', '未知错误')}")
            QMessageBox.warning(self, "写入失败", res.get("msg", "未知错误"))
            return

        if res.get("matched", 0) > 0:
            self.did_sync = True

        self.progress_bar.setValue(100)
        msg = (
            f"处理完成！\n\n"
            f"• 总扫描照片: {res['total']} 张\n"
            f"• 精确轨迹匹配: {res['exact_count']} 张\n"
            f"• 兼容模式吸附: {res['compat_count']} 张\n"
            f"• 性能模式 JPG→RAW 透传: {res['perf_raw_count']} 张\n"
            f"• 未匹配跳过: {res['skipped']} 张"
        )
        self.lbl_status.setText(f"✅ 完成: 成功写入 {res['matched']} 张，跳过 {res['skipped']} 张")
        QMessageBox.information(self, "GPS 写入完成", msg)
        if self.did_sync:
            self.accept()


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 3:
        print("用法: python track_syncer.py 轨迹.gpx 照片文件夹 [时间偏差秒数]")
    else:
        gpx = sys.argv[1]
        folder = Path(sys.argv[2])
        offset = float(sys.argv[3]) if len(sys.argv) > 3 else 0.0
        all_photos = [str(f) for f in folder.iterdir() if f.is_file()]
        print(f"🚀 正在将 {len(all_photos)} 张照片与轨迹对撞 (偏移补偿: {offset}s)...")
        res = batch_sync_photos_with_track(all_photos, gpx, offset)
        print(f"✅ 处理完成: 成功写入 {res['matched']} 张（零 .xmp 污染），未匹配 {res['skipped']} 张")