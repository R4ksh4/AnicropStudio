from sony_af import extract_sony_af_points, _sony_af_core, _sony_af_from_jpeg_bytes
from map_view import MapGalleryWidget, load_cached_locations
from photo_classifier import ClassifyWorker, load_class_cache
from face_cluster import (
    FaceClusterWorker, MIN_CHARACTER_PHOTO_COUNT, get_photo_group_key,
    load_face_cache, save_face_cache,
)
from character_ui import (
    CharacterGridWidget, CharacterMultiPickerDialog, CharacterPickerDialog,
    delete_characters, merge_characters, reassign_photos_to_character
)

from nikon_af import _nikon_af_core
from panasonic_af import _panasonic_af_core, _panasonic_lens_from_tiff
from raw_fusion import (
    is_rawpy_available, is_low_res_raw_preview, 
    get_raw_decode_mode, set_raw_decode_mode, AsyncRawFusionWorker,
    is_raw_decode_enabled, set_raw_decode_enabled, get_raw_decode_scope,
    has_shown_raw_warning, set_shown_raw_warning, RAW_COLOR_WARNING_MSG,
    fuse_raw_with_sooc_color
)
import os
import sys
import math
import struct
import hashlib
import json
import re
from collections import OrderedDict
import threading
import time
import shutil
from datetime import datetime
from pathlib import Path
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, 
    QFileDialog, QListView, QAbstractItemView, QAbstractScrollArea, QStyledItemDelegate, 
    QStyle, QStyleOptionViewItem, QFrame, QStackedWidget, QProgressBar, QSlider, 
    QLineEdit, QMenu, QCheckBox, QMessageBox, QDialog, QApplication, QComboBox,
    QGridLayout, QScrollArea, QColorDialog, QInputDialog
)
from PySide6.QtCore import (
    Qt, QSize, QRect, QRectF, QSizeF, QPoint, QPointF, QThreadPool, QRunnable, 
    QAbstractListModel, QItemSelectionModel, QModelIndex, Signal, Slot, QObject, QThread, QSettings, QEvent, QTimer,
    QVariantAnimation, QEasingCurve, QAbstractAnimation
)
from focus_inspector import FocusInspector
from rating_writer import write_photo_rating, _minimal_packet
from burst_grouper import (
    BurstFlyoutOverlay, BurstGroupWorker, group_burst_photos, need_burst_async
)
from timeline_view import TimelineCoverFlowWidget
from cache_layout import get_meta_dir, get_thumbs_dir, migrate_legacy_cache
from sony_af import extract_sony_af_points, _sony_af_core, _sony_af_from_jpeg_bytes
from PySide6.QtGui import (
    QPainter, QColor, QFont, QPen, QBrush, QPixmap, 
    QImage, QImageReader, QFontMetrics, QKeyEvent, QMouseEvent, 
    QWheelEvent, QCursor, QTransform, QAction, QPainterPath
)

VALID_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}

# ══════════════════════════════════════════════════════════════
# 【快捷键中央注册表】动作 -> (默认键, 功能描述, 固定备用键)
# 用户可在 设置 -> 快捷键 中改绑 A~Z 字母键；QSettings 持久化，即时生效
# ══════════════════════════════════════════════════════════════
DEFAULT_SHORTCUTS = {
    "prev":           ("A", "单图 - 上一张照片", ""),
    "next":           ("D", "单图 - 下一张照片", ""),
    "cmp_l_prev":     ("U", "对比 - 左图上一张", ""),
    "cmp_l_next":     ("I", "对比 - 左图下一张", ""),
    "cmp_r_prev":     ("O", "对比 - 右图上一张", ""),
    "cmp_r_next":     ("P", "对比 - 右图下一张", ""),
    "mark":           ("H", "标记 / 取消标记 (选片/废片)", "X / Delete"),
    "eye_zoom":       ("R", "眼部特写 开/关", ""),
    "lock_viewport":  ("V", "放大切图锁定 开/关", ""),
    "af":             ("F", "对焦点显示 开/关", ""),
    "compare":        ("C", "对比模式 开/关", ""),
    "grid":           ("Q", "构图辅助线 循环切换", "Shift+Q 翻转螺旋象限"),
    "precrop":        ("W", "预裁剪遮罩 循环切换", ""),
    "trash":          ("G", "暗房 - 丢入废片篓", "Backspace"),
}


# 系统保留快捷键（与体系深度绑定，仅展示不可修改）
FIXED_SHORTCUTS = [
    ("Esc", "退出沉浸全屏 / 返回画廊"),
    ("Space", "沉浸全屏 开/关"),
    ("长按右键", "战术开镜放大（滚轮调倍率，松手自动还原）"),
    ("Shift + Q", "螺旋构图模式下翻转螺旋象限"),
    ("↑ ↓ ← →", "画面上下左右平移漫游"),
    ("0 ~ 5", "打星：0=清除，1~5=星级（与 DPP / Lightroom 互通）"),
    ("Ctrl + 滚轮", "以光标为锚点顺滑缩放"),
    ("滚轮 / 左键拖拽", "平移画面漫游"),
]

RAW_IMAGE_EXTS = {".cr3", ".cr2", ".arw", ".nef", ".dng", ".orf", ".rw2"}

def is_raw_file(file_path: str) -> bool:
    return Path(file_path).suffix.lower() in RAW_IMAGE_EXTS

def _extract_cr2_embedded_jpeg(data: bytes) -> bytes:
    """
    佳能 CR2 (Canon RAW v2) 全尺寸满血原图定点提取引擎
    佳能 5D3 / 5D4 / 6D 核心机理:
      IFD0 (固定偏移 16) 下的 Tag 0x0111 (StripOffsets) 和 Tag 0x0117 (StripByteCounts)
      存储的正是 5760x3840 的全尺寸满血大图 (PreviewImage，体积通常 1MB~3.5MB)！
    """
    if len(data) < 64 or data[:4] != b'II*\x00' or data[8:12] != b'CR\x02\x00':
        return b""

    endian = '<'
    try:
        ifd0_off = struct.unpack(endian + 'I', data[4:8])[0]
        if ifd0_off <= 0 or ifd0_off + 2 > len(data):
            return b""

        num_entries = struct.unpack(endian + 'H', data[ifd0_off : ifd0_off + 2])[0]
        if num_entries <= 0 or ifd0_off + 2 + num_entries * 12 > len(data):
            return b""

        t_off, t_len = 0, 0
        for i in range(min(num_entries, 60)):
            ep = ifd0_off + 2 + i * 12
            tag = struct.unpack(endian + 'H', data[ep : ep + 2])[0]
            val = struct.unpack(endian + 'I', data[ep + 8 : ep + 12])[0]
            if tag == 0x0111:      # StripOffsets (5760x3840 满血大图起始偏移)
                t_off = val
            elif tag == 0x0117:    # StripByteCounts (大图字节长度)
                t_len = val

        if t_off > 0 and t_len > 1024 and t_off + t_len <= len(data):
            cand = data[t_off : t_off + t_len]
            if cand.startswith(b'\xff\xd8'):
                return cand
    except Exception:
        pass

    return b""


def _extract_sony_embedded_jpeg(data: bytes) -> bytes:
    """
    索尼 (Sony ARW) 原厂定点预览提取引擎:
    深度解析 TIFF IFD0 -> SubIFDs (Tag 0x014A) -> Tag 0x0201 (JPEGInterchangeFormat)
    与 Tag 0x0202 (JPEGInterchangeFormatLength)，定点精准拿图，
    彻底解决 A6500 / A6000 / A7 等机型因内部自带缩略图导致字节盲搜被提前腰斩的顽疾。
    """
    if len(data) < 64 or data[:4] not in (b'II*\x00', b'MM\x00*'):
        return b""

    endian = '<' if data[:2] == b'II' else '>'
    try:
        ifd0_off = struct.unpack(endian + 'I', data[4:8])[0]
        if ifd0_off <= 0 or ifd0_off + 2 > len(data):
            return b""

        candidates = []
        visited = set()
        queue = [ifd0_off]

        while queue and len(visited) < 16:
            cur_ifd = queue.pop(0)
            if cur_ifd in visited or cur_ifd <= 0 or cur_ifd + 2 > len(data):
                continue
            visited.add(cur_ifd)

            num_entries = struct.unpack(endian + 'H', data[cur_ifd : cur_ifd + 2])[0]
            if num_entries <= 0 or num_entries > 350 or cur_ifd + 2 + num_entries * 12 > len(data):
                continue

            t_off, t_len = 0, 0

            for i in range(num_entries):
                ep = cur_ifd + 2 + i * 12
                tag = struct.unpack(endian + 'H', data[ep : ep + 2])[0]
                count = struct.unpack(endian + 'I', data[ep + 4 : ep + 8])[0]
                val_bytes = data[ep + 8 : ep + 12]

                if tag == 0x0201:      # JPEGInterchangeFormat (JPEG 绝对起始偏移)
                    t_off = struct.unpack(endian + 'I', val_bytes)[0]
                elif tag == 0x0202:    # JPEGInterchangeFormatLength (JPEG 绝对字节长度)
                    t_len = struct.unpack(endian + 'I', val_bytes)[0]
                elif tag == 0x014A:    # SubIFDs (索尼子表跳转指针)
                    if count == 1:
                        sub_ptr = struct.unpack(endian + 'I', val_bytes)[0]
                        if sub_ptr not in visited:
                            queue.append(sub_ptr)
                    elif count > 1:
                        sub_list_off = struct.unpack(endian + 'I', val_bytes)[0]
                        if sub_list_off + count * 4 <= len(data):
                            for k in range(min(count, 8)):
                                s_ptr = struct.unpack(endian + 'I', data[sub_list_off + k * 4 : sub_list_off + (k + 1) * 4])[0]
                                if s_ptr not in visited:
                                    queue.append(s_ptr)

            if t_off > 0 and t_len > 2048 and t_off + t_len <= len(data):
                cand = data[t_off : t_off + t_len]
                if cand.startswith(b'\xff\xd8'):
                    candidates.append((t_len, cand))

            # 遍历 TIFF 链表下一个 IFD (如 IFD1 缩略图)
            nxt_pos = cur_ifd + 2 + num_entries * 12
            if nxt_pos + 4 <= len(data):
                nxt_ifd = struct.unpack(endian + 'I', data[nxt_pos : nxt_pos + 4])[0]
                if nxt_ifd > 0 and nxt_ifd not in visited:
                    queue.append(nxt_ifd)

        if candidates:
            # 挑体积最大的预览（自动排除 160x120 的微型缩略图，锁定 SubIFD 里的完整预览大图）
            candidates.sort(key=lambda x: x[0], reverse=True)
            return candidates[0][1]

    except Exception:
        pass

    return b""


def _extract_rw2_embedded_jpeg(data: bytes) -> bytes:
    """松下 RW2 (IIU\\x00) 定点解剖 IFD0 Tag 0x002E (JpgFromRaw)"""
    if len(data) < 32 or data[:4] != b'IIU\x00':
        return b""
    try:
        ifd0_off = struct.unpack('<I', data[4:8])[0]
        if ifd0_off <= 0 or ifd0_off + 2 > len(data):
            return b""
        num = struct.unpack('<H', data[ifd0_off : ifd0_off + 2])[0]
        if num <= 0 or ifd0_off + 2 + num * 12 > len(data):
            return b""
        for i in range(min(num, 200)):
            ep = ifd0_off + 2 + i * 12
            tag, ftype, count = struct.unpack('<HHI', data[ep : ep + 8])
            if tag == 0x002E and count > 2048:
                vo = struct.unpack('<I', data[ep + 8 : ep + 12])[0]
                if vo + count <= len(data):
                    cand = data[vo : vo + count]
                    if cand.startswith(b'\xff\xd8'):
                        return cand
    except Exception:
        pass
    return b""


def _scan_embedded_jpeg(data: bytes) -> bytes:
    """【不解析 RAW】直接在二进制流中提取内嵌 JPEG。佳能 CR2 / 索尼 ARW / 松下 RW2 走硬件级定点解剖，其他走最长段扫描。"""
    # 0. 优先定点解剖松下 RW2 (IIU\x00 -> IFD0 0x002E)
    rw2_preview = _extract_rw2_embedded_jpeg(data)
    if rw2_preview:
        return rw2_preview

    # 1. 优先定点解剖佳能单反 CR2 (IFD0 0x0111 / 0x0117)
    cr2_preview = _extract_cr2_embedded_jpeg(data)
    if cr2_preview:
        return cr2_preview

    # 2. 优先定点解剖索尼微单 ARW (SubIFDs 0x014A -> 0x0201 / 0x0202)
    sony_preview = _extract_sony_embedded_jpeg(data)
    if sony_preview:
        return sony_preview

    # 3. 其他杂牌通用兜底扫描 (增加 APP 长度跳跃，防止被 EXIF 缩略图提早腰斩)
    best = b""
    pos = 0
    n = len(data)
    while pos < n - 4:
        soi = data.find(b'\xff\xd8\xff', pos)
        if soi < 0:
            break
        
        # 如果带有 APP1/APP2 头，跳过内部自带的小缩略图区域再去搜 EOI
        search_start = soi + 3
        if soi + 6 < n and data[soi + 2] in (0xE0, 0xE1, 0xE2):
            app_len = int.from_bytes(data[soi + 4 : soi + 6], 'big')
            if app_len > 10:
                search_start = max(search_start, soi + 4 + app_len)

        eoi = data.find(b'\xff\xd9', search_start)
        if eoi < 0:
            # 容错：如果跳跃后没找到，回退普通查找
            eoi = data.find(b'\xff\xd9', soi + 3)
            if eoi < 0:
                break

        seg = data[soi : eoi + 2]
        if len(seg) > len(best):
            best = seg
        pos = eoi + 2

    return best

def _default_exif_res() -> dict:
    return {"camera": "未知机身", "lens": "未知镜头", "focal": "--", "aperture": "--",
            "shutter": "--", "iso": "--", "ev": "--", "date": "--",
            "size": "--", "dimensions": "--"}

# ---------- RAW 单趟读取缓存 ----------
# 同一 RAW 文件只从盘上读一趟：内嵌预览 / 方向 / EXIF / AF 框 / XMP 星级 全部从这一趟派生，
# LRU 缓存（6 份，只存派生结果，原始大缓冲用完即弃）；mtime 变化自动失效（打星写回后安全）。
# 此前看一张 RAW 要整读文件 4~5 趟（96+16+96+16MB），系统盘缓存命中后纯属空烧 CPU。
_RAW_BUNDLE_CACHE = OrderedDict()
_RAW_BUNDLE_MAX = 6

def _orientation_from_candidates(cands) -> int:
    """沿 TIFF 候选的 IFD0→IFD1 链找 0x0112 方向；读不到返回 1"""
    for tiff, endian in cands:
        try:
            ifd = struct.unpack(endian + 'I', tiff[4:8])[0]
            visited = 0
            while 0 < ifd and ifd + 2 <= len(tiff) and visited < 8:
                visited += 1
                num = struct.unpack(endian + 'H', tiff[ifd : ifd + 2])[0]
                if num <= 0 or num > 200 or ifd + 2 + num * 12 + 4 > len(tiff):
                    break
                for k in range(num):
                    ep = ifd + 2 + k * 12
                    if struct.unpack(endian + 'H', tiff[ep : ep + 2])[0] == 0x0112:
                        val = struct.unpack(endian + 'H', tiff[ep + 8 : ep + 10])[0]
                        if val in (1, 2, 3, 4, 6, 8):
                            return val
                ifd = struct.unpack(endian + 'I', tiff[ifd + 2 + num * 12 : ifd + 2 + num * 12 + 4])[0]
        except Exception:
            continue
    return 1

# ---- CR3 盒结构走读（轻量路径专用）：只按 ISOBMFF 盒头跳转，不整读文件 ----
# 结构依据 lclevy/canon_cr3：顶层 ftyp/moov/uuid(XMP)/uuid(PRVW 预览)/mdat；
# XMP 在 uuid=be7acfcb…，预览在 uuid=eaf42b5e… 内的 PRVW 盒（+20 jpeg_size，+24 jpeg 数据），
# moov 内 uuid=85c0b687… 装 CMT1..4（CMT1=TIFF IFD0，含 0x0112 方向）。
_CR3_UUID_XMP = bytes.fromhex('be7acfcb97a942e89c71999491e3afac')
_CR3_UUID_PREVIEW = bytes.fromhex('eaf42b5e1c984b88b9fbb7dc406e4d16')
_CR3_UUID_CANON = bytes.fromhex('85c0b687820f11e08111f4ce462b6a48')

def _cr3_read_boxes(f, start, end, fsize):
    """生成 (type, payload_off, payload_size, box_end)；只读 8/16 字节盒头"""
    pos = start
    while pos + 8 <= min(end, fsize):
        f.seek(pos)
        hdr = f.read(8)
        if len(hdr) < 8:
            break
        size, btype = struct.unpack('>I4s', hdr)
        hlen = 8
        if size == 1:
            ext = f.read(8)
            if len(ext) < 8:
                break
            size = struct.unpack('>Q', ext)[0]
            hlen = 16
        elif size == 0:
            size = fsize - pos
        if size < hlen or pos + size > fsize + 16:
            break
        yield btype, pos + hlen, size - hlen, pos + size
        pos += size

def _cr3_light(file_path: str) -> dict:
    """CR3 轻量解剖：盒走读取出 PRVW 预览 JPEG + XMP 星级 + CMT1 方向。
    全程只读 moov/uuid 小区间（通常 <2MB），不碰 mdat。失败返回空 dict 由调用方回退整读。"""
    out = {"embedded": b"", "rating": 0, "orientation": 0}
    try:
        fsize = os.path.getsize(file_path)
        with open(file_path, 'rb') as f:
            for btype, off, blen, bend in _cr3_read_boxes(f, 0, fsize, fsize):
                if btype == b'moov' and not out["orientation"]:
                    # moov 内的佳能私有 uuid 装 CMT1..4（前面隔着 CNCV/CCTP/CTBO/free 若干盒，
                    # 探头定位不可靠）——直接按盒头枚举子盒找 CMT1（=TIFF IFD0，含 0x0112 方向）
                    for t2, o2, l2, e2 in _cr3_read_boxes(f, off, off + blen, fsize):
                        if t2 != b'uuid':
                            continue
                        cmt1 = b""
                        for t3, o3, l3, e3 in _cr3_read_boxes(f, o2 + 16, o2 + l2, fsize):
                            if t3 == b'CMT1':
                                f.seek(o3)
                                cmt1 = f.read(min(l3, 4 * 1024 * 1024))
                                break
                        if cmt1:
                            endian = '<' if cmt1[:2] == b'II' else ('>' if cmt1[:2] == b'MM' else None)
                            if endian:
                                out["orientation"] = _orientation_from_candidates([(cmt1, endian)])
                            break
                elif btype == b'uuid':
                    # 不依赖精确 16 字节 usertype（新机型可能变体）：
                    # 探头 4KB 按内容特征归类——含 'PRVW' 是预览盒，含 '<x:xmpmeta' 是 XMP 盒
                    f.seek(off)
                    probe = f.read(min(blen, 4096))
                    is_prvw = b'PRVW' in probe
                    is_xmp = (not is_prvw) and b'<x:xmpmeta' in probe
                    if is_prvw and not out["embedded"]:
                        # usertype(16B) 之后通常还有 8 字节前缀（00000000 00000001）才是 PRVW 盒；
                        # 不假定前缀长度，直接在探头内定位 'PRVW' 特征再回退 4 字节取盒头
                        k = probe.find(b'PRVW')
                        if k >= 4:
                            box_start = off + k - 4
                            bsize = struct.unpack('>I', probe[k - 4 : k])[0]
                            head = probe[k + 4 : k + 20]  # payload 内: +0 unknown, +12 jpeg_size, +16 jpeg 数据
                            if len(head) < 16:
                                f.seek(box_start + 8)
                                head = f.read(16)
                            if len(head) == 16:
                                jsize = struct.unpack('>I', head[12:16])[0]
                                if 1024 < jsize <= min(bsize - 24, 32 * 1024 * 1024):
                                    f.seek(box_start + 24)
                                    jpg = f.read(jsize)
                                    if jpg[:2] == b'\xff\xd8':
                                        out["embedded"] = jpg
                    elif is_xmp and not out["rating"]:
                        xmp = probe
                        if blen > 4096:
                            f.seek(off)
                            xmp = f.read(min(blen, 262144))
                        m = re.search(rb'xmp:Rating\s*=\s*"\s*(-?\d)\s*"', xmp) or \
                            re.search(rb'<xmp:Rating>\s*(-?\d)\s*</xmp:Rating>', xmp)
                        if m:
                            out["rating"] = max(0, min(5, int(m.group(1))))
                elif btype == b'mdat':
                    break  # mdat 是 RAW 主数据，轻量路径永不进
                if out["embedded"] and out["orientation"]:
                    break
    except Exception:
        return {}
    return out

def _cr3_cmt_blocks(file_path: str) -> list:
    """CR3 盒走读提取 CMT1..4 权威 EXIF 块（[(payload, endian), ...]）。
    CMT1=IFD0(机身/方向) CMT2=ExifIFD(快门/光圈/ISO/焦距/EV) CMT3=MakerNote。
    全文 TIFF 签名扫描会撞上假块/错基准块（R50 快门锁死 1/842s 的元凶），CR3 一律走这里。"""
    blocks = []
    try:
        fsize = os.path.getsize(file_path)
        with open(file_path, 'rb') as f:
            for btype, off, blen, bend in _cr3_read_boxes(f, 0, fsize, fsize):
                if btype == b'mdat':
                    break
                if btype != b'moov':
                    continue
                for t2, o2, l2, e2 in _cr3_read_boxes(f, off, off + blen, fsize):
                    if t2 != b'uuid':
                        continue
                    cmts = {}
                    for t3, o3, l3, e3 in _cr3_read_boxes(f, o2 + 16, o2 + l2, fsize):
                        if t3.startswith(b'CMT') and l3 > 16:
                            f.seek(o3)
                            payload = f.read(min(l3, 8 * 1024 * 1024))
                            endian = '<' if payload[:2] == b'II' else ('>' if payload[:2] == b'MM' else None)
                            if endian:
                                cmts[t3.decode(errors='ignore')] = (payload, endian)
                    for name in ('CMT1', 'CMT2', 'CMT3', 'CMT4'):
                        if name in cmts:
                            blocks.append(cmts[name])
                    if blocks:
                        return blocks
    except Exception:
        pass
    return blocks

def _raw_bundle(file_path: str, light: bool = False) -> dict:
    """RAW 单趟读取 + 派生（预览/方向/EXIF/AF/星级），LRU 缓存。
    light=True 只派生预览/方向/星级（供缩略图批量遍历），跳过 TIFF 候选枚举/EXIF/AF 等 CPU 密集派生；
    后续完整调用会在同一缓存条目上补齐。"""
    try:
        mt = os.path.getmtime(file_path)
    except Exception:
        return {}
    ent = _RAW_BUNDLE_CACHE.get(file_path)
    if ent is not None and ent.get("mtime") == mt:
        _RAW_BUNDLE_CACHE.move_to_end(file_path)
        if light or not ent.get("light"):
            return ent
        # 命中的是轻量条目但需要完整数据：落到下面重算补齐
    bundle = {"mtime": mt, "embedded": b"", "orientation": 1, "exif": None, "af": [], "rating": 0, "light": light}
    try:
        if light and file_path.lower().endswith('.cr3'):
            # CR3 轻量快车道：盒走读只取 PRVW 预览/XMP 星级/CMT1 方向（通常 <2MB），不整读文件
            lite = _cr3_light(file_path)
            if lite.get("embedded"):
                bundle["embedded"] = lite["embedded"]
                bundle["rating"] = lite.get("rating", 0)
                o = lite.get("orientation", 0) or _jpeg_exif_orientation(lite["embedded"])
                bundle["orientation"] = o or 1
                _RAW_BUNDLE_CACHE[file_path] = bundle
                _RAW_BUNDLE_CACHE.move_to_end(file_path)
                while len(_RAW_BUNDLE_CACHE) > _RAW_BUNDLE_MAX:
                    _RAW_BUNDLE_CACHE.popitem(last=False)
                return bundle
        with open(file_path, 'rb') as f:
            data = f.read(96 * 1024 * 1024)

        embedded = _scan_embedded_jpeg(data)
        bundle["embedded"] = embedded

        idx = data.find(b'<x:xmpmeta')
        if idx < 0 and file_path.lower().endswith('.rw2'):
            # RW2 打星将 XMP 追加在文件末尾，顺带扫尾部 64KB
            tail_start = max(0, len(data) - 65536)
            idx = data.find(b'<x:xmpmeta', tail_start)
        if idx >= 0:
            m = re.search(rb'xmp:Rating\s*=\s*"\s*(-?\d)\s*"', data[idx: idx + 65536]) or \
                re.search(rb'<xmp:Rating>\s*(-?\d)\s*</xmp:Rating>', data[idx: idx + 65536])
            if m:
                bundle["rating"] = max(0, min(5, int(m.group(1))))

        # 1. 优先检查同名 .xmp 伴侣文件 (Lightroom / Bridge / 达芬奇互通)
        if bundle["rating"] == 0:
            p_raw = Path(file_path)
            for sidecar in (p_raw.with_suffix('.xmp'), p_raw.with_suffix('.XMP'), p_raw.parent / (p_raw.name + '.xmp')):
                if sidecar.exists():
                    try:
                        s_txt = sidecar.read_bytes()
                        m = re.search(rb'xmp:Rating\s*=\s*"\s*(-?\d)\s*"', s_txt) or \
                            re.search(rb'<xmp:Rating>\s*(-?\d)\s*</xmp:Rating>', s_txt)
                        if m:
                            bundle["rating"] = max(0, min(5, int(m.group(1))))
                            break
                    except Exception:
                        pass

        # 2. 索尼微单硬件级绝杀：解剖 Sony MakerNote Tag 0x2002 (机身回放打星)
        if bundle["rating"] == 0 and file_path.lower().endswith('.arw'):
            pos = 0
            while True:
                idx_sony = data.find(b'SONY DSC', pos, min(len(data), 4 * 1024 * 1024))
                if idx_sony == -1:
                    break
                if idx_sony + 14 <= len(data):
                    cnt = struct.unpack_from('<H', data, idx_sony + 12)[0]
                    if 0 < cnt <= 512:
                        for i in range(cnt):
                            ep = idx_sony + 14 + i * 12
                            if ep + 12 > len(data):
                                break
                            tag = struct.unpack_from('<H', data, ep)[0]
                            if tag == 0x2002:
                                r_val = struct.unpack_from('<I', data, ep + 8)[0]
                                if 1 <= r_val <= 5:
                                    bundle["rating"] = r_val
                                    break
                        if bundle["rating"] > 0:
                            break
                pos = idx_sony + 8

        cands = list(_iter_raw_tiff_candidates(data))
        is_tiff_raw = file_path.lower().endswith(('.arw', '.cr2', '.nef', '.dng', '.rw2'))
        if is_tiff_raw:
            # 原生 TIFF 架构 (ARW/CR2/NEF/DNG): 容器 IFD0 记录真实物理陀螺仪方向
            c_orient = _orientation_from_candidates(cands)
            bundle["orientation"] = c_orient if c_orient in (1, 2, 3, 4, 6, 8) else 1
        else:
            orient = _jpeg_exif_orientation(embedded) if embedded else 0
            bundle["orientation"] = orient if orient else _orientation_from_candidates(cands)

        if light:
            _RAW_BUNDLE_CACHE[file_path] = bundle
            _RAW_BUNDLE_CACHE.move_to_end(file_path)
            while len(_RAW_BUNDLE_CACHE) > _RAW_BUNDLE_MAX:
                _RAW_BUNDLE_CACHE.popitem(last=False)
            return bundle

        res = _default_exif_res()
        # CR3 优先走 CMT 权威块（顺序固定、偏移基准正确）；扫不到/字段缺再回落签名扫描补齐
        if file_path.lower().endswith('.cr3'):
            for payload, endian in _cr3_cmt_blocks(file_path):
                _fill_exif_from_tiff(res, payload, endian)
        if embedded and file_path.lower().endswith('.rw2'):
            etiff_ex = _exif_tiff_block(embedded)
            if etiff_ex is not None:
                _fill_exif_from_tiff(res, etiff_ex, '<' if etiff_ex[:2] == b'II' else '>')
                if res["lens"] == "未知镜头":
                    plens = _panasonic_lens_from_tiff(etiff_ex)
                    if plens:
                        res["lens"] = plens

        if res["camera"] == "未知机身" or res["aperture"] == "--" or res["lens"] == "未知镜头":
            for tiff, endian in cands:
                _fill_exif_from_tiff(res, tiff, endian)
                if res["camera"] != "未知机身" and res["aperture"] != "--" and res["lens"] != "未知镜头":
                    break
        bundle["exif"] = res

        o = bundle["orientation"]
        # 【多品牌】对焦点提取：双通道兜底管线
        # 路径 1: 优先从内嵌预览 JPEG 尝试提取 (部分机型内嵌带 MakerNote)
        boxes = []
        if embedded:
            etiff = _exif_tiff_block(embedded)
            if etiff is not None:
                vendor = _makernote_vendor(etiff)
                if vendor == b'SONY':
                    boxes = _sony_af_core(etiff, '<' if etiff[:2] == b'II' else '>', o)
                elif vendor == b'NIKON':
                    boxes = _nikon_af_core(etiff, '<' if etiff[:2] == b'II' else '>', o)
                elif vendor == b'PANASONIC':
                    boxes = _panasonic_af_core(etiff, '<' if etiff[:2] == b'II' else '>', o)
                else:
                    boxes = _canon_af_core(etiff, '<' if etiff[:2] == b'II' else '>', o)

        # 路径 2: 内嵌预览无 MakerNote 时，直接解剖 RAW 容器自身 (索尼 ARW / 尼康 NEF / 佳能 CR3)
        if not boxes:
            for tiff, endian in cands:
                # 尝试索尼 ARW 容器本身
                boxes = _sony_af_core(tiff, endian, o)
                if boxes:
                    break
                # 尝试尼康 NEF 容器本身 (Tag 0x00B7 AFInfo2)
                boxes = _nikon_af_core(tiff, endian, o)
                if boxes:
                    break
                # 尝试佳能原生/独立块
                boxes = _canon_af_core(tiff, endian, o)
                if boxes:
                    break

        bundle["af"] = boxes or []
    except Exception:
        pass
    _RAW_BUNDLE_CACHE[file_path] = bundle
    _RAW_BUNDLE_CACHE.move_to_end(file_path)
    while len(_RAW_BUNDLE_CACHE) > _RAW_BUNDLE_MAX:
        _RAW_BUNDLE_CACHE.popitem(last=False)
    return bundle

def extract_raw_embedded_jpeg(file_path: str, max_scan: int = 96 * 1024 * 1024, light: bool = False) -> bytes:
    """【不解析 RAW】取机内全尺寸预览 JPEG（走单趟缓存；max_scan 仅为调用兼容保留）"""
    try:
        return _raw_bundle(file_path, light=light).get("embedded", b"")
    except Exception:
        return b""

def _jpeg_exif_orientation(data: bytes) -> int:
    """从一段 JPEG 字节流的 APP1/EXIF IFD0 里读 0x0112 方向；读不到返回 0"""
    try:
        if len(data) < 4 or data[:2] != b'\xFF\xD8':
            return 0
        idx = 2
        while idx < len(data) - 4:
            if data[idx] != 0xFF: break
            marker = data[idx + 1]
            if marker in (0xD9, 0xDA): break
            length = int.from_bytes(data[idx + 2:idx + 4], 'big')
            if marker == 0xE1:
                body = data[idx + 4 : idx + 2 + length]
                if body.startswith(b'Exif\x00\x00'):
                    tiff = body[6:]
                    endian = '<' if tiff[:2] == b'II' else ('>' if tiff[:2] == b'MM' else None)
                    if not endian: return 0
                    ifd = struct.unpack(endian + 'I', tiff[4:8])[0]
                    num = struct.unpack(endian + 'H', tiff[ifd : ifd + 2])[0]
                    if num <= 0 or num > 200 or ifd + 2 + num * 12 > len(tiff): return 0
                    for k in range(num):
                        ep = ifd + 2 + k * 12
                        if struct.unpack(endian + 'H', tiff[ep : ep + 2])[0] == 0x0112:
                            val = struct.unpack(endian + 'H', tiff[ep + 8 : ep + 10])[0]
                            if val in (1, 2, 3, 4, 6, 8): return val
                    return 0
            idx += 2 + length
    except Exception:
        pass
    return 0

def raw_embedded_orientation(file_path: str, embedded: bytes = None, light: bool = False) -> int:
    """RAW 方向唯一来源：ARW / CR2 等原生 TIFF 架构生肉强制以容器 IFD0 为准；CR3 优先内嵌预览自身 EXIF"""
    try:
        is_tiff_raw = file_path.lower().endswith(('.arw', '.cr2', '.nef', '.dng'))
        if embedded and not is_tiff_raw:
            val = _jpeg_exif_orientation(embedded)
            if val:
                return val
        return int(_raw_bundle(file_path, light=light).get("orientation", 1)) or 1
    except Exception:
        return 1

_DIR_COMPANION_LOCK = threading.Lock()
_DIR_COMPANION_CACHE: OrderedDict = OrderedDict()
_DIR_COMPANION_MAX = 16


def _normalize_pair_stem(stem: str) -> str:
    lower = stem.lower()
    for pfx in ("img_", "_mg_", "dsc0", "_dsc"):
        if lower.startswith(pfx):
            return lower[len(pfx):]
    return lower


def _invalidate_dir_companion_cache(folder: Path):
    norm_dir = os.path.normcase(os.path.abspath(str(folder)))
    with _DIR_COMPANION_LOCK:
        _DIR_COMPANION_CACHE.pop(norm_dir, None)


def _get_dir_companion_index(parent_dir: Path) -> dict:
    norm_dir = os.path.normcase(os.path.abspath(str(parent_dir)))
    try:
        dir_mtime = os.path.getmtime(parent_dir)
    except OSError:
        return {"jpg_stem": {}, "jpg_norm": {}, "raw_stem": {}, "raw_norm": {}}

    with _DIR_COMPANION_LOCK:
        cached = _DIR_COMPANION_CACHE.get(norm_dir)
        if cached is not None and cached["mtime"] == dir_mtime:
            _DIR_COMPANION_CACHE.move_to_end(norm_dir)
            return cached

    jpg_stem = {}
    jpg_norm = {}
    raw_stem = {}
    raw_norm = {}
    try:
        with os.scandir(parent_dir) as it:
            for entry in it:
                try:
                    if not entry.is_file():
                        continue
                except OSError:
                    continue
                name = entry.name
                stem, ext = os.path.splitext(name)
                ext_low = ext.lower()
                if ext_low not in (".jpg", ".jpeg") and ext_low not in RAW_IMAGE_EXTS:
                    continue
                p_obj = Path(entry.path)
                s_low = stem.lower()
                s_norm = _normalize_pair_stem(stem)
                if ext_low in (".jpg", ".jpeg"):
                    jpg_stem.setdefault(s_low, p_obj)
                    jpg_norm.setdefault(s_norm, p_obj)
                else:
                    raw_stem.setdefault(s_low, []).append(p_obj)
                    raw_norm.setdefault(s_norm, []).append(p_obj)
    except OSError:
        pass

    idx = {
        "mtime": dir_mtime,
        "jpg_stem": jpg_stem,
        "jpg_norm": jpg_norm,
        "raw_stem": raw_stem,
        "raw_norm": raw_norm,
    }
    with _DIR_COMPANION_LOCK:
        _DIR_COMPANION_CACHE[norm_dir] = idx
        _DIR_COMPANION_CACHE.move_to_end(norm_dir)
        while len(_DIR_COMPANION_CACHE) > _DIR_COMPANION_MAX:
            _DIR_COMPANION_CACHE.popitem(last=False)
    return idx


def _find_companion_jpg(src_path: Path) -> Path | None:
    """O(1) 缓存查询：寻找与 RAW 同名/同编号的原厂直出 JPG"""
    idx = _get_dir_companion_index(src_path.parent)
    s_low = src_path.stem.lower()
    hit = idx["jpg_stem"].get(s_low)
    if hit is not None:
        return hit
    s_norm = _normalize_pair_stem(src_path.stem)
    return idx["jpg_norm"].get(s_norm)


def _find_companion_raws(src_path: Path) -> list[Path]:
    """O(1) 缓存查询：寻找与 JPG 同名/同编号的 RAW 文件"""
    idx = _get_dir_companion_index(src_path.parent)
    s_low = src_path.stem.lower()
    s_norm = _normalize_pair_stem(src_path.stem)
    seen = set()
    out = []
    for cand in idx["raw_stem"].get(s_low, []) + idx["raw_norm"].get(s_norm, []):
        k = os.path.normcase(str(cand))
        if k not in seen:
            seen.add(k)
            out.append(cand)
    return out


def _build_exif_app1_from_info(exif_dict: dict) -> bytes:
    """纯二进制合成标准 EXIF APP1 结构 (为没有内嵌 APP1 的纯 RAW 如 CR3 补全 EXIF)"""
    endian = '<'
    header = b'Exif\x00\x00II*\x00\x08\x00\x00\x00'

    make_str = "Unknown"
    model_str = exif_dict.get("camera", "Camera")
    if " " in model_str:
        make_str = model_str.split()[0]
    lens_str = exif_dict.get("lens", "")
    date_str = exif_dict.get("date", "").replace(".", ":")
    if len(date_str) == 16:
        date_str += ":00"

    # 解析光圈
    fnum = 0.0
    try:
        fnum = float(exif_dict.get("aperture", "").replace("f/", ""))
    except Exception:
        pass

    # 解析快门
    sh_num, sh_den = 0, 1
    sh_str = exif_dict.get("shutter", "").replace("s", "")
    try:
        if "/" in sh_str:
            p = sh_str.split("/")
            sh_num, sh_den = int(p[0]), int(p[1])
        elif sh_str and sh_str != "--":
            fv = float(sh_str)
            sh_num, sh_den = int(round(fv * 1000)), 1000
    except Exception:
        pass

    # 解析 ISO
    iso_val = 0
    try:
        iso_val = int(exif_dict.get("iso", "").replace("ISO", "").strip())
    except Exception:
        pass

    # 解析焦距
    focal_val = 0
    try:
        focal_val = int(exif_dict.get("focal", "").replace("mm", "").strip())
    except Exception:
        pass

    # 组装 TIFF 条目
    ifd0_entries = []
    exif_entries = []
    data_pool = bytearray()

    def _add_str(tag, s):
        raw = s.encode('utf-8') + b'\x00'
        off = len(data_pool)
        data_pool.extend(raw)
        return (tag, 2, len(raw), off)

    def _add_rational(tag, num, den):
        off = len(data_pool)
        data_pool.extend(struct.pack('<II', num, den))
        return (tag, 5, 1, off)

    # IFD0
    ifd0_entries.append(_add_str(0x010F, make_str))
    ifd0_entries.append(_add_str(0x0110, model_str))
    ifd0_entries.append((0x0112, 3, 1, struct.pack('<H', 1) + b'\x00\x00'))  # Orientation = 1
    if date_str:
        ifd0_entries.append(_add_str(0x0132, date_str))

    # ExifIFD
    if fnum > 0:
        exif_entries.append(_add_rational(0x829D, int(round(fnum * 10)), 10))
    if sh_num > 0:
        exif_entries.append(_add_rational(0x829A, sh_num, sh_den))
    if iso_val > 0:
        exif_entries.append((0x8827, 3, 1, struct.pack('<H', iso_val) + b'\x00\x00'))
    if date_str:
        exif_entries.append(_add_str(0x9003, date_str))
    if focal_val > 0:
        exif_entries.append(_add_rational(0x920A, focal_val, 1))
    if lens_str and lens_str != "未知镜头":
        exif_entries.append(_add_str(0xA434, lens_str))

    # 布局计算
    ifd0_count = len(ifd0_entries) + 1  # 额外加一个 0x8769 ExifIFD 指针
    ifd0_size = 2 + ifd0_count * 12 + 4
    exif_offset = 8 + ifd0_size

    exif_count = len(exif_entries)
    exif_size = 2 + exif_count * 12 + 4
    pool_offset = exif_offset + exif_size

    # 修正数据池偏移
    ifd0_final = []
    for tag, typ, cnt, val in ifd0_entries:
        if typ in (2, 5):
            val_off = pool_offset + val
            ifd0_final.append(struct.pack('<HHI', tag, typ, cnt) + struct.pack('<I', val_off))
        else:
            ifd0_final.append(struct.pack('<HHI', tag, typ, cnt) + val)

    ifd0_final.append(struct.pack('<HHI', 0x8769, 4, 1) + struct.pack('<I', exif_offset))

    exif_final = []
    for tag, typ, cnt, val in exif_entries:
        if typ in (2, 5):
            val_off = pool_offset + val
            exif_final.append(struct.pack('<HHI', tag, typ, cnt) + struct.pack('<I', val_off))
        else:
            exif_final.append(struct.pack('<HHI', tag, typ, cnt) + val)

    body = bytearray(header)
    body.extend(struct.pack('<H', len(ifd0_final)))
    for e in sorted(ifd0_final, key=lambda x: struct.unpack('<H', x[:2])[0]):
        body.extend(e)
    body.extend(b'\x00\x00\x00\x00')  # Next IFD = 0

    body.extend(struct.pack('<H', len(exif_final)))
    for e in sorted(exif_final, key=lambda x: struct.unpack('<H', x[:2])[0]):
        body.extend(e)
    body.extend(b'\x00\x00\x00\x00')

    body.extend(data_pool)
    app1_seg = b'\xff\xe1' + (len(body) + 2).to_bytes(2, 'big') + body
    return app1_seg


def _build_xmp_lens_segment(ex_info: dict, rating: int = 0) -> bytes:
    """生成包含标准 aux:Lens 与 exifEX:LensModel 的 Adobe XMP APP1 段 (让 Windows/LR 秒认镜头)"""
    lens = ex_info.get("lens", "")
    cam = ex_info.get("camera", "")
    make = cam.split()[0] if (" " in cam and not cam.startswith("未知")) else ""

    attrs = []
    if rating > 0:
        attrs.append(f'xmp:Rating="{rating}"')
    if make:
        attrs.append(f'tiff:Make="{make}"')
    if cam and cam != "未知机身":
        attrs.append(f'tiff:Model="{cam}"')
    if lens and lens != "未知镜头":
        # 工业三保险：Windows、Lightroom、Photoshop 互通
        attrs.append(f'aux:Lens="{lens}"')
        attrs.append(f'aux:LensModel="{lens}"')
        attrs.append(f'exifEX:LensModel="{lens}"')

    ap = ex_info.get("aperture", "").replace("f/", "").strip()
    if ap and ap != "--":
        attrs.append(f'exif:FNumber="{ap}/1"')
    sh = ex_info.get("shutter", "").replace("s", "").strip()
    if sh and sh != "--":
        if "/" in sh:
            p = sh.split("/")
            attrs.append(f'exif:ExposureTime="{p[0]}/{p[1]}"')
        else:
            attrs.append(f'exif:ExposureTime="{sh}/1"')
    iso = ex_info.get("iso", "").replace("ISO", "").strip()
    if iso and iso != "--":
        attrs.append(f'exif:ISOSpeedRatings="{iso}"')
    foc = ex_info.get("focal", "").replace("mm", "").strip()
    if foc and foc != "--":
        attrs.append(f'exif:FocalLength="{foc}/1"')
    dt = ex_info.get("date", "").replace(".", "-")
    if dt and dt != "--":
        attrs.append(f'exif:DateTimeOriginal="{dt.replace(" ", "T")}"')

    attr_str = ("\n    " + "\n    ".join(attrs)) if attrs else ""
    xmp_text = (
        '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="AnicropStudio">\n'
        ' <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n'
        '  <rdf:Description rdf:about=""\n'
        '    xmlns:xmp="http://ns.adobe.com/xap/1.0/"\n'
        '    xmlns:tiff="http://ns.adobe.com/tiff/1.0/"\n'
        '    xmlns:exif="http://ns.adobe.com/exif/1.0/"\n'
        '    xmlns:aux="http://ns.adobe.com/exif/1.0/aux/"\n'
        '    xmlns:exifEX="http://cipa.jp/exif/1.0/"'
        f'{attr_str}/>\n'
        ' </rdf:RDF>\n'
        '</x:xmpmeta>\n'
        '<?xpacket end="w"?>'
    )
    payload = xmp_text.encode('utf-8')
    body = b'http://ns.adobe.com/xap/1.0/\x00' + payload
    return b'\xff\xe1' + (len(body) + 2).to_bytes(2, 'big') + body


def _extract_jpeg_meta_segments(src_path: str) -> list[bytes]:
    """提取源文件 APP1~APP15 元数据，自动补齐缺失的 0xA434 与 XMP aux:Lens 镜头信息"""
    p = Path(src_path)
    if not p.exists():
        return []

    companion = _find_companion_jpg(p)
    target_scan_path = companion if (companion and companion != p) else p

    raw_data = None
    try:
        ext = target_scan_path.suffix.lower()
        if ext in RAW_IMAGE_EXTS:
            raw_data = extract_raw_embedded_jpeg(str(target_scan_path))
        else:
            with open(target_scan_path, "rb") as f:
                raw_data = f.read(4 * 1024 * 1024)
    except Exception:
        raw_data = None

    segments = []
    has_xmp = False
    has_exif = False

    if raw_data and len(raw_data) >= 4 and raw_data[:2] == b"\xff\xd8":
        idx, n = 2, len(raw_data)
        while idx < n - 4:
            if raw_data[idx] != 0xFF:
                break
            marker = raw_data[idx + 1]
            if marker in (0xD9, 0xDA):
                break
            length = int.from_bytes(raw_data[idx + 2 : idx + 4], "big")
            seg_end = idx + 2 + length
            if seg_end > n:
                break
            if 0xE1 <= marker <= 0xEF or marker == 0xFE:
                seg = bytearray(raw_data[idx:seg_end])
                if marker == 0xE1:
                    if seg[4:10] == b"Exif\x00\x00":
                        has_exif = True
                        # 归正 Orientation 为 1
                        if len(seg) > 18:
                            tiff_off = 10
                            en = "<" if seg[tiff_off : tiff_off + 2] == b"II" else (">" if seg[tiff_off : tiff_off + 2] == b"MM" else None)
                            if en:
                                try:
                                    ifd0 = struct.unpack_from(en + "I", seg, tiff_off + 4)[0]
                                    cnt = struct.unpack_from(en + "H", seg, tiff_off + ifd0)[0]
                                    for i in range(min(cnt, 200)):
                                        ep = tiff_off + ifd0 + 2 + i * 12
                                        if ep + 12 > len(seg):
                                            break
                                        if struct.unpack_from(en + "H", seg, ep)[0] == 0x0112:
                                            struct.pack_into(en + "H", seg, ep + 8, 1)
                                            break
                                except Exception:
                                    pass
                    elif b"http://ns.adobe.com/xap/1.0/" in seg:
                        has_xmp = True
                segments.append(bytes(seg))
            idx = seg_end

    ex_info = parse_photo_exif(str(src_path))
    rating_val = parse_photo_rating(str(src_path))

    # 1. 若没有 EXIF APP1（如纯 CR3），基于 ex_info 动态合成标准 EXIF
    if not has_exif:
        if ex_info and ex_info.get("camera") != "未知机身":
            synth_app1 = _build_exif_app1_from_info(ex_info)
            segments.insert(0, synth_app1)

    # 2. 关键补齐：如果原图没有 XMP 段，或者原图没有把镜头写进 XMP，直接追加工业标准 XMP 段！
    if not has_xmp and ex_info and ex_info.get("lens") and ex_info.get("lens") != "未知镜头":
        xmp_seg = _build_xmp_lens_segment(ex_info, rating_val)
        segments.append(xmp_seg)

    return segments


JPG_MAX_PLATFORM_BYTES = 30 * 1024 * 1024  # 30 MB


def get_export_size_warn_prefs() -> tuple[bool, float]:
    """返回 (导出超限提醒开关[默认关], 自定义最大图片大小 MB[默认 30.0])"""
    st = QSettings("AnicropGeeks", "AnicropStudio")
    warn_enabled = st.value("export_size_warn_enabled", False, type=bool)
    try:
        max_mb = max(0.2, min(500.0, float(st.value("export_jpg_max_mb", 30.0))))
    except (TypeError, ValueError):
        max_mb = 30.0
    return warn_enabled, max_mb


def get_jpg_export_prefs() -> tuple[int, bool, bool]:
    """兼容旧调用签名：(导出质量, 自动压缩开关[已改为仅提醒故返回 False], 强制重编码[False])"""
    st = QSettings("AnicropGeeks", "AnicropStudio")
    try:
        q = max(60, min(100, int(st.value("export_jpg_quality", 95))))
    except (TypeError, ValueError):
        q = 95
    return q, False, False


def _encode_qimage_jpg_under_limit(
    qimg: QImage,
    start_quality: int,
    max_bytes: int | None,
    meta_bytes_len: int = 0,
) -> bytes:
    from PySide6.QtCore import QBuffer, QIODevice

    def _try_encode(im: QImage, q: int) -> bytes:
        buf = QBuffer()
        buf.open(QIODevice.WriteOnly)
        if not im.save(buf, "JPG", q):
            return b""
        return bytes(buf.data())

    q_top = max(10, min(100, int(start_quality)))
    jpg_bytes = _try_encode(qimg, q_top)
    if not jpg_bytes or max_bytes is None:
        return jpg_bytes

    payload_limit = max(65536, max_bytes - meta_bytes_len)
    if len(jpg_bytes) <= payload_limit:
        return jpg_bytes

    # 二分寻找满足 <= 30MB 的最高画质
    lo, hi = 35, q_top - 1
    best_bytes = b""
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = _try_encode(qimg, mid)
        if not cand:
            break
        if len(cand) <= payload_limit:
            best_bytes = cand
            lo = mid + 1
        else:
            hi = mid - 1

    if best_bytes:
        return best_bytes

    for low_q in (25, 15):
        cand = _try_encode(qimg, low_q)
        if cand and len(cand) <= payload_limit:
            return cand

    # 极端高像素兜底微缩，死守 <= 30MB 红线
    for scale in (0.9, 0.8, 0.7, 0.6, 0.5):
        sw = max(1, int(qimg.width() * scale))
        sh = max(1, int(qimg.height() * scale))
        scaled_img = qimg.scaled(sw, sh, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        for q_try in (min(q_top, 85), 60):
            cand = _try_encode(scaled_img, q_try)
            if cand and len(cand) <= payload_limit:
                return cand

    return jpg_bytes


def _unique_zipped_path(dst_path: Path) -> Path:
    zipped_dir = dst_path.parent / "zipped"
    zipped_dir.mkdir(parents=True, exist_ok=True)
    cand = zipped_dir / f"{dst_path.stem}_zipped.jpg"
    if not cand.exists():
        return cand
    idx = 1
    while True:
        cand_i = zipped_dir / f"{dst_path.stem}_zipped ({idx}).jpg"
        if not cand_i.exists():
            return cand_i
        idx += 1


def save_qimage_with_exif(
    qimg: QImage,
    dst_path: str,
    src_path: str = "",
    quality: int | None = None,
    apply_limit: bool = True,
) -> bool:
    """将 QImage 写入 JPG，并注入 EXIF/XMP/ICC 元数据"""
    pref_q, limit_30m, _ = get_jpg_export_prefs()
    start_q = pref_q if quality is None else max(10, min(100, int(quality)))
    max_bytes = JPG_MAX_PLATFORM_BYTES if (apply_limit and limit_30m) else None

    meta_segs = _extract_jpeg_meta_segments(src_path) if (src_path and os.path.isfile(src_path)) else []
    meta_payload = b"".join(meta_segs) if meta_segs else b""

    jpg_bytes = _encode_qimage_jpg_under_limit(qimg, start_q, max_bytes, len(meta_payload))
    if not jpg_bytes:
        return False

    if meta_payload and jpg_bytes[:2] == b"\xff\xd8":
        insert_pos = 2
        if len(jpg_bytes) > 4 and jpg_bytes[2:4] == b"\xff\xe0":
            app0_len = int.from_bytes(jpg_bytes[4:6], "big")
            insert_pos = 2 + 2 + app0_len
        jpg_bytes = jpg_bytes[:insert_pos] + meta_payload + jpg_bytes[insert_pos:]

    try:
        with open(dst_path, "wb") as f:
            f.write(jpg_bytes)
        return True
    except Exception:
        return False


def save_qimage_with_zipped(qimg: QImage, dst_path: str, src_path: str = "", orig_quality: int = 95) -> bool:
    """原图按满血质量写入 dst_path；不再自动生成压缩副本（超限改为导出完成时提醒）"""
    return save_qimage_with_exif(qimg, dst_path, src_path, quality=orig_quality, apply_limit=False)


def deliver_jpg_file(src_file: Path, dst_path: Path, meta_src: str = "") -> bool:
    """现成 JPG 原样拷贝到 dst_path；不再自动重编码压缩（超限改为导出完成时提醒）"""
    shutil.copy2(src_file, dst_path)
    return True

def load_photo_qimage(file_path: str, light: bool = False) -> QImage:
    """统一图片解码入口：RAW -> 提取内嵌 JPEG 预览（不解析 RAW）；普通图 -> QImageReader 原图解码。
    light=True 时 RAW 走轻量 bundle（缩略图批量遍历用，跳过 TIFF 枚举/EXIF/AF 派生）"""
    if file_path in _POISON_FILES and not is_raw_file(file_path):
        # 崩溃黑名单文件：不碰整图解码，退回 EXIF 小图
        try:
            tb, _ = extract_exif_thumb_and_orientation(file_path)
            if tb:
                return QImage.fromData(tb)
        except Exception:
            pass
        return QImage()
    if is_raw_file(file_path):
        buf = extract_raw_embedded_jpeg(file_path, light=light)
        if buf:
            img = QImage.fromData(buf)
            if not img.isNull():
                # 内嵌预览通常按横排存储，竖拍需要转正；
                # 方向与像素同源：直接读这段预览 JPEG 自己的 EXIF 方向
                orient = raw_embedded_orientation(file_path, buf, light=light)
                if orient == 6:
                    img = img.transformed(QTransform().rotate(90.0))
                elif orient == 8:
                    img = img.transformed(QTransform().rotate(-90.0))
                elif orient == 3:
                    img = img.transformed(QTransform().rotate(180.0))
                return img
        return QImage()
    reader = QImageReader(file_path)
    reader.setAutoTransform(True)
    return reader.read()

def load_shortcuts() -> dict:
    """读取当前生效的快捷键映射：动作 -> 键名(如 'A')"""
    settings = QSettings("AnicropGeeks", "AnicropStudio")
    return {a: str(settings.value(f"shortcuts/{a}", dflt)).upper() for a, (dflt, _, _) in DEFAULT_SHORTCUTS.items()}

def save_shortcut(action: str, key_name: str):
    settings = QSettings("AnicropGeeks", "AnicropStudio")
    settings.setValue(f"shortcuts/{action}", key_name.upper())

def reset_shortcuts():
    settings = QSettings("AnicropGeeks", "AnicropStudio")
    for a in DEFAULT_SHORTCUTS:
        settings.remove(f"shortcuts/{a}")

def shortcut_qt_key(key_name: str):
    """键名('A') -> Qt.Key 枚举值；非法返回 None"""
    return getattr(Qt, "Key_" + key_name.upper(), None)

def get_app_cache_root() -> Path:
    if getattr(sys, 'frozen', False):
        base_dir = Path(sys.executable).parent
    else:
        base_dir = Path(__file__).resolve().parent
    cache_root = base_dir / ".cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    return cache_root

# ══════════════════════════════════════════════════════════════
# 崩溃黑匣子：PyInstaller 无窗口分发下 Python/Qt 的报错全被吞，
# 这里把 faulthandler(段错误级)、sys.excepthook(Python 异常)、Qt 警告三路全部落盘。
# 复现崩溃后把 .cache/crash.log 发回来即可定位死在哪一行。
# ══════════════════════════════════════════════════════════════
import faulthandler, traceback
_CRASH_LOG_FH = None

def _crashlog(msg: str):
    try:
        if _CRASH_LOG_FH:
            _CRASH_LOG_FH.write(f"[{time.strftime('%H:%M:%S')}] {msg}\n")
    except Exception:
        pass

_POISON_FILES = set()  # 上次运行中"开始解码却没完成"的文件（上次崩溃的凶手），本运行自动绕开

def _init_crash_blackbox():
    global _CRASH_LOG_FH
    try:
        log_path = get_app_cache_root() / "crash.log"
        # 启动时先翻上次日志：有"解码开始"无"解码完成"的文件就是上次的崩溃元凶，列入黑名单
        try:
            if log_path.exists():
                prev = log_path.read_text(encoding="utf-8", errors="ignore")
                started = re.findall(r"JPG全量解码开始 (.+)", prev)
                finished = set(re.findall(r"JPG全量解码完成 (.+?) null=", prev))
                _POISON_FILES.update(p.strip() for p in started if p.strip() not in finished)
                if _POISON_FILES:
                    pass  # 名单写进新日志，见下方启动行
        except Exception:
            pass
        # 只保留最近一次启动的日志，避免无限膨胀
        _CRASH_LOG_FH = open(log_path, "w", encoding="utf-8", buffering=1)
        faulthandler.enable(_CRASH_LOG_FH)
        _crashlog("=== 程序启动 ===")
        if _POISON_FILES:
            _crashlog(f"[blackbox] 上次崩溃疑似文件已拉黑 {len(_POISON_FILES)} 个: {sorted(_POISON_FILES)[:3]}")

        _orig_excepthook = sys.excepthook
        def _hook(exc_type, exc_val, exc_tb):
            try:
                _CRASH_LOG_FH.write("".join(traceback.format_exception(exc_type, exc_val, exc_tb)))
                _CRASH_LOG_FH.flush()
            except Exception:
                pass
            _orig_excepthook(exc_type, exc_val, exc_tb)
        sys.excepthook = _hook

        from PySide6.QtCore import qInstallMessageHandler, QtMsgType
        def _qt_msg(mode, ctx, msg):
            _crashlog(f"[Qt:{QtMsgType(mode).name}] {msg}")
        qInstallMessageHandler(_qt_msg)
    except Exception:
        pass

_init_crash_blackbox()

def _tiff_entries(tiff: bytes, endian: str, ifd_off: int) -> dict:
    """解析一个 IFD 的全部条目: tag -> (ftype, count, data_bytes)，已处理内联/偏移两种取值"""
    entries = {}
    if ifd_off <= 0 or ifd_off + 2 > len(tiff):
        return entries
    try:
        num = struct.unpack(endian + 'H', tiff[ifd_off : ifd_off + 2])[0]
        if num <= 0 or num > 200 or ifd_off + 2 + num * 12 > len(tiff):
            return entries
        for i in range(num):
            ep = ifd_off + 2 + i * 12
            tag, ftype, count = struct.unpack(endian + 'HHI', tiff[ep : ep + 8])
            raw4 = tiff[ep + 8 : ep + 12]
            unit = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 7: 1, 9: 4, 10: 8}.get(ftype, 1)
            total = unit * count
            if total <= 4:
                data_bytes = bytes(raw4[:total])
            else:
                off = struct.unpack(endian + 'I', raw4)[0]
                if off + total > len(tiff):
                    continue
                data_bytes = tiff[off : off + total]
            entries[tag] = (ftype, count, data_bytes)
    except Exception:
        pass
    return entries

def _ex_ascii(e) -> str:
    return e[2].split(b'\x00')[0].decode('utf-8', errors='ignore').strip()

def _ex_num(e, endian, signed=False):
    """short/long/rational/srational 第一值 -> float"""
    ftype, _, d = e
    try:
        if ftype == 3:
            return float(struct.unpack(endian + ('h' if signed else 'H'), d[:2])[0])
        if ftype in (4,):
            return float(struct.unpack(endian + ('i' if signed else 'I'), d[:4])[0])
        if ftype in (5, 10):
            num, den = struct.unpack(endian + ('ii' if signed else 'II'), d[:8])
            return num / den if den else None
        if ftype == 9:
            return float(struct.unpack(endian + 'i', d[:4])[0])
    except Exception:
        return None
    return None

def _fill_exif_from_tiff(res: dict, tiff: bytes, endian: str) -> bool:
    """从一块 TIFF 填 EXIF（只填仍是默认值的字段）。
    CR3 把 IFD0 / ExifIFD / MakerNote 拆成独立 uuid TIFF 块，需要跨块合并。
    返回本块是否贡献了新信息。
    """
    e0 = _tiff_entries(tiff, endian, struct.unpack(endian + 'I', tiff[4:8])[0])
    if not e0:
        return False
    sub = {}
    if 0x8769 in e0:
        sub = _tiff_entries(tiff, endian, struct.unpack(endian + 'I', e0[0x8769][2][:4])[0])

    # 曝光字段优先 ExifIFD，其次本块（CR3 的 ExifIFD 独立成块时字段就在本块）
    merged = dict(e0)
    merged.update(sub)
    if not any(t in merged for t in (0x010F, 0x0110, 0x829D, 0x8827, 0xA434)):
        return False  # 不像携带 EXIF 的块（缩略图 IFD 等），跳过

    contributed = False

    if res["camera"] == "未知机身":
        make = _ex_ascii(merged[0x010F]) if 0x010F in merged else ""
        model = _ex_ascii(merged[0x0110]) if 0x0110 in merged else ""
        if model:
            res["camera"] = model if (not make or model.lower().startswith(make.lower())) else f"{make} {model}"
            contributed = True
        elif make:
            res["camera"] = make
            contributed = True

    if res["lens"] == "未知镜头":
        # 兼容标准 0xA434 以及佳能 MakerNote 0x0095 镜头字符串
        for t_lens in (0xA434, 0x0095):
            if t_lens in merged:
                lens = _ex_ascii(merged[t_lens])
                if lens:
                    res["lens"] = lens
                    contributed = True
                    break

    # 【CR3 跨块合并护栏】CR3 部分 TIFF 块的值域偏移基准有私有 quirk，
    # 会解出 f/41486.1 之类的野值——物理量超界一律不采信，留给后续块补正确值
    if res["aperture"] == "--" and 0x829D in merged:
        v = _ex_num(merged[0x829D], endian)
        if v and 0.3 < v <= 128:
            res["aperture"] = f"f/{v:.1f}"
            contributed = True
    if res["shutter"] == "--" and 0x829A in merged:
        v = _ex_num(merged[0x829A], endian)
        if v and 0 < v < 36000:
            res["shutter"] = f"{v:.1f}s" if v >= 1 else f"1/{round(1.0 / v)}s"
            contributed = True
    if res["iso"] == "--" and 0x8827 in merged:
        v = _ex_num(merged[0x8827], endian)
        if v and 0 < v < 10000000:
            res["iso"] = f"ISO {int(v)}"
            contributed = True
    if res["ev"] == "--" and 0x9204 in merged:
        v = _ex_num(merged[0x9204], endian, signed=True)
        if v is not None and -30 < v < 30:
            res["ev"] = f"{v:+.1f} EV"
            contributed = True
    if res["focal"] == "--" and 0x920A in merged:
        v = _ex_num(merged[0x920A], endian)
        if v and 0 < v < 2000:
            res["focal"] = f"{v:.0f}mm"
            contributed = True

    if res["dimensions"] == "--" and 0xA002 in merged and 0xA003 in merged:
        w = _ex_num(merged[0xA002], endian)
        h = _ex_num(merged[0xA003], endian)
        if w and h:
            res["dimensions"] = f"{int(w)} × {int(h)}"
            contributed = True

    if res["date"] == "--":
        dt = _ex_ascii(merged[0x9003]) if 0x9003 in merged else (_ex_ascii(merged[0x0132]) if 0x0132 in merged else "")
        if dt:
            parts = dt.split(" ", 1)
            date_part = parts[0].replace(":", "-")
            res["date"] = (date_part + " " + parts[1]).strip() if len(parts) > 1 else date_part
            contributed = True

    return contributed

def _fill_exif_from_raw(res: dict, file_path: str):
    """RAW 容器 EXIF 填充：枚举全部 TIFF 候选跨块合并（走单趟缓存）"""
    try:
        ex = _raw_bundle(file_path).get("exif")
        if ex:
            for k, v in ex.items():
                if k in res and k != "size":
                    res[k] = v
    except Exception:
        pass

def parse_photo_exif(file_path: str) -> dict:
    """EXIF + XMP 双通道高保真参数提取器 (深度适配尼康/佳能/索尼及 Lightroom/蛋糕导出图)"""
    res = {
        "camera": "未知机身",
        "lens": "未知镜头",
        "focal": "--",
        "aperture": "--",
        "shutter": "--",
        "iso": "--",
        "ev": "--",
        "date": "--",
        "size": "--",
        "dimensions": "--"
    }

    p = Path(file_path)
    if not p.exists():
        return res

    try:
        file_mb = p.stat().st_size / (1024 * 1024)
        res["size"] = f"{file_mb:.1f} MB"

        if is_raw_file(file_path):
            _fill_exif_from_raw(res, file_path)
            return res

        reader = QImageReader(file_path)
        sz = reader.size()
        if sz.isValid():
            res["dimensions"] = f"{sz.width()} × {sz.height()}"

        with open(file_path, 'rb') as f:
            header_data = f.read(524288)  # 读前 512KB

        if len(header_data) < 4 or header_data[:2] != b'\xFF\xD8':
            return res

        # 辅助解析器：安全提取 TIFF 字符串（兼容 <=4 字节内联与外部偏移）
        def _read_tiff_str(tiff_b, en, count, val_b):
            if count <= 0: return ""
            try:
                if count <= 4:
                    raw = val_b[:count]
                else:
                    off = struct.unpack(en + 'I', val_b)[0]
                    raw = tiff_b[off : off + count] if off + count <= len(tiff_b) else tiff_b[off:]
                return raw.split(b'\x00')[0].decode('utf-8', errors='ignore').strip()
            except Exception:
                return ""

        # ---------------- 阶段 1: 扫描 APP1 EXIF TIFF ----------------
        idx = 2
        make_str, model_str = "", ""
        while idx < len(header_data) - 4:
            if header_data[idx] != 0xFF: break
            marker = header_data[idx + 1]
            if marker in (0xD9, 0xDA): break
            length = int.from_bytes(header_data[idx + 2:idx + 4], 'big')
            seg_end = idx + 2 + length
            if marker == 0xE1:
                body = header_data[idx + 4 : seg_end]
                if body.startswith(b'Exif\x00\x00'):
                    tiff = body[6:]
                    if len(tiff) >= 8:
                        endian_mark = tiff[:2]
                        endian = '<' if endian_mark == b'II' else ('>' if endian_mark == b'MM' else None)
                        if endian:
                            ifd0_offset = struct.unpack(endian + 'I', tiff[4:8])[0]
                            exif_sub_offset = None

                            # 1. 扫描 IFD0 (主相机品牌、型号、时间)
                            if ifd0_offset + 2 <= len(tiff):
                                num_entries = struct.unpack(endian + 'H', tiff[ifd0_offset : ifd0_offset + 2])[0]
                                for i in range(min(num_entries, 120)):
                                    ep = ifd0_offset + 2 + i * 12
                                    if ep + 12 > len(tiff): break
                                    tag, ftype, count = struct.unpack(endian + 'HHI', tiff[ep : ep + 8])
                                    val_bytes = tiff[ep + 8 : ep + 12]

                                    if tag == 0x010F:  # Make
                                        make_str = _read_tiff_str(tiff, endian, count, val_bytes)
                                    elif tag == 0x0110:  # Model
                                        model_str = _read_tiff_str(tiff, endian, count, val_bytes)
                                    elif tag == 0x0132 and res["date"] == "--":  # DateTime
                                        raw_dt = _read_tiff_str(tiff, endian, count, val_bytes)
                                        if len(raw_dt) >= 10:
                                            res["date"] = raw_dt[:10].replace(":", ".") + raw_dt[10:16]
                                    elif tag == 0x8769:
                                        exif_sub_offset = struct.unpack(endian + 'I', val_bytes)[0]

                            # 2. 扫描 ExifIFD (快门、光圈、ISO、焦距、EV、镜头、精确拍摄时间)
                            if exif_sub_offset and exif_sub_offset + 2 <= len(tiff):
                                num_sub = struct.unpack(endian + 'H', tiff[exif_sub_offset : exif_sub_offset + 2])[0]
                                for i in range(min(num_sub, 200)):
                                    ep = exif_sub_offset + 2 + i * 12
                                    if ep + 12 > len(tiff): break
                                    tag, ftype, count = struct.unpack(endian + 'HHI', tiff[ep : ep + 8])
                                    val_bytes = tiff[ep + 8 : ep + 12]

                                    if tag == 0x829D:  # 光圈
                                        r_off = struct.unpack(endian + 'I', val_bytes)[0]
                                        if r_off + 8 <= len(tiff):
                                            num, den = struct.unpack(endian + 'II', tiff[r_off : r_off + 8])
                                            if den != 0: res["aperture"] = f"f/{num/den:.1f}"

                                    elif tag == 0x829A:  # 快门
                                        r_off = struct.unpack(endian + 'I', val_bytes)[0]
                                        if r_off + 8 <= len(tiff):
                                            num, den = struct.unpack(endian + 'II', tiff[r_off : r_off + 8])
                                            if den != 0:
                                                res["shutter"] = f"{num/den:.1f}s" if num >= den else f"1/{round(den/num)}s"

                                    elif tag in (0x8827, 0x8833):  # ISO
                                        iso_val = struct.unpack(endian + ('I' if ftype == 4 else 'H'), val_bytes[:4 if ftype == 4 else 2])[0]
                                        if iso_val > 0: res["iso"] = f"ISO {iso_val}"

                                    elif tag == 0x920A:  # 焦距
                                        r_off = struct.unpack(endian + 'I', val_bytes)[0]
                                        if r_off + 8 <= len(tiff):
                                            num, den = struct.unpack(endian + 'II', tiff[r_off : r_off + 8])
                                            if den != 0: res["focal"] = f"{num/den:.0f}mm"

                                    elif tag == 0x9204:  # 曝光补偿 (EV)
                                        r_off = struct.unpack(endian + 'I', val_bytes)[0]
                                        if r_off + 8 <= len(tiff):
                                            num, den = struct.unpack(endian + 'ii', tiff[r_off : r_off + 8])
                                            if den != 0:
                                                ev_val = num / float(den)
                                                res["ev"] = f"{ev_val:+.1f} EV" if abs(ev_val) > 0.01 else "0.0 EV"

                                    elif tag == 0xA434 and ftype == 2:  # 镜头型号
                                        lens_val = _read_tiff_str(tiff, endian, count, val_bytes)
                                        if lens_val: res["lens"] = lens_val

                                    elif tag in (0x9003, 0x9004) and ftype == 2:  # DateTimeOriginal
                                        dt_val = _read_tiff_str(tiff, endian, count, val_bytes)
                                        if len(dt_val) >= 10:
                                            res["date"] = dt_val[:10].replace(":", ".") + dt_val[10:16]
            idx = seg_end

        # 整理机身名称
        if model_str:
            if make_str and not model_str.lower().startswith(make_str.lower().split()[0]):
                res["camera"] = f"{make_str.split()[0]} {model_str}".strip()
            else:
                res["camera"] = model_str
        elif make_str:
            res["camera"] = make_str

        # ---------------- 阶段 2: XMP 深度探测兜底 (完美攻克 Adobe / Lang Alt 嵌套) ----------------
        if res["camera"] == "未知机身" or res["lens"] == "未知镜头" or res["aperture"] == "--" or res["date"] == "--" or res["ev"] == "--":
            xmp_idx = header_data.find(b'<x:xmpmeta')
            if xmp_idx >= 0:
                xmp_chunk = header_data[xmp_idx : xmp_idx + 262144]

                def _xmp_find(patterns):
                    for pat in patterns:
                        m = re.search(pat, xmp_chunk, re.IGNORECASE)
                        if m:
                            try:
                                v = m.group(1).decode('utf-8', 'ignore').strip()
                                if v: return v
                            except Exception:
                                pass
                    return None

                # 提取机身 (支持 Lang Alt / rdf:li)
                if res["camera"] == "未知机身":
                    m_model = _xmp_find([
                        rb'<tiff:Model[\s\S]*?<rdf:li[^>]*>([^<]+)</rdf:li>',
                        rb'<tiff:Model>([^<]+)</tiff:Model>',
                        rb'tiff:Model="([^"]+)"',
                    ])
                    m_make = _xmp_find([
                        rb'<tiff:Make[\s\S]*?<rdf:li[^>]*>([^<]+)</rdf:li>',
                        rb'<tiff:Make>([^<]+)</tiff:Make>',
                        rb'tiff:Make="([^"]+)"',
                    ])
                    if m_model:
                        if m_make and not m_model.lower().startswith(m_make.lower().split()[0]):
                            res["camera"] = f"{m_make.split()[0]} {m_model}".strip()
                        else:
                            res["camera"] = m_model
                    elif m_make:
                        res["camera"] = m_make

                # 提取镜头 (支持 Lang Alt / rdf:li)
                if res["lens"] == "未知镜头":
                    m_lens = _xmp_find([
                        rb'<aux:Lens[\s\S]*?<rdf:li[^>]*>([^<]+)</rdf:li>',
                        rb'<aux:Lens>([^<]+)</aux:Lens>',
                        rb'aux:Lens="([^"]+)"',
                        rb'<exifEX:LensModel[\s\S]*?<rdf:li[^>]*>([^<]+)</rdf:li>',
                        rb'<exifEX:LensModel>([^<]+)</exifEX:LensModel>',
                        rb'exifEX:LensModel="([^"]+)"',
                    ])
                    if m_lens: res["lens"] = m_lens

                # 提取光圈
                if res["aperture"] == "--":
                    ap = _xmp_find([rb'<exif:FNumber>([^<]+)</exif:FNumber>', rb'exif:FNumber="([^"]+)"'])
                    if ap:
                        try:
                            v = eval(ap) if '/' in ap else float(ap)
                            res["aperture"] = f"f/{v:.1f}"
                        except Exception: pass

                # 提取快门
                if res["shutter"] == "--":
                    sh = _xmp_find([rb'<exif:ExposureTime>([^<]+)</exif:ExposureTime>', rb'exif:ExposureTime="([^"]+)"'])
                    if sh:
                        try:
                            if '/' in sh:
                                res["shutter"] = f"{sh}s"
                            else:
                                fv = float(sh)
                                res["shutter"] = f"{fv:.1f}s" if fv >= 1 else f"1/{round(1.0/fv)}s"
                        except Exception: pass

                # 提取 ISO
                if res["iso"] == "--":
                    iso = _xmp_find([
                        rb'<exif:ISOSpeedRatings>[^<]*<rdf:li>(\d+)</rdf:li>',
                        rb'<exif:PhotographicSensitivity>(\d+)</exif:PhotographicSensitivity>',
                        rb'exif:PhotographicSensitivity="(\d+)"'
                    ])
                    if iso: res["iso"] = f"ISO {iso}"

                # 提取焦距
                if res["focal"] == "--":
                    foc = _xmp_find([rb'<exif:FocalLength>([^<]+)</exif:FocalLength>', rb'exif:FocalLength="([^"]+)"'])
                    if foc:
                        try:
                            v = eval(foc) if '/' in foc else float(foc)
                            res["focal"] = f"{round(v)}mm"
                        except Exception: pass

                # 提取曝光补偿
                if res["ev"] == "--":
                    m_ev = _xmp_find([rb'<exif:ExposureBiasValue>([^<]+)</exif:ExposureBiasValue>', rb'exif:ExposureBiasValue="([^"]+)"'])
                    if m_ev:
                        try:
                            v = eval(m_ev) if '/' in m_ev else float(m_ev)
                            res["ev"] = f"{v:+.1f} EV" if abs(v) > 0.01 else "0.0 EV"
                        except Exception: pass

                # 提取拍摄时间 (全量兼容 CreateDate, DateCreated 等)
                if res["date"] == "--":
                    dt = _xmp_find([
                        rb'<exif:DateTimeOriginal>([^<]+)</exif:DateTimeOriginal>',
                        rb'exif:DateTimeOriginal="([^"]+)"',
                        rb'<xmp:CreateDate>([^<]+)</xmp:CreateDate>',
                        rb'xmp:CreateDate="([^"]+)"',
                        rb'<photoshop:DateCreated>([^<]+)</photoshop:DateCreated>',
                        rb'photoshop:DateCreated="([^"]+)"',
                        rb'<exif:DateTimeDigitized>([^<]+)</exif:DateTimeDigitized>',
                        rb'exif:DateTimeDigitized="([^"]+)"',
                    ])
                    if dt:
                        cleaned = dt.replace("T", " ")[:16].replace("-", ".")
                        if len(cleaned) >= 10:
                            res["date"] = cleaned[:10].replace(":", ".") + cleaned[10:]

        # ---------------- 阶段 3: 镜头血统反向推导兜底 ----------------
        if res["camera"] == "未知机身" and res["lens"] != "未知镜头":
            l_up = res["lens"].upper()
            if "NIKKOR" in l_up or "NIKON" in l_up:
                res["camera"] = "Nikon"
            elif "CANON" in l_up or l_up.startswith("RF") or l_up.startswith("EF"):
                res["camera"] = "Canon"
            elif "SONY" in l_up or l_up.startswith("FE ") or l_up.startswith("E "):
                res["camera"] = "Sony"
            elif "FUJINON" in l_up or l_up.startswith("XF") or l_up.startswith("GF"):
                res["camera"] = "Fujifilm"
    except Exception:
        pass

    return res

def parse_photo_rating(file_path: str) -> int:
    """
    读取照片机内打星 (xmp:Rating 0~5 / Sony MakerNote 0x2002)，只读不写。
    兼容: JPEG / 佳能 CR3·CR2 / 索尼 ARW / 尼康 NEF 及同名 .xmp 伴侣文件。
    未打星或解析失败一律返回 0。
    """
    def _rating_from(buf: bytes) -> int:
        m = re.search(rb'xmp:Rating\s*=\s*"\s*(-?\d)\s*"', buf)
        if not m:
            m = re.search(rb'<xmp:Rating>\s*(-?\d)\s*</xmp:Rating>', buf)
        if not m:
            return 0
        try:
            return max(0, min(5, int(m.group(1))))
        except Exception:
            return 0

    p = Path(file_path)
    try:
        # 1. 优先嗅探同名 .xmp 伴侣文件 (Lightroom / Bridge / 达芬奇)
        for sidecar in (p.with_suffix('.xmp'), p.with_suffix('.XMP'), p.parent / (p.name + '.xmp')):
            if sidecar.exists():
                try:
                    s_val = _rating_from(sidecar.read_bytes())
                    if s_val > 0:
                        return s_val
                except Exception:
                    pass

        ext = p.suffix.lower()
        if ext in (".jpg", ".jpeg", ".png", ".webp", ".bmp"):
            with open(p, 'rb') as f:
                head = f.read(262144)
            idx = head.find(b'<x:xmpmeta')
            if idx >= 0:
                return _rating_from(head[idx: idx + 65536])
            return _rating_from(head)

        elif ext in (".cr3", ".cr2", ".arw", ".nef", ".dng", ".rw2"):
            ent = _RAW_BUNDLE_CACHE.get(file_path)
            if ent is not None:
                try:
                    return int(ent.get("rating", 0))
                except Exception:
                    return 0

            with open(p, 'rb') as f:
                head_chunk = f.read(4 * 1024 * 1024)
                tail_chunk = b""
                if ext == ".rw2":
                    f.seek(0, os.SEEK_END)
                    fsize = f.tell()
                    if fsize > len(head_chunk):
                        f.seek(max(0, fsize - 65536))
                        tail_chunk = f.read(65536)

            # 内嵌 XMP 扫描（RW2 优先扫尾部追加区）
            for buf_scan in (tail_chunk, head_chunk):
                if not buf_scan:
                    continue
                idx = buf_scan.find(b'<x:xmpmeta')
                if idx >= 0:
                    r = _rating_from(buf_scan[idx: idx + 65536])
                    if r > 0:
                        return r

            # 索尼 ARW 专属：MakerNote 0x2002 硬件机内打星
            if ext == '.arw':
                pos = 0
                while True:
                    idx_sony = head_chunk.find(b'SONY DSC', pos)
                    if idx_sony == -1:
                        break
                    if idx_sony + 14 <= len(head_chunk):
                        cnt = struct.unpack_from('<H', head_chunk, idx_sony + 12)[0]
                        if 0 < cnt <= 512:
                            for i in range(cnt):
                                ep = idx_sony + 14 + i * 12
                                if ep + 12 > len(head_chunk):
                                    break
                                tag = struct.unpack_from('<H', head_chunk, ep)[0]
                                if tag == 0x2002:
                                    r_val = struct.unpack_from('<I', head_chunk, ep + 8)[0]
                                    if 1 <= r_val <= 5:
                                        return r_val
                    pos = idx_sony + 8

            return 0
    except Exception:
        return 0
    return 0

def extract_exif_thumb_and_orientation(file_path: str):
    """从 JPEG 文件头提取 EXIF 内嵌缩略图(通常 160×120)与方向。只读文件头 + 缩略图本体，不整读文件"""
    orientation = 1
    thumb_bytes = b""
    try:
        with open(file_path, 'rb') as f:
            header_data = f.read(131072)

        if len(header_data) < 4 or header_data[:2] != b'\xFF\xD8':
            return b"", 1

        idx = 2
        while idx < len(header_data) - 4:
            if header_data[idx] != 0xFF:
                break
            marker = header_data[idx + 1]
            if marker in (0xD9, 0xDA):
                break
            length = int.from_bytes(header_data[idx + 2:idx + 4], 'big')
            if marker == 0xE1:
                exif_body = header_data[idx + 4 : idx + 2 + length]
                if exif_body.startswith(b'Exif\x00\x00'):
                    tiff = exif_body[6:]
                    if len(tiff) >= 8:
                        endian_mark = tiff[:2]
                        endian = '<' if endian_mark == b'II' else ('>' if endian_mark == b'MM' else None)
                        if endian:
                            ifd0_offset = struct.unpack(endian + 'I', tiff[4:8])[0]
                            if ifd0_offset + 2 <= len(tiff):
                                num_entries = struct.unpack(endian + 'H', tiff[ifd0_offset : ifd0_offset + 2])[0]
                                thumb_ifd_off = 0
                                for i in range(num_entries):
                                    entry_pos = ifd0_offset + 2 + i * 12
                                    if entry_pos + 12 > len(tiff): break
                                    tag = struct.unpack(endian + 'H', tiff[entry_pos : entry_pos + 2])[0]
                                    if tag == 0x0112:
                                        orientation = struct.unpack(endian + 'H', tiff[entry_pos + 8 : entry_pos + 10])[0]
                                # IFD0 末尾的 next-IFD 指针指向 IFD1（内嵌缩略图）
                                nxt = ifd0_offset + 2 + num_entries * 12
                                if nxt + 4 <= len(tiff):
                                    thumb_ifd_off = struct.unpack(endian + 'I', tiff[nxt : nxt + 4])[0]
                                if 0 < thumb_ifd_off and thumb_ifd_off + 2 <= len(tiff):
                                    n1 = struct.unpack(endian + 'H', tiff[thumb_ifd_off : thumb_ifd_off + 2])[0]
                                    t_off = t_len = 0
                                    for i in range(min(n1, 200)):
                                        ep = thumb_ifd_off + 2 + i * 12
                                        if ep + 12 > len(tiff): break
                                        tag = struct.unpack(endian + 'H', tiff[ep : ep + 2])[0]
                                        if tag == 0x0201:      # JPEGInterchangeFormat
                                            t_off = struct.unpack(endian + 'I', tiff[ep + 8 : ep + 12])[0]
                                        elif tag == 0x0202:    # JPEGInterchangeFormatLength
                                            t_len = struct.unpack(endian + 'I', tiff[ep + 8 : ep + 12])[0]
                                    if t_off > 0 and 64 < t_len <= 1024 * 1024:
                                        # 缩略图本体通常在 128KB 头内；不在则按偏移补读一小段
                                        if t_off + t_len <= len(tiff):
                                            cand = tiff[t_off : t_off + t_len]
                                        else:
                                            app1_data_off = idx + 4 + 6  # tiff 起点在文件中的绝对偏移
                                            with open(file_path, 'rb') as f2:
                                                f2.seek(app1_data_off + t_off)
                                                cand = f2.read(t_len)
                                        if cand[:2] == b'\xFF\xD8':
                                            thumb_bytes = cand
                break
            idx += 2 + length
    except Exception:
        pass
    return thumb_bytes, orientation

def _iter_raw_tiff_candidates(data: bytes):
    """枚举 RAW 容器头部全部可疑 TIFF 块并校验 IFD 结构。
    TIFF 系 (CR2/NEF/ARW/DNG) 文件头即 TIFF；CR3 (BMFF) 的 EXIF/CMT uuid 盒内嵌 TIFF。
    返回 [(tiff_bytes, endian), ...]，可能多块，调用方逐块尝试。
    """
    results = []
    if len(data) < 16:
        return results

    raw_offsets = []
    if data[:4] in (b'II*\x00', b'MM\x00*', b'IIU\x00'):
        raw_offsets.append(0)
    pos = 0
    while len(raw_offsets) < 128:
        k = data.find(b'Exif\x00\x00', pos)
        if k < 0:
            break
        raw_offsets.append(k + 6)
        pos = k + 6
    # TIFF 魔数全枚举（CR3 的 CMT1/CMT2 等 uuid 盒 payload 裸 TIFF 就靠这个兜住）
    pos = 0
    while len(raw_offsets) < 256:
        i1 = data.find(b'II*\x00', pos)
        i2 = data.find(b'MM\x00*', pos)
        picks = [x for x in (i1, i2) if x >= 0]
        if not picks:
            break
        raw_offsets.append(min(picks))
        pos = min(picks) + 4

    seen = set()
    for off in raw_offsets:
        if off in seen or off + 8 > len(data):
            continue
        seen.add(off)
        tiff = data[off:]
        if tiff[:4] not in (b'II*\x00', b'MM\x00*', b'IIU\x00'):
            continue
        endian = '<' if tiff[:2] == b'II' else '>'
        try:
            ifd0 = struct.unpack(endian + 'I', tiff[4:8])[0]
            if ifd0 > 8 * 1024 * 1024 or ifd0 + 2 > len(tiff):
                continue
            num = struct.unpack(endian + 'H', tiff[ifd0 : ifd0 + 2])[0]
            if 0 < num <= 200 and ifd0 + 2 + num * 12 <= len(tiff):
                results.append((tiff, endian))
        except Exception:
            continue
    return results

def extract_raw_orientation(file_path: str) -> int:
    """读取 RAW 容器内 EXIF 方向（走单趟缓存）"""
    try:
        return int(_raw_bundle(file_path).get("orientation", 1)) or 1
    except Exception:
        return 1

def _exif_tiff_block(data: bytes) -> bytes | None:
    """从 JPEG 字节流中定位并提取 APP1/Exif 后的 TIFF 数据块"""
    if len(data) < 4 or data[:2] != b'\xFF\xD8':
        return None
    idx = 2
    n = len(data)
    while idx < n - 4:
        if data[idx] != 0xFF:
            break
        m = data[idx + 1]
        if m in (0xD9, 0xDA):
            break
        if m == 0xD8 or m == 0x01 or 0xD0 <= m <= 0xD7:
            idx += 2
            continue
        ln = int.from_bytes(data[idx + 2:idx + 4], 'big')
        if m == 0xE1:
            body = data[idx + 4:idx + 2 + ln]
            if body.startswith(b'Exif\x00\x00'):
                tiff = body[6:]
                if tiff[:2] in (b'II', b'MM'):
                    return tiff
        idx += 2 + ln
    return None


def _makernote_vendor(tiff_data: bytes) -> bytes | None:
    """快速嗅探 MakerNote 厂商签名：b'SONY' / b'CANON' 等"""
    if len(tiff_data) < 8:
        return None
    endian = '<' if tiff_data[:2] == b'II' else ('>' if tiff_data[:2] == b'MM' else None)
    if not endian:
        return None
    try:
        ifd0_off = struct.unpack(endian + 'I', tiff_data[4:8])[0]
        if ifd0_off + 2 > len(tiff_data):
            return None
        num_entries = struct.unpack(endian + 'H', tiff_data[ifd0_off:ifd0_off + 2])[0]
        mn_off = None
        exif_off = None
        for i in range(num_entries):
            ep = ifd0_off + 2 + i * 12
            if ep + 12 > len(tiff_data):
                break
            tag = struct.unpack(endian + 'H', tiff_data[ep:ep + 2])[0]
            if tag == 0x927C:
                mn_off = struct.unpack(endian + 'I', tiff_data[ep + 8:ep + 12])[0]
                break
            elif tag == 0x8769:
                exif_off = struct.unpack(endian + 'I', tiff_data[ep + 8:ep + 12])[0]
        if mn_off is None and exif_off and exif_off + 2 <= len(tiff_data):
            n2 = struct.unpack(endian + 'H', tiff_data[exif_off:exif_off + 2])[0]
            for j in range(n2):
                ep = exif_off + 2 + j * 12
                if ep + 12 > len(tiff_data):
                    break
                tag = struct.unpack(endian + 'H', tiff_data[ep:ep + 2])[0]
                if tag == 0x927C:
                    mn_off = struct.unpack(endian + 'I', tiff_data[ep + 8:ep + 12])[0]
                    break
        if mn_off and mn_off + 12 <= len(tiff_data):
            head = tiff_data[mn_off:mn_off + 12]
            if head.startswith(b'SONY'):
                return b'SONY'
            if head.startswith(b'Nikon'):
                return b'NIKON'
            if head.startswith(b'Panasonic'):
                return b'PANASONIC'
    except Exception:
        pass
    return None


def _af_from_jpeg_bytes(data: bytes, orientation: int = 1) -> list:
    """从 JPEG 字节流按厂商分发解析 AF 框"""
    try:
        tiff_data = _exif_tiff_block(data)
        if tiff_data is None:
            return []
        vendor = _makernote_vendor(tiff_data)
        if vendor == b'SONY':
            boxes = _sony_af_core(tiff_data, '<', orientation)
            if boxes:
                return boxes
        elif vendor == b'NIKON':
            boxes = _nikon_af_core(tiff_data, '<', orientation)
            if boxes:
                return boxes
        elif vendor == b'PANASONIC':
            boxes = _panasonic_af_core(tiff_data, '<', orientation)
            if boxes:
                return boxes
        return _canon_af_core(tiff_data, '<' if tiff_data[:2] == b'II' else '>', orientation) or []
    except Exception:
        return []


def extract_af_points(file_path: str, orientation: int = 1) -> list:
    """【品牌无关】AF 对焦点提取总入口：支持佳能 EOS R / 索尼 α 系列。"""
    try:
        is_raw = is_raw_file(file_path)
        if is_raw:
            return list(_raw_bundle(file_path).get("af") or [])

        with open(file_path, 'rb') as f:
            data = f.read(250000)
        return _af_from_jpeg_bytes(data, orientation)
    except Exception:
        return []


# 【核心兼容垫片】防止旧代码 / debug_focus.py 依赖原函数名报错
extract_canon_af_points = extract_af_points

def _canon_af_core(tiff_data: bytes, endian: str, orientation: int = 1) -> list:
    af_boxes = []
    try:
        ifd0_off = struct.unpack(endian + 'I', tiff_data[4:8])[0]
        makernote_off = None
        exif_sub_off = None

        num_entries = struct.unpack(endian + 'H', tiff_data[ifd0_off : ifd0_off + 2])[0]
        for i in range(num_entries):
            ep = ifd0_off + 2 + i * 12
            tag = struct.unpack(endian + 'H', tiff_data[ep : ep + 2])[0]
            val_bytes = tiff_data[ep + 8 : ep + 12]
            if tag == 0x927C: makernote_off = struct.unpack(endian + 'I', val_bytes)[0]
            elif tag == 0x8769: exif_sub_off = struct.unpack(endian + 'I', val_bytes)[0]

        if not makernote_off and exif_sub_off:
            num_sub = struct.unpack(endian + 'H', tiff_data[exif_sub_off : exif_sub_off + 2])[0]
            for i in range(num_sub):
                ep = exif_sub_off + 2 + i * 12
                tag = struct.unpack(endian + 'H', tiff_data[ep : ep + 2])[0]
                if tag == 0x927C:
                    makernote_off = struct.unpack(endian + 'I', tiff_data[ep + 8 : ep + 12])[0]
                    break

        af_data_bytes = None

        if makernote_off:
            # JPEG/CR2 经典路径：IFD0 或 ExifIFD 里的 0x927C 指向 MakerNote IFD
            mn_entries = struct.unpack(endian + 'H', tiff_data[makernote_off : makernote_off + 2])[0]
            for i in range(mn_entries):
                ep = makernote_off + 2 + i * 12
                if ep + 12 > len(tiff_data): break
                tag, ftype, count = struct.unpack(endian + 'HHI', tiff_data[ep : ep + 8])
                if tag in (0x0026, 0x003C):
                    off = struct.unpack(endian + 'I', tiff_data[ep + 8 : ep + 12])[0]
                    total_bytes = count * 2 if ftype == 3 else count * 4
                    af_data_bytes = tiff_data[off : off + total_bytes]
                    break
        else:
            # 【CR3 特例】佳能 CR3 把 MakerNote 存成独立 uuid TIFF 块（无 0x927C 指针可挂）：
            # 本块 IFD0 若直接挂 AFInfo (0x0026/0x003C)，就把本块当 MakerNote 用
            e0 = _tiff_entries(tiff_data, endian, struct.unpack(endian + 'I', tiff_data[4:8])[0])
            for af_tag in (0x0026, 0x003C):
                if af_tag in e0:
                    af_data_bytes = e0[af_tag][2]
                    break

        if not af_data_bytes: return []

        shorts = [struct.unpack(endian + 'h', af_data_bytes[j:j+2])[0] for j in range(0, len(af_data_bytes), 2)]
        ushorts = [struct.unpack(endian + 'H', af_data_bytes[j:j+2])[0] for j in range(0, len(af_data_bytes), 2)]

        num_points = shorts[2]
        af_w = float(shorts[6])
        af_h = float(shorts[7])

        if num_points <= 0 or af_w <= 0 or af_h <= 0 or len(shorts) < (8 + num_points * 4):
            return []

        widths = shorts[8 : 8 + num_points]
        heights = shorts[8 + num_points : 8 + num_points * 2]
        xs = shorts[8 + num_points * 2 : 8 + num_points * 3]
        ys = shorts[8 + num_points * 3 : 8 + num_points * 4]
        mask_start = 8 + num_points * 4
        primary_idx = shorts[-1]

        in_focus_set = set()
        for k in range(num_points):
            w_idx = mask_start + (k // 16)
            if w_idx < len(ushorts):
                if ((ushorts[w_idx] >> (k % 16)) & 1) == 1:
                    in_focus_set.add(k)
        if primary_idx >= 0:
            in_focus_set.add(primary_idx)

        for k in range(num_points):
            is_f = k in in_focus_set
            if is_f:
                bw = widths[k] if widths[k] > 0 else 262.0
                bh = heights[k] if heights[k] > 0 else 262.0

                cx = (af_w / 2.0) + xs[k]
                cy = (af_h / 2.0) - ys[k]

                norm_cx = cx / af_w
                norm_cy = cy / af_h
                norm_w = bw / af_w
                norm_h = bh / af_h

                if orientation == 6:
                    rot_cx, rot_cy = 1.0 - norm_cy, norm_cx
                    rot_w, rot_h = norm_h, norm_w
                elif orientation == 8:
                    rot_cx, rot_cy = norm_cy, 1.0 - norm_cx
                    rot_w, rot_h = norm_h, norm_w
                elif orientation == 3:
                    rot_cx, rot_cy = 1.0 - norm_cx, 1.0 - norm_cy
                    rot_w, rot_h = norm_w, norm_h
                else:
                    rot_cx, rot_cy = norm_cx, norm_cy
                    rot_w, rot_h = norm_w, norm_h

                rx = max(0.0, rot_cx - rot_w / 2.0)
                ry = max(0.0, rot_cy - rot_h / 2.0)
                af_boxes.append({
                    "rect": QRectF(rx, ry, rot_w, rot_h),
                    "in_focus": is_f
                })
    except Exception:
        pass

    return af_boxes


class ThumbnailSignals(QObject):
    # 【线程安全】worker 线程严禁创建 QPixmap（GUI 线程专属，子线程碰它会随机闪退）——
    # 一律产 QImage 跨线程传递，槽函数（GUI 线程）里再转 QPixmap
    loaded = Signal(str, QImage)
    task_done = Signal(str)
    meta_loaded = Signal(str, int)   # (路径, 打星 0~5)
    provisional_used = Signal(str)   # (路径) 预热档用了 EXIF 小图/未出图，需要升级梯队补高清

class ThumbnailTask(QRunnable):
    def __init__(self, file_path: str, target_cache_dir: Path, target_size: int = 512,
                 provisional_ok: bool = False, skip_meta: bool = False):
        super().__init__()
        self.file_path = file_path
        self.target_cache_dir = target_cache_dir
        self.target_size = target_size
        self.provisional_ok = provisional_ok
        self.skip_meta = skip_meta
        self.signals = ThumbnailSignals()

    def _safe_emit(self, sig, *args):
        """安全发射器：即便宿主被销毁或 GC，绝不向外抛出任何 RuntimeError"""
        try:
            if hasattr(self, 'signals') and self.signals is not None:
                sig.emit(*args)
        except (RuntimeError, Exception):
            pass

    def run(self):
        try:
            mtime = os.path.getmtime(self.file_path)
            hash_str = f"{self.file_path}_{mtime}"
            cache_key = hashlib.md5(hash_str.encode("utf-8")).hexdigest()
            cache_file = get_thumbs_dir(self.target_cache_dir) / f"{cache_key}.jpg"

            # 1. 命中磁盘缩略图缓存：直接秒读小图，星级若已缓存则彻底零触碰原始大图
            if cache_file.exists():
                img = QImage(str(cache_file))
                if not img.isNull():
                    if not self.skip_meta:
                        self._safe_emit(self.signals.meta_loaded, self.file_path, parse_photo_rating(self.file_path))
                    self._safe_emit(self.signals.loaded, self.file_path, img)
                    return

            # 2. RAW-JPG 双格式互通直调：如果是 RAW 且有对应的 JPG，直接复用该 JPG 的缩略图，绝不重复提取！
            if is_raw_file(self.file_path):
                comp_jpg = _find_companion_jpg(Path(self.file_path))
                if comp_jpg and comp_jpg.exists():
                    try:
                        c_mt = os.path.getmtime(comp_jpg)
                        c_ck = hashlib.md5(f"{comp_jpg}_{c_mt}".encode("utf-8")).hexdigest()
                        c_cache = get_thumbs_dir(self.target_cache_dir) / f"{c_ck}.jpg"
                        # 2a. 对应 JPG 已经有缓存了，直接秒级复用并单向补齐 cache_file
                        if c_cache.exists():
                            img = QImage(str(c_cache))
                            if not img.isNull():
                                try:
                                    shutil.copyfile(str(c_cache), str(cache_file))
                                except Exception:
                                    pass
                                if not self.skip_meta:
                                    self._safe_emit(self.signals.meta_loaded, self.file_path, parse_photo_rating(self.file_path))
                                self._safe_emit(self.signals.loaded, self.file_path, img)
                                return
                        # 2b. 对应 JPG 还没生成缓存：直接解 JPG（速度比解几十兆的 RAW 快数十倍！）并双向落盘
                        reader = QImageReader(str(comp_jpg))
                        reader.setAutoTransform(True)
                        orig_sz = reader.size()
                        if orig_sz.isValid() and orig_sz.width() > 0 and orig_sz.height() > 0:
                            reader.setScaledSize(orig_sz.scaled(self.target_size, self.target_size, Qt.KeepAspectRatio))
                        img = reader.read()
                        if not img.isNull():
                            try:
                                img.save(str(cache_file), "JPG", 85)
                                if not c_cache.exists():
                                    img.save(str(c_cache), "JPG", 85)
                            except Exception:
                                pass
                            if not self.skip_meta:
                                self._safe_emit(self.signals.meta_loaded, self.file_path, parse_photo_rating(self.file_path))
                            self._safe_emit(self.signals.loaded, self.file_path, img)
                            return
                    except Exception:
                        pass

            # 3. 未命中缓存：按需预热 RAW 并读取星级
            if is_raw_file(self.file_path):
                try:
                    _raw_bundle(self.file_path, light=True)
                except Exception:
                    pass
            if not self.skip_meta:
                self._safe_emit(self.signals.meta_loaded, self.file_path, parse_photo_rating(self.file_path))

            if is_raw_file(self.file_path):
                raw_img = load_photo_qimage(self.file_path, light=True)
                img = raw_img.scaled(self.target_size, self.target_size, Qt.KeepAspectRatio, Qt.SmoothTransformation) if not raw_img.isNull() else QImage()
            elif self.provisional_ok:
                try:
                    tb, tor = extract_exif_thumb_and_orientation(self.file_path)
                    if tb:
                        timg = QImage.fromData(tb)
                        if not timg.isNull():
                            if tor == 6:
                                timg = timg.transformed(QTransform().rotate(90.0))
                            elif tor == 8:
                                timg = timg.transformed(QTransform().rotate(-90.0))
                            elif tor == 3:
                                timg = timg.transformed(QTransform().rotate(180.0))
                            timg = timg.scaled(self.target_size, self.target_size, Qt.KeepAspectRatio, Qt.FastTransformation)
                            self._safe_emit(self.signals.loaded, self.file_path, timg)
                except Exception:
                    pass
                self._safe_emit(self.signals.provisional_used, self.file_path)
                return
            elif self.file_path in _POISON_FILES:
                _crashlog(f"[thumb] 跳过黑名单文件 {self.file_path}")
                try:
                    tb, tor = extract_exif_thumb_and_orientation(self.file_path)
                    if tb:
                        timg = QImage.fromData(tb)
                        if not timg.isNull():
                            if tor == 6:
                                timg = timg.transformed(QTransform().rotate(90.0))
                            elif tor == 8:
                                timg = timg.transformed(QTransform().rotate(-90.0))
                            elif tor == 3:
                                timg = timg.transformed(QTransform().rotate(180.0))
                            self._safe_emit(self.signals.loaded, self.file_path, timg.scaled(
                                self.target_size, self.target_size, Qt.KeepAspectRatio, Qt.FastTransformation))
                except Exception:
                    pass
                return
            else:
                _crashlog(f"[thumb] JPG全量解码开始 {self.file_path}")
                reader = QImageReader(self.file_path)
                reader.setAutoTransform(True)
                orig_size = reader.size()
                if orig_size.isValid() and orig_size.width() > 0 and orig_size.height() > 0:
                    scaled_size = orig_size.scaled(self.target_size, self.target_size, Qt.KeepAspectRatio)
                    reader.setScaledSize(scaled_size)
                img = reader.read()
                _crashlog(f"[thumb] JPG全量解码完成 {self.file_path} null={img.isNull()}")

            if not img.isNull():
                try:
                    img.save(str(cache_file), "JPG", 85)
                except Exception:
                    pass
                self._safe_emit(self.signals.loaded, self.file_path, img)
        except Exception:
            pass
        finally:
            self._safe_emit(self.signals.task_done, self.file_path)

class FolderCoverTask(QRunnable):
    """后台极速抽取子文件夹【日期最早的第 1 张】作为封面（迁移缓存也在后台跑，绝不卡主线程）"""

    def __init__(self, folder_path: str, folder_cache_dir: Path, target_size: int = 512):
        super().__init__()
        self.folder_path = folder_path
        self.folder_cache_dir = folder_cache_dir
        self.target_size = target_size
        self.signals = ThumbnailSignals()

    def _safe_emit(self, sig, *args):
        try:
            if hasattr(self, "signals") and self.signals is not None:
                sig.emit(*args)
        except Exception:
            pass

    def run(self):
        try:
            migrate_legacy_cache(self.folder_cache_dir)
            thumbs_dir = get_thumbs_dir(self.folder_cache_dir)

            p_dir = Path(self.folder_path)

            # 只 stat 1 层挑日期最早的那一张；严格优先 JPG，只有纯 RAW 目录才退回 RAW
            earliest_jpg_fp = None
            earliest_jpg_ts = float("inf")
            earliest_jpg_mt = 0.0
            earliest_raw_fp = None
            earliest_raw_ts = float("inf")
            earliest_raw_mt = 0.0

            for entry in p_dir.iterdir():
                if not entry.is_file():
                    continue
                ext_low = entry.suffix.lower()
                if ext_low in VALID_IMAGE_EXTS:
                    try:
                        st = entry.stat()
                        ts = min(st.st_ctime, st.st_mtime)
                        if ts < earliest_jpg_ts:
                            earliest_jpg_ts = ts
                            earliest_jpg_mt = st.st_mtime
                            earliest_jpg_fp = str(entry)
                    except OSError:
                        continue
                elif ext_low in RAW_IMAGE_EXTS and earliest_jpg_fp is None:
                    try:
                        st = entry.stat()
                        ts = min(st.st_ctime, st.st_mtime)
                        if ts < earliest_raw_ts:
                            earliest_raw_ts = ts
                            earliest_raw_mt = st.st_mtime
                            earliest_raw_fp = str(entry)
                    except OSError:
                        continue

            if earliest_jpg_fp is not None:
                earliest_fp = earliest_jpg_fp
                earliest_mt = earliest_jpg_mt
            else:
                earliest_fp = earliest_raw_fp
                earliest_mt = earliest_raw_mt

            cover_jpg = thumbs_dir / "_folder_cover.jpg"
            empty_flag = thumbs_dir / "_folder_cover.empty"

            if not earliest_fp:
                try:
                    empty_flag.write_text(str(os.path.getmtime(self.folder_path)), encoding="utf-8")
                except Exception:
                    pass
                return

            if empty_flag.exists():
                try:
                    empty_flag.unlink()
                except Exception:
                    pass

            ck = hashlib.md5(f"{earliest_fp}_{earliest_mt}".encode("utf-8")).hexdigest()
            cache_file = thumbs_dir / f"{ck}.jpg"
            if cache_file.exists():
                img = QImage(str(cache_file))
                if not img.isNull():
                    try:
                        if not cover_jpg.exists():
                            img.save(str(cover_jpg), "JPG", 85)
                    except Exception:
                        pass
                    self._safe_emit(self.signals.loaded, self.folder_path, img)
                    return

            if is_raw_file(earliest_fp):
                raw_img = load_photo_qimage(earliest_fp, light=True)
                img = raw_img.scaled(self.target_size, self.target_size, Qt.KeepAspectRatio, Qt.SmoothTransformation) if not raw_img.isNull() else QImage()
            else:
                reader = QImageReader(earliest_fp)
                reader.setAutoTransform(True)
                orig_sz = reader.size()
                if orig_sz.isValid() and orig_sz.width() > 0 and orig_sz.height() > 0:
                    reader.setScaledSize(orig_sz.scaled(self.target_size, self.target_size, Qt.KeepAspectRatio))
                img = reader.read()

            if not img.isNull():
                try:
                    img.save(str(cache_file), "JPG", 85)
                    img.save(str(cover_jpg), "JPG", 85)
                except Exception:
                    pass
                self._safe_emit(self.signals.loaded, self.folder_path, img)
        except Exception:
            pass
        finally:
            self._safe_emit(self.signals.task_done, self.folder_path)

class PhotoListModel(QAbstractListModel):
    ROLE_IS_DIR = Qt.UserRole + 1

    def __init__(self):
        super().__init__()
        self.items = []

    def rowCount(self, parent=QModelIndex()):
        return len(self.items)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self.items)):
            return None
        path, is_dir = self.items[index.row()]
        if role == Qt.UserRole:
            return path
        elif role == self.ROLE_IS_DIR:
            return is_dir
        elif role == Qt.DisplayRole:
            return Path(path).name
        return None

    def set_items(self, item_tuples):
        self.beginResetModel()
        self.items = list(item_tuples)
        self.endResetModel()

    def set_photos(self, photo_paths):
        self.set_items([(p, False) for p in photo_paths])

    def get_item(self, row: int):
        if 0 <= row < len(self.items):
            return self.items[row]
        return "", False

class AdvancedCardDelegate(QStyledItemDelegate):
    def __init__(self, parent=None, is_darkroom=False, cull_mode="reject"):
        super().__init__(parent)
        self.is_darkroom = is_darkroom
        self.cull_mode = cull_mode
        self.card_size = QSize(220, 250)
        self.thumb_cache = {}
        self.ratings = {}
        self.offset_x = 0  # 动态对称居中偏移量
        
        self.is_selection_mode = False
        self.selected_set = set()
        self.hidden_set = set()
        self.is_remove_mode = False
        self.remove_set = set()
        self.is_trash_view = False  # 是否处于暗房废片篓视图
        self.burst_groups = {}      # 封面路径 -> 连拍组全部路径列表
        self.cut_set = set()        # 已剪切待移动的文件集合（半透明提示）
        self.categories = {}
        self.darkroom_tags = {}         # file_path -> [tag_name, ...]
        self.darkroom_tag_colors = {}   # tag_name -> "#RRGGBB"
        self.darkroom_tag_order = []    # 权重从高到低的标签名列表

    def set_card_size(self, size: QSize):
        self.card_size = size

    def clear_cache(self):
        self.thumb_cache.clear()

    def sizeHint(self, option, index):
        return self.card_size

    def paint(self, painter: QPainter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)

        # 加上 offset_x，整排卡片向右平移居中，彻底消除右侧大黑块！
        rect = option.rect.adjusted(4 + self.offset_x, 4, -4 + self.offset_x, -4)
        file_path = index.data(Qt.UserRole)
        file_name = index.data(Qt.DisplayRole)
        is_dir = bool(index.data(PhotoListModel.ROLE_IS_DIR))

        is_item_selected = bool(option.state & QStyle.State_Selected)
        is_hover = bool(option.state & QStyle.State_MouseOver)
        is_checked = (file_path in self.selected_set) and not is_dir
        is_hidden = (file_path in self.hidden_set) and not is_dir

        card_bg = QColor("#1e1e24")
        border_color = QColor("#27272a")

        if is_item_selected:
            card_bg = QColor("#172554")
            border_color = QColor("#38bdf8")
        elif is_checked:
            card_bg = QColor("#1e293b")
            border_color = QColor("#0284c7")
        elif is_hover:
            border_color = QColor("#52525b")

        if is_hidden:
            card_bg = QColor("#121215")
            border_color = QColor("#222226")

        painter.setBrush(QBrush(card_bg))
        painter.setPen(QPen(border_color, 1.8 if (is_item_selected or is_checked) else 1.0))
        burst_list = self.burst_groups.get(file_path) if not is_dir else None
        is_burst_stack = bool(burst_list and len(burst_list) > 1)
        is_cut = (file_path in self.cut_set) or (is_burst_stack and any(p in self.cut_set for p in burst_list))
        if is_cut:
            painter.setOpacity(0.42)

        label_height = 28
        img_rect = QRect(rect.left() + 6, rect.top() + 6, rect.width() - 12, rect.height() - label_height - 10)

        painter.setBrush(QBrush(card_bg))
        painter.setPen(QPen(border_color, 1.8 if (is_item_selected or is_checked) else 1.0))
        painter.drawRoundedRect(rect, 8, 8)

        if is_burst_stack:
            max_sw = int(img_rect.width() * 0.82)
            max_sh = int(img_rect.height() * 0.82)
            cx_img, cy_img = img_rect.center().x(), img_rect.center().y()

            stack_specs = [
                (2, -7.5, QPointF(-4, 2), False),
                (1, 6.0, QPointF(4, 1), False),
                (0, -1.0, QPointF(0, 0), True),
            ]
            for b_idx, angle, shift_pt, is_top in stack_specs:
                if b_idx >= len(burst_list):
                    continue
                bp = burst_list[b_idx]
                pix = self.thumb_cache.get(bp)
                if pix and not pix.isNull():
                    sc = min(max_sw / float(max(1, pix.width())), max_sh / float(max(1, pix.height())))
                    pw, ph = pix.width() * sc, pix.height() * sc
                else:
                    pw, ph = float(max_sw), float(max_sh)

                painter.save()
                painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
                painter.translate(cx_img + shift_pt.x(), cy_img + shift_pt.y())
                painter.rotate(angle)

                photo_r = QRectF(-pw / 2.0, -ph / 2.0, pw, ph)

                # 实体落影
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(0, 0, 0, 150))
                painter.drawRoundedRect(photo_r.adjusted(-1, 2, 4, 6), 4, 4)

                if pix and not pix.isNull():
                    painter.drawPixmap(photo_r, pix, QRectF(pix.rect()))
                else:
                    painter.fillRect(photo_r, QColor("#18181c"))

                if not is_top:
                    painter.fillRect(photo_r, QColor(0, 0, 0, 75))
                elif is_hidden:
                    painter.fillRect(photo_r, QColor(0, 0, 0, 160))

                # 暗黑极客微边框（顶层选中亮蓝，平常深灰细线）
                b_col = QColor("#38bdf8") if (is_top and (is_checked or is_item_selected)) else QColor("#3f3f46")
                painter.setPen(QPen(b_col, 1.8 if (is_top and is_checked) else 1.0))
                painter.setBrush(Qt.NoBrush)
                painter.drawRect(photo_r)

                painter.restore()
        else:

            #painter.setBrush(QBrush(card_bg))
            #painter.setPen(QPen(border_color, 1.8 if (is_item_selected or is_checked) else 1.0))
            #painter.drawRoundedRect(rect, 8, 8)

            if is_dir:
                # Win11 夹层文件夹图标：后盖深黄 -> 中间照片露半截 -> 前盖亮黄折页
                fw = min(img_rect.width() - 16, int(img_rect.height() * 1.15))
                fh = int(fw * 0.80)
                fx = img_rect.left() + (img_rect.width() - fw) / 2.0
                fy = img_rect.top() + (img_rect.height() - fh) / 2.0
                r_rad = max(5.0, fw * 0.06)
                tab_h = fh * 0.13
                tab_w = fw * 0.36

                # 1. 后层文件夹背板（含左上角小耳朵）
                back_path = QPainterPath()
                back_path.moveTo(fx, fy + r_rad)
                back_path.quadTo(fx, fy, fx + r_rad, fy)
                back_path.lineTo(fx + tab_w, fy)
                back_path.lineTo(fx + tab_w + tab_h * 0.9, fy + tab_h)
                back_path.lineTo(fx + fw - r_rad, fy + tab_h)
                back_path.quadTo(fx + fw, fy + tab_h, fx + fw, fy + tab_h + r_rad)
                back_path.lineTo(fx + fw, fy + fh - r_rad)
                back_path.quadTo(fx + fw, fy + fh, fx + fw - r_rad, fy + fh)
                back_path.lineTo(fx + r_rad, fy + fh)
                back_path.quadTo(fx, fy + fh, fx, fy + fh - r_rad)
                back_path.closeSubpath()

                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor("#e5a922"))
                painter.drawPath(back_path)

                # 2. 中间夹层：最早日期的照片缩略图
                if file_path in self.thumb_cache:
                    pix = self.thumb_cache[file_path]
                    inset_x = fw * 0.045
                    photo_r = QRectF(
                        fx + inset_x,
                        fy + tab_h + fh * 0.05,
                        fw - inset_x * 2,
                        fh * 0.65,
                    )
                    clip_p = QPainterPath()
                    clip_p.addRoundedRect(photo_r, 4, 4)
                    painter.save()
                    painter.setClipPath(clip_p)
                    scaled_pix = pix.scaled(photo_r.size().toSize(), Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
                    sx = (scaled_pix.width() - int(photo_r.width())) // 2
                    sy = (scaled_pix.height() - int(photo_r.height())) // 2
                    painter.drawPixmap(photo_r.topLeft(), scaled_pix, QRectF(sx, sy, photo_r.width(), photo_r.height()))
                    painter.restore()

                # 3. 前层亮黄折页盖板（盖住照片下半截）
                flap_top = fy + fh * 0.48
                dip_y = flap_top + fh * 0.075
                front_path = QPainterPath()
                front_path.moveTo(fx, dip_y + r_rad)
                front_path.quadTo(fx, dip_y, fx + r_rad, dip_y)
                front_path.lineTo(fx + fw * 0.34, dip_y)
                front_path.lineTo(fx + fw * 0.43, flap_top)
                front_path.lineTo(fx + fw - r_rad, flap_top)
                front_path.quadTo(fx + fw, flap_top, fx + fw, flap_top + r_rad)
                front_path.lineTo(fx + fw, fy + fh - r_rad)
                front_path.quadTo(fx + fw, fy + fh, fx + fw - r_rad, fy + fh)
                front_path.lineTo(fx + r_rad, fy + fh)
                front_path.quadTo(fx, fy + fh, fx, fy + fh - r_rad)
                front_path.closeSubpath()

                painter.setPen(QPen(QColor("#fef08a"), 1.0))
                painter.setBrush(QColor("#fcd34d"))
                painter.drawPath(front_path)
            else:
                if file_path in self.thumb_cache:
                    pix = self.thumb_cache[file_path]
                    scaled_pix = pix.scaled(img_rect.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
                    x_offset = img_rect.left() + (img_rect.width() - scaled_pix.width()) // 2
                    y_offset = img_rect.top() + (img_rect.height() - scaled_pix.height()) // 2
                    painter.drawPixmap(x_offset, y_offset, scaled_pix)
                    if is_hidden:
                        painter.fillRect(img_rect, QColor(0, 0, 0, 160))
                else:
                    painter.setBrush(QBrush(QColor("#141417")))
                    painter.setPen(Qt.NoPen)
                    painter.drawRoundedRect(img_rect, 6, 6)
            # 废片篓模式：右上角绘制专属高亮绿色「↩ 恢复」按钮
            if self.is_darkroom and self.is_trash_view:
                rst_rect = QRect(rect.right() - 58, rect.top() + 8, 50, 22)
                painter.setBrush(QColor(16, 185, 129, 45))
                painter.setPen(QPen(QColor("#10b981"), 1.2))
                painter.drawRoundedRect(rst_rect, 4, 4)
                painter.setFont(QFont("Segoe UI", 9, QFont.Bold))
                painter.setPen(QColor("#10b981"))
                painter.drawText(rst_rect, Qt.AlignCenter, "↩ 恢复")

            # 【机内打星徽标】金色 ★ 角标
            rating_val = self.ratings.get(file_path, 0)
            if rating_val > 0 and not self.is_trash_view:
                star_text = "★" * rating_val
                star_font = QFont("Segoe UI", 9, QFont.Bold)
                painter.setFont(star_font)
                fm = QFontMetrics(star_font)
                tw = fm.horizontalAdvance(star_text) + 10
                shift = 26 if (self.is_darkroom and not self.is_remove_mode) else 0
                badge_rect = QRect(rect.right() - tw - 8 - shift, rect.top() + 10, tw, 20)
                painter.setBrush(QColor(0, 0, 0, 170))
                painter.setPen(QPen(QColor("#fbbf24"), 1.2))
                painter.drawRoundedRect(badge_rect, 4, 4)
                painter.setPen(QColor("#fbbf24"))
                painter.drawText(badge_rect, Qt.AlignCenter, star_text)

            if self.is_selection_mode:
                box_rect = QRect(rect.left() + 10, rect.top() + 10, 20, 20)
                painter.setPen(QPen(QColor("#0284c7" if is_checked else "#71717a"), 1.8))
                painter.setBrush(QColor("#0284c7" if is_checked else "#202024"))
                painter.drawRoundedRect(box_rect, 4, 4)
                if is_checked:
                    painter.setPen(QPen(QColor("#ffffff"), 2.0))
                    painter.drawLine(box_rect.left() + 4, box_rect.top() + 10, box_rect.left() + 8, box_rect.top() + 15)
                    painter.drawLine(box_rect.left() + 8, box_rect.top() + 15, box_rect.left() + 15, box_rect.top() + 5)
            elif self.is_remove_mode and not self.is_trash_view:
                is_marked_remove = file_path in self.remove_set
                if is_marked_remove:
                    painter.setBrush(QColor(239, 68, 68, 55))
                    painter.setPen(QPen(QColor("#ef4444"), 2.0))
                    painter.drawRoundedRect(rect, 8, 8)
                del_rect = QRect(rect.left() + 10, rect.top() + 10, 22, 22)
                painter.setBrush(QColor("#ef4444") if is_marked_remove else QColor(0, 0, 0, 170))
                painter.setPen(QPen(QColor("#ef4444" if is_marked_remove else "#fca5a5"), 1.2))
                painter.drawRoundedRect(del_rect, 4, 4)
                painter.setPen(QPen(QColor("#ffffff"), 2.0) if is_marked_remove else QPen(QColor("#fca5a5"), 1.6))
                painter.drawLine(del_rect.left() + 5, del_rect.top() + 5, del_rect.right() - 5, del_rect.bottom() - 5)
                painter.drawLine(del_rect.right() - 5, del_rect.top() + 5, del_rect.left() + 5, del_rect.bottom() - 5)

            if self.is_darkroom and not self.is_remove_mode and not self.is_trash_view:
                eye_rect = QRect(rect.right() - 28, rect.top() + 10, 20, 20)
                painter.setBrush(QColor(0, 0, 0, 170))
                
                if self.cull_mode == "pick":
                    btn_col = "#38bdf8" if is_hidden else "#facc15"
                    btn_char = "＋" if is_hidden else "★"
                else:
                    btn_col = "#ef4444" if is_hidden else "#38bdf8"
                    btn_char = "✕" if is_hidden else "👁"

                painter.setPen(QPen(QColor(btn_col), 1.2))
                painter.drawRoundedRect(eye_rect, 4, 4)
                painter.setFont(QFont("Segoe UI", 9, QFont.Bold))
                painter.setPen(QColor(btn_col))
                painter.drawText(eye_rect, Qt.AlignCenter, btn_char)

            if self.is_darkroom and not self.is_remove_mode:
                eye_rect = QRect(rect.right() - 28, rect.top() + 10, 20, 20)
                painter.setBrush(QColor(0, 0, 0, 170))
                
                if self.cull_mode == "pick":
                    btn_col = "#38bdf8" if is_hidden else "#facc15"
                    btn_char = "＋" if is_hidden else "★"
                else:
                    btn_col = "#ef4444" if is_hidden else "#38bdf8"
                    btn_char = "✕" if is_hidden else "👁"

                painter.setPen(QPen(QColor(btn_col), 1.2))
                painter.drawRoundedRect(eye_rect, 4, 4)
                painter.setFont(QFont("Segoe UI", 9, QFont.Bold))
                painter.setPen(QColor(btn_col))
                painter.drawText(eye_rect, Qt.AlignCenter, btn_char)

        if is_burst_stack:
            sel_in_stack = sum(1 for p in burst_list if p in self.selected_set)
            if sel_in_stack == len(burst_list):
                sel_tag = f" · ✓全选({sel_in_stack})"
            elif sel_in_stack > 0:
                sel_tag = f" · ✓{sel_in_stack}/{len(burst_list)}"
            else:
                sel_tag = ""
            b_txt = f"⚡ {len(burst_list)}连拍{sel_tag}"
            b_font = QFont("Segoe UI", 8, QFont.Bold)
            painter.setFont(b_font)
            b_w = QFontMetrics(b_font).horizontalAdvance(b_txt) + 12
            b_rect = QRect(rect.right() - b_w - 8, rect.bottom() - label_height - 26, b_w, 20)
            painter.setBrush(QColor(12, 74, 110, 225) if sel_in_stack > 0 else QColor(15, 15, 20, 220))
            painter.setPen(QPen(QColor("#38bdf8"), 1.2))
            painter.drawRoundedRect(b_rect, 4, 4)
            painter.setPen(QColor("#e0f2fe"))
            painter.drawText(b_rect, Qt.AlignCenter, b_txt)
            painter.setOpacity(1.0)

        if self.is_darkroom and not self.is_trash_view and not is_dir:
            raw_tags = self.darkroom_tags.get(file_path, [])
            if raw_tags:
                order_idx = {name: i for i, name in enumerate(self.darkroom_tag_order)}
                sorted_tags = sorted(raw_tags, key=lambda n: order_idx.get(n, 9999))
                top_tag = sorted_tags[0]
                extra_cnt = len(sorted_tags) - 1

                t_font = QFont("Segoe UI", 8, QFont.Bold)
                painter.setFont(t_font)
                fm_t = QFontMetrics(t_font)

                cur_x = img_rect.left() + 4
                max_x = img_rect.right() - 4
                y_pill = img_rect.bottom() - 22

                extra_w = (fm_t.horizontalAdvance(f"+{extra_cnt}") + 10) if extra_cnt > 0 else 0
                avail_top_w = max(32, max_x - cur_x - (extra_w + 4 if extra_cnt > 0 else 0))

                col_hex = self.darkroom_tag_colors.get(top_tag, "#38bdf8")
                t_col = QColor(col_hex)
                full_top_w = fm_t.horizontalAdvance(top_tag) + 18
                top_w = min(full_top_w, avail_top_w)

                p_rect = QRect(cur_x, y_pill, top_w, 18)
                painter.setBrush(QColor(14, 14, 18, 220))
                painter.setPen(QPen(t_col, 1.1))
                painter.drawRoundedRect(p_rect, 4, 4)
                painter.setPen(Qt.NoPen)
                painter.setBrush(t_col)
                painter.drawEllipse(cur_x + 5, y_pill + 6, 6, 6)
                painter.setPen(QColor("#f4f4f5"))
                elided_t = fm_t.elidedText(top_tag, Qt.ElideRight, max(8, top_w - 16))
                painter.drawText(QRect(cur_x + 13, y_pill, top_w - 16, 18), Qt.AlignVCenter | Qt.AlignLeft, elided_t)

                if extra_cnt > 0:
                    plus_x = cur_x + top_w + 3
                    m_rect = QRect(plus_x, y_pill, extra_w, 18)
                    painter.setBrush(QColor(15, 15, 20, 220))
                    painter.setPen(QPen(QColor("#52525b"), 1.0))
                    painter.drawRoundedRect(m_rect, 4, 4)
                    painter.setPen(QColor("#a1a1aa"))
                    painter.drawText(m_rect, Qt.AlignCenter, f"+{extra_cnt}")

        cat_label = self.categories.get(file_path, "") if not is_dir else ""
        if cat_label and not is_burst_stack:
            c_font = QFont("Segoe UI", 8, QFont.Bold)
            painter.setFont(c_font)
            cw = QFontMetrics(c_font).horizontalAdvance(cat_label) + 10
            c_rect = QRect(img_rect.left() + 4, img_rect.bottom() - 22, cw, 18)
            painter.setBrush(QColor(15, 15, 20, 200))
            painter.setPen(QPen(QColor("#3f3f46"), 1.0))
            painter.drawRoundedRect(c_rect, 4, 4)
            painter.setPen(QColor("#a5f3fc"))
            painter.drawText(c_rect, Qt.AlignCenter, cat_label)
        
        text_rect = QRect(rect.left() + 8, rect.bottom() - label_height, rect.width() - 16, label_height)
        if is_dir:
            name_color = "#f59e0b" if is_hover else "#e4e4e7"
        else:
            name_color = "#52525b" if is_hidden else ("#f4f4f5" if is_item_selected else "#a1a1aa")
            
        painter.setPen(QColor(name_color))
        font = QFont("Segoe UI", 9)
        font.setBold(is_dir or is_item_selected or is_checked)
        painter.setFont(font)
        metrics = QFontMetrics(font)
        elided_text = metrics.elidedText(file_name, Qt.ElideMiddle, text_rect.width())
        painter.drawText(text_rect, Qt.AlignVCenter | Qt.AlignHCenter, elided_text)

        painter.restore()

class AdvancedGalleryView(QListView):
    sig_zoom_requested = Signal(int)
    sig_selection_state_changed = Signal()
    sig_card_badge_clicked = Signal(str, str)
    sig_burst_right_clicked = Signal(str, QRect)

    def update_scroll_step(self, step: int):
        self.verticalScrollBar().setSingleStep(max(15, min(250, step)))

    def __init__(self, parent=None, is_darkroom=False, cull_mode="reject"):
        super().__init__(parent)
        self.is_darkroom = is_darkroom
        self.cull_mode = cull_mode
        self.setViewMode(QListView.IconMode)
        self.setResizeMode(QListView.Adjust)
        self.setUniformItemSizes(True)
        self.setMovement(QListView.Static)
        self.setSpacing(6)
        self.setWordWrap(False)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setStyleSheet("QListView { background-color: #121214; border: none; padding: 6px; outline: none; }")

        self.delegate = AdvancedCardDelegate(self, is_darkroom=is_darkroom, cull_mode=cull_mode)
        self.setItemDelegate(self.delegate)
        self.base_card_width = 220
        self.last_clicked_row = -1
        # 读取滚轮像素步长，消除动一下就崩飞的阶梯感
        settings = QSettings("AnicropGeeks", "AnicropStudio")
        step_val = int(settings.value("mouse_scroll_step", 60))
        self.verticalScrollBar().setSingleStep(step_val)

        # 连续缩放锚点会话状态（防止列数重排导致基点中途切换抖动）
        self._zoom_anchor_row = -1
        self._zoom_anchor_path = None
        self._zoom_anchor_y_vp = None
        self._zoom_anchor_is_selected = False
        self._zoom_anchor_ts = 0.0
        self._is_zoom_anchoring = False
        self.verticalScrollBar().valueChanged.connect(self._on_scrollbar_moved_for_anchor)

    def _clear_zoom_anchor(self):
        self._zoom_anchor_row = -1
        self._zoom_anchor_path = None
        self._zoom_anchor_y_vp = None
        self._zoom_anchor_is_selected = False
        self._zoom_anchor_ts = 0.0

    def _on_scrollbar_moved_for_anchor(self, _value: int):
        if not getattr(self, "_is_zoom_anchoring", False):
            self._clear_zoom_anchor()

    def _find_center_card_index(self) -> QModelIndex:
        vp = self.viewport()
        vp_rect = vp.rect()
        if vp_rect.isEmpty():
            return QModelIndex()
        vp_center = vp_rect.center()
        center_idx = self.indexAt(vp_center)
        if center_idx.isValid():
            return center_idx

        best_dist = float("inf")
        best_idx = QModelIndex()
        for dy in (0, -24, 24, -48, 48, -80, 80):
            for dx in (0, -24, 24, -60, 60, -100, 100):
                pt = QPoint(
                    max(0, min(vp.width() - 1, vp_center.x() + dx)),
                    max(0, min(vp.height() - 1, vp_center.y() + dy)),
                )
                cand = self.indexAt(pt)
                if cand.isValid():
                    r = self.visualRect(cand)
                    if r.isValid():
                        d = math.hypot(r.center().x() - vp_center.x(), r.center().y() - vp_center.y())
                        if d < best_dist:
                            best_dist = d
                            best_idx = cand
            if best_idx.isValid() and best_dist <= max(vp.width(), vp.height()) * 0.25:
                break
        return best_idx

    def _is_selected_near_anchor(self, sel_idx: QModelIndex, center_idx: QModelIndex) -> bool:
        if not sel_idx.isValid():
            return False
        vp_rect = self.viewport().rect()
        if vp_rect.isEmpty():
            return False
        sel_rect = self.visualRect(sel_idx)
        if not sel_rect.isValid():
            return False
        if not sel_rect.intersects(vp_rect):
            return False

        # 以纵向距离为主（列数重排会改变横向位置，不能因此丢掉同排选中图）
        ref_y = vp_rect.center().y()
        if center_idx.isValid():
            c_rect = self.visualRect(center_idx)
            if c_rect.isValid():
                ref_y = c_rect.center().y()

        vertical_tol = max(self.base_card_width * 1.45, vp_rect.height() * 0.45)
        return abs(sel_rect.center().y() - ref_y) <= vertical_tol

    def _pick_zoom_anchor_index(self) -> tuple[QModelIndex, bool, bool]:
        """返回 (锚点索引, 是否为选中图, 是否复用连续滚动锁定)"""
        now = time.monotonic()
        is_continuous = (now - self._zoom_anchor_ts) <= 0.45
        model = self.model()
        cur_idx = self.currentIndex()

        # 检查上一次连续滚动锁定的锚点是否仍有效
        locked_idx = QModelIndex()
        if is_continuous and model is not None and 0 <= self._zoom_anchor_row < model.rowCount():
            cand = model.index(self._zoom_anchor_row, 0)
            if cand.isValid() and cand.data(Qt.UserRole) == self._zoom_anchor_path:
                locked_idx = cand

        if locked_idx.isValid():
            # 1) 本来锁的就是当前选中图 -> 全程死锁不动，彻底防列重排抖动
            if self._zoom_anchor_is_selected and cur_idx.isValid() and cur_idx.row() == locked_idx.row():
                return locked_idx, True, True
            # 2) 本来锁的是中心图 -> 若连续滚动期间选中图就在基点附近，优先切过去并锁死选中图
            if cur_idx.isValid() and self._is_selected_near_anchor(cur_idx, locked_idx):
                return cur_idx, True, (cur_idx.row() == locked_idx.row())
            return locked_idx, self._zoom_anchor_is_selected, True

        # 非连续滚动（新一轮缩放起手）：先看选中图是否在中心附近
        center_idx = self._find_center_card_index()
        if cur_idx.isValid() and (not center_idx.isValid() or self._is_selected_near_anchor(cur_idx, center_idx)):
            return cur_idx, True, False
        return center_idx, False, False

    def set_base_card_width(self, width: int):
        new_width = max(130, min(420, width))
        if new_width == self.base_card_width:
            self.recalculate_grid()
            return

        anchor_idx, is_sel_anchor, reuse_locked_y = self._pick_zoom_anchor_index()
        anchor_y_in_vp = None
        if anchor_idx.isValid():
            if reuse_locked_y and self._zoom_anchor_y_vp is not None:
                anchor_y_in_vp = self._zoom_anchor_y_vp
            else:
                old_rect = self.visualRect(anchor_idx)
                if old_rect.isValid():
                    anchor_y_in_vp = old_rect.center().y()

        self.base_card_width = new_width
        self.recalculate_grid()

        if anchor_idx.isValid() and anchor_y_in_vp is not None:
            self._zoom_anchor_row = anchor_idx.row()
            self._zoom_anchor_path = anchor_idx.data(Qt.UserRole)
            self._zoom_anchor_y_vp = anchor_y_in_vp
            self._zoom_anchor_is_selected = is_sel_anchor
            self._zoom_anchor_ts = time.monotonic()

            self.executeDelayedItemsLayout()
            new_rect = self.visualRect(anchor_idx)
            if new_rect.isValid():
                bar = self.verticalScrollBar()
                delta_y = new_rect.center().y() - anchor_y_in_vp
                target_val = max(bar.minimum(), min(bar.maximum(), int(round(bar.value() + delta_y))))
                self._is_zoom_anchoring = True
                try:
                    bar.setValue(target_val)
                finally:
                    self._is_zoom_anchoring = False
            self.viewport().update()
        else:
            self._clear_zoom_anchor()

    def wheelEvent(self, event: QWheelEvent):
        # 主界面相册列表：Ctrl+滚轮缩放卡片大小，普通滚轮正常上下滚动相册
        if event.modifiers() & Qt.ControlModifier:
            delta = event.angleDelta().y()
            step = 15 if delta > 0 else -15
            self.sig_zoom_requested.emit(step)
            event.accept()
        else:
            self._clear_zoom_anchor()
            super().wheelEvent(event)

    def mousePressEvent(self, event: QMouseEvent):
        if event.button() == Qt.RightButton:
            idx = self.indexAt(event.pos())
            if idx.isValid() and not bool(idx.data(PhotoListModel.ROLE_IS_DIR)):
                fp = idx.data(Qt.UserRole)
                if fp in self.delegate.burst_groups and len(self.delegate.burst_groups[fp]) > 1:
                    vr = self.visualRect(idx)
                    self.sig_burst_right_clicked.emit(fp, vr)
                    event.accept()
                    return
                
        if event.button() == Qt.LeftButton:
            idx = self.indexAt(event.pos())
            is_dir = bool(idx.data(PhotoListModel.ROLE_IS_DIR)) if idx.isValid() else False

            # 废片篓模式下：点击卡片或点击右上角「↩ 恢复」按钮直接触发恢复
            if idx.isValid() and self.is_darkroom and self.delegate.is_trash_view and not is_dir:
                file_path = idx.data(Qt.UserRole)
                item_rect = self.visualRect(idx)
                rel_x = event.pos().x() - item_rect.left()
                rel_y = event.pos().y() - item_rect.top()
                if (rel_x >= item_rect.width() - 65 and rel_y <= 36) or (event.modifiers() & Qt.ControlModifier):
                    self.sig_card_badge_clicked.emit(file_path, "restore_from_trash")
                    event.accept()
                    return

            if idx.isValid() and self.is_darkroom and self.delegate.is_remove_mode and not is_dir:
                cur_row = idx.row()
                file_path = idx.data(Qt.UserRole)
                rset = self.delegate.remove_set
                # 【快选打标】点击=切换待移出标记；Shift+点击=范围批量标记；不会立即剔除，点「完成移出」才生效
                if (event.modifiers() & Qt.ShiftModifier) and self.last_clicked_row != -1:
                    start_r = min(self.last_clicked_row, cur_row)
                    end_r = max(self.last_clicked_row, cur_row)
                    model = self.model()
                    for r in range(start_r, end_r + 1):
                        p, r_is_dir = model.get_item(r)
                        if p and not r_is_dir:
                            rset.add(p)
                else:
                    targets = self.delegate.burst_groups.get(file_path, [file_path])
                    if file_path in rset:
                        rset.difference_update(targets)
                    else:
                        rset.update(targets)
                    self.last_clicked_row = cur_row
                self.sig_selection_state_changed.emit()
                self.viewport().update()
                event.accept()
                return

            if idx.isValid() and self.is_darkroom and not is_dir and not self.delegate.is_remove_mode:
                item_rect = self.visualRect(idx)
                rel_x = event.pos().x() - item_rect.left()
                rel_y = event.pos().y() - item_rect.top()
                if (rel_x >= item_rect.width() - 36) and rel_y <= 36:
                    file_path = idx.data(Qt.UserRole)
                    if file_path in self.delegate.hidden_set:
                        self.delegate.hidden_set.remove(file_path)
                    else:
                        self.delegate.hidden_set.add(file_path)
                    self.sig_selection_state_changed.emit()
                    self.viewport().update()
                    event.accept()
                    return

            if self.delegate.is_selection_mode and idx.isValid() and not is_dir:
                cur_row = idx.row()
                modifiers = event.modifiers()
                file_path = idx.data(Qt.UserRole)
                targets = self.delegate.burst_groups.get(file_path, [file_path])

                # 1. Shift + 连选：区间内所有连拍组全量吃入
                if (modifiers & Qt.ShiftModifier) and self.last_clicked_row != -1:
                    start_r = min(self.last_clicked_row, cur_row)
                    end_r = max(self.last_clicked_row, cur_row)
                    model = self.model()
                    for r in range(start_r, end_r + 1):
                        p, r_is_dir = model.get_item(r)
                        if p and not r_is_dir:
                            sub_targets = self.delegate.burst_groups.get(p, [p])
                            self.delegate.selected_set.update(sub_targets)
                    self.last_clicked_row = cur_row
                    self.sig_selection_state_changed.emit()
                    self.viewport().update()
                    event.accept()
                    return

                # 2. 普通点击 / Ctrl+点击：点卡片任意位置，整组连拍当成 1 张全选 / 全取消
                if file_path in self.delegate.selected_set:
                    self.delegate.selected_set.difference_update(targets)
                else:
                    self.delegate.selected_set.update(targets)

                self.last_clicked_row = cur_row
                self.sig_selection_state_changed.emit()
                self.viewport().update()
                event.accept()
                return

        super().mousePressEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.recalculate_grid()

    def recalculate_grid(self):
        view_width = self.viewport().width() - 12
        if view_width <= 0:
            return

        spacing = self.spacing()
        actual_width = max(120, min(view_width, self.base_card_width))
        actual_height = int(actual_width * 1.18)

        # 确保网格水平居中对齐（Qt6 标准属性，绝对不触发几何死循环崩溃）
        self.setWordWrap(False)
        
        new_size = QSize(actual_width, actual_height)
        self.setGridSize(QSize(actual_width + spacing, actual_height + spacing))
        self.delegate.set_card_size(new_size)

class FilmstripDelegate(QStyledItemDelegate):
    def __init__(self, parent=None, thumb_cache=None):
        super().__init__(parent)
        self.thumb_cache = thumb_cache if thumb_cache is not None else {}
        self.item_size = QSize(46, 50)

    def sizeHint(self, option, index):
        return self.item_size

    def paint(self, painter: QPainter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)

        rect = option.rect.adjusted(2, 3, -2, -3)
        file_path = index.data(Qt.UserRole)
        is_selected = bool(option.state & QStyle.State_Selected)

        if file_path in self.thumb_cache:
            pix = self.thumb_cache[file_path]
            scaled = pix.scaled(rect.size(), Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            sx = (scaled.width() - rect.width()) // 2
            sy = (scaled.height() - rect.height()) // 2
            painter.setClipRect(rect)
            painter.drawPixmap(rect.topLeft(), scaled, QRect(sx, sy, rect.width(), rect.height()))
        else:
            painter.fillRect(rect, QColor("#1e1e24"))

        if is_selected:
            painter.setClipping(False)
            painter.setPen(QPen(QColor("#38bdf8"), 2.2))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(rect.adjusted(-1, -1, 1, 1), 3, 3)

        painter.restore()

class FilmstripDelegate(QStyledItemDelegate):
    def __init__(self, parent=None, thumb_cache=None):
        super().__init__(parent)
        self.thumb_cache = thumb_cache if thumb_cache is not None else {}
        self.item_size = QSize(72, 78)  # 从 46x50 暴增到 72x78 (面积暴涨 2.5 倍，微表情一眼清！)

    def sizeHint(self, option, index):
        return self.item_size

    def paint(self, painter: QPainter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)

        rect = option.rect.adjusted(2, 3, -2, -3)
        file_path = index.data(Qt.UserRole)
        is_selected = bool(option.state & QStyle.State_Selected)

        if file_path in self.thumb_cache:
            pix = self.thumb_cache[file_path]
            scaled = pix.scaled(rect.size(), Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            sx = (scaled.width() - rect.width()) // 2
            sy = (scaled.height() - rect.height()) // 2
            painter.setClipRect(rect)
            painter.drawPixmap(rect.topLeft(), scaled, QRect(sx, sy, rect.width(), rect.height()))
        else:
            painter.fillRect(rect, QColor("#1e1e24"))

        if is_selected:
            painter.setClipping(False)
            painter.setPen(QPen(QColor("#38bdf8"), 2.2))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(rect.adjusted(-1, -1, 1, 1), 3, 3)

        painter.restore()

class FilmstripListView(QListView):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setViewMode(QListView.IconMode)
        self.setFlow(QListView.LeftToRight)
        self.setWrapping(False)
        self.setResizeMode(QListView.Adjust)
        self.setUniformItemSizes(True)
        self.setGridSize(QSize(76, 80))
        self.setMovement(QListView.Static)
        self.setSpacing(3)
        self.setFixedHeight(86)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        # 彻底剥夺胶卷条的键盘焦点，禁止拦截任何键盘事件
        self.setFocusPolicy(Qt.NoFocus)
        self.setStyleSheet("QListView { background-color: rgba(10, 10, 12, 240); border-top: 1px solid #27272a; padding: 2px; outline: none; }")

    def mousePressEvent(self, event: QMouseEvent):
        super().mousePressEvent(event)
        # 无论鼠标点哪张底片，立即把系统键盘焦点精准还给大图检视器
        p = self.parent()
        if p is not None:
            p.setFocus()

    def wheelEvent(self, event: QWheelEvent):
        delta = event.angleDelta().y() or event.angleDelta().x()
        if delta != 0:
            bar = self.horizontalScrollBar()
            bar.setValue(bar.value() - int(delta * 1.5))
            event.accept()
        else:
            super().wheelEvent(event)

class MinimapNavigator(QWidget):
    sig_pan_requested = Signal(float, float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(180, 120)
        self.pixmap = QPixmap()
        self.norm_view_rect = QRectF(0, 0, 1, 1)
        self.is_dragging = False
        self.setStyleSheet("MinimapNavigator { background-color: rgba(24, 24, 27, 210); border: 1px solid #3f3f46; border-radius: 6px; }")

    def update_state(self, pixmap: QPixmap, norm_rect: QRectF):
        self.pixmap = pixmap
        self.norm_view_rect = norm_rect
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.fillRect(self.rect(), QColor(18, 18, 20, 220))

        if self.pixmap.isNull():
            return

        inner_rect = self.rect().adjusted(4, 4, -4, -4)
        scaled_pix = self.pixmap.scaled(inner_rect.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
        img_x = inner_rect.left() + (inner_rect.width() - scaled_pix.width()) // 2
        img_y = inner_rect.top() + (inner_rect.height() - scaled_pix.height()) // 2
        img_rect = QRect(img_x, img_y, scaled_pix.width(), scaled_pix.height())

        painter.drawPixmap(img_x, img_y, scaled_pix)

        rx = img_rect.left() + self.norm_view_rect.left() * img_rect.width()
        ry = img_rect.top() + self.norm_view_rect.top() * img_rect.height()
        rw = self.norm_view_rect.width() * img_rect.width()
        rh = self.norm_view_rect.height() * img_rect.height()

        target_box = QRectF(rx, ry, rw, rh).intersected(QRectF(img_rect))
        painter.setPen(QPen(QColor("#ef4444"), 1.8))
        painter.setBrush(QColor(239, 68, 68, 45))
        painter.drawRect(target_box)

    def mousePressEvent(self, event: QMouseEvent):
        if event.button() == Qt.LeftButton:
            self.is_dragging = True
            self._handle_mouse_move(event.pos())

    def mouseMoveEvent(self, event: QMouseEvent):
        if self.is_dragging:
            self._handle_mouse_move(event.pos())

    '''def mouseReleaseEvent(self, event: QMouseEvent):
        if event.button() == Qt.LeftButton:
            self.is_dragging = False'''

    def _handle_mouse_move(self, pos: QPoint):
        inner_rect = self.rect().adjusted(4, 4, -4, -4)
        if inner_rect.width() <= 0 or inner_rect.height() <= 0:
            return
        norm_x = (pos.x() - inner_rect.left()) / inner_rect.width()
        norm_y = (pos.y() - inner_rect.top()) / inner_rect.height()
        self.sig_pan_requested.emit(max(0.0, min(1.0, norm_x)), max(0.0, min(1.0, norm_y)))

# ==============================================================================
# 置底可视化打星条 (DPP 式点星: 点 N 星打 N 星, 再点当前星级清除)
# ==============================================================================
class StarRatingBar(QWidget):
    sig_rating_clicked = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rating = 0
        self.hover_index = -1
        self.setMouseTracking(True)
        self.setFixedSize(210, 46)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("点击打星 (1~5)；再次点击当前星级可清除")

    def set_rating(self, rating: int):
        self.rating = max(0, min(5, int(rating)))
        self.update()

    def _star_index_at(self, x: int) -> int:
        base_x, size, gap = 12, 34, 4
        for i in range(5):
            if base_x + i * (size + gap) <= x < base_x + i * (size + gap) + size:
                return i
        return -1

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setBrush(QColor(18, 18, 22, 230))
        painter.setPen(QPen(QColor("#2e2e36"), 1.0))
        painter.drawRoundedRect(self.rect().adjusted(0, 0, -1, -1), 3, 3)

        base_x, size, gap = 12, 34, 4
        font = QFont("Segoe UI", 19, QFont.Bold)
        painter.setFont(font)
        for i in range(5):
            star_rect = QRect(base_x + i * (size + gap), 6, size, size)
            if self.hover_index >= 0:
                lit = i <= self.hover_index
            else:
                lit = i < self.rating
            color = "#fbbf24" if lit else "#52525b"
            if self.hover_index == i:
                color = "#fde047" if lit else "#71717a"
            painter.setPen(QColor(color))
            painter.drawText(star_rect, Qt.AlignCenter, "★")

    def mouseMoveEvent(self, event: QMouseEvent):
        idx = self._star_index_at(event.pos().x())
        if idx != self.hover_index:
            self.hover_index = idx
            self.update()

    def leaveEvent(self, event):
        self.hover_index = -1
        self.update()

    def mousePressEvent(self, event: QMouseEvent):
        # 【关键】吃掉按下事件，阻断向父级检视器传播，否则单击星星会误触发照片拖拽
        if event.button() == Qt.LeftButton:
            event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent):
        if event.button() == Qt.LeftButton:
            idx = self._star_index_at(event.pos().x())
            if idx >= 0:
                new_rating = 0 if (idx + 1) == self.rating else idx + 1
                self.sig_rating_clicked.emit(new_rating)

# ==============================================================================
# 缩略图 <-> 全图检视器 共享元素过渡动画
# ==============================================================================
class PhotoZoomTransition(QWidget):
    """缩略图 ↔ 全图检视器 共享元素过渡：
    先在原位盖上不透明遮罩 -> 在遮罩下完成解码/切页/布局 -> 在遮罩上放缩
    -> 让底部目标画面完成重绘 -> 撤幕。

    遮罩会跨过整个异步加载和页面切换窗口，不能先换页再升幕，也不能
    update() 后立刻 hide()（update 是异步的，会露出一帧旧底图）。
    """

    def __init__(self, host: QWidget):
        super().__init__(host)
        self._host = host
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.hide()

        self._photo = QPixmap()
        self._start_rect = QRectF()
        self._end_rect = QRectF()
        self._start_angle = 0.0
        self._end_angle = 0.0
        self._progress = 0.0
        self._opening = True
        self._active = False
        self._animating = False
        self._on_finished = None
        self._duration = 280

        self._curve_open = QEasingCurve(QEasingCurve.OutCubic)
        self._curve_close = QEasingCurve(QEasingCurve.InCubic)
        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.valueChanged.connect(self._on_anim_step)
        self._anim.finished.connect(self._on_anim_finished)
        host.installEventFilter(self)
        # 动画结束后不立刻撤幕：先让最终帧停留一个显示周期，等底层页面
        # 排队的重绘落地，再由这个定时器负责隐藏遮罩。
        self._reveal_timer = QTimer(self)
        self._reveal_timer.setSingleShot(True)
        self._reveal_timer.setInterval(16)
        self._reveal_timer.timeout.connect(self._reveal_after_target_painted)
        # 动画已到位但后台原图/预览还没回来时，在最终画面上叠加旋转加载圈。
        self._waiting_for_photo = False
        self._spinner_angle = 0
        self._spinner_timer = QTimer(self)
        self._spinner_timer.setInterval(16)
        self._spinner_timer.timeout.connect(self._advance_spinner)

    def is_running(self) -> bool:
        return self._active

    def is_animating(self) -> bool:
        """是否仍在播放缩放帧（结束后等待原图时也为 False，但 is_running 仍为 True）。"""
        return bool(self._active and self._animating)

    def is_waiting_for_photo(self) -> bool:
        return bool(self._active and self._waiting_for_photo)

    def _loading_indicator_rect(self) -> QRect:
        cx, cy = self.width() // 2, self.height() // 2
        return QRect(cx - 82, cy - 58, 164, 116)

    def _start_loading_indicator(self):
        if not self._waiting_for_photo:
            self._waiting_for_photo = True
            self._spinner_angle = 0
        if not self._spinner_timer.isActive():
            self._spinner_timer.start()
        # 只刷新加载圈所在的小区域，避免 4K 原图每 16ms 整屏重画拖慢加载。
        self.update(self._loading_indicator_rect())

    def _stop_loading_indicator(self):
        was_waiting = self._waiting_for_photo
        self._spinner_timer.stop()
        self._waiting_for_photo = False
        if was_waiting:
            self.update(self._loading_indicator_rect())

    def _advance_spinner(self):
        if not self._waiting_for_photo:
            self._spinner_timer.stop()
            return
        self._spinner_angle = (self._spinner_angle + 6) % 360
        self.update(self._loading_indicator_rect())

    def mousePressEvent(self, event):
        event.accept()

    def mouseReleaseEvent(self, event):
        event.accept()

    def mouseDoubleClickEvent(self, event):
        event.accept()

    def wheelEvent(self, event):
        event.accept()

    def keyPressEvent(self, event):
        event.accept()

    def eventFilter(self, watched, event):
        if watched is self._host and event.type() == QEvent.Resize and self._active:
            self.setGeometry(self._host.rect())
            if self._animating and self._anim.state() == QAbstractAnimation.State.Running:
                # 窗口尺寸变了，旧落点已经失效，直接完成并交给新的最终布局。
                self._anim.stop()
                self._on_anim_finished()
            elif self.isVisible():
                # 正在后台准备/加载：只跟着扩幕，保留 _active 状态。
                self.repaint()
        return super().eventFilter(watched, event)

    def _display_pixels_for_rect(self, rect: QRectF) -> int:
        """当前显示目标实际需要的长边像素，至少保留 1400px 的轻量飞行档。"""
        try:
            dpr = float(self._host.devicePixelRatioF())
        except Exception:
            dpr = 1.0
        logical_long_edge = max(rect.width(), rect.height())
        return max(1400, int(math.ceil(logical_long_edge * max(1.0, dpr))))

    @staticmethod
    def _prepare_photo(photo, min_long_edge: int = 1400) -> QPixmap:
        """按目标显示尺寸预烘焙飞行图，既避免千万像素图每帧缩放，也避免
        4K/高分屏上固定缩到 1400px 后在撤幕时突然由模糊跳成清晰。"""
        pm = photo if isinstance(photo, QPixmap) else QPixmap()
        limit = max(1400, int(min_long_edge))
        if not pm.isNull() and max(pm.width(), pm.height()) > limit:
            try:
                scaled = pm.scaled(QSize(limit, limit), Qt.KeepAspectRatio, Qt.SmoothTransformation)
                if not scaled.isNull():
                    pm = scaled
            except Exception:
                pass
        return pm

    def cover_transition(self, *, opening: bool, photo: QPixmap,
                         start_rect: QRectF, start_angle: float = 0.0,
                         duration: int | None = None, on_finished=None):
        """第一步：立即原位升幕并同步画到屏幕上。

        此函数返回后调用者才能改页面、隐藏控件、启动会阻塞的解码/布局。
        photo 应优先传当前网格里真正显示的小图；加载期间它留在幕布上，
        因此底层无论怎么重排都不可见。
        """
        self._anim.stop()
        self._reveal_timer.stop()
        self._stop_loading_indicator()
        self._active = True
        self._animating = False
        self._opening = bool(opening)
        self._start_rect = QRectF(start_rect)
        self._end_rect = QRectF(start_rect)
        self._start_angle = float(start_angle)
        self._end_angle = float(start_angle)
        self._progress = 0.0
        self._on_finished = on_finished
        # 开场先按起始照片的实际显示像素烘焙；返回模式在动画缩小时复用
        # 同一张清晰底图，避免第一帧从清晰突然跳成固定 1400px 的软化版。
        self._photo = self._prepare_photo(photo, self._display_pixels_for_rect(self._start_rect))

        default_ms = 280 if self._opening else 220
        self._duration = default_ms if duration is None else max(1, int(duration))

        # 先用不透明属性遮挡底层；收尾时临时关闭，让底层目标画面能在幕布
        # 仍然可见时同步重绘，避免撤幕后的第一帧读到旧 backing store。
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self.setGeometry(self._host.rect())
        self.show()
        self.raise_()
        self.setFocus(Qt.OtherFocusReason)
        # 必须同步上屏。只 show()/update() 会排进事件队列，随后同步解码或
        # load_context 期间旧网格/已切出的新页仍有机会被合成器显示一帧。
        self.repaint()

    def animate_to(self, *, photo: QPixmap, end_rect: QRectF,
                   end_angle: float = 0.0, duration: int | None = None):
        """第二步：底层页面已准备好后，在已上屏的幕布上播放放缩动画。"""
        if not self._active:
            return
        self._end_rect = QRectF(end_rect)
        self._end_angle = float(end_angle)
        self._progress = 0.0
        if self._opening or self._photo.isNull():
            # 放大从缩略图换成全图：按终点大图的真实显示像素重建飞行图。
            self._photo = self._prepare_photo(photo, self._display_pixels_for_rect(self._end_rect))
        # 切页过程可能重新 raise 了子控件；这里再次置顶并贴合宿主即可。
        self.setGeometry(self._host.rect())
        self.raise_()
        dur_ms = self._duration if duration is None else max(1, int(duration))
        self._animating = True
        self._anim.setDuration(dur_ms)
        self._anim.start()

    def finish_transition_now(self):
        """跳过剩余动画，仍走正常的回调、目标重绘、延迟撤幕流程。"""
        if not self._active:
            return
        self._anim.stop()
        self._reveal_timer.stop()
        self._progress = 1.0
        self._on_anim_finished()

    def replace_photo(self, photo: QPixmap):
        """原图在动画结束前/后到达时，在原位换成已按显示尺寸烘焙好的清晰图。"""
        if not self._active:
            return
        self._stop_loading_indicator()
        self._photo = photo if isinstance(photo, QPixmap) else QPixmap()
        self.repaint()

    def cancel_transition(self):
        """不触发回调，直接丢弃遮罩（仅用于底层页面尚未切走时的异常回滚）。"""
        self._anim.stop()
        self._reveal_timer.stop()
        self._stop_loading_indicator()
        self._animating = False
        self._active = False
        self._on_finished = None
        self.hide()
        self._photo = QPixmap()
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)

    def _on_anim_step(self, value):
        if not self._active or not self._animating:
            return
        self._progress = float(value)
        self.update()

    def _on_anim_finished(self):
        if not self._active:
            return
        self._progress = 1.0
        self._animating = False
        callback = self._on_finished
        # 先把最终帧留在幕布上，再让底层新页面完成重绘。不能在这里立刻
        # hide()：callback 里的 update() 是异步的，Qt 还没画完最终页面，
        # 撤幕就会露出旧的 backing store。关闭不透明标志让底层也能接收绘制。
        self.setAttribute(Qt.WA_OpaquePaintEvent, False)
        self.update()
        should_reveal = True
        try:
            if callback is not None:
                # 回调可以返回 False：动画已经到位，但后台原图还没回来，
                # 此时让遮罩停在最终帧，等原图到达后再次 finish_transition_now()。
                should_reveal = callback() is not False
        except Exception:
            self._stop_loading_indicator()
            self._on_finished = None
            self._reveal_timer.start()
            raise
        if should_reveal:
            self._stop_loading_indicator()
            self._on_finished = None
            # 幕布仍停在 progress=1 的完整最终帧上；先让事件循环把底层
            # （检视器/画廊/顶栏）排队的绘制全部执行，再撤幕，二者不抢同一帧。
            self._reveal_timer.start()
        else:
            # 回调明确表示原图仍未就绪：停在最终缩放帧并开始播放加载圈。
            self._start_loading_indicator()

    def _reveal_after_target_painted(self):
        if not self._active:
            return
        self._active = False
        self._stop_loading_indicator()
        self.hide()
        self._photo = QPixmap()
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)

    def _paint_loading_indicator(self, painter: QPainter):
        """在最终缩放帧中央叠加高对比加载圈，原图到达后由 replace_photo 停止。"""
        cx, cy = self.width() // 2, self.height() // 2
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)

        box = QRectF(cx - 72, cy - 46, 144, 92)
        painter.setPen(QPen(QColor(255, 255, 255, 30), 1.0))
        painter.setBrush(QColor(9, 9, 11, 215))
        painter.drawRoundedRect(box, 14, 14)

        ring = QRectF(cx - 17, cy - 31, 34, 34)
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QColor(148, 163, 184, 85), 3.2, Qt.SolidLine, Qt.RoundCap))
        painter.drawEllipse(ring)
        painter.setPen(QPen(QColor("#38bdf8"), 3.2, Qt.SolidLine, Qt.RoundCap))
        painter.drawArc(ring, int(-self._spinner_angle * 16), int(-108 * 16))

        font = QFont("Segoe UI", 9)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor("#e4e4e7"))
        painter.drawText(QRectF(cx - 68, cy + 8, 136, 24), Qt.AlignCenter, "正在加载原图…")
        painter.restore()

    def paintEvent(self, event):
        painter = QPainter(self)
        # 整屏纯黑底色，彻底遮住底下的菜单和卡片
        painter.fillRect(self.rect(), QColor("#050507"))

        if not self._photo.isNull():
            t = max(0.0, min(1.0, self._progress))
            eased = self._curve_open.valueForProgress(t) if self._opening else self._curve_close.valueForProgress(t)
            a, b = self._start_rect, self._end_rect
            rect = QRectF(
                a.x() + (b.x() - a.x()) * eased,
                a.y() + (b.y() - a.y()) * eased,
                a.width() + (b.width() - a.width()) * eased,
                a.height() + (b.height() - a.height()) * eased,
            )
            if rect.width() > 0.5 and rect.height() > 0.5:
                src_rect = QRectF(0.0, 0.0, float(self._photo.width()), float(self._photo.height()))
                angle = self._start_angle + (self._end_angle - self._start_angle) * eased
                painter.save()
                painter.setRenderHint(QPainter.Antialiasing, True)
                painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
                if abs(angle) <= 1e-4:
                    painter.drawPixmap(rect, self._photo, src_rect)
                else:
                    painter.translate(rect.center())
                    painter.rotate(angle)
                    painter.drawPixmap(
                        QRectF(-rect.width() / 2.0, -rect.height() / 2.0, rect.width(), rect.height()),
                        self._photo,
                        src_rect,
                    )
                painter.restore()

        # 即使没有缩略图（纯黑幕）或者图片还没回来，最后也要把加载圈画在上面。
        if self._waiting_for_photo:
            self._paint_loading_indicator(painter)


def _viewer_display_rect_in_host(viewer, host: QWidget) -> QRectF:
    """当前检视器中照片实际绘制的矩形（宿主窗口坐标），用于动画起点/落点。"""
    try:
        if getattr(viewer, "compare_mode", False):
            return QRectF()
        disp = viewer._get_display_pixmap()
        if disp is None or disp.isNull():
            return QRectF()
        base_sz = viewer._get_base_scaled_size()
        if base_sz.width() <= 0 or base_sz.height() <= 0:
            return QRectF()
        draw_w = base_sz.width() * viewer.zoom_factor
        draw_h = base_sz.height() * viewer.zoom_factor
        win_w, win_h = viewer.width(), viewer._view_height()
        x = (win_w - draw_w) / 2.0 + viewer.pan_offset.x()
        y = (win_h - draw_h) / 2.0 + viewer.pan_offset.y()
        origin = viewer.mapTo(host, QPoint(0, 0))
        return QRectF(origin.x() + x, origin.y() + y, draw_w, draw_h)
    except Exception:
        return QRectF()


def _viewer_fit_rect_for_size_in_host(viewer, image_size: QSize, host: QWidget) -> QRectF:
    """按给定像素尺寸预测检视器在“适配窗口”状态下的照片矩形。

    放大动画现在不等原图解码：先用缩略图的宽高比与检视器当前已压实的
    几何算出落点，动画立刻开始，后台再把真实原图填进这个视口。
    """
    try:
        if getattr(viewer, "compare_mode", False):
            return QRectF()
        pix_w, pix_h = int(image_size.width()), int(image_size.height())
        if pix_w <= 0 or pix_h <= 0:
            return QRectF()
        win_w, win_h = viewer.width(), viewer._view_height()
        if win_w <= 0 or win_h <= 0:
            return QRectF()
        scale = min(win_w / float(pix_w), win_h / float(pix_h))
        draw_w = pix_w * scale
        draw_h = pix_h * scale
        origin = viewer.mapTo(host, QPoint(0, 0))
        return QRectF(
            origin.x() + (win_w - draw_w) / 2.0,
            origin.y() + (win_h - draw_h) / 2.0,
            draw_w, draw_h,
        )
    except Exception:
        return QRectF()


def _gallery_thumb_rect_in_host(gallery, index, cover_path: str, image_size: QSize, host: QWidget):
    """按 delegate 的真实绘制规则计算缩略图照片的矩形（宿主坐标）与初始角度。"""
    if not index.isValid():
        return QRectF(), 0.0
    delegate = getattr(gallery, "delegate", None)
    if delegate is None:
        return QRectF(), 0.0
    vr = gallery.visualRect(index)
    if not vr.isValid() or vr.isEmpty():
        return QRectF(), 0.0
    try:
        ox = int(getattr(delegate, "offset_x", 0))
        rect = QRect(vr.left() + 4 + ox, vr.top() + 4, vr.width() - 8, vr.height() - 8)
        img_rect = QRect(rect.left() + 6, rect.top() + 6, rect.width() - 12, rect.height() - 28 - 10)
        if img_rect.width() <= 0 or img_rect.height() <= 0:
            return QRectF(), 0.0
        w, h = int(image_size.width()), int(image_size.height())
        burst_list = getattr(delegate, "burst_groups", {}).get(cover_path)
        is_burst = bool(burst_list and len(burst_list) > 1)
        if is_burst:
            max_sw = int(img_rect.width() * 0.82)
            max_sh = int(img_rect.height() * 0.82)
            if w > 0 and h > 0:
                sc = min(max_sw / float(w), max_sh / float(h))
                pw, ph = w * sc, h * sc
            else:
                pw, ph = float(max_sw), float(max_sh)
            cx, cy = img_rect.center().x(), img_rect.center().y()
            local = QRectF(cx - pw / 2.0, cy - ph / 2.0, pw, ph)
            angle = -1.0
        else:
            if w > 0 and h > 0:
                scaled = QSize(w, h)
                scaled.scale(img_rect.size(), Qt.KeepAspectRatio)
                pw, ph = float(scaled.width()), float(scaled.height())
            else:
                pw, ph = float(img_rect.width()), float(img_rect.height())
            x = img_rect.left() + (img_rect.width() - pw) / 2.0
            y = img_rect.top() + (img_rect.height() - ph) / 2.0
            local = QRectF(x, y, pw, ph)
            angle = 0.0
        origin = gallery.viewport().mapTo(host, QPoint(0, 0))
        local.translate(origin.x(), origin.y())
        return local, angle
    except Exception:
        return QRectF(), 0.0


# ==============================================================================
# 大图后台装载：解码 / EXIF / AF / 人脸雷达全部离开 GUI 线程
# ==============================================================================
class _ViewerPhotoLoadSignals(QObject):
    loaded = Signal(int, str, object)


class _ViewerPhotoLoadTask(QRunnable):
    """后台产出检视器所需的全尺寸 QImage、展示数据与轻量飞行预览图。

    只创建 QImage，不碰任何 QWidget / QPixmap；回到 GUI 线程后再转换。
    使用已解码并转正的 QImage 直接做脸部定位，不再像旧 JPG 路径那样把
    同一张大图从磁盘完整解码第二遍。
    """

    def __init__(self, generation: int, file_path: str, preview_long_edge: int):
        super().__init__()
        self.generation = int(generation)
        self.file_path = str(file_path)
        self.preview_long_edge = max(1400, int(preview_long_edge))
        self.signals = _ViewerPhotoLoadSignals()

    def run(self):
        payload = None
        try:
            file_path = self.file_path
            rating = 0
            try:
                rating = int(parse_photo_rating(file_path))
            except Exception:
                rating = 0
            img = load_photo_qimage(file_path)
            if not img.isNull():
                is_raw = is_raw_file(file_path)
                if is_raw:
                    orientation = extract_raw_orientation(file_path)
                else:
                    _, orientation = extract_exif_thumb_and_orientation(file_path)
                af_boxes = extract_canon_af_points(file_path, orientation)
                # 对普通 JPG 也复用已经解码/转正好的 QImage，去掉第二次整图解码。
                loc_res = FocusInspector.locate_target_from_qimage(img, af_boxes)
                target_desc = loc_res.get("target_desc", "画面中心")
                if is_raw and target_desc == "画面中心":
                    target_desc = "RAW 内嵌预览 (居中)"
                if max(img.width(), img.height()) > self.preview_long_edge:
                    preview = img.scaled(
                        QSize(self.preview_long_edge, self.preview_long_edge),
                        Qt.KeepAspectRatio, Qt.SmoothTransformation,
                    )
                else:
                    preview = img
                payload = {
                    "path": file_path,
                    "image": img,
                    "preview_image": preview,
                    "rating": rating,
                    "is_raw": is_raw,
                    "af_boxes": af_boxes,
                    "loc_res": loc_res,
                    "target_desc": target_desc,
                }
        except Exception:
            payload = None
        try:
            self.signals.loaded.emit(self.generation, self.file_path, payload)
        except RuntimeError:
            pass


# ==============================================================================
# 单张大图检视工作台（装载【R 键视网膜级眼部定焦特写】）
# ==============================================================================
class SinglePhotoViewer(QWidget):
    sig_back_to_gallery = Signal(int)
    sig_toggle_cinema_fullscreen = Signal()
    sig_toggle_mark_requested = Signal(str)
    sig_filter_mode_toggled = Signal(bool)
    sig_photo_changed = Signal(str, int, int)
    sig_rating_requested = Signal(str, int)
    sig_throw_trash_requested = Signal(str)
    sig_restore_trash_requested = Signal(str)
    sig_delete_perm_requested = Signal(str)
    sig_tag_popup_requested = Signal(str)
    sig_async_photo_ready = Signal(str)

    def __init__(self, parent=None, is_darkroom=False, cull_mode="reject"):
        super().__init__(parent)
        self.is_darkroom = is_darkroom
        self.cull_mode = cull_mode
        self.setStyleSheet("background-color: #09090b;")
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)

        self.photo_list = []
        self.current_index = -1
        self.current_pixmap = QPixmap()
        self.zoom_factor = 1.0
        self.pan_offset = QPointF(0, 0)
        self.is_dragging = False
        self.last_mouse_pos = QPoint()
        self.is_pure_fullscreen = False
        # 缩略图 ↔ 全图过渡动画期间临时隐藏本控件绘制，由 PhotoZoomTransition 接管画面
        self._zoom_transition_cover = False
        # 从缩略图打开时：GUI 只做换页/布局并立即播放动画，重活交给后台任务。
        self._async_load_generation = 0
        self._async_load_path = ""
        self._async_load_done_generation = -1
        self._async_load_payload = None
        self._async_preview_pixmap = QPixmap()
        self._async_load_tasks = set()
        self._async_load_pool = QThreadPool(self)
        self._async_load_pool.setMaxThreadCount(1)

        # 【核心特写状态机】
        self.is_eye_zoom_mode = False
        self.current_target_norm = (0.5, 0.5)
        self.current_target_desc = "画面中心"
        self.current_face_rect = None
        self._raw_fusion_worker = None
        self._active_fusion_workers = set()
        self._fused_paths = set()

        # 【对比模式状态机】左格=current_index(沿用主字段)，右格=compare_*；键盘跟随鼠标最后点击的窗格
        self.compare_mode = False
        self.compare_index = -1
        self.compare_pixmap = QPixmap()
        self.compare_zoom_factor = 1.0  # 右图专属独立缩放倍率，彻底解绑！
        self.compare_eye_zoom_mode = False  # 右图专属特写状态机
        self.compare_pan_offset = QPointF(0, 0)
        self.compare_target_norm = (0.5, 0.5)
        self.compare_target_desc = "画面中心"  # 补齐右图状态描述，彻底杜绝属性缺失！
        self.compare_face_rect = None
        self.compare_af_boxes = []
        self.active_pane = 0
        self.compare_sync = False
        self.lock_viewport_on_switch = False

        self._init_overlays()
        # COD 狙击手长按开镜状态机 (Hold-to-ADS + 可变倍率滚轮调焦 + FPS 中心锁鼠标)
        self.is_aiming = False
        self.aim_zoom_factor = 3.0  # 默认 300% 战术狙击倍率
        self._pre_aim_state = None
        self._is_warping = False
        self._aim_panned = False
        self._aim_restore_global = QPoint()
        self.aim_anchor_global = QPoint()
        self.aim_anchor_local = QPointF()
        self.show_af_points = True
        self.current_af_boxes = []

    def _init_overlays(self):
        # 1. 顶部左侧返回键：正方形撑满 (36×36 无文字 "<")
        self.btn_back = QPushButton("<")
        self.btn_back.setFixedSize(36, 36)
        self.btn_back.setStyleSheet("""
            QPushButton {
                background-color: #18181c;
                border: none;
                border-right: 1px solid #2e2e36;
                font-family: 'Segoe UI', Consolas, sans-serif;
                font-weight: bold;
                font-size: 15px;
                color: #a1a1aa;
            }
            QPushButton:hover {
                background-color: #0284c7;
                color: #ffffff;
            }
        """)
        self.btn_back.clicked.connect(self._on_back_clicked)

        # 2. 中间纯净居中文件名 (死守中轴线)
        self.lbl_filename = QLabel("")
        self.lbl_filename.setStyleSheet("QLabel { background-color: transparent; border: none; color: #f4f4f5; font-size: 13px; font-weight: bold; font-family: 'Segoe UI', 'Consolas', sans-serif; padding: 0 4px; }")

        # 3. 双眼检测指示徽章 (与按钮等高连排)
        self.lbl_target_badge = QLabel("🎯 双眼")
        self.lbl_target_badge.setAlignment(Qt.AlignCenter)
        self.lbl_target_badge.setStyleSheet("QLabel { background-color: #142231; color: #38bdf8; border: 1px solid #0369a1; border-radius: 2px; font-size: 11px; font-weight: 600; padding: 2px 8px; min-height: 20px; max-height: 20px; }")

        self.btn_prev = QPushButton("‹", self)
        self.btn_next = QPushButton("›", self)
        arrow_style = "QPushButton { background-color: rgba(24, 24, 27, 160); color: #f4f4f5; font-size: 30px; font-weight: bold; border: none; border-radius: 25px; width: 50px; height: 50px; } QPushButton:hover { background-color: rgba(2, 132, 199, 220); }"
        self.btn_prev.setStyleSheet(arrow_style)
        self.btn_next.setStyleSheet(arrow_style)
        self.btn_prev.clicked.connect(self._on_edge_prev)
        self.btn_next.clicked.connect(self._on_edge_next)

        # 【对比模式中缝按钮】
        self.btn_cmp_left_next = QPushButton("›", self)
        self.btn_cmp_right_prev = QPushButton("‹", self)
        self.btn_cmp_left_next.setStyleSheet(arrow_style)
        self.btn_cmp_right_prev.setStyleSheet(arrow_style)
        self.btn_cmp_left_next.setVisible(False)
        self.btn_cmp_right_prev.setVisible(False)
        self.btn_cmp_left_next.clicked.connect(lambda: self._pane_step(0, 1))
        self.btn_cmp_right_prev.clicked.connect(lambda: self._pane_step(1, -1))

        self.minimap = MinimapNavigator(self)
        self.minimap.sig_pan_requested.connect(self._on_minimap_pan)

        # 4. 全屏键：移至右下角！与缩放条合体成右下控制坞
        self.btn_cinema_fullscreen = QPushButton("⛶ 全屏")
        self.btn_cinema_fullscreen.setStyleSheet("""
            QPushButton {
                background-color: #27272a;
                border: 1px solid #3f3f46;
                border-radius: 3px;
                font-weight: 600;
                font-size: 11px;
                padding: 2px 8px;
                color: #e4e4e7;
            }
            QPushButton:hover {
                background-color: #3f3f46;
                border-color: #38bdf8;
                color: #38bdf8;
            }
        """)
        self.btn_cinema_fullscreen.clicked.connect(self._toggle_fullscreen)

        # 右下角视口控制坞 (缩放 + 全屏按键一体化)
        self.zoom_box = QFrame(self)
        self.zoom_box.setStyleSheet("QFrame { background-color: rgba(18, 18, 22, 230); border: 1px solid #2e2e36; border-radius: 4px; padding: 2px 6px; }")
        zoom_layout = QHBoxLayout(self.zoom_box)
        zoom_layout.setContentsMargins(6, 2, 6, 2)
        zoom_layout.setSpacing(6)
        zoom_layout.addWidget(self.btn_cinema_fullscreen)

        self.edit_zoom = QLineEdit("100%", self.zoom_box)
        self.edit_zoom.setFixedWidth(52)
        self.edit_zoom.setAlignment(Qt.AlignCenter)
        self.edit_zoom.setStyleSheet("QLineEdit { background-color: #121214; border: 1px solid #3f3f46; border-radius: 2px; color: #38bdf8; font-weight: bold; font-size: 11px; padding: 2px; } QLineEdit:focus { border: 1px solid #38bdf8; }")
        self.edit_zoom.returnPressed.connect(self._on_zoom_text_committed)
        zoom_layout.addWidget(self.edit_zoom)

        self.btn_zoom_menu = QPushButton("▾", self.zoom_box)
        self.btn_zoom_menu.setFixedWidth(18)
        self.btn_zoom_menu.setStyleSheet("QPushButton { background-color: transparent; border: none; color: #a1a1aa; font-size: 11px; font-weight: bold; } QPushButton:hover { color: #38bdf8; }")
        self.btn_zoom_menu.clicked.connect(self._show_preset_menu)
        zoom_layout.addWidget(self.btn_zoom_menu)

        self.slider_zoom = QSlider(Qt.Horizontal, self.zoom_box)
        self.slider_zoom.setRange(75, 1000)
        self.slider_zoom.setValue(100)
        self.slider_zoom.setFixedWidth(110)
        self.slider_zoom.valueChanged.connect(self._on_slider_zoom_changed)
        zoom_layout.addWidget(self.slider_zoom)

        # 5. 单排紧凑胶囊按钮样式 (高度 22px，清爽展开)
        self._EYE_BTN_NORMAL = "QPushButton { background-color: transparent; border: 1px solid transparent; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #d4d4d8; } QPushButton:hover { background-color: #27272e; color: #38bdf8; }"
        self._EYE_BTN_ACTIVE = "QPushButton { background-color: #0c4a6e; border: 1px solid #0284c7; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #38bdf8; }"
        self.burst_group_photos = []
        self.full_photo_list = []
        self.is_viewing_all_photos = False

        self._SCOPE_BTN_BURST = "QPushButton { background-color: #1e293b; border: 1px solid #0284c7; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #38bdf8; } QPushButton:hover { background-color: #0c4a6e; }"
        self._SCOPE_BTN_ALL = "QPushButton { background-color: #143521; border: 1px solid #16a34a; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #4ade80; } QPushButton:hover { background-color: #15803d; }"

        self.btn_burst_scope = QPushButton("📦 连拍内")
        self.btn_burst_scope.setStyleSheet(self._SCOPE_BTN_BURST)
        self.btn_burst_scope.setToolTip("点击切换：仅在连拍组内挑选 ⇄ 穿透全卷观察连拍外的照片")
        self.btn_burst_scope.setVisible(False)
        self.btn_burst_scope.clicked.connect(self._toggle_burst_scope)
        self.btn_eye_zoom = QPushButton("👁️ 特写")
        self.btn_eye_zoom.setStyleSheet(self._EYE_BTN_NORMAL)
        self.btn_eye_zoom.setToolTip(f"眼部特写 ({load_shortcuts()['eye_zoom']})")
        self.btn_eye_zoom.clicked.connect(self._toggle_eye_zoom)

        self._AF_BTN_ACTIVE = "QPushButton { background-color: #143521; border: 1px solid #16a34a; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #4ade80; }"
        self._AF_BTN_INACTIVE = "QPushButton { background-color: transparent; border: 1px solid transparent; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #71717a; } QPushButton:hover { background-color: #27272e; color: #d4d4d8; }"
        self.btn_af_toggle = QPushButton("🎯 对焦")
        self.btn_af_toggle.setStyleSheet(self._AF_BTN_ACTIVE)
        self.btn_af_toggle.setToolTip(f"对焦点显示 ({load_shortcuts()['af']})")
        self.btn_af_toggle.clicked.connect(self._toggle_af_points)

        self._COMPARE_BTN_NORMAL = "QPushButton { background-color: transparent; border: 1px solid transparent; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #d4d4d8; } QPushButton:hover { background-color: #27272e; color: #c084fc; }"
        self._COMPARE_BTN_ACTIVE = "QPushButton { background-color: #3b185f; border: 1px solid #7c3aed; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #c084fc; }"
        self.btn_compare = QPushButton("🆚 对比")
        self.btn_compare.setStyleSheet(self._COMPARE_BTN_NORMAL)
        self.btn_compare.setToolTip(f"对比模式 ({load_shortcuts()['compare']})")
        self.btn_compare.clicked.connect(self._toggle_compare)

        self._SYNC_BTN_NORMAL = "QPushButton { background-color: transparent; border: 1px solid transparent; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #d4d4d8; } QPushButton:hover { background-color: #27272e; color: #c084fc; }"
        self._SYNC_BTN_ACTIVE = "QPushButton { background-color: #3b185f; border: 1px solid #7c3aed; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #c084fc; }"
        self.btn_compare_sync = QPushButton("🔗 同步")
        self.btn_compare_sync.setStyleSheet(self._SYNC_BTN_NORMAL)
        self.btn_compare_sync.setToolTip("锁定同步左右对比窗格的缩放与平移")
        self.btn_compare_sync.setVisible(False)
        self.btn_compare_sync.clicked.connect(self._toggle_compare_sync)

        self._LOCK_VP_NORMAL = "QPushButton { background-color: transparent; border: 1px solid transparent; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #d4d4d8; } QPushButton:hover { background-color: #27272e; color: #38bdf8; }"
        self._LOCK_VP_ACTIVE = "QPushButton { background-color: #0c4a6e; border: 1px solid #0284c7; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #38bdf8; }"
        self.btn_lock_viewport = QPushButton("🔓 锁视口")
        self.btn_lock_viewport.setStyleSheet(self._LOCK_VP_NORMAL)
        self.btn_lock_viewport.setToolTip(f"放大切图锁定 ({load_shortcuts().get('lock_viewport', 'V')})：切图保持当前放大倍率与位置")
        self.btn_lock_viewport.clicked.connect(self._toggle_lock_viewport)

        self.grid_mode = 0  # 0:关, 1:三分线, 2:黄金分割, 3:黄金螺旋, 4:对角三角, 5:中心十字
        self.spiral_orientation = 0  # 0:右上, 1:右下, 2:左下, 3:左上 (Shift+Q 翻转)
        self._GRID_NAMES = ["📐 构图", "📐 三分", "📐 黄金比", "📐 螺旋", "📐 九宫交叉", "📐 十字"]
        self.btn_grid_toggle = QPushButton("📐 构图")
        self.btn_grid_toggle.setStyleSheet("QPushButton { background-color: transparent; border: 1px solid transparent; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #d4d4d8; } QPushButton:hover { background-color: #27272e; color: #38bdf8; }")
        self.btn_grid_toggle.setToolTip(f"诺基亚构图辅助线 ({load_shortcuts().get('grid', 'Q')})")
        self.btn_grid_toggle.clicked.connect(self._cycle_grid_mode)

        self.crop_active = False
        self.crop_preview_active = False
        self._committed_crop_rect = None
        self._committed_crop_photo_path = ""
        self._crop_preview_pixmap = QPixmap()
        self.crop_ratio_mode = "4:5"
        self.crop_target_aspect = 4.0 / 5.0
        self.norm_crop_rect = QRectF(0.1, 0.05, 0.8, 0.9)  # 相对于原图的归一化裁切矩形 (0.0~1.0)
        self.crop_drag_mode = None  # 'move', 'top', 'bottom', 'left', 'right', 'tl', 'tr', 'bl', 'br'
        self.crop_drag_start_pos = QPointF()
        self.crop_drag_start_norm_rect = QRectF()

        self.btn_crop_toggle = QPushButton("🔲 裁切")
        self.btn_crop_toggle.setStyleSheet("QPushButton { background-color: transparent; border: 1px solid transparent; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #d4d4d8; } QPushButton:hover { background-color: #27272e; color: #38bdf8; }")
        self.btn_crop_toggle.setToolTip(f"预裁剪交互模式 ({load_shortcuts().get('precrop', 'W')}) · 框选后按 Enter 预览裁切")
        self.btn_crop_toggle.clicked.connect(self._toggle_crop_active)

        self.btn_crop_preview = QPushButton("✂️ 裁切预览")
        self.btn_crop_preview.setVisible(False)
        self.btn_crop_preview.setStyleSheet("QPushButton { background-color: #143521; border: 1px solid #16a34a; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #4ade80; } QPushButton:hover { background-color: #15803d; color: #ffffff; }")
        self.btn_crop_preview.setToolTip("点击切换查看裁切后成片状态 / 原图状态（切图后自动失效）")
        self.btn_crop_preview.clicked.connect(self._on_crop_preview_btn_clicked)

        # ---------------- RAW 物理三档切换开关 (不解 / 放大解 / 全解) ----------------
        self._RAW_MODES = ["eye_zoom", "full", "fast"]
        self._RAW_MODE_NAMES = {
            "fast": "⚡ RAW: 不解",
            "eye_zoom": "🔍 RAW: 放大解",
            "full": "🔬 RAW: 全解"
        }
        self.raw_mode = get_raw_decode_mode() if "get_raw_decode_mode" in globals() else "eye_zoom"
        self._sooc_pixmap = QPixmap()

        self.btn_raw_mode_toggle = QPushButton(self._RAW_MODE_NAMES.get(self.raw_mode, "🔍 RAW: 放大解"))
        self.btn_raw_mode_toggle.setVisible(False)
        self.btn_raw_mode_toggle.setFocusPolicy(Qt.NoFocus)
        self.btn_raw_mode_toggle.setToolTip("点击切换 RAW 解析策略：不解(极速) ➔ 放大解(验焦按需) ➔ 全解(全图满血)")
        self._refresh_raw_mode_btn_style()
        self.btn_raw_mode_toggle.clicked.connect(self._cycle_raw_mode)

        self.combo_crop_ratio = QComboBox()
        self.combo_crop_ratio.setVisible(False)
        self.combo_crop_ratio.setFixedHeight(22)
        self.combo_crop_ratio.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.combo_crop_ratio.setMinimumWidth(118)
        self.combo_crop_ratio.view().setMinimumWidth(140)
        self.combo_crop_ratio.setStyleSheet("""
            QComboBox {
                background-color: #141418;
                border: 1px solid #0284c7;
                border-radius: 2px;
                padding: 1px 18px 1px 8px;
                color: #38bdf8;
                font-weight: bold;
                font-size: 11px;
            }
            QComboBox QAbstractItemView {
                background-color: #18181c;
                border: 1px solid #3f3f46;
                selection-background-color: #0284c7;
                color: #f4f4f5;
                padding: 4px;
            }
            QComboBox QAbstractItemView::item {
                padding: 4px 10px;
                min-height: 22px;
            }
        """)
        self.combo_crop_ratio.addItem("3:2 (相机横屏)", "3:2")
        self.combo_crop_ratio.addItem("2:3 (相机竖屏)", "2:3")
        self.combo_crop_ratio.addItem("4:5 (小红书)", "4:5")
        self.combo_crop_ratio.addItem("3:4 (人像)", "3:4")
        self.combo_crop_ratio.addItem("1:1 (正方形)", "1:1")
        self.combo_crop_ratio.addItem("9:16 (壁纸)", "9:16")
        self.combo_crop_ratio.addItem("16:9 (横屏)", "16:9")
        self.combo_crop_ratio.addItem("自由比例", "free")
        self.combo_crop_ratio.addItem("自定义比例...", "custom")
        self.combo_crop_ratio.currentIndexChanged.connect(self._on_crop_ratio_changed)
        self.combo_crop_ratio.setFocusPolicy(Qt.NoFocus)

        self.lbl_crop_live_ratio = QLabel("4:5")
        self.lbl_crop_live_ratio.setVisible(False)
        self.lbl_crop_live_ratio.setAlignment(Qt.AlignCenter)
        self.lbl_crop_live_ratio.setStyleSheet("QLabel { background-color: #142231; color: #38bdf8; border: 1px solid #0369a1; border-radius: 2px; font-size: 11px; font-weight: bold; padding: 2px 8px; min-height: 20px; max-height: 20px; font-family: Consolas, monospace; }")

        self._load_crop_preferences()

        # 6. 左下角精炼浮动工具条
        self.tool_box = QFrame(self)
        self.tool_box.setStyleSheet("QFrame { background-color: rgba(18, 18, 22, 230); border: 1px solid #2e2e36; border-radius: 4px; padding: 2px 4px; }")
        tool_layout = QHBoxLayout(self.tool_box)
        tool_layout.setContentsMargins(4, 2, 4, 2)
        tool_layout.setSpacing(6)

        self.btn_filmstrip_toggle = QPushButton("🎞️ 胶卷底片", self.tool_box)
        self.btn_filmstrip_toggle.setStyleSheet("QPushButton { background-color: transparent; border: 1px solid #3f3f46; border-radius: 3px; font-weight: 600; font-size: 11px; padding: 4px 10px; color: #e4e4e7; } QPushButton:hover { background-color: #27272a; border-color: #38bdf8; color: #38bdf8; }")
        self.btn_filmstrip_toggle.clicked.connect(self._toggle_filmstrip)
        tool_layout.addWidget(self.btn_filmstrip_toggle)

        self.btn_mark_toggle = QPushButton("👁️ 状态标记", self.tool_box)
        self.btn_mark_toggle.setStyleSheet("QPushButton { background-color: transparent; border: 1px solid #3f3f46; border-radius: 3px; font-weight: 600; font-size: 11px; padding: 4px 10px; color: #38bdf8; } QPushButton:hover { background-color: #27272a; }")
        self.btn_mark_toggle.clicked.connect(self._on_mark_toggle_clicked)
        tool_layout.addWidget(self.btn_mark_toggle)

        self.btn_tag_popup = QPushButton("🏷️ 标签 [E]", self.tool_box)
        self.btn_tag_popup.setStyleSheet("QPushButton { background-color: transparent; border: 1px solid #3f3f46; border-radius: 3px; font-weight: 600; font-size: 11px; padding: 4px 10px; color: #f4f4f5; } QPushButton:hover { background-color: #27272a; border-color: #38bdf8; color: #38bdf8; }")
        self.btn_tag_popup.setToolTip("打开/编辑自定义标签悬浮窗 (快捷键: E)")
        self.btn_tag_popup.setFocusPolicy(Qt.NoFocus)
        self.btn_tag_popup.setVisible(self.is_darkroom)
        self.btn_tag_popup.clicked.connect(lambda: self.sig_tag_popup_requested.emit(self.get_active_path()) if self.get_active_path() else None)
        tool_layout.addWidget(self.btn_tag_popup)

        # 丢废片篓按钮
        self.btn_throw_trash = QPushButton("🗑️ 丢废片篓", self.tool_box)
        self.btn_throw_trash.setStyleSheet("QPushButton { background-color: transparent; border: 1px solid #ef4444; border-radius: 3px; font-weight: 600; font-size: 11px; padding: 4px 10px; color: #ef4444; } QPushButton:hover { background-color: #7f1d1d; color: #ffffff; }")
        self.btn_throw_trash.setToolTip("将当前照片丢进暗房废片篓 (快捷键: Backspace)")
        self.btn_throw_trash.clicked.connect(self._on_throw_trash_clicked)
        self.btn_throw_trash.setVisible(self.is_darkroom)
        tool_layout.addWidget(self.btn_throw_trash)

        # 废片篓大图专属：恢复与彻底删除按钮
        self.btn_restore_from_trash = QPushButton("↩️ 恢复到暗房", self.tool_box)
        self.btn_restore_from_trash.setStyleSheet("QPushButton { background-color: #064e3b; border: 1px solid #10b981; border-radius: 3px; font-weight: 600; font-size: 11px; padding: 4px 10px; color: #ffffff; } QPushButton:hover { background-color: #047857; }")
        self.btn_restore_from_trash.clicked.connect(self._on_restore_trash_clicked)
        self.btn_restore_from_trash.setVisible(False)
        tool_layout.addWidget(self.btn_restore_from_trash)

        self.btn_perm_delete_single = QPushButton("🧨 彻底删除", self.tool_box)
        self.btn_perm_delete_single.setStyleSheet("QPushButton { background-color: transparent; border: 1px solid #ef4444; border-radius: 3px; font-weight: 600; font-size: 11px; padding: 4px 10px; color: #ef4444; } QPushButton:hover { background-color: #7f1d1d; color: #ffffff; }")
        self.btn_perm_delete_single.clicked.connect(self._on_perm_delete_clicked)
        self.btn_perm_delete_single.setVisible(False)
        tool_layout.addWidget(self.btn_perm_delete_single)

        # 废片篓大图专属：恢复与单张彻底删除按钮
        self.btn_restore_from_trash = QPushButton("↩️ 恢复到暗房", self.tool_box)
        self.btn_restore_from_trash.setStyleSheet("QPushButton { background-color: #064e3b; border: 1px solid #10b981; border-radius: 3px; font-weight: 600; font-size: 11px; padding: 4px 10px; color: #ffffff; } QPushButton:hover { background-color: #047857; }")
        self.btn_restore_from_trash.clicked.connect(self._on_restore_trash_clicked)
        self.btn_restore_from_trash.setVisible(False)
        tool_layout.addWidget(self.btn_restore_from_trash)

        self.btn_perm_delete_single = QPushButton("🧨 彻底删除", self.tool_box)
        self.btn_perm_delete_single.setStyleSheet("QPushButton { background-color: transparent; border: 1px solid #ef4444; border-radius: 3px; font-weight: 600; font-size: 11px; padding: 4px 10px; color: #ef4444; } QPushButton:hover { background-color: #7f1d1d; color: #ffffff; }")
        self.btn_perm_delete_single.clicked.connect(self._on_perm_delete_clicked)
        self.btn_perm_delete_single.setVisible(False)
        tool_layout.addWidget(self.btn_perm_delete_single)

        cb_title = "显示未选好片 (变暗)"
        self.cb_viewer_show_unpicked = QCheckBox(cb_title, self.tool_box)
        self.cb_viewer_show_unpicked.setChecked(True)
        self.cb_viewer_show_unpicked.setStyleSheet("QCheckBox { color: #38bdf8; font-weight: bold; font-size: 11px; margin-left: 2px; }")
        self.cb_viewer_show_unpicked.toggled.connect(self._on_viewer_filter_toggled)
        self.cb_viewer_show_unpicked.setVisible(self.is_darkroom)
        tool_layout.addWidget(self.cb_viewer_show_unpicked)

        self.filmstrip_view = FilmstripListView(self)
        self.filmstrip_view.setVisible(False)
        self.filmstrip_view.clicked.connect(self._on_filmstrip_item_clicked)
        self.filmstrip_model = PhotoListModel()
        self.filmstrip_view.setModel(self.filmstrip_model)

        # 7. 中间置底固定打星条 (坚决不动)
        self.star_bar = StarRatingBar(self)
        self.star_bar.sig_rating_clicked.connect(self._on_star_bar_clicked)

        # 8. 最底沿常驻快捷键提示底栏（1:1 复刻缩略图 bottom_bar 外框+内嵌胶囊边质感）
        self.viewer_bottom_bar = QFrame(self)
        self.viewer_bottom_bar.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.viewer_bottom_bar.setStyleSheet("background-color: #18181b; border-radius: 6px; border: 1px solid #27272a;")
        vh_layout = QHBoxLayout(self.viewer_bottom_bar)
        vh_layout.setContentsMargins(12, 4, 16, 4)
        self.lbl_viewer_hint = QLabel(self.viewer_bottom_bar)
        self.lbl_viewer_hint.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.lbl_viewer_hint.setStyleSheet("color: #71717a; font-size: 11px;")
        vh_layout.addWidget(self.lbl_viewer_hint)
        vh_layout.addStretch()
        self.lbl_dark_viewer_stats = QLabel("", self.viewer_bottom_bar)
        self.lbl_dark_viewer_stats.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.lbl_dark_viewer_stats.setStyleSheet("color: #a1a1aa; font-size: 11px; font-weight: bold; padding: 0 6px;")
        self.lbl_dark_viewer_stats.setVisible(False)
        vh_layout.addWidget(self.lbl_dark_viewer_stats)

        # 【全键盘驾驶舱防线】彻底剥夺所有悬浮/工具按钮的键盘焦点，杜绝方向键被抢！
        for b in (self.btn_back, self.btn_eye_zoom, self.btn_af_toggle, self.btn_compare,
                  self.btn_compare_sync, self.btn_lock_viewport,
                  self.btn_grid_toggle, self.btn_crop_toggle, self.btn_crop_preview, self.btn_cinema_fullscreen, self.btn_filmstrip_toggle,
                  self.btn_mark_toggle, self.btn_prev, self.btn_next, self.btn_cmp_left_next,
                  self.btn_cmp_right_prev, self.btn_zoom_menu):
            b.setFocusPolicy(Qt.NoFocus)
        self.slider_zoom.setFocusPolicy(Qt.NoFocus)
        self.edit_zoom.setFocusPolicy(Qt.ClickFocus)
        self.cb_viewer_show_unpicked.setFocusPolicy(Qt.NoFocus)

    def showEvent(self, event):
        super().showEvent(event)
        # 页面再次切回进入时，确保所有控件重新核准坐标，杜绝隐藏进入后按钮沉底消失
        self._relayout_overlays()
        if not getattr(self, "_zoom_transition_cover", False):
            QTimer.singleShot(0, self._relayout_overlays)
            self.setFocus()

    def _relayout_overlays(self):
        w, h = self.width(), self.height()
        if w <= 0 or h <= 0:
            return

        # 让文件名死死居中于照片视口正上方中轴线，不受右侧胶囊宽度变化挤压
        bar = self.lbl_filename.parentWidget()
        if bar is not None and bar.isVisible() and bar.width() > 0:
            if bar.layout() is not None:
                bar.layout().activate()
            self.lbl_filename.adjustSize()
            lbl_w = self.lbl_filename.sizeHint().width()
            center_x = bar.mapFromGlobal(self.mapToGlobal(QPoint(w // 2, 0))).x()
            right_limit = bar.width() - 12
            for child in bar.children():
                if isinstance(child, QFrame) and child is not self.lbl_filename and child.isVisible():
                    right_limit = min(right_limit, child.x() - 8)
            x = max(self.btn_back.width() + 8, min(right_limit - lbl_w, center_x - lbl_w // 2))
            self.lbl_filename.setGeometry(x, 0, lbl_w, bar.height())

        if self.compare_mode:
            half = w // 2
            self.btn_prev.move(18, (h - 50) // 2)
            self.btn_cmp_left_next.move(half - 68, (h - 50) // 2)
            self.btn_cmp_right_prev.move(half + 18, (h - 50) // 2)
            self.btn_next.move(w - 68, (h - 50) // 2)
        else:
            self.btn_prev.move(18, (h - 50) // 2)
            self.btn_next.move(w - 68, (h - 50) // 2)
        self.minimap.move(w - 196, 16)

        film_h = 86 if self.filmstrip_view.isVisible() else 0
        hint_h = 30 if self.viewer_bottom_bar.isVisible() else 0

        if self.viewer_bottom_bar.isVisible():
            self.viewer_bottom_bar.setGeometry(0, h - 30 - film_h, w, 30)
            self._refresh_viewer_hint()

        # 定位悬浮控制栏（整体避让底部提示条与胶卷条）
        self.tool_box.move(16, h - 38 - hint_h - film_h)
        self.zoom_box.adjustSize()
        self.zoom_box.move(w - self.zoom_box.width() - 16, h - 38 - hint_h - film_h)
        self.star_bar.move((w - self.star_bar.width()) // 2, h - 48 - hint_h - film_h)

        if self.filmstrip_view.isVisible():
            self.filmstrip_view.setGeometry(0, h - 86, w, 86)

        # 核心防消失铁律：悬浮工具条的物理 Z-Order 永远置顶，绝不被胶卷条反向吞噬
        self.viewer_bottom_bar.raise_()
        self.tool_box.raise_()
        self.zoom_box.raise_()
        self.star_bar.raise_()
        self.btn_prev.raise_()
        self.btn_next.raise_()
        if self.compare_mode:
            self.btn_cmp_left_next.raise_()
            self.btn_cmp_right_prev.raise_()

    def set_darkroom_stats(self, text: str):
        if not getattr(self, "lbl_dark_viewer_stats", None):
            return
        if self.is_darkroom and text:
            self.lbl_dark_viewer_stats.setText(text)
            self.lbl_dark_viewer_stats.setVisible(True)
        else:
            self.lbl_dark_viewer_stats.setVisible(False)
        self._refresh_viewer_hint()

    def _refresh_viewer_hint(self):
        sc = load_shortcuts()
        if getattr(self, "is_trash_view_mode", False):
            txt = (
                f"💡 废片篓复审：【{sc['prev']}/{sc['next']}】切图  "
                f"【{sc['eye_zoom']}】特写  【{sc.get('lock_viewport', 'V')}】锁视口  "
                f"【长按右键】开镜  |  点击下方「↩️ 恢复到暗房」捞回 / 「🧨 彻底删除」移出记录"
            )
        else:
            cmp_part = (
                f"【{sc['cmp_l_prev']}/{sc['cmp_l_next']}】左图  【{sc['cmp_r_prev']}/{sc['cmp_r_next']}】右图"
                if self.compare_mode
                else f"【{sc['prev']}/{sc['next']}】切图"
            )
            if self.is_darkroom:
                mark_part = f"【{sc['mark']}】标好片/取消  【{sc.get('trash', 'G')}】丢废片篓"
            else:
                mark_part = f"【{sc['mark']}】选入暗房"
            txt = (
                f"💡 提示：{cmp_part}  【{sc['eye_zoom']}】特写  【{sc.get('lock_viewport', 'V')}】锁视口  "
                f"【{sc['af']}】对焦框  【{sc['compare']}】对比  【{sc.get('grid', 'Q')}】构图  "
                f"【{sc.get('precrop', 'W')}】裁切  【0~5】打星  {mark_part}  【长按右键】开镜  【Space】全屏"
            )
        stats_w = (self.lbl_dark_viewer_stats.sizeHint().width() + 24) if (
            getattr(self, "lbl_dark_viewer_stats", None) and self.lbl_dark_viewer_stats.isVisible()
        ) else 0
        fm = QFontMetrics(self.lbl_viewer_hint.font())
        self.lbl_viewer_hint.setText(fm.elidedText(txt, Qt.ElideRight, max(120, self.width() - 48 - stats_w)))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._relayout_overlays()
        if not getattr(self, "_zoom_transition_cover", False):
            QTimer.singleShot(0, self._relayout_overlays)
        self._clamp_pan_offset()

    def _on_viewer_filter_toggled(self, checked: bool):
        self.sig_filter_mode_toggled.emit(checked)

    def invalidate_async_photo_load(self):
        """让正在跑的旧装载结果失效（换图、退出或回退后绝不回写旧照片）。"""
        self._async_load_generation += 1
        self._async_load_path = ""
        self._async_load_done_generation = -1
        self._async_load_payload = None
        self._async_preview_pixmap = QPixmap()

    def is_async_photo_pending(self) -> bool:
        return bool(self._async_load_path)

    def has_ready_async_photo_load(self) -> bool:
        return bool(
            self._async_load_path
            and self._async_load_done_generation == self._async_load_generation
        )

    def start_async_photo_load(self, preview_long_edge: int) -> bool:
        """开始后台解码当前照片；立即返回，GUI 线程同时播放放缩动画。"""
        self.invalidate_async_photo_load()
        path = self.get_active_path()
        if not path:
            return False
        generation = self._async_load_generation
        self._async_load_path = path
        task = _ViewerPhotoLoadTask(generation, path, preview_long_edge)
        # 留住 QRunnable / Signals 的 Python 引用，防止线程还没跑完就被 GC。
        self._async_load_tasks.add(task)
        task.signals.loaded.connect(
            lambda gen, p, payload, t=task: self._on_async_photo_loaded(gen, p, payload, t)
        )
        self._async_load_pool.start(task)
        return True

    def _on_async_photo_loaded(self, generation: int, path: str, payload, task=None):
        if task is not None:
            # 和缩略图线程一样留一个短缓冲，等 run() 真正退出后再释放 Python 引用。
            QTimer.singleShot(200, lambda t=task: self._async_load_tasks.discard(t))
        if generation != self._async_load_generation or path != self._async_load_path:
            return
        self._async_load_done_generation = generation
        self._async_load_payload = payload
        self.sig_async_photo_ready.emit(path)

    def consume_async_photo_load(self):
        """取回后台结果并应用到检视器。未就绪返回 None；失败返回空 QPixmap。"""
        if not self.has_ready_async_photo_load():
            return None
        payload = self._async_load_payload
        self._async_load_path = ""
        self._async_load_done_generation = -1
        self._async_load_payload = None
        self._async_preview_pixmap = QPixmap()
        if payload is None:
            # 后台解码失败：保持旧路径的兜底行为（显示“无法解析原图数据”）。
            self._load_current_photo()
            return QPixmap()
        self._load_current_photo(preloaded=payload)
        return QPixmap(self._async_preview_pixmap)

    def load_context(self, index: int, photo_list: list, thumb_cache=None, is_marked: bool = False, is_trash_view: bool = False,
                     burst_group_photos: list | None = None, full_photo_list: list | None = None,
                     defer_photo: bool = False):
        self.invalidate_async_photo_load()
        self.photo_list = list(photo_list)
        self.current_index = index
        self.is_trash_view_mode = is_trash_view

        self.burst_group_photos = list(burst_group_photos) if burst_group_photos else []
        self.full_photo_list = list(full_photo_list) if full_photo_list else []
        self.is_viewing_all_photos = False

        if self.burst_group_photos and len(self.burst_group_photos) > 1 and self.full_photo_list and len(self.full_photo_list) > len(self.burst_group_photos):
            self.btn_burst_scope.setVisible(True)
            self.btn_burst_scope.setText(f"📦 连拍内 ({len(self.burst_group_photos)})")
            self.btn_burst_scope.setStyleSheet(self._SCOPE_BTN_BURST)
        else:
            self.btn_burst_scope.setVisible(False)
        self.photo_list = list(photo_list)
        self.current_index = index
        self.is_trash_view_mode = is_trash_view
        if hasattr(self, "btn_restore_from_trash"):
            self.btn_restore_from_trash.setVisible(is_trash_view and self.is_darkroom)
            self.btn_perm_delete_single.setVisible(is_trash_view and self.is_darkroom)
            self.btn_throw_trash.setVisible((not is_trash_view) and self.is_darkroom)
            self.btn_mark_toggle.setVisible(not is_trash_view)
        if hasattr(self, "btn_tag_popup"):
            self.btn_tag_popup.setVisible(self.is_darkroom and not is_trash_view)

        # 换目录/换上下文时退出对比模式
        self.compare_mode = False
        self.compare_index = -1
        self.compare_pixmap = QPixmap()
        self.compare_pan_offset = QPointF(0, 0)
        self.active_pane = 0
        self.btn_compare.setText(f"🆚 对比模式 ({load_shortcuts()['compare']})")
        self.btn_compare.setStyleSheet(self._COMPARE_BTN_NORMAL)
        self.btn_cmp_left_next.setVisible(False)
        self.btn_cmp_right_prev.setVisible(False)
        self.btn_compare_sync.setVisible(False)
        # 快捷键改绑后，进入检视器时按钮文案即时刷新
        sc = load_shortcuts()
        if not self.is_eye_zoom_mode:
            self.btn_eye_zoom.setText("👁️ 特写")
        self.btn_eye_zoom.setToolTip(f"眼部特写 ({sc.get('eye_zoom', 'R')})")
        self.btn_af_toggle.setText("🎯 对焦")
        self.btn_af_toggle.setToolTip(f"对焦点显示 ({sc.get('af', 'F')})")
        self.btn_compare.setText("🆚 对比")
        self.btn_compare.setToolTip(f"对比模式 ({sc.get('compare', 'C')})")
        self.btn_lock_viewport.setToolTip(f"放大切图锁定 ({sc.get('lock_viewport', 'V')})：切图保持当前放大倍率与位置")
        self.btn_grid_toggle.setToolTip(f"构图辅助线 ({sc.get('grid', 'Q')})")
        self.btn_crop_toggle.setToolTip(f"预裁剪交互模式 ({sc.get('precrop', 'W')})")

        self.filmstrip_model.set_photos(self.photo_list)
        delegate = FilmstripDelegate(self.filmstrip_view, thumb_cache=thumb_cache)
        self.filmstrip_view.setItemDelegate(delegate)

        has_multiple = len(self.photo_list) > 1
        self.btn_prev.setVisible(has_multiple and not self.is_pure_fullscreen)
        self.btn_next.setVisible(has_multiple and not self.is_pure_fullscreen)

        if defer_photo:
            # 先把上下文/工具栏切好，照片本体留到后台任务完成后补入。
            # 调用方只在普通“适配窗口”打开时走这里，目标矩形按 zoom=1/pan=0 预测。
            self._invalidate_crop_on_switch()
            self.current_pixmap = QPixmap()
            self._sooc_pixmap = QPixmap()
            self.zoom_factor = 1.0
            self.pan_offset = QPointF(0, 0)
        else:
            self._load_current_photo()
        self.update_mark_ui(is_marked)

    def update_mark_ui(self, is_marked: bool):
        k_mark = load_shortcuts()['mark']
        if self.is_darkroom:
            # 无论哪种模式，只要在未选状态，统一以温和灰框标记为「○ 未选好片」
            if is_marked:
                self.btn_mark_toggle.setText(f"○ 未选好片 (按 {k_mark} 选入)")
                self.btn_mark_toggle.setStyleSheet("QPushButton { background-color: #18181c; border: 1px solid #52525b; border-radius: 4px; font-weight: bold; padding: 4px 12px; color: #a1a1aa; } QPushButton:hover { background-color: #27272a; border-color: #38bdf8; color: #38bdf8; }")
            else:
                self.btn_mark_toggle.setText(f"★ 已精选好片 (按 {k_mark} 取消)")
                self.btn_mark_toggle.setStyleSheet("QPushButton { background-color: #854d0e; border: 1px solid #facc15; border-radius: 4px; font-weight: bold; padding: 4px 12px; color: #ffffff; } QPushButton:hover { background-color: #a16207; }")
        else:
            if is_marked:
                self.btn_mark_toggle.setText(f"✓ 已选择照片 (按 {load_shortcuts()['mark']} 取消)")
                self.btn_mark_toggle.setStyleSheet("QPushButton { background-color: #0369a1; border: 1px solid #38bdf8; border-radius: 4px; font-weight: bold; padding: 4px 10px; color: #ffffff; }")
            else:
                self.btn_mark_toggle.setText(f"+ 选择照片 (按 {load_shortcuts()['mark']} 勾选)")
                self.btn_mark_toggle.setStyleSheet("QPushButton { background-color: transparent; border: 1px solid #52525b; border-radius: 4px; font-weight: bold; padding: 4px 10px; color: #a1a1aa; } QPushButton:hover { background-color: #27272a; }")

    def update_rating_label(self, rating: int):
        """打星写入成功后即时刷新标题栏星级（跟随激活窗格）"""
        path = self.get_active_path()
        if not path:
            return
        name = Path(path).name
        star_str = "  " + "★" * rating if rating > 0 else ""
        tag = ""
        if self.compare_mode:
            tag = "[左] " if self.active_pane == 0 else "[右] "
        self.lbl_filename.setText(f"{tag}{name}{star_str}")
        self.star_bar.set_rating(rating)
        self._relayout_overlays()

    def _on_star_bar_clicked(self, rating: int):
        path = self.get_active_path()
        if path:
            self.sig_rating_requested.emit(path, rating)

    def _on_mark_toggle_clicked(self):
        p = self.get_active_path()
        if p:
            self.sig_toggle_mark_requested.emit(p)

    def _on_throw_trash_clicked(self):
        p = self.get_active_path()
        if p and self.is_darkroom:
            self.sig_throw_trash_requested.emit(p)

    def _on_restore_trash_clicked(self):
        p = self.get_active_path()
        if p and self.is_darkroom:
            self.sig_restore_trash_requested.emit(p)

    def _on_perm_delete_clicked(self):
        p = self.get_active_path()
        if p and self.is_darkroom:
            self.sig_delete_perm_requested.emit(p)

    def update_tag_badge(self, tags: list):
        if not hasattr(self, "btn_tag_popup"):
            return
        if tags:
            self.btn_tag_popup.setText(f"🏷️ 标签 ({len(tags)}) [E]")
            self.btn_tag_popup.setStyleSheet("QPushButton { background-color: #0c4a6e; border: 1px solid #38bdf8; border-radius: 3px; font-weight: 600; font-size: 11px; padding: 4px 10px; color: #38bdf8; } QPushButton:hover { background-color: #0369a1; color: #ffffff; }")
        else:
            self.btn_tag_popup.setText("🏷️ 标签 [E]")
            self.btn_tag_popup.setStyleSheet("QPushButton { background-color: transparent; border: 1px solid #3f3f46; border-radius: 3px; font-weight: 600; font-size: 11px; padding: 4px 10px; color: #f4f4f5; } QPushButton:hover { background-color: #27272a; border-color: #38bdf8; color: #38bdf8; }")

    def _load_current_photo(self, preloaded=None):
        self._invalidate_crop_on_switch()
        if not (0 <= self.current_index < len(self.photo_list)):
            return

        file_path = self.photo_list[self.current_index]
        _crashlog(f"[viewer] load_photo {file_path}")
        if preloaded is not None:
            rating_val = int(preloaded.get("rating", 0))
            img = preloaded.get("image")
            if not isinstance(img, QImage):
                img = QImage()
            is_raw = bool(preloaded.get("is_raw", False))
        else:
            rating_val = parse_photo_rating(file_path)
            img = load_photo_qimage(file_path)
            is_raw = is_raw_file(file_path)
        self.star_bar.set_rating(rating_val)
        star_str = "  " + "★" * rating_val if rating_val > 0 else ""
        self.lbl_filename.setText(f"{Path(file_path).name}{star_str}")

        _crashlog(f"[viewer] 解码完成 {img.width()}x{img.height()} null={img.isNull()}")
        self.current_pixmap = QPixmap.fromImage(img) if not img.isNull() else QPixmap()
        self._sooc_pixmap = QPixmap(self.current_pixmap)
        if preloaded is not None:
            preview_img = preloaded.get("preview_image")
            if isinstance(preview_img, QImage) and not preview_img.isNull():
                if preview_img is img:
                    self._async_preview_pixmap = QPixmap(self.current_pixmap)
                else:
                    self._async_preview_pixmap = QPixmap.fromImage(preview_img)
            else:
                self._async_preview_pixmap = QPixmap(self.current_pixmap)

        # RAW 硬件解析策略只在系统设置中调节，大图界面永久不显示按钮
        self.btn_raw_mode_toggle.setVisible(False)
        if is_raw:
            if is_raw_decode_enabled() and get_raw_decode_scope() == "full":
                self._trigger_raw_fusion_if_needed(file_path, force=True, half_size=False)

        if preloaded is not None:
            # 解码、EXIF/AF 与脸部定位已在后台任务中完成，GUI 只落地结果。
            self.current_af_boxes = list(preloaded.get("af_boxes") or [])
            loc_res = preloaded.get("loc_res") or {}
            self.current_target_norm = loc_res.get("target_norm", (0.5, 0.5))
            self.current_target_desc = preloaded.get("target_desc") or loc_res.get("target_desc", "画面中心")
            self.current_face_rect = loc_res.get("debug_face_rect")
        elif is_raw:
            # RAW：方向/佳能 AF 框从容器 EXIF 照解；人脸雷达直接跑在内嵌预览上（与显示严格同源）
            orientation = extract_raw_orientation(file_path)
            self.current_af_boxes = extract_canon_af_points(file_path, orientation)
            _crashlog(f"[viewer] 人脸雷达开始(RAW) {file_path}")
            loc_res = FocusInspector.locate_target_from_qimage(img, self.current_af_boxes)
            _crashlog("[viewer] 人脸雷达完成")
            self.current_target_norm = loc_res["target_norm"]
            self.current_target_desc = loc_res["target_desc"] if loc_res["target_desc"] != "画面中心" else "RAW 内嵌预览 (居中)"
            self.current_face_rect = loc_res["debug_face_rect"]
        else:
            _, orientation = extract_exif_thumb_and_orientation(file_path)
            self.current_af_boxes = extract_canon_af_points(file_path, orientation)

            # 【核心：极速雷达瞄准双眼】
            _crashlog(f"[viewer] 人脸雷达开始 {file_path}")
            loc_res = FocusInspector.locate_target(file_path, self.current_af_boxes, orientation)
            _crashlog("[viewer] 人脸雷达完成")
            self.current_target_norm = loc_res["target_norm"]
            self.current_target_desc = loc_res["target_desc"]
            self.current_face_rect = loc_res["debug_face_rect"]

        if self.filmstrip_model.rowCount() > 0:
            idx = self.filmstrip_model.index(self.current_index, 0)
            self.filmstrip_view.setCurrentIndex(idx)
            if self.filmstrip_view.isVisible():
                self.filmstrip_view.scrollTo(idx, QAbstractItemView.EnsureVisible)

        # 【切图视口继承】：特写模式自动锁瞳；锁视口模式保持手动放大倍率与位置
        if self.is_eye_zoom_mode:
            self._apply_eye_zoom()
        elif self.compare_mode:
            # 对比模式切图：保持当前倍率，双格各自夹紧并刷新激活窗格 UI
            self._clamp_all_pans()
            self._sync_zoom_ui()
            self._refresh_active_pane_ui()
            self.update()
        elif self.lock_viewport_on_switch:
            self._clamp_pan_offset()
            self._sync_zoom_ui()
            self._sync_minimap()
            self.lbl_target_badge.setText(f"🔒 视口锁定 ({int(self.zoom_factor * 100)}%)")
            self.lbl_target_badge.setStyleSheet("QLabel { background-color: #0c4a6e; color: #38bdf8; border: 1px solid #0284c7; border-radius: 2px; padding: 1px 6px; font-size: 11px; font-weight: 600; }")
            self._relayout_overlays()
            self.update()
        else:
            self.zoom_factor = 1.0
            self.pan_offset = QPointF(0, 0)
            self._clamp_pan_offset()
            self._sync_zoom_ui()
            self._sync_minimap()
            self.lbl_target_badge.setText(f"🎯 {self.current_target_desc}")
            self.lbl_target_badge.setStyleSheet("QLabel { background-color: #142231; color: #38bdf8; border: 1px solid #0369a1; border-radius: 2px; padding: 1px 6px; font-size: 11px; font-weight: 600; }")
            self._relayout_overlays()
            self.update()

        self.sig_photo_changed.emit(file_path, self.current_index, len(self.photo_list))

    def _refresh_raw_mode_btn_style(self):
        styles = {
            "fast": "QPushButton { background-color: transparent; border: 1px solid transparent; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #71717a; } QPushButton:hover { background-color: #27272e; color: #d4d4d8; }",
            "eye_zoom": "QPushButton { background-color: #0c4a6e; border: 1px solid #0284c7; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #38bdf8; } QPushButton:hover { background-color: #0369a1; }",
            "full": "QPushButton { background-color: #143521; border: 1px solid #16a34a; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #4ade80; } QPushButton:hover { background-color: #15803d; }"
        }
        self.btn_raw_mode_toggle.setText(self._RAW_MODE_NAMES.get(self.raw_mode, "🔍 RAW: 放大解"))
        self.btn_raw_mode_toggle.setStyleSheet(styles.get(self.raw_mode, styles["eye_zoom"]))

    def _toggle_raw_decode_by_key(self):
        """按 S 键即时开/关 RAW 硬件解析，初次开启主动弹窗免责警告"""
        cur_p = self.get_active_path()
        if not is_raw_file(cur_p):
            return

        currently_on = is_raw_decode_enabled()
        target_state = not currently_on

        if target_state and not has_shown_raw_warning():
            ret = QMessageBox.warning(
                self, "RAW 解析与色彩原理说明", RAW_COLOR_WARNING_MSG,
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No
            )
            if ret != QMessageBox.Yes:
                return
            set_shown_raw_warning(True)

        set_raw_decode_enabled(target_state)

        if not target_state:
            # 关：瞬间切回 1080P 纯正原厂草图
            if not self._sooc_pixmap.isNull():
                self.current_pixmap = QPixmap(self._sooc_pixmap)
            self.lbl_target_badge.setText("⚡ RAW: 未解析 (机内图)")
            self.lbl_target_badge.setStyleSheet("QLabel { background-color: #142231; color: #a1a1aa; border: 1px solid #3f3f46; border-radius: 2px; padding: 1px 6px; font-size: 11px; font-weight: 600; }")
            self.btn_raw_mode_toggle.setText("⚡ RAW: 未解析 [S]")
            self.btn_raw_mode_toggle.setStyleSheet("QPushButton { background-color: transparent; border: 1px solid transparent; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #71717a; } QPushButton:hover { background-color: #27272e; color: #d4d4d8; }")
            self.update()
        else:
            # 开：按范围执行解析
            scope = get_raw_decode_scope()
            self.btn_raw_mode_toggle.setText(f"🔬 RAW: {'全解' if scope == 'full' else '特写解'} [S]")
            self.btn_raw_mode_toggle.setStyleSheet("QPushButton { background-color: #143521; border: 1px solid #16a34a; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #4ade80; }")
            self._trigger_raw_fusion_if_needed(cur_p, force=True, half_size=False)

    def _cycle_raw_mode(self):
        """点击按钮轮询切换：放大解 ➔ 全解 ➔ 不解 ➔ 放大解"""
        order = ["eye_zoom", "full", "fast"]
        cur_idx = order.index(self.raw_mode) if self.raw_mode in order else 0
        self.raw_mode = order[(cur_idx + 1) % len(order)]
        set_raw_decode_mode(self.raw_mode)
        self._refresh_raw_mode_btn_style()

        cur_path = self.get_active_path()
        if not is_raw_file(cur_path):
            return

        # 档位即时响应
        if self.raw_mode == "fast":
            # 切换为不解：瞬间还原机内原本的 SOOC 预览
            if not self._sooc_pixmap.isNull():
                self.current_pixmap = QPixmap(self._sooc_pixmap)
                self.lbl_target_badge.setText("⚡ 1080P 机内草图")
                self.lbl_target_badge.setStyleSheet("QLabel { background-color: #142231; color: #a1a1aa; border: 1px solid #3f3f46; border-radius: 2px; padding: 1px 6px; font-size: 11px; font-weight: 600; }")
                self.update()
        elif self.raw_mode == "full":
            # 切换为全解：立即触发全尺寸融合
            self._trigger_raw_fusion_if_needed(cur_path, force=True, half_size=False)
        elif self.raw_mode == "eye_zoom":
            # 切换为放大解：如果是特写中立即触发，否则恢复底图
            if self.is_eye_zoom_mode or self.zoom_factor > 1.2:
                self._trigger_raw_fusion_if_needed(cur_path, force=True, half_size=True)
            elif not self._sooc_pixmap.isNull():
                self.current_pixmap = QPixmap(self._sooc_pixmap)
                self.update()

    def _trigger_raw_fusion_if_needed(self, file_path: str, force: bool = False, half_size: bool = True):
        """核心融合触发器：根据档位将 RAW 传感器的高频细节无缝灌入机内直出图"""
        if not is_raw_file(file_path) or not is_rawpy_available():
            return
        if not force and file_path in self._fused_paths:
            return
        if not force and not is_raw_decode_enabled():
            return

        # 仅对低清预览机型或全解模式触发
        is_low_res = is_low_res_raw_preview(self._sooc_pixmap.toImage())
        if not is_low_res and self.raw_mode != "full" and not force:
            return

        base_img = self._sooc_pixmap.toImage() if not self._sooc_pixmap.isNull() else self.current_pixmap.toImage()
        
        # 建立存续保险：防止旧线程被 Python GC 析构导致 Qt 报 qFatal 闪退
        worker = AsyncRawFusionWorker(file_path, base_img, half_size=False)
        self._active_fusion_workers.add(worker)
        self._raw_fusion_worker = worker

        def _on_fused(path, fused_qimg, w=worker):
            self._active_fusion_workers.discard(w)
            if path == self.get_active_path() and not fused_qimg.isNull():
                self._fused_paths.add(path)
                self.current_pixmap = QPixmap.fromImage(fused_qimg)
                self.update()

        worker.sig_fused_ready.connect(_on_fused)
        worker.finished.connect(lambda w=worker: self._active_fusion_workers.discard(w))
        worker.start()

    def _apply_eye_zoom(self):
        """视网膜自适应特写：对比非同步仅当前格；对比同步时左右同时锁瞳"""
        cur_path = self.get_active_path()
        if cur_path:
            self._trigger_raw_fusion_if_needed(cur_path)

        if self.compare_mode:
            target_panes = (0, 1) if self.compare_sync else (self.active_pane,)
            for pane in target_panes:
                pr = self._pane_rect(pane)
                base_sz = self._get_pane_base_scaled_size(pane)
                face = self.current_face_rect if pane == 0 else self.compare_face_rect
                if face is not None and face.width() > 1e-4 and base_sz.width() > 0:
                    target_face_px = pr.width() * 0.58
                    current_face_px = face.width() * base_sz.width()
                    adaptive_zoom = target_face_px / max(current_face_px, 1.0)
                    pane_zoom = max(1.5, min(10.0, adaptive_zoom))
                else:
                    pane_zoom = 2.5

                self._set_pane_zoom(pane, pane_zoom)
                self._set_pane_eye_zoom(pane, True)

                bs = self._get_pane_base_scaled_size(pane)
                nx, ny = self.current_target_norm if pane == 0 else self.compare_target_norm
                draw_w = bs.width() * pane_zoom
                draw_h = bs.height() * pane_zoom
                self._set_pane_pan(pane, QPointF((0.5 - nx) * draw_w, (0.5 - ny) * draw_h))
                self._clamp_pane_pan(pane)
            self._sync_zoom_ui()
            self._sync_eye_zoom_ui()
            self.update()
        else:
            self.is_eye_zoom_mode = True
            base_sz = self._get_base_scaled_size()
            if self.current_face_rect is not None and self.current_face_rect.width() > 1e-4 and base_sz.width() > 0:
                target_face_px = self.width() * 0.58
                current_face_px = self.current_face_rect.width() * base_sz.width()
                adaptive_zoom = target_face_px / max(current_face_px, 1.0)
                self.zoom_factor = max(1.5, min(10.0, adaptive_zoom))
            else:
                self.zoom_factor = 2.5

            draw_w = base_sz.width() * self.zoom_factor
            draw_h = base_sz.height() * self.zoom_factor
            nx, ny = self.current_target_norm
            if self.crop_preview_active and self._committed_crop_rect is not None:
                cr = self._committed_crop_rect
                nx_c = (nx - cr.x()) / max(1e-4, cr.width())
                ny_c = (ny - cr.y()) / max(1e-4, cr.height())
                if 0.0 <= nx_c <= 1.0 and 0.0 <= ny_c <= 1.0:
                    nx, ny = nx_c, ny_c
                else:
                    nx, ny = 0.5, 0.5
            self.pan_offset = QPointF((0.5 - nx) * draw_w, (0.5 - ny) * draw_h)
            self._clamp_pan_offset()
            self._sync_zoom_ui()
            self._sync_minimap()
            self._sync_eye_zoom_ui()
            self.update()

    def _reset_to_fit(self):
        """退出特写，还原适配全景（对比同步模式下左右一并还原）"""
        if self.compare_mode:
            target_panes = (0, 1) if self.compare_sync else (self.active_pane,)
            for pane in target_panes:
                self._set_pane_zoom(pane, 1.0)
                self._set_pane_eye_zoom(pane, False)
                self._set_pane_pan(pane, QPointF(0, 0))
                self._clamp_pane_pan(pane)
            self._sync_zoom_ui()
            self._sync_eye_zoom_ui()
            self.update()
        else:
            self.is_eye_zoom_mode = False
            self.zoom_factor = 1.0
            self.pan_offset = QPointF(0, 0)
            self._clamp_pan_offset()
            self._sync_zoom_ui()
            self._sync_minimap()
            self._sync_eye_zoom_ui()
            self.update()

    def _toggle_compare_sync(self):
        """对比模式：开关左右窗格锁定同步"""
        self.compare_sync = not self.compare_sync
        if self.compare_sync:
            self.btn_compare_sync.setText("🔗 已同步")
            self.btn_compare_sync.setStyleSheet(self._SYNC_BTN_ACTIVE)
            if self.compare_mode:
                src = self.active_pane
                dst = 1 - src
                self._set_pane_zoom(dst, self._pane_zoom(src))
                src_pan = self.compare_pan_offset if src == 1 else self.pan_offset
                self._set_pane_pan(dst, src_pan)
                self._clamp_pane_pan(dst)
                self._sync_zoom_ui()
                self.update()
        else:
            self.btn_compare_sync.setText("🔗 同步")
            self.btn_compare_sync.setStyleSheet(self._SYNC_BTN_NORMAL)

    def _toggle_lock_viewport(self):
        """放大切图锁定：切图时保持当前手动放大倍率与平移位置"""
        self.lock_viewport_on_switch = not self.lock_viewport_on_switch
        if self.lock_viewport_on_switch:
            self.btn_lock_viewport.setText("🔒 锁视口")
            self.btn_lock_viewport.setStyleSheet(self._LOCK_VP_ACTIVE)
        else:
            self.btn_lock_viewport.setText("🔓 锁视口")
            self.btn_lock_viewport.setStyleSheet(self._LOCK_VP_NORMAL)

    def _toggle_burst_scope(self):
        """穿透切换：仅连拍组内 ⇄ 穿透全卷观察连拍外的照片"""
        if not self.burst_group_photos or not self.full_photo_list:
            return

        cur_p = self.get_active_path()

        if not self.is_viewing_all_photos:
            # 切到全卷浏览
            self.is_viewing_all_photos = True
            new_idx = self.full_photo_list.index(cur_p) if cur_p in self.full_photo_list else 0
            self.photo_list = list(self.full_photo_list)
            self.current_index = new_idx
            self.btn_burst_scope.setText("🌐 观察连拍外")
            self.btn_burst_scope.setStyleSheet(self._SCOPE_BTN_ALL)
        else:
            # 切回连拍组内
            self.is_viewing_all_photos = False
            new_idx = self.burst_group_photos.index(cur_p) if cur_p in self.burst_group_photos else 0
            self.photo_list = list(self.burst_group_photos)
            self.current_index = new_idx
            self.btn_burst_scope.setText(f"📦 连拍内 ({len(self.burst_group_photos)})")
            self.btn_burst_scope.setStyleSheet(self._SCOPE_BTN_BURST)

        self.filmstrip_model.set_photos(self.photo_list)
        self._load_current_photo()
        self._relayout_overlays()

    def _toggle_eye_zoom(self):
        """特写开关：依据当前激活窗格的倍率独立切换特写/还原"""
        pane = self.active_pane if self.compare_mode else 0
        cur_z = self._pane_zoom(pane)
        cur_eye = self._is_pane_eye_zoom(pane)
        # 核心逻辑：当前窗口处于特写且已放大，按下必定还原！否则进入特写！
        if cur_eye and cur_z > 1.2:
            self._reset_to_fit()
        else:
            self._apply_eye_zoom()

    def get_active_path(self) -> str:
        """当前激活窗格（鼠标最后点击的一侧）的照片路径；普通模式即主照片"""
        idx = self.current_index
        if self.compare_mode and self.active_pane == 1:
            idx = self.compare_index
        if 0 <= idx < len(self.photo_list):
            return self.photo_list[idx]
        return ""

    def _view_height(self) -> int:
        """照片可用视口高度：非全屏时扣除底部 30px 底栏，绝不挡图"""
        hint_h = 30 if getattr(self, "viewer_bottom_bar", None) and self.viewer_bottom_bar.isVisible() else 0
        return max(1, self.height() - hint_h)

    def _pane_rect(self, pane: int) -> QRectF:
        """窗格几何：普通模式=可用视口；对比模式 0=左半 1=右半"""
        vh = self._view_height()
        if not self.compare_mode:
            return QRectF(0, 0, self.width(), vh)
        half = self.width() // 2
        if pane == 0:
            return QRectF(0, 0, half, vh)
        return QRectF(half, 0, self.width() - half, vh)

    def _get_display_pixmap(self) -> QPixmap:
        if self.crop_preview_active and not self._crop_preview_pixmap.isNull() and not self.compare_mode:
            return self._crop_preview_pixmap
        return self.current_pixmap

    def _pane_pixmap(self, pane: int) -> QPixmap:
        return self.compare_pixmap if (self.compare_mode and pane == 1) else self._get_display_pixmap()

    def _pane_index(self, pane: int) -> int:
        return self.compare_index if (self.compare_mode and pane == 1) else self.current_index

    def _set_pane_pan(self, pane: int, pan: QPointF):
        """设置指定窗格的独立平移偏移量"""
        if self.compare_mode and pane == 1:
            self.compare_pan_offset = QPointF(pan)
        else:
            self.pan_offset = QPointF(pan)

    def _pane_zoom(self, pane: int) -> float:
        """获取指定窗格的独立缩放倍率"""
        return self.compare_zoom_factor if (self.compare_mode and pane == 1) else self.zoom_factor

    def _set_pane_zoom(self, pane: int, zoom: float):
        """设置指定窗格的独立缩放倍率"""
        if self.compare_mode and pane == 1:
            self.compare_zoom_factor = zoom
        else:
            self.zoom_factor = zoom

    def _is_pane_eye_zoom(self, pane: int) -> bool:
        """获取指定窗格是否处于眼部特写状态"""
        return self.compare_eye_zoom_mode if (self.compare_mode and pane == 1) else self.is_eye_zoom_mode

    def _set_pane_eye_zoom(self, pane: int, is_zoom: bool):
        """设置指定窗格的眼部特写状态"""
        if self.compare_mode and pane == 1:
            self.compare_eye_zoom_mode = is_zoom
        else:
            self.is_eye_zoom_mode = is_zoom

    def _sync_eye_zoom_ui(self):
        """根据当前激活窗格的状态，动态刷新右上角按钮与徽章"""
        pane = self.active_pane if self.compare_mode else 0
        is_zoom = self._is_pane_eye_zoom(pane)
        z = self._pane_zoom(pane)
        desc = getattr(self, "current_target_desc", "双眼") if pane == 0 else getattr(self, "compare_target_desc", "双眼")

        if is_zoom and z > 1.2:
            self.btn_eye_zoom.setText("🔍 还原")
            self.btn_eye_zoom.setStyleSheet(self._EYE_BTN_ACTIVE)
            self.lbl_target_badge.setText(f"🎯 {int(z * 100)}% 锁定")
            self.lbl_target_badge.setStyleSheet("QLabel { background-color: #0369a1; color: #ffffff; border: 1px solid #38bdf8; border-radius: 2px; padding: 1px 6px; font-size: 11px; font-weight: 600; }")
        else:
            self.btn_eye_zoom.setText("👁️ 特写")
            self.btn_eye_zoom.setStyleSheet(self._EYE_BTN_NORMAL)
            self.lbl_target_badge.setText(f"🎯 {desc}")
            self.lbl_target_badge.setStyleSheet("QLabel { background-color: #142231; color: #38bdf8; border: 1px solid #0369a1; border-radius: 2px; padding: 1px 6px; font-size: 11px; font-weight: 600; }")

    def _get_pane_base_scaled_size(self, pane: int) -> QSizeF:
        """指定窗格内照片 letterbox 适配后的基准尺寸"""
        pm = self._pane_pixmap(pane)
        if pm.isNull():
            return QSizeF(0, 0)
        pr = self._pane_rect(pane)
        if pr.width() <= 0 or pr.height() <= 0:
            return QSizeF(0, 0)
        scale = min(pr.width() / pm.width(), pr.height() / pm.height())
        return QSizeF(pm.width() * scale, pm.height() * scale)

    def _clamp_pane_pan(self, pane: int):
        """夹紧平移量：保证平移自由度，超界限制边缘，杜绝强制锁死(0.0)导致无法平移！"""
        if self._pane_pixmap(pane).isNull():
            return
        base_sz = self._get_pane_base_scaled_size(pane)
        z = self._pane_zoom(pane)
        draw_w = base_sz.width() * z
        draw_h = base_sz.height() * z
        pr = self._pane_rect(pane)
        pan = QPointF(self.compare_pan_offset if (self.compare_mode and pane == 1) else self.pan_offset)

        # 动态裕量：不论是否超界，都留出充足的漫游空间，消除假死
        limit_x = max(abs(draw_w - pr.width()) / 2.0, pr.width() * 0.4) + 60.0
        limit_y = max(abs(draw_h - pr.height()) / 2.0, pr.height() * 0.4) + 60.0

        pan.setX(max(-limit_x, min(limit_x, pan.x())))
        pan.setY(max(-limit_y, min(limit_y, pan.y())))

        self._set_pane_pan(pane, pan)

    def _clamp_all_pans(self):
        self._clamp_pane_pan(0)
        if self.compare_mode:
            self._clamp_pane_pan(1)

    def _route_pan_delta(self, delta: QPointF):
        """位移路由：对比模式非同步时物理隔离；开启同步时左右同步平移"""
        if self.compare_mode:
            if self.compare_sync:
                self.pan_offset += delta
                self.compare_pan_offset += delta
                self._clamp_all_pans()
            else:
                pan = QPointF(self.compare_pan_offset if self.active_pane == 1 else self.pan_offset)
                self._set_pane_pan(self.active_pane, pan + delta)
                self._clamp_pane_pan(self.active_pane)
        else:
            self.pan_offset += delta
            self._clamp_pan_offset()
        self._sync_minimap()
        self.update()

    def _refresh_active_pane_ui(self):
        """对比模式下：标题栏/打星条/标记按钮同步到激活窗格的照片"""
        if not self.compare_mode:
            return
        path = self.get_active_path()
        if not path:
            return
        rating_val = parse_photo_rating(path)
        self.star_bar.set_rating(rating_val)
        star_str = "  " + "★" * rating_val if rating_val > 0 else ""
        tag = "[左] " if self.active_pane == 0 else "[右] "
        self.lbl_filename.setText(f"{tag}{Path(path).name}{star_str}")
        self._relayout_overlays()

    def _toggle_compare(self):
        """对比模式：左右分屏，右格自动选下一张；键盘/打星/标记跟随鼠标最后点击的窗格"""
        if not self.photo_list:
            return
        if not self.compare_mode:
            if len(self.photo_list) < 2:
                return
            self._invalidate_crop_on_switch()
            self.compare_mode = True
            self.active_pane = 0
            self.compare_index = (self.current_index + 1) % len(self.photo_list)
            self._load_compare_photo(self.compare_index)
            self.compare_pan_offset = QPointF(self.pan_offset)
            self.btn_compare.setText("🆚 退出对比")
            self.btn_compare.setStyleSheet(self._COMPARE_BTN_ACTIVE)
            self.btn_compare_sync.setVisible(True)
            if self.compare_sync:
                self.compare_zoom_factor = self.zoom_factor
                self.compare_pan_offset = QPointF(self.pan_offset)
            self.minimap.setVisible(False)
            show_arrows = not self.is_pure_fullscreen
            self.btn_cmp_left_next.setVisible(show_arrows)
            self.btn_cmp_right_prev.setVisible(show_arrows)
            if self.is_eye_zoom_mode:
                self._apply_eye_zoom()
            else:
                self._clamp_all_pans()
            self._refresh_active_pane_ui()
        else:
            self.compare_mode = False
            self.btn_compare.setText("🆚 对比")
            self.btn_compare.setStyleSheet(self._COMPARE_BTN_NORMAL)
            self.btn_compare_sync.setVisible(False)
            self.minimap.setVisible(not self.is_pure_fullscreen or self.zoom_factor > 1.05)
            self.btn_cmp_left_next.setVisible(False)
            self.btn_cmp_right_prev.setVisible(False)
            # 退出对比后标题栏还原为主照片
            if 0 <= self.current_index < len(self.photo_list):
                path = self.photo_list[self.current_index]
                rating_val = parse_photo_rating(path)
                self.star_bar.set_rating(rating_val)
                star_str = "  " + "★" * rating_val if rating_val > 0 else ""
                self.lbl_filename.setText(f"{Path(path).name}{star_str}")
                self.sig_toggle_mark_requested.emit("__CHECK_STATE__")
            self._clamp_pan_offset()
        self._sync_zoom_ui()
        self._relayout_overlays()
        self.update()

    def _load_compare_photo(self, index: int):
        """加载右格对比照片：解码、佳能 AF 框、双眼锚点（与左格同一空间体系）"""
        if not (0 <= index < len(self.photo_list)):
            self.compare_pixmap = QPixmap()
            return
        self.compare_index = index
        file_path = self.photo_list[index]

        img = load_photo_qimage(file_path)
        self.compare_pixmap = QPixmap.fromImage(img) if not img.isNull() else QPixmap()

        if is_raw_file(file_path):
            orientation = extract_raw_orientation(file_path)
            self.compare_af_boxes = extract_canon_af_points(file_path, orientation)
            loc_res = FocusInspector.locate_target_from_qimage(img, self.compare_af_boxes)
            self.compare_target_norm = loc_res["target_norm"]
            self.compare_target_desc = loc_res.get("target_desc", "画面中心")
            self.compare_face_rect = loc_res["debug_face_rect"]
        else:
            _, orientation = extract_exif_thumb_and_orientation(file_path)
            self.compare_af_boxes = extract_canon_af_points(file_path, orientation)

            loc_res = FocusInspector.locate_target(file_path, self.compare_af_boxes, orientation)
            self.compare_target_norm = loc_res["target_norm"]
            self.compare_target_desc = loc_res.get("target_desc", "画面中心")
            self.compare_face_rect = loc_res["debug_face_rect"]

        if not self.is_eye_zoom_mode and not self.lock_viewport_on_switch and not self.compare_sync:
            self.compare_zoom_factor = 1.0
            self.compare_pan_offset = QPointF(0, 0)


    def _on_edge_prev(self):
        """左边缘 ‹：对比模式=左格上一张；普通模式=主照片上一张"""
        if self.compare_mode:
            self._pane_step(0, -1)
        else:
            self.prev_image()

    def _on_edge_next(self):
        """右边缘 ›：对比模式=右格下一张；普通模式=主照片下一张"""
        if self.compare_mode:
            self._pane_step(1, 1)
        else:
            self.next_image()

    def _pane_step(self, pane: int, delta: int):
        """箭头按钮翻页：先把激活窗格切到按钮所属的一侧（键盘焦点跟随），再翻页"""
        if self.active_pane != pane:
            self.active_pane = pane
            self._refresh_active_pane_ui()
        self._compare_step(delta, pane=pane)

    def _compare_step(self, delta: int, pane: int = None):
        """对比模式翻页：翻动指定窗格（默认激活窗格）的照片，自动跳过另一窗格正在看的照片"""
        n = len(self.photo_list)
        if n < 2:
            return
        if pane is None:
            pane = self.active_pane
        other = self.compare_index if pane == 0 else self.current_index
        idx = (self.current_index if pane == 0 else self.compare_index) + delta
        while 0 <= idx < n and idx == other:
            idx += delta
        if not (0 <= idx < n):
            return

        if pane == 0:
            self.current_index = idx
            self._load_current_photo()
        else:
            self._load_compare_photo(idx)
            if self.is_eye_zoom_mode:
                self._apply_eye_zoom()
            else:
                self._clamp_all_pans()
            self._refresh_active_pane_ui()
            self.update()
        self.sig_toggle_mark_requested.emit("__CHECK_STATE__")

    def _zoom_compare_pane(self, cursor_pos: QPointF, multiplier: float):
        """对比模式缩放：以光标所在窗格为锚；非特写时双格共享位移"""
        old_zoom = self.zoom_factor
        new_zoom = max(0.75, min(10.0, old_zoom * multiplier))
        if abs(new_zoom - old_zoom) < 1e-4:
            return

        pane = 1 if self._pane_rect(1).contains(cursor_pos) else 0
        pr = self._pane_rect(pane)
        base_sz = self._get_pane_base_scaled_size(pane)
        if base_sz.width() <= 0:
            return
        pan = self.compare_pan_offset if pane == 1 else self.pan_offset

        old_left = pr.x() + (pr.width() - base_sz.width() * old_zoom) / 2.0 + pan.x()
        old_top = pr.y() + (pr.height() - base_sz.height() * old_zoom) / 2.0 + pan.y()
        rel_x = (cursor_pos.x() - old_left) / old_zoom
        rel_y = (cursor_pos.y() - old_top) / old_zoom

        self.zoom_factor = new_zoom

        new_left = cursor_pos.x() - rel_x * new_zoom
        new_top = cursor_pos.y() - rel_y * new_zoom
        new_pan = QPointF(
            new_left - pr.x() - (pr.width() - base_sz.width() * new_zoom) / 2.0,
            new_top - pr.y() - (pr.height() - base_sz.height() * new_zoom) / 2.0
        )
        self._set_pane_pan(pane, new_pan)
        self._clamp_pane_pan(pane)
        self._sync_zoom_ui()
        self.update()

    def prev_image(self):
        if self.compare_mode:
            self._compare_step(-1)
            return
        if self.current_index > 0:
            self.current_index -= 1
            self._load_current_photo()
            self.sig_toggle_mark_requested.emit("__CHECK_STATE__")

    def next_image(self):
        if self.compare_mode:
            self._compare_step(1)
            return
        if self.current_index < len(self.photo_list) - 1:
            self.current_index += 1
            self._load_current_photo()
            self.sig_toggle_mark_requested.emit("__CHECK_STATE__")

    def _on_back_clicked(self):
        if self.compare_mode:
            self._toggle_compare()
            return
        self._invalidate_crop_on_switch()
        self.sig_back_to_gallery.emit(self.current_index)

    def _toggle_filmstrip(self):
        is_vis = not self.filmstrip_view.isVisible()
        self.filmstrip_view.setVisible(is_vis)
        self.btn_filmstrip_toggle.setText("🎞️ 隐藏胶卷" if is_vis else "🎞️ 胶卷底片")
        self._relayout_overlays()

        if is_vis:
            self.filmstrip_view.doItemsLayout()
            if self.filmstrip_model.rowCount() > 0:
                idx = self.filmstrip_model.index(self.current_index, 0)
                self.filmstrip_view.setCurrentIndex(idx)
                self.filmstrip_view.scrollTo(idx, QAbstractItemView.EnsureVisible)

    def _toggle_fullscreen(self):
        self.sig_toggle_cinema_fullscreen.emit()

    def set_pure_fullscreen_mode(self, is_pure: bool):
        self.is_pure_fullscreen = is_pure
        for w in [self.btn_back, self.lbl_filename, self.lbl_target_badge, self.zoom_box, self.tool_box, self.filmstrip_view, self.star_bar, self.viewer_bottom_bar]:
            w.setVisible(not is_pure)
        if not is_pure:
            self._relayout_overlays()

        has_multiple = len(self.photo_list) > 1
        self.btn_prev.setVisible(has_multiple and not is_pure)
        self.btn_next.setVisible(has_multiple and not is_pure)
        self.btn_cmp_left_next.setVisible(has_multiple and not is_pure and self.compare_mode)
        self.btn_cmp_right_prev.setVisible(has_multiple and not is_pure and self.compare_mode)

        if is_pure:
            self.minimap.setVisible(self.zoom_factor > 1.05 and not self.compare_mode)
        else:
            self.minimap.setVisible(not self.compare_mode)
        self.update()

    

    def _on_filmstrip_item_clicked(self, index: QModelIndex):
        self.setFocus()  # 确保点击底片后焦点立刻回到检视器
        if not index.isValid():
            return
        if not index.isValid():
            return
        if self.compare_mode:
            row = index.row()
            other = self.compare_index if self.active_pane == 0 else self.current_index
            if row == other:
                return  # 不能和另一窗格看同一张
            if self.active_pane == 0:
                if row != self.current_index:
                    self.current_index = row
                    self._load_current_photo()
            else:
                if row != self.compare_index:
                    self._load_compare_photo(row)
                    if self.is_eye_zoom_mode:
                        self._apply_eye_zoom()
                    else:
                        self._clamp_all_pans()
                    self._refresh_active_pane_ui()
                    self.update()
            self.sig_toggle_mark_requested.emit("__CHECK_STATE__")
            return
        if index.row() != self.current_index:
            self.current_index = index.row()
            self._load_current_photo()
            self.sig_toggle_mark_requested.emit("__CHECK_STATE__")

    def _show_preset_menu(self):
        menu = QMenu(self)
        menu.setStyleSheet("QMenu { background-color: #18181b; border: 1px solid #3f3f46; color: #e4e4e7; padding: 4px; } QMenu::item:selected { background-color: #0284c7; color: #ffffff; }")
        presets = [
            ("🔲 适配窗口 (居中)", 1.0),
            ("👁️ 双眼特写 (250%)", 2.5),
            ("🔍 100% 原始像素", 1.0),
            ("🔎 200%", 2.0),
            ("🔎 400%", 4.0),
        ]
        for text, factor in presets:
            action = QAction(text, self)
            if factor == 2.5:
                action.triggered.connect(lambda checked=False: self._apply_eye_zoom())
            else:
                action.triggered.connect(lambda checked=False, f=factor: self._apply_target_zoom(f))
            menu.addAction(action)
        menu.exec(self.btn_zoom_menu.mapToGlobal(QPoint(0, self.btn_zoom_menu.height())))

    def _apply_target_zoom(self, target_factor: float):
        self.zoom_factor = max(0.75, min(10.0, target_factor))
        self.pan_offset = QPointF(0, 0)
        self._clamp_pan_offset()
        self._sync_zoom_ui()
        self._sync_minimap()
        self.update()

    def _on_zoom_text_committed(self):
        text = self.edit_zoom.text().replace("%", "").strip()
        try:
            val = float(text)
            val = max(75.0, min(1000.0, val))
            self._apply_target_zoom(val / 100.0)
        except ValueError:
            self._sync_zoom_ui()

    def _sync_zoom_ui(self):
        z = self._pane_zoom(self.active_pane) if self.compare_mode else self.zoom_factor
        pct = int(z * 100)
        self.edit_zoom.setText(f"{pct}%")
        self.slider_zoom.blockSignals(True)
        self.slider_zoom.setValue(pct)
        self.slider_zoom.blockSignals(False)

    def _clamp_pan_offset(self):
        self._clamp_pane_pan(0)

    def _get_base_scaled_size(self) -> QSizeF:
        disp_pm = self._get_display_pixmap()
        if disp_pm.isNull():
            return QSizeF(0, 0)
        win_w, win_h = self.width(), self._view_height()
        pix_w, pix_h = disp_pm.width(), disp_pm.height()
        scale = min(win_w / pix_w, win_h / pix_h)
        return QSizeF(pix_w * scale, pix_h * scale)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.fillRect(self.rect(), QColor("#050507"))

        if self._zoom_transition_cover:
            # 放大进场动画期间只保留检视器底色，照片由顶层 PhotoZoomTransition 绘制
            return

        if self.compare_mode:
            self._paint_compare(painter)
            return

        disp_pm = self._get_display_pixmap()
        if disp_pm.isNull():
            painter.setPen(QColor("#71717a"))
            painter.drawText(self.rect(), Qt.AlignCenter, "无法解析原图数据")
            return

        base_sz = self._get_base_scaled_size()
        draw_w = base_sz.width() * self.zoom_factor
        draw_h = base_sz.height() * self.zoom_factor

        win_w, win_h = self.width(), self._view_height()
        painter.setClipRect(0, 0, win_w, win_h)
        draw_x = (win_w - draw_w) / 2.0 + self.pan_offset.x()
        draw_y = (win_h - draw_h) / 2.0 + self.pan_offset.y()

        painter.drawPixmap(QRectF(draw_x, draw_y, draw_w, draw_h).toRect(), disp_pm)

        # 诺基亚构图辅助线 (若开启裁切模式，自动隐藏全局线，避免打架)
        if self.grid_mode > 0 and not self.crop_active:
            painter.device().spiral_orientation = getattr(self, "spiral_orientation", 0)
            self._draw_lumia_grid(painter, QRectF(draw_x, draw_y, draw_w, draw_h), self.grid_mode)

        # 2. 交互式预裁剪 50% 阴影遮罩渲染
        if self.crop_active:
            self._draw_interactive_crop(painter, QRectF(draw_x, draw_y, draw_w, draw_h))

        if self.show_af_points and self.current_af_boxes and not self.crop_preview_active:
            painter.setRenderHint(QPainter.Antialiasing)
            for box_data in self.current_af_boxes:
                norm_r = box_data["rect"]
                bx = draw_x + norm_r.x() * draw_w
                by = draw_y + norm_r.y() * draw_h
                bw = norm_r.width() * draw_w
                bh = norm_r.height() * draw_h
                target_rect = QRectF(bx, by, bw, bh)

                is_in_focus = box_data["in_focus"]
                pen_color = QColor("#22c55e") if is_in_focus else QColor("#eab308")

                painter.setPen(QPen(pen_color, 1.5))
                painter.setBrush(QColor(34, 197, 94, 28) if is_in_focus else Qt.NoBrush)
                painter.drawRect(target_rect)

                corner_len = min(14.0, bw * 0.25, bh * 0.25)
                painter.setPen(QPen(pen_color, 2.5))
                painter.drawLine(QPointF(bx, by), QPointF(bx + corner_len, by))
                painter.drawLine(QPointF(bx, by), QPointF(bx, by + corner_len))
                painter.drawLine(QPointF(bx + bw, by), QPointF(bx + bw - corner_len, by))
                painter.drawLine(QPointF(bx + bw, by), QPointF(bx + bw, by + corner_len))
                painter.drawLine(QPointF(bx, by + bh), QPointF(bx + corner_len, by + bh))
                painter.drawLine(QPointF(bx, by + bh), QPointF(bx, by + bh - corner_len))
                painter.drawLine(QPointF(bx + bw, by + bh), QPointF(bx + bw - corner_len, by + bh))
                painter.drawLine(QPointF(bx + bw, by + bh), QPointF(bx + bw, by + bh - corner_len))

        # 绘制人脸雷达目标指示框（遵循设置项开关，且彻底移除文字干扰）
        settings = QSettings("AnicropGeeks", "AnicropStudio")
        show_face_rect = settings.value("show_face_radar_rect", True, type=bool)
        if show_face_rect and self.show_af_points and self.current_face_rect and not self.is_eye_zoom_mode and not self.crop_preview_active:
            fr = self.current_face_rect
            fx = draw_x + fr.x() * draw_w
            fy = draw_y + fr.y() * draw_h
            fw = fr.width() * draw_w
            fh = fr.height() * draw_h
            painter.setPen(QPen(QColor("#38bdf8"), 1.2, Qt.DashLine))
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(QRectF(fx, fy, fw, fh))

    def _paint_compare(self, painter: QPainter):
        """对比模式绘制：左右双窗格各自 letterbox 绘制 + AF 框 + 激活高亮边 + 窗格顶标 + 中缝"""
        for pane in (0, 1):
            pr = self._pane_rect(pane)
            pm = self._pane_pixmap(pane)
            painter.fillRect(pr, QColor("#050507"))

            if pm.isNull():
                painter.setPen(QColor("#71717a"))
                painter.drawText(pr, Qt.AlignCenter, "无法解析原图数据")
            else:
                base_sz = self._get_pane_base_scaled_size(pane)
                z = self._pane_zoom(pane)
                draw_w = base_sz.width() * z
                draw_h = base_sz.height() * z
                pan = self.pan_offset if pane == 0 else self.compare_pan_offset
                draw_x = pr.x() + (pr.width() - draw_w) / 2.0 + pan.x()
                draw_y = pr.y() + (pr.height() - draw_h) / 2.0 + pan.y()

                painter.save()
                painter.setClipRect(pr)
                painter.drawPixmap(QRectF(draw_x, draw_y, draw_w, draw_h).toRect(), pm)

                if self.grid_mode > 0 and not self.crop_active:
                    painter.device().spiral_orientation = getattr(self, "spiral_orientation", 0)
                    self._draw_lumia_grid(painter, QRectF(draw_x, draw_y, draw_w, draw_h), self.grid_mode)

                af_boxes = self.current_af_boxes if pane == 0 else self.compare_af_boxes
                if self.show_af_points and af_boxes:
                    painter.setRenderHint(QPainter.Antialiasing)
                    for box_data in af_boxes:
                        norm_r = box_data["rect"]
                        bx = draw_x + norm_r.x() * draw_w
                        by = draw_y + norm_r.y() * draw_h
                        bw = norm_r.width() * draw_w
                        bh = norm_r.height() * draw_h
                        target_rect = QRectF(bx, by, bw, bh)

                        is_in_focus = box_data["in_focus"]
                        pen_color = QColor("#22c55e") if is_in_focus else QColor("#eab308")

                        painter.setPen(QPen(pen_color, 1.5))
                        painter.setBrush(QColor(34, 197, 94, 28) if is_in_focus else Qt.NoBrush)
                        painter.drawRect(target_rect)

                        corner_len = min(14.0, bw * 0.25, bh * 0.25)
                        painter.setPen(QPen(pen_color, 2.5))
                        painter.drawLine(QPointF(bx, by), QPointF(bx + corner_len, by))
                        painter.drawLine(QPointF(bx, by), QPointF(bx, by + corner_len))
                        painter.drawLine(QPointF(bx + bw, by), QPointF(bx + bw - corner_len, by))
                        painter.drawLine(QPointF(bx + bw, by), QPointF(bx + bw, by + corner_len))
                        painter.drawLine(QPointF(bx, by + bh), QPointF(bx + corner_len, by + bh))
                        painter.drawLine(QPointF(bx, by + bh), QPointF(bx, by + bh - corner_len))
                        painter.drawLine(QPointF(bx + bw, by + bh), QPointF(bx + bw - corner_len, by + bh))
                        painter.drawLine(QPointF(bx + bw, by + bh), QPointF(bx + bw, by + bh - corner_len))

                face_rect = self.current_face_rect if pane == 0 else self.compare_face_rect
                settings = QSettings("AnicropGeeks", "AnicropStudio")
                show_face_rect = settings.value("show_face_radar_rect", True, type=bool)
                if show_face_rect and self.show_af_points and face_rect and not self.is_eye_zoom_mode:
                    fx = draw_x + face_rect.x() * draw_w
                    fy = draw_y + face_rect.y() * draw_h
                    fw = face_rect.width() * draw_w
                    fh = face_rect.height() * draw_h
                    painter.setPen(QPen(QColor("#38bdf8"), 1.2, Qt.DashLine))
                    painter.setBrush(Qt.NoBrush)
                    painter.drawRect(QRectF(fx, fy, fw, fh))

                painter.restore()

            # 激活窗格高亮边框
            if pane == self.active_pane:
                painter.setPen(QPen(QColor("#38bdf8"), 2))
                painter.setBrush(Qt.NoBrush)
                painter.drawRect(pr.adjusted(1, 1, -2, -2))

            # 窗格顶标
            idx = self._pane_index(pane)
            if 0 <= idx < len(self.photo_list):
                tag = "[左] " if pane == 0 else "[右] "
                painter.setFont(QFont("Segoe UI", 10, QFont.Bold))
                painter.setPen(QColor("#38bdf8") if pane == self.active_pane else QColor("#a1a1aa"))
                painter.drawText(pr.adjusted(12, 40, -12, 0), Qt.AlignTop | Qt.AlignLeft, tag + Path(self.photo_list[idx]).name)

        # 中缝分割线
        cx = self.width() // 2
        painter.setPen(QPen(QColor("#3f3f46"), 1))
        painter.drawLine(cx, 0, cx, self.height())

    def wheelEvent(self, event: QWheelEvent):
        # 1. 对比模式：自动将当前操作窗口对准鼠标悬停的图
        if self.compare_mode and not self.is_aiming:
            hover_pane = 1 if self._pane_rect(1).contains(event.position()) else 0
            if hover_pane != self.active_pane:
                self.active_pane = hover_pane
                self._refresh_active_pane_ui()
                self._sync_zoom_ui()
                self._sync_eye_zoom_ui()

        # 【COD 可变倍率瞄准镜】：长按右键开镜状态下，滚轮直接增减狙击镜放大倍率！
        if self.is_aiming:
            delta = event.angleDelta().y() or event.angleDelta().x()
            if delta != 0:
                mult = 1.15 if delta > 0 else (1.0 / 1.15)
                self.aim_zoom_factor = max(1.5, min(10.0, self.aim_zoom_factor * mult))
                if self._aim_panned:
                    anchor_pt = self._pane_rect(self.active_pane).center() if self.compare_mode else QPointF(self.width() / 2.0, self._view_height() / 2.0)
                else:
                    anchor_pt = self.aim_anchor_local
                if self.compare_mode:
                    self._zoom_compare_at_cursor(self.active_pane, anchor_pt, mult)
                else:
                    self._zoom_at_cursor(anchor_pt, mult)
            event.accept()
            return

        # 2. 按住 Ctrl + 滚轮 = 严格以光标为锚点顺滑缩放 (零漂移、指哪打哪！)
        if event.modifiers() & Qt.ControlModifier:
            delta = event.angleDelta().y()
            if delta != 0:
                zoom_multiplier = 1.15 if delta > 0 else (1.0 / 1.15)
                if self.compare_mode:
                    self._zoom_compare_at_cursor(self.active_pane, event.position(), zoom_multiplier)
                else:
                    self._zoom_at_cursor(event.position(), zoom_multiplier)
            event.accept()
        # 3. 按住 Shift + 滚轮 = 水平左右平移
        elif event.modifiers() & Qt.ShiftModifier:
            h_delta = event.angleDelta().y() / 2.0 or event.angleDelta().x() / 2.0
            self._route_pan_delta(QPointF(h_delta, 0))
            event.accept()
        # 4. 普通滚轮 = 纵向上下平移
        else:
            dx = event.angleDelta().x() / 2.0
            dy = event.angleDelta().y() / 2.0
            self._route_pan_delta(QPointF(dx, dy))
            event.accept()

    def _zoom_at_cursor(self, cursor_pos: QPointF, multiplier: float):
        """单图模式：严格以光标所在物理像素点为锚点缩放，零漂移、零抖动！"""
        old_zoom = self.zoom_factor
        new_zoom = max(0.75, min(10.0, old_zoom * multiplier))
        if abs(new_zoom - old_zoom) < 1e-4:
            return

        base_sz = self._get_base_scaled_size()
        win_w, win_h = self.width(), self._view_height()
        if base_sz.width() <= 0 or base_sz.height() <= 0:
            return

        old_draw_w = base_sz.width() * old_zoom
        old_draw_h = base_sz.height() * old_zoom
        new_draw_w = base_sz.width() * new_zoom
        new_draw_h = base_sz.height() * new_zoom

        old_draw_x = (win_w - old_draw_w) / 2.0 + self.pan_offset.x()
        old_draw_y = (win_h - old_draw_h) / 2.0 + self.pan_offset.y()

        factor = new_zoom / old_zoom

        if new_zoom <= 1.01:
            new_pan_x = 0.0
            new_pan_y = 0.0
        else:
            new_draw_x = cursor_pos.x() - (cursor_pos.x() - old_draw_x) * factor
            new_draw_y = cursor_pos.y() - (cursor_pos.y() - old_draw_y) * factor
            new_pan_x = new_draw_x - (win_w - new_draw_w) / 2.0
            new_pan_y = new_draw_y - (win_h - new_draw_h) / 2.0

        self.zoom_factor = new_zoom
        self.pan_offset = QPointF(new_pan_x, new_pan_y)
        self._clamp_pan_offset()
        self._sync_zoom_ui()
        self._sync_minimap()

        if self.is_pure_fullscreen:
            self.minimap.setVisible(self.zoom_factor > 1.05)

        self.update()

    def _zoom_compare_at_cursor(self, pane: int, cursor_pos: QPointF, multiplier: float):
        """对比模式：以当前光标在窗格中的像素点为锚点缩放；开启同步时另一侧按同位置等比同步"""
        target_panes = (0, 1) if self.compare_sync else (pane,)
        ref_pr = self._pane_rect(pane)
        any_changed = False

        for p in target_panes:
            old_zoom = self._pane_zoom(p)
            new_zoom = max(0.75, min(10.0, old_zoom * multiplier))
            if abs(new_zoom - old_zoom) < 1e-4:
                continue

            pr = self._pane_rect(p)
            base_sz = self._get_pane_base_scaled_size(p)
            if base_sz.width() <= 0 or base_sz.height() <= 0:
                continue

            # 若是同步带动另一格，把光标映射到另一格相同相对坐标
            p_cursor = cursor_pos if p == pane else QPointF(
                pr.x() + (cursor_pos.x() - ref_pr.x()),
                cursor_pos.y()
            )

            old_draw_w = base_sz.width() * old_zoom
            old_draw_h = base_sz.height() * old_zoom
            new_draw_w = base_sz.width() * new_zoom
            new_draw_h = base_sz.height() * new_zoom

            pan = self.compare_pan_offset if p == 1 else self.pan_offset
            old_draw_x = pr.x() + (pr.width() - old_draw_w) / 2.0 + pan.x()
            old_draw_y = pr.y() + (pr.height() - old_draw_h) / 2.0 + pan.y()

            factor = new_zoom / old_zoom

            if new_zoom <= 1.01:
                new_pan_x = 0.0
                new_pan_y = 0.0
            else:
                new_draw_x = p_cursor.x() - (p_cursor.x() - old_draw_x) * factor
                new_draw_y = p_cursor.y() - (p_cursor.y() - old_draw_y) * factor
                new_pan_x = new_draw_x - pr.x() - (pr.width() - new_draw_w) / 2.0
                new_pan_y = new_draw_y - pr.y() - (pr.height() - new_draw_h) / 2.0

            self._set_pane_zoom(p, new_zoom)
            self._set_pane_pan(p, QPointF(new_pan_x, new_pan_y))
            self._clamp_pane_pan(p)
            any_changed = True

        if any_changed:
            self._sync_zoom_ui()
            self.update()

    # 兼容层：保障滑块与所有预设菜单正常调用
    def _zoom_at_point(self, cursor_pos: QPointF, multiplier: float):
        if self.compare_mode:
            self._zoom_compare_at_cursor(self.active_pane, cursor_pos, multiplier)
        else:
            self._zoom_at_cursor(cursor_pos, multiplier)

    def _zoom_compare_pane(self, cursor_pos: QPointF, multiplier: float):
        self._zoom_compare_at_cursor(self.active_pane, cursor_pos, multiplier)

    def _zoom_at_center(self, multiplier: float):
        center_pt = QPointF(self.width() / 2.0, self._view_height() / 2.0)
        self._zoom_at_cursor(center_pt, multiplier)

    def _zoom_compare_center(self, pane: int, multiplier: float):
        pr = self._pane_rect(pane)
        self._zoom_compare_at_cursor(pane, pr.center(), multiplier)

    def _on_slider_zoom_changed(self, value: int):
        """右下角滑块拖动缩放"""
        target_zoom = value / 100.0
        cur_z = self._pane_zoom(self.active_pane) if self.compare_mode else self.zoom_factor
        multiplier = target_zoom / max(cur_z, 0.01)
        if self.compare_mode:
            pr = self._pane_rect(self.active_pane)
            self._zoom_compare_at_cursor(self.active_pane, pr.center(), multiplier)
        else:
            center_pt = QPointF(self.width() / 2.0, self._view_height() / 2.0)
            self._zoom_at_cursor(center_pt, multiplier)

    def mousePressEvent(self, event: QMouseEvent):
        if event.button() == Qt.LeftButton:
            # 优先判定预裁剪取景框手柄拖拽
            if self.crop_active and not self.compare_mode:
                base_sz = self._get_base_scaled_size()
                draw_w = base_sz.width() * self.zoom_factor
                draw_h = base_sz.height() * self.zoom_factor
                draw_x = (self.width() - draw_w) / 2.0 + self.pan_offset.x()
                draw_y = (self._view_height() - draw_h) / 2.0 + self.pan_offset.y()
                draw_rect = QRectF(draw_x, draw_y, draw_w, draw_h)
                crop_rect = self._get_current_crop_pixel_rect(draw_rect)

                mode = self._hit_test_crop_handle(event.position(), crop_rect)
                if mode is not None:
                    self.crop_drag_mode = mode
                    self.crop_drag_start_pos = event.position()
                    self.crop_drag_start_norm_rect = QRectF(self.norm_crop_rect)
                    event.accept()
                    return

            if self.compare_mode:
                new_pane = 1 if self._pane_rect(1).contains(event.position()) else 0
                if new_pane != self.active_pane:
                    self.active_pane = new_pane
                    self._refresh_active_pane_ui()
                    self._sync_zoom_ui()
                    self._sync_eye_zoom_ui()
                    self.sig_toggle_mark_requested.emit("__CHECK_STATE__")
                self.update()
            self.is_dragging = True
            self.last_mouse_pos = event.pos()

        elif event.button() == Qt.RightButton and not self.crop_active:
            self._pre_aim_state = {
                "zoom": self.zoom_factor,
                "pan": QPointF(self.pan_offset),
                "eye_mode": self.is_eye_zoom_mode,
                "cmp_zoom": self.compare_zoom_factor,
                "cmp_pan": QPointF(self.compare_pan_offset),
                "cmp_eye": self.compare_eye_zoom_mode
            }
            self.is_aiming = True
            self._aim_panned = False
            self._aim_restore_global = QCursor.pos()
            self.aim_anchor_local = QPointF(event.position())
            self.aim_anchor_global = self.mapToGlobal(self.rect().center())
            self.last_mouse_pos = event.pos()
            self.setCursor(Qt.BlankCursor)
            self.grabMouse()

            # 立刻将隐形光标回弹到预览窗中心，保证四面八方都有最大自由跑道不撞边
            self._is_warping = True
            QCursor.setPos(self.aim_anchor_global)

            cur_z = self._pane_zoom(self.active_pane) if self.compare_mode else self.zoom_factor
            mult = self.aim_zoom_factor / max(0.01, cur_z)
            if self.compare_mode:
                self._zoom_compare_at_cursor(self.active_pane, self.aim_anchor_local, mult)
            else:
                self._zoom_at_cursor(self.aim_anchor_local, mult)
            event.accept()
            return

    def mouseMoveEvent(self, event: QMouseEvent):
        # 1. 正在拖动或拉伸裁切框
        if self.crop_active and self.crop_drag_mode and not self.compare_mode:
            base_sz = self._get_base_scaled_size()
            draw_w = base_sz.width() * self.zoom_factor
            draw_h = base_sz.height() * self.zoom_factor
            if draw_w > 0 and draw_h > 0:
                delta = event.position() - self.crop_drag_start_pos
                mode = self.crop_drag_mode
                r0 = self.crop_drag_start_norm_rect

                # 转换为屏幕物理像素进行绝对几何缩放与比例死锁
                p0_x = r0.x() * draw_w
                p0_y = r0.y() * draw_h
                p0_w = r0.width() * draw_w
                p0_h = r0.height() * draw_h

                if mode == 'move':
                    dx_norm = delta.x() / draw_w
                    dy_norm = delta.y() / draw_h
                    nx = max(0.0, min(1.0 - r0.width(), r0.x() + dx_norm))
                    ny = max(0.0, min(1.0 - r0.height(), r0.y() + dy_norm))
                    self.norm_crop_rect = QRectF(nx, ny, r0.width(), r0.height())
                else:
                    target_r = self.crop_target_aspect

                    # ==================== 分支 A: 自由比例 (解除任何长宽比约束) ====================
                    if target_r is None:
                        new_px, new_py, new_pw, new_ph = p0_x, p0_y, p0_w, p0_h
                        if 'left' in mode or mode in ('tl', 'bl'):
                            new_pw = max(40.0, p0_w - delta.x())
                            new_px = (p0_x + p0_w) - new_pw
                        elif 'right' in mode or mode in ('tr', 'br'):
                            new_pw = max(40.0, min(draw_w - p0_x, p0_w + delta.x()))

                        if 'top' in mode or mode in ('tl', 'tr'):
                            new_ph = max(40.0, p0_h - delta.y())
                            new_py = (p0_y + p0_h) - new_ph
                        elif 'bottom' in mode or mode in ('bl', 'br'):
                            new_ph = max(40.0, min(draw_h - p0_y, p0_h + delta.y()))

                    # ==================== 分支 B: 严格锁定比例 (对角锚点死锁算法) ====================
                    else:
                        if mode == 'br':
                            # 固定左上角
                            max_w = draw_w - p0_x
                            max_h = draw_h - p0_y
                            cand_w = max(40.0, p0_w + delta.x())
                            cand_h = cand_w / target_r
                            if cand_h > max_h or cand_w > max_w:
                                cand_w = min(max_w, max_h * target_r)
                                cand_h = cand_w / target_r
                            new_px, new_py, new_pw, new_ph = p0_x, p0_y, cand_w, cand_h

                        elif mode == 'tl':
                            # 固定右下角
                            anchor_r = p0_x + p0_w
                            anchor_b = p0_y + p0_h
                            cand_w = max(40.0, p0_w - delta.x())
                            cand_h = cand_w / target_r
                            if cand_w > anchor_r or cand_h > anchor_b:
                                cand_w = min(anchor_r, anchor_b * target_r)
                                cand_h = cand_w / target_r
                            new_px = anchor_r - cand_w
                            new_py = anchor_b - cand_h
                            new_pw, new_ph = cand_w, cand_h

                        elif mode == 'tr':
                            # 固定左下角
                            anchor_b = p0_y + p0_h
                            max_w = draw_w - p0_x
                            cand_w = max(40.0, p0_w + delta.x())
                            cand_h = cand_w / target_r
                            if cand_w > max_w or cand_h > anchor_b:
                                cand_w = min(max_w, anchor_b * target_r)
                                cand_h = cand_w / target_r
                            new_px = p0_x
                            new_py = anchor_b - cand_h
                            new_pw, new_ph = cand_w, cand_h

                        elif mode == 'bl':
                            # 固定右上角
                            anchor_r = p0_x + p0_w
                            max_h = draw_h - p0_y
                            cand_w = max(40.0, p0_w - delta.x())
                            cand_h = cand_w / target_r
                            if cand_w > anchor_r or cand_h > max_h:
                                cand_w = min(anchor_r, max_h * target_r)
                                cand_h = cand_w / target_r
                            new_px = anchor_r - cand_w
                            new_py = p0_y
                            new_pw, new_ph = cand_w, cand_h

                        elif mode in ('left', 'right'):
                            # 拉侧边: 水平缩放，垂直中心对称等比展开
                            cand_w = max(40.0, p0_w + (delta.x() if mode == 'right' else -delta.x()))
                            cand_h = cand_w / target_r
                            mid_y = p0_y + p0_h / 2.0
                            if cand_h > draw_h:
                                cand_h = draw_h
                                cand_w = cand_h * target_r
                            new_py = max(0.0, min(draw_h - cand_h, mid_y - cand_h / 2.0))
                            if mode == 'right':
                                cand_w = min(draw_w - p0_x, cand_w)
                                cand_h = cand_w / target_r
                                new_px = p0_x
                            else:
                                anchor_r = p0_x + p0_w
                                cand_w = min(anchor_r, cand_w)
                                cand_h = cand_w / target_r
                                new_px = anchor_r - cand_w
                            new_pw, new_ph = cand_w, cand_h

                        else:  # 'top', 'bottom'
                            # 拉底顶边: 垂直缩放，水平中心对称等比展开
                            cand_h = max(40.0, p0_h + (delta.y() if mode == 'bottom' else -delta.y()))
                            cand_w = cand_h * target_r
                            mid_x = p0_x + p0_w / 2.0
                            if cand_w > draw_w:
                                cand_w = draw_w
                                cand_h = cand_w / target_r
                            new_px = max(0.0, min(draw_w - cand_w, mid_x - cand_w / 2.0))
                            if mode == 'bottom':
                                cand_h = min(draw_h - p0_y, cand_h)
                                cand_w = cand_h * target_r
                                new_py = p0_y
                            else:
                                anchor_b = p0_y + p0_h
                                cand_h = min(anchor_b, cand_h)
                                cand_w = cand_h * target_r
                                new_py = anchor_b - cand_h
                            new_pw, new_ph = cand_w, cand_h

                    # 换算回归一化坐标并死死限制在原图内
                    nx = max(0.0, min(1.0 - (new_pw / draw_w), new_px / draw_w))
                    ny = max(0.0, min(1.0 - (new_ph / draw_h), new_py / draw_h))
                    nw = min(1.0 - nx, new_pw / draw_w)
                    nh = min(1.0 - ny, new_ph / draw_h)
                    self.norm_crop_rect = QRectF(nx, ny, nw, nh)

                self._sync_crop_ui_display()
                self.update()
                event.accept()
                return

        # 2. 鼠标悬停改变手势图标
        if self.crop_active and not self.compare_mode and not self.is_dragging:
            base_sz = self._get_base_scaled_size()
            draw_w = base_sz.width() * self.zoom_factor
            draw_h = base_sz.height() * self.zoom_factor
            draw_x = (self.width() - draw_w) / 2.0 + self.pan_offset.x()
            draw_y = (self.height() - draw_h) / 2.0 + self.pan_offset.y()
            crop_rect = self._get_current_crop_pixel_rect(QRectF(draw_x, draw_y, draw_w, draw_h))
            handle = self._hit_test_crop_handle(event.position(), crop_rect)
            if handle in ('tl', 'br'): self.setCursor(Qt.SizeFDiagCursor)
            elif handle in ('tr', 'bl'): self.setCursor(Qt.SizeBDiagCursor)
            elif handle in ('left', 'right'): self.setCursor(Qt.SizeHorCursor)
            elif handle in ('top', 'bottom'): self.setCursor(Qt.SizeVerCursor)
            elif handle == 'move': self.setCursor(Qt.SizeAllCursor)
            else: self.unsetCursor()

        # 3. 右键开镜：纯 FPS 原始位移 + 中心回弹锁定，彻底无视屏幕边缘与窗口边界
        if self.is_aiming:
            if not (event.buttons() & Qt.RightButton):
                self._exit_aim_mode(restore_view=True)
                event.accept()
                return

            cur_global = QCursor.pos()
            if self._is_warping:
                if cur_global == self.aim_anchor_global:
                    self._is_warping = False
                    event.accept()
                    return
                self._is_warping = False

            dx = cur_global.x() - self.aim_anchor_global.x()
            dy = cur_global.y() - self.aim_anchor_global.y()
            if dx != 0 or dy != 0:
                self._aim_panned = True
                self._route_pan_delta(QPointF(dx, dy))
                self._is_warping = True
                QCursor.setPos(self.aim_anchor_global)
            event.accept()
            return

        # 4. 左键普通拖拽漫游
        if self.is_dragging:
            delta = event.pos() - self.last_mouse_pos
            self.last_mouse_pos = event.pos()
            self._route_pan_delta(QPointF(delta.x(), delta.y()))
            event.accept()
            return

    def _exit_aim_mode(self, restore_view: bool = True):
        if not self.is_aiming:
            return
        self.is_aiming = False
        self._is_warping = False
        self._aim_panned = False
        try:
            self.releaseMouse()
        except Exception:
            pass
        if not self._aim_restore_global.isNull():
            QCursor.setPos(self._aim_restore_global)
        self.unsetCursor()
        if restore_view and self._pre_aim_state:
            if self.compare_mode:
                self.zoom_factor = self._pre_aim_state["zoom"]
                self.pan_offset = self._pre_aim_state["pan"]
                self.is_eye_zoom_mode = self._pre_aim_state["eye_mode"]
                self.compare_zoom_factor = self._pre_aim_state["cmp_zoom"]
                self.compare_pan_offset = self._pre_aim_state["cmp_pan"]
                self.compare_eye_zoom_mode = self._pre_aim_state["cmp_eye"]
                self._clamp_all_pans()
            else:
                self.zoom_factor = self._pre_aim_state["zoom"]
                self.pan_offset = self._pre_aim_state["pan"]
                self.is_eye_zoom_mode = self._pre_aim_state["eye_mode"]
                self._clamp_pan_offset()
            self._sync_zoom_ui()
            self._sync_minimap()
            self._sync_eye_zoom_ui()
            self.update()

    def focusOutEvent(self, event):
        if self.is_aiming:
            self._exit_aim_mode(restore_view=True)
        super().focusOutEvent(event)

    def hideEvent(self, event):
        if self.is_aiming:
            self._exit_aim_mode(restore_view=True)
        super().hideEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent):
        if event.button() == Qt.LeftButton:
            self.is_dragging = False
            if self.crop_drag_mode is not None:
                self.crop_drag_mode = None
                self._save_crop_preferences()
        elif event.button() == Qt.RightButton and self.is_aiming:
            self._exit_aim_mode(restore_view=True)
            event.accept()
            return

    def mouseDoubleClickEvent(self, event: QMouseEvent):
        # 彻底废除双击放大，杜绝右键快按/连按时的冲突判定
        event.accept()

    def keyPressEvent(self, event: QKeyEvent):
        key = event.key()
        sc = load_shortcuts()
        k_prev = shortcut_qt_key(sc["prev"])
        k_next = shortcut_qt_key(sc["next"])
        k_mark = shortcut_qt_key(sc["mark"])
        k_eye = shortcut_qt_key(sc["eye_zoom"])
        k_af = shortcut_qt_key(sc["af"])
        k_cmp = shortcut_qt_key(sc["compare"])
        k_grid = shortcut_qt_key(sc.get("grid", "Q"))
        k_crop = shortcut_qt_key(sc.get("precrop", "W"))
        k_lock_vp = shortcut_qt_key(sc.get("lock_viewport", "V"))
        k_trash = shortcut_qt_key(sc.get("trash", "G"))

        k_cmp_l_prev = shortcut_qt_key(sc.get("cmp_l_prev", "U"))
        k_cmp_l_next = shortcut_qt_key(sc.get("cmp_l_next", "I"))
        k_cmp_r_prev = shortcut_qt_key(sc.get("cmp_r_prev", "O"))
        k_cmp_r_next = shortcut_qt_key(sc.get("cmp_r_next", "P"))

        # 【核心：双轨全键盘驾驶舱（动态读取设置绑定）】
        if key == k_cmp_l_prev:
            if self.compare_mode:
                self._pane_step(0, -1)
            else:
                self.prev_image()
            event.accept()
            return
        elif key == k_cmp_l_next:
            if self.compare_mode:
                self._pane_step(0, 1)
            else:
                self.next_image()
            event.accept()
            return
        elif key == k_cmp_r_prev:
            if self.compare_mode:
                self._pane_step(1, -1)
            event.accept()
            return
        elif key == k_cmp_r_next:
            if self.compare_mode:
                self._pane_step(1, 1)
            event.accept()
            return

        if key == Qt.Key_Escape:
            if self.is_pure_fullscreen:
                self.sig_toggle_cinema_fullscreen.emit()
            else:
                self._on_back_clicked()
            event.accept()
        elif key == Qt.Key_Up:
            self._route_pan_delta(QPointF(0, 60))
            event.accept()
        elif key == Qt.Key_Down:
            self._route_pan_delta(QPointF(0, -60))
            event.accept()
        elif key == Qt.Key_Left:
            self._route_pan_delta(QPointF(60, 0))
            event.accept()
        elif key == Qt.Key_Right:
            self._route_pan_delta(QPointF(-60, 0))
            event.accept()
        elif key == k_prev:
            self.prev_image()
            event.accept()
        elif key == k_next:
            self.next_image()
            event.accept()
        elif key in (k_trash, Qt.Key_Backspace) and self.is_darkroom:
            self._on_throw_trash_clicked()
            event.accept()
            return
        elif key in (k_mark, Qt.Key_X, Qt.Key_Delete):
            self._on_mark_toggle_clicked()
            event.accept()
        elif event.text() in ("0", "1", "2", "3", "4", "5"):
            path = self.get_active_path()
            if path:
                self.sig_rating_requested.emit(path, int(event.text()))
            event.accept()
        elif key == k_cmp:
            self._toggle_compare()
            event.accept()
        elif key == k_grid:
            if event.modifiers() & Qt.ShiftModifier:
                self.spiral_orientation = (self.spiral_orientation + 1) % 4
                self.update()
            else:
                self._cycle_grid_mode()
            event.accept()
        elif key == k_crop:
            self._toggle_crop_active()
            event.accept()
        elif key in (Qt.Key_Return, Qt.Key_Enter) and not self.compare_mode:
            if self.crop_active:
                self._enter_crop_preview()
                event.accept()
                return
            elif self._committed_crop_rect is not None and self._committed_crop_photo_path == self.get_active_path():
                self._set_crop_preview_enabled(not self.crop_preview_active)
                event.accept()
                return
        elif key == k_lock_vp:
            self._toggle_lock_viewport()
            event.accept()
        elif key == Qt.Key_Space:
            self._toggle_fullscreen()
            event.accept()
        elif key == k_eye:
            if self.is_aiming:
                self._exit_aim_mode(restore_view=False)
                self._apply_eye_zoom()
            else:
                self._toggle_eye_zoom()
            event.accept()
        elif key == k_af:
            self._toggle_af_points()
            event.accept()
        elif key == Qt.Key_E and self.is_darkroom and not getattr(self, "is_trash_view_mode", False):
            p = self.get_active_path()
            if p:
                self.sig_tag_popup_requested.emit(p)
            event.accept()
        else:
            super().keyPressEvent(event)

    def _sync_minimap(self):
        if self.compare_mode:
            return
        disp_pm = self._get_display_pixmap()
        if disp_pm.isNull():
            return

        base_sz = self._get_base_scaled_size()
        draw_w = base_sz.width() * self.zoom_factor
        draw_h = base_sz.height() * self.zoom_factor

        win_w, win_h = self.width(), self._view_height()
        draw_x = (win_w - draw_w) / 2.0 + self.pan_offset.x()
        draw_y = (win_h - draw_h) / 2.0 + self.pan_offset.y()

        vx0 = max(0.0, (-draw_x) / draw_w)
        vy0 = max(0.0, (-draw_y) / draw_h)
        vw = min(1.0, win_w / draw_w)
        vh = min(1.0, win_h / draw_h)

        norm_rect = QRectF(vx0, vy0, vw, vh)
        self.minimap.update_state(disp_pm, norm_rect)

    def _on_minimap_pan(self, norm_x: float, norm_y: float):
        base_sz = self._get_base_scaled_size()
        draw_w = base_sz.width() * self.zoom_factor
        draw_h = base_sz.height() * self.zoom_factor

        win_w, win_h = self.width(), self._view_height()
        target_x = -(norm_x * draw_w - win_w / 2.0)
        target_y = -(norm_y * draw_h - win_h / 2.0)

        self.pan_offset = QPointF(
            target_x - (win_w - draw_w) / 2.0,
            target_y - (win_h - draw_h) / 2.0
        )
        self._clamp_pan_offset()
        self._sync_minimap()
        self.update()

    def _toggle_af_points(self):
        self.show_af_points = not self.show_af_points
        if self.show_af_points:
            self.btn_af_toggle.setStyleSheet(self._AF_BTN_ACTIVE)
        else:
            self.btn_af_toggle.setStyleSheet(self._AF_BTN_INACTIVE)
        self.update()

    def _cycle_grid_mode(self):
        """循环切换诺基亚 Lumia 构图辅助线 (0:关 -> 1:三分 -> 2:黄金比 -> 3:螺旋 -> 4:三角 -> 5:十字)"""
        self.grid_mode = (self.grid_mode + 1) % 6
        self.btn_grid_toggle.setText(self._GRID_NAMES[self.grid_mode])
        if self.grid_mode > 0:
            self.btn_grid_toggle.setStyleSheet("QPushButton { background-color: #0c4a6e; border: 1px solid #0284c7; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #38bdf8; }")
        else:
            self.btn_grid_toggle.setStyleSheet("QPushButton { background-color: transparent; border: 1px solid transparent; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #d4d4d8; } QPushButton:hover { background-color: #27272e; color: #38bdf8; }")
        self.update()

    @staticmethod
    def _draw_lumia_grid(painter: QPainter, rect: QRectF, mode: int):
        """相机原厂取景器纯黑构图辅助线绘制器 (与佳能/索尼/尼康机内 EVF 网格线完全一致)"""
        if mode <= 0 or rect.width() <= 10 or rect.height() <= 10:
            return

        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setClipRect(rect)

        x, y, w, h = rect.x(), rect.y(), rect.width(), rect.height()

        def _draw_line(p1: QPointF, p2: QPointF):
            # 相机原厂取景线：底层 1px 极淡反差白，表层纯黑锐利实线 (死守相机质感)
            painter.setPen(QPen(QColor(255, 255, 255, 90), 2.0))
            painter.drawLine(p1, p2)
            painter.setPen(QPen(QColor(0, 0, 0, 235), 1.0))
            painter.drawLine(p1, p2)

        # 1. 经典三分线 (Rule of Thirds 3x3 + 纯黑十字准星)
        if mode == 1:
            x1, x2 = x + w / 3.0, x + w * 2.0 / 3.0
            y1, y2 = y + h / 3.0, y + h * 2.0 / 3.0
            _draw_line(QPointF(x1, y), QPointF(x1, y + h))
            _draw_line(QPointF(x2, y), QPointF(x2, y + h))
            _draw_line(QPointF(x, y1), QPointF(x + w, y1))
            _draw_line(QPointF(x, y2), QPointF(x + w, y2))
            
            # 相机原厂纯黑交点十字准星
            for ix in (x1, x2):
                for iy in (y1, y2):
                    painter.setPen(QPen(QColor(255, 255, 255, 100), 2.4))
                    painter.drawLine(QPointF(ix - 5, iy), QPointF(ix + 5, iy))
                    painter.drawLine(QPointF(ix, iy - 5), QPointF(ix, iy + 5))
                    painter.setPen(QPen(QColor(0, 0, 0, 240), 1.2))
                    painter.drawLine(QPointF(ix - 5, iy), QPointF(ix + 5, iy))
                    painter.drawLine(QPointF(ix, iy - 5), QPointF(ix, iy + 5))

        # 2. 黄金分割网格 (Phi Grid 1:0.618:1 纯黑)
        elif mode == 2:
            phi = 0.6180339887
            x1, x2 = x + w * (1.0 - phi), x + w * phi
            y1, y2 = y + h * (1.0 - phi), y + h * phi
            _draw_line(QPointF(x1, y), QPointF(x1, y + h))
            _draw_line(QPointF(x2, y), QPointF(x2, y + h))
            _draw_line(QPointF(x, y1), QPointF(x + w, y1))
            _draw_line(QPointF(x, y2), QPointF(x + w, y2))

        # 3. 经典相机黄金螺旋 (真·斐波那契连续相切海螺线 + 引导方框 + 螺旋眼准星)
        # 3. 黄金螺旋 (纯正对数螺线参数方程·一笔画连续采样，彻底杜绝任何杂线)
        elif mode == 3:
            rx, ry, rw, rh = rect.x(), rect.y(), rect.width(), rect.height()
            phi = 0.6180339887
            phi_inv = 1.6180339887

            # 1. 拟合长宽比为 1.618 的黄金矩形
            if rw >= rh:
                if rw / rh > phi_inv:
                    gh = rh
                    gw = rh * phi_inv
                else:
                    gw = rw
                    gh = rw / phi_inv
            else:
                if rh / rw > phi_inv:
                    gw = rw
                    gh = rw * phi_inv
                else:
                    gh = rh
                    gw = rh / phi_inv

            gx = rx + (rw - gw) / 2.0
            gy = ry + (rh - gh) / 2.0

            # 2. 读取翻转象限 (0:右上, 1:右下, 2:左下, 3:左上)
            viewer = painter.device()
            orient_idx = 0
            for attr in ("spiral_orientation", "_spiral_orient"):
                if hasattr(viewer, attr):
                    orient_idx = getattr(viewer, attr)
                    break

            cx, cy = gx + gw / 2.0, gy + gh / 2.0
            painter.save()
            painter.setClipRect(rect)
            painter.translate(cx, cy)
            if orient_idx == 1:
                painter.scale(1.0, -1.0)
            elif orient_idx == 2:
                painter.scale(-1.0, -1.0)
            elif orient_idx == 3:
                painter.scale(-1.0, 1.0)
            painter.translate(-cx, -cy)

            # 3. 计算黄金长方形内经典的 4 道分割正方形细虚线
            # 极点 (螺旋眼) 理论收敛坐标
            eye_x = gx + gw * (1.0 - 1.0 / (1.0 + phi ** 2))
            eye_y = gy + gh * (1.0 - phi / (1.0 + phi ** 2))

            # 绘制 4 阶正方形分割引导框 (干净极细线)
            cur_l, cur_t, cur_w, cur_h = gx, gy, gw, gh
            box_lines = []
            for s in range(5):
                if cur_w < 8 or cur_h < 8:
                    break
                if s % 4 == 0:
                    cut = cur_h if cur_w >= cur_h else cur_w * phi
                    box_lines.append((QPointF(cur_l + cut, cur_t), QPointF(cur_l + cut, cur_t + cur_h)))
                    cur_l += cut
                    cur_w -= cut
                elif s % 4 == 1:
                    cut = cur_w if cur_h >= cur_w else cur_h * phi
                    box_lines.append((QPointF(cur_l, cur_t + cut), QPointF(cur_l + cur_w, cur_t + cut)))
                    cur_t += cut
                    cur_h -= cut
                elif s % 4 == 2:
                    cut = cur_h if cur_w >= cur_h else cur_w * phi
                    box_lines.append((QPointF(cur_l + cur_w - cut, cur_t), QPointF(cur_l + cur_w - cut, cur_t + cur_h)))
                    cur_w -= cut
                elif s % 4 == 3:
                    cut = cur_w if cur_h >= cur_w else cur_h * phi
                    box_lines.append((QPointF(cur_l, cur_t + cur_h - cut), QPointF(cur_l + cur_w, cur_t + cur_h - cut)))
                    cur_h -= cut

            for p1, p2 in box_lines:
                painter.setPen(QPen(QColor(255, 255, 255, 80), 1.6))
                painter.drawLine(p1, p2)
                painter.setPen(QPen(QColor(0, 0, 0, 180), 0.9, Qt.DashLine))
                painter.drawLine(p1, p2)

            # 4. 纯连续对数螺线参数方程绘制 (一笔画采样，100% 无折角无杂线)
            # 极坐标: r = a * exp(b * theta)
            b_coeff = math.log(phi_inv) / (math.pi / 2.0)  # 约 0.30635
            max_r = math.sqrt((gx - eye_x) ** 2 + (gy + gh - eye_y) ** 2)
            theta_max = 3.2 * math.pi
            a_scale = max_r / math.exp(b_coeff * theta_max)

            spiral_path = QPainterPath()
            points_count = 180
            for i in range(points_count + 1):
                # 从最大外圈连续收缩至内圈焦点
                t = theta_max * (1.0 - (i / float(points_count)))
                r_val = a_scale * math.exp(b_coeff * t)
                # 初始相位角对准左下起笔
                theta_angle = t + math.pi * 0.75
                pt_x = eye_x + r_val * math.cos(theta_angle)
                pt_y = eye_y - r_val * math.sin(theta_angle)
                if i == 0:
                    spiral_path.moveTo(pt_x, pt_y)
                else:
                    spiral_path.lineTo(pt_x, pt_y)

            # 双层相机质感渲染
            painter.setPen(QPen(QColor(255, 255, 255, 110), 2.5))
            painter.drawPath(spiral_path)
            painter.setPen(QPen(QColor(0, 0, 0, 240), 1.2))
            painter.drawPath(spiral_path)

            # 5. 焦点 (螺旋眼) 极客准星
            painter.setPen(QPen(QColor(56, 189, 248, 220), 1.2))
            painter.drawLine(QPointF(eye_x - 6, eye_y), QPointF(eye_x + 6, eye_y))
            painter.drawLine(QPointF(eye_x, eye_y - 6), QPointF(eye_x, eye_y + 6))
            painter.drawEllipse(QPointF(eye_x, eye_y), 3.0, 3.0)

            painter.restore()

        # 4. 相机经典原厂：九宫格 + 对角线 (3x3 Grid + Diagonals，佳能/索尼取景器最经典构图线)
        elif mode == 4:
            # 1. 四角大交叉对角线 (贯穿全图的 X 轴透视引导线)
            _draw_line(QPointF(x, y), QPointF(x + w, y + h))
            _draw_line(QPointF(x + w, y), QPointF(x, y + h))

            # 2. 标准 3x3 九宫格三分线 (两横两竖卡死黄金点)
            x1, x2 = x + w / 3.0, x + w * 2.0 / 3.0
            y1, y2 = y + h / 3.0, y + h * 2.0 / 3.0
            _draw_line(QPointF(x1, y), QPointF(x1, y + h))
            _draw_line(QPointF(x2, y), QPointF(x2, y + h))
            _draw_line(QPointF(x, y1), QPointF(x + w, y1))
            _draw_line(QPointF(x, y2), QPointF(x + w, y2))

        # 5. 中心十字准星 (绝对中心纯黑靶心)
        elif mode == 5:
            cx, cy = x + w / 2.0, y + h / 2.0
            _draw_line(QPointF(cx, y), QPointF(cx, y + h))
            _draw_line(QPointF(x, cy), QPointF(x + w, cy))
            r_circle = min(w, h) * 0.10
            painter.setPen(QPen(QColor(255, 255, 255, 100), 2.2))
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(QPointF(cx, cy), r_circle, r_circle)
            painter.setPen(QPen(QColor(0, 0, 0, 235), 1.2))
            painter.drawEllipse(QPointF(cx, cy), r_circle, r_circle)

        painter.restore() 

    def _save_crop_preferences(self):
        st = QSettings("AnicropGeeks", "AnicropStudio")
        st.setValue("precrop_ratio_mode", self.crop_ratio_mode)
        st.setValue("precrop_target_aspect", float(self.crop_target_aspect) if self.crop_target_aspect is not None else -1.0)
        r = self.norm_crop_rect
        st.setValue("precrop_norm_rect", [float(r.x()), float(r.y()), float(r.width()), float(r.height())])

    def _load_crop_preferences(self):
        st = QSettings("AnicropGeeks", "AnicropStudio")
        saved_mode = str(st.value("precrop_ratio_mode", "4:5") or "4:5")
        try:
            saved_aspect = float(st.value("precrop_target_aspect", 4.0 / 5.0))
        except (TypeError, ValueError):
            saved_aspect = 4.0 / 5.0

        aspect_map = {
            "3:2": 3.0 / 2.0, "2:3": 2.0 / 3.0,
            "4:5": 4.0 / 5.0, "3:4": 3.0 / 4.0,
            "1:1": 1.0, "9:16": 9.0 / 16.0, "16:9": 16.0 / 9.0,
            "free": None,
        }
        self.crop_ratio_mode = saved_mode
        if saved_mode in aspect_map:
            self.crop_target_aspect = aspect_map[saved_mode]
        elif saved_aspect > 0.0:
            self.crop_target_aspect = saved_aspect
        else:
            self.crop_target_aspect = None

        raw_rect = st.value("precrop_norm_rect", None)
        if isinstance(raw_rect, list) and len(raw_rect) == 4:
            try:
                rx, ry, rw, rh = (float(v) for v in raw_rect)
                rw = max(0.03, min(1.0, rw))
                rh = max(0.03, min(1.0, rh))
                rx = max(0.0, min(1.0 - rw, rx))
                ry = max(0.0, min(1.0 - rh, ry))
                self.norm_crop_rect = QRectF(rx, ry, rw, rh)
            except (TypeError, ValueError):
                pass

        self.combo_crop_ratio.blockSignals(True)
        idx = self.combo_crop_ratio.findData(saved_mode)
        if idx >= 0:
            self.combo_crop_ratio.setCurrentIndex(idx)
        else:
            c_idx = self.combo_crop_ratio.findData("custom")
            if c_idx >= 0:
                self.combo_crop_ratio.setCurrentIndex(c_idx)
        self.combo_crop_ratio.blockSignals(False)

    def _fit_remembered_crop_to_current_image(self):
        """保留记忆的框中心与大小；若照片横竖方向切换导致比例偏差，围绕原中心贴合目标比例"""
        if self.crop_target_aspect is None or self.current_pixmap.isNull():
            return
        pw = float(self.current_pixmap.width())
        ph = float(self.current_pixmap.height())
        if pw <= 0 or ph <= 0:
            return
        img_aspect = pw / ph
        cur_pix_aspect = (self.norm_crop_rect.width() * pw) / max(1e-4, self.norm_crop_rect.height() * ph)
        if abs(cur_pix_aspect - self.crop_target_aspect) / max(1e-4, self.crop_target_aspect) <= 0.025:
            return

        r = self.norm_crop_rect
        cx = r.x() + r.width() / 2.0
        cy = r.y() + r.height() / 2.0
        target_area = r.width() * r.height()
        nh = min(1.0, max(0.08, math.sqrt(target_area * img_aspect / self.crop_target_aspect)))
        nw = nh * self.crop_target_aspect / img_aspect
        if nw > 1.0:
            nw = 1.0
            nh = nw * img_aspect / self.crop_target_aspect
        nx = max(0.0, min(1.0 - nw, cx - nw / 2.0))
        ny = max(0.0, min(1.0 - nh, cy - nh / 2.0))
        self.norm_crop_rect = QRectF(nx, ny, nw, nh)

    def _refresh_crop_buttons_style(self):
        if self.crop_active:
            self.btn_crop_toggle.setStyleSheet("QPushButton { background-color: #0c4a6e; border: 1px solid #0284c7; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #38bdf8; }")
        else:
            self.btn_crop_toggle.setStyleSheet("QPushButton { background-color: transparent; border: 1px solid transparent; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #d4d4d8; } QPushButton:hover { background-color: #27272e; color: #38bdf8; }")

        has_committed = (
            self._committed_crop_rect is not None
            and self._committed_crop_photo_path == self.get_active_path()
            and not self.compare_mode
        )
        self.btn_crop_preview.setVisible(has_committed)
        if has_committed:
            if self.crop_preview_active:
                self.btn_crop_preview.setText("✂️ 裁切预览中")
                self.btn_crop_preview.setStyleSheet("QPushButton { background-color: #143521; border: 1px solid #16a34a; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #4ade80; } QPushButton:hover { background-color: #15803d; color: #ffffff; }")
            else:
                self.btn_crop_preview.setText("✂️ 查看裁切")
                self.btn_crop_preview.setStyleSheet("QPushButton { background-color: #18181c; border: 1px solid #3f3f46; border-radius: 2px; font-weight: 600; font-size: 11px; min-height: 20px; max-height: 20px; padding: 0 8px; color: #a1a1aa; } QPushButton:hover { border-color: #4ade80; color: #4ade80; }")

    def _build_crop_preview_pixmap(self) -> QPixmap:
        if self.current_pixmap.isNull() or self._committed_crop_rect is None:
            return QPixmap()
        w, h = self.current_pixmap.width(), self.current_pixmap.height()
        r = self._committed_crop_rect
        cx = max(0, min(w - 1, int(round(r.x() * w))))
        cy = max(0, min(h - 1, int(round(r.y() * h))))
        cw = max(1, min(w - cx, int(round(r.width() * w))))
        ch = max(1, min(h - cy, int(round(r.height() * h))))
        return self.current_pixmap.copy(cx, cy, cw, ch)

    def _enter_crop_preview(self):
        if self.current_pixmap.isNull() or self.compare_mode:
            return
        self._save_crop_preferences()
        self._committed_crop_rect = QRectF(self.norm_crop_rect)
        self._committed_crop_photo_path = self.get_active_path()
        self._crop_preview_pixmap = self._build_crop_preview_pixmap()

        self.crop_active = False
        self.combo_crop_ratio.setVisible(False)
        self.lbl_crop_live_ratio.setVisible(False)
        self.unsetCursor()
        self._set_crop_preview_enabled(True)

    def _set_crop_preview_enabled(self, enabled: bool):
        if enabled and (self._committed_crop_rect is None or self._committed_crop_photo_path != self.get_active_path()):
            return
        if enabled and self._crop_preview_pixmap.isNull():
            self._crop_preview_pixmap = self._build_crop_preview_pixmap()
        self.crop_preview_active = bool(enabled)
        if enabled:
            self.crop_active = False
            self.combo_crop_ratio.setVisible(False)
            self.lbl_crop_live_ratio.setVisible(False)
            self.unsetCursor()
        self.is_eye_zoom_mode = False
        self.zoom_factor = 1.0
        self.pan_offset = QPointF(0, 0)
        self._clamp_pan_offset()
        self._sync_zoom_ui()
        self._sync_minimap()
        self._sync_eye_zoom_ui()
        self._refresh_crop_buttons_style()
        self.update()

    def _on_crop_preview_btn_clicked(self):
        if self._committed_crop_rect is None or self._committed_crop_photo_path != self.get_active_path():
            self._invalidate_crop_on_switch()
            return
        self._set_crop_preview_enabled(not self.crop_preview_active)

    def _invalidate_crop_on_switch(self):
        changed = (
            self.crop_active
            or self.crop_preview_active
            or self._committed_crop_rect is not None
        )
        self.crop_active = False
        self.crop_preview_active = False
        self._committed_crop_rect = None
        self._committed_crop_photo_path = ""
        self._crop_preview_pixmap = QPixmap()
        self.crop_drag_mode = None
        if hasattr(self, "combo_crop_ratio"):
            self.combo_crop_ratio.setVisible(False)
        if hasattr(self, "lbl_crop_live_ratio"):
            self.lbl_crop_live_ratio.setVisible(False)
        if hasattr(self, "btn_crop_toggle"):
            self._refresh_crop_buttons_style()
        if changed:
            self.unsetCursor()
            self.update()

    def get_active_crop_info(self) -> tuple[str, QRectF] | None:
        if self.compare_mode:
            return None
        cur_p = self.get_active_path()
        if not cur_p:
            return None
        if self.crop_active:
            return cur_p, QRectF(self.norm_crop_rect)
        if self.crop_preview_active and self._committed_crop_rect is not None and self._committed_crop_photo_path == cur_p:
            return cur_p, QRectF(self._committed_crop_rect)
        return None

    def get_active_crop_label(self) -> str:
        return self._get_live_crop_aspect_text()

    def _get_live_crop_aspect_text(self) -> str:
        """
        获取当前裁切框纯整数最简约分比例文本 (图内铭牌与右上角无延迟同步双显)
        """
        from fractions import Fraction

        if self.crop_target_aspect is not None and self.crop_ratio_mode != "free":
            if self.crop_ratio_mode in ("3:2", "2:3", "4:5", "3:4", "1:1", "9:16", "16:9"):
                return self.crop_ratio_mode
            frac_fixed = Fraction(self.crop_target_aspect).limit_denominator(32)
            return f"{frac_fixed.numerator}:{frac_fixed.denominator}"

        if self.current_pixmap.isNull() or self.norm_crop_rect.height() <= 0:
            return self.crop_ratio_mode.upper()

        pw = self.norm_crop_rect.width() * self.current_pixmap.width()
        ph = self.norm_crop_rect.height() * self.current_pixmap.height()
        if pw <= 0 or ph <= 0:
            return "1:1"

        frac_live = Fraction(pw / ph).limit_denominator(28)
        return f"自由 {frac_live.numerator}:{frac_live.denominator}"

    def _sync_crop_ui_display(self):
        """同步刷新右上角实时比例徽标"""
        if self.crop_active:
            live_txt = self._get_live_crop_aspect_text()
            self.lbl_crop_live_ratio.setText(live_txt)
            self.lbl_crop_live_ratio.setVisible(True)
        else:
            self.lbl_crop_live_ratio.setVisible(False)

    def _toggle_crop_active(self):
        """开启或退出预裁剪工作台模式（保留记忆的位置与模式，不无脑重置）"""
        if self.crop_preview_active:
            self.crop_preview_active = False
            self.zoom_factor = 1.0
            self.pan_offset = QPointF(0, 0)
            self._clamp_pan_offset()
            self._sync_zoom_ui()
            self._sync_minimap()
            self.crop_active = True
        else:
            self.crop_active = not self.crop_active

        if self.crop_active:
            self._load_crop_preferences()
            self._fit_remembered_crop_to_current_image()
        else:
            self.unsetCursor()

        self.combo_crop_ratio.setVisible(self.crop_active)
        self._refresh_crop_buttons_style()
        self._sync_crop_ui_display()
        self.update()

    def _on_crop_ratio_changed(self):
        mode = self.combo_crop_ratio.currentData()
        if mode == "custom":
            from PySide6.QtWidgets import QInputDialog
            val, ok = QInputDialog.getText(self, "自定义裁切比例", "请输入目标宽高比 (例如 2.35:1 或 21:9):", text="2.35:1")
            if ok and val.strip():
                try:
                    parts = val.replace("：", ":").split(":")
                    if len(parts) == 2:
                        w_val, h_val = float(parts[0]), float(parts[1])
                        self.crop_target_aspect = w_val / max(0.01, h_val)
                    else:
                        self.crop_target_aspect = float(val)
                    self.crop_ratio_mode = f"{val.strip()}"
                except Exception:
                    self.crop_target_aspect = None
                    self.crop_ratio_mode = "free"
            else:
                self.combo_crop_ratio.blockSignals(True)
                old_idx = self.combo_crop_ratio.findData(self.crop_ratio_mode)
                self.combo_crop_ratio.setCurrentIndex(old_idx if old_idx >= 0 else 0)
                self.combo_crop_ratio.blockSignals(False)
                return
        else:
            self.crop_ratio_mode = mode
            aspect_map = {
                "3:2": 3.0 / 2.0, "2:3": 2.0 / 3.0,
                "4:5": 4.0 / 5.0, "3:4": 3.0 / 4.0,
                "1:1": 1.0, "9:16": 9.0 / 16.0, "16:9": 16.0 / 9.0,
                "free": None,
            }
            self.crop_target_aspect = aspect_map.get(mode, None)

        self._apply_crop_aspect_constraint()
        self._save_crop_preferences()
        self._sync_crop_ui_display()
        self.update()

    def _apply_crop_aspect_constraint(self):
        """按所选目标画幅重构裁切框初始位置 (保证框内完全在原图内)"""
        if self.crop_target_aspect is None:
            return  # 自由比例不强制锁定

        base_sz = self._get_base_scaled_size()
        if base_sz.width() <= 0 or base_sz.height() <= 0:
            return

        img_aspect = base_sz.width() / base_sz.height()
        target_aspect = self.crop_target_aspect

        # 在归一化坐标空间 (0.0~1.0) 内计算几何比例
        if img_aspect > target_aspect:
            nh = 0.88
            nw = (nh * target_aspect) / img_aspect
        else:
            nw = 0.88
            nh = (nw / target_aspect) * img_aspect

        nw = max(0.05, min(1.0, nw))
        nh = max(0.05, min(1.0, nh))
        nx = (1.0 - nw) / 2.0
        ny = (1.0 - nh) / 2.0
        self.norm_crop_rect = QRectF(nx, ny, nw, nh)

    def _get_current_crop_pixel_rect(self, draw_rect: QRectF) -> QRectF:
        """将归一化裁切框换算为当前屏幕物理像素矩形"""
        x = draw_rect.x() + self.norm_crop_rect.x() * draw_rect.width()
        y = draw_rect.y() + self.norm_crop_rect.y() * draw_rect.height()
        w = self.norm_crop_rect.width() * draw_rect.width()
        h = self.norm_crop_rect.height() * draw_rect.height()
        return QRectF(x, y, w, h)

    def _hit_test_crop_handle(self, mouse_pos: QPointF, crop_rect: QRectF) -> str:
        """测试光标落在裁切框的哪条边缘或手柄上 (8px 触控裕量)"""
        margin = 9.0
        x, y, w, h = crop_rect.x(), crop_rect.y(), crop_rect.width(), crop_rect.height()

        on_l = abs(mouse_pos.x() - x) <= margin and (y - margin <= mouse_pos.y() <= y + h + margin)
        on_r = abs(mouse_pos.x() - (x + w)) <= margin and (y - margin <= mouse_pos.y() <= y + h + margin)
        on_t = abs(mouse_pos.y() - y) <= margin and (x - margin <= mouse_pos.x() <= x + w + margin)
        on_b = abs(mouse_pos.y() - (y + h)) <= margin and (x - margin <= mouse_pos.x() <= x + w + margin)

        if on_l and on_t: return 'tl'
        if on_r and on_t: return 'tr'
        if on_l and on_b: return 'bl'
        if on_r and on_b: return 'br'
        if on_l: return 'left'
        if on_r: return 'right'
        if on_t: return 'top'
        if on_b: return 'bottom'
        if crop_rect.contains(mouse_pos): return 'move'
        return None

    def _draw_interactive_crop(self, painter: QPainter, draw_rect: QRectF):
        """专业级可交互预裁剪渲染器: 框外精准压暗 50%，框内 100% 原图 + 专属纯黑九宫格"""
        if not self.crop_active or draw_rect.width() <= 10 or draw_rect.height() <= 10:
            return

        crop_rect = self._get_current_crop_pixel_rect(draw_rect)

        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setClipRect(draw_rect)

        # 1. 框外 50% 纯黑遮罩 (利用差集精准避开框内，框内 100% 原始透光)
        mask_path = QPainterPath()
        mask_path.addRect(draw_rect)
        mask_path.addRect(crop_rect)
        painter.setBrush(QColor(0, 0, 0, 128))
        painter.setPen(Qt.NoPen)
        painter.drawPath(mask_path)

        # 2. 框内专属九宫格三分辅助线 (纯黑相机取景线 + 极细反差底)
        cx, cy, cw, ch = crop_rect.x(), crop_rect.y(), crop_rect.width(), crop_rect.height()
        x1, x2 = cx + cw / 3.0, cx + cw * 2.0 / 3.0
        y1, y2 = cy + ch / 3.0, cy + ch * 2.0 / 3.0

        def _draw_grid_line(p1, p2):
            painter.setPen(QPen(QColor(255, 255, 255, 75), 1.8))
            painter.drawLine(p1, p2)
            painter.setPen(QPen(QColor(0, 0, 0, 200), 1.0))
            painter.drawLine(p1, p2)

        _draw_grid_line(QPointF(x1, cy), QPointF(x1, cy + ch))
        _draw_grid_line(QPointF(x2, cy), QPointF(x2, cy + ch))
        _draw_grid_line(QPointF(cx, y1), QPointF(cx + cw, y1))
        _draw_grid_line(QPointF(cx, y2), QPointF(cx + cw, y2))

        # 3. 裁切取景框外缘实线 + 四角战术直角手柄
        painter.setPen(QPen(QColor(255, 255, 255, 140), 1.0))
        painter.setBrush(Qt.NoBrush)
        painter.drawRect(crop_rect)

        # 强化四角粗手柄 (明示可拖动缩放)
        handle_len = min(18.0, cw * 0.15, ch * 0.15)
        painter.setPen(QPen(QColor(56, 189, 248), 2.5))
        # Top-Left
        painter.drawLine(QPointF(cx, cy), QPointF(cx + handle_len, cy))
        painter.drawLine(QPointF(cx, cy), QPointF(cx, cy + handle_len))
        # Top-Right
        painter.drawLine(QPointF(cx + cw, cy), QPointF(cx + cw - handle_len, cy))
        painter.drawLine(QPointF(cx + cw, cy), QPointF(cx + cw, cy + handle_len))
        # Bottom-Left
        painter.drawLine(QPointF(cx, cy + ch), QPointF(cx + handle_len, cy + ch))
        painter.drawLine(QPointF(cx, cy + ch), QPointF(cx, cy + ch - handle_len))
        # Bottom-Right
        painter.drawLine(QPointF(cx + cw, cy + ch), QPointF(cx + cw - handle_len, cy + ch))
        painter.drawLine(QPointF(cx + cw, cy + ch), QPointF(cx + cw, cy + ch - handle_len))

        # 4. 左上角比例铭牌 (实时跟随当前真实动态比值)
        tag_str = self._get_live_crop_aspect_text()
        font = QFont("Consolas", 10, QFont.Bold)
        painter.setFont(font)
        fm = QFontMetrics(font)
        tw = fm.horizontalAdvance(tag_str) + 10
        tag_box = QRectF(cx + 4, cy + 4, tw, 19)
        painter.fillRect(tag_box, QColor(0, 0, 0, 200))
        painter.setPen(QPen(QColor(56, 189, 248, 160), 1.0))
        painter.drawRect(tag_box)
        painter.setPen(QColor(56, 189, 248))
        painter.drawText(tag_box, Qt.AlignCenter, tag_str)

        painter.restore()
        

# ==============================================================================
# 暗房一键导出后台工作线程 (支持开关、自定义文件夹名、SMB 分流与导出前分辨率分析重解)
# ==============================================================================
class DarkroomExportWorker(QThread):
    sig_progress = Signal(int, int, str)
    sig_finished = Signal(dict)

    def __init__(self, all_photos: list, unhidden_photos: list, dest_dir: Path, raw_src_dir: Path,
                 config: dict, smb_dest_dir: Path = None):
        super().__init__()
        self.all_photos = all_photos
        self.unhidden_photos = unhidden_photos
        self.dest_dir = dest_dir
        self.raw_src_dir = raw_src_dir
        self.config = config
        self.smb_dest_dir = smb_dest_dir

    @staticmethod
    def normalize_stem(stem: str) -> str:
        lower = stem.lower()
        if lower.startswith("img_") or lower.startswith("_mg_"):
            return lower[4:]
        if lower.startswith("dsc0"):
            return lower[4:]
        if lower.startswith("_dsc"):
            return lower[4:]
        return lower

    def run(self):
        start_time = time.time()

        enable_all = self.config.get("enable_all_jpg", True)
        name_all = self.config.get("name_all_jpg", "jpg").strip() or "jpg"
        enable_sel = self.config.get("enable_selected_jpg", True)
        name_sel = self.config.get("name_selected_jpg", "jpg2").strip() or "jpg2"
        enable_raw = self.config.get("enable_raw", True)
        name_raw = self.config.get("name_raw", "cr3").strip() or "cr3"
        enable_smb = bool(self.smb_dest_dir)

        jpg_dir = self.dest_dir / name_all if enable_all else None
        jpg2_dir = self.dest_dir / name_sel if enable_sel else None
        cr3_dir = self.dest_dir / name_raw if enable_raw else None
        smb_cr3_dir = self.smb_dest_dir / name_raw if enable_smb else None

        if jpg_dir: jpg_dir.mkdir(parents=True, exist_ok=True)
        if jpg2_dir: jpg2_dir.mkdir(parents=True, exist_ok=True)
        if cr3_dir: cr3_dir.mkdir(parents=True, exist_ok=True)
        if smb_cr3_dir:
            try:
                smb_cr3_dir.mkdir(parents=True, exist_ok=True)
            except Exception:
                smb_cr3_dir = None

        total_steps = 0
        if enable_all: total_steps += len(self.all_photos)
        if enable_sel: total_steps += len(self.unhidden_photos)
        if enable_raw or smb_cr3_dir: total_steps += len(self.unhidden_photos)

        cur_step = 0
        skipped_jpg_all = 0
        skipped_jpg2 = 0

        # 预先建立 RAW 源目录索引池（全盘递归扫描 + 多源聚合 + 多重键命中）
        raw_index = {}
        scanned_dirs = set()
        
        # 收集所有可能的源目录：工作根目录 + 所有照片所在的实际物理目录
        candidate_dirs = [self.raw_src_dir]
        for p_str in self.all_photos:
            p_parent = Path(p_str).parent
            if p_parent not in candidate_dirs:
                candidate_dirs.append(p_parent)

        for c_dir in candidate_dirs:
            if not c_dir or not c_dir.exists() or not c_dir.is_dir():
                continue
            # 递归 walk 扫穿全部子目录（如 RAW/、CR3/、DCIM 等），排除目标输出目录防死循环
            for root, dirs, files in os.walk(c_dir):
                root_path = Path(root)
                if self.dest_dir in root_path.parents or root_path == self.dest_dir:
                    continue
                if root in scanned_dirs:
                    continue
                scanned_dirs.add(root)

                for fn in files:
                    ext = os.path.splitext(fn)[1].lower()
                    if ext in RAW_IMAGE_EXTS:
                        f_path = root_path / fn
                        stem = f_path.stem
                        # 多维索引：原名小写、归一化去前缀数字，双重保险
                        raw_index[stem.lower()] = f_path
                        raw_index[self.normalize_stem(stem)] = f_path

        warn_enabled, max_size_mb = get_export_size_warn_prefs()
        max_bytes_warn = max(1, int(max_size_mb * 1024 * 1024))
        oversized_map = {}

        def _check_size_warn(out_path: Path):
            if not warn_enabled:
                return
            try:
                sz_b = out_path.stat().st_size
                if sz_b > max_bytes_warn:
                    oversized_map[out_path.name] = sz_b / (1024.0 * 1024.0)
            except OSError:
                pass

        def _deliver_jpg(src: Path, dst_dir: Path, cur: int, total: int, tag: str) -> bool:
            # 1. 有现成同名/同编号的原厂直出 JPG，原样拷贝，超限时只记入提醒列表
            companion_jpg = _find_companion_jpg(src)
            if companion_jpg and companion_jpg.exists():
                out_name = src.stem + ".jpg"
                out_path = dst_dir / out_name
                self.sig_progress.emit(cur, total, f"{tag} (复用直出 JPG): {out_name}")
                ok = deliver_jpg_file(companion_jpg, out_path, meta_src=str(companion_jpg))
                if ok:
                    _check_size_warn(out_path)
                return ok

            raw_target_path = None
            img = None

            if is_raw_file(src):
                raw_target_path = src
                img = load_photo_qimage(str(src))
                if img.isNull():
                    self.sig_progress.emit(cur, total, f"跳过 RAW (无内嵌预览): {src.name}")
                    return False
            else:
                reader = QImageReader(str(src))
                reader.setAutoTransform(True)
                sz = reader.size()
                if sz.isValid() and max(sz.width(), sz.height()) <= 2048:
                    key = self.normalize_stem(src.stem)
                    if key in raw_index and is_rawpy_available():
                        raw_target_path = raw_index[key]
                        img = reader.read()

            if raw_target_path is not None and is_rawpy_available():
                if img is None or img.isNull():
                    img = load_photo_qimage(str(raw_target_path))

                is_low_res = is_low_res_raw_preview(img) or (max(img.width(), img.height()) <= 2048)
                if is_low_res or is_raw_decode_enabled():
                    self.sig_progress.emit(
                        cur, total,
                        f"{tag} [分辨率检测: {img.width()}x{img.height()} 属于低清草图 -> 正在进行 RAW 满血反马赛克色彩融合]: {raw_target_path.name}"
                    )
                    fused = fuse_raw_with_sooc_color(str(raw_target_path), img, half_size=False)
                    if not fused.isNull() and (fused.width() > img.width() or fused.height() > img.height()):
                        img = fused

            if img is not None and not img.isNull():
                out = dst_dir / (src.stem + ".jpg")
                try:
                    if not save_qimage_with_zipped(img, str(out), str(raw_target_path or src)):
                        return False
                except Exception:
                    return False
                _check_size_warn(out)
                self.sig_progress.emit(cur, total, f"{tag} (满血导出成功 {img.width()}x{img.height()}): {out.name}")
                return True

            out_path = dst_dir / src.name
            self.sig_progress.emit(cur, total, f"{tag}: {src.name}")
            ok = deliver_jpg_file(src, out_path, meta_src=str(src))
            if ok:
                _check_size_warn(out_path)
            return ok

        if enable_all and jpg_dir:
            for p_str in self.all_photos:
                src = Path(p_str)
                cur_step += 1
                if not _deliver_jpg(src, jpg_dir, cur_step, total_steps, f"导出到 {name_all}"):
                    skipped_jpg_all += 1

        if enable_sel and jpg2_dir:
            for p_str in self.unhidden_photos:
                src = Path(p_str)
                cur_step += 1
                if not _deliver_jpg(src, jpg2_dir, cur_step, total_steps, f"导出到 {name_sel}"):
                    skipped_jpg2 += 1

        cr3_copied_count = 0
        smb_copied_count = 0
        orphan_count = 0

        enable_xmp = self.config.get("enable_xmp_sidecar", True)
        gps_lookup = {}
        if enable_xmp and (enable_raw or smb_cr3_dir):
            try:
                from map_view import load_gps_cache
                cache_root = get_app_cache_root()
                for sub in cache_root.iterdir():
                    if sub.is_dir():
                        c_files = load_gps_cache(sub).get("files", {})
                        for fp_k, rec in c_files.items():
                            if isinstance(rec, list) and len(rec) >= 3 and rec[1] is not None and rec[2] is not None:
                                gps_lookup[fp_k] = (float(rec[1]), float(rec[2]), 0.0)
            except Exception:
                pass

        if enable_raw or smb_cr3_dir:
            for p_str in self.unhidden_photos:
                src = Path(p_str)
                cur_step += 1
                if is_raw_file(src):
                    raw_file = src
                else:
                    # 1. 优先就地同级探测（同目录下存在同名 .cr3 / .CR3 / .arw 等直接秒杀命中）
                    raw_file = None
                    for raw_ext in ('.cr3', '.CR3', '.arw', '.ARW', '.nef', '.NEF', '.dng', '.DNG', '.rw2', '.RW2'):
                        sibling = src.with_suffix(raw_ext)
                        if sibling.exists():
                            raw_file = sibling
                            break
                    # 2. 同级没有，走全局递归索引池多重碰撞匹配
                    if not raw_file:
                        stem_lower = src.stem.lower()
                        stem_norm = self.normalize_stem(src.stem)
                        raw_file = raw_index.get(stem_lower) or raw_index.get(stem_norm)

                if raw_file:
                    self.sig_progress.emit(cur_step, total_steps, f"匹配生肉 RAW: {raw_file.name}")
                    r = parse_photo_rating(str(raw_file)) or parse_photo_rating(str(src))
                    gps_pt = gps_lookup.get(str(raw_file)) or gps_lookup.get(str(src))

                    xmp_bytes = b""
                    if enable_xmp and (r > 0 or gps_pt is not None):
                        try:
                            from track_syncer import build_xmp_packet
                            xmp_bytes = build_xmp_packet(rating=r, gps=gps_pt)
                        except Exception:
                            xmp_bytes = _minimal_packet(r) if r > 0 else b""

                    if cr3_dir:
                        dst_raw = cr3_dir / raw_file.name
                        shutil.copy2(raw_file, dst_raw)
                        cr3_copied_count += 1
                        # 仅在导出目标目录下创建 1KB .xmp 伴侣文件（星级 + GPS），本地原图绝不污染
                        if xmp_bytes:
                            try:
                                dst_raw.with_suffix('.xmp').write_bytes(xmp_bytes)
                            except Exception:
                                pass

                    if smb_cr3_dir:
                        try:
                            smb_dst_raw = smb_cr3_dir / raw_file.name
                            shutil.copy2(raw_file, smb_dst_raw)
                            smb_copied_count += 1
                            # 同步送达移动端 / iPad 共享目录
                            if xmp_bytes:
                                try:
                                    smb_dst_raw.with_suffix('.xmp').write_bytes(xmp_bytes)
                                except Exception:
                                    pass
                        except Exception:
                            pass
                else:
                    orphan_count += 1

        elapsed = max(0.1, time.time() - start_time)
        self.sig_finished.emit({
            "dest_dir": str(self.dest_dir),
            "smb_dest_dir": str(self.smb_dest_dir) if smb_cr3_dir else "",
            "enable_all": enable_all,
            "enable_sel": enable_sel,
            "enable_raw": enable_raw,
            "enable_smb": bool(smb_cr3_dir),
            "name_all": name_all,
            "name_sel": name_sel,
            "name_raw": name_raw,
            "jpg_count": (len(self.all_photos) - skipped_jpg_all) if enable_all else 0,
            "jpg2_count": (len(self.unhidden_photos) - skipped_jpg2) if enable_sel else 0,
            "cr3_count": cr3_copied_count,
            "smb_count": smb_copied_count,
            "orphan_count": orphan_count,
            "skipped_jpg": skipped_jpg_all + skipped_jpg2,
            "elapsed": elapsed,
            "warn_enabled": warn_enabled,
            "max_size_mb": max_size_mb,
            "oversized_files": sorted(oversized_map.items(), key=lambda x: -x[1]),
        })

# ==============================================================================
# 导出成功结果对话框 (支持一键原生打开本地 / 移动端目录)
# ==============================================================================
class ExportSuccessDialog(QDialog):
    def __init__(self, res: dict, parent=None):
        super().__init__(parent)
        self.res = res
        self.setWindowTitle("🎉 导出交付完成")
        self.resize(520, 320)
        self.setStyleSheet("""
            QDialog { background-color: #141418; color: #f4f4f5; }
            QLabel { color: #e4e4e7; font-size: 13px; }
            QPushButton {
                background-color: #27272a;
                border: 1px solid #3f3f46;
                border-radius: 6px;
                padding: 7px 16px;
                font-weight: bold;
                color: #ffffff;
            }
            QPushButton:hover { background-color: #3f3f46; border-color: #38bdf8; color: #38bdf8; }
            QPushButton#PrimaryBtn { background-color: #0284c7; border: none; }
            QPushButton#PrimaryBtn:hover { background-color: #0369a1; color: #ffffff; }
        """)
        self._init_ui()

    def _init_ui(self):
        v = QVBoxLayout(self)
        v.setContentsMargins(20, 20, 20, 20)
        v.setSpacing(14)

        title = QLabel("✅ 选片交付任务已全自动执行完毕！")
        title.setStyleSheet("font-size: 15px; font-weight: bold; color: #38bdf8;")
        v.addWidget(title)

        lines = []
        if self.res.get("enable_all"):
            lines.append(f"• 全量暗房 [{self.res['name_all']}]: 导出 {self.res['jpg_count']} 张")
        if self.res.get("enable_sel"):
            lines.append(f"• 精选出片 [{self.res['name_sel']}]: 导出 {self.res['jpg2_count']} 张")
        if self.res.get("enable_raw"):
            lines.append(f"• 生肉归档 [{self.res['name_raw']}]: 匹配写入 {self.res['cr3_count']} 张")
        if self.res.get("enable_smb"):
            lines.append(f"• 移动端修图分流: 同步投送 {self.res['smb_count']} 张纯 RAW")
        if self.res.get("orphan_count", 0) > 0:
            lines.append(f"• ⚠️ 缺失 RAW 孤儿图: {self.res['orphan_count']} 张")
        if self.res.get("skipped_jpg", 0) > 0:
            lines.append(f"• 跳过无预览 RAW: {self.res['skipped_jpg']} 张")
        lines.append(f"• 总耗时: {self.res['elapsed']:.2f} 秒")
        if self.res.get("warn_enabled") and self.res.get("oversized_files"):
            ov_list = self.res["oversized_files"]
            max_mb = float(self.res.get("max_size_mb", 30.0))
            preview = "、".join(f"{name} ({mb:.1f} MB)" for name, mb in ov_list[:5])
            if len(ov_list) > 5:
                preview += f" 等共 {len(ov_list)} 张"
            lines.append(f"• ⚠️ 体积超限提醒 (>{max_mb:.1f} MB): {preview}")
            lines.append("  如需压缩或转格式，请前往「设置 → 🔄 照片转换」处理")

        lbl_summary = QLabel("\n".join(lines))
        lbl_summary.setStyleSheet("background-color: #18181e; border: 1px solid #27272f; border-radius: 6px; padding: 12px; font-family: Consolas, 'Segoe UI', monospace; line-height: 1.5;")
        v.addWidget(lbl_summary)

        v.addStretch()

        btns = QHBoxLayout()
        btns.setSpacing(10)

        btn_open_local = QPushButton("📁 打开本地导出目录")
        btn_open_local.setObjectName("PrimaryBtn")
        btn_open_local.clicked.connect(self._open_local_dir)
        btns.addWidget(btn_open_local)

        if self.res.get("smb_dest_dir"):
            btn_open_remote = QPushButton("📱 打开移动端共享目录")
            btn_open_remote.clicked.connect(self._open_remote_dir)
            btns.addWidget(btn_open_remote)

        btns.addStretch()

        btn_close = QPushButton("关闭")
        btn_close.clicked.connect(self.accept)
        btns.addWidget(btn_close)

        v.addLayout(btns)

    def _open_local_dir(self):
        d = self.res.get("dest_dir", "")
        if d and os.path.exists(d):
            try:
                os.startfile(d)
            except Exception:
                from PySide6.QtGui import QDesktopServices
                from PySide6.QtCore import QUrl
                QDesktopServices.openUrl(QUrl.fromLocalFile(d))

    def _open_remote_dir(self):
        d = self.res.get("smb_dest_dir", "")
        if d and os.path.exists(d):
            try:
                os.startfile(d)
            except Exception:
                from PySide6.QtGui import QDesktopServices
                from PySide6.QtCore import QUrl
                QDesktopServices.openUrl(QUrl.fromLocalFile(d))


def resolve_export_pattern_path(pattern: str, coser_name: str) -> Path:
    """
    将带有通配符的路径模板展开为安全的 Path 相对路径对象：
    支持: {coser_name}, {coser}, {name}, {date}, {year}, {month}, {day}
    自动清洗 Windows 非法字符，但安全保留 / 和 \ 用于生成多级嵌套文件夹。
    """
    now = datetime.now()
    safe_name = coser_name.strip() or "Unnamed"
    # 清洗角色名中的 Windows 非法字符: \ / : * ? " < > |
    for ch in r'\/:*?"<>|':
        safe_name = safe_name.replace(ch, "_")

    rendered = pattern.strip() or "{coser_name}"
    rendered = (
        rendered.replace("{coser_name}", safe_name)
                .replace("{coser}", safe_name)
                .replace("{name}", safe_name)
                .replace("{date}", now.strftime("%Y.%m.%d"))
                .replace("{year}", now.strftime("%Y"))
                .replace("{month}", now.strftime("%m"))
                .replace("{day}", now.strftime("%d"))
    )

    # 规范化路径分隔符，按段清洗每一层的非法字符
    parts = []
    for seg in re.split(r'[\\/]+', rendered):
        seg = seg.strip()
        if not seg or seg in ('.', '..'):
            continue
        for ch in r':*?"<>|':
            seg = seg.replace(ch, "_")
        parts.append(seg)

    return Path(*parts) if parts else Path(safe_name)


# ==============================================================================
# 暗房一键导出配置对话框 (自动建目录 + 根目录二合一 + 移动端修图分流)
# ==============================================================================
class ExportDialog(QDialog):
    def __init__(self, parent=None, default_work_dir=""):
        super().__init__(parent)
        self.setWindowTitle("暗房一键导出交付 (自动建目录 + 移动端修图闭环)")
        self.resize(580, 420)
        self.setStyleSheet("""
            QDialog { background-color: #18181b; color: #f4f4f5; }
            QLabel { color: #e4e4e7; font-weight: bold; font-size: 12px; }
            QLineEdit { background-color: #27272a; border: 1px solid #3f3f46; border-radius: 6px; padding: 6px; color: #fff; font-size: 12px; }
            QLineEdit:focus { border: 1px solid #38bdf8; background-color: #202028; }
            QPushButton { background-color: #27272a; border: 1px solid #3f3f46; border-radius: 6px; padding: 6px 14px; font-weight: bold; }
            QPushButton:hover { background-color: #3f3f46; border-color: #38bdf8; }
            QPushButton#ActionBtn { background-color: #0284c7; color: white; border: none; padding: 8px 22px; font-size: 13px; }
            QPushButton#ActionBtn:hover { background-color: #0369a1; }
            QCheckBox { color: #38bdf8; font-weight: bold; }
        """)

        self.default_work_dir = default_work_dir
        self.st = QSettings("AnicropGeeks", "AnicropStudio")
        self._init_ui()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        layout.setContentsMargins(18, 18, 18, 18)

        # 1. 角色名与通配符路径模板（通配符默认隐藏，左下角开启高级模式后显示）
        h_name_row = QHBoxLayout()
        v_name = QVBoxLayout()
        self.lbl_task_name_title = QLabel("🏷️ 1. 角色文件夹名（或者coser老师的cv）:")
        v_name.addWidget(self.lbl_task_name_title)
        self.edit_task_name = QLineEdit()
        self.edit_task_name.setPlaceholderText("例如: 流萤")
        self.edit_task_name.textChanged.connect(self._update_preview)
        v_name.addWidget(self.edit_task_name)
        h_name_row.addLayout(v_name, stretch=1)

        self.tpl_container = QWidget()
        v_tpl = QVBoxLayout(self.tpl_container)
        v_tpl.setContentsMargins(0, 0, 0, 0)
        h_tpl_head = QHBoxLayout()
        h_tpl_head.setSpacing(4)
        h_tpl_head.addWidget(QLabel("📁 路径结构模板 (支持 / 嵌套):"))

        lbl_help_dlg = QLabel("?")
        lbl_help_dlg.setFixedSize(15, 15)
        lbl_help_dlg.setAlignment(Qt.AlignCenter)
        lbl_help_dlg.setCursor(Qt.PointingHandCursor)
        lbl_help_dlg.setStyleSheet("""
            QLabel {
                color: #71717a;
                border: 1px solid #71717a;
                border-radius: 7px;
                font-family: 'Segoe UI', Arial, sans-serif;
                font-size: 10px;
                font-weight: bold;
                background-color: transparent;
            }
            QLabel:hover {
                color: #38bdf8;
                border-color: #38bdf8;
                background-color: rgba(56, 189, 248, 25);
            }
        """)

        def _on_dlg_help_press(event):
            if event.button() == Qt.LeftButton:
                event.accept()
                return
            QLabel.mousePressEvent(lbl_help_dlg, event)

        def _on_dlg_help_release(event):
            if event.button() == Qt.LeftButton:
                from PySide6.QtWidgets import QToolTip
                event.accept()
                def _pop_tip():
                    pt = lbl_help_dlg.mapToGlobal(QPoint(lbl_help_dlg.width() // 2, lbl_help_dlg.height() + 4))
                    QToolTip.showText(pt, lbl_help_dlg.toolTip(), lbl_help_dlg, QRect(), 15000)
                QTimer.singleShot(0, _pop_tip)
                return
            QLabel.mouseReleaseEvent(lbl_help_dlg, event)

        lbl_help_dlg.mousePressEvent = _on_dlg_help_press
        lbl_help_dlg.mouseReleaseEvent = _on_dlg_help_release
        lbl_help_dlg.setToolTip(
            "💡 导出子路径通配符常见示例：\n\n"
            "• 默认独立角色目录：\n"
            "  {coser_name}  ➔  流萤\n\n"
            "• 按当天日期分层建夹：\n"
            "  {date}/{coser_name}  ➔  2026.12.30/流萤\n\n"
            "• 角色名拼接日期后缀：\n"
            "  {coser_name}_{date}  ➔  流萤_2026.12.30\n\n"
            "• 年份与月份分层归档：\n"
            "  {year}/{month}/{coser_name}  ➔  2026/12/流萤\n\n"
            "支持的通配符变量：\n"
            "• {coser_name} 或 {name}：输入的角色名 / Coser 名称\n"
            "• {date}：完整年月日 (YYYY.MM.DD)\n"
            "• {year}、{month}、{day}：单独的年、月、日\n\n"
            "注：模板中使用 / 或 \\ 会自动为你创建多层嵌套子文件夹。"
        )
        h_tpl_head.addWidget(lbl_help_dlg)
        h_tpl_head.addStretch()
        v_tpl.addLayout(h_tpl_head)

        saved_tpl = str(self.st.value("export_path_template", "{coser_name}")) or "{coser_name}"
        self.edit_template = QLineEdit(saved_tpl)
        self.edit_template.setPlaceholderText("如: {coser_name} 或 {date}/{coser_name}")
        self.edit_template.textChanged.connect(self._update_preview)
        v_tpl.addWidget(self.edit_template)
        self.tpl_container.setVisible(False)
        h_name_row.addWidget(self.tpl_container, stretch=1)
        layout.addLayout(h_name_row)

        # 2. 本地工作根目录 (2和3完美二合一：既是 RAW 源，也是导出分类根目录)
        layout.addWidget(QLabel("📁 2. 本地工作根目录 (既包含全量 RAW 素材，也在此自动生成角色文件夹):"))
        h_work = QHBoxLayout()
        saved_work_dir = self.default_work_dir or self.st.value("last_work_root_dir", "")
        self.edit_work_root = QLineEdit(saved_work_dir)
        self.edit_work_root.setPlaceholderText("选择当前活动的总文件夹，如 E:\\Photos\\Bilibili World 2026")
        self.edit_work_root.textChanged.connect(self._update_preview)
        h_work.addWidget(self.edit_work_root)
        btn_b_work = QPushButton("浏览...")
        btn_b_work.clicked.connect(self._browse_work_root)
        h_work.addWidget(btn_b_work)
        layout.addLayout(h_work)

        # 本地生成路径动态预览
        self.lbl_preview_local = QLabel("👉 本地输出预览: 请输入角色名称")
        self.lbl_preview_local.setStyleSheet("color: #38bdf8; font-size: 11px; font-family: Consolas, monospace;")
        layout.addWidget(self.lbl_preview_local)

        # 3. 移动端/iPad 修图路径 (本机作为服务机，直接投送到给 iPad 共享的物理路径)
        remote_box = QFrame()
        remote_box.setStyleSheet("QFrame { background-color: #141418; border: 1px solid #27272f; border-radius: 8px; padding: 10px; }")
        remote_vlayout = QVBoxLayout(remote_box)
        remote_vlayout.setSpacing(8)

        self.cb_enable_remote = QCheckBox("📱 启用异地/移动端修图分流 (自动投送纯 RAW 供 iPad 像素蛋糕秒开)")
        saved_remote_enabled = self.st.value("export_enable_remote", False, type=bool)
        self.cb_enable_remote.setChecked(saved_remote_enabled)
        self.cb_enable_remote.toggled.connect(self._on_remote_toggled)
        remote_vlayout.addWidget(self.cb_enable_remote)

        h_remote = QHBoxLayout()
        saved_remote_path = self.st.value("export_remote_path", "")
        self.edit_remote_path = QLineEdit(saved_remote_path)
        self.edit_remote_path.setPlaceholderText("选择本机共享给 iPad 的修图根目录，如 D:\\iPad_Share")
        self.edit_remote_path.textChanged.connect(self._update_preview)
        h_remote.addWidget(self.edit_remote_path)
        self.btn_b_remote = QPushButton("浏览...")
        self.btn_b_remote.clicked.connect(self._browse_remote_path)
        h_remote.addWidget(self.btn_b_remote)
        remote_vlayout.addLayout(h_remote)

        self.lbl_preview_remote = QLabel("👉 移动端同步预览: 未启用")
        self.lbl_preview_remote.setStyleSheet("color: #a1a1aa; font-size: 11px; font-family: Consolas, monospace;")
        remote_vlayout.addWidget(self.lbl_preview_remote)
        layout.addWidget(remote_box)

        layout.addStretch()

        btns = QHBoxLayout()
        self.btn_adv_mode = QPushButton("⚙️ 高级模式")
        self.btn_adv_mode.setCheckable(True)
        self.btn_adv_mode.setChecked(False)
        self.btn_adv_mode.setStyleSheet(
            "QPushButton { background-color: transparent; border: 1px solid #3f3f46; color: #a1a1aa; padding: 6px 12px; }"
            "QPushButton:hover { border-color: #38bdf8; color: #38bdf8; }"
            "QPushButton:checked { background-color: #0c4a6e; border-color: #38bdf8; color: #38bdf8; }"
        )
        self.btn_adv_mode.toggled.connect(self._on_advanced_mode_toggled)
        btns.addWidget(self.btn_adv_mode)
        btns.addStretch()
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        btns.addWidget(btn_cancel)

        btn_ok = QPushButton("⚡ 开始一键导出")
        btn_ok.setObjectName("ActionBtn")
        btn_ok.clicked.connect(self._on_ok)
        btns.addWidget(btn_ok)
        layout.addLayout(btns)

        self._on_remote_toggled(self.cb_enable_remote.isChecked())
        self._update_preview()

    def _on_advanced_mode_toggled(self, checked: bool):
        self.tpl_container.setVisible(checked)
        if checked:
            self.lbl_task_name_title.setText("🏷️ 1. 角色名 / Coser名称 ({coser_name}):")
        else:
            self.lbl_task_name_title.setText("🏷️ 1. 角色文件夹名（或者coser老师的cv）:")

    def _browse_work_root(self):
        d = QFileDialog.getExistingDirectory(self, "选择本地工作根目录", self.edit_work_root.text() or "")
        if d:
            self.edit_work_root.setText(d)

    def _browse_remote_path(self):
        d = QFileDialog.getExistingDirectory(self, "选择移动端修图根目录", self.edit_remote_path.text() or "")
        if d:
            self.edit_remote_path.setText(d)

    def _on_remote_toggled(self, checked: bool):
        self.edit_remote_path.setEnabled(checked)
        self.btn_b_remote.setEnabled(checked)
        self._update_preview()

    def _get_resolved_subpath(self) -> Path:
        task = self.edit_task_name.text().strip() or "Unnamed"
        tpl = self.edit_template.text().strip() or "{coser_name}"
        return resolve_export_pattern_path(tpl, task)

    def _update_preview(self):
        sub_rel = self._get_resolved_subpath()
        work_root = self.edit_work_root.text().strip()
        if work_root:
            p_local = Path(work_root) / sub_rel
            self.lbl_preview_local.setText(f"👉 本地将自动创建: {p_local}")
            self.lbl_preview_local.setStyleSheet("color: #38bdf8; font-size: 11px; font-family: Consolas, monospace;")
        else:
            self.lbl_preview_local.setText("👉 本地输出预览: 请指定工作根目录")
            self.lbl_preview_local.setStyleSheet("color: #facc15; font-size: 11px;")

        if self.cb_enable_remote.isChecked():
            remote_root = self.edit_remote_path.text().strip()
            if remote_root:
                p_remote = Path(remote_root) / sub_rel
                self.lbl_preview_remote.setText(f"👉 移动端将同步创建: {p_remote}")
                self.lbl_preview_remote.setStyleSheet("color: #4ade80; font-size: 11px; font-family: Consolas, monospace;")
            else:
                self.lbl_preview_remote.setText("👉 移动端同步预览: 请指定移动端修图目录")
                self.lbl_preview_remote.setStyleSheet("color: #facc15; font-size: 11px;")
        else:
            self.lbl_preview_remote.setText("👉 移动端同步预览: 未启用")
            self.lbl_preview_remote.setStyleSheet("color: #71717a; font-size: 11px;")

    def _on_ok(self):
        task = self.edit_task_name.text().strip()
        work_root = self.edit_work_root.text().strip()

        if not task:
            QMessageBox.warning(self, "名称缺失", "请输入角色名或 Coser 名称！")
            return
        if not work_root or not Path(work_root).exists():
            QMessageBox.warning(self, "目录无效", "请指定有效的工作根目录！")
            return

        if self.cb_enable_remote.isChecked():
            remote_root = self.edit_remote_path.text().strip()
            if not remote_root or not Path(remote_root).exists():
                QMessageBox.warning(self, "目录无效", "启用了移动端同步，但移动端修图目录不存在！")
                return

        sub_rel = self._get_resolved_subpath()

        # 持久化记忆
        self.st.setValue("last_work_root_dir", work_root)
        self.st.setValue("export_enable_remote", self.cb_enable_remote.isChecked())
        self.st.setValue("export_path_template", self.edit_template.text().strip() or "{coser_name}")
        if self.cb_enable_remote.isChecked():
            self.st.setValue("export_remote_path", self.edit_remote_path.text().strip())

        # 核心：根据通配符展开的多级相对路径构建输出
        self.final_dest_dir = Path(work_root) / sub_rel
        self.final_raw_src_dir = Path(work_root)
        self.final_smb_dest_dir = (Path(self.edit_remote_path.text().strip()) / sub_rel) if self.cb_enable_remote.isChecked() else None
        self.accept()

# ==============================================================================
# P0.2 漫展画廊相册组件
# ==============================================================================
class AlbumPageWidget(QWidget):
    image_exts = VALID_IMAGE_EXTS        # 子类覆盖即可变身 RAW 专属画廊
    settings_dir_key = "last_album_dir"  # 子类覆盖，避免和主画廊互相顶掉记忆路径
    sig_selection_changed = Signal(str, int, int)
    sig_toggle_cinema_fullscreen = Signal()
    sig_enter_darkroom = Signal(list, dict, str)
    sig_viewer_active = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.current_dir = ""
        self.photos = []
        self._all_photos_found = []
        self._all_jpgs = []
        self._all_raws = []
        self._sub_dirs = []
        self.ratings = {}
        self.photo_locations = {}
        self.categories = {}
        self._classify_worker = None
        self.face_clusters = []
        self.photo_people = {}
        self.active_person_id = None
        self._face_worker = None
        self._face_job_id = 0
        self._retired_face_workers = set()
        self.model = PhotoListModel()
        self.active_cache_dir = None
        self._live_thumb_tasks = set()   # QRunnable 存续保险（防 autoDelete 与 GC 双重析构）
        self.warmup_total = 0
        self.warmup_finished_count = 0
        self._load_gen_id = 0
        self._queued_thumb_paths = set()
        self._folder_cover_cache = {}
        self._boot_full_load_done = False
        self._thumb_pool = QThreadPool(self)
        self._thumb_pool.setMaxThreadCount(min(6, os.cpu_count() or 4))
        self._upgrade_pool = QThreadPool(self)
        self._upgrade_pool.setMaxThreadCount(2)

        self.nav_history = []
        self.nav_index = -1

        # 缩略图 ↔ 全图共享元素过渡：记录当前是否由网格双击进入，以及复用的顶层动画遮罩
        self._viewer_opened_from_thumbnail = False
        self._photo_zoom_transition = None

        self._init_ui()
        self._load_initial_default_path()

    def _init_ui(self):
        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        self.page_stack = QStackedWidget()

        self.gallery_container = QWidget()
        g_layout = QVBoxLayout(self.gallery_container)
        g_layout.setContentsMargins(0, 0, 0, 0)
        g_layout.setSpacing(6)

        # 【Windows 11 资源管理器风格：全宽独立双行面板】
        self.header_widget = QFrame()
        self.header_widget.setObjectName("ExplorerToolbar")
        self.header_widget.setStyleSheet("""
            QFrame#ExplorerToolbar {
                background-color: #141418;
                border-bottom: 1px solid #27272f;
                padding: 4px 6px;
            }
        """)
        h_vlayout = QVBoxLayout(self.header_widget)
        h_vlayout.setContentsMargins(6, 4, 6, 4)
        h_vlayout.setSpacing(6)

        btn_nav_style = """
            QPushButton {
                background-color: #27272a;
                border: 1px solid #3f3f46;
                border-radius: 4px;
                padding: 4px 10px;
                font-weight: bold;
                color: #e4e4e7;
            }
            QPushButton:hover { background-color: #3f3f46; color: #ffffff; }
            QPushButton:disabled { background-color: #18181b; color: #52525b; border-color: #27272a; }
        """

        # 第一行：全宽物理地址导航行 (大图检视时整行隐藏)
        self.row1_widget = QWidget()
        row1 = QHBoxLayout(self.row1_widget)
        row1.setContentsMargins(0, 0, 0, 0)
        row1.setSpacing(6)

        self.btn_nav_back = QPushButton("←")
        self.btn_nav_back.setStyleSheet(btn_nav_style)
        self.btn_nav_back.setToolTip("后退")
        self.btn_nav_back.setEnabled(False)
        self.btn_nav_back.clicked.connect(self._nav_go_back)
        row1.addWidget(self.btn_nav_back)

        self.btn_nav_forward = QPushButton("→")
        self.btn_nav_forward.setStyleSheet(btn_nav_style)
        self.btn_nav_forward.setToolTip("前进")
        self.btn_nav_forward.setEnabled(False)
        self.btn_nav_forward.clicked.connect(self._nav_go_forward)
        row1.addWidget(self.btn_nav_forward)

        self.btn_nav_up = QPushButton("↑")
        self.btn_nav_up.setStyleSheet(btn_nav_style)
        self.btn_nav_up.setToolTip("向上一级")
        self.btn_nav_up.clicked.connect(self._nav_go_up)
        row1.addWidget(self.btn_nav_up)

        self.edit_address = QLineEdit()
        self.edit_address.setPlaceholderText("输入或粘贴物理路径，回车秒级跳转...")
        self.edit_address.setStyleSheet("QLineEdit { background-color: #121214; border: 1px solid #3f3f46; border-radius: 4px; padding: 5px 8px; color: #38bdf8; font-family: 'Segoe UI', sans-serif; font-size: 12px; } QLineEdit:focus { border: 1px solid #38bdf8; }")
        self.edit_address.returnPressed.connect(self._on_address_entered)
        row1.addWidget(self.edit_address, stretch=1)

        self.btn_open = QPushButton("📂 浏览...")
        self.btn_open.setStyleSheet(btn_nav_style)
        self.btn_open.clicked.connect(self._browse_folder)
        row1.addWidget(self.btn_open)

        h_vlayout.addWidget(self.row1_widget)

        # 第二行：双模式菜单栏容器 (画廊模式 / 检视器模式 二选一)
        self.row2_widget = QWidget()
        row2 = QHBoxLayout(self.row2_widget)
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(8)

        # 模式 A: 画廊专属控制行
        self.row2_gallery_box = QWidget()
        row2_gal = QHBoxLayout(self.row2_gallery_box)
        row2_gal.setContentsMargins(0, 0, 0, 0)
        row2_gal.setSpacing(8)

        self.btn_back_to_chars = QPushButton("‹ 返回角色墙")
        self.btn_back_to_chars.setVisible(False)
        self.btn_back_to_chars.setStyleSheet("QPushButton { background-color: #0284c7; border: none; border-radius: 4px; padding: 4px 10px; font-weight: bold; color: #ffffff; } QPushButton:hover { background-color: #0369a1; }")
        self.btn_back_to_chars.clicked.connect(self._back_to_character_wall)
        row2_gal.addWidget(self.btn_back_to_chars)

        self.btn_select_mode = QPushButton("☑ 选择照片")
        self.btn_select_mode.setStyleSheet("QPushButton { background-color: #27272a; border: 1px solid #3f3f46; border-radius: 4px; padding: 4px 12px; font-weight: bold; } QPushButton:hover { background-color: #3f3f46; }")
        self.btn_select_mode.clicked.connect(self._toggle_selection_mode)
        row2_gal.addWidget(self.btn_select_mode)

        self.btn_burst_group = QPushButton("📦 连拍分组")
        self.btn_burst_group.setCheckable(True)
        self.btn_burst_group.setToolTip("开启后按快门时间与画面连续性自动叠放连拍/快速单点照片；右击堆叠卡片炸开铺满屏幕")
        self.btn_burst_group.setStyleSheet("QPushButton { background-color: #27272a; border: 1px solid #3f3f46; border-radius: 4px; padding: 4px 10px; font-weight: bold; } QPushButton:checked { background-color: #0c4a6e; border-color: #38bdf8; color: #38bdf8; } QPushButton:hover { background-color: #3f3f46; }")
        self.btn_burst_group.toggled.connect(self._on_burst_group_toggled)
        row2_gal.addWidget(self.btn_burst_group)
        self.btn_ai_classify = QPushButton("🏷️ AI 分类")
        self.btn_ai_classify.setToolTip("利用本地 YOLOv8 + 场景分析，对当前目录进行 人像 / 风景 / 飞鸟 / 动物 分类")
        self.btn_ai_classify.setStyleSheet("QPushButton { background-color: #27272a; border: 1px solid #3f3f46; border-radius: 4px; padding: 4px 10px; font-weight: bold; } QPushButton:hover { background-color: #3f3f46; color: #38bdf8; }")
        self.btn_ai_classify.clicked.connect(self._on_ai_classify_clicked)

        self.btn_ai_faces = QPushButton("🧑‍🤝‍🧑 人物聚类")
        self.btn_ai_faces.setToolTip("利用本地 SCRFD + ArcFace，将同一模特/Coser 的照片自动聚在一起（双击角色头像查看照片）")
        self.btn_ai_faces.setStyleSheet("QPushButton { background-color: #27272a; border: 1px solid #3f3f46; border-radius: 4px; padding: 4px 10px; font-weight: bold; } QPushButton:hover { background-color: #3f3f46; color: #38bdf8; }")
        self.btn_ai_faces.clicked.connect(self._on_ai_faces_clicked)

        lbl_fmt = QLabel("格式:")
        lbl_fmt.setStyleSheet("color: #a1a1aa; font-size: 12px;")
        row2_gal.addWidget(lbl_fmt)

        self.combo_format = QComboBox()
        self.combo_format.setMinimumWidth(125)
        self.combo_format.addItem("📷 仅 JPG 照片", "jpg")
        self.combo_format.addItem("🎞️ 仅 RAW 格式", "raw")
        self.combo_format.addItem("🔀 全部格式 (混合)", "all")
        self.combo_format.currentIndexChanged.connect(self._on_sort_or_filter_changed)
        row2_gal.addWidget(self.combo_format)

        lbl_sort = QLabel("排序:")
        lbl_sort.setStyleSheet("color: #a1a1aa; font-size: 12px;")
        row2_gal.addWidget(lbl_sort)

        self.combo_sort = QComboBox()
        self.combo_sort.setMinimumWidth(140)
        self.combo_sort.addItem("创建日期 (新→旧)", "mtime_desc")
        self.combo_sort.addItem("创建日期 (旧→新)", "mtime_asc")
        self.combo_sort.addItem("文件名 (A→Z)", "name")
        self.combo_sort.addItem("文件大小 (大→小)", "size_desc")
        self.combo_sort.addItem("⭐ 打星优先 (高→低)", "rating")
        self.combo_sort.addItem("🗺️ 地图模式 (拍摄地点)", "map")
        self.combo_sort.addItem("🧑‍🤝‍🧑 角色模式 (按人物)", "character")
        self.combo_sort.addItem("🕰️ 时间轴模式 (Cover Flow)", "timeline")
        self.combo_sort.currentIndexChanged.connect(self._on_sort_or_filter_changed)
        row2_gal.addWidget(self.combo_sort)

        lbl_date = QLabel("日期:")
        lbl_date.setStyleSheet("color: #a1a1aa; font-size: 12px;")
        row2_gal.addWidget(lbl_date)

        self.combo_date = QComboBox()
        self.combo_date.setMinimumWidth(112)
        self.combo_date.addItem("最近 3 个月", "90d")
        self.combo_date.addItem("最近 30 天", "30d")
        self.combo_date.addItem("最近 1 年", "1y")
        cur_y = datetime.now().year
        for yr in range(cur_y, cur_y - 3, -1):
            self.combo_date.addItem(f"{yr} 年", f"year_{yr}")
        self.combo_date.addItem("📅 全部时间", "all")
        self.combo_date.currentIndexChanged.connect(self._on_sort_or_filter_changed)
        row2_gal.addWidget(self.combo_date)

        self.star_filter_mode = "all"
        self.btn_filter_menu = QPushButton("全部照片 ▾")
        self.btn_filter_menu.setMinimumWidth(115)
        self.btn_filter_menu.setStyleSheet(
            "QPushButton { background-color: #1c1c22; border: 1px solid #3f3f46; border-radius: 6px; padding: 6px 10px; color: #fafafa; text-align: left; font-weight: normal; }"
            "QPushButton:hover, QPushButton:focus { border: 1px solid #38bdf8; }"
            "QPushButton::menu-indicator { image: none; width: 0px; }"
        )
        self.filter_menu = QMenu(self)
        self.filter_menu.setStyleSheet(
            "QMenu { background-color: #18181e; border: 1px solid #3f3f46; border-radius: 6px; padding: 6px; color: #e4e4e7; }"
            "QMenu::item { padding: 5px 14px; border-radius: 4px; }"
            "QMenu::item:selected { background-color: #0284c7; color: #ffffff; }"
            "QMenu::separator { height: 1px; background: #27272f; margin: 4px 6px; }"
        )
        self.btn_filter_menu.setMenu(self.filter_menu)

        from PySide6.QtWidgets import QWidgetAction
        from PySide6.QtGui import QActionGroup

        star_group = QActionGroup(self)
        star_group.setExclusive(True)
        self._star_actions = {}
        for label, mode_val in (("全部照片", "all"), ("仅已打星 ⭐", "rated"), ("仅未打星", "unrated")):
            act = QAction(label, self)
            act.setCheckable(True)
            act.setChecked(mode_val == "all")
            act.triggered.connect(lambda ch=False, m=mode_val: self._on_star_filter_selected(m))
            star_group.addAction(act)
            self.filter_menu.addAction(act)
            self._star_actions[mode_val] = act

        # AI 工具集中在“仅未打星”正下方，不再占用顶部工具栏。
        ai_tools_w = QWidget()
        ai_tools_l = QVBoxLayout(ai_tools_w)
        ai_tools_l.setContentsMargins(8, 3, 8, 3)
        ai_tools_l.setSpacing(4)
        for btn in (self.btn_ai_classify, self.btn_ai_faces):
            btn.setMinimumWidth(160)
            ai_tools_l.addWidget(btn)
            btn.clicked.connect(self.filter_menu.hide)
        self.ai_tools_menu_action = QWidgetAction(self.filter_menu)
        self.ai_tools_menu_action.setDefaultWidget(ai_tools_w)
        self.filter_menu.addAction(self.ai_tools_menu_action)

        self.filter_menu.addSeparator()

        # 快捷 全选 / 全不选 按钮行
        ops_w = QWidget()
        ops_l = QHBoxLayout(ops_w)
        ops_l.setContentsMargins(8, 2, 8, 4)
        ops_l.setSpacing(6)
        b_all = QPushButton("全选")
        b_none = QPushButton("全不选")
        for b in (b_all, b_none):
            b.setStyleSheet("QPushButton { background-color: #27272a; border: 1px solid #3f3f46; border-radius: 3px; padding: 2px 10px; font-size: 11px; color: #e4e4e7; } QPushButton:hover { border-color: #38bdf8; color: #38bdf8; }")
        b_all.clicked.connect(lambda: self._set_all_cat_checkboxes(True))
        b_none.clicked.connect(lambda: self._set_all_cat_checkboxes(False))
        ops_l.addWidget(b_all)
        ops_l.addWidget(b_none)
        ops_act = QWidgetAction(self.filter_menu)
        ops_act.setDefaultWidget(ops_w)
        self.filter_menu.addAction(ops_act)

        # 全部分类复选框（点选不关闭菜单）
        self.cat_checkboxes = {}
        cat_defs = [
            ("person", "👤 人像 (含多人)"),
            ("landscape", "🏞️ 风景"),
            ("bird", "🐦 飞鸟"),
            ("animal", "🐾 动物"),
            ("urban", "🏙️ 建筑 / 夜景"),
            ("food", "🍔 美食 / 餐饮"),
            ("item", "📦 物品"),
            ("screen", "📱 屏幕 / 截图"),
            ("other", "🏺 静物 / 其他"),
        ]
        for key, label in cat_defs:
            row_w = QWidget()
            row_l = QHBoxLayout(row_w)
            row_l.setContentsMargins(10, 2, 12, 2)
            cb = QCheckBox(label)
            cb.setChecked(True)
            cb.setStyleSheet("QCheckBox { color: #e4e4e7; font-size: 12px; spacing: 6px; } QCheckBox:checked { color: #38bdf8; font-weight: bold; }")
            cb.toggled.connect(self._on_cat_checkbox_changed)
            row_l.addWidget(cb)
            wa = QWidgetAction(self.filter_menu)
            wa.setDefaultWidget(row_w)
            self.filter_menu.addAction(wa)
            self.cat_checkboxes[key] = cb

        row2_gal.addWidget(self.btn_filter_menu)

        self.edit_search = QLineEdit()
        self.edit_search.setPlaceholderText("🔍 搜索文件夹 / 文件名...")
        self.edit_search.setClearButtonEnabled(True)
        self.edit_search.setFixedWidth(190)
        self.edit_search.setStyleSheet(
            "QLineEdit { background-color: #121214; border: 1px solid #3f3f46; border-radius: 4px; "
            "padding: 3px 8px; color: #f4f4f5; font-size: 12px; } "
            "QLineEdit:focus { border: 1px solid #38bdf8; }"
        )
        self.edit_search.textChanged.connect(self._on_search_changed)
        row2_gal.addWidget(self.edit_search)

        row2_gal.addStretch()

        self.lbl_stats = QLabel("素材: 0 项")
        self.lbl_stats.setStyleSheet("color: #a1a1aa; padding-right: 4px; font-weight: bold;")
        row2_gal.addWidget(self.lbl_stats)

        row2.addWidget(self.row2_gallery_box)

# 模式 B: 大图检视器专属顶部菜单栏 (36px 紧凑极客细轨)
        self.row2_viewer_box = QWidget()
        self.row2_viewer_box.setVisible(False)
        self.row2_viewer_box.setFixedHeight(36)
        self.row2_viewer_layout = QHBoxLayout(self.row2_viewer_box)
        self.row2_viewer_layout.setContentsMargins(0, 0, 6, 0)
        self.row2_viewer_layout.setSpacing(0)
        row2.addWidget(self.row2_viewer_box, stretch=1)

        h_vlayout.addWidget(self.row2_widget)

        settings = QSettings("AnicropGeeks", "AnicropStudio")
        self.combo_format.blockSignals(True)
        idx = self.combo_format.findData(settings.value("album_format_mode", "jpg"))
        self.combo_format.setCurrentIndex(max(0, idx))
        self.combo_format.blockSignals(False)

        self.combo_sort.blockSignals(True)
        idx = self.combo_sort.findData(settings.value("album_sort_mode", "mtime_desc"))
        self.combo_sort.setCurrentIndex(max(0, idx))
        self.combo_sort.blockSignals(False)
        self.combo_date.blockSignals(True)
        idx_d = self.combo_date.findData(settings.value("album_date_filter", "90d"))
        self.combo_date.setCurrentIndex(max(0, idx_d))
        self.combo_date.blockSignals(False)
        saved_star = str(settings.value("album_filter_mode", "all"))
        if saved_star in self._star_actions:
            self.star_filter_mode = saved_star
            self._star_actions[saved_star].setChecked(True)
        self._refresh_filter_btn_text()

        # 【核心实例】画廊网格视图
        self.gallery = AdvancedGalleryView(self, is_darkroom=False)
        self.gallery.setModel(self.model)
        self.setAcceptDrops(True)
        self.gallery.setAcceptDrops(False)
        self.gallery.viewport().setAcceptDrops(False)
        self.gallery.delegate.ratings = self.ratings
        self.categories = load_class_cache(self.active_cache_dir)
        self.gallery.delegate.categories = self.categories
        self.gallery.doubleClicked.connect(self._on_gallery_double_clicked)
        self.gallery.selectionModel().currentChanged.connect(self._on_current_changed)
        self.gallery.sig_zoom_requested.connect(self._on_grid_zoom_step)
        self.gallery.sig_selection_state_changed.connect(self._on_selection_updated)
        self.gallery.sig_burst_right_clicked.connect(self._on_burst_right_clicked)

        
        g_layout.addWidget(self.gallery, stretch=1)

        # 底部控制条
        bottom_bar = QFrame()
        bottom_bar.setStyleSheet("background-color: #18181b; border-radius: 6px; border: 1px solid #27272a;")
        b_layout = QHBoxLayout(bottom_bar)
        b_layout.setContentsMargins(12, 4, 12, 4)

        lbl_hint = QLabel(
            "💡 提示：双击打开文件夹 / 进大图；【Ctrl+滚轮】缩放缩略图；选择模式下【Ctrl+单击】单选，【Shift+单击】范围连选"
        )
        lbl_hint.setMinimumWidth(0)
        lbl_hint.setStyleSheet("color: #71717a; font-size: 11px;")
        b_layout.addWidget(lbl_hint)

        b_layout.addStretch()

        self.btn_reassign_char = QPushButton("🏷️ 将角色修正至...", bottom_bar)
        self.btn_reassign_char.setStyleSheet(
            "QPushButton { background-color: #27272a; color: #38bdf8; font-weight: bold; font-size: 12px; border: 1px solid #0284c7; border-radius: 12px; padding: 4px 14px; }"
            "QPushButton:hover { background-color: #0c4a6e; color: #ffffff; }"
        )
        self.btn_reassign_char.setVisible(False)
        self.btn_reassign_char.clicked.connect(self._on_reassign_char_clicked)
        b_layout.addWidget(self.btn_reassign_char)

        self.btn_enter_darkroom = QPushButton("🧪 进入暗房 (已选 0 张)  ➔", bottom_bar)
        self.btn_enter_darkroom.setStyleSheet("""
            QPushButton {
                background-color: #0284c7;
                color: white;
                font-weight: bold;
                font-size: 12px;
                border: none;
                border-radius: 12px;
                padding: 4px 18px;
            }
            QPushButton:hover { background-color: #0369a1; }
        """)
        self.btn_enter_darkroom.setVisible(False)
        self.btn_enter_darkroom.clicked.connect(self._on_enter_darkroom_clicked)
        b_layout.addWidget(self.btn_enter_darkroom)

        b_layout.addStretch()

        self.lbl_slider_val = QLabel("缩略图: 100%", bottom_bar)
        self.lbl_slider_val.setStyleSheet("color: #38bdf8; font-weight: bold; font-size: 12px;")
        b_layout.addWidget(self.lbl_slider_val)

        self.slider_grid_size = QSlider(Qt.Horizontal, bottom_bar)
        self.slider_grid_size.setRange(130, 420)
        self.slider_grid_size.setValue(220)
        self.slider_grid_size.setFixedWidth(140)
        self.slider_grid_size.valueChanged.connect(self._on_grid_slider_changed)
        b_layout.addWidget(self.slider_grid_size)

        g_layout.addWidget(bottom_bar)
        self.page_stack.addWidget(self.gallery_container)

        self.loading_box = QFrame()
        self.loading_box.setStyleSheet("background-color: #121214;")
        load_layout = QVBoxLayout(self.loading_box)
        load_layout.setAlignment(Qt.AlignCenter)
        load_layout.setSpacing(14)

        self.lbl_loading_title = QLabel("⚡ 正在极速预热超清 512px 缩略图...")
        self.lbl_loading_title.setStyleSheet("font-size: 16px; font-weight: bold; color: #38bdf8;")
        load_layout.addWidget(self.lbl_loading_title, alignment=Qt.AlignCenter)

        self.progress_loading = QProgressBar()
        self.progress_loading.setFixedWidth(460)
        self.progress_loading.setValue(0)
        load_layout.addWidget(self.progress_loading, alignment=Qt.AlignCenter)

        self.lbl_loading_detail = QLabel("已就绪: 0 / 0 (0%)")
        self.lbl_loading_detail.setStyleSheet("color: #a1a1aa; font-family: monospace;")
        load_layout.addWidget(self.lbl_loading_detail, alignment=Qt.AlignCenter)
        self.page_stack.addWidget(self.loading_box)

        # 单张大图检视器
        self.photo_viewer = SinglePhotoViewer(self, is_darkroom=False)
        self.photo_viewer.sig_back_to_gallery.connect(self._on_viewer_back)
        self.photo_viewer.sig_async_photo_ready.connect(self._on_album_async_photo_ready)
        self.photo_viewer.sig_toggle_cinema_fullscreen.connect(self.sig_toggle_cinema_fullscreen)
        self.photo_viewer.sig_toggle_mark_requested.connect(self._on_viewer_toggle_select)
        self.photo_viewer.sig_photo_changed.connect(self.sig_selection_changed)
        self.photo_viewer.sig_rating_requested.connect(self._on_viewer_rating_requested)

        # 左侧：正方形撑满高度的 "<" 返回按键
        self.row2_viewer_layout.addWidget(self.photo_viewer.btn_back)
        self.row2_viewer_layout.addStretch(1)

        # 文件名独立挂载到顶栏父容器，由 _relayout_overlays 按照片视口中轴线绝对居中
        self.photo_viewer.lbl_filename.setParent(self.row2_viewer_box)

        # 右侧：方案 B 单排紧凑功能胶囊组 (高度 22px，水平无缝连排，彻底取代旧田字格)
        tool_capsule = QFrame()
        tool_capsule.setStyleSheet("QFrame { background-color: #18181c; border: 1px solid #2e2e36; border-radius: 3px; }")
        tool_capsule_l = QHBoxLayout(tool_capsule)
        tool_capsule_l.setContentsMargins(2, 2, 2, 2)
        tool_capsule_l.setSpacing(3)
        tool_capsule_l.addWidget(self.photo_viewer.btn_burst_scope)
        tool_capsule_l.addWidget(self.photo_viewer.btn_eye_zoom)
        tool_capsule_l.addWidget(self.photo_viewer.btn_af_toggle)
        tool_capsule_l.addWidget(self.photo_viewer.btn_lock_viewport)
        tool_capsule_l.addWidget(self.photo_viewer.btn_compare)
        tool_capsule_l.addWidget(self.photo_viewer.btn_compare_sync)
        tool_capsule_l.addWidget(self.photo_viewer.btn_grid_toggle)
        tool_capsule_l.addWidget(self.photo_viewer.btn_crop_toggle)
        tool_capsule_l.addWidget(self.photo_viewer.btn_crop_preview)
        tool_capsule_l.addWidget(self.photo_viewer.combo_crop_ratio)
        tool_capsule_l.addWidget(self.photo_viewer.lbl_crop_live_ratio)
        tool_capsule_l.addWidget(self.photo_viewer.lbl_target_badge)
        self.row2_viewer_layout.addWidget(tool_capsule)

        self.page_stack.addWidget(self.photo_viewer)

        self.map_view = MapGalleryWidget(self)
        self.map_view.sig_open_photo.connect(self._on_map_open_photo)
        self.map_view.sig_locations_updated.connect(self._on_locations_updated)
        self.page_stack.addWidget(self.map_view)

        self.character_view = CharacterGridWidget(self)
        self.character_view.sig_character_selected.connect(self._on_character_wall_selected)
        self.character_view.sig_cluster_requested.connect(self._on_ai_faces_clicked)
        self.character_view.sig_rename_requested.connect(self._rename_person_cluster)
        self.character_view.sig_merge_requested.connect(self._on_drag_merge_characters)
        self.character_view.sig_delete_requested.connect(self._on_drag_delete_character)
        self.page_stack.addWidget(self.character_view)
        self.timeline_view = TimelineCoverFlowWidget(self)
        self.timeline_view.sig_open_photo.connect(self._on_timeline_open_photo)
        self.timeline_view.sig_folder_changed.connect(self._on_timeline_folder_changed)
        self.page_stack.addWidget(self.timeline_view)

        root_layout.addWidget(self.page_stack)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                if url.isLocalFile():
                    lp = url.toLocalFile()
                    if os.path.isdir(lp) or Path(lp).suffix.lower() in (VALID_IMAGE_EXTS | RAW_IMAGE_EXTS):
                        event.acceptProposedAction()
                        return
        event.ignore()

    def dropEvent(self, event):
        if not event.mimeData().hasUrls():
            return
        for url in event.mimeData().urls():
            if not url.isLocalFile():
                continue
            lp = url.toLocalFile()
            if os.path.isdir(lp):
                if self.page_stack.currentIndex() == 2:
                    self.row1_widget.setVisible(True)
                    self.row2_gallery_box.setVisible(True)
                    self.row2_viewer_box.setVisible(False)
                    self.sig_viewer_active.emit(False)
                self.load_folder(lp, record_history=True)
                event.acceptProposedAction()
                return
            elif os.path.isfile(lp) and Path(lp).suffix.lower() in (VALID_IMAGE_EXTS | RAW_IMAGE_EXTS):
                self.open_photo_direct(lp)
                event.acceptProposedAction()
                return

    def _load_initial_default_path(self):
        settings = QSettings("AnicropGeeks", "AnicropStudio")
        default_path = settings.value("default_album_path", "") or settings.value(self.settings_dir_key, "")
        if default_path and Path(default_path).exists() and Path(default_path).is_dir():
            self.load_folder(default_path, record_history=True)

    def open_photo_direct(self, file_path: str):
        """外部双击/右键单张照片打开时，直接跳过网格，毫秒级炸进大图检视器看图验焦"""
        p = Path(file_path)
        if not p.exists() or not p.is_file():
            return

        # 1. 格式与日期兜底：避免右键打开 RAW 或老照片时被默认筛选器过滤掉
        if is_raw_file(str(p)) and hasattr(self, "combo_format"):
            if self.combo_format.currentData() == "jpg":
                self.combo_format.blockSignals(True)
                idx_all = self.combo_format.findData("all")
                if idx_all >= 0:
                    self.combo_format.setCurrentIndex(idx_all)
                self.combo_format.blockSignals(False)

        if hasattr(self, "combo_date") and not self._passes_date_filter(str(p)):
            self.combo_date.blockSignals(True)
            idx_date_all = self.combo_date.findData("all")
            if idx_date_all >= 0:
                self.combo_date.setCurrentIndex(idx_date_all)
            self.combo_date.blockSignals(False)

        folder = str(p.parent)
        self.load_folder(folder, record_history=True)

        full_list = list(getattr(self, "_ungrouped_photos", self.photos))
        abs_target = str(p)
        target_norm = os.path.normcase(os.path.abspath(abs_target))

        matched_path = None
        for item in full_list:
            if os.path.normcase(os.path.abspath(item)) == target_norm:
                matched_path = item
                break

        if matched_path is None:
            full_list = [abs_target] + full_list
            matched_path = abs_target

        idx = full_list.index(matched_path)
        is_checked = matched_path in self.gallery.delegate.selected_set

        # 外部直接打开并非从可见缩略图双击进入，不播放缩略图→全图过渡
        self._viewer_opened_from_thumbnail = False
        self.row1_widget.setVisible(False)
        self.row2_gallery_box.setVisible(False)
        self.row2_viewer_box.setVisible(True)
        self.page_stack.setCurrentIndex(2)
        self.photo_viewer.load_context(
            idx, full_list,
            thumb_cache=self.gallery.delegate.thumb_cache,
            is_marked=is_checked,
            full_photo_list=full_list
        )
        self.photo_viewer.setFocus()
        self.sig_viewer_active.emit(True)

    def _on_address_entered(self):
        text_path = self.edit_address.text().strip()
        p = Path(text_path)
        if p.exists() and p.is_dir():
            self.load_folder(str(p), record_history=True)
        else:
            QMessageBox.warning(self, "路径无效", f"无法访问指定的目录：\n{text_path}")
            self.edit_address.setText(self.current_dir)

    def _nav_go_back(self):
        if self.nav_index > 0:
            self.nav_index -= 1
            target = self.nav_history[self.nav_index]
            self.load_folder(target, record_history=False)
            self._update_nav_buttons()

    def _nav_go_forward(self):
        if self.nav_index < len(self.nav_history) - 1:
            self.nav_index += 1
            target = self.nav_history[self.nav_index]
            self.load_folder(target, record_history=False)
            self._update_nav_buttons()

    def _nav_go_up(self):
        if not self.current_dir:
            return
        cur_p = Path(self.current_dir)
        parent_p = cur_p.parent
        if parent_p and parent_p.exists() and parent_p != cur_p:
            self.load_folder(str(parent_p), record_history=True)

    def _update_nav_buttons(self):
        self.btn_nav_back.setEnabled(self.nav_index > 0)
        self.btn_nav_forward.setEnabled(self.nav_index < len(self.nav_history) - 1)

    def resizeEvent(self, event):
        super().resizeEvent(event)

    def _toggle_selection_mode(self):
        delegate = self.gallery.delegate
        delegate.is_selection_mode = not delegate.is_selection_mode
        if delegate.is_selection_mode:
            self.btn_select_mode.setText("✕ 取消选择")
            self.btn_select_mode.setStyleSheet("background-color: #7f1d1d; color: white; font-weight: bold; padding: 5px 12px;")
        else:
            self.btn_select_mode.setText("☑ 选择照片")
            self.btn_select_mode.setStyleSheet("QPushButton { background-color: #27272a; border: 1px solid #3f3f46; border-radius: 4px; padding: 5px 12px; font-weight: bold; } QPushButton:hover { background-color: #3f3f46; }")
            delegate.selected_set.clear()
            self.gallery.last_clicked_row = -1
            self.btn_enter_darkroom.setVisible(False)
        self.gallery.viewport().update()

    def _on_selection_updated(self):
        delegate = self.gallery.delegate
        sel_count = len(delegate.selected_set)
        if sel_count > 0:
            self.btn_enter_darkroom.setText(f"🧪 进入暗房 (已选 {sel_count} 张)  ➔")
            self.btn_enter_darkroom.setVisible(True)
            if hasattr(self, "btn_reassign_char"):
                self.btn_reassign_char.setVisible(True)
        else:
            self.btn_enter_darkroom.setVisible(False)
            if hasattr(self, "btn_reassign_char"):
                self.btn_reassign_char.setVisible(False)

    def _on_viewer_rating_requested(self, file_path: str, rating: int):
        """DPP 式打星: 写入 -> 回读校验 -> 三处联动(标题栏/卡片徽标/排序过滤)"""
        ok, msg = write_photo_rating(file_path, rating)
        if ok:
            # 穿透内存单趟缓存，确保回读直达物理磁盘
            _RAW_BUNDLE_CACHE.pop(file_path, None)
            if parse_photo_rating(file_path) == rating:
                self.ratings[file_path] = rating
                self._save_ratings_cache()
                self.photo_viewer.update_rating_label(rating)
                self._rebuild_photo_list()
                self.gallery.viewport().update()
                return
        detail = msg if not ok else "写入后回读校验不一致，文件可能受写保护"
        QMessageBox.warning(self, "打星写入失败", f"{Path(file_path).name}\n\n{detail}")

    def _on_viewer_toggle_select(self, file_path: str):
        delegate = self.gallery.delegate
        if file_path == "__CHECK_STATE__":
            cur_p = self.photo_viewer.get_active_path()
            self.photo_viewer.update_mark_ui(cur_p in delegate.selected_set)
            return

        if file_path in delegate.selected_set:
            delegate.selected_set.remove(file_path)
            self.photo_viewer.update_mark_ui(False)
        else:
            delegate.selected_set.add(file_path)
            self.photo_viewer.update_mark_ui(True)
        self._on_selection_updated()
        self.gallery.viewport().update()

    def _on_enter_darkroom_clicked(self):
        delegate = self.gallery.delegate
        # 核心：从全格式总池（JPG+RAW）中提取全部勾选项，绝不遗漏跨模式挑选的照片！
        all_pool = list(self._all_jpgs) + [p for p in self._all_raws if p not in self._all_jpgs]
        selected_list = [p for p in all_pool if p in delegate.selected_set]
        if selected_list:
            self.sig_enter_darkroom.emit(selected_list, delegate.thumb_cache, self.current_dir)

    def _on_grid_slider_changed(self, val: int):
        self.gallery.set_base_card_width(val)
        pct = int((val / 220) * 100)
        self.lbl_slider_val.setText(f"缩略图: {pct}%")

    def _on_grid_zoom_step(self, step: int):
        new_val = max(130, min(420, self.slider_grid_size.value() + step))
        self.slider_grid_size.setValue(new_val)

    def apply_scroll_step(self, step: int):
        self.gallery.update_scroll_step(step)

    def _resolve_folder_cache_dir(self, source_folder: Path) -> Path:
        cache_root = get_app_cache_root()
        folder_name = source_folder.name.strip() or "Unnamed"
        candidate = cache_root / folder_name
        meta_file = candidate / ".source_meta"

        idx = 1
        while candidate.exists():
            if meta_file.exists():
                try:
                    if meta_file.read_text(encoding="utf-8").strip() == str(source_folder.resolve()):
                        return candidate
                except Exception:
                    pass
            candidate = cache_root / f"{folder_name}_{idx:03d}"
            meta_file = candidate / ".source_meta"
            idx += 1

        candidate.mkdir(parents=True, exist_ok=True)
        try:
            meta_file.write_text(str(source_folder.resolve()), encoding="utf-8")
        except Exception:
            pass
        return candidate

    def _clear_character_state(self):
        """切换源文件夹时先移除上一个文件夹的全部角色状态。"""
        self.face_clusters = []
        self.photo_people = {}
        self.active_person_id = None
        if hasattr(self, "character_view"):
            self.character_view.selected_pid = None
            self.character_view.set_clusters([])
        self._rebuild_face_bar()

    def _load_character_state(self):
        """只从当前源文件夹对应的缓存子目录恢复角色状态。"""
        cached = load_face_cache(self.active_cache_dir)
        clusters = cached.get("clusters", [])
        photo_people = cached.get("photo_people", {})
        self.face_clusters = list(clusters) if isinstance(clusters, list) else []
        self.photo_people = dict(photo_people) if isinstance(photo_people, dict) else {}
        self.active_person_id = None
        if hasattr(self, "character_view"):
            self.character_view.selected_pid = None
            self.character_view.set_clusters(self._get_active_clusters())
        self._rebuild_face_bar()

    def _cancel_face_worker(self):
        """作废旧任务回调；未退出线程保留引用，但不再接收其结果。"""
        self._face_job_id += 1
        worker = self._face_worker
        self._face_worker = None
        if worker is not None and worker.isRunning():
            self._retired_face_workers.add(worker)
            worker.finished.connect(lambda w=worker: self._retired_face_workers.discard(w))
            worker.cancel()
            worker.wait(200)

    def load_folder(self, folder_path: str, record_history: bool = True):
        p = Path(folder_path.strip())
        if not p.exists() or not p.is_dir():
            return

        self.current_dir = str(p)
        self.edit_address.setText(self.current_dir)
        QSettings("AnicropGeeks", "AnicropStudio").setValue(self.settings_dir_key, self.current_dir)

        if record_history:
            self.nav_history = self.nav_history[:self.nav_index + 1]
            self.nav_history.append(self.current_dir)
            self.nav_index = len(self.nav_history) - 1
            self._update_nav_buttons()

        classify_worker = self._classify_worker
        if classify_worker is not None and classify_worker.isRunning():
            classify_worker.cancel()
            classify_worker.wait(200)
        self._cancel_face_worker()
        self._clear_character_state()
        self.btn_ai_faces.setEnabled(True)
        self.btn_ai_faces.setText("🧑‍🤝‍🧑 人物聚类")
        win = self.window()
        if hasattr(win, "indicator") and win.indicator:
            win.indicator.set_busy(False)

        self._load_gen_id += 1
        cur_gen = self._load_gen_id
        self._thumb_pool.clear()
        self._upgrade_pool.clear()
        self._queued_thumb_paths.clear()

        self.active_cache_dir = self._resolve_folder_cache_dir(p)
        migrate_legacy_cache(self.active_cache_dir)
        self.gallery.delegate.clear_cache()
        for k_dir, pix in self._folder_cover_cache.items():
            self.gallery.delegate.thumb_cache[k_dir] = pix
        cached_ratings_map = self._load_ratings_cache(self.active_cache_dir)
        self.photo_locations = load_cached_locations(self.active_cache_dir)

        sub_dirs = []
        found_jpgs = []
        found_raws = []

        for f in p.iterdir():
            if f.is_dir() and not f.name.startswith("."):
                sub_dirs.append(str(f))
            elif f.is_file():
                ext = f.suffix.lower()
                if ext in VALID_IMAGE_EXTS:
                    found_jpgs.append(str(f))
                elif ext in RAW_IMAGE_EXTS:
                    found_raws.append(str(f))

        sub_dirs.sort()
        self._sub_dirs = sub_dirs
        self._all_jpgs = found_jpgs
        self._all_raws = found_raws

        self._root_agg_photos = []
        self._root_person_photos = {}
        self._load_character_state()
        if hasattr(self, "edit_search"):
            self.edit_search.blockSignals(True)
            self.edit_search.clear()
            self.edit_search.blockSignals(False)

        _invalidate_dir_companion_cache(p)

        # 命中星级缓存：仅检查当前格式模式真正需要的文件，纯 JPG 模式下零触碰 RAW
        fmt_mode = self.combo_format.currentData() if hasattr(self, "combo_format") else "jpg"
        if fmt_mode == "jpg":
            check_found = found_jpgs
        elif fmt_mode == "raw":
            check_found = found_raws
        else:
            check_found = found_jpgs + found_raws

        valid_meta_paths = set()
        for fp in check_found:
            try:
                mt = os.path.getmtime(fp)
            except OSError:
                continue
            rec = cached_ratings_map.get(fp)
            if isinstance(rec, list) and len(rec) == 2 and rec[0] == mt:
                self.ratings[fp] = int(rec[1])
                valid_meta_paths.add(fp)

        self._is_loading_folder = True
        try:
            self._rebuild_photo_list()
        finally:
            self._is_loading_folder = False

        raw_warmup_list = getattr(self, "_ungrouped_photos", self.photos)
        # 核心铁律：RAW+JPG 同时存在时，严格只扫 JPG，排除多余 RAW
        warmup_list = self._dedup_scan_list(raw_warmup_list)
        filtered_dirs = self._get_filtered_subdirs()

        uncached_dirs = []
        for sd in filtered_dirs:
            if sd in self._folder_cover_cache:
                continue
            sd_cache = self._resolve_folder_cache_dir(Path(sd))
            thumbs_dir = sd_cache / "thumbs"
            cover_jpg = thumbs_dir / "_folder_cover.jpg"
            empty_flag = thumbs_dir / "_folder_cover.empty"
            if cover_jpg.exists():
                pix = QPixmap(str(cover_jpg))
                if not pix.isNull():
                    self._folder_cover_cache[sd] = pix
                    self.gallery.delegate.thumb_cache[sd] = pix
                    continue
            if empty_flag.exists():
                try:
                    if empty_flag.read_text(encoding="utf-8").strip() == str(os.path.getmtime(sd)):
                        continue
                except Exception:
                    pass
            uncached_dirs.append(sd)

        if not warmup_list:
            if not uncached_dirs:
                self.btn_open.setEnabled(True)
                self.page_stack.setCurrentIndex(0)
                self._select_first_item()
                self.gallery.viewport().update()
                return
            self.warmup_total = len(uncached_dirs)
            self.warmup_finished_count = 0
            self._warmup_done_fired = False
            self._provisional_pending = set()
            self.lbl_loading_title.setText("📁 正在加载子文件夹封面与缓存...")
            self.progress_loading.setValue(0)
            self.lbl_loading_detail.setText(f"封面就绪: 0 / {self.warmup_total} (0%)")
            self.page_stack.setCurrentIndex(1)
            self.btn_open.setEnabled(False)

            for sd in uncached_dirs:
                sd_cache = self._resolve_folder_cache_dir(Path(sd))
                c_task = FolderCoverTask(sd, sd_cache)
                c_task.setAutoDelete(False)
                c_task.signals.gen_id = cur_gen
                c_task.signals._owner_task = c_task
                self._live_thumb_tasks.add(c_task)
                c_task.signals.loaded.connect(self._on_single_thumb_cached)
                c_task.signals.task_done.connect(self._on_single_task_done)
                c_task.signals.task_done.connect(self._release_live_task)
                self._thumb_pool.start(c_task)
            return

        if uncached_dirs:
            for sd in uncached_dirs:
                sd_cache = self._resolve_folder_cache_dir(Path(sd))
                c_task = FolderCoverTask(sd, sd_cache)
                c_task.setAutoDelete(False)
                c_task.signals.gen_id = cur_gen
                c_task.signals._owner_task = c_task
                self._live_thumb_tasks.add(c_task)
                c_task.signals.loaded.connect(self._on_single_thumb_cached)
                c_task.signals.task_done.connect(self._release_live_task)
                self._thumb_pool.start(c_task)
        # 统计已有多少张图命中 .cache：只有 100% 全部命中才跳过进度条；每次开机首次加载强制走进度条全量拉齐
        cached_hits = 0
        for fp in warmup_list:
            try:
                mt = os.path.getmtime(fp)
                ck = hashlib.md5(f"{fp}_{mt}".encode("utf-8")).hexdigest()
                if (get_thumbs_dir(self.active_cache_dir) / f"{ck}.jpg").exists():
                    cached_hits += 1
            except OSError:
                pass

        force_full_boot_load = not getattr(self, "_boot_full_load_done", False)
        if force_full_boot_load:
            self._boot_full_load_done = True
        has_warm_cache = (not force_full_boot_load) and (cached_hits == len(warmup_list))

        self.warmup_total = len(warmup_list)
        self.warmup_finished_count = 0
        self._warmup_done_fired = False
        _crashlog(f"[album] load_folder {p} 共{len(warmup_list)}张 (命中缓存{cached_hits}张, boot_force={force_full_boot_load})")

        if has_warm_cache:
            cur_sort = self.combo_sort.currentData()
            if cur_sort == "character":
                self._enter_character_mode()
            elif cur_sort == "map":
                self._enter_map_mode()
            elif cur_sort == "timeline":
                self._enter_timeline_mode()
            else:
                self.page_stack.setCurrentIndex(0)
                self._select_first_item()
            self.btn_open.setEnabled(True)
        else:
            title_txt = (
                "⚡ 首次启动正在全量加载并校验文件夹图片..."
                if force_full_boot_load
                else "⚡ 正在极速预热超清 512px 缩略图..."
            )
            self.lbl_loading_title.setText(title_txt)
            self.progress_loading.setValue(0)
            self.lbl_loading_detail.setText(f"预热进度: 0 / {self.warmup_total} (0%)")
            self.page_stack.setCurrentIndex(1)
            self.btn_open.setEnabled(False)

        use_provisional = not force_full_boot_load
        self._provisional_pending = set()
        for photo_path in warmup_list:
            self._queued_thumb_paths.add(photo_path)
            skip_meta = photo_path in valid_meta_paths
            task = ThumbnailTask(photo_path, self.active_cache_dir, provisional_ok=use_provisional, skip_meta=skip_meta)
            task.setAutoDelete(False)
            task.signals.gen_id = cur_gen
            task.signals._owner_task = task
            self._live_thumb_tasks.add(task)
            task.signals.loaded.connect(self._on_single_thumb_cached)
            task.signals.task_done.connect(self._on_single_task_done)
            task.signals.meta_loaded.connect(self._on_rating_loaded)
            task.signals.provisional_used.connect(self._on_provisional_used)
            task.signals.task_done.connect(self._release_live_task)
            self._thumb_pool.start(task)

    def _load_ratings_cache(self, cache_dir: Path) -> dict:
        if not cache_dir:
            return {}
        rf = get_meta_dir(cache_dir) / "ratings_cache.json"
        if not rf.exists():
            return {}
        try:
            data = json.loads(rf.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_ratings_cache(self):
        if not self.active_cache_dir:
            return
        rf = get_meta_dir(self.active_cache_dir) / "ratings_cache.json"
        payload = {}
        for fp in (self._all_jpgs + self._all_raws):
            if fp in self.ratings:
                try:
                    payload[fp] = [os.path.getmtime(fp), int(self.ratings[fp])]
                except OSError:
                    pass
        try:
            rf.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def _release_live_task(self, _fp: str = ""):
        sender = self.sender()
        task = getattr(sender, "_owner_task", None) if sender is not None else None
        if task is not None:
            QTimer.singleShot(200, lambda t=task: self._live_thumb_tasks.discard(t))

    def _on_provisional_used(self, file_path: str):
        sender = self.sender()
        gen_id = getattr(sender, "gen_id", -1) if sender is not None else -1
        if gen_id != -1 and gen_id != self._load_gen_id:
            return
        self._provisional_pending.add(file_path)

    def _start_thumb_upgrade_pass(self):
        """预热结束后后台渐进把 EXIF 小图升级为全质量 512px 缩略图（并落盘缓存，下次秒开）"""
        pending = list(self._provisional_pending)
        self._provisional_pending = set()
        cur_gen = self._load_gen_id
        _crashlog(f"[album] 升级梯队启动 {len(pending)} 张")
        for photo_path in pending:
            task = ThumbnailTask(photo_path, self.active_cache_dir, provisional_ok=False)
            task.setAutoDelete(False)
            task.signals.gen_id = cur_gen
            task.signals._owner_task = task
            self._live_thumb_tasks.add(task)
            task.signals.loaded.connect(self._on_single_thumb_cached)
            task.signals.task_done.connect(self._release_live_task)
            self._upgrade_pool.start(task)

    def _on_single_thumb_cached(self, file_path: str, qimage: QImage):
        sender = self.sender()
        gen_id = getattr(sender, "gen_id", -1) if sender is not None else -1
        if gen_id != -1 and gen_id != self._load_gen_id:
            return
        pix = QPixmap.fromImage(qimage)
        self.gallery.delegate.thumb_cache[file_path] = pix

        if os.path.isdir(file_path):
            self._folder_cover_cache[file_path] = pix
        else:
            # 双向互认：JPG 扫完，同名 RAW 瞬间共享该缩略图，杜绝 RAW 产生扫描任务
            p = Path(file_path)
            tcache = self.gallery.delegate.thumb_cache
            if is_raw_file(file_path):
                comp = _find_companion_jpg(p)
                if comp is not None:
                    tcache[str(comp)] = pix
            elif self._all_raws:
                for r_cand in _find_companion_raws(p):
                    tcache[str(r_cand)] = pix

        if self.page_stack.currentIndex() == 0:
            if not getattr(self, "_thumb_repaint_timer", None):
                self._thumb_repaint_timer = QTimer(self)
                self._thumb_repaint_timer.setSingleShot(True)
                self._thumb_repaint_timer.setInterval(80)
                self._thumb_repaint_timer.timeout.connect(self.gallery.viewport().update)
            self._thumb_repaint_timer.start()

    def _on_single_task_done(self, file_path: str):
        sender = self.sender()
        gen_id = getattr(sender, "gen_id", -1) if sender is not None else -1
        if gen_id != -1 and gen_id != self._load_gen_id:
            return
        self.warmup_finished_count += 1
        pct = int((min(self.warmup_finished_count, self.warmup_total) / self.warmup_total) * 100) if self.warmup_total > 0 else 100
        self.progress_loading.setValue(pct)
        self.lbl_loading_detail.setText(f"预热进度: {self.warmup_finished_count} / {self.warmup_total} ({pct}%)")

        # 幂等：完成收尾只允许执行一次（历史上 task_done 重复发射会把这里触发 N 遍，
        # 反复 reset 模型 + 重复启动升级梯队，用户点击时模型正在重建 → 闪退）
        if self.warmup_finished_count >= self.warmup_total and not getattr(self, "_warmup_done_fired", False):
            self._warmup_done_fired = True
            _crashlog(f"[album] 预热完成，待升级 {len(self._provisional_pending)} 张")
            self._save_ratings_cache()
            self.btn_open.setEnabled(True)
            self._rebuild_photo_list()

            # 若当前已通过“打开方式”或双击进入大图检视器，严禁异步回调把页面踢回画廊
            in_viewer = (self.page_stack.currentIndex() == 2) or self.row2_viewer_box.isVisible()
            if in_viewer:
                self.gallery.viewport().update()
                self.photo_viewer.filmstrip_view.viewport().update()
            else:
                cur_sort = self.combo_sort.currentData()
                if cur_sort == "map":
                    self._enter_map_mode()
                elif cur_sort == "character":
                    self._enter_character_mode()
                elif cur_sort == "timeline":
                    self._enter_timeline_mode()
                else:
                    self.page_stack.setCurrentIndex(0)
                    self._select_first_item()
                    self.gallery.viewport().update()
                if self.photos and not self.gallery.currentIndex().isValid():
                    self.sig_selection_changed.emit(self.photos[0], 0, len(self.photos))

            self._start_thumb_upgrade_pass()

    def _on_ai_faces_clicked(self):
        pool = list(self._all_jpgs) + [p for p in self._all_raws if p not in self._all_jpgs]
        if not pool:
            return
        if self._face_worker is not None and self._face_worker.isRunning():
            return
        self.btn_ai_faces.setEnabled(False)
        self.btn_ai_faces.setText("⏳ 聚类中...")
        win = self.window()
        if hasattr(win, "indicator") and win.indicator:
            win.indicator.set_busy(True)

        cache_dir = self.active_cache_dir
        source_dir = self.current_dir
        self._face_job_id += 1
        job_id = self._face_job_id
        worker = FaceClusterWorker(pool, cache_dir)
        self._face_worker = worker
        worker.sig_progress.connect(
            lambda done, tot, jid=job_id: self._on_face_progress(done, tot, jid)
        )
        worker.sig_finished.connect(
            lambda data, w=worker, jid=job_id, cache=cache_dir, source=source_dir:
            self._on_faces_finished(data, w, jid, cache, source)
        )
        worker.start()

    def _on_face_progress(self, done: int, total: int, job_id: int):
        if job_id != self._face_job_id:
            return
        self.lbl_stats.setText(f"🧑‍🤝‍🧑 人脸聚类中: {done} / {total} 组...")

    def _on_faces_finished(
        self, data: dict, worker, job_id: int, cache_dir: Path, source_dir: str
    ):
        """仅接收仍属于当前文件夹的任务结果，并自动保存到该文件夹缓存。"""
        if job_id != self._face_job_id or worker is not self._face_worker:
            return
        if cache_dir != self.active_cache_dir:
            return
        try:
            if Path(source_dir).resolve() != Path(self.current_dir).resolve():
                return
        except OSError:
            return

        clusters = data.get("clusters", [])
        photo_people = data.get("photo_people", {})
        self.face_clusters = list(clusters) if isinstance(clusters, list) else []
        self.photo_people = dict(photo_people) if isinstance(photo_people, dict) else {}
        self.active_person_id = None
        save_face_cache(
            cache_dir,
            {"clusters": self.face_clusters, "photo_people": self.photo_people},
        )
        if hasattr(self, "character_view"):
            self.character_view.selected_pid = None
            self.character_view.set_clusters(self._get_active_clusters())
        self.btn_ai_faces.setEnabled(True)
        self.btn_ai_faces.setText("🧑‍🤝‍🧑 人物聚类")
        win = self.window()
        if hasattr(win, "indicator") and win.indicator:
            win.indicator.set_busy(False)
        self._rebuild_face_bar()
        self._rebuild_photo_list()
        self.gallery.viewport().update()

    def _rebuild_face_bar(self):
        if not hasattr(self, "btn_back_to_chars"):
            return
        if self.active_person_id:
            name_map = {c["id"]: c["name"] for c in self.face_clusters}
            pname = name_map.get(self.active_person_id, "角色")
            self.btn_back_to_chars.setText(f"← 角色墙 ({pname})")
            self.btn_back_to_chars.setVisible(True)
        else:
            self.btn_back_to_chars.setVisible(False)

    def _back_to_character_wall(self):
        self.active_person_id = None
        self._rebuild_face_bar()
        idx = self.combo_sort.findData("character")
        if idx >= 0:
            self.combo_sort.setCurrentIndex(idx)

    def _select_person_filter(self, person_id: str | None):
        self.active_person_id = person_id
        self._rebuild_face_bar()
        self._rebuild_photo_list()
        if self.combo_sort.currentData() == "map":
            self._enter_map_mode()
        else:
            self.gallery.viewport().update()

    def _rename_person_cluster(self, person_id: str, new_name: str):
        new_name = new_name.strip()
        if not new_name:
            return
        for cl in self.face_clusters:
            if cl["id"] == person_id:
                cl["name"] = new_name
                break
        save_face_cache(self.active_cache_dir, {"clusters": self.face_clusters, "photo_people": self.photo_people})
        if hasattr(self, "character_view"):
            self.character_view.set_clusters(self._get_active_clusters())
        self._rebuild_face_bar()

    def _on_ai_classify_clicked(self):
        pool = list(self._all_jpgs) + [p for p in self._all_raws if p not in self._all_jpgs]
        if not pool:
            return
        if self._classify_worker is not None and self._classify_worker.isRunning():
            return
        self.btn_ai_classify.setEnabled(False)
        self.btn_ai_classify.setText("⏳ 分类中...")
        win = self.window()
        if hasattr(win, "indicator") and win.indicator:
            win.indicator.set_busy(True)

        self._classify_worker = ClassifyWorker(pool, self.active_cache_dir)
        self._classify_worker.sig_item_done.connect(self._on_classify_item_done)
        self._classify_worker.sig_progress.connect(
            lambda done, tot: self.lbl_stats.setText(f"🤖 AI 基础分类中: {done} / {tot}...")
        )
        self._classify_worker.sig_finished.connect(self._on_classify_finished)
        self._classify_worker.start()

    def _on_classify_item_done(self, fp: str, cat: str):
        self.categories[fp] = cat

    def _on_classify_finished(self, results: dict):
        self.categories.update(results)
        self.gallery.delegate.categories = self.categories
        face_data = load_face_cache(self.active_cache_dir)
        self.face_clusters = face_data.get("clusters", [])
        self.photo_people = face_data.get("photo_people", {})
        self.active_person_id = None
        self._rebuild_face_bar()
        self.btn_ai_classify.setEnabled(True)
        self.btn_ai_classify.setText("🏷️ AI 分类")
        win = self.window()
        if hasattr(win, "indicator") and win.indicator:
            win.indicator.set_busy(False)
        self._rebuild_photo_list()
        self.gallery.viewport().update()

    def _on_burst_group_toggled(self, checked: bool):
        self._rebuild_photo_list()
        self.gallery.viewport().update()

    def _on_burst_right_clicked(self, cover_path: str, card_rect: QRect):
        group_photos = self.gallery.delegate.burst_groups.get(cover_path)
        if not group_photos or len(group_photos) < 2:
            return

        # 把卡片在画廊 viewport 里的局部坐标，精确映射到主窗体叠加坐标系
        host = self.window() if self.window() is not None else self
        top_left = self.gallery.viewport().mapTo(host, card_rect.topLeft())
        origin_rect = QRectF(top_left.x(), top_left.y(), card_rect.width(), card_rect.height())

        overlay = BurstFlyoutOverlay(
            host,
            group_photos=group_photos,
            origin_rect=origin_rect,
            thumb_cache=self.gallery.delegate.thumb_cache,
            selected_set=self.gallery.delegate.selected_set,
            is_selection_mode=self.gallery.delegate.is_selection_mode,
            cache_dir=self.active_cache_dir,
        )
        overlay.setGeometry(host.rect())
        overlay.sig_selection_changed.connect(self._on_flyout_selection_sync)
        overlay.sig_open_photo.connect(lambda p, g, ov=overlay: (ov.close(), self._open_photo_from_burst(p, g)))
        self._active_burst_overlay = overlay

    def _on_flyout_selection_sync(self):
        self._on_selection_updated()
        self.gallery.viewport().update()

    def _open_photo_from_burst(self, photo_path: str, group_photos: list[str]):
        if photo_path in group_photos:
            photo_idx = group_photos.index(photo_path)
            is_checked = photo_path in self.gallery.delegate.selected_set
            full_list = getattr(self, "_ungrouped_photos", self.photos)
            self._viewer_opened_from_thumbnail = False
            self.photo_viewer.load_context(
                photo_idx, group_photos,
                thumb_cache=self.gallery.delegate.thumb_cache,
                is_marked=is_checked,
                burst_group_photos=group_photos,
                full_photo_list=full_list
            )
            self.row1_widget.setVisible(False)
            self.row2_gallery_box.setVisible(False)
            self.row2_viewer_box.setVisible(True)
            self.page_stack.setCurrentIndex(2)
            self.photo_viewer.setFocus()
            self.sig_viewer_active.emit(True)

    def _on_sort_or_filter_changed(self):
        settings = QSettings("AnicropGeeks", "AnicropStudio")
        settings.setValue("album_format_mode", self.combo_format.currentData())
        if hasattr(self, "combo_date"):
            settings.setValue("album_date_filter", self.combo_date.currentData())
        sort_mode = self.combo_sort.currentData()
        if sort_mode not in ("map", "character", "timeline"):
            settings.setValue("album_sort_mode", sort_mode)
        settings.setValue("album_filter_mode", getattr(self, "star_filter_mode", "all"))
        self._normalize_active_person_for_mode()
        self._rebuild_photo_list()
        if sort_mode == "map":
            self._enter_map_mode()
        elif sort_mode == "character":
            self._enter_character_mode()
        elif sort_mode == "timeline":
            self._enter_timeline_mode()
        else:
            if self.page_stack.currentIndex() in (3, 4, 5):
                self.page_stack.setCurrentIndex(0)
            self.gallery.viewport().update()

    def _on_locations_updated(self, loc_map: dict):
        self.photo_locations.update(loc_map)
        if hasattr(self, "edit_search") and self.edit_search.text().strip():
            prev_pool = list(getattr(self, "_ungrouped_photos", self.photos))
            self._rebuild_photo_list()
            new_pool = list(getattr(self, "_ungrouped_photos", self.photos))
            if new_pool != prev_pool:
                if self.combo_sort.currentData() == "map":
                    self._enter_map_mode()
                else:
                    self.gallery.viewport().update()

    def _set_all_cat_checkboxes(self, checked: bool):
        for cb in self.cat_checkboxes.values():
            cb.blockSignals(True)
            cb.setChecked(checked)
            cb.blockSignals(False)
        self._on_cat_checkbox_changed()

    def _on_star_filter_selected(self, mode_val: str):
        self.star_filter_mode = mode_val
        QSettings("AnicropGeeks", "AnicropStudio").setValue("album_filter_mode", mode_val)
        self._refresh_filter_btn_text()
        self._rebuild_photo_list()
        if self.combo_sort.currentData() == "map":
            self._enter_map_mode()
        else:
            self.gallery.viewport().update()

    def _refresh_filter_btn_text(self):
        if not hasattr(self, "btn_filter_menu"):
            return
        star_txt = {"all": "全部照片", "rated": "⭐ 已打星", "unrated": "未打星"}.get(getattr(self, "star_filter_mode", "all"), "全部照片")
        checked_cnt = sum(1 for cb in self.cat_checkboxes.values() if cb.isChecked()) if hasattr(self, "cat_checkboxes") else 0
        tot_cnt = len(self.cat_checkboxes) if hasattr(self, "cat_checkboxes") else 0
        if tot_cnt > 0 and checked_cnt < tot_cnt:
            if getattr(self, "star_filter_mode", "all") == "all":
                self.btn_filter_menu.setText(f"筛选: {checked_cnt}/{tot_cnt} 类 ▾")
            else:
                self.btn_filter_menu.setText(f"{star_txt} · {checked_cnt}类 ▾")
        else:
            self.btn_filter_menu.setText(f"{star_txt} ▾")

    def _on_cat_checkbox_changed(self):
        self._refresh_filter_btn_text()
        self._rebuild_photo_list()
        if self.combo_sort.currentData() == "map":
            self._enter_map_mode()
        else:
            self.gallery.viewport().update()

    @staticmethod
    def _map_cat_bucket(cat: str) -> str:
        if not cat:
            return "other"
        if cat in ("人像", "多人") or cat.startswith("人像("):
            return "person"
        if cat == "风景":
            return "landscape"
        if cat == "飞鸟":
            return "bird"
        if cat.startswith("动物"):
            return "animal"
        if cat in ("建筑/街景", "夜景", "交通/街拍"):
            return "urban"
        if cat.startswith("美食"):
            return "food"
        if cat.startswith("物品") or cat == "摄影器材":
            return "item"
        if cat == "屏幕/截图":
            return "screen"
        return "other"

    def _on_search_changed(self):
        self._rebuild_photo_list()
        cur_sort = self.combo_sort.currentData()
        if cur_sort == "map":
            self._enter_map_mode()
        elif cur_sort == "timeline":
            self._enter_timeline_mode()
        else:
            self.gallery.viewport().update()

    def _dedup_scan_list(self, paths: list[str]) -> list[str]:
        """
        RAW+JPG 双格式互斥扫描规则：
        如果同时存在 RAW+JPG，严格只扫描轻量的 JPG，RAW 绝不入队；
        只有完全没有对应 JPG 的【单独/孤儿 RAW】，才进入扫描队列。
        """
        scan_set = set()
        for p_str in paths:
            p = Path(p_str)
            ext = p.suffix.lower()
            if ext in VALID_IMAGE_EXTS:
                scan_set.add(p_str)
            elif ext in RAW_IMAGE_EXTS:
                comp = _find_companion_jpg(p)
                if comp and comp.exists():
                    # 存在配对 JPG：只把该 JPG 放入扫描队列，当前 RAW 坚决剔除！
                    scan_set.add(str(comp))
                else:
                    # 单独的孤儿 RAW：没有配对 JPG，必须扫描 RAW 本身
                    scan_set.add(p_str)
        return list(scan_set)

    def _passes_date_filter(self, path_str: str) -> bool:
        mode = self.combo_date.currentData() if hasattr(self, "combo_date") else "all"
        if not mode or mode == "all":
            return True
        try:
            st = os.stat(path_str)
            ts = min(st.st_ctime, st.st_mtime)
        except OSError:
            return True
        now = time.time()
        if mode == "30d":
            return ts >= now - 30 * 86400
        if mode == "90d":
            return ts >= now - 90 * 86400
        if mode == "1y":
            return ts >= now - 365 * 86400
        if mode.startswith("year_"):
            try:
                return datetime.fromtimestamp(ts).year == int(mode[5:])
            except Exception:
                return True
        return True

    def _get_filtered_subdirs(self) -> list[str]:
        return [d for d in self._sub_dirs if self._passes_date_filter(d)]

    def _get_active_pool(self) -> list[str]:
        """获取当前格式 + 日期筛选器下的真实活跃照片列表（根目录选中角色时自动聚合子目录）"""
        fmt_mode = self.combo_format.currentData() if hasattr(self, 'combo_format') else "jpg"
        if fmt_mode == "raw":
            pool = list(self._all_raws)
        elif fmt_mode == "all":
            pool = list(self._all_jpgs) + [p for p in self._all_raws if p not in self._all_jpgs]
        else:
            pool = list(self._all_jpgs)

        if self._sub_dirs and getattr(self, "active_person_id", None) and getattr(self, "_root_agg_photos", None):
            extra = [p for p in self._root_agg_photos if p not in pool]
            if fmt_mode == "raw":
                extra = [p for p in extra if is_raw_file(p)]
            elif fmt_mode == "jpg":
                extra = [p for p in extra if not is_raw_file(p)]
            pool.extend(extra)

        return [p for p in pool if self._passes_date_filter(p)]

    def _collect_root_aggregated_map_data(self) -> tuple[list[str], dict, dict]:
        """根目录地图模式：按日期筛选聚合所有子文件夹的照片、GPS 缓存与缩略图缓存路径"""
        from map_view import load_gps_cache
        fmt_mode = self.combo_format.currentData() if hasattr(self, 'combo_format') else "jpg"
        allowed_exts = RAW_IMAGE_EXTS if fmt_mode == "raw" else ((VALID_IMAGE_EXTS | RAW_IMAGE_EXTS) if fmt_mode == "all" else VALID_IMAGE_EXTS)

        photos = list(getattr(self, "_ungrouped_photos", self.photos))
        merged_gps = {"files": {}, "geo": {}}
        path_cache_dirs = {}

        for sd in self._get_filtered_subdirs():
            sd_path = Path(sd)
            sd_cache = self._resolve_folder_cache_dir(sd_path)
            migrate_legacy_cache(sd_cache)
            sg = load_gps_cache(sd_cache)
            merged_gps["files"].update(sg.get("files", {}))
            merged_gps["geo"].update(sg.get("geo", {}))
            try:
                for f in sd_path.iterdir():
                    if f.is_file() and f.suffix.lower() in allowed_exts:
                        fp = str(f)
                        if self._passes_date_filter(fp):
                            photos.append(fp)
                            path_cache_dirs[fp] = sd_cache
            except Exception:
                pass

        return photos, merged_gps, path_cache_dirs

    def _collect_root_aggregated_characters(self) -> tuple[list[dict], dict[str, list[str]], list[str]]:
        """根目录角色模式：按日期筛选聚合所有子文件夹的 avatars/ai_face_cache.json"""
        merged_clusters = {}   # key -> cluster dict
        photo_people = {}
        all_agg_photos = []
        seen_photos = set()

        # 收集当前目录 + 通过日期筛选的子目录缓存
        sources = [("当前目录", self.active_cache_dir)]
        for sd in self._get_filtered_subdirs():
            sd_path = Path(sd)
            sd_cache = self._resolve_folder_cache_dir(sd_path)
            migrate_legacy_cache(sd_cache)
            sources.append((sd_path.name, sd_cache))

        for idx, (folder_label, cdir) in enumerate(sources):
            if not cdir:
                continue
            fc = load_face_cache(cdir)
            clusters = fc.get("clusters", [])
            pmap = fc.get("photo_people", {})
            if not clusters and not pmap:
                continue

            local_to_global = {}
            for cl in clusters:
                pid = cl.get("id", "")
                pname = cl.get("name", "人物")
                if pid == "person_others":
                    g_pid = "person_others"
                    g_name = "其他"
                elif re.match(r"^人物 \d+$", pname):
                    g_pid = f"sub_{idx}_{pid}"
                    g_name = f"{pname} · {folder_label}" if idx > 0 else pname
                else:
                    # 同名自定义角色（如不同漫展都叫“流萤”）自动合并到同一头像下
                    g_pid = f"named_{pname}"
                    g_name = pname

                local_to_global[pid] = g_pid
                if g_pid not in merged_clusters:
                    merged_clusters[g_pid] = {
                        "id": g_pid,
                        "name": g_name,
                        "avatar_path": cl.get("avatar_path", ""),
                        "count": 0,
                    }
                elif not merged_clusters[g_pid]["avatar_path"] and cl.get("avatar_path"):
                    merged_clusters[g_pid]["avatar_path"] = cl["avatar_path"]

            for fp, pids in pmap.items():
                if not os.path.exists(fp):
                    continue
                if fp not in seen_photos:
                    seen_photos.add(fp)
                    all_agg_photos.append(fp)
                mapped = []
                for p in pids:
                    gp = local_to_global.get(p, "person_others")
                    if gp not in mapped:
                        mapped.append(gp)
                photo_people[fp] = mapped
                for gp in mapped:
                    if gp in merged_clusters:
                        merged_clusters[gp]["count"] += 1

        out_clusters = [c for c in merged_clusters.values() if c["id"] == "person_others" or c["count"] > 0]
        out_clusters.sort(key=lambda c: (1 if c["id"] == "person_others" else 0, -c["count"]))
        return out_clusters, photo_people, all_agg_photos

    def _get_character_mode_state(self) -> tuple[list[dict], set[str]]:
        """按当前格式统计角色；混合模式下同一组 JPG/RAW 只算一张。"""
        active_pool = self._get_active_pool()
        other_pids = {"person_others"}
        if not self.face_clusters:
            return [], other_pids

        fmt_mode = self.combo_format.currentData() if hasattr(self, "combo_format") else "jpg"
        count_unique_groups = fmt_mode == "all"
        counts = {}
        grouped_paths = {}
        for fp in active_pool:
            pids = self.photo_people.get(fp) or ["person_others"]
            for pid in pids:
                if count_unique_groups:
                    grouped_paths.setdefault(pid, set()).add(get_photo_group_key(fp))
                else:
                    counts[pid] = counts.get(pid, 0) + 1
        if count_unique_groups:
            counts = {pid: len(keys) for pid, keys in grouped_paths.items()}

        for cluster in self.face_clusters:
            pid = cluster.get("id", "")
            if pid != "person_others" and counts.get(pid, 0) < MIN_CHARACTER_PHOTO_COUNT:
                other_pids.add(pid)

        visible = []
        other_name = "其他"
        other_avatar = ""
        for cluster in self.face_clusters:
            pid = cluster.get("id", "")
            if pid == "person_others":
                other_name = cluster.get("name", "其他")
                other_avatar = cluster.get("avatar_path", "")
                continue
            if pid in other_pids:
                continue
            item = dict(cluster)
            item["count"] = counts.get(pid, 0)
            visible.append(item)

        other_pool = []
        for fp in active_pool:
            pids = self.photo_people.get(fp) or ["person_others"]
            if any(pid in other_pids for pid in pids):
                other_pool.append(fp)
        if count_unique_groups:
            other_count = len({get_photo_group_key(fp) for fp in other_pool})
        else:
            other_count = len(other_pool)
        visible.append({
            "id": "person_others",
            "name": other_name,
            "avatar_path": other_avatar,
            "count": other_count,
        })
        return visible, other_pids

    def _get_active_clusters(self) -> list[dict]:
        return self._get_character_mode_state()[0]

    def _normalize_active_person_for_mode(self):
        """当前角色在新格式下不足阈值时，自动切换到“其他”照片列表。"""
        if not self.active_person_id or self.active_person_id == "person_others":
            return
        _, other_pids = self._get_character_mode_state()
        if self.active_person_id in other_pids:
            self.active_person_id = "person_others"
            self._rebuild_face_bar()

    def _enter_character_mode(self):
        self.row1_widget.setVisible(True)
        self.row2_gallery_box.setVisible(True)
        self.row2_viewer_box.setVisible(False)
        if self._sub_dirs:
            clusters, pmap, agg_photos = self._collect_root_aggregated_characters()
            self.face_clusters = clusters
            self.photo_people = pmap
            self._root_agg_photos = agg_photos
            self.character_view.set_clusters(clusters)
            self.page_stack.setCurrentIndex(4)
        else:
            self.character_view.set_clusters(self._get_active_clusters())
            self.page_stack.setCurrentIndex(4)
            if not self.face_clusters:
                self._on_ai_faces_clicked()

    def _on_character_wall_selected(self, person_id: str):
        self.active_person_id = person_id
        self.combo_sort.blockSignals(True)
        saved_sort = QSettings("AnicropGeeks", "AnicropStudio").value("album_sort_mode", "mtime_desc")
        idx = self.combo_sort.findData(saved_sort)
        self.combo_sort.setCurrentIndex(max(0, idx))
        self.combo_sort.blockSignals(False)
        self.page_stack.setCurrentIndex(0)
        self._rebuild_face_bar()
        self._rebuild_photo_list()
        # 根目录选出跨文件夹角色照片后，后台补齐未加载的缩略图
        if self._sub_dirs and self.photos:
            pool = QThreadPool.globalInstance()
            for fp in self.photos:
                if fp not in self.gallery.delegate.thumb_cache:
                    cdir = self._resolve_folder_cache_dir(Path(fp).parent)
                    t = ThumbnailTask(fp, cdir, provisional_ok=True, skip_meta=True)
                    t.setAutoDelete(False)
                    self._live_thumb_tasks.add(t)
                    t.signals.loaded.connect(self._on_single_thumb_cached)
                    t.signals.task_done.connect(lambda p, task=t: QTimer.singleShot(200, lambda: self._live_thumb_tasks.discard(task)))
                    pool.start(t)
        self.gallery.doItemsLayout()
        self.gallery.viewport().update()

    def _on_drag_merge_characters(self, src_pid: str, dst_pid: str):
        """拖拽头像松手：源角色并入目标角色，保留目标名称"""
        if not src_pid or not dst_pid or src_pid == dst_pid:
            return
        if src_pid == "person_others" or dst_pid == "person_others":
            return
        name_map = {c["id"]: c["name"] for c in self.face_clusters}
        target_name = name_map.get(dst_pid, "人物")
        self.face_clusters, self.photo_people = merge_characters(
            self.active_cache_dir,
            self.face_clusters,
            self.photo_people,
            [dst_pid, src_pid],
            target_name,
        )
        self.character_view.set_clusters(self._get_active_clusters())
        self._rebuild_face_bar()
        self._rebuild_photo_list()

    def _on_drag_delete_character(self, src_pid: str):
        """拖拽头像至「其他」松手：删除该角色并归入其他"""
        if not src_pid or src_pid == "person_others":
            return
        self.face_clusters, self.photo_people = delete_characters(
            self.active_cache_dir, self.face_clusters, self.photo_people, [src_pid]
        )
        self.character_view.set_clusters(self._get_active_clusters())
        self._rebuild_face_bar()
        self._rebuild_photo_list()

    def _on_delete_chars_clicked(self):
        if not self.face_clusters:
            return
        dlg = CharacterMultiPickerDialog(
            self.face_clusters,
            title="🗑️ 删除人物",
            tip="点击要删除的人物头像（删除后名下照片将自动归入「其他」）：",
            min_select=1,
            confirm_text="确认删除",
            parent=self,
        )
        if dlg.exec() == QDialog.Accepted and dlg.selected_pids:
            self.face_clusters, self.photo_people = delete_characters(
                self.active_cache_dir, self.face_clusters, self.photo_people, dlg.selected_pids
            )
            if self.active_person_id in dlg.selected_pids:
                self.active_person_id = None
            self._rebuild_face_bar()
            self.character_view.set_clusters(self._get_active_clusters())
            self._rebuild_photo_list()

    def _on_merge_chars_clicked(self):
        if len(self.face_clusters) < 2:
            return
        dlg = CharacterMultiPickerDialog(
            self.face_clusters,
            title="🔗 合并人物",
            tip="点击选择 2 个及以上要合并成同一人的头像：",
            min_select=2,
            confirm_text="下一步：确认合并",
            parent=self,
        )
        if dlg.exec() == QDialog.Accepted and len(dlg.selected_pids) >= 2:
            from PySide6.QtWidgets import QInputDialog
            name_map = {c["id"]: c["name"] for c in self.face_clusters}
            default_name = name_map.get(dlg.selected_pids[0], "人物")
            new_name, ok = QInputDialog.getText(self, "合并后角色名称", "输入合并后的角色 / Coser 名称:", text=default_name)
            if ok and new_name.strip():
                self.face_clusters, self.photo_people = merge_characters(
                    self.active_cache_dir, self.face_clusters, self.photo_people, dlg.selected_pids, new_name.strip()
                )
                self._rebuild_face_bar()
                self.character_view.set_clusters(self._get_active_clusters())
                self._rebuild_photo_list()

    def _on_reassign_char_clicked(self):
        all_pool = list(self._all_jpgs) + [p for p in self._all_raws if p not in self._all_jpgs]
        selected_list = [p for p in all_pool if p in self.gallery.delegate.selected_set]
        if not selected_list:
            return
        dlg = CharacterPickerDialog(self.face_clusters, len(selected_list), self)
        if dlg.exec() == QDialog.Accepted and dlg.selected_pid:
            self.face_clusters, self.photo_people = reassign_photos_to_character(
                self.active_cache_dir,
                self.face_clusters,
                self.photo_people,
                selected_list,
                dlg.selected_pid,
                dlg.new_char_name,
            )
            self._rebuild_face_bar()
            if hasattr(self, "character_view"):
                self.character_view.set_clusters(self._get_active_clusters())
            self._rebuild_photo_list()
            self.gallery.viewport().update()

    def _collect_timeline_folder_photos(self, folder_path_str: str) -> list[str]:
        """时间轴钻入子文件夹时同步顶部格式与日期筛选；若筛选后为空则自动兜底展示全量照片"""
        fmt_mode = self.combo_format.currentData() if hasattr(self, "combo_format") else "jpg"
        allowed = RAW_IMAGE_EXTS if fmt_mode == "raw" else ((VALID_IMAGE_EXTS | RAW_IMAGE_EXTS) if fmt_mode == "all" else VALID_IMAGE_EXTS)
        out = []
        fallback_fmt = []
        fallback_all = []
        all_exts = VALID_IMAGE_EXTS | RAW_IMAGE_EXTS
        try:
            for entry in Path(folder_path_str).iterdir():
                if not entry.is_file():
                    continue
                ext = entry.suffix.lower()
                if ext not in all_exts:
                    continue
                fp = str(entry)
                fallback_all.append(fp)
                if ext in allowed:
                    fallback_fmt.append(fp)
                    if self._passes_date_filter(fp):
                        out.append(fp)
        except Exception:
            pass
        return out or fallback_fmt or fallback_all

    def _on_timeline_folder_changed(self, folder_path: str):
        self.edit_address.setText(folder_path or self.current_dir)

    def _enter_timeline_mode(self):
        self.row1_widget.setVisible(True)
        self.row2_gallery_box.setVisible(True)
        self.row2_viewer_box.setVisible(False)
        self.page_stack.setCurrentIndex(5)
        if self._sub_dirs:
            self.timeline_view.load_folders(
                self._get_filtered_subdirs(),
                self.gallery.delegate.thumb_cache,
                lambda p: self._resolve_folder_cache_dir(p),
                photo_filter_fn=self._collect_timeline_folder_photos,
            )
        else:
            photo_pool = getattr(self, "_ungrouped_photos", self.photos)
            self.timeline_view.load_photos(
                photo_pool, self.active_cache_dir, self.gallery.delegate.thumb_cache, from_folder_axis=False
            )
        self.timeline_view.setFocus()

    def _on_timeline_open_photo(self, photo_path: str, photo_list: list):
        if photo_path not in photo_list:
            return
        idx = photo_list.index(photo_path)
        is_checked = photo_path in self.gallery.delegate.selected_set
        self._viewer_opened_from_thumbnail = False
        self.photo_viewer.load_context(
            idx, photo_list,
            thumb_cache=self.gallery.delegate.thumb_cache,
            is_marked=is_checked,
            full_photo_list=photo_list,
        )
        self.row1_widget.setVisible(False)
        self.row2_gallery_box.setVisible(False)
        self.row2_viewer_box.setVisible(True)
        self.page_stack.setCurrentIndex(2)
        self.photo_viewer.setFocus()
        self.sig_viewer_active.emit(True)

    def _enter_map_mode(self):
        self.row1_widget.setVisible(True)
        self.row2_gallery_box.setVisible(True)
        self.row2_viewer_box.setVisible(False)
        self.page_stack.setCurrentIndex(3)
        if self._sub_dirs:
            photo_pool, merged_gps, path_cdirs = self._collect_root_aggregated_map_data()
            self.map_view.load_photos(
                photo_pool, self.gallery.delegate.thumb_cache, self.active_cache_dir,
                extra_gps_cache=merged_gps, path_cache_dirs=path_cdirs
            )
        else:
            photo_pool = getattr(self, "_ungrouped_photos", self.photos)
            self.map_view.load_photos(photo_pool, self.gallery.delegate.thumb_cache, self.active_cache_dir)

    def _on_map_open_photo(self, photo_path: str):
        # 优先以地图当前加载的列表（含跨子目录全聚合照片）为上下文，杜绝根目录拦截
        full_list = (
            self.map_view._photo_list
            if (hasattr(self, "map_view") and photo_path in getattr(self.map_view, "_photo_list", []))
            else getattr(self, "_ungrouped_photos", self.photos)
        )
        if photo_path in full_list:
            photo_idx = full_list.index(photo_path)
            is_checked = photo_path in self.gallery.delegate.selected_set
            active_cache = getattr(self.map_view, "_thumb_cache", self.gallery.delegate.thumb_cache)
            self._viewer_opened_from_thumbnail = False
            self.photo_viewer.load_context(
                photo_idx, full_list,
                thumb_cache=active_cache,
                is_marked=is_checked,
                full_photo_list=full_list
            )
            self.row1_widget.setVisible(False)
            self.row2_gallery_box.setVisible(False)
            self.row2_viewer_box.setVisible(True)
            self.page_stack.setCurrentIndex(2)
            self.photo_viewer.setFocus()
            self.sig_viewer_active.emit(True)

    def _ensure_visible_thumbs(self, photo_paths: list[str]):
        """切换仅 JPG / 仅 RAW / 日期筛选时，自动为尚未加载缩略图的照片派发后台任务"""
        if not self.active_cache_dir or not photo_paths:
            return
        cur_gen = self._load_gen_id
        tcache = self.gallery.delegate.thumb_cache

        needed_scan = []
        for fp in photo_paths:
            if fp in tcache:
                continue
            p = Path(fp)
            if is_raw_file(fp):
                comp = _find_companion_jpg(p)
                if comp and comp.exists():
                    if str(comp) in tcache:
                        tcache[fp] = tcache[str(comp)]
                        continue
                    # 对应 JPG 还没扫过：优先把 JPG 送去扫，绝不扫大体积 RAW！
                    comp_str = str(comp)
                    if comp_str not in self._queued_thumb_paths and comp_str not in needed_scan:
                        needed_scan.append(comp_str)
                    continue
            if fp not in self._queued_thumb_paths and fp not in needed_scan:
                needed_scan.append(fp)

        for fp in needed_scan:
            if fp in self._queued_thumb_paths or not os.path.exists(fp):
                continue
            self._queued_thumb_paths.add(fp)
            task = ThumbnailTask(fp, self.active_cache_dir, provisional_ok=False, skip_meta=(fp in self.ratings))
            task.setAutoDelete(False)
            task.signals.gen_id = cur_gen
            task.signals._owner_task = task
            self._live_thumb_tasks.add(task)
            task.signals.loaded.connect(self._on_single_thumb_cached)
            task.signals.meta_loaded.connect(self._on_rating_loaded)
            task.signals.task_done.connect(self._release_live_task)
            self._thumb_pool.start(task)

    def _rebuild_photo_list(self):
        """统一重建: 格式分流 -> 过滤 (打星/关键词搜索) -> 排序 (统一创建日期) -> 刷新模型与统计"""
        fmt_mode = self.combo_format.currentData() if hasattr(self, 'combo_format') else "jpg"
        sort_mode = self.combo_sort.currentData() if hasattr(self, 'combo_sort') else "mtime_desc"
        filter_mode = getattr(self, "star_filter_mode", "all")

        if fmt_mode == "raw":
            base_pool = list(self._all_raws)
        elif fmt_mode == "all":
            base_pool = list(self._all_jpgs) + [p for p in self._all_raws if p not in self._all_jpgs]
        else:
            base_pool = list(self._all_jpgs)

        photos = [p for p in base_pool if self._passes_date_filter(p)]
        if filter_mode == "rated":
            photos = [p for p in photos if self.ratings.get(p, 0) > 0]
        elif filter_mode == "unrated":
            photos = [p for p in photos if self.ratings.get(p, 0) <= 0]
        if getattr(self, "active_person_id", None):
            _, other_pids = self._get_character_mode_state()
            if self.active_person_id in other_pids:
                photos = [
                    p for p in photos
                    if any(
                        pid in other_pids
                        for pid in (self.photo_people.get(p) or ["person_others"])
                    )
                ]
            else:
                photos = [
                    p for p in photos
                    if self.active_person_id in (self.photo_people.get(p) or [])
                ]
        if hasattr(self, "cat_checkboxes") and self.cat_checkboxes:
            checked_keys = {k for k, cb in self.cat_checkboxes.items() if cb.isChecked()}
            if len(checked_keys) < len(self.cat_checkboxes):
                photos = [p for p in photos if self._map_cat_bucket(self.categories.get(p, "")) in checked_keys]
        elif filter_mode == "cat_food":
            photos = [p for p in photos if self.categories.get(p, "").startswith("美食")]
            '''
            elif filter_mode == "cat_item":
                photos = [p for p in photos if self.categories.get(p, "").startswith("物品")]
            '''
        elif filter_mode == "cat_item": 
            photos = [p for p in photos if self.categories.get(p, "").startswith("物品") or self.categories.get(p, "") == "摄影器材"]
        elif filter_mode == "cat_still":
            photos = [p for p in photos if self.categories.get(p, "") in ("静物/其他", "未知")]

        sub_dirs = self._get_filtered_subdirs()
        if self._sub_dirs and getattr(self, "active_person_id", None):
            sub_dirs = []
        kw = self.edit_search.text().strip().lower() if hasattr(self, 'edit_search') else ""
        if kw:
            sub_dirs = [d for d in sub_dirs if kw in Path(d).name.lower()]
            loc_map = getattr(self, "photo_locations", {})
            cat_map = getattr(self, "categories", {})
            id_to_name = {c["id"]: c["name"].lower() for c in getattr(self, "face_clusters", [])}
            people_map = getattr(self, "photo_people", {})
            photos = [
                p for p in photos
                if (kw in Path(p).name.lower())
                or (kw in loc_map.get(p, "").lower())
                or (kw in cat_map.get(p, "").lower())
                or any(kw in id_to_name.get(pid, "") for pid in people_map.get(p, []))
            ]

        def _ctime(p):
            try:
                return os.path.getctime(p)
            except OSError:
                return 0.0

        def _fsize(p):
            try:
                return os.path.getsize(p)
            except OSError:
                return 0

        def _nat_key(p):
            return [int(t) if t.isdigit() else t.lower() for t in re.split(r'(\d+)', Path(p).name)]

        if sort_mode == "mtime_desc":
            sub_dirs.sort(key=_ctime, reverse=True)
            photos.sort(key=_ctime, reverse=True)
        elif sort_mode == "mtime_asc":
            sub_dirs.sort(key=_ctime)
            photos.sort(key=_ctime)
        elif sort_mode == "size_desc":
            sub_dirs.sort(key=_ctime, reverse=True)
            photos.sort(key=_fsize, reverse=True)
        elif sort_mode == "rating":
            sub_dirs.sort(key=_nat_key)
            photos.sort(key=lambda p: (-self.ratings.get(p, 0), _nat_key(p)))
        else:
            sub_dirs.sort(key=_nat_key)
            photos.sort(key=_nat_key)

        self._ungrouped_photos = list(photos)
        
        if hasattr(self, "btn_burst_group") and self.btn_burst_group.isChecked():
            if need_burst_async(photos):
                self.gallery.delegate.burst_groups = {}
                self.photos = photos
                all_items = [(d, True) for d in sub_dirs] + [(f, False) for f in photos]
                self.model.set_items(all_items)
                total_jpg = len(self._all_jpgs)
                total_raw = len(self._all_raws)
                rated_cnt = sum(1 for p in base_pool if self.ratings.get(p, 0) > 0)
                self.lbl_stats.setText(
                    f"📁 {len(self._sub_dirs)} 文件夹 | 📷 {total_jpg} JPG | 🎞️ {total_raw} RAW | 展现 {len(photos)} 张 | ⭐ {rated_cnt} 打星"
                )
                self._start_burst_group_async(photos, sub_dirs)
                return
            display_photos, burst_map = group_burst_photos(photos, self.gallery.delegate.thumb_cache, None, "reject")
            self.gallery.delegate.burst_groups = burst_map
        else:
            display_photos = photos
            self.gallery.delegate.burst_groups = {}

        self.photos = display_photos
        all_items = [(d, True) for d in sub_dirs] + [(f, False) for f in display_photos]
        self.model.set_items(all_items)

        total_jpg = len(self._all_jpgs)
        total_raw = len(self._all_raws)
        rated_cnt = sum(1 for p in base_pool if self.ratings.get(p, 0) > 0)
        self.lbl_stats.setText(
            f"📁 {len(self._sub_dirs)} 文件夹 | 📷 {total_jpg} JPG | 🎞️ {total_raw} RAW | 展现 {len(photos)} 张 | ⭐ {rated_cnt} 打星"
        )

        if not getattr(self, "_is_loading_folder", False):
            self._ensure_visible_thumbs(photos)

    def _start_burst_group_async(self, photos: list, sub_dirs: list):
        old_w = getattr(self, "_burst_worker", None)
        if old_w is not None and old_w.isRunning():
            old_w.cancel()
            old_w.wait(200)

        # 主线程把 QPixmap 转 QImage，保证子线程 100% 安全
        qimg_cache = {}
        tcache = self.gallery.delegate.thumb_cache
        for p in photos:
            pix = tcache.get(p)
            if pix is not None and not pix.isNull():
                qimg_cache[p] = pix.toImage()

        dlg = QDialog(self)
        dlg.setWindowTitle("📦 正在执行连拍智能分组...")
        dlg.setFixedSize(440, 130)
        dlg.setStyleSheet("""
            QDialog { background-color: #141418; color: #e4e4e7; }
            QLabel { color: #e4e4e7; font-size: 12px; }
            QProgressBar {
                background-color: #1f1f24; border: 1px solid #3f3f46; border-radius: 5px;
                text-align: center; color: #f4f4f5; font-weight: bold; height: 18px;
            }
            QProgressBar::chunk { background-color: #0284c7; border-radius: 4px; }
            QPushButton { background-color: #7f1d1d; color: #fff; border: none; border-radius: 4px; padding: 4px 12px; font-weight: bold; }
        """)
        pv = QVBoxLayout(dlg)
        lbl_st = QLabel("正在分析快门时间轴与画面连续性...")
        pv.addWidget(lbl_st)
        pbar = QProgressBar()
        pbar.setValue(0)
        pv.addWidget(pbar)
        h_btn = QHBoxLayout()
        h_btn.addStretch()
        btn_cancel = QPushButton("取消")
        h_btn.addWidget(btn_cancel)
        pv.addLayout(h_btn)

        win = self.window()
        if hasattr(win, "indicator") and win.indicator:
            win.indicator.set_busy(True)
            win.indicator.set_progress(0.0)

        worker = BurstGroupWorker(photos, qimg_cache, hidden_set=None, cull_mode="reject")
        self._burst_worker = worker
        btn_cancel.clicked.connect(lambda: (worker.cancel(), dlg.close()))

        def _on_prog(cur: int, tot: int, msg: str):
            pct = int((cur / tot) * 100) if tot > 0 else 100
            pbar.setValue(pct)
            lbl_st.setText(msg)
            if hasattr(win, "indicator") and win.indicator:
                win.indicator.set_progress(cur / float(max(1, tot)))

        def _on_done(display_covers: list, burst_map: dict, canceled: bool):
            dlg.close()
            if hasattr(win, "indicator") and win.indicator:
                win.indicator.set_busy(False)
                win.indicator.set_progress(0.0)
            if canceled:
                self.btn_burst_group.blockSignals(True)
                self.btn_burst_group.setChecked(False)
                self.btn_burst_group.blockSignals(False)
                return
            if self.btn_burst_group.isChecked():
                self.gallery.delegate.burst_groups = burst_map
                self.photos = display_covers
                all_items = [(d, True) for d in sub_dirs] + [(f, False) for f in display_covers]
                self.model.set_items(all_items)
                self.gallery.viewport().update()

        worker.sig_progress.connect(_on_prog)
        worker.sig_finished.connect(_on_done)
        dlg.show()
        worker.start()

    def _on_rating_loaded(self, file_path: str, rating: int):
        self.ratings[file_path] = rating
        p = Path(file_path)
        if is_raw_file(file_path):
            comp = _find_companion_jpg(p)
            if comp is not None:
                self.ratings[str(comp)] = rating
        elif self._all_raws:
            for r_cand in _find_companion_raws(p):
                self.ratings[str(r_cand)] = rating
        # 打星数据随缩略图管线流式到达，排序/统计在全量预热结束统一刷新，避免卡片抖动

    def _browse_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "选择要检视的照片目录", self.current_dir or "")
        if folder:
            self.load_folder(folder, record_history=True)

    def _ensure_photo_zoom_transition(self):
        host = self.window()
        ov = getattr(self, "_photo_zoom_transition", None)
        if ov is None or ov.parentWidget() is not host:
            ov = PhotoZoomTransition(host)
            self._photo_zoom_transition = ov
        return ov

    def _is_photo_zoom_transition_running(self) -> bool:
        ov = getattr(self, "_photo_zoom_transition", None)
        return bool(ov is not None and ov.is_running())

    def _flush_album_layout_for_viewer(self, host):
        # 自顶向下把整条布局链一次压死（必须含 main_stack），杜绝动画中途/结束后异步补算跳变
        chain = [
            self.header_widget,
            self.header_widget.parentWidget(),
            host.centralWidget() if hasattr(host, "centralWidget") else None,
            getattr(host, "body_widget", None),
            getattr(host, "main_stack", None),
            self,
            self.page_stack,
        ]
        for w in chain:
            if w is not None and w.layout() is not None:
                w.layout().activate()

    def _finish_album_open_zoom(self):
        viewer = self.photo_viewer
        if viewer.is_async_photo_pending():
            preview_pm = viewer.consume_async_photo_load()
            if preview_pm is None:
                # 动画已到位，但后台原图还没回来：保留最终帧等结果，不能撤幕。
                return False
            overlay = getattr(self, "_photo_zoom_transition", None)
            if overlay is not None and not preview_pm.isNull():
                overlay.replace_photo(preview_pm)
        viewer._zoom_transition_cover = False
        # 此时遮罩仍在最上层且已临时关闭不透明标志：同步把最终检视器
        # 画进它下面的 backing store，撤幕时才能直接看到完整大图。
        viewer.repaint()
        viewer.setFocus(Qt.OtherFocusReason)
        return True

    def _on_album_async_photo_ready(self, path: str):
        viewer = self.photo_viewer
        if not viewer.has_ready_async_photo_load() or path != viewer.get_active_path():
            return
        overlay = getattr(self, "_photo_zoom_transition", None)
        if overlay is not None and overlay.is_running() and not overlay.is_animating():
            # 动画已经停在大图落点等原图：现在把后台结果落地、替换为清晰帧并撤幕。
            overlay.finish_transition_now()

    def _finish_album_close_zoom(self):
        self.gallery.setFocus(Qt.OtherFocusReason)
        # 与放大端同理：先让恢复后的网格真正画好，再允许遮罩隐藏。
        self.gallery.viewport().repaint()

    def _on_gallery_double_clicked(self, index: QModelIndex):
        if not index.isValid() or self._is_photo_zoom_transition_running():
            return
        row = index.row()
        target_path, is_dir = self.model.get_item(row)

        if is_dir:
            self.load_folder(target_path, record_history=True)
            return

        vr = self.gallery.visualRect(index)
        vp = self.gallery.viewport()
        vp_h = max(1, vp.height())
        y_vp = vr.center().y() if vr.isValid() else (vp_h / 2.0)
        self._viewer_entry_snapshot = {
            "cover_path": target_path,
            "scroll_val": self.gallery.verticalScrollBar().value(),
            "y_vp": y_vp,
            "y_ratio": max(0.0, min(1.0, y_vp / float(vp_h))),
            "vp_size": vp.size(),
        }

        full_list = getattr(self, "_ungrouped_photos", self.photos)
        burst_group = self.gallery.delegate.burst_groups.get(target_path)
        host = self.window() or self
        overlay = self._ensure_photo_zoom_transition()

        # 第一步必须在任何解码/换页/布局之前同步升幕。幕布首帧直接使用
        # 网格当前真正绘制的缩略图，而不是拿稍后才解码出的全图顶替。
        thumb_pix = self.gallery.delegate.thumb_cache.get(target_path)
        if not isinstance(thumb_pix, QPixmap) or thumb_pix.isNull():
            thumb_pix = QPixmap()
        has_thumb = not thumb_pix.isNull()
        src_rect, src_angle = _gallery_thumb_rect_in_host(
            self.gallery, index, target_path,
            thumb_pix.size() if has_thumb else QSize(), host
        )
        self._viewer_opened_from_thumbnail = True
        overlay.cover_transition(
            opening=True,
            photo=thumb_pix,
            start_rect=src_rect,
            start_angle=src_angle,
            duration=280,
            on_finished=self._finish_album_open_zoom,
        )

        viewer = self.photo_viewer
        if burst_group and len(burst_group) > 1:
            first_photo = burst_group[0]
            load_index, load_list = 0, burst_group
            load_kwargs = {
                "thumb_cache": self.gallery.delegate.thumb_cache,
                "is_marked": first_photo in self.gallery.delegate.selected_set,
                "burst_group_photos": burst_group,
                "full_photo_list": full_list,
            }
        else:
            load_index = full_list.index(target_path) if target_path in full_list else 0
            load_list = full_list
            load_kwargs = {
                "thumb_cache": self.gallery.delegate.thumb_cache,
                "is_marked": target_path in self.gallery.delegate.selected_set,
                "full_photo_list": full_list,
            }

        # 普通适配窗口打开：不等待原图，先用缩略图把放大动画完整播起来。
        # 眼部特写/锁视口等需要精确目标缩放状态的模式仍走同步兜底，避免落点漂移。
        can_async = (
            has_thumb
            and not viewer.is_eye_zoom_mode
            and not viewer.lock_viewport_on_switch
        )
        try:
            # 幕布已经上屏；异步路径这里只切上下文/空出图片槽位，不碰磁盘解码。
            viewer.load_context(load_index, load_list, defer_photo=can_async, **load_kwargs)
        except Exception:
            # 尚未切离画廊页，只需撤掉遮罩并恢复“从缩略图进入”标记。
            self._viewer_opened_from_thumbnail = False
            overlay.cancel_transition()
            raise

        if can_async:
            viewer._zoom_transition_cover = True
            self.row1_widget.setVisible(False)
            self.row2_gallery_box.setVisible(False)
            self.row2_viewer_box.setVisible(True)
            self.page_stack.setCurrentIndex(2)
            self.sig_viewer_active.emit(True)
            self._flush_album_layout_for_viewer(host)

            # 目标矩形用缩略图宽高比预测；真实大图进视口时检视器是 zoom=1/pan=0。
            tgt_rect = _viewer_fit_rect_for_size_in_host(viewer, thumb_pix.size(), host)
            if tgt_rect.isEmpty():
                viewer._load_current_photo()
                overlay.finish_transition_now()
                return
            preview_edge = overlay._display_pixels_for_rect(tgt_rect)
            if not viewer.start_async_photo_load(preview_edge):
                viewer._load_current_photo()
                overlay.finish_transition_now()
                return
            # 后台立刻开始解码 + 人脸定位；前台同一时刻已经在播放缩放动画。
            overlay.animate_to(photo=thumb_pix, end_rect=tgt_rect, end_angle=0.0)
            return

        photo = viewer._get_display_pixmap()
        if photo.isNull():
            photo = viewer.current_pixmap

        if not has_thumb:
            # 占位卡片没有真实比例可复用，退化为按全图比例计算起点。
            src_rect, src_angle = _gallery_thumb_rect_in_host(
                self.gallery, index, target_path, photo.size(), host
            )

        # 在已上屏的遮罩下切到底层大图布局，检视器暂时画深色底。
        viewer._zoom_transition_cover = True
        self.row1_widget.setVisible(False)
        self.row2_gallery_box.setVisible(False)
        self.row2_viewer_box.setVisible(True)
        self.page_stack.setCurrentIndex(2)
        self.sig_viewer_active.emit(True)
        self._flush_album_layout_for_viewer(host)

        # 拿到最终停靠位置
        tgt_rect = _viewer_display_rect_in_host(viewer, host)

        if photo.isNull() or src_rect.isEmpty() or tgt_rect.isEmpty():
            # 走完整收尾：解除 cover，等最终页面完成重绘后再撤幕。
            overlay.finish_transition_now()
            return

        # 底层布局已压实，再在幕布上切换到全图并放缩到最终停靠位置。
        overlay.animate_to(
            photo=photo,
            end_rect=tgt_rect,
            end_angle=0.0,
        )

    def _select_gallery_row(self, row: int, scroll_hint=QAbstractItemView.PositionAtCenter):
        if row < 0 or row >= self.model.rowCount():
            return
        model_index = self.model.index(row, 0)
        sm = self.gallery.selectionModel()
        if sm is not None:
            sm.setCurrentIndex(
                model_index,
                QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Current,
            )
        else:
            self.gallery.setCurrentIndex(model_index)
        self.gallery.doItemsLayout()
        self.gallery.scrollTo(model_index, scroll_hint)
        self.gallery.setFocus()
        self.gallery.viewport().update()

    def _select_first_item(self):
        row_count = self.model.rowCount()
        if row_count <= 0:
            return
        target_row = 0
        # 混合目录优先选中第一个图片文件，让高亮卡片和左侧 EXIF 面板严格对齐
        for r in range(row_count):
            _p, is_dir = self.model.get_item(r)
            if not is_dir:
                target_row = r
                break
        self._select_gallery_row(target_row, QAbstractItemView.PositionAtTop)
        QTimer.singleShot(0, lambda r=target_row: (
            self.page_stack.currentIndex() == 0
            and self.gallery.scrollTo(self.model.index(r, 0), QAbstractItemView.PositionAtTop)
        ) if r < self.model.rowCount() else None)

    def _apply_return_scroll_position(self, model_index: QModelIndex, target_p: str, snap: dict | None):
        bar = self.gallery.verticalScrollBar()
        vp = self.gallery.viewport()
        self.gallery.executeDelayedItemsLayout()

        if snap is None:
            self.gallery.scrollTo(model_index, QAbstractItemView.PositionAtCenter)
            return

        if target_p == snap.get("cover_path"):
            if vp.size() == snap.get("vp_size"):
                target_val = max(bar.minimum(), min(bar.maximum(), int(snap["scroll_val"])))
                bar.setValue(target_val)
            else:
                desired_y = snap["y_ratio"] * max(1, vp.height())
                r_now = self.gallery.visualRect(model_index)
                if r_now.isValid():
                    delta_y = r_now.center().y() - desired_y
                    target_val = max(bar.minimum(), min(bar.maximum(), int(round(bar.value() + delta_y))))
                    bar.setValue(target_val)
                else:
                    self.gallery.scrollTo(model_index, QAbstractItemView.PositionAtCenter)
        else:
            saved_val = max(bar.minimum(), min(bar.maximum(), int(snap["scroll_val"])))
            bar.setValue(saved_val)
            r_now = self.gallery.visualRect(model_index)
            if not (r_now.isValid() and vp.rect().contains(r_now)):
                self.gallery.scrollTo(model_index, QAbstractItemView.PositionAtCenter)

    def _select_and_center_photo(self, target_p: str):
        snap = getattr(self, "_viewer_entry_snapshot", None)
        self._viewer_entry_snapshot = None
        if not target_p:
            return QModelIndex()
        for cov, grp in self.gallery.delegate.burst_groups.items():
            if target_p in grp:
                target_p = cov
                break
        target_row = -1
        for r in range(self.model.rowCount()):
            p, is_dir = self.model.get_item(r)
            if p == target_p and not is_dir:
                target_row = r
                break
        if target_row < 0:
            return QModelIndex()

        model_index = self.model.index(target_row, 0)
        sm = self.gallery.selectionModel()
        if sm is not None:
            sm.setCurrentIndex(
                model_index,
                QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Current,
            )
        else:
            self.gallery.setCurrentIndex(model_index)
        self.gallery.doItemsLayout()
        self._apply_return_scroll_position(model_index, target_p, snap)
        if not self._is_photo_zoom_transition_running():
            self.gallery.setFocus()
        return model_index

    def _restore_gallery_from_viewer(self, target_p: str, freeze: bool = True):
        """把界面从全图页切回网格并恢复原缩略图位置，返回落点对应的 model index。"""
        win = self.window()
        host = win if win is not None else self
        vp = self.gallery.viewport()
        restored_index = QModelIndex()
        if freeze:
            host.setUpdatesEnabled(False)
            vp.setUpdatesEnabled(False)
        try:
            self.row2_viewer_box.setVisible(False)
            self.row1_widget.setVisible(True)
            self.row2_gallery_box.setVisible(True)
            self.page_stack.setCurrentIndex(0)
            self.sig_viewer_active.emit(False)

            # 自顶向下把整条布局链一次压实，避免顶栏 44px -> 78px 晚一帧把列表往下顶
            chain = [
                self.header_widget,
                self.header_widget.parentWidget(),
                host.centralWidget() if hasattr(host, "centralWidget") else None,
                getattr(host, "body_widget", None),
                getattr(host, "main_stack", None),
                self,
                self.gallery_container,
            ]
            for w in chain:
                if w is not None and w.layout() is not None:
                    w.layout().activate()

            self.gallery.recalculate_grid()
            restored_index = self._select_and_center_photo(target_p)
        finally:
            if freeze:
                def _finish_unfreeze():
                    vp.setUpdatesEnabled(True)
                    host.setUpdatesEnabled(True)
                    vp.update()
                QTimer.singleShot(16, _finish_unfreeze)
        return restored_index

    def _on_viewer_back(self, return_index: int):
        target_p = self.photo_viewer.get_active_path()
        if not target_p and 0 <= return_index < len(self.photo_viewer.photo_list):
            target_p = self.photo_viewer.photo_list[return_index]

        if self.combo_sort.currentData() == "timeline":
            self._viewer_opened_from_thumbnail = False
            self.row1_widget.setVisible(True)
            self.row2_gallery_box.setVisible(True)
            self.row2_viewer_box.setVisible(False)
            if target_p:
                self.timeline_view.sync_photo_path(target_p)
            self.page_stack.setCurrentIndex(5)
            self.timeline_view.setFocus()
            self.sig_viewer_active.emit(False)
            return

        if self._is_photo_zoom_transition_running():
            return
        from_thumbnail = bool(getattr(self, "_viewer_opened_from_thumbnail", False))
        self._viewer_opened_from_thumbnail = False

        if from_thumbnail:
            host = self.window() or self
            overlay = self._ensure_photo_zoom_transition()
            photo = self.photo_viewer._get_display_pixmap()
            if photo.isNull():
                photo = self.photo_viewer.current_pixmap

            start_rect = _viewer_display_rect_in_host(self.photo_viewer, host)

            if photo.isNull() or start_rect.isEmpty():
                self._restore_gallery_from_viewer(target_p, freeze=False)
                self._finish_album_close_zoom()
                return

            # 第一步：先原位盖住当前大图并同步上屏，此时底层仍是完整检视器。
            # 不能先恢复画廊，否则缩略图页会先被合成一帧，再被大图遮罩盖回去。
            overlay.cover_transition(
                opening=False,
                photo=photo,
                start_rect=start_rect,
                start_angle=0.0,
                duration=220,
                on_finished=self._finish_album_close_zoom,
            )

            # 第二步：遮罩已挡住整个窗口，再在下面恢复画廊并居中定位。
            restored_index = self._restore_gallery_from_viewer(target_p, freeze=False)

            if restored_index.isValid():
                cover_path, _is_dir = self.model.get_item(restored_index.row())
                # 落点按网格真正使用的缩略图尺寸计算，而不是全图比例。
                thumb_pix = self.gallery.delegate.thumb_cache.get(cover_path)
                geom_size = (
                    thumb_pix.size()
                    if isinstance(thumb_pix, QPixmap) and not thumb_pix.isNull()
                    else photo.size()
                )
                tgt_rect, tgt_angle = _gallery_thumb_rect_in_host(
                    self.gallery, restored_index, cover_path, geom_size, host
                )
                if not tgt_rect.isEmpty():
                    # 第三步：幕布与落点都已就绪，缩回缩略图。
                    overlay.animate_to(
                        photo=photo,
                        end_rect=tgt_rect,
                        end_angle=tgt_angle,
                    )
                    return

            # 没有可用落点也要正常撤幕并显示恢复后的画廊。
            overlay.finish_transition_now()
            return

        self._restore_gallery_from_viewer(target_p, freeze=True)


    def _on_current_changed(self, current: QModelIndex, previous: QModelIndex):
        if current.isValid():
            row = current.row()
            path, is_dir = self.model.get_item(row)
            if not is_dir and path in self.photos:
                photo_idx = self.photos.index(path)
                self.sig_selection_changed.emit(path, photo_idx, len(self.photos))

# ==============================================================================
# 暗房自定义多标签悬浮窗 + Win11 风格可折叠分组画廊
# ==============================================================================
_TAG_COLOR_PALETTE = [
    "#38bdf8", "#f43f5e", "#f59e0b", "#10b981",
    "#a855f7", "#ec4899", "#eab308", "#06b6d4",
]


class DarkroomTagPopup(QDialog):
    """
    轻量悬浮标签卡（网格选中按 E / 大图预览按 E 或点按钮直接弹出）：
    - 展示全部已有标签（按权重优先序 #1, #2...），支持上移/下移权重、换色、改名、删除
    - 输入时实时过滤已有标签，精确重名禁建；近似词（如“摇头” vs “摇头晃脑”）黄条防呆防拆词
    """
    sig_tags_changed = Signal()

    def __init__(
        self,
        parent,
        target_photos: list[str],
        tag_defs: list[dict],
        photo_tags: dict[str, list[str]],
        all_darkroom_photos: list[str],
        anchor_global: QPoint | None = None,
    ):
        super().__init__(parent)
        self.target_photos = list(target_photos)
        self.tag_defs = tag_defs
        self.photo_tags = photo_tags
        self.all_darkroom_photos = all_darkroom_photos
        self._pending_color = _TAG_COLOR_PALETTE[len(tag_defs) % len(_TAG_COLOR_PALETTE)]
        self._force_similar_name = ""

        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        self._subdialog_open = False
        self._outside_filter_installed = False
        self.setFixedWidth(360)
        self.setMaximumHeight(460)
        self.setStyleSheet("""
            QDialog {
                background-color: #16161b;
                border: 1px solid #3f3f46;
                border-radius: 8px;
                color: #f4f4f5;
            }
            QLineEdit {
                background-color: #101014;
                border: 1px solid #3f3f46;
                border-radius: 5px;
                padding: 6px 8px;
                color: #ffffff;
                font-size: 12px;
            }
            QLineEdit:focus { border-color: #38bdf8; }
            QPushButton {
                background-color: #27272a;
                border: 1px solid #3f3f46;
                border-radius: 4px;
                padding: 4px 8px;
                color: #e4e4e7;
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton:hover { border-color: #38bdf8; color: #38bdf8; }
        """)

        self._init_ui()
        self._rebuild_rows()

        if anchor_global is not None:
            screen = QApplication.screenAt(anchor_global) or QApplication.primaryScreen()
            if screen is not None:
                geo = screen.availableGeometry()
                self.adjustSize()
                x = max(geo.left() + 8, min(geo.right() - self.width() - 8, anchor_global.x() - self.width() // 2))
                y = max(geo.top() + 8, min(geo.bottom() - self.height() - 8, anchor_global.y() + 12))
                self.move(x, y)

        self.edit_search.setAttribute(Qt.WA_InputMethodEnabled, True)
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
            self._outside_filter_installed = True
        self.activateWindow()
        self.edit_search.setFocus()

    def showEvent(self, event):
        super().showEvent(event)
        self.activateWindow()
        self.raise_()
        self.edit_search.setFocus()

    def closeEvent(self, event):
        if self._outside_filter_installed:
            app = QApplication.instance()
            if app is not None:
                try:
                    app.removeEventFilter(self)
                except Exception:
                    pass
            self._outside_filter_installed = False
        super().closeEvent(event)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.MouseButtonPress and not self._subdialog_open and self.isVisible():
            if QApplication.activeModalWidget() in (None, self) and QApplication.activePopupWidget() is None:
                gpos = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else QCursor.pos()
                if not self.frameGeometry().contains(gpos):
                    self.close()
                    return False
        return super().eventFilter(obj, event)

    def _init_ui(self):
        v = QVBoxLayout(self)
        v.setContentsMargins(12, 10, 12, 10)
        v.setSpacing(8)

        head = QHBoxLayout()
        if len(self.target_photos) == 1:
            title_txt = f"🏷️ 标签 · {Path(self.target_photos[0]).name}"
        elif len(self.target_photos) > 1:
            title_txt = f"🏷️ 批量标签 ({len(self.target_photos)} 张)"
        else:
            title_txt = "🏷️ 管理暗房标签库（权重排序）"
        lbl_t = QLabel(title_txt)
        lbl_t.setStyleSheet("color: #38bdf8; font-weight: bold; font-size: 12px;")
        head.addWidget(lbl_t, stretch=1)

        btn_close = QPushButton("✕")
        btn_close.setFixedSize(22, 22)
        btn_close.setStyleSheet("QPushButton { background: transparent; border: none; color: #a1a1aa; font-weight: bold; } QPushButton:hover { color: #ffffff; }")
        btn_close.clicked.connect(self.close)
        head.addWidget(btn_close)
        v.addLayout(head)

        # 搜索 / 新建行
        in_row = QHBoxLayout()
        in_row.setSpacing(6)

        self.btn_color_dot = QPushButton()
        self.btn_color_dot.setFixedSize(22, 26)
        self.btn_color_dot.setToolTip("点击选择新标签颜色")
        self._refresh_color_dot()
        self.btn_color_dot.clicked.connect(self._pick_new_color)
        in_row.addWidget(self.btn_color_dot)

        self.edit_search = QLineEdit()
        self.edit_search.setPlaceholderText("搜索已有标签，或输入新标签回车创建...")
        self.edit_search.textChanged.connect(self._on_input_changed)
        self.edit_search.returnPressed.connect(self._on_input_enter)
        in_row.addWidget(self.edit_search, stretch=1)

        self.btn_create = QPushButton("+ 新建")
        self.btn_create.setStyleSheet("QPushButton { background-color: #0284c7; border: none; color: #ffffff; padding: 6px 10px; } QPushButton:hover { background-color: #0369a1; } QPushButton:disabled { background-color: #27272a; color: #52525b; }")
        self.btn_create.clicked.connect(self._on_create_clicked)
        in_row.addWidget(self.btn_create)
        v.addLayout(in_row)

        # 相似词防分裂提示条（如：摇头 vs 摇头晃脑）
        self.warn_frame = QFrame()
        self.warn_frame.setVisible(False)
        self.warn_frame.setStyleSheet("QFrame { background-color: #292011; border: 1px solid #d97706; border-radius: 5px; padding: 4px; }")
        wf_l = QHBoxLayout(self.warn_frame)
        wf_l.setContentsMargins(6, 4, 6, 4)
        wf_l.setSpacing(6)
        self.lbl_warn = QLabel()
        self.lbl_warn.setWordWrap(True)
        self.lbl_warn.setStyleSheet("color: #fde047; font-size: 11px; border: none;")
        wf_l.addWidget(self.lbl_warn, stretch=1)
        self.btn_force_create = QPushButton("仍要新建")
        self.btn_force_create.setStyleSheet("QPushButton { background-color: #b45309; border: none; color: #ffffff; padding: 3px 8px; } QPushButton:hover { background-color: #d97706; }")
        self.btn_force_create.clicked.connect(self._force_create_now)
        wf_l.addWidget(self.btn_force_create)
        v.addWidget(self.warn_frame)

        # 已有标签列表（权重序）
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setMinimumHeight(210)
        self.scroll.setStyleSheet("QScrollArea { border: 1px solid #27272f; background: #101014; border-radius: 6px; }")
        self.list_host = QWidget()
        self.list_host.setStyleSheet("background: #101014;")
        self.list_layout = QVBoxLayout(self.list_host)
        self.list_layout.setContentsMargins(6, 6, 6, 6)
        self.list_layout.setSpacing(4)
        self.scroll.setWidget(self.list_host)
        v.addWidget(self.scroll, stretch=1)

        foot = QHBoxLayout()
        btn_clear_all_tags = QPushButton("🗑️ 清除所有标签")
        btn_clear_all_tags.setStyleSheet("QPushButton { background-color: rgba(239, 68, 68, 20); border: 1px solid #7f1d1d; color: #f87171; border-radius: 4px; padding: 4px 8px; font-size: 11px; } QPushButton:hover { background-color: #7f1d1d; color: #ffffff; }")
        btn_clear_all_tags.setToolTip("清空暗房中全部照片已打的标签记录（保留标签分类模板）")
        btn_clear_all_tags.clicked.connect(self._clear_all_photos_tags)
        foot.addWidget(btn_clear_all_tags)

        lbl_hint = QLabel("顺序即权重 (#1最高) · Esc关闭")
        lbl_hint.setStyleSheet("color: #71717a; font-size: 10px; margin-left: 4px;")
        foot.addWidget(lbl_hint)
        foot.addStretch()
        if self.target_photos:
            btn_clear = QPushButton("清空此图标签")
            btn_clear.clicked.connect(self._clear_target_tags)
            foot.addWidget(btn_clear)
        v.addLayout(foot)

    def _refresh_color_dot(self):
        self.btn_color_dot.setStyleSheet(
            f"QPushButton {{ background-color: {self._pending_color}; border: 1px solid #ffffff; border-radius: 4px; }}"
        )

    def _pick_new_color(self):
        self._subdialog_open = True
        try:
            c = QColorDialog.getColor(QColor(self._pending_color), self, "选择标签颜色")
            if c.isValid():
                self._pending_color = c.name()
                self._refresh_color_dot()
        finally:
            self._subdialog_open = False
            self.activateWindow()
            self.edit_search.setFocus()

    def _find_similar_tags(self, kw: str) -> list[str]:
        low = kw.strip().lower()
        if not low:
            return []
        out = []
        for td in self.tag_defs:
            nl = td["name"].lower()
            if nl == low:
                continue
            if low in nl or nl in low:
                out.append(td["name"])
        return out

    def _on_input_changed(self, _text: str):
        self._force_similar_name = ""
        self.warn_frame.setVisible(False)
        self._rebuild_rows()

    def _on_input_enter(self):
        txt = self.edit_search.text().strip()
        if not txt:
            return
        for td in self.tag_defs:
            if td["name"].lower() == txt.lower():
                if self.target_photos:
                    self._toggle_tag_on_targets(td["name"])
                    self.edit_search.clear()
                return
        self._on_create_clicked()

    def _on_create_clicked(self):
        txt = self.edit_search.text().strip()
        if not txt:
            return
        for td in self.tag_defs:
            if td["name"].lower() == txt.lower():
                if self.target_photos:
                    self._toggle_tag_on_targets(td["name"])
                    self.edit_search.clear()
                return

        similar = self._find_similar_tags(txt)
        if similar and self._force_similar_name != txt:
            self._force_similar_name = txt
            self.lbl_warn.setText(f"⚠️ 已有相似标签「{' / '.join(similar[:2])}」，点下方标签可直接选用；确认要拆新词请点右侧：")
            self.warn_frame.setVisible(True)
            return

        self._create_tag(txt)

    def _force_create_now(self):
        txt = self.edit_search.text().strip()
        if txt:
            self._create_tag(txt)

    def _create_tag(self, name: str):
        self.tag_defs.append({"name": name, "color": self._pending_color})
        self._pending_color = _TAG_COLOR_PALETTE[len(self.tag_defs) % len(_TAG_COLOR_PALETTE)]
        self._refresh_color_dot()
        self.warn_frame.setVisible(False)
        self._force_similar_name = ""
        if self.target_photos:
            for fp in self.target_photos:
                lst = self.photo_tags.setdefault(fp, [])
                if name not in lst:
                    lst.append(name)
        self.edit_search.clear()
        self._rebuild_rows()
        self.sig_tags_changed.emit()

    def _toggle_tag_on_targets(self, tag_name: str):
        if not self.target_photos:
            return
        all_have = all(tag_name in self.photo_tags.get(fp, []) for fp in self.target_photos)
        for fp in self.target_photos:
            lst = self.photo_tags.setdefault(fp, [])
            if all_have:
                if tag_name in lst:
                    lst.remove(tag_name)
                if not lst:
                    self.photo_tags.pop(fp, None)
            else:
                if tag_name not in lst:
                    lst.append(tag_name)
        self._rebuild_rows()
        self.sig_tags_changed.emit()

    def _clear_target_tags(self):
        for fp in self.target_photos:
            self.photo_tags.pop(fp, None)
        self._rebuild_rows()
        self.sig_tags_changed.emit()

    def _clear_all_photos_tags(self):
        if not self.photo_tags:
            return
        self._subdialog_open = True
        try:
            ret = QMessageBox.question(
                self, "确认清除所有标签",
                f"是否清空当前暗房全部 {len(self.photo_tags)} 张照片上已打的标签记录？\n\n（标签分类模板库仍会保留）",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No
            )
            if ret == QMessageBox.Yes:
                self.photo_tags.clear()
                self._rebuild_rows()
                self.sig_tags_changed.emit()
        finally:
            self._subdialog_open = False
            self.activateWindow()
            self.edit_search.setFocus()

    def _move_weight(self, idx: int, delta: int):
        new_i = idx + delta
        if not (0 <= new_i < len(self.tag_defs)):
            return
        self.tag_defs[idx], self.tag_defs[new_i] = self.tag_defs[new_i], self.tag_defs[idx]
        self._rebuild_rows()
        self.sig_tags_changed.emit()

    def _change_tag_color(self, idx: int):
        td = self.tag_defs[idx]
        self._subdialog_open = True
        try:
            c = QColorDialog.getColor(QColor(td["color"]), self, f"修改「{td['name']}」颜色")
            if c.isValid():
                td["color"] = c.name()
                self._rebuild_rows()
                self.sig_tags_changed.emit()
        finally:
            self._subdialog_open = False
            self.activateWindow()
            self.edit_search.setFocus()

    def _rename_tag(self, idx: int):
        old_name = self.tag_defs[idx]["name"]
        self._subdialog_open = True
        try:
            new_name, ok = QInputDialog.getText(self, "重命名标签", "输入新名称:", text=old_name)
            if not ok or not new_name.strip():
                return
            new_name = new_name.strip()
            if new_name == old_name:
                return
            if any(i != idx and td["name"].lower() == new_name.lower() for i, td in enumerate(self.tag_defs)):
                QMessageBox.warning(self, "重名", f"标签「{new_name}」已存在！")
                return
            self.tag_defs[idx]["name"] = new_name
            for fp, lst in list(self.photo_tags.items()):
                if old_name in lst:
                    new_lst = []
                    for x in lst:
                        val = new_name if x == old_name else x
                        if val not in new_lst:
                            new_lst.append(val)
                    self.photo_tags[fp] = new_lst
            self._rebuild_rows()
            self.sig_tags_changed.emit()
        finally:
            self._subdialog_open = False
            self.activateWindow()
            self.edit_search.setFocus()

    def _delete_tag(self, idx: int):
        tname = self.tag_defs[idx]["name"]
        self.tag_defs.pop(idx)
        for fp in list(self.photo_tags.keys()):
            lst = self.photo_tags[fp]
            if tname in lst:
                lst.remove(tname)
                if not lst:
                    self.photo_tags.pop(fp, None)
        self._rebuild_rows()
        self.sig_tags_changed.emit()

    def _rebuild_rows(self):
        while self.list_layout.count():
            item = self.list_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        kw = self.edit_search.text().strip().lower()
        exact_hit = any(td["name"].lower() == kw for td in self.tag_defs) if kw else False
        self.btn_create.setEnabled(bool(kw) and not exact_hit)

        counts = {}
        for fp in self.all_darkroom_photos:
            for tn in self.photo_tags.get(fp, []):
                counts[tn] = counts.get(tn, 0) + 1

        selected_tag_names = set()
        if self.target_photos:
            for fp in self.target_photos:
                for tn in self.photo_tags.get(fp, []):
                    selected_tag_names.add(tn)

        active_indices = []
        candidate_indices = []
        for i, td in enumerate(self.tag_defs):
            tname = td["name"]
            if kw and (kw not in tname.lower()):
                continue
            if tname in selected_tag_names:
                active_indices.append(i)
            else:
                candidate_indices.append(i)

        if not active_indices and not candidate_indices:
            lbl_empty = QLabel("暂无匹配标签，上方输入名字回车即可秒建" if kw else "暂无标签，上方输入名字回车即可秒建")
            lbl_empty.setAlignment(Qt.AlignCenter)
            lbl_empty.setStyleSheet("color: #71717a; font-size: 11px; padding: 24px;")
            self.list_layout.addWidget(lbl_empty)
            self.list_layout.addStretch()
            return

        def _make_section_header(title: str, count: int, color_hex: str):
            hdr = QFrame()
            hdr.setStyleSheet("QFrame { background: transparent; border: none; }")
            hl = QHBoxLayout(hdr)
            hl.setContentsMargins(2, 6, 2, 2)
            hl.setSpacing(6)
            lbl_txt = QLabel(f"{title} ({count})")
            lbl_txt.setStyleSheet(f"color: {color_hex}; font-size: 11px; font-weight: bold; border: none;")
            hl.addWidget(lbl_txt)
            line = QFrame()
            line.setFrameShape(QFrame.HLine)
            line.setStyleSheet("border-top: 1px solid #27272f; max-height: 1px;")
            hl.addWidget(line, stretch=1)
            return hdr

        # ==================== 1. 上层：高亮已选标签组 ====================
        if active_indices:
            self.list_layout.addWidget(_make_section_header("✨ 本图已选标签 (按权重序)", len(active_indices), "#38bdf8"))
            for idx in active_indices:
                td = self.tag_defs[idx]
                tname = td["name"]
                tcol = td["color"]

                row_w = QFrame()
                # 高亮深蓝底色 + 亮蓝描边
                row_w.setStyleSheet(
                    "QFrame { background-color: #0c2638; border: 1.2px solid #0284c7; border-radius: 6px; }"
                )
                rl = QHBoxLayout(row_w)
                rl.setContentsMargins(8, 4, 6, 4)
                rl.setSpacing(6)

                lbl_rank = QLabel(f"#{idx + 1}")
                lbl_rank.setFixedWidth(24)
                lbl_rank.setStyleSheet("color: #38bdf8; font-size: 10px; font-family: Consolas; font-weight: bold; border: none;")
                rl.addWidget(lbl_rank)

                dot_btn = QPushButton()
                dot_btn.setFixedSize(14, 14)
                dot_btn.setToolTip("点击改色")
                dot_btn.setStyleSheet(f"QPushButton {{ background-color: {tcol}; border: 1px solid #ffffff; border-radius: 7px; padding: 0; }}")
                dot_btn.clicked.connect(lambda ch=False, i=idx: self._change_tag_color(i))
                rl.addWidget(dot_btn)

                btn_pick = QPushButton(f"★ {tname} ({counts.get(tname, 0)})")
                btn_pick.setToolTip("点击取消此标签")
                btn_pick.setStyleSheet(
                    "QPushButton { text-align: left; background: transparent; border: none; padding: 2px 4px; "
                    "color: #ffffff; font-weight: bold; font-size: 12px; }"
                    "QPushButton:hover { color: #f87171; }"
                )
                btn_pick.clicked.connect(lambda ch=False, n=tname: self._toggle_tag_on_targets(n))
                rl.addWidget(btn_pick, stretch=1)

                for txt_b, tip_b, fn in (
                    ("↑", "提高权重优先级", lambda ch=False, i=idx: self._move_weight(i, -1)),
                    ("↓", "降低权重优先级", lambda ch=False, i=idx: self._move_weight(i, 1)),
                    ("✎", "重命名标签", lambda ch=False, i=idx: self._rename_tag(i)),
                    ("✕", "取消此标签", lambda ch=False, n=tname: self._toggle_tag_on_targets(n)),
                ):
                    sb = QPushButton(txt_b)
                    sb.setFixedSize(22, 22)
                    sb.setToolTip(tip_b)
                    sb.setStyleSheet("QPushButton { background: #16324a; border: 1px solid #0369a1; padding: 0; font-size: 10px; color: #e0f2fe; } QPushButton:hover { border-color: #38bdf8; color: #ffffff; }")
                    sb.clicked.connect(fn)
                    rl.addWidget(sb)

                self.list_layout.addWidget(row_w)

        # ==================== 2. 下层：微暗候选标签组 ====================
        if candidate_indices:
            sec_title = "🏷️ 库中候选标签 (点击贴上)" if active_indices else "🏷️ 库中标签 (点击贴上)"
            self.list_layout.addWidget(_make_section_header(sec_title, len(candidate_indices), "#71717a"))
            for idx in candidate_indices:
                td = self.tag_defs[idx]
                tname = td["name"]
                tcol = td["color"]

                row_w = QFrame()
                # 微暗哑光底色 + 深灰微边框
                row_w.setStyleSheet(
                    "QFrame { background-color: #141418; border: 1px solid #27272f; border-radius: 6px; }"
                    "QFrame:hover { background-color: #1c1c24; border-color: #3f3f46; }"
                )
                rl = QHBoxLayout(row_w)
                rl.setContentsMargins(8, 4, 6, 4)
                rl.setSpacing(6)

                lbl_rank = QLabel(f"#{idx + 1}")
                lbl_rank.setFixedWidth(24)
                lbl_rank.setStyleSheet("color: #52525b; font-size: 10px; font-family: Consolas; border: none;")
                rl.addWidget(lbl_rank)

                dot_btn = QPushButton()
                dot_btn.setFixedSize(14, 14)
                dot_btn.setToolTip("点击改色")
                dot_btn.setStyleSheet(f"QPushButton {{ background-color: {tcol}; border: 1px solid #52525b; border-radius: 7px; padding: 0; }}")
                dot_btn.clicked.connect(lambda ch=False, i=idx: self._change_tag_color(i))
                rl.addWidget(dot_btn)

                btn_pick = QPushButton(f"+ {tname} ({counts.get(tname, 0)})")
                btn_pick.setToolTip("点击为照片贴上此标签")
                btn_pick.setStyleSheet(
                    "QPushButton { text-align: left; background: transparent; border: none; padding: 2px 4px; "
                    "color: #a1a1aa; font-size: 12px; }"
                    "QPushButton:hover { color: #38bdf8; font-weight: bold; }"
                )
                btn_pick.clicked.connect(lambda ch=False, n=tname: self._toggle_tag_on_targets(n))
                rl.addWidget(btn_pick, stretch=1)

                for txt_b, tip_b, fn in (
                    ("↑", "提高权重优先级", lambda ch=False, i=idx: self._move_weight(i, -1)),
                    ("↓", "降低权重优先级", lambda ch=False, i=idx: self._move_weight(i, 1)),
                    ("✎", "重命名标签", lambda ch=False, i=idx: self._rename_tag(i)),
                    ("✕", "从库中删除", lambda ch=False, i=idx: self._delete_tag(i)),
                ):
                    sb = QPushButton(txt_b)
                    sb.setFixedSize(22, 22)
                    sb.setToolTip(tip_b)
                    sb.setStyleSheet("QPushButton { background: #1c1c22; border: 1px solid #2e2e36; padding: 0; font-size: 10px; color: #71717a; } QPushButton:hover { border-color: #38bdf8; color: #38bdf8; }")
                    sb.clicked.connect(fn)
                    rl.addWidget(sb)

                self.list_layout.addWidget(row_w)

        self.list_layout.addStretch()


class DarkroomGroupedGalleryView(QAbstractScrollArea):
    """
    Windows 11 资源管理器级暗房可折叠分组画廊：
    - 平铺模式下零分组头，体验与原画廊 100% 一致
    - 分组模式下支持全宽折叠标题行 (⌄ / ›)、右键「折叠组 / 扩展所有组 / 折叠所有组」、跨组键盘方向导航
    - 完整保留锚点缩放锁定、Shift 批量移入废片篓、连拍右键飞出、E 键弹出标签悬浮窗
    """
    doubleClicked = Signal(QModelIndex)
    sig_zoom_requested = Signal(int)
    sig_selection_state_changed = Signal()
    sig_card_badge_clicked = Signal(str, str)
    sig_burst_right_clicked = Signal(str, QRect)
    sig_tag_popup_requested = Signal(str, QPoint)

    HEADER_HEIGHT = 36

    def __init__(self, parent=None, cull_mode="reject"):
        super().__init__(parent)
        self.is_darkroom = True
        self.cull_mode = cull_mode
        self.base_card_width = 220
        self.spacing_px = 6
        self.last_clicked_row = -1

        self.delegate = AdvancedCardDelegate(self, is_darkroom=True, cull_mode=cull_mode)
        self._model: PhotoListModel | None = None
        self._sel_model = QItemSelectionModel(None, self)

        self.groups: list[dict] = []  # [{"key": str, "title": str, "color": str, "rows": [int, ...]}]
        self.collapsed_groups: set[str] = set()
        self._header_layouts: list[tuple[dict, QRect]] = []
        self._card_layouts: list[tuple[int, QRect]] = []
        self._row_to_rect: dict[int, QRect] = {}
        self._row_to_group_key: dict[int, str] = {}
        self._total_doc_h = 0

        self._hover_row = -1
        self._hover_header_key: str | None = None
        self._focused_header_key: str | None = None

        self._zoom_anchor_row = -1
        self._zoom_anchor_path = None
        self._zoom_anchor_y_vp = None
        self._zoom_anchor_is_selected = False
        self._zoom_anchor_ts = 0.0
        self._is_zoom_anchoring = False

        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setStyleSheet("QAbstractScrollArea { background-color: #121214; border: none; outline: none; }")
        self.viewport().setStyleSheet("background-color: #121214;")

        settings = QSettings("AnicropGeeks", "AnicropStudio")
        step_val = int(settings.value("mouse_scroll_step", 60))
        self.verticalScrollBar().setSingleStep(step_val)
        self.verticalScrollBar().valueChanged.connect(self._on_scrollbar_moved)

    def setModel(self, model: PhotoListModel):
        if self._model is not None:
            try:
                self._model.modelReset.disconnect(self._on_model_reset)
            except Exception:
                pass
        self._model = model
        self._sel_model.setModel(model)
        if model is not None:
            model.modelReset.connect(self._on_model_reset)
        self._relayout()

    def model(self):
        return self._model

    def selectionModel(self):
        return self._sel_model

    def currentIndex(self) -> QModelIndex:
        return self._sel_model.currentIndex()

    def setCurrentIndex(self, index: QModelIndex):
        if index.isValid():
            self._focused_header_key = None
            self._sel_model.setCurrentIndex(index, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Current)
        else:
            self._sel_model.clear()
        self.viewport().update()

    def set_groups(self, groups: list[dict]):
        self.groups = list(groups)
        valid_keys = {g["key"] for g in self.groups}
        self.collapsed_groups &= valid_keys
        if self._focused_header_key not in valid_keys:
            self._focused_header_key = None
        # 强制清空旧的卡片布局与行映射，重新生成
        self._card_layouts.clear()
        self._row_to_rect.clear()
        self._row_to_group_key.clear()
        self._header_layouts.clear()
        self._relayout()
        self.viewport().update()

    def _on_model_reset(self):
        self._relayout()

    def update_scroll_step(self, step: int):
        self.verticalScrollBar().setSingleStep(max(15, min(250, step)))

    def recalculate_grid(self):
        self._relayout()

    def doItemsLayout(self):
        self._relayout()

    def executeDelayedItemsLayout(self):
        self._relayout()

    def visualRect(self, index: QModelIndex) -> QRect:
        if not index.isValid():
            return QRect()
        r = self._row_to_rect.get(index.row())
        if r is None:
            return QRect()
        return r.translated(0, -self.verticalScrollBar().value())

    def scrollTo(self, index: QModelIndex, hint=QAbstractItemView.EnsureVisible):
        if not index.isValid():
            return
        doc_r = self._row_to_rect.get(index.row())
        if doc_r is None:
            return
        bar = self.verticalScrollBar()
        vp_h = max(1, self.viewport().height())
        if hint == QAbstractItemView.PositionAtCenter:
            target = doc_r.center().y() - vp_h // 2
        elif hint == QAbstractItemView.PositionAtTop:
            target = doc_r.top() - 8
        else:
            cur = bar.value()
            if doc_r.top() < cur + 8:
                target = doc_r.top() - 8
            elif doc_r.bottom() > cur + vp_h - 8:
                target = doc_r.bottom() - vp_h + 8
            else:
                return
        self._is_zoom_anchoring = True
        try:
            bar.setValue(max(bar.minimum(), min(bar.maximum(), int(target))))
        finally:
            self._is_zoom_anchoring = False

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._relayout()

    def _relayout(self):
        vp_w = self.viewport().width()
        vp_h = max(1, self.viewport().height())
        if vp_w <= 20:
            return

        pad = 10
        inner_w = max(120, vp_w - pad * 2)
        card_w = max(120, min(inner_w, self.base_card_width))
        card_h = int(card_w * 1.18)
        self.delegate.set_card_size(QSize(card_w, card_h))

        sp = self.spacing_px
        cols = max(1, (inner_w + sp) // (card_w + sp))
        used_w = cols * card_w + (cols - 1) * sp
        start_x = pad + max(0, (inner_w - used_w) // 2)

        self._header_layouts = []
        self._card_layouts = []
        self._row_to_rect = {}
        self._row_to_group_key = {}

        cur_y = pad
        n_rows = self._model.rowCount() if self._model is not None else 0

        if self.groups:
            for g in self.groups:
                gkey = g["key"]
                hdr_rect = QRect(pad, cur_y, inner_w, self.HEADER_HEIGHT)
                self._header_layouts.append((g, hdr_rect))
                cur_y += self.HEADER_HEIGHT + 6

                rows_in_g = g.get("rows", [])
                for r in rows_in_g:
                    self._row_to_group_key[r] = gkey

                if gkey in self.collapsed_groups:
                    cur_y += 4
                    continue

                for idx_in_g, row in enumerate(rows_in_g):
                    if not (0 <= row < n_rows):
                        continue
                    c = idx_in_g % cols
                    r_line = idx_in_g // cols
                    cx = start_x + c * (card_w + sp)
                    cy = cur_y + r_line * (card_h + sp)
                    rect = QRect(cx, cy, card_w, card_h)
                    self._card_layouts.append((row, rect))
                    self._row_to_rect[row] = rect

                num_lines = (len(rows_in_g) + cols - 1) // cols
                if num_lines > 0:
                    cur_y += num_lines * (card_h + sp) + 10
        else:
            for row in range(n_rows):
                c = row % cols
                r_line = row // cols
                cx = start_x + c * (card_w + sp)
                cy = cur_y + r_line * (card_h + sp)
                rect = QRect(cx, cy, card_w, card_h)
                self._card_layouts.append((row, rect))
                self._row_to_rect[row] = rect
            num_lines = (n_rows + cols - 1) // cols
            if num_lines > 0:
                cur_y += num_lines * (card_h + sp) + pad

        self._total_doc_h = cur_y
        bar = self.verticalScrollBar()
        self._is_zoom_anchoring = True
        try:
            bar.setRange(0, max(0, self._total_doc_h - vp_h))
            bar.setPageStep(vp_h)
        finally:
            self._is_zoom_anchoring = False
        self.viewport().update()

    def _clear_zoom_anchor(self):
        self._zoom_anchor_row = -1
        self._zoom_anchor_path = None
        self._zoom_anchor_y_vp = None
        self._zoom_anchor_is_selected = False
        self._zoom_anchor_ts = 0.0

    def _on_scrollbar_moved(self, _val: int):
        if not self._is_zoom_anchoring:
            self._clear_zoom_anchor()
        self.viewport().update()

    def _find_center_row(self) -> int:
        vp_rect = self.viewport().rect()
        if vp_rect.isEmpty() or not self._card_layouts:
            return -1
        sy = self.verticalScrollBar().value()
        vp_cy = vp_rect.center().y() + sy
        vp_cx = vp_rect.center().x()
        best_r = -1
        best_d = float("inf")
        for row, dr in self._card_layouts:
            d = math.hypot(dr.center().x() - vp_cx, dr.center().y() - vp_cy)
            if d < best_d:
                best_d = d
                best_r = row
        return best_r

    def _is_row_near_anchor(self, row: int, ref_row: int) -> bool:
        if row not in self._row_to_rect:
            return False
        vp_rect = self.viewport().rect()
        sy = self.verticalScrollBar().value()
        r_vp = self._row_to_rect[row].translated(0, -sy)
        if not r_vp.intersects(vp_rect):
            return False
        ref_y = vp_rect.center().y()
        if ref_row in self._row_to_rect:
            ref_y = self._row_to_rect[ref_row].translated(0, -sy).center().y()
        tol = max(self.base_card_width * 1.45, vp_rect.height() * 0.45)
        return abs(r_vp.center().y() - ref_y) <= tol

    def set_base_card_width(self, width: int):
        new_w = max(130, min(420, width))
        if new_w == self.base_card_width or self._model is None:
            self._relayout()
            return

        now = time.monotonic()
        is_cont = (now - self._zoom_anchor_ts) <= 0.45
        cur_idx = self.currentIndex()
        cur_row = cur_idx.row() if cur_idx.isValid() else -1

        anchor_row = -1
        is_sel_anchor = False
        reuse_y = False

        if is_cont and 0 <= self._zoom_anchor_row < self._model.rowCount():
            p_chk, _ = self._model.get_item(self._zoom_anchor_row)
            if p_chk == self._zoom_anchor_path and self._zoom_anchor_row in self._row_to_rect:
                anchor_row = self._zoom_anchor_row
                is_sel_anchor = self._zoom_anchor_is_selected
                reuse_y = True
                if not is_sel_anchor and cur_row >= 0 and self._is_row_near_anchor(cur_row, anchor_row):
                    anchor_row = cur_row
                    is_sel_anchor = True
                    reuse_y = (cur_row == self._zoom_anchor_row)

        if anchor_row < 0:
            c_row = self._find_center_row()
            if cur_row >= 0 and (c_row < 0 or self._is_row_near_anchor(cur_row, c_row)):
                anchor_row = cur_row
                is_sel_anchor = True
            else:
                anchor_row = c_row
                is_sel_anchor = False

        anchor_y_vp = None
        if anchor_row >= 0 and anchor_row in self._row_to_rect:
            if reuse_y and self._zoom_anchor_y_vp is not None:
                anchor_y_vp = self._zoom_anchor_y_vp
            else:
                anchor_y_vp = self._row_to_rect[anchor_row].translated(0, -self.verticalScrollBar().value()).center().y()

        self.base_card_width = new_w
        self._relayout()

        if anchor_row >= 0 and anchor_y_vp is not None and anchor_row in self._row_to_rect:
            p_a, _ = self._model.get_item(anchor_row)
            self._zoom_anchor_row = anchor_row
            self._zoom_anchor_path = p_a
            self._zoom_anchor_y_vp = anchor_y_vp
            self._zoom_anchor_is_selected = is_sel_anchor
            self._zoom_anchor_ts = time.monotonic()

            new_r_vp = self._row_to_rect[anchor_row].translated(0, -self.verticalScrollBar().value())
            bar = self.verticalScrollBar()
            target_val = max(bar.minimum(), min(bar.maximum(), int(round(bar.value() + new_r_vp.center().y() - anchor_y_vp))))
            self._is_zoom_anchoring = True
            try:
                bar.setValue(target_val)
            finally:
                self._is_zoom_anchoring = False
            self.viewport().update()
        else:
            self._clear_zoom_anchor()

    def _hit_test(self, vp_pos: QPoint):
        doc_pos = vp_pos + QPoint(0, self.verticalScrollBar().value())
        for g, hr in self._header_layouts:
            if hr.contains(doc_pos):
                return ("header", g, hr.translated(0, -self.verticalScrollBar().value()))
        for row, cr in self._card_layouts:
            if cr.contains(doc_pos):
                return ("card", row, cr.translated(0, -self.verticalScrollBar().value()))
        return (None, None, QRect())

    def paintEvent(self, event):
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.Antialiasing)
        vp_rect = self.viewport().rect()
        painter.fillRect(vp_rect, QColor("#121214"))

        if self._model is None:
            return

        sy = self.verticalScrollBar().value()
        cur_row = self.currentIndex().row() if self.currentIndex().isValid() else -1

        # 1. 绘制 Win11 风格可折叠分组标题行
        for g, doc_hr in self._header_layouts:
            hr = doc_hr.translated(0, -sy)
            if not hr.intersects(vp_rect):
                continue
            gkey = g["key"]
            is_collapsed = gkey in self.collapsed_groups
            is_hover_h = (gkey == self._hover_header_key)
            is_focus_h = (gkey == self._focused_header_key)

            if is_focus_h:
                painter.setBrush(QColor("#172536"))
                painter.setPen(QPen(QColor("#0284c7"), 1.0))
                painter.drawRoundedRect(hr.adjusted(0, 2, 0, -2), 5, 5)
            elif is_hover_h:
                painter.setBrush(QColor("#1c1c22"))
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(hr.adjusted(0, 2, 0, -2), 5, 5)

            # 展开/折叠箭头
            painter.setPen(QColor("#a1a1aa"))
            painter.setFont(QFont("Segoe UI", 10, QFont.Bold))
            arrow = "›" if is_collapsed else "⌄"
            painter.drawText(QRect(hr.left() + 6, hr.top(), 20, hr.height()), Qt.AlignCenter, arrow)

            tx = hr.left() + 28
            col_hex = g.get("color", "")
            if col_hex:
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(col_hex))
                painter.drawEllipse(tx, hr.center().y() - 5, 10, 10)
                tx += 16

            title_str = f"{g['title']} ({len(g.get('rows', []))})"
            t_font = QFont("Microsoft YaHei UI", 11, QFont.Bold)
            painter.setFont(t_font)
            painter.setPen(QColor("#38bdf8") if is_focus_h else QColor("#f4f4f5"))
            tw = QFontMetrics(t_font).horizontalAdvance(title_str)
            painter.drawText(QRect(tx, hr.top(), tw + 8, hr.height()), Qt.AlignVCenter | Qt.AlignLeft, title_str)

            line_x1 = tx + tw + 14
            if line_x1 < hr.right() - 8:
                painter.setPen(QPen(QColor("#27272f"), 1.0))
                painter.drawLine(line_x1, hr.center().y(), hr.right() - 6, hr.center().y())

        # 2. 只绘制可见区域内的卡片
        for row, doc_cr in self._card_layouts:
            cr = doc_cr.translated(0, -sy)
            if not cr.intersects(vp_rect):
                continue
            opt = QStyleOptionViewItem()
            opt.rect = cr
            opt.state = QStyle.State_Enabled
            if row == cur_row:
                opt.state |= QStyle.State_Selected
            if row == self._hover_row:
                opt.state |= QStyle.State_MouseOver
            idx = self._model.index(row, 0)
            self.delegate.paint(painter, opt, idx)

    def wheelEvent(self, event: QWheelEvent):
        if event.modifiers() & Qt.ControlModifier:
            delta = event.angleDelta().y()
            step = 15 if delta > 0 else -15
            self.sig_zoom_requested.emit(step)
            event.accept()
        else:
            self._clear_zoom_anchor()
            super().wheelEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent):
        kind, val, _ = self._hit_test(event.pos())
        new_hr = val["key"] if kind == "header" else None
        new_row = val if kind == "card" else -1
        if new_hr != self._hover_header_key or new_row != self._hover_row:
            self._hover_header_key = new_hr
            self._hover_row = new_row
            self.viewport().setCursor(Qt.PointingHandCursor if kind == "header" else Qt.ArrowCursor)
            self.viewport().update()

    def leaveEvent(self, event):
        if self._hover_header_key is not None or self._hover_row != -1:
            self._hover_header_key = None
            self._hover_row = -1
            self.viewport().unsetCursor()
            self.viewport().update()
        super().leaveEvent(event)

    def _toggle_group_collapsed(self, gkey: str):
        if gkey in self.collapsed_groups:
            self.collapsed_groups.remove(gkey)
        else:
            self.collapsed_groups.add(gkey)
        self._relayout()

    def expand_all_groups(self):
        if self.collapsed_groups:
            self.collapsed_groups.clear()
            self._relayout()

    def collapse_all_groups(self):
        if not self.groups:
            return
        self.collapsed_groups = {g["key"] for g in self.groups}
        self._relayout()

    def _show_win11_context_menu(self, global_pos: QPoint, gkey: str | None, photo_path: str | None):
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu { background-color: #1c1c22; border: 1px solid #3f3f46; border-radius: 8px; padding: 6px; color: #f4f4f5; }"
            "QMenu::item { padding: 6px 18px; border-radius: 4px; }"
            "QMenu::item:selected { background-color: #0284c7; color: #ffffff; }"
            "QMenu::separator { height: 1px; background: #2e2e36; margin: 4px 8px; }"
        )
        if photo_path:
            act_tag = menu.addAction("🏷️ 编辑标签...\tE")
            act_tag.triggered.connect(lambda: self.sig_tag_popup_requested.emit(photo_path, global_pos))

            is_hidden = photo_path in self.delegate.hidden_set
            pick_lbl = ("★ 精选此图" if is_hidden else "○ 取消精选") if self.cull_mode == "pick" else ("👁 恢复显示" if is_hidden else "✕ 隐藏此图")
            act_mark = menu.addAction(pick_lbl)

            def _toggle_mark():
                if photo_path in self.delegate.hidden_set:
                    self.delegate.hidden_set.remove(photo_path)
                else:
                    self.delegate.hidden_set.add(photo_path)
                self.sig_selection_state_changed.emit()

            act_mark.triggered.connect(_toggle_mark)

            if not self.delegate.is_trash_view:
                act_trash = menu.addAction("🗑️ 移入废片篓")
                act_trash.triggered.connect(lambda: self.sig_card_badge_clicked.emit(photo_path, "remove"))
            else:
                act_rst = menu.addAction("↩️ 恢复到暗房")
                act_rst.triggered.connect(lambda: self.sig_card_badge_clicked.emit(photo_path, "restore_from_trash"))

            if self.groups:
                menu.addSeparator()

        if self.groups:
            if gkey:
                is_col = gkey in self.collapsed_groups
                act_tog = menu.addAction(f"{'⊞ 展开组' if is_col else '⊟ 折叠组'}\t向左键")
                act_tog.triggered.connect(lambda: self._toggle_group_collapsed(gkey))
            act_exp_all = menu.addAction("⊞ 扩展所有组")
            act_exp_all.triggered.connect(self.expand_all_groups)
            act_col_all = menu.addAction("⊟ 折叠所有组")
            act_col_all.triggered.connect(self.collapse_all_groups)

        if not menu.isEmpty():
            menu.exec(global_pos)

    def mousePressEvent(self, event: QMouseEvent):
        self.setFocus()
        kind, val, card_vp_rect = self._hit_test(event.pos())

        if event.button() == Qt.RightButton:
            if kind == "card" and self._model is not None:
                fp, _ = self._model.get_item(val)
                if fp in self.delegate.burst_groups and len(self.delegate.burst_groups[fp]) > 1:
                    self.sig_burst_right_clicked.emit(fp, card_vp_rect)
                    event.accept()
                    return
                self.setCurrentIndex(self._model.index(val, 0))
                self._show_win11_context_menu(event.globalPosition().toPoint(), self._row_to_group_key.get(val), fp)
                event.accept()
                return
            elif kind == "header":
                self._focused_header_key = val["key"]
                self.viewport().update()
                self._show_win11_context_menu(event.globalPosition().toPoint(), val["key"], None)
                event.accept()
                return
            elif self.groups:
                self._show_win11_context_menu(event.globalPosition().toPoint(), None, None)
                event.accept()
                return

        if event.button() == Qt.LeftButton:
            if kind == "header":
                self._focused_header_key = val["key"]
                self._toggle_group_collapsed(val["key"])
                event.accept()
                return

            if kind == "card" and self._model is not None:
                cur_row = val
                file_path, _ = self._model.get_item(cur_row)
                self._focused_header_key = None

                if self.delegate.is_trash_view:
                    rel_x = event.pos().x() - card_vp_rect.left()
                    rel_y = event.pos().y() - card_vp_rect.top()
                    if (rel_x >= card_vp_rect.width() - 65 and rel_y <= 36) or (event.modifiers() & Qt.ControlModifier):
                        self.sig_card_badge_clicked.emit(file_path, "restore_from_trash")
                        event.accept()
                        return

                if self.delegate.is_remove_mode and not self.delegate.is_trash_view:
                    rset = self.delegate.remove_set
                    if (event.modifiers() & Qt.ShiftModifier) and self.last_clicked_row != -1:
                        start_r = min(self.last_clicked_row, cur_row)
                        end_r = max(self.last_clicked_row, cur_row)
                        for r in range(start_r, end_r + 1):
                            p, _ = self._model.get_item(r)
                            if p:
                                rset.add(p)
                    else:
                        targets = self.delegate.burst_groups.get(file_path, [file_path])
                        if file_path in rset:
                            rset.difference_update(targets)
                        else:
                            rset.update(targets)
                        self.last_clicked_row = cur_row
                    self.sig_selection_state_changed.emit()
                    self.viewport().update()
                    event.accept()
                    return

                if not self.delegate.is_remove_mode and not self.delegate.is_trash_view:
                    rel_x = event.pos().x() - card_vp_rect.left()
                    rel_y = event.pos().y() - card_vp_rect.top()
                    if (rel_x >= card_vp_rect.width() - 36) and rel_y <= 36:
                        if file_path in self.delegate.hidden_set:
                            self.delegate.hidden_set.remove(file_path)
                        else:
                            self.delegate.hidden_set.add(file_path)
                        self.sig_selection_state_changed.emit()
                        self.viewport().update()
                        event.accept()
                        return

                self.last_clicked_row = cur_row
                self.setCurrentIndex(self._model.index(cur_row, 0))
                event.accept()
                return

        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent):
        if event.button() == Qt.LeftButton:
            kind, val, _ = self._hit_test(event.pos())
            if kind == "card" and self._model is not None:
                self.doubleClicked.emit(self._model.index(val, 0))
                event.accept()
                return
            elif kind == "header":
                self._toggle_group_collapsed(val["key"])
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event: QKeyEvent):
        key = event.key()
        if self._model is None:
            return

        # 焦点停在 Win11 分组标题行时，严格匹配截图交互：← 折叠组，→ 展开组
        if self._focused_header_key is not None and self.groups:
            g_keys = [g["key"] for g in self.groups]
            if self._focused_header_key in g_keys:
                gi = g_keys.index(self._focused_header_key)
                if key == Qt.Key_Left:
                    if self._focused_header_key not in self.collapsed_groups:
                        self.collapsed_groups.add(self._focused_header_key)
                        self._relayout()
                    event.accept()
                    return
                elif key in (Qt.Key_Right, Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
                    if self._focused_header_key in self.collapsed_groups:
                        self.collapsed_groups.remove(self._focused_header_key)
                        self._relayout()
                    elif key == Qt.Key_Right and self.groups[gi].get("rows"):
                        r0 = self.groups[gi]["rows"][0]
                        self._focused_header_key = None
                        idx0 = self._model.index(r0, 0)
                        self.setCurrentIndex(idx0)
                        self.scrollTo(idx0)
                    event.accept()
                    return
                elif key == Qt.Key_Down:
                    g = self.groups[gi]
                    if g["key"] not in self.collapsed_groups and g.get("rows"):
                        r0 = g["rows"][0]
                        self._focused_header_key = None
                        idx0 = self._model.index(r0, 0)
                        self.setCurrentIndex(idx0)
                        self.scrollTo(idx0)
                    elif gi + 1 < len(self.groups):
                        self._focused_header_key = self.groups[gi + 1]["key"]
                        self.viewport().update()
                    event.accept()
                    return
                elif key == Qt.Key_Up:
                    if gi > 0:
                        self._focused_header_key = self.groups[gi - 1]["key"]
                        self.viewport().update()
                    event.accept()
                    return

        cur_idx = self.currentIndex()
        cur_row = cur_idx.row() if cur_idx.isValid() else -1

        if key == Qt.Key_E and cur_row >= 0 and not self.delegate.is_trash_view:
            fp, _ = self._model.get_item(cur_row)
            vr = self.visualRect(cur_idx)
            gpos = self.viewport().mapToGlobal(vr.bottomLeft() if vr.isValid() else self.viewport().rect().center())
            self.sig_tag_popup_requested.emit(fp, gpos)
            event.accept()
            return

        if key in (Qt.Key_Return, Qt.Key_Enter) and cur_row >= 0:
            self.doubleClicked.emit(cur_idx)
            event.accept()
            return

        # Ctrl+← 折叠所在分组，Ctrl+→ 展开
        if (event.modifiers() & Qt.ControlModifier) and cur_row >= 0 and self.groups:
            gk = self._row_to_group_key.get(cur_row)
            if gk:
                if key == Qt.Key_Left:
                    self.collapsed_groups.add(gk)
                    self._focused_header_key = gk
                    self._relayout()
                    event.accept()
                    return
                elif key == Qt.Key_Right and gk in self.collapsed_groups:
                    self.collapsed_groups.remove(gk)
                    self._relayout()
                    event.accept()
                    return

        # 方向键在可见卡片之间顺滑漫游
        if key in (Qt.Key_Left, Qt.Key_Right, Qt.Key_Up, Qt.Key_Down) and self._card_layouts:
            vis_rows = [r for r, _ in self._card_layouts]
            if cur_row not in self._row_to_rect:
                nxt = vis_rows[0]
            else:
                pos_in_vis = vis_rows.index(cur_row)
                if key == Qt.Key_Left:
                    nxt = vis_rows[max(0, pos_in_vis - 1)]
                elif key == Qt.Key_Right:
                    nxt = vis_rows[min(len(vis_rows) - 1, pos_in_vis + 1)]
                else:
                    cur_c = self._row_to_rect[cur_row].center()
                    dir_y = -1 if key == Qt.Key_Up else 1
                    cands = [
                        (r, rect) for r, rect in self._card_layouts
                        if (rect.center().y() - cur_c.y()) * dir_y > 10
                    ]
                    if cands:
                        # 找最近的一排里横向距离最近的卡片
                        target_y = min(cands, key=lambda x: abs(x[1].center().y() - cur_c.y()))[1].center().y()
                        same_band = [x for x in cands if abs(x[1].center().y() - target_y) < 12]
                        nxt = min(same_band, key=lambda x: abs(x[1].center().x() - cur_c.x()))[0]
                    else:
                        nxt = cur_row
            n_idx = self._model.index(nxt, 0)
            self.setCurrentIndex(n_idx)
            self.scrollTo(n_idx)
            event.accept()
            return

        super().keyPressEvent(event)


# ==============================================================================
# P0.3 极客暗房工坊组件
# ==============================================================================
class DarkroomPageWidget(QWidget):
    sig_toggle_cinema_fullscreen = Signal()
    sig_selection_changed = Signal(str, int, int)
    sig_viewer_active = Signal(bool)
    sig_return_to_gallery = Signal()  # 【新增】返回画廊主相册物理信号

    def __init__(self, parent=None):
        super().__init__(parent)
        self.all_darkroom_photos = []
        self.trash_photos = []          # 核心：暗房专属废片篓池
        self.visible_photos = []
        self.is_viewing_trash = False   # 是否正处于废片篓视图
        self.model = PhotoListModel()
        self.p02_source_dir = ""
        self.export_worker = None
        self._dark_burst_gen_id = 0
        self._dark_burst_worker = None
        self._dark_burst_dlg = None
        self._retired_dark_burst_workers = set()
        self.tag_defs: list[dict] = []       # [{"name": str, "color": str}]，顺序即权重优先级
        self.photo_tags: dict[str, list[str]] = {}
        self.dark_sort_mode = "default"      # "default" | "tag" | "picked" | "unpicked"

        settings = QSettings("AnicropGeeks", "AnicropStudio")
        self.cull_mode = settings.value("darkroom_cull_mode", "reject")
        self._load_tag_defs_from_settings()

        # 缩略图 ↔ 全图共享元素过渡
        self._viewer_opened_from_thumbnail = False
        self._photo_zoom_transition = None

        self._init_ui()

    def _init_ui(self):
        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        self.stack = QStackedWidget()

        # 1. 大图检视器预先实例化（供顶部面板挂载控件）
        self.photo_viewer = SinglePhotoViewer(self, is_darkroom=True, cull_mode=self.cull_mode)
        self.photo_viewer.sig_back_to_gallery.connect(self._on_viewer_back)
        self.photo_viewer.sig_async_photo_ready.connect(self._on_darkroom_async_photo_ready)
        self.photo_viewer.sig_toggle_cinema_fullscreen.connect(self.sig_toggle_cinema_fullscreen)
        self.photo_viewer.sig_toggle_mark_requested.connect(self._on_viewer_toggle_hide)
        self.photo_viewer.sig_filter_mode_toggled.connect(self._on_viewer_filter_mode_toggled)
        self.photo_viewer.sig_photo_changed.connect(self.sig_selection_changed)
        self.photo_viewer.sig_rating_requested.connect(self._on_viewer_rating_requested)
        self.photo_viewer.sig_restore_trash_requested.connect(self._on_viewer_restore_trash)
        self.photo_viewer.sig_delete_perm_requested.connect(self._on_viewer_delete_perm)
        self.photo_viewer.sig_throw_trash_requested.connect(self._on_viewer_throw_trash)
        self.photo_viewer.sig_tag_popup_requested.connect(self._on_viewer_tag_popup_requested)
        self.photo_viewer.sig_photo_changed.connect(self._sync_viewer_tag_badge)

        # 2. 暗房独立全宽顶部面板（支持画廊/大图双模式平滑切换）
        self.header_widget = QFrame()
        self.header_widget.setObjectName("DarkroomToolbar")
        self.header_widget.setStyleSheet("""
            QFrame#DarkroomToolbar {
                background-color: #141418;
                border-bottom: 1px solid #27272f;
                padding: 4px 6px;
            }
        """)
        h_vlayout = QVBoxLayout(self.header_widget)
        h_vlayout.setContentsMargins(6, 4, 6, 4)
        h_vlayout.setSpacing(0)

        # ---------------- 模式 A: 暗房画廊模式顶栏 ----------------
        self.gallery_bar = QWidget()
        b_layout = QHBoxLayout(self.gallery_bar)
        b_layout.setContentsMargins(0, 0, 0, 0)
        b_layout.setSpacing(8)

        # 【核心新增】一键返回画廊主相册物理按键，打通操作心流
        self.btn_back_to_album = QPushButton("← 返回画廊相册")
        self.btn_back_to_album.setStyleSheet("""
            QPushButton {
                background-color: #27272a;
                border: 1px solid #3f3f46;
                border-radius: 4px;
                padding: 4px 12px;
                font-weight: bold;
                color: #38bdf8;
            }
            QPushButton:hover {
                background-color: #3f3f46;
                color: #ffffff;
            }
        """)
        self.btn_back_to_album.setToolTip("返回漫展画廊初筛相册")
        self.btn_back_to_album.clicked.connect(self.sig_return_to_gallery.emit)
        b_layout.addWidget(self.btn_back_to_album)

        self.btn_remove_mode = QPushButton("🗑️ 批量移入废片篓")
        self.btn_burst_group = QPushButton("📦 连拍分组")
        self.btn_burst_group.setCheckable(True)
        self.btn_burst_group.setChecked(False)
        self.btn_burst_group.setToolTip("默认关闭；仅在手动开启后按快门连拍聚类叠放，右击堆叠卡片可炸开铺满屏幕")
        self.btn_burst_group.setStyleSheet("QPushButton { background-color: #27272a; border: 1px solid #3f3f46; border-radius: 4px; padding: 4px 10px; font-weight: bold; } QPushButton:checked { background-color: #0c4a6e; border-color: #38bdf8; color: #38bdf8; } QPushButton:hover { background-color: #3f3f46; }")
        self.btn_burst_group.toggled.connect(self._on_burst_group_toggled)
        b_layout.addWidget(self.btn_burst_group)

        self.btn_tag_mode = QPushButton("🏷️ 标签分类")
        self.btn_tag_mode.setCheckable(True)
        self.btn_tag_mode.setChecked(False)
        self.btn_tag_mode.setToolTip("默认关闭；高出片率时点亮按自定义标签 Win11 折叠分组，选中图或大图按 E 随时打标")
        self.btn_tag_mode.setStyleSheet("QPushButton { background-color: #27272a; border: 1px solid #3f3f46; border-radius: 4px; padding: 4px 10px; font-weight: bold; } QPushButton:checked { background-color: #0c4a6e; border-color: #38bdf8; color: #38bdf8; } QPushButton:hover { background-color: #3f3f46; }")
        self.btn_tag_mode.toggled.connect(self._on_tag_mode_toggled)
        b_layout.addWidget(self.btn_tag_mode)

        self.combo_dark_sort = QComboBox()
        self.combo_dark_sort.setMinimumWidth(116)
        self.combo_dark_sort.addItem("排序: 默认", "default")
        self.combo_dark_sort.addItem("🏷️ 按标签分组", "tag")
        self.combo_dark_sort.addItem("★ 已选择优先", "picked")
        self.combo_dark_sort.addItem("○ 未选择优先", "unpicked")
        self.combo_dark_sort.currentIndexChanged.connect(self._on_dark_sort_changed)
        b_layout.addWidget(self.combo_dark_sort)

        self.btn_manage_tags = QPushButton("⚙️ 管理标签")
        self.btn_manage_tags.setVisible(False)
        self.btn_manage_tags.setStyleSheet("QPushButton { background-color: #27272a; border: 1px solid #3f3f46; border-radius: 4px; padding: 4px 10px; font-weight: bold; color: #e4e4e7; } QPushButton:hover { border-color: #38bdf8; color: #38bdf8; }")
        self.btn_manage_tags.clicked.connect(self._on_manage_tags_clicked)
        b_layout.addWidget(self.btn_manage_tags)

        self.btn_remove_mode.setStyleSheet("font-weight: bold; padding: 4px 10px;")
        self.btn_remove_mode.clicked.connect(self._toggle_remove_mode)
        b_layout.addWidget(self.btn_remove_mode)

        # 核心入口：废片篓切换按钮
        self.btn_toggle_trash = QPushButton("🗑️ 废片篓 (0)")
        self.btn_toggle_trash.setStyleSheet("QPushButton { background-color: #18181c; border: 1px solid #3f3f46; border-radius: 4px; font-weight: bold; padding: 4px 12px; color: #a1a1aa; } QPushButton:hover { border-color: #ef4444; color: #f87171; }")
        self.btn_toggle_trash.clicked.connect(self._toggle_trash_view)
        b_layout.addWidget(self.btn_toggle_trash)

        self.btn_clear_entire_darkroom = QPushButton("🧨 一键清空暗房")
        self.btn_clear_entire_darkroom.setStyleSheet("QPushButton { background-color: #18181c; border: 1px solid #7f1d1d; border-radius: 4px; font-weight: bold; padding: 4px 10px; color: #f87171; } QPushButton:hover { background-color: #7f1d1d; color: #ffffff; }")
        self.btn_clear_entire_darkroom.setToolTip("彻底清空暗房中的所有照片以及废片篓中的全部记录（不影响硬盘原始文件）")
        self.btn_clear_entire_darkroom.clicked.connect(self._on_clear_entire_darkroom_clicked)
        b_layout.addWidget(self.btn_clear_entire_darkroom)

        # 废片篓视图专属动作按钮
        self.btn_restore_all_trash = QPushButton("↩️ 全部恢复到暗房")
        self.btn_restore_all_trash.setStyleSheet("QPushButton { background-color: #064e3b; border: 1px solid #10b981; border-radius: 4px; font-weight: bold; padding: 4px 12px; color: #ffffff; } QPushButton:hover { background-color: #047857; }")
        self.btn_restore_all_trash.setVisible(False)
        self.btn_restore_all_trash.clicked.connect(self._restore_all_from_trash)
        b_layout.addWidget(self.btn_restore_all_trash)

        self.btn_clear_darkroom = QPushButton("🧨 彻底清空废片篓")
        self.btn_clear_darkroom.setStyleSheet("QPushButton { background-color: transparent; border: 1px solid #ef4444; border-radius: 4px; font-weight: bold; padding: 4px 10px; color: #ef4444; } QPushButton:hover { background-color: #7f1d1d; color: #ffffff; }")
        self.btn_clear_darkroom.setVisible(False)
        self.btn_clear_darkroom.clicked.connect(self._on_clear_darkroom)
        b_layout.addWidget(self.btn_clear_darkroom)

        cb_text = "显示未选中的照片 (变暗)" if self.cull_mode == "pick" else "显示隐藏的照片 (变暗)"
        self.cb_show_hidden = QCheckBox(cb_text)
        self.cb_show_hidden.setChecked(True)
        self.cb_show_hidden.setStyleSheet("font-weight: bold; color: #38bdf8;")
        self.cb_show_hidden.toggled.connect(self._on_toggle_show_hidden)
        b_layout.addWidget(self.cb_show_hidden)

        b_layout.addStretch()

        self.lbl_dark_stats = QLabel("暗房收录: 0 张")
        self.lbl_dark_stats.setStyleSheet("color: #a1a1aa; font-weight: bold;")
        b_layout.addWidget(self.lbl_dark_stats)

        h_vlayout.addWidget(self.gallery_bar)

        # ---------------- 模式 B: 暗房大图检视器专属顶栏 (36px 极客细轨) ----------------
        self.viewer_bar = QWidget()
        self.viewer_bar.setVisible(False)
        self.viewer_bar.setFixedHeight(36)
        self.viewer_layout = QHBoxLayout(self.viewer_bar)
        self.viewer_layout.setContentsMargins(0, 0, 6, 0)
        self.viewer_layout.setSpacing(0)

        # 左侧：正方形撑满高度的物理返回按键 "<"
        self.viewer_layout.addWidget(self.photo_viewer.btn_back)
        self.viewer_layout.addStretch(1)

        # 文件名独立挂载到顶栏父容器，由 _relayout_overlays 按照片视口中轴线绝对居中
        self.photo_viewer.lbl_filename.setParent(self.viewer_bar)

        # 右侧：满血接回胶囊工具组 (特写 / 对焦 / 对比 / 同步 / 锁视口 / 构图 / 裁切 / 锁瞳徽标)
        tool_capsule = QFrame()
        tool_capsule.setStyleSheet("QFrame { background-color: #18181c; border: 1px solid #2e2e36; border-radius: 3px; }")
        tool_capsule_l = QHBoxLayout(tool_capsule)
        tool_capsule_l.setContentsMargins(2, 2, 2, 2)
        tool_capsule_l.setSpacing(3)
        tool_capsule_l.addWidget(self.photo_viewer.btn_burst_scope)
        tool_capsule_l.addWidget(self.photo_viewer.btn_eye_zoom)
        tool_capsule_l.addWidget(self.photo_viewer.btn_af_toggle)
        tool_capsule_l.addWidget(self.photo_viewer.btn_lock_viewport)
        tool_capsule_l.addWidget(self.photo_viewer.btn_compare)
        tool_capsule_l.addWidget(self.photo_viewer.btn_compare_sync)
        tool_capsule_l.addWidget(self.photo_viewer.btn_grid_toggle)
        tool_capsule_l.addWidget(self.photo_viewer.btn_crop_toggle)
        tool_capsule_l.addWidget(self.photo_viewer.btn_crop_preview)
        tool_capsule_l.addWidget(self.photo_viewer.combo_crop_ratio)
        tool_capsule_l.addWidget(self.photo_viewer.lbl_crop_live_ratio)
        tool_capsule_l.addWidget(self.photo_viewer.lbl_target_badge)
        self.viewer_layout.addWidget(tool_capsule)

        h_vlayout.addWidget(self.viewer_bar)

        # 3. 暗房网格画廊容器
        self.dark_container = QWidget()
        layout = QVBoxLayout(self.dark_container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self.gallery = DarkroomGroupedGalleryView(self, cull_mode=self.cull_mode)
        self.gallery.setModel(self.model)
        self.gallery.doubleClicked.connect(self._on_item_double_clicked)
        self.gallery.selectionModel().currentChanged.connect(self._on_current_changed)
        self.gallery.sig_zoom_requested.connect(self._on_grid_zoom_step)
        self.gallery.sig_selection_state_changed.connect(self._refresh_darkroom_view)
        self.gallery.sig_card_badge_clicked.connect(self._on_badge_clicked)
        self.gallery.sig_burst_right_clicked.connect(self._on_darkroom_burst_right_clicked)
        self.gallery.sig_tag_popup_requested.connect(self._open_tag_popup_for_photo)
        self._sync_delegate_tags()
        layout.addWidget(self.gallery, stretch=1)

        bottom_bar = QFrame()
        bottom_bar.setStyleSheet("background-color: #18181b; border-radius: 6px; border: 1px solid #27272a;")
        bot_layout = QHBoxLayout(bottom_bar)
        bot_layout.setContentsMargins(12, 4, 12, 4)

        if self.cull_mode == "pick":
            hint_str = (
                "💡 暗片挑好片：双击进大图；点击右上角【＋/★】点亮好片；【Ctrl+滚轮】缩放缩略图；批量移出时【Shift+单击】范围连选"
            )
        else:
            hint_str = (
                "💡 亮片踢废片：双击进大图；点击右上角【👁/✕】隐藏废片；【Ctrl+滚轮】缩放缩略图；批量移出时【Shift+单击】范围连选"
            )

        lbl_hint = QLabel(hint_str)
        lbl_hint.setMinimumWidth(0)
        lbl_hint.setStyleSheet("color: #71717a; font-size: 11px;")
        bot_layout.addWidget(lbl_hint)

        bot_layout.addStretch()

        self.btn_trash_unpicked = QPushButton("🗑️ 未选中图片全部移入废片篓")
        self.btn_trash_unpicked.setStyleSheet("QPushButton { background-color: #7f1d1d; border: 1px solid #ef4444; color: #ffffff; font-weight: bold; font-size: 12px; border-radius: 6px; padding: 6px 16px; } QPushButton:hover { background-color: #991b1b; }")
        self.btn_trash_unpicked.setToolTip("将当前所有未被选中的照片（灰暗状态）一键全部扔进废片篓")
        self.btn_trash_unpicked.setVisible(False)
        self.btn_trash_unpicked.clicked.connect(self._on_trash_all_unpicked_clicked)
        bot_layout.addWidget(self.btn_trash_unpicked)

        self.btn_export = QPushButton("📤 一键导出交付 (自动生成三大件)")
        self.btn_export.setStyleSheet("QPushButton { background-color: #0284c7; color: white; font-weight: bold; font-size: 13px; border: none; border-radius: 6px; padding: 6px 20px; } QPushButton:hover { background-color: #0369a1; }")
        self.btn_export.clicked.connect(self._on_export_clicked)
        bot_layout.addWidget(self.btn_export)

        bot_layout.addStretch()

        self.lbl_slider_val = QLabel("缩略图: 100%", bottom_bar)
        self.lbl_slider_val.setStyleSheet("color: #38bdf8; font-weight: bold; font-size: 12px;")
        bot_layout.addWidget(self.lbl_slider_val)

        self.slider_grid_size = QSlider(Qt.Horizontal, bottom_bar)
        self.slider_grid_size.setRange(130, 420)
        self.slider_grid_size.setValue(220)
        self.slider_grid_size.setFixedWidth(140)
        self.slider_grid_size.valueChanged.connect(self._on_grid_slider_changed)
        bot_layout.addWidget(self.slider_grid_size)

        layout.addWidget(bottom_bar)
        self.stack.addWidget(self.dark_container)
        self.stack.addWidget(self.photo_viewer)

        root_layout.addWidget(self.stack)

    def _cancel_darkroom_burst_worker(self):
        self._dark_burst_gen_id += 1
        old_w = self._dark_burst_worker
        self._dark_burst_worker = None
        if old_w is not None and old_w.isRunning():
            self._retired_dark_burst_workers.add(old_w)
            old_w.finished.connect(lambda w=old_w: self._retired_dark_burst_workers.discard(w))
            old_w.cancel()

        old_dlg = self._dark_burst_dlg
        self._dark_burst_dlg = None
        if old_dlg is not None:
            try:
                old_dlg.close()
            except Exception:
                pass

        win = self.window()
        if hasattr(win, "indicator") and win.indicator:
            win.indicator.set_busy(False)
            win.indicator.set_progress(0.0)

    def _on_burst_group_toggled(self, checked: bool):
        if not checked:
            self._cancel_darkroom_burst_worker()
            self.gallery.delegate.burst_groups = {}
        self._refresh_darkroom_view()

    def load_from_gallery(self, selected_paths: list, thumb_cache: dict, source_dir: str):
        self._cancel_darkroom_burst_worker()
        self.btn_burst_group.blockSignals(True)
        self.btn_burst_group.setChecked(False)
        self.btn_burst_group.blockSignals(False)
        self.gallery.delegate.burst_groups = {}

        existing_set = set(self.all_darkroom_photos)
        new_photos = [p for p in selected_paths if p not in existing_set]
        self.all_darkroom_photos = list(self.all_darkroom_photos) + new_photos
        self.p02_source_dir = source_dir
        self.gallery.delegate.thumb_cache.update(thumb_cache)
        win = self.window()
        album_ratings = win.page_album.ratings if (win is not None and hasattr(win, "page_album")) else {}
        for p in new_photos:
            if p in album_ratings:
                self.gallery.delegate.ratings[p] = album_ratings[p]
            elif not is_raw_file(p):
                self.gallery.delegate.ratings[p] = parse_photo_rating(p)
            else:
                self.gallery.delegate.ratings[p] = 0
            if self.cull_mode == "pick":
                self.gallery.delegate.hidden_set.add(p)

        self._refresh_darkroom_view()

    def _toggle_trash_view(self):
        """在暗房选片区与废片篓回收站之间无缝切换"""
        self.is_viewing_trash = not self.is_viewing_trash
        self.gallery.delegate.is_trash_view = self.is_viewing_trash

        if self.is_viewing_trash:
            self.btn_back_to_album.setVisible(False)
            self.btn_remove_mode.setVisible(False)
            self.cb_show_hidden.setVisible(False)
            if hasattr(self, "btn_trash_unpicked"):
                self.btn_trash_unpicked.setVisible(False)
            self.btn_restore_all_trash.setVisible(len(self.trash_photos) > 0)
            self.btn_clear_darkroom.setVisible(len(self.trash_photos) > 0)
            self.btn_clear_darkroom.setText("🧨 彻底清空废片篓")
            self.btn_toggle_trash.setText("🧪 返回暗房选片区")
            self.btn_toggle_trash.setStyleSheet("QPushButton { background-color: #0284c7; border: 1px solid #38bdf8; border-radius: 4px; font-weight: bold; padding: 4px 12px; color: #ffffff; }")
            self.btn_export.setEnabled(False)
        else:
            self.btn_back_to_album.setVisible(True)
            self.btn_remove_mode.setVisible(True)
            self.cb_show_hidden.setVisible(True)
            self.btn_restore_all_trash.setVisible(False)
            self.btn_clear_darkroom.setVisible(False)
            self.btn_toggle_trash.setStyleSheet("QPushButton { background-color: #18181c; border: 1px solid #3f3f46; border-radius: 4px; font-weight: bold; padding: 4px 12px; color: #a1a1aa; } QPushButton:hover { border-color: #ef4444; color: #f87171; }")
            self.btn_export.setEnabled(True)

        self._refresh_darkroom_view()

    def _toggle_remove_mode(self):
        delegate = self.gallery.delegate
        delegate.is_remove_mode = not delegate.is_remove_mode
        if delegate.is_remove_mode:
            delegate.remove_set.clear()
            self.btn_remove_mode.setText("✕ 确认丢入废片篓")
            self.btn_remove_mode.setStyleSheet("background-color: #7f1d1d; color: white; font-weight: bold; padding: 4px 10px;")
            if hasattr(self, "btn_trash_unpicked"):
                self.btn_trash_unpicked.setVisible(not self.is_viewing_trash)
        else:
            self.btn_remove_mode.setText("🗑️ 批量移入废片篓")
            self.btn_remove_mode.setStyleSheet("font-weight: bold; padding: 4px 10px;")
            if hasattr(self, "btn_trash_unpicked"):
                self.btn_trash_unpicked.setVisible(False)
            if delegate.remove_set:
                doomed = list(delegate.remove_set)
                self._throw_to_trash(doomed)
                delegate.remove_set.clear()
                self.gallery.last_clicked_row = -1
        self.gallery.viewport().update()

    def _on_trash_all_unpicked_clicked(self):
        delegate = self.gallery.delegate
        unpicked = [p for p in self.all_darkroom_photos if p in delegate.hidden_set]
        if not unpicked:
            QMessageBox.information(self, "提示", "当前没有未选中的照片！")
            return
        ret = QMessageBox.question(
            self, "确认全部移入废片篓",
            f"当前暗房共有 {len(unpicked)} 张未选中的照片（灰暗状态）。\n\n确认将它们全部移入废片篓？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if ret == QMessageBox.Yes:
            self._throw_to_trash(unpicked)
            if delegate.is_remove_mode:
                self._toggle_remove_mode()

    def _on_clear_entire_darkroom_clicked(self):
        tot_all = len(self.all_darkroom_photos)
        tot_trash = len(self.trash_photos)
        if tot_all == 0 and tot_trash == 0:
            QMessageBox.information(self, "提示", "暗房与废片篓当前为空，无需清空。")
            return
        ret = QMessageBox.question(
            self, "确认一键清空暗房",
            f"将彻底清空当前暗房全部记录：\n"
            f"• 暗房选片区: {tot_all} 张照片\n"
            f"• 废片篓回收区: {tot_trash} 张废片\n"
            f"（不会删除硬盘上的原始文件）\n\n确认全部清空？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if ret == QMessageBox.Yes:
            self.trash_photos.clear()
            self._clear_darkroom_all()
            if self.is_viewing_trash:
                self._toggle_trash_view()
            else:
                self._refresh_darkroom_view()

    def _throw_to_trash(self, photo_paths: list):
        """将照片移出暗房，收入废片篓"""
        doomed_set = set(photo_paths)
        self.all_darkroom_photos = [p for p in self.all_darkroom_photos if p not in doomed_set]
        self.gallery.delegate.hidden_set -= doomed_set
        for p in photo_paths:
            if p not in self.trash_photos:
                self.trash_photos.append(p)
        self._refresh_darkroom_view()

    def _restore_from_trash(self, photo_paths: list):
        """从废片篓恢复照片回暗房（核心：恢复后状态严格为未选上，进入待审池）"""
        restore_set = set(photo_paths)
        self.trash_photos = [p for p in self.trash_photos if p not in restore_set]
        for p in photo_paths:
            if p not in self.all_darkroom_photos:
                self.all_darkroom_photos.append(p)
            # 铁律：恢复回来的照片严格归入未选中/压暗状态，绝不直接算成好片
            self.gallery.delegate.hidden_set.add(p)
        self._refresh_darkroom_view()

    def _delete_perm_from_trash(self, photo_paths: list):
        """在废片篓内彻底移除（仅移出本软件暗房记录，绝不删物理硬盘原片）"""
        del_set = set(photo_paths)
        self.trash_photos = [p for p in self.trash_photos if p not in del_set]
        self._refresh_darkroom_view()

    def _restore_all_from_trash(self):
        """一键把废片篓所有照片全部恢复"""
        if not self.trash_photos:
            return
        self._restore_from_trash(list(self.trash_photos))
        self._toggle_trash_view()

    def _on_viewer_throw_trash(self, file_path: str):
        """大图模式下一键丢进废片篓，并无缝切到下一张"""
        if file_path in self.all_darkroom_photos:
            cur_idx = self.photo_viewer.current_index
            self._throw_to_trash([file_path])
            # 刷新大图上下文，无缝跳到下一张
            active_list = list(self.all_darkroom_photos)
            if active_list:
                next_idx = min(cur_idx, len(active_list) - 1)
                next_path = active_list[next_idx]
                is_marked = next_path in self.gallery.delegate.hidden_set
                self.photo_viewer.load_context(next_idx, active_list, thumb_cache=self.gallery.delegate.thumb_cache, is_marked=is_marked)
            else:
                self.photo_viewer._on_back_clicked()

    def _on_viewer_restore_trash(self, file_path: str):
        """大图模式下直接把废片恢复到暗房（未选中状态），并无缝滑到下一张废片"""
        cur_idx = self.photo_viewer.current_index
        self._restore_from_trash([file_path])
        active_list = list(self.trash_photos)
        if active_list:
            next_idx = min(cur_idx, len(active_list) - 1)
            self.photo_viewer.load_context(next_idx, active_list, thumb_cache=self.gallery.delegate.thumb_cache, is_trash_view=True)
        else:
            self.photo_viewer._on_back_clicked()

    def _on_viewer_delete_perm(self, file_path: str):
        """大图模式下彻底粉碎移除废片记录，并滑到下一张"""
        cur_idx = self.photo_viewer.current_index
        self._delete_perm_from_trash([file_path])
        active_list = list(self.trash_photos)
        if active_list:
            next_idx = min(cur_idx, len(active_list) - 1)
            self.photo_viewer.load_context(next_idx, active_list, thumb_cache=self.gallery.delegate.thumb_cache, is_trash_view=True)
        else:
            self.photo_viewer._on_back_clicked()

    def _on_clear_darkroom(self):
        if not self.trash_photos:
            return
        total = len(self.trash_photos)
        ret = QMessageBox.question(
            self, "确认清空废片篓",
            f"将永久清空暗房废片篓中的全部 {total} 张照片记录（不影响硬盘上的原始文件）。\n\n清空后将无法从废片篓恢复，确认清空？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if ret == QMessageBox.Yes:
            self.trash_photos.clear()
            self._refresh_darkroom_view()

    def _on_badge_clicked(self, file_path: str, action: str):
        if action == "restore_from_trash":
            self._restore_from_trash([file_path])
        elif action == "delete_perm":
            self._delete_perm_from_trash([file_path])
        elif action == "remove":
            self._throw_to_trash([file_path])

    def _on_toggle_show_hidden(self):
        self._refresh_darkroom_view()

    def _refresh_darkroom_view(self):
        delegate = self.gallery.delegate
        trash_cnt = len(self.trash_photos)
        
        # 实时刷新废片篓徽标统计与高亮颜色
        if not self.is_viewing_trash:
            self.btn_toggle_trash.setText(f"🗑️ 废片篓 ({trash_cnt})")
            if trash_cnt > 0:
                self.btn_toggle_trash.setStyleSheet("QPushButton { background-color: #27272a; border: 1px solid #ef4444; border-radius: 4px; font-weight: bold; padding: 4px 12px; color: #f87171; } QPushButton:hover { background-color: #7f1d1d; color: #ffffff; }")
            else:
                self.btn_toggle_trash.setStyleSheet("QPushButton { background-color: #18181c; border: 1px solid #3f3f46; border-radius: 4px; font-weight: bold; padding: 4px 12px; color: #a1a1aa; } QPushButton:hover { border-color: #ef4444; color: #f87171; }")

        self._sync_delegate_tags()

        # 核心：根据当前是选片区还是废片篓，渲染对应列表
        if self.is_viewing_trash:
            self.visible_photos = list(self.trash_photos)
            self.gallery.set_groups([])
            self.model.set_photos(self.visible_photos)
            self.lbl_dark_stats.setText(f"🗑️ 暗房废片篓: 共 {trash_cnt} 张废片 (点击「↩ 恢复」可捞回暗房)")
            self.btn_restore_all_trash.setVisible(trash_cnt > 0)
            self.btn_clear_darkroom.setVisible(trash_cnt > 0)
        else:
            show_hidden = self.cb_show_hidden.isChecked()
            active_pool = list(self.all_darkroom_photos) if show_hidden else [p for p in self.all_darkroom_photos if p not in delegate.hidden_set]

            if hasattr(self, "btn_burst_group") and self.btn_burst_group.isChecked():
                if need_burst_async(active_pool):
                    delegate.burst_groups = {}
                    display_photos = active_pool
                    self._start_darkroom_burst_async(active_pool)
                else:
                    display_photos, burst_map = group_burst_photos(
                        active_pool, delegate.thumb_cache,
                        hidden_set=delegate.hidden_set,
                        cull_mode=self.cull_mode
                    )
                    delegate.burst_groups = burst_map
            else:
                display_photos = active_pool
                delegate.burst_groups = {}

            display_photos, group_defs = self._build_darkroom_sorted_groups(display_photos)
            self.visible_photos = display_photos
            self.model.set_photos(self.visible_photos)
            self.gallery.set_groups(group_defs)
            total_count = len(self.all_darkroom_photos)
            hidden_count = len(delegate.hidden_set)
            active_count = total_count - hidden_count
            jpg_cnt = sum(1 for p in self.all_darkroom_photos if not is_raw_file(p))
            raw_cnt = sum(1 for p in self.all_darkroom_photos if is_raw_file(p))
            fmt_detail = f"[{jpg_cnt} JPG, {raw_cnt} RAW]" if (jpg_cnt and raw_cnt) else (f"[{raw_cnt} RAW]" if raw_cnt else f"[{jpg_cnt} JPG]")

            if self.cull_mode == "pick":
                self.lbl_dark_stats.setText(f"暗房: {total_count} 张 {fmt_detail} (★已选 {active_count} | 待挑选 {hidden_count}) | 🗑️ 废片篓: {trash_cnt} 张")
            else:
                self.lbl_dark_stats.setText(f"暗房: {total_count} 张 {fmt_detail} (保留 {active_count} | 隐藏 {hidden_count}) | 🗑️ 废片篓: {trash_cnt} 张")

            if delegate.is_remove_mode:
                cnt = len(delegate.remove_set)
                self.btn_remove_mode.setText(f"✕ 确认丢入废片篓 ({cnt})" if cnt > 0 else "✕ 确认丢入废片篓")

        if hasattr(self, "photo_viewer"):
            self.photo_viewer.set_darkroom_stats(self.lbl_dark_stats.text())

        self.gallery.viewport().update()
        self._save_session()

    def _start_darkroom_burst_async(self, active_pool: list):
        self._cancel_darkroom_burst_worker()
        cur_gen = self._dark_burst_gen_id

        delegate = self.gallery.delegate
        qimg_cache = {}
        for p in active_pool:
            pix = delegate.thumb_cache.get(p)
            if pix is not None and not pix.isNull():
                qimg_cache[p] = pix.toImage()

        dlg = QDialog(self)
        dlg.setWindowTitle("📦 暗房连拍智能分组中...")
        dlg.setFixedSize(440, 130)
        dlg.setStyleSheet("""
            QDialog { background-color: #141418; color: #e4e4e7; }
            QLabel { color: #e4e4e7; font-size: 12px; }
            QProgressBar {
                background-color: #1f1f24; border: 1px solid #3f3f46; border-radius: 5px;
                text-align: center; color: #f4f4f5; font-weight: bold; height: 18px;
            }
            QProgressBar::chunk { background-color: #0284c7; border-radius: 4px; }
            QPushButton { background-color: #7f1d1d; color: #fff; border: none; border-radius: 4px; padding: 4px 12px; font-weight: bold; }
        """)
        pv = QVBoxLayout(dlg)
        lbl_st = QLabel("正在分析暗房照片连拍序列...")
        pv.addWidget(lbl_st)
        pbar = QProgressBar()
        pbar.setValue(0)
        pv.addWidget(pbar)
        h_btn = QHBoxLayout()
        h_btn.addStretch()
        btn_cancel = QPushButton("取消")
        h_btn.addWidget(btn_cancel)
        pv.addLayout(h_btn)

        win = self.window()
        if hasattr(win, "indicator") and win.indicator:
            win.indicator.set_busy(True)
            win.indicator.set_progress(0.0)

        worker = BurstGroupWorker(
            active_pool, qimg_cache,
            hidden_set=delegate.hidden_set,
            cull_mode=self.cull_mode,
        )
        self._dark_burst_worker = worker
        self._dark_burst_dlg = dlg

        def _abort_by_user():
            self.btn_burst_group.blockSignals(True)
            self.btn_burst_group.setChecked(False)
            self.btn_burst_group.blockSignals(False)
            delegate.burst_groups = {}
            self._cancel_darkroom_burst_worker()

        btn_cancel.clicked.connect(_abort_by_user)
        dlg.rejected.connect(_abort_by_user)

        def _on_prog(cur: int, tot: int, msg: str, gid=cur_gen):
            if gid != self._dark_burst_gen_id:
                return
            pct = int((cur / tot) * 100) if tot > 0 else 100
            pbar.setValue(pct)
            lbl_st.setText(msg)
            if hasattr(win, "indicator") and win.indicator:
                win.indicator.set_progress(cur / float(max(1, tot)))

        def _on_done(display_covers: list, burst_map: dict, canceled: bool, gid=cur_gen, w=worker):
            if self._dark_burst_worker is w:
                self._dark_burst_worker = None
            if gid != self._dark_burst_gen_id:
                return
            if self._dark_burst_dlg is dlg:
                self._dark_burst_dlg = None
                dlg.close()
            if hasattr(win, "indicator") and win.indicator:
                win.indicator.set_busy(False)
                win.indicator.set_progress(0.0)
            if canceled:
                self.btn_burst_group.blockSignals(True)
                self.btn_burst_group.setChecked(False)
                self.btn_burst_group.blockSignals(False)
                delegate.burst_groups = {}
                return
            if self.btn_burst_group.isChecked() and not self.is_viewing_trash:
                delegate.burst_groups = burst_map
                self.visible_photos = display_covers
                self.model.set_photos(self.visible_photos)
                self.gallery.viewport().update()

        worker.sig_progress.connect(_on_prog)
        worker.sig_finished.connect(_on_done)
        dlg.show()
        worker.start()

    def _clear_darkroom_all(self):
        self.all_darkroom_photos.clear()
        self.photo_tags.clear()
        self.gallery.delegate.hidden_set.clear()
        self.gallery.delegate.selected_set.clear()
        self.gallery.delegate.remove_set.clear()
        self.gallery.last_clicked_row = -1
        settings = QSettings("AnicropGeeks", "AnicropStudio")
        settings.remove("darkroom_photos")
        settings.remove("darkroom_hidden")
        settings.remove("darkroom_source_dir")
        settings.remove("darkroom_photo_tags")
        try:
            restore_cache = get_app_cache_root() / "_darkroom_restore"
            if restore_cache.exists():
                shutil.rmtree(restore_cache, ignore_errors=True)
        except Exception:
            pass
        if self.gallery.delegate.is_remove_mode:
            self._toggle_remove_mode()
        self._refresh_darkroom_view()

    def showEvent(self, event):
        super().showEvent(event)
        if not getattr(self, "_exit_filter_installed", False):
            win = self.window()
            if win is not None and win is not self:
                win.installEventFilter(self)
                self._exit_filter_installed = True

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Close and getattr(self, "_exit_filter_installed", False):
            if obj is self.window() and self.all_darkroom_photos:
                total = len(self.all_darkroom_photos)
                box = QMessageBox(self.window())
                box.setWindowTitle("退出确认")
                box.setIcon(QMessageBox.Question)
                box.setText(f"暗房工坊里还有 {total} 张照片的选片现场。\n\n是否在退出前清空暗房？（不会删除硬盘上的原图文件）")
                btn_clear = box.addButton("清空并退出", QMessageBox.YesRole)
                btn_keep = box.addButton("保留现场退出", QMessageBox.NoRole)
                btn_cancel = box.addButton("取消", QMessageBox.RejectRole)
                box.setDefaultButton(btn_keep)
                box.exec()
                clicked = box.clickedButton()
                if clicked is btn_cancel:
                    event.ignore()
                    return True
                if clicked is btn_clear:
                    self._clear_darkroom_all()
        return super().eventFilter(obj, event)

    def _load_tag_defs_from_settings(self):
        st = QSettings("AnicropGeeks", "AnicropStudio")
        raw = str(st.value("darkroom_tag_defs", "") or "")
        if raw:
            try:
                data = json.loads(raw)
                if isinstance(data, list):
                    self.tag_defs = [
                        {"name": str(d["name"]), "color": str(d.get("color", "#38bdf8"))}
                        for d in data if isinstance(d, dict) and str(d.get("name", "")).strip()
                    ]
                    return
            except Exception:
                pass
        self.tag_defs = []

    def _save_tag_defs_to_settings(self):
        st = QSettings("AnicropGeeks", "AnicropStudio")
        st.setValue("darkroom_tag_defs", json.dumps(self.tag_defs, ensure_ascii=False))

    def _sync_delegate_tags(self):
        d = self.gallery.delegate
        d.darkroom_tags = self.photo_tags
        d.darkroom_tag_colors = {td["name"]: td["color"] for td in self.tag_defs}
        d.darkroom_tag_order = [td["name"] for td in self.tag_defs]

    def _on_tag_mode_toggled(self, checked: bool):
        self.btn_manage_tags.setVisible(checked)
        self.combo_dark_sort.blockSignals(True)
        if checked:
            idx = self.combo_dark_sort.findData("tag")
            if idx >= 0:
                self.combo_dark_sort.setCurrentIndex(idx)
            self.dark_sort_mode = "tag"
        else:
            if self.dark_sort_mode == "tag":
                idx = self.combo_dark_sort.findData("default")
                if idx >= 0:
                    self.combo_dark_sort.setCurrentIndex(idx)
                self.dark_sort_mode = "default"
        self.combo_dark_sort.blockSignals(False)
        self._refresh_darkroom_view()

    def _on_dark_sort_changed(self):
        mode = self.combo_dark_sort.currentData() or "default"
        self.dark_sort_mode = mode
        is_tag = (mode == "tag")
        self.btn_tag_mode.blockSignals(True)
        self.btn_tag_mode.setChecked(is_tag)
        self.btn_tag_mode.blockSignals(False)
        self.btn_manage_tags.setVisible(is_tag)
        # 切换排序模式时清空已折叠记录，确保新分组全部默认展开展现
        self.gallery.collapsed_groups.clear()
        self._refresh_darkroom_view()
        self.gallery.verticalScrollBar().setValue(0)

    def _build_darkroom_sorted_groups(self, photos: list[str]) -> tuple[list[str], list[dict]]:
        mode = self.dark_sort_mode
        if not photos:
            return photos, []

        hidden_set = self.gallery.delegate.hidden_set

        # 默认模式：不产生分组，原序直接展示
        if mode == "default":
            return photos, []

        ordered = []
        groups = []

        # 1. 已选择优先 / 未选择优先
        if mode in ("picked", "unpicked"):
            picked_list = [p for p in photos if p not in hidden_set]
            unpicked_list = [p for p in photos if p in hidden_set]

            if mode == "picked":
                plan = [("picked", "★ 已选择", "#facc15", picked_list),
                        ("unpicked", "○ 未选择", "#71717a", unpicked_list)]
            else:
                plan = [("unpicked", "○ 未选择", "#38bdf8", unpicked_list),
                        ("picked", "★ 已选择", "#facc15", picked_list)]

            for k, title, col, plist in plan:
                if plist:
                    start_row = len(ordered)
                    ordered.extend(plist)
                    end_row = len(ordered)
                    groups.append({
                        "key": k,
                        "title": title,
                        "color": col,
                        "rows": list(range(start_row, end_row))
                    })
            return ordered, groups

        # 2. 按标签分组 (严格按 tag_defs 权重从最高 #1 到最后，末尾未打标)
        if mode == "tag":
            order_idx = {td["name"]: i for i, td in enumerate(self.tag_defs)}
            color_map = {td["name"]: td["color"] for td in self.tag_defs}
            buckets: dict[str, list[str]] = {}

            for p in photos:
                # 获取该照片的所有有效标签
                t_list = [t for t in self.photo_tags.get(p, []) if t in order_idx]
                if t_list:
                    # 谁权重最高（index 越小权重越高），归到谁的名下
                    primary_tag = min(t_list, key=lambda x: order_idx[x])
                else:
                    primary_tag = "__UNTAGGED__"
                buckets.setdefault(primary_tag, []).append(p)

            # 按标签权重顺次倒出照片（组内严格死守原始进暗房顺序，打亮打暗绝不跳动换位）
            for td in self.tag_defs:
                tname = td["name"]
                if tname in buckets and buckets[tname]:
                    items = buckets[tname]
                    start_row = len(ordered)
                    ordered.extend(items)
                    end_row = len(ordered)
                    groups.append({
                        "key": f"tag_{tname}",
                        "title": tname,
                        "color": color_map.get(tname, "#38bdf8"),
                        "rows": list(range(start_row, end_row))
                    })

            # 未打标签的图作为最后一组（同样死守原始进暗房顺序）
            if "__UNTAGGED__" in buckets and buckets["__UNTAGGED__"]:
                items = buckets["__UNTAGGED__"]
                start_row = len(ordered)
                ordered.extend(items)
                end_row = len(ordered)
                groups.append({
                    "key": "tag_untagged",
                    "title": "未打标签",
                    "color": "#52525b",
                    "rows": list(range(start_row, end_row))
                })

            return ordered, groups

        return photos, []

    def _on_manage_tags_clicked(self):
        anchor = self.btn_manage_tags.mapToGlobal(QPoint(0, self.btn_manage_tags.height()))
        self._show_tag_popup([], anchor)

    def _open_tag_popup_for_photo(self, photo_path: str, global_pos: QPoint):
        if not photo_path:
            return
        self._show_tag_popup([photo_path], global_pos)

    def _on_viewer_tag_popup_requested(self, photo_path: str):
        if not photo_path:
            return
        btn = self.photo_viewer.btn_tag_popup
        anchor = btn.mapToGlobal(QPoint(btn.width() // 2, -260))
        self._show_tag_popup([photo_path], anchor, return_focus_widget=self.photo_viewer)

    def _show_tag_popup(self, target_photos: list[str], anchor_global: QPoint, return_focus_widget=None):
        dlg = DarkroomTagPopup(
            self,
            target_photos=target_photos,
            tag_defs=self.tag_defs,
            photo_tags=self.photo_tags,
            all_darkroom_photos=self.all_darkroom_photos,
            anchor_global=anchor_global,
        )

        def _on_changed():
            self._save_tag_defs_to_settings()
            self._sync_delegate_tags()
            if self.stack.currentIndex() == 1:
                cur_p = self.photo_viewer.get_active_path()
                self.photo_viewer.update_tag_badge(self.photo_tags.get(cur_p, []))
            self._refresh_darkroom_view()

        dlg.sig_tags_changed.connect(_on_changed)
        dlg.exec()
        if return_focus_widget is not None:
            return_focus_widget.setFocus()
        else:
            self.gallery.setFocus()

    def _save_session(self):
        settings = QSettings("AnicropGeeks", "AnicropStudio")
        settings.setValue("darkroom_photos", self.all_darkroom_photos)
        settings.setValue("darkroom_trash", self.trash_photos)  # 记忆废片篓
        settings.setValue("darkroom_hidden", list(self.gallery.delegate.hidden_set))
        settings.setValue("darkroom_source_dir", self.p02_source_dir)
        settings.setValue("darkroom_photo_tags", json.dumps(self.photo_tags, ensure_ascii=False))

    def restore_session(self):
        settings = QSettings("AnicropGeeks", "AnicropStudio")
        photos = settings.value("darkroom_photos", []) or []
        hidden = settings.value("darkroom_hidden", []) or []
        if isinstance(photos, str): photos = [photos]
        if isinstance(hidden, str): hidden = [hidden]
        photos = [p for p in photos if Path(p).exists()]
        if not photos:
            return

        self.all_darkroom_photos = photos
        self.trash_photos = settings.value("darkroom_trash", []) or []
        self.trash_photos = [p for p in self.trash_photos if Path(p).exists()]
        self.p02_source_dir = settings.value("darkroom_source_dir", "")

        raw_pt = str(settings.value("darkroom_photo_tags", "") or "")
        if raw_pt:
            try:
                loaded_pt = json.loads(raw_pt)
                if isinstance(loaded_pt, dict):
                    valid_set = set(photos) | set(self.trash_photos)
                    self.photo_tags = {
                        k: [str(t) for t in v]
                        for k, v in loaded_pt.items()
                        if k in valid_set and isinstance(v, list) and v
                    }
            except Exception:
                self.photo_tags = {}
        keep = set(photos)
        self.gallery.delegate.hidden_set = {p for p in hidden if p in keep}
        if not getattr(self, "_exit_filter_installed", False):
            win = self.window()
            if win is not None and win is not self:
                win.installEventFilter(self)
                self._exit_filter_installed = True
        self.gallery.delegate.ratings = {p: (0 if is_raw_file(p) else parse_photo_rating(p)) for p in photos}
        self._refresh_darkroom_view()

        cache_dir = get_app_cache_root() / "_darkroom_restore"
        cache_dir.mkdir(parents=True, exist_ok=True)
        pool = QThreadPool.globalInstance()
        for p_str in photos:
            task = ThumbnailTask(p_str, cache_dir, skip_meta=(not is_raw_file(p_str)))
            task.setAutoDelete(False)
            self._restore_tasks = getattr(self, "_restore_tasks", set())
            self._restore_tasks.add(task)
            task.signals.loaded.connect(self._on_restore_thumb)
            task.signals.meta_loaded.connect(self._on_restore_meta)
            task.signals.task_done.connect(lambda p, t=task: QTimer.singleShot(200, lambda: self._restore_tasks.discard(t)))
            pool.start(task)

    def _on_restore_meta(self, file_path: str, rating: int):
        self.gallery.delegate.ratings[file_path] = rating
        if not getattr(self, "_restore_repaint_timer", None):
            self._restore_repaint_timer = QTimer(self)
            self._restore_repaint_timer.setSingleShot(True)
            self._restore_repaint_timer.setInterval(80)
            self._restore_repaint_timer.timeout.connect(self.gallery.viewport().update)
        self._restore_repaint_timer.start()

    def _on_restore_thumb(self, file_path: str, qimage: QImage):
        self.gallery.delegate.thumb_cache[file_path] = QPixmap.fromImage(qimage)
        if not getattr(self, "_restore_repaint_timer", None):
            self._restore_repaint_timer = QTimer(self)
            self._restore_repaint_timer.setSingleShot(True)
            self._restore_repaint_timer.setInterval(80)
            self._restore_repaint_timer.timeout.connect(self.gallery.viewport().update)
        self._restore_repaint_timer.start()

    def _on_grid_slider_changed(self, val: int):
        self.gallery.set_base_card_width(val)
        pct = int((val / 220) * 100)
        self.lbl_slider_val.setText(f"缩略图: {pct}%")

    def _on_grid_zoom_step(self, step: int):
        new_val = max(130, min(420, self.slider_grid_size.value() + step))
        self.slider_grid_size.setValue(new_val)

    def apply_scroll_step(self, step: int):
        self.gallery.update_scroll_step(step)

    def _on_current_changed(self, current: QModelIndex, previous: QModelIndex):
        if current.isValid():
            row = current.row()
            if 0 <= row < len(self.visible_photos):
                path = self.visible_photos[row]
                self.sig_selection_changed.emit(path, row, len(self.visible_photos))

    def _sync_viewer_tag_badge(self, file_path: str, _idx: int = 0, _tot: int = 0):
        if hasattr(self, "photo_viewer"):
            self.photo_viewer.update_tag_badge(self.photo_tags.get(file_path, []))

    def _ensure_photo_zoom_transition(self):
        host = self.window()
        ov = getattr(self, "_photo_zoom_transition", None)
        if ov is None or ov.parentWidget() is not host:
            ov = PhotoZoomTransition(host)
            self._photo_zoom_transition = ov
        return ov

    def _is_photo_zoom_transition_running(self) -> bool:
        ov = getattr(self, "_photo_zoom_transition", None)
        return bool(ov is not None and ov.is_running())

    def _flush_darkroom_layout_for_viewer(self, host):
        chain = [
            self.header_widget,
            self.header_widget.parentWidget(),
            host.centralWidget() if hasattr(host, "centralWidget") else None,
            getattr(host, "body_widget", None),
            getattr(host, "main_stack", None),
            self,
            self.stack,
        ]
        for w in chain:
            if w is not None and w.layout() is not None:
                w.layout().activate()

    def _finish_darkroom_open_zoom(self):
        viewer = self.photo_viewer
        if viewer.is_async_photo_pending():
            preview_pm = viewer.consume_async_photo_load()
            if preview_pm is None:
                return False
            overlay = getattr(self, "_photo_zoom_transition", None)
            if overlay is not None and not preview_pm.isNull():
                overlay.replace_photo(preview_pm)
        viewer._zoom_transition_cover = False
        viewer.repaint()
        viewer.setFocus(Qt.OtherFocusReason)
        return True

    def _on_darkroom_async_photo_ready(self, path: str):
        viewer = self.photo_viewer
        if not viewer.has_ready_async_photo_load() or path != viewer.get_active_path():
            return
        overlay = getattr(self, "_photo_zoom_transition", None)
        if overlay is not None and overlay.is_running() and not overlay.is_animating():
            overlay.finish_transition_now()

    def _finish_darkroom_close_zoom(self):
        self.gallery.setFocus(Qt.OtherFocusReason)
        self.gallery.viewport().repaint()

    def _show_viewer_with_zoom_transition(self, index: QModelIndex, cover_path: str, deferred_photo: bool = False):
        """遮罩已在原位上屏后：在遮罩下切到全图页，再放大到最终落点。"""
        host = self.window() or self
        overlay = self._ensure_photo_zoom_transition()
        viewer = self.photo_viewer

        thumb_pix = self.gallery.delegate.thumb_cache.get(cover_path)
        if deferred_photo:
            # 后台装载尚未开始：先换好暗房大图页，用缩略图立即放缩，后台并行解码/定位。
            viewer._zoom_transition_cover = True
            self.gallery_bar.setVisible(False)
            self.viewer_bar.setVisible(True)
            self.stack.setCurrentIndex(1)
            self.sig_viewer_active.emit(True)
            self._flush_darkroom_layout_for_viewer(host)
            tgt_rect = _viewer_fit_rect_for_size_in_host(viewer, thumb_pix.size(), host)
            if tgt_rect.isEmpty():
                viewer._load_current_photo()
                overlay.finish_transition_now()
                return
            preview_edge = overlay._display_pixels_for_rect(tgt_rect)
            if not viewer.start_async_photo_load(preview_edge):
                viewer._load_current_photo()
                overlay.finish_transition_now()
                return
            overlay.animate_to(photo=thumb_pix, end_rect=tgt_rect, end_angle=0.0)
            return

        photo = viewer._get_display_pixmap()
        if photo.isNull():
            photo = viewer.current_pixmap
        geom_size = (
            thumb_pix.size()
            if isinstance(thumb_pix, QPixmap) and not thumb_pix.isNull()
            else photo.size()
        )
        src_rect, src_angle = _gallery_thumb_rect_in_host(
            self.gallery, index, cover_path, geom_size, host
        )

        viewer._zoom_transition_cover = True
        self.gallery_bar.setVisible(False)
        self.viewer_bar.setVisible(True)
        self.stack.setCurrentIndex(1)
        self.sig_viewer_active.emit(True)
        self._flush_darkroom_layout_for_viewer(host)

        tgt_rect = _viewer_display_rect_in_host(viewer, host)

        if photo.isNull() or src_rect.isEmpty() or tgt_rect.isEmpty():
            overlay.finish_transition_now()
            return

        overlay.animate_to(
            photo=photo,
            end_rect=tgt_rect,
            end_angle=0.0,
        )


    def _on_item_double_clicked(self, index: QModelIndex):
        if not index.isValid() or self._is_photo_zoom_transition_running():
            return
        row = index.row()
        file_path = self.visible_photos[row]
        delegate = self.gallery.delegate

        vr = self.gallery.visualRect(index)
        vp = self.gallery.viewport()
        vp_h = max(1, vp.height())
        y_vp = vr.center().y() if vr.isValid() else (vp_h / 2.0)
        self._viewer_entry_snapshot = {
            "cover_path": file_path,
            "scroll_val": self.gallery.verticalScrollBar().value(),
            "y_vp": y_vp,
            "y_ratio": max(0.0, min(1.0, y_vp / float(vp_h))),
            "vp_size": vp.size(),
        }

        # 必须先同步升幕，再执行下面的 load_context / 换页。加载大图可能耗时，
        # 期间遮罩上保留网格中真实显示的缩略图，底层怎么变都不可见。
        host = self.window() or self
        overlay = self._ensure_photo_zoom_transition()
        thumb_pix = delegate.thumb_cache.get(file_path)
        if not isinstance(thumb_pix, QPixmap) or thumb_pix.isNull():
            thumb_pix = QPixmap()
        src_rect, src_angle = _gallery_thumb_rect_in_host(
            self.gallery, index, file_path,
            thumb_pix.size() if not thumb_pix.isNull() else QSize(), host
        )
        self._viewer_opened_from_thumbnail = True
        overlay.cover_transition(
            opening=True,
            photo=thumb_pix,
            start_rect=src_rect,
            start_angle=src_angle,
            duration=280,
            on_finished=self._finish_darkroom_open_zoom,
        )

        can_async = (
            not thumb_pix.isNull()
            and not self.photo_viewer.is_eye_zoom_mode
            and not self.photo_viewer.lock_viewport_on_switch
        )
        try:
            # 废片篓视图复审
            if self.is_viewing_trash:
                active_list = list(self.trash_photos)
                cur_idx = active_list.index(file_path) if file_path in active_list else 0
                self.photo_viewer.load_context(
                    cur_idx, active_list,
                    thumb_cache=delegate.thumb_cache,
                    is_marked=False,
                    is_trash_view=True,
                    defer_photo=can_async,
                )
                self._show_viewer_with_zoom_transition(index, file_path, deferred_photo=can_async)
                return

            show_unpicked_in_viewer = self.photo_viewer.cb_viewer_show_unpicked.isChecked()
            if show_unpicked_in_viewer:
                full_list = list(self.all_darkroom_photos)
            else:
                full_list = [p for p in self.all_darkroom_photos if p not in delegate.hidden_set]
                if not full_list:
                    full_list = [file_path]

            burst_group = delegate.burst_groups.get(file_path)
            if burst_group and len(burst_group) > 1:
                # 暗房对着连拍堆双击：直接进第一张，同时挂上暗房全卷作为穿透开关
                first_photo = burst_group[0]
                is_marked = first_photo in delegate.hidden_set
                self.photo_viewer.load_context(
                    0, burst_group,
                    thumb_cache=delegate.thumb_cache,
                    is_marked=is_marked,
                    burst_group_photos=burst_group,
                    full_photo_list=full_list,
                    defer_photo=can_async,
                )
            else:
                cur_idx = full_list.index(file_path) if file_path in full_list else 0
                is_marked = file_path in delegate.hidden_set
                self.photo_viewer.load_context(
                    cur_idx, full_list,
                    thumb_cache=delegate.thumb_cache,
                    is_marked=is_marked,
                    full_photo_list=full_list,
                    defer_photo=can_async,
                )

            self._show_viewer_with_zoom_transition(index, file_path, deferred_photo=can_async)
        except Exception:
            self._viewer_opened_from_thumbnail = False
            if self.stack.currentIndex() == 1:
                # 已切到检视器：走正常收尾亮出当前大图。
                overlay.finish_transition_now()
            else:
                # 底层还停在暗房网格页，撤掉遮罩恢复操作，避免永久卡在“加载中”。
                overlay.cancel_transition()
            raise

    def _on_viewer_filter_mode_toggled(self, show_all: bool):
        delegate = self.gallery.delegate
        if not (0 <= self.photo_viewer.current_index < len(self.photo_viewer.photo_list)):
            return
        cur_file = self.photo_viewer.photo_list[self.photo_viewer.current_index]

        if show_all:
            new_list = list(self.all_darkroom_photos)
        else:
            new_list = [p for p in self.all_darkroom_photos if p not in delegate.hidden_set]
            if not new_list:
                msg = "当前还没有挑选出任何好片！" if self.cull_mode == "pick" else "当前所有照片均已被标记为废片！"
                QMessageBox.information(self, "提示", msg)
                self.photo_viewer.cb_viewer_show_unpicked.blockSignals(True)
                self.photo_viewer.cb_viewer_show_unpicked.setChecked(True)
                self.photo_viewer.cb_viewer_show_unpicked.blockSignals(False)
                return

        new_idx = new_list.index(cur_file) if cur_file in new_list else 0
        is_marked = cur_file in delegate.hidden_set
        self.photo_viewer.load_context(new_idx, new_list, thumb_cache=delegate.thumb_cache, is_marked=is_marked)

    def _on_viewer_rating_requested(self, file_path: str, rating: int):
        ok, msg = write_photo_rating(file_path, rating)
        if ok:
            _RAW_BUNDLE_CACHE.pop(file_path, None)
            if parse_photo_rating(file_path) == rating:
                self.gallery.delegate.ratings[file_path] = rating
                self.photo_viewer.update_rating_label(rating)
                self.gallery.viewport().update()
                return
        detail = msg if not ok else "写入后回读校验不一致，文件可能受写保护"
        QMessageBox.warning(self, "打星写入失败", f"{Path(file_path).name}\n\n{detail}")

    def _on_viewer_toggle_hide(self, file_path: str):
        delegate = self.gallery.delegate
        if file_path == "__CHECK_STATE__":
            cur_p = self.photo_viewer.get_active_path()
            self.photo_viewer.update_mark_ui(cur_p in delegate.hidden_set)
            return

        if file_path in delegate.hidden_set:
            delegate.hidden_set.remove(file_path)
            self.photo_viewer.update_mark_ui(False)
        else:
            delegate.hidden_set.add(file_path)
            self.photo_viewer.update_mark_ui(True)

        self._refresh_darkroom_view()

    def _apply_return_scroll_position_darkroom(self, model_index: QModelIndex, target_p: str, snap: dict | None):
        bar = self.gallery.verticalScrollBar()
        vp = self.gallery.viewport()
        self.gallery.executeDelayedItemsLayout()

        if snap is None:
            self.gallery.scrollTo(model_index, QAbstractItemView.PositionAtCenter)
            return

        if target_p == snap.get("cover_path"):
            if vp.size() == snap.get("vp_size"):
                target_val = max(bar.minimum(), min(bar.maximum(), int(snap["scroll_val"])))
                bar.setValue(target_val)
            else:
                desired_y = snap["y_ratio"] * max(1, vp.height())
                r_now = self.gallery.visualRect(model_index)
                if r_now.isValid():
                    delta_y = r_now.center().y() - desired_y
                    target_val = max(bar.minimum(), min(bar.maximum(), int(round(bar.value() + delta_y))))
                    bar.setValue(target_val)
                else:
                    self.gallery.scrollTo(model_index, QAbstractItemView.PositionAtCenter)
        else:
            saved_val = max(bar.minimum(), min(bar.maximum(), int(snap["scroll_val"])))
            bar.setValue(saved_val)
            r_now = self.gallery.visualRect(model_index)
            if not (r_now.isValid() and vp.rect().contains(r_now)):
                self.gallery.scrollTo(model_index, QAbstractItemView.PositionAtCenter)

    def _select_and_center_darkroom_photo(self, target_p: str):
        snap = getattr(self, "_viewer_entry_snapshot", None)
        self._viewer_entry_snapshot = None
        if not target_p:
            return QModelIndex()
        for cov, grp in self.gallery.delegate.burst_groups.items():
            if target_p in grp:
                target_p = cov
                break
        target_row = -1
        for r in range(self.model.rowCount()):
            p, is_dir = self.model.get_item(r)
            if p == target_p and not is_dir:
                target_row = r
                break
        if target_row < 0:
            return QModelIndex()

        model_index = self.model.index(target_row, 0)
        sm = self.gallery.selectionModel()
        if sm is not None:
            sm.setCurrentIndex(
                model_index,
                QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Current,
            )
        else:
            self.gallery.setCurrentIndex(model_index)
        self.gallery.doItemsLayout()
        self._apply_return_scroll_position_darkroom(model_index, target_p, snap)
        if not self._is_photo_zoom_transition_running():
            self.gallery.setFocus()
        return model_index

    def _restore_darkroom_from_viewer(self, target_p: str, freeze: bool = True):
        """把暗房界面从全图页切回网格并恢复原缩略图位置，返回落点 model index。"""
        win = self.window()
        host = win if win is not None else self
        vp = self.gallery.viewport()
        restored_index = QModelIndex()
        if freeze:
            host.setUpdatesEnabled(False)
            vp.setUpdatesEnabled(False)
        try:
            # 【核心切换】从大图退回时，先关细轨再开画廊工具栏
            self.viewer_bar.setVisible(False)
            self.gallery_bar.setVisible(True)
            self.stack.setCurrentIndex(0)
            self.sig_viewer_active.emit(False)
            self._refresh_darkroom_view()

            # 自顶向下把整条布局链一次压实
            chain = [
                self.header_widget,
                self.header_widget.parentWidget(),
                host.centralWidget() if hasattr(host, "centralWidget") else None,
                getattr(host, "body_widget", None),
                getattr(host, "main_stack", None),
                self,
                self.dark_container,
            ]
            for w in chain:
                if w is not None and w.layout() is not None:
                    w.layout().activate()

            self.gallery.recalculate_grid()
            restored_index = self._select_and_center_darkroom_photo(target_p)
        finally:
            if freeze:
                def _finish_unfreeze():
                    vp.setUpdatesEnabled(True)
                    host.setUpdatesEnabled(True)
                    vp.update()
                QTimer.singleShot(16, _finish_unfreeze)
        return restored_index

    def _on_viewer_back(self, return_index: int):
        target_p = self.photo_viewer.get_active_path()
        if not target_p and 0 <= return_index < len(self.photo_viewer.photo_list):
            target_p = self.photo_viewer.photo_list[return_index]

        if self._is_photo_zoom_transition_running():
            return
        from_thumbnail = bool(getattr(self, "_viewer_opened_from_thumbnail", False))
        self._viewer_opened_from_thumbnail = False

        if from_thumbnail:
            host = self.window() or self
            overlay = self._ensure_photo_zoom_transition()
            photo = self.photo_viewer._get_display_pixmap()
            if photo.isNull():
                photo = self.photo_viewer.current_pixmap

            start_rect = _viewer_display_rect_in_host(self.photo_viewer, host)

            if photo.isNull() or start_rect.isEmpty():
                self._restore_darkroom_from_viewer(target_p, freeze=False)
                self._finish_darkroom_close_zoom()
                return

            # 先原位盖住当前大图并同步上屏，再在遮罩下面恢复暗房网格。
            overlay.cover_transition(
                opening=False,
                photo=photo,
                start_rect=start_rect,
                start_angle=0.0,
                duration=220,
                on_finished=self._finish_darkroom_close_zoom,
            )
            restored_index = self._restore_darkroom_from_viewer(target_p, freeze=False)

            if restored_index.isValid():
                cover_path, _is_dir = self.model.get_item(restored_index.row())
                thumb_pix = self.gallery.delegate.thumb_cache.get(cover_path)
                geom_size = (
                    thumb_pix.size()
                    if isinstance(thumb_pix, QPixmap) and not thumb_pix.isNull()
                    else photo.size()
                )
                tgt_rect, tgt_angle = _gallery_thumb_rect_in_host(
                    self.gallery, restored_index, cover_path, geom_size, host
                )
                if not tgt_rect.isEmpty():
                    overlay.animate_to(
                        photo=photo,
                        end_rect=tgt_rect,
                        end_angle=tgt_angle,
                    )
                    return

            overlay.finish_transition_now()
            return

        self._restore_darkroom_from_viewer(target_p, freeze=True)

    def _on_export_clicked(self):
        delegate = self.gallery.delegate
        unhidden_list = [p for p in self.all_darkroom_photos if p not in delegate.hidden_set]

        if not unhidden_list:
            msg = "当前暗房尚未挑选出任何好片，没有可导出的精选图！" if self.cull_mode == "pick" else "当前暗房所有照片均已被隐藏剔除，没有可导出的精选图！"
            QMessageBox.warning(self, "无有效照片", msg)
            return

        settings = QSettings("AnicropGeeks", "AnicropStudio")
        default_work_candidate = self.p02_source_dir or settings.value("last_work_root_dir", "") or settings.value("last_raw_source_dir", "")

        dlg = ExportDialog(self, default_work_dir=default_work_candidate)
        if dlg.exec() == QDialog.Accepted:
            dest_dir = dlg.final_dest_dir
            raw_src_dir = dlg.final_raw_src_dir
            smb_dest_dir = dlg.final_smb_dest_dir

            export_config = {
                "enable_all_jpg": settings.value("export_enable_all_jpg", True, type=bool),
                "name_all_jpg": str(settings.value("export_name_all_jpg", "jpg")),
                "enable_selected_jpg": settings.value("export_enable_selected_jpg", True, type=bool),
                "name_selected_jpg": str(settings.value("export_name_selected_jpg", "jpg2")),
                "enable_raw": settings.value("export_enable_raw", True, type=bool),
                "name_raw": str(settings.value("export_name_raw", "cr3")),
                "enable_xmp_sidecar": settings.value("enable_xmp_sidecar", True, type=bool),
            }

            self.progress_dlg = QDialog(self)
            self.progress_dlg.setWindowTitle("正在执行暗房导出交付...")
            self.progress_dlg.resize(440, 120)
            p_layout = QVBoxLayout(self.progress_dlg)
            self.lbl_export_status = QLabel("正在初始化输出目录...")
            p_layout.addWidget(self.lbl_export_status)
            self.p_bar = QProgressBar()
            p_layout.addWidget(self.p_bar)
            self.progress_dlg.show()

            self.export_worker = DarkroomExportWorker(
                all_photos=self.all_darkroom_photos,
                unhidden_photos=unhidden_list,
                dest_dir=dest_dir,
                raw_src_dir=raw_src_dir,
                config=export_config,
                smb_dest_dir=smb_dest_dir
            )
            self.export_worker.sig_progress.connect(self._on_export_progress)
            self.export_worker.sig_finished.connect(self._on_export_finished)
            self.export_worker.start()

    def _on_export_progress(self, current: int, total: int, msg: str):
        pct = int((current / total) * 100) if total > 0 else 0
        self.p_bar.setValue(pct)
        self.lbl_export_status.setText(msg)

    def _on_export_finished(self, res: dict):
        self.progress_dlg.close()
        # 自动将输出的 CR3/RAW 目录注入给隔空投送站，免去手动选目录
        win = self.window()
        if hasattr(win, "page_airlink"):
            cr3_dir = Path(res.get("dest_dir", "")) / res.get("name_raw", "cr3")
            task_name = Path(res.get("dest_dir", "")).name
            win.page_airlink.set_export_context(str(cr3_dir), task_name)

        dlg = ExportSuccessDialog(res, self)
        dlg.exec()

    def _on_darkroom_burst_right_clicked(self, cover_path: str, card_rect: QRect):
        group_photos = self.gallery.delegate.burst_groups.get(cover_path)
        if not group_photos or len(group_photos) < 2:
            return

        host = self.window() if self.window() is not None else self
        top_left = self.gallery.viewport().mapTo(host, card_rect.topLeft())
        origin_rect = QRectF(top_left.x(), top_left.y(), card_rect.width(), card_rect.height())

        is_rm = self.gallery.delegate.is_remove_mode
        dark_cache_dir = None
        if self.p02_source_dir and Path(self.p02_source_dir).exists():
            win = self.window()
            if hasattr(win, "page_album"):
                dark_cache_dir = win.page_album._resolve_folder_cache_dir(Path(self.p02_source_dir))
        if dark_cache_dir is None:
            dark_cache_dir = get_app_cache_root() / "_darkroom_restore"

        overlay = BurstFlyoutOverlay(
            host,
            group_photos=group_photos,
            origin_rect=origin_rect,
            thumb_cache=self.gallery.delegate.thumb_cache,
            selected_set=self.gallery.delegate.remove_set if is_rm else set(),
            is_selection_mode=is_rm,
            cache_dir=dark_cache_dir,
        )
        overlay.setGeometry(host.rect())
        overlay.sig_selection_changed.connect(self._refresh_darkroom_view)
        overlay.sig_open_photo.connect(lambda p, g, ov=overlay: (ov.close(), self._open_photo_from_darkroom_burst(p, g)))
        self._active_dark_burst_overlay = overlay

    def _open_photo_from_darkroom_burst(self, photo_path: str, group_photos: list[str]):
        if photo_path in group_photos:
            photo_idx = group_photos.index(photo_path)
            is_marked = photo_path in self.gallery.delegate.hidden_set
            self._viewer_opened_from_thumbnail = False
            self.photo_viewer.load_context(
                photo_idx, group_photos,
                thumb_cache=self.gallery.delegate.thumb_cache,
                is_marked=is_marked
            )
            self.gallery_bar.setVisible(False)
            self.viewer_bar.setVisible(True)
            self.stack.setCurrentIndex(1)
            self.sig_viewer_active.emit(True)
            self.photo_viewer.setFocus()


class RawGalleryPageWidget(AlbumPageWidget):
    """🎞️ RAW 速览画廊：与漫展画廊完全同构（排序/打星/对比/暗房交付），
    唯一区别——只列 RAW 文件；缩略图与双击大图全部读取 RAW 内嵌的机内 JPEG 预览，
    不解析 RAW 本体，换来秒级浏览体验。
    """
    image_exts = RAW_IMAGE_EXTS
    settings_dir_key = "last_raw_dir"

    def __init__(self, parent=None):
        super().__init__(parent)
        self.edit_address.setPlaceholderText("输入或粘贴 RAW 目录路径，回车秒级跳转 (仅识别 CR3/CR2/ARW/NEF/DNG/ORF/RW2)...")
        self.lbl_stats.setText("RAW 素材: 0 项")
