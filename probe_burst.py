# -*- coding: utf-8 -*-
"""
burst_grouper.py - Anicrop Studio 连拍智能聚类与 iOS 4~6 拟物飞入飞出叠放引擎
1. 三档连拍识别架构:
   - 正常 (normal): 硬件连拍最高优先隔离封组 + 残余散片 20s 视觉连续性独立判断
   - 严格 (strict): 硬件连拍最高优先隔离封组 + 残余散片 4s 严苛视觉连续性独立判断
   - 宽松 (loose) : 不受快门松手波次阻断，同机位 20s 内连续拍摄直接按场景一锅端聚拢
2. 暗房状态异动动态拆组:
   - pick 模式: 被挑选点亮的好片自动脱离连拍堆，单立展示
   - reject 模式: 被标记剔除的废片自动脱离连拍堆，单立展示
"""

import math
import os
import re
import struct
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np
from PySide6.QtCore import (
    QEasingCurve, QPointF, QRectF, QSettings, Qt, QTimer, Signal
)
from PySide6.QtGui import (
    QBrush, QColor, QFont, QFontMetrics, QImage, QKeyEvent,
    QMouseEvent, QPainter, QPen, QPixmap
)
from PySide6.QtWidgets import QWidget


@dataclass
class BurstMetadata:
    timestamp: float = 0.0          # 真实 EXIF 拍摄绝对时间戳 (含亚秒)
    burst_uuid: str = ""            # 仅限明确标注的 BurstUUID / BurstID
    hardware_seq: int = 0           # 机内硬件连拍递增序号 (1, 2, 3...)
    canon_drive: int = 0            # 佳能 CameraSettings[5] DriveMode (0=单拍, 1/3/4/5/6/8/9/10=连拍)


_BURST_META_CACHE: dict[str, BurstMetadata] = {}
_EXPLICIT_BURST_RE = re.compile(
    rb'(?:BurstUUID|GCamera:BurstID)[^0-9a-zA-Z]{1,24}([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-zA-Z_-]{8,40})'
)
_XMP_DATE_RE = re.compile(
    rb'(?:exif:DateTimeOriginal|xmp:CreateDate)[=>"\s]{1,4}(\d{4})[-:](\d{2})[-:](\d{2})[T ](\d{2}):(\d{2}):(\d{2})'
)
_CANON_CONT_DRIVES = {1, 3, 4, 5, 6, 8, 9, 10}


def get_burst_sensitivity() -> str:
    st = QSettings("AnicropGeeks", "AnicropStudio")
    val = str(st.value("burst_sensitivity", "normal"))
    return val if val in ("normal", "strict", "loose") else "normal"


def _cr3_cmt_blocks(file_path: str) -> dict[str, bytes]:
    """轻量读取 CR3 盒结构里的 CMT1/CMT2/CMT3 元数据块"""
    cmts: dict[str, bytes] = {}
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
                    for t3, o3, l3 in walk(o2 + 16, o2 + l2):
                        if t3.startswith(b"CMT") and l3 > 16:
                            f.seek(o3)
                            cmts[t3.decode(errors="ignore")] = f.read(min(l3, 4 * 1024 * 1024))
                    if cmts:
                        return cmts
    except Exception:
        pass
    return cmts


def _parse_canon_mn_ifd(tiff: bytes, endian: str, mn_off: int) -> tuple[int, int]:
    """解析佳能 MakerNote IFD，返回 (SequenceNumber, DriveMode)"""
    hw_seq = 0
    drive = 0
    try:
        cnt = struct.unpack_from(endian + 'H', tiff, mn_off)[0]
        if 0 < cnt <= 300 and mn_off + 2 + cnt * 12 <= len(tiff):
            for k in range(cnt):
                p = mn_off + 2 + k * 12
                mtag, mtyp, mc = struct.unpack_from(endian + 'HHI', tiff, p)
                if mtag == 0x0001 and mc >= 6:  # CameraSettings[5] = DriveMode
                    vo = struct.unpack_from(endian + 'I', tiff, p + 8)[0]
                    if vo + 12 <= len(tiff):
                        drive = struct.unpack_from(endian + 'h', tiff, vo + 10)[0]
                elif mtag == 0x0004 and mc >= 12:  # ShotInfo[9] = SequenceNumber
                    vo = struct.unpack_from(endian + 'I', tiff, p + 8)[0]
                    if vo + 20 <= len(tiff):
                        seq = struct.unpack_from(endian + 'h', tiff, vo + 18)[0]
                        if 1 <= seq <= 200:
                            hw_seq = seq
    except Exception:
        pass
    return hw_seq, drive


def _parse_tiff_meta(tiff: bytes, endian: str) -> tuple[float, float, int, int]:
    """从 TIFF 结构精确解析 DateTimeOriginal (0x9003)、SubSec (0x9291)、硬件序号及佳能 DriveMode"""
    ts = 0.0
    subsec = 0.0
    fallback_ts = 0.0
    hw_seq = 0
    canon_drive = 0
    try:
        ifd0_off = struct.unpack(endian + 'I', tiff[4:8])[0]
        if ifd0_off <= 0 or ifd0_off + 2 > len(tiff):
            return 0.0, 0.0, 0, 0
        n0 = struct.unpack(endian + 'H', tiff[ifd0_off : ifd0_off + 2])[0]
        exif_off = None
        mn_off = None
        for i in range(min(n0, 120)):
            ep = ifd0_off + 2 + i * 12
            if ep + 12 > len(tiff):
                break
            tag, ftype, count = struct.unpack(endian + 'HHI', tiff[ep : ep + 8])
            val_raw = tiff[ep + 8 : ep + 12]
            if tag == 0x8769:
                exif_off = struct.unpack(endian + 'I', val_raw)[0]
            elif tag == 0x927C:
                mn_off = struct.unpack(endian + 'I', val_raw)[0]
            elif tag == 0x0132 and fallback_ts <= 0.0:
                off = struct.unpack(endian + 'I', val_raw)[0]
                if off + 19 <= len(tiff):
                    try:
                        s = tiff[off : off + 19].decode('ascii', errors='ignore')
                        fallback_ts = datetime.strptime(s, "%Y:%m:%d %H:%M:%S").timestamp()
                    except Exception:
                        pass

        if exif_off and exif_off + 2 <= len(tiff):
            n1 = struct.unpack(endian + 'H', tiff[exif_off : exif_off + 2])[0]
            for j in range(min(n1, 180)):
                ep = exif_off + 2 + j * 12
                if ep + 12 > len(tiff):
                    break
                tag, ftype, count = struct.unpack(endian + 'HHI', tiff[ep : ep + 8])
                val_raw = tiff[ep + 8 : ep + 12]

                if tag == 0x9003:
                    off = struct.unpack(endian + 'I', val_raw)[0]
                    if off + 19 <= len(tiff):
                        try:
                            s = tiff[off : off + 19].decode('ascii', errors='ignore')
                            ts = datetime.strptime(s, "%Y:%m:%d %H:%M:%S").timestamp()
                        except Exception:
                            pass
                elif tag == 0x9004 and fallback_ts <= 0.0:
                    off = struct.unpack(endian + 'I', val_raw)[0]
                    if off + 19 <= len(tiff):
                        try:
                            s = tiff[off : off + 19].decode('ascii', errors='ignore')
                            fallback_ts = datetime.strptime(s, "%Y:%m:%d %H:%M:%S").timestamp()
                        except Exception:
                            pass
                elif tag == 0x9291:
                    try:
                        off = struct.unpack(endian + 'I', val_raw)[0] if count > 4 else ep + 8
                        if off + count <= len(tiff):
                            s_str = tiff[off : off + count].decode('ascii', errors='ignore').split('\x00')[0].strip()
                            if s_str.isdigit():
                                subsec = float("0." + s_str)
                    except Exception:
                        pass
                elif tag == 0x927C and not mn_off:
                    mn_off = struct.unpack(endian + 'I', val_raw)[0]

        if mn_off and mn_off + 16 < len(tiff):
            if tiff[mn_off : mn_off + 4] == b'SONY':
                cnt = struct.unpack_from('<H', tiff, mn_off + 12)[0]
                if 0 < cnt <= 512:
                    for k in range(cnt):
                        p = mn_off + 14 + k * 12
                        if p + 12 > len(tiff):
                            break
                        mtag, mtyp, mc = struct.unpack_from('<HHI', tiff, p)
                        if mtag == 0xB04A and mtyp == 3 and mc == 1:
                            hw_seq = struct.unpack_from('<H', tiff, p + 8)[0]
                            break
            else:
                hw_seq, canon_drive = _parse_canon_mn_ifd(tiff, endian, mn_off)
    except Exception:
        pass
    return (ts if ts > 0.0 else fallback_ts), subsec, hw_seq, canon_drive


def extract_burst_metadata(file_path: str) -> BurstMetadata:
    """提取真实 EXIF 拍摄时间戳 + 硬件连拍标志 (不看文件序号)"""
    if file_path in _BURST_META_CACHE:
        return _BURST_META_CACHE[file_path]

    meta = BurstMetadata()
    ext = Path(file_path).suffix.lower()
    ts = 0.0
    subsec = 0.0
    hw_seq = 0
    canon_drive = 0
    head = b""

    if ext == ".cr3":
        cmts = _cr3_cmt_blocks(file_path)
        if "CMT2" in cmts:
            t2 = cmts["CMT2"]
            e2 = '<' if t2[:2] == b'II' else '>'
            ts, subsec, _, _ = _parse_tiff_meta(t2, e2)
        if "CMT3" in cmts:
            t3 = cmts["CMT3"]
            e3 = '<' if t3[:2] == b'II' else '>'
            mn_off = struct.unpack(e3 + 'I', t3[4:8])[0]
            hw_seq, canon_drive = _parse_canon_mn_ifd(t3, e3, mn_off)
    else:
        try:
            with open(file_path, 'rb') as f:
                head = f.read(262144)
        except Exception:
            head = b""

        if len(head) > 4 and head[:2] == b'\xff\xd8':
            idx = 2
            while idx < len(head) - 4:
                if head[idx] != 0xFF:
                    break
                m = head[idx + 1]
                if m in (0xD9, 0xDA):
                    break
                ln = int.from_bytes(head[idx + 2 : idx + 4], 'big')
                if m == 0xE1:
                    body = head[idx + 4 : idx + 2 + ln]
                    if body.startswith(b'Exif\x00\x00'):
                        tiff = body[6:]
                        en = '<' if tiff[:2] == b'II' else ('>' if tiff[:2] == b'MM' else None)
                        if en:
                            ts, subsec, hw_seq, canon_drive = _parse_tiff_meta(tiff, en)
                        break
                idx += 2 + ln
        elif len(head) > 8 and head[:4] in (b'II*\x00', b'MM\x00*'):
            en = '<' if head[:2] == b'II' else '>'
            ts, subsec, hw_seq, canon_drive = _parse_tiff_meta(head, en)

    if ts <= 0.0 and head:
        xm = _XMP_DATE_RE.search(head)
        if xm:
            try:
                y, mo, d, hh, mm, ss = (int(x) for x in xm.groups())
                ts = datetime(y, mo, d, hh, mm, ss).timestamp()
            except Exception:
                pass

    if ts <= 0.0:
        try:
            ts = os.path.getmtime(file_path)
        except OSError:
            ts = 0.0

    meta.timestamp = ts + subsec
    meta.hardware_seq = hw_seq
    meta.canon_drive = canon_drive

    if head:
        bm = _EXPLICIT_BURST_RE.search(head[:131072])
        if bm:
            try:
                meta.burst_uuid = bm.group(1).decode('ascii', errors='ignore').upper()
            except Exception:
                pass

    _BURST_META_CACHE[file_path] = meta
    return meta


_VISUAL_FP_CACHE: dict[str, tuple[np.ndarray, np.ndarray]] = {}


def _compute_visual_fingerprint(file_path: str, thumb_pix: QPixmap | None):
    """提取视觉指纹：(64位 dHash, 四周固定背景采样向量)"""
    if file_path in _VISUAL_FP_CACHE:
        return _VISUAL_FP_CACHE[file_path]

    if thumb_pix is None or thumb_pix.isNull():
        return None

    img = thumb_pix.toImage()

    gray_9x8 = img.scaled(9, 8, Qt.IgnoreAspectRatio, Qt.FastTransformation).convertToFormat(QImage.Format_Grayscale8)
    buf_g = np.frombuffer(gray_9x8.bits(), dtype=np.uint8, count=gray_9x8.bytesPerLine() * 8)
    g_arr = buf_g.reshape(8, gray_9x8.bytesPerLine())[:, :9]
    dhash = (g_arr[:, 1:] > g_arr[:, :-1]).ravel()

    rgb_sm = img.scaled(16, 16, Qt.IgnoreAspectRatio, Qt.FastTransformation).convertToFormat(QImage.Format_RGB888)
    buf_c = np.frombuffer(rgb_sm.bits(), dtype=np.uint8, count=rgb_sm.bytesPerLine() * 16)
    c_arr = buf_c.reshape(16, rgb_sm.bytesPerLine())[:, :48].astype(np.float32) / 255.0

    top_bar = c_arr[:2, :].ravel()
    bot_bar = c_arr[-2:, :].ravel()
    left_bar = c_arr[:, :6].ravel()
    right_bar = c_arr[:, -6:].ravel()
    bg_vector = np.concatenate([top_bar, bot_bar, left_bar, right_bar])

    fp = (dhash, bg_vector)
    _VISUAL_FP_CACHE[file_path] = fp
    return fp


def _is_hardware_burst_pair(meta_a: BurstMetadata, meta_b: BurstMetadata) -> bool:
    """第一优先级硬件连拍锁定判定（无视画面相似度与正常/严格档位）"""
    # 1. 手机原生同属一个 BurstUUID
    if meta_a.burst_uuid and meta_b.burst_uuid and meta_a.burst_uuid == meta_b.burst_uuid:
        return True

    dt = abs(meta_b.timestamp - meta_a.timestamp)

    # 2. 索尼 0xB04A / 佳能 ShotInfo 连拍计数器连续递增 (1 -> 2 -> 3...)
    if meta_a.hardware_seq > 0 and meta_b.hardware_seq == meta_a.hardware_seq + 1 and dt <= 2.5:
        return True

    # 3. 佳能 DIGIC X (R50/R8 等): 确认开了连拍档位且亚秒快门间距 <= 0.45s
    if (meta_a.canon_drive in _CANON_CONT_DRIVES and
            meta_b.canon_drive == meta_a.canon_drive and
            dt <= 0.45):
        return True

    return False


def _are_visual_continuous(meta_a: BurstMetadata, meta_b: BurstMetadata, fp_a, fp_b, level: str) -> bool:
    """第二阶段：针对非硬件连拍照片的时间+视觉连续性判定"""
    dt = abs(meta_b.timestamp - meta_a.timestamp)
    is_strict = (level == "strict")
    max_dt = 4.0 if is_strict else 20.0

    if dt > max_dt:
        return False

    if fp_a is None or fp_b is None:
        return dt <= (1.5 if is_strict else 5.0)

    hash_a, bg_a = fp_a
    hash_b, bg_b = fp_b
    hamming_dist = int(np.count_nonzero(hash_a != hash_b))
    bg_diff = float(np.mean(np.abs(bg_a - bg_b)))

    if is_strict:
        if dt <= 1.5:
            return hamming_dist <= 26 and bg_diff <= 0.18
        return hamming_dist <= 16 and bg_diff <= 0.13
    else:
        # 正常 & 宽松 均采用 20s 同机位阶梯容差
        if dt <= 3.0:
            return hamming_dist <= 36 or bg_diff <= 0.30
        if dt <= 10.0:
            return hamming_dist <= 28 and bg_diff <= 0.24
        return hamming_dist <= 22 and bg_diff <= 0.18


def group_burst_photos(
    photos: list[str],
    thumb_cache: dict,
    hidden_set: set | None = None,
    cull_mode: str = "reject"
) -> tuple[list[str], dict[str, list[str]]]:
    """
    两段式绝对隔离聚类引擎:
    - normal / strict:
        Pass 1: 硬件连拍区间 (如 6-35) 最高优先强制封组，作为绝对隔离墙；
        Pass 2: 前后残余散片 (1-5, 36-40) 各自独立跑视觉判定，绝不与硬件组粘连。
    - loose (宽松模式):
        不按快门松手波次硬隔断，整段按 20s + 四角背景连续性直接聚拢同机位照片。
    """
    if len(photos) < 2:
        return list(photos), {}

    isolated_photos: set[str] = set()
    candidate_photos: list[str] = []

    if hidden_set is not None:
        for p in photos:
            if cull_mode == "pick":
                if p not in hidden_set:
                    isolated_photos.add(p)
                else:
                    candidate_photos.append(p)
            else:
                if p in hidden_set:
                    isolated_photos.add(p)
                else:
                    candidate_photos.append(p)
    else:
        candidate_photos = list(photos)

    burst_groups: dict[str, list[str]] = {}
    member_to_cover: dict[str, str] = {}

    if len(candidate_photos) >= 2:
        level = get_burst_sensitivity()
        timed = [(p, extract_burst_metadata(p)) for p in candidate_photos]
        timed.sort(key=lambda x: (x[1].timestamp, x[0]))

        final_groups: list[list[str]] = []

        if level == "loose":
            # 宽松档：不参考怎么按快门，硬件连拍与 20s 同场景连续拍摄全部自由融合成大组
            cur_grp = [timed[0][0]]
            prev_meta = timed[0][1]
            prev_fp = _compute_visual_fingerprint(timed[0][0], thumb_cache.get(timed[0][0]))

            for p, meta in timed[1:]:
                fp = _compute_visual_fingerprint(p, thumb_cache.get(p))
                if _is_hardware_burst_pair(prev_meta, meta) or _are_visual_continuous(prev_meta, meta, prev_fp, fp, "loose"):
                    cur_grp.append(p)
                else:
                    final_groups.append(cur_grp)
                    cur_grp = [p]
                prev_meta = meta
                prev_fp = fp
            final_groups.append(cur_grp)
        else:
            # 正常 / 严格档：两段式绝对隔离
            # Pass 1: 找出全部硬件连拍连续片段
            n = len(timed)
            hw_runs: list[tuple[int, int]] = []  # (start_idx, end_idx_exclusive)
            i = 0
            while i < n - 1:
                if _is_hardware_burst_pair(timed[i][1], timed[i + 1][1]):
                    j = i + 1
                    while j < n - 1 and _is_hardware_burst_pair(timed[j][1], timed[j + 1][1]):
                        j += 1
                    hw_runs.append((i, j + 1))
                    i = j + 1
                else:
                    i += 1

            # Pass 2: 切出残余散片区间，与硬件封锁区间交替处理（绝不跨界粘连）
            segments: list[tuple[bool, int, int]] = []  # (is_hw_locked, start, end)
            cursor = 0
            for rs, re_idx in hw_runs:
                if cursor < rs:
                    segments.append((False, cursor, rs))
                segments.append((True, rs, re_idx))
                cursor = re_idx
            if cursor < n:
                segments.append((False, cursor, n))

            for is_locked, s_idx, e_idx in segments:
                if is_locked:
                    # 硬件连拍段：强制锁死为 1 组！
                    final_groups.append([timed[k][0] for k in range(s_idx, e_idx)])
                else:
                    # 残余散片段：单独按视觉+时间判断
                    cur_grp = [timed[s_idx][0]]
                    prev_meta = timed[s_idx][1]
                    prev_fp = _compute_visual_fingerprint(timed[s_idx][0], thumb_cache.get(timed[s_idx][0]))
                    for k in range(s_idx + 1, e_idx):
                        p, meta = timed[k]
                        fp = _compute_visual_fingerprint(p, thumb_cache.get(p))
                        if _are_visual_continuous(prev_meta, meta, prev_fp, fp, level):
                            cur_grp.append(p)
                        else:
                            final_groups.append(cur_grp)
                            cur_grp = [p]
                        prev_meta = meta
                        prev_fp = fp
                    final_groups.append(cur_grp)

        for grp in final_groups:
            if len(grp) > 1:
                cover = grp[0]
                burst_groups[cover] = grp
                for m in grp:
                    member_to_cover[m] = cover

    display_covers: list[str] = []
    seen = set()
    for p in photos:
        if p in isolated_photos:
            display_covers.append(p)
            seen.add(p)
        else:
            c = member_to_cover.get(p, p)
            if c not in seen:
                seen.add(c)
                display_covers.append(c)

    return display_covers, burst_groups


class BurstFlyoutOverlay(QWidget):
    sig_open_photo = Signal(str, list)
    sig_selection_changed = Signal()
    sig_closed = Signal()

    def __init__(self, parent, group_photos: list[str], origin_rect: QRectF,
                 thumb_cache: dict, selected_set: set, is_selection_mode: bool = False):
        super().__init__(parent)
        self.group_photos = list(group_photos)
        self.origin_rect = QRectF(origin_rect)
        self.thumb_cache = thumb_cache
        self.selected_set = selected_set
        self.is_selection_mode = is_selection_mode

        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)

        self._bg_snapshot = parent.grab() if parent is not None else QPixmap()

        self._progress = 0.0
        self._closing = False
        self._hover_idx = -1
        self._focused_idx = -1
        self._target_rects: list[QRectF] = []
        self._baked_pixmaps: list[QPixmap] = []
        self._init_angles = [(-7.0 if i % 3 == 1 else (5.5 if i % 3 == 2 else 0.0)) for i in range(len(self.group_photos))]

        self._ease_out = QEasingCurve(QEasingCurve.OutCubic)
        self._ease_in = QEasingCurve(QEasingCurve.InCubic)
        self._anim_t0 = time.perf_counter()
        self._anim_dur = 0.28

        self._anim_timer = QTimer(self)
        self._anim_timer.timeout.connect(self._on_anim_tick)

        self.setGeometry(parent.rect())
        self._recompute_layout()
        self.show()
        self.raise_()
        self.setFocus()
        self._anim_timer.start(16)

    def _recompute_layout(self):
        w, h = max(300, self.width()), max(240, self.height())
        n = len(self.group_photos)
        pad_x, pad_y = 44.0, 52.0
        avail_w = w - pad_x * 2
        avail_h = h - pad_y * 2 - 26.0

        aspect = avail_w / max(1.0, avail_h)
        cols = max(1, min(n, int(math.ceil(math.sqrt(n * aspect)))))
        rows = max(1, int(math.ceil(n / float(cols))))

        gap = 18.0
        cell_w = min(340.0, (avail_w - gap * (cols - 1)) / cols)
        cell_h = min(360.0, (avail_h - gap * (rows - 1)) / rows)
        if cell_h > cell_w * 1.25:
            cell_h = cell_w * 1.25
        elif cell_w > cell_h * 1.35:
            cell_w = cell_h * 1.35

        total_grid_w = cols * cell_w + (cols - 1) * gap
        total_grid_h = rows * cell_h + (rows - 1) * gap
        start_x = (w - total_grid_w) / 2.0
        start_y = (h - total_grid_h - 16.0) / 2.0

        self._target_rects = []
        self._baked_pixmaps = []
        for idx in range(n):
            r = idx // cols
            c = idx % cols
            items_in_row = cols if r < rows - 1 else (n - r * cols)
            row_offset_x = (cols - items_in_row) * (cell_w + gap) / 2.0 if items_in_row < cols else 0.0
            rx = start_x + row_offset_x + c * (cell_w + gap)
            ry = start_y + r * (cell_h + gap)
            cell_r = QRectF(rx, ry, cell_w, cell_h)
            self._target_rects.append(cell_r)

            pix = self.thumb_cache.get(self.group_photos[idx])
            if pix and not pix.isNull():
                max_iw = max(16, int(cell_w - 8))
                max_ih = max(16, int(cell_h - 26))
                self._baked_pixmaps.append(pix.scaled(max_iw, max_ih, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            else:
                self._baked_pixmaps.append(QPixmap())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._recompute_layout()

    def _on_anim_tick(self):
        elapsed = time.perf_counter() - self._anim_t0
        if not self._closing:
            self._progress = min(1.0, elapsed / self._anim_dur)
            if self._progress >= 1.0:
                self._anim_timer.stop()
        else:
            self._progress = max(0.0, 1.0 - (elapsed / 0.22))
            if self._progress <= 0.0:
                self._anim_timer.stop()
                self.sig_closed.emit()
                self.close()
                return
        self.update()

    def fly_back_and_close(self):
        if self._closing:
            return
        self._closing = True
        self._anim_t0 = time.perf_counter()
        self._anim_timer.start(16)

    def _current_card_rect(self, idx: int) -> tuple[QRectF, float]:
        t = self._ease_in.valueForProgress(self._progress) if self._closing else self._ease_out.valueForProgress(self._progress)
        src = self.origin_rect
        dst = self._target_rects[idx]
        x = src.x() + (dst.x() - src.x()) * t
        y = src.y() + (dst.y() - src.y()) * t
        w = src.width() + (dst.width() - src.width()) * t
        h = src.height() + (dst.height() - src.height()) * t
        ang = self._init_angles[idx] * (1.0 - t)
        return QRectF(x, y, w, h), ang

    def paintEvent(self, event):
        painter = QPainter(self)
        is_moving = (0.0 < self._progress < 1.0) or self._closing
        painter.setRenderHint(QPainter.Antialiasing, not is_moving)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, not is_moving)

        if not self._bg_snapshot.isNull():
            painter.drawPixmap(0, 0, self._bg_snapshot)
            bg_alpha = int(218 * min(1.0, self._progress * 1.25))
            painter.fillRect(self.rect(), QColor(9, 9, 12, bg_alpha))
        else:
            painter.fillRect(self.rect(), QColor(9, 9, 12))

        if self._progress > 0.35:
            title_alpha = int(255 * ((self._progress - 0.35) / 0.65))
            painter.setFont(QFont("Segoe UI", 12, QFont.Bold))
            painter.setPen(QColor(56, 189, 248, title_alpha))
            tip_mid = "单击勾选 | 双击进大图验焦" if self.is_selection_mode else "双击进大图验焦"
            painter.drawText(QRectF(0, 12, self.width(), 28), Qt.AlignCenter,
                             f"⚡ 连拍组展开 ({len(self.group_photos)} 张)  —  {tip_mid} | 点空白或按 Esc 飞回")

        for idx in range(len(self.group_photos) - 1, -1, -1):
            p = self.group_photos[idx]
            rect, ang = self._current_card_rect(idx)
            is_hover = (idx == self._hover_idx) and not self._closing
            is_sel = self.is_selection_mode and (p in self.selected_set)
            is_focus = (not self.is_selection_mode) and (idx == self._focused_idx)

            painter.save()
            painter.translate(rect.center())
            if abs(ang) > 0.05:
                painter.rotate(ang)

            baked = self._baked_pixmaps[idx]
            if not baked.isNull():
                scale_cur = min((rect.width() - 8.0) / max(1, baked.width()),
                                (rect.height() - 26.0) / max(1, baked.height()))
                pw = baked.width() * scale_cur
                ph = baked.height() * scale_cur
                photo_r = QRectF(-pw / 2.0, -ph / 2.0 - 10.0, pw, ph)
            else:
                photo_r = QRectF(-rect.width() / 2.0 + 4, -rect.height() / 2.0 + 4, rect.width() - 8, rect.height() - 26)

            painter.fillRect(photo_r.adjusted(3, 5, 3, 5), QColor(0, 0, 0, 135))

            if not baked.isNull():
                painter.drawPixmap(photo_r, baked, QRectF(baked.rect()))
            else:
                painter.fillRect(photo_r, QColor("#18181c"))

            active_hl = is_sel or is_hover or is_focus
            border_col = QColor("#38bdf8") if active_hl else QColor("#3f3f46")
            painter.setPen(QPen(border_col, 2.4 if active_hl else 1.2))
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(photo_r)

            if is_sel:
                chk_r = QRectF(photo_r.left() + 8, photo_r.top() + 8, 22, 22)
                painter.fillRect(chk_r, QColor("#0284c7"))
                painter.setPen(QPen(QColor("#38bdf8"), 1.5))
                painter.drawRect(chk_r)
                painter.setPen(QPen(QColor("#ffffff"), 2.0))
                painter.drawLine(chk_r.left() + 5, chk_r.top() + 11, chk_r.left() + 9, chk_r.top() + 16)
                painter.drawLine(chk_r.left() + 9, chk_r.top() + 16, chk_r.left() + 17, chk_r.top() + 6)

            if self._progress > 0.70:
                lbl_r = QRectF(-rect.width() / 2.0 + 4, photo_r.bottom() + 4, rect.width() - 8, 18)
                painter.setFont(QFont("Segoe UI", 9, QFont.Bold if is_sel else QFont.Normal))
                painter.setPen(QColor("#38bdf8") if active_hl else QColor("#d4d4d8"))
                fn = Path(p).name
                elided = QFontMetrics(painter.font()).elidedText(fn, Qt.ElideMiddle, int(lbl_r.width()))
                painter.drawText(lbl_r, Qt.AlignCenter, f"#{idx + 1}  {elided}")

            painter.restore()

    def _hit_test(self, pos: QPointF) -> int:
        for idx, r in enumerate(self._target_rects):
            if r.contains(pos):
                return idx
        return -1

    def mouseMoveEvent(self, event: QMouseEvent):
        if self._closing:
            return
        idx = self._hit_test(event.position())
        if idx != self._hover_idx:
            self._hover_idx = idx
            self.setCursor(Qt.PointingHandCursor if idx >= 0 else Qt.ArrowCursor)
            self.update()

    def mousePressEvent(self, event: QMouseEvent):
        if self._closing:
            return
        idx = self._hit_test(event.position())
        if idx < 0:
            self.fly_back_and_close()
            event.accept()
            return

        if event.button() == Qt.LeftButton:
            if self.is_selection_mode:
                p = self.group_photos[idx]
                if p in self.selected_set:
                    self.selected_set.remove(p)
                else:
                    self.selected_set.add(p)
                self.sig_selection_changed.emit()
            else:
                self._focused_idx = idx
            self.update()
            event.accept()

    def mouseDoubleClickEvent(self, event: QMouseEvent):
        if self._closing:
            return
        idx = self._hit_test(event.position())
        if idx >= 0 and event.button() == Qt.LeftButton:
            self.sig_open_photo.emit(self.group_photos[idx], self.group_photos)
            event.accept()

    def keyPressEvent(self, event: QKeyEvent):
        if event.key() == Qt.Key_Escape:
            self.fly_back_and_close()
            event.accept()
            return
        super().keyPressEvent(event)