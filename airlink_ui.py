# -*- coding: utf-8 -*-
"""
airlink_ui.py - Anicrop Studio 移动端局域极速快传站 (完全体 · 100% 兼容 iOS 纯生肉秒解)
底层铁律:
  1. 绝对不碰 Range 206 头！文件下载与 ZIP 全量走纯正 HTTP 200 + Content-Length 流式下发，彻底封杀 iOS Safari 2 字节截断 Bug；
  2. 100% 沿用老代码 zipfile.ZIP_STORED 机制 + 严格保留 {task_name}/{sub_folder}/ 双层资产树，iPad 0.1 秒秒解且原片 100% 完整；
  3. 真·ISO/IEC 18004 纯 Python 离线二维码引擎 (手机相机 100% 可扫) + 真实局域网卡 IP 智能选择；
  4. 现代网盘 UI: 5 档完整排序、RAW 完整图手势灯箱、优先直读本地 .cache 缩略图、单张点射直下 + 批量多选。
"""

import hashlib
import json
import os
import re
import socket
import struct
import subprocess
import threading
import time
import urllib.parse
import zipfile
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QPainter
from PySide6.QtWidgets import (
    QComboBox, QFileDialog, QFrame, QGroupBox, QHBoxLayout, QLabel,
    QLineEdit, QPushButton, QSplitter, QTextEdit, QVBoxLayout, QWidget
)


# ==============================================================================
# 1. 真·ISO/IEC 18004 纯 Python 离线 QR Code 编码器 (ECC Level L, 100% 可扫)
# ==============================================================================
class MiniQRCode:
    _GF_EXP = [0] * 512
    _GF_LOG = [0] * 256
    _GF_READY = False

    _VER_SPEC = {
        1: (26, 19, 7, 1),
        2: (44, 34, 10, 1),
        3: (70, 55, 15, 1),
        4: (100, 80, 20, 1),
        5: (134, 108, 26, 1),
        6: (172, 136, 18, 2),
    }

    @classmethod
    def _init_gf(cls):
        if cls._GF_READY:
            return
        x = 1
        for i in range(255):
            cls._GF_EXP[i] = x
            cls._GF_LOG[x] = i
            x <<= 1
            if x & 0x100:
                x ^= 0x11D
        for i in range(255, 512):
            cls._GF_EXP[i] = cls._GF_EXP[i - 255]
        cls._GF_READY = True

    @classmethod
    def _gf_mul(cls, a: int, b: int) -> int:
        if a == 0 or b == 0:
            return 0
        return cls._GF_EXP[cls._GF_LOG[a] + cls._GF_LOG[b]]

    @classmethod
    def _rs_encode(cls, data: list[int], nsym: int) -> list[int]:
        cls._init_gf()
        gen = [1]
        for i in range(nsym):
            nxt = [0] * (len(gen) + 1)
            factor = cls._GF_EXP[i]
            for j, g in enumerate(gen):
                nxt[j] ^= g
                nxt[j + 1] ^= cls._gf_mul(g, factor)
            gen = nxt

        res = list(data) + [0] * nsym
        for i in range(len(data)):
            coef = res[i]
            if coef != 0:
                for j in range(1, len(gen)):
                    res[i + j] ^= cls._gf_mul(gen[j], coef)
        return res[len(data):]

    @staticmethod
    def _format_bits(mask_id: int) -> int:
        data = (0b01 << 3) | mask_id
        rem = data << 10
        gen = 0b10100110111
        for i in range(14, 9, -1):
            if (rem >> i) & 1:
                rem ^= gen << (i - 10)
        return ((data << 10) | rem) ^ 0b101010000010010

    @classmethod
    def encode(cls, text: str) -> list[list[int]]:
        if not text:
            return []
        try:
            import qrcode
            qr = qrcode.QRCode(border=0)
            qr.add_data(text)
            qr.make(fit=True)
            return [[1 if c else 0 for c in row] for row in qr.get_matrix()]
        except ImportError:
            pass

        raw = text.encode("utf-8")
        ver = None
        for v in range(1, 7):
            if len(raw) + 2 <= cls._VER_SPEC[v][1]:
                ver = v
                break
        if ver is None:
            ver = 6
            raw = raw[:134]

        total_cw, data_cw, ecc_per_blk, num_blks = cls._VER_SPEC[ver]

        bits = [0, 1, 0, 0]
        ln = len(raw)
        for s in range(7, -1, -1):
            bits.append((ln >> s) & 1)
        for b in raw:
            for s in range(7, -1, -1):
                bits.append((b >> s) & 1)

        max_bits = data_cw * 8
        for _ in range(min(4, max_bits - len(bits))):
            bits.append(0)
        while len(bits) % 8 != 0:
            bits.append(0)

        cw = [sum(bits[i + k] << (7 - k) for k in range(8)) for i in range(0, len(bits), 8)]
        pad_idx = 0
        while len(cw) < data_cw:
            cw.append(0xEC if pad_idx % 2 == 0 else 0x11)
            pad_idx += 1

        blk_len = data_cw // num_blks
        data_blocks = [cw[i * blk_len : (i + 1) * blk_len] for i in range(num_blks)]
        ecc_blocks = [cls._rs_encode(b, ecc_per_blk) for b in data_blocks]

        stream = []
        for col in range(blk_len):
            for b in data_blocks:
                stream.append(b[col])
        for col in range(ecc_per_blk):
            for e in ecc_blocks:
                stream.append(e[col])

        stream_bits = []
        for byte in stream:
            for s in range(7, -1, -1):
                stream_bits.append((byte >> s) & 1)
        stream_bits.extend([0] * (0 if ver == 1 else 7))

        size = 17 + 4 * ver
        mat = [[0] * size for _ in range(size)]
        res = [[False] * size for _ in range(size)]

        def set_func(r: int, c: int, val: int):
            if 0 <= r < size and 0 <= c < size:
                mat[r][c] = val
                res[r][c] = True

        def draw_finder(top: int, left: int):
            for r in range(-1, 8):
                for c in range(-1, 8):
                    if 0 <= top + r < size and 0 <= left + c < size:
                        val = 0
                        if 0 <= r < 7 and 0 <= c < 7:
                            if r in (0, 6) or c in (0, 6) or (2 <= r <= 4 and 2 <= c <= 4):
                                val = 1
                        set_func(top + r, left + c, val)

        draw_finder(0, 0)
        draw_finder(0, size - 7)
        draw_finder(size - 7, 0)

        if ver >= 2:
            ac = size - 7
            for r in range(-2, 3):
                for c in range(-2, 3):
                    val = 1 if (abs(r) == 2 or abs(c) == 2 or (r == 0 and c == 0)) else 0
                    set_func(ac + r, ac + c, val)

        for i in range(8, size - 8):
            v_bit = 1 if i % 2 == 0 else 0
            set_func(6, i, v_bit)
            set_func(i, 6, v_bit)

        set_func(4 * ver + 9, 8, 1)

        fmt_coords_1 = [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
                        (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8)]
        fmt_coords_2 = [(size - 1 - i, 8) for i in range(7)] + [(8, size - 8 + i) for i in range(8)]
        for r, c in fmt_coords_1 + fmt_coords_2:
            res[r][c] = True

        bit_idx = 0
        col = size - 1
        up = True
        while col > 0:
            if col == 6:
                col -= 1
            rows = range(size - 1, -1, -1) if up else range(size)
            for r in rows:
                for c in (col, col - 1):
                    if not res[r][c]:
                        mat[r][c] = stream_bits[bit_idx] if bit_idx < len(stream_bits) else 0
                        bit_idx += 1
            up = not up
            col -= 2

        mask_fns = [
            lambda r, c: (r + c) % 2 == 0,
            lambda r, c: r % 2 == 0,
            lambda r, c: c % 3 == 0,
            lambda r, c: (r + c) % 3 == 0,
            lambda r, c: ((r // 2) + (c // 3)) % 2 == 0,
            lambda r, c: ((r * c) % 2 + (r * c) % 3) == 0,
            lambda r, c: (((r * c) % 2 + (r * c) % 3) % 2) == 0,
            lambda r, c: (((r + c) % 2 + (r * c) % 3) % 2) == 0,
        ]

        best_mat = None
        best_score = 10**9

        for m_id, m_fn in enumerate(mask_fns):
            cand = [row[:] for row in mat]
            for r in range(size):
                for c in range(size):
                    if not res[r][c] and m_fn(r, c):
                        cand[r][c] ^= 1

            fmt = cls._format_bits(m_id)
            for k in range(15):
                b = (fmt >> (14 - k)) & 1
                r1, c1 = fmt_coords_1[k]
                r2, c2 = fmt_coords_2[k]
                cand[r1][c1] = b
                cand[r2][c2] = b

            score = cls._penalty_score(cand, size)
            if score < best_score:
                best_score = score
                best_mat = cand

        return best_mat

    @staticmethod
    def _penalty_score(m: list[list[int]], size: int) -> int:
        pen = 0
        for r in range(size):
            run = 1
            for c in range(1, size):
                if m[r][c] == m[r][c - 1]:
                    run += 1
                else:
                    if run >= 5:
                        pen += 3 + (run - 5)
                    run = 1
            if run >= 5:
                pen += 3 + (run - 5)
        for c in range(size):
            run = 1
            for r in range(1, size):
                if m[r][c] == m[r - 1][c]:
                    run += 1
                else:
                    if run >= 5:
                        pen += 3 + (run - 5)
                    run = 1
            if run >= 5:
                pen += 3 + (run - 5)
        for r in range(size - 1):
            for c in range(size - 1):
                v = m[r][c]
                if v == m[r][c + 1] == m[r + 1][c] == m[r + 1][c + 1]:
                    pen += 3
        dark = sum(sum(row) for row in m)
        pct = (dark * 100) // (size * size)
        pen += (abs(pct - 50) // 5) * 10
        return pen


class QrCodeWidget(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.matrix = []
        self.setFixedSize(220, 220)
        self.setStyleSheet("QFrame { background-color: #ffffff; border: 2px solid #38bdf8; border-radius: 8px; }")

    def set_text(self, text: str):
        self.matrix = MiniQRCode.encode(text) if text else []
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, False)
        w, h = self.width(), self.height()
        painter.fillRect(self.rect(), QColor("#ffffff"))

        if not self.matrix:
            painter.setPen(QColor("#71717a"))
            painter.drawText(self.rect(), Qt.AlignCenter, "等待服务启动...")
            return

        rows = len(self.matrix)
        cols = len(self.matrix[0])
        quiet = 4
        total_cells = cols + quiet * 2
        cell_size = max(1, min((w - 8) // total_cells, (h - 8) // total_cells))

        start_x = (w - cell_size * cols) // 2
        start_y = (h - cell_size * rows) // 2

        painter.setBrush(QColor("#000000"))
        painter.setPen(Qt.NoPen)
        for r in range(rows):
            for c in range(cols):
                if self.matrix[r][c]:
                    painter.drawRect(start_x + c * cell_size, start_y + r * cell_size, cell_size, cell_size)


# ==============================================================================
# 2. 索引与环境管理 (Everything 秒搜 + .cache 缩略图优先)
# ==============================================================================
class ServerBridgeSignals(QObject):
    sig_log = Signal(str, str)
    sig_upload_finished = Signal()
    sig_index_ready = Signal(int, int)


_BRIDGE_SIGNALS = ServerBridgeSignals()
_CURRENT_TARGET_DIR = ""
_CURRENT_TASK_NAME = "Cosplay_RAW"

_INDEX_LOCK = threading.Lock()
_INDEX_ROOT = ""
_INDEX_ENTRIES: list[dict] = []
_FOLDER_CACHE_MAP: dict[str, Path] = {}
_THUMB_LRU: OrderedDict[str, bytes] = OrderedDict()
_PREVIEW_LRU: OrderedDict[str, bytes] = OrderedDict()

_JPG_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
_RAW_EXTS = {".cr3", ".cr2", ".arw", ".nef", ".dng", ".orf", ".rw2"}
_IMAGE_THUMB_EXTS = _JPG_EXTS | _RAW_EXTS
_ARC_EXTS = {".zip", ".rar", ".7z", ".tar", ".gz"}
_VID_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm"}
_SKIP_DIR_NAMES = {".cache", ".git", "$recycle.bin", "system volume information"}


def _nat_sort_key(name: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def _refresh_cache_folder_map() -> dict[str, Path]:
    mapping = {}
    try:
        from album import get_app_cache_root
        croot = get_app_cache_root()
        for sub in croot.iterdir():
            if not sub.is_dir():
                continue
            meta = sub / ".source_meta"
            if meta.exists():
                try:
                    src = os.path.normcase(os.path.abspath(meta.read_text(encoding="utf-8").strip()))
                    mapping[src] = sub
                except Exception:
                    pass
    except Exception:
        pass
    return mapping


def _load_ratings_for_folder(cache_dir: Path | None) -> dict[str, int]:
    out = {}
    if not cache_dir:
        return out
    try:
        from cache_layout import get_meta_dir
        rf = get_meta_dir(cache_dir) / "ratings_cache.json"
        if rf.exists():
            data = json.loads(rf.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for fp, rec in data.items():
                    if isinstance(rec, list) and len(rec) >= 2:
                        out[os.path.normcase(os.path.abspath(fp))] = int(rec[1])
    except Exception:
        pass
    return out


def _rebuild_index(root_dir: str):
    global _INDEX_ROOT, _INDEX_ENTRIES, _FOLDER_CACHE_MAP
    if not root_dir or not os.path.isdir(root_dir):
        with _INDEX_LOCK:
            _INDEX_ROOT = ""
            _INDEX_ENTRIES = []
        _BRIDGE_SIGNALS.sig_index_ready.emit(0, 0)
        return

    root_p = Path(root_dir).resolve()
    cmap = _refresh_cache_folder_map()
    ratings_cache_by_dir: dict[str, dict[str, int]] = {}
    entries = []
    dir_cnt = 0
    file_cnt = 0

    def _walk(cur_path: Path, rel_prefix: str):
        nonlocal dir_cnt, file_cnt
        norm_dir = os.path.normcase(os.path.abspath(str(cur_path)))
        if norm_dir not in ratings_cache_by_dir:
            ratings_cache_by_dir[norm_dir] = _load_ratings_for_folder(cmap.get(norm_dir))
        dir_ratings = ratings_cache_by_dir[norm_dir]

        try:
            with os.scandir(cur_path) as it:
                for de in it:
                    name = de.name
                    if name.startswith(".__") or name.lower() in _SKIP_DIR_NAMES:
                        continue
                    rel = f"{rel_prefix}/{name}" if rel_prefix else name
                    try:
                        st = de.stat()
                        is_d = de.is_dir(follow_symlinks=False)
                        if is_d:
                            dir_cnt += 1
                            entries.append({
                                "rel": rel,
                                "parent": rel_prefix,
                                "name": name,
                                "is_dir": True,
                                "size": 0,
                                "ctime": st.st_ctime,
                                "mtime": st.st_mtime,
                                "ext": "",
                                "rating": 0,
                            })
                            _walk(Path(de.path), rel)
                        else:
                            file_cnt += 1
                            r_val = dir_ratings.get(os.path.normcase(os.path.abspath(de.path)), 0)
                            entries.append({
                                "rel": rel,
                                "parent": rel_prefix,
                                "name": name,
                                "is_dir": False,
                                "size": st.st_size,
                                "ctime": st.st_ctime,
                                "mtime": st.st_mtime,
                                "ext": os.path.splitext(name)[1].lower(),
                                "rating": r_val,
                            })
                    except OSError:
                        pass
        except OSError:
            pass

    _walk(root_p, "")
    with _INDEX_LOCK:
        _INDEX_ROOT = str(root_p)
        _INDEX_ENTRIES = entries
        _FOLDER_CACHE_MAP = cmap
    _BRIDGE_SIGNALS.sig_index_ready.emit(dir_cnt, file_cnt)


def _safe_resolve_under_root(rel_path: str) -> Path | None:
    if not _CURRENT_TARGET_DIR:
        return None
    root = Path(_CURRENT_TARGET_DIR).resolve()
    clean_rel = (rel_path or "").strip().lstrip("/\\")
    try:
        target = (root / clean_rel).resolve() if clean_rel else root
        if target == root or target.is_relative_to(root):
            return target
    except Exception:
        pass
    return None


def _get_disk_cached_thumb(file_path: Path) -> bytes | None:
    """优先直接读取本地 .cache/<文件夹>/thumbs/ 里的现成缩略图"""
    try:
        from cache_layout import get_thumbs_dir
        norm_dir = os.path.normcase(os.path.abspath(str(file_path.parent)))
        with _INDEX_LOCK:
            cdir = _FOLDER_CACHE_MAP.get(norm_dir)
        if not cdir:
            return None
        thumbs_dir = get_thumbs_dir(cdir)

        def _try_file(fp: Path) -> bytes | None:
            mt = os.path.getmtime(fp)
            ck = hashlib.md5(f"{fp}_{mt}".encode("utf-8")).hexdigest()
            cf = thumbs_dir / f"{ck}.jpg"
            if cf.exists():
                return cf.read_bytes()
            return None

        hit = _try_file(file_path)
        if hit:
            return hit

        if file_path.suffix.lower() in _RAW_EXTS:
            for ext in (".jpg", ".JPG", ".jpeg", ".JPEG"):
                comp = file_path.with_suffix(ext)
                if comp.exists():
                    hit2 = _try_file(comp)
                    if hit2:
                        return hit2
    except Exception:
        pass
    return None


def _get_all_lan_ips() -> list[tuple[str, str]]:
    virtual_kw = (
        "vmware", "vmnet", "virtualbox", "vbox", "vethernet", "hyper-v",
        "wsl", "docker", "clash", "mihomo", "sing-box", "tun", "tap",
        "wireguard", "zerotier", "tailscale", "radmin", "bluetooth", "蓝牙", "npcap"
    )
    candidates = []
    seen_ips = set()

    if os.name == "nt":
        try:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            raw = subprocess.check_output(["ipconfig"], startupinfo=si, timeout=2)
            txt = raw.decode("gbk", errors="ignore")

            cur_adapter = ""
            cur_ips = []
            has_gw = False

            def _flush():
                for ip in cur_ips:
                    if ip in seen_ips:
                        continue
                    if ip.startswith(("127.", "169.254.", "198.18.", "198.19.")):
                        continue
                    seen_ips.add(ip)
                    low_name = cur_adapter.lower()
                    is_virt = any(k in low_name for k in virtual_kw)
                    prio = 3 if is_virt else (0 if has_gw else 1)
                    short_name = cur_adapter.replace("无线局域网适配器", "WLAN").replace("以太网适配器", "以太网").strip()
                    candidates.append((prio, ip, short_name or "网卡"))

            for line in txt.splitlines():
                if not line.strip():
                    continue
                if not line[0].isspace() and line.rstrip().endswith(":"):
                    _flush()
                    cur_adapter = line.rstrip()[:-1].strip()
                    cur_ips = []
                    has_gw = False
                else:
                    low_l = line.lower()
                    if "ipv4" in low_l:
                        m = re.search(r"(\d{1,3}(?:\.\d{1,3}){3})", line)
                        if m:
                            cur_ips.append(m.group(1))
                    elif "默认网关" in line or "default gateway" in low_l:
                        m = re.search(r"(\d{1,3}(?:\.\d{1,3}){3})", line)
                        if m:
                            has_gw = True
            _flush()
        except Exception:
            pass

    for probe_ip in ("223.5.5.5", "192.168.1.1"):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((probe_ip, 80))
            ip = s.getsockname()[0]
            if ip and ip not in seen_ips and not ip.startswith(("127.", "169.254.", "198.18.", "198.19.")):
                seen_ips.add(ip)
                candidates.append((0, ip, "默认路由"))
        except Exception:
            pass
        finally:
            s.close()

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and ip not in seen_ips and not ip.startswith(("127.", "169.254.", "198.18.", "198.19.")):
                seen_ips.add(ip)
                candidates.append((2, ip, "本地网卡"))
    except Exception:
        pass

    if not candidates:
        return [("127.0.0.1", "本机回环")]

    candidates.sort(key=lambda x: (x[0], 0 if x[1].startswith("192.168.") else 1, x[1]))
    return [(ip, lbl) for _, ip, lbl in candidates]


# ==============================================================================
# 3. 移动端/iPad 网页前端 (支持大图灯箱 + 5 档排序 + 多选打包)
# ==============================================================================
HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
  <title>Anicrop Drive // 局域网私有云</title>
  <style>
    :root {
      --bg: #09090b; --panel: #121216; --card: #18181e; --card-hover: #202028;
      --border: #27272f; --accent: #38bdf8; --accent-dark: #0284c7;
      --green: #22c55e; --text: #f4f4f5; --muted: #a1a1aa; --dim: #71717a;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    html, body {
      height: 100%; background: var(--bg); color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei UI", sans-serif;
      -webkit-tap-highlight-color: transparent;
    }
    .app { display: flex; flex-direction: column; min-height: 100vh; }
    .sidebar { display: none; }
    .main { flex: 1; display: flex; flex-direction: column; min-width: 0; }

    .topbar {
      position: sticky; top: 0; z-index: 30;
      background: rgba(14, 14, 18, 0.90);
      backdrop-filter: blur(14px); -webkit-backdrop-filter: blur(14px);
      border-bottom: 1px solid var(--border);
      padding: 10px 14px;
    }
    .top-row { display: flex; align-items: center; gap: 8px; }
    .mob-brand { display: flex; align-items: center; justify-content: space-between; margin-bottom: 8px; }
    .brand-tag { color: var(--accent); font-size: 11px; font-weight: 800; letter-spacing: 1.2px; }
    .root-name { font-size: 15px; font-weight: 700; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 65vw; }

    .search-wrap { flex: 1; position: relative; display: flex; align-items: center; }
    .search-input {
      width: 100%; background: #18181f; border: 1px solid #32323c; border-radius: 10px;
      padding: 9px 34px 9px 12px; color: #fff; font-size: 13px; outline: none;
    }
    .search-input:focus { border-color: var(--accent); background: #1c1c24; }
    .search-clear {
      position: absolute; right: 8px; background: none; border: none; color: var(--dim);
      font-size: 14px; cursor: pointer; padding: 4px;
    }
    .icon-btn, .sel-ctrl {
      background: var(--card); border: 1px solid var(--border); color: var(--text);
      border-radius: 8px; padding: 7px 10px; font-size: 12px; font-weight: 600; cursor: pointer;
      white-space: nowrap; flex-shrink: 0; outline: none;
    }
    .icon-btn:hover, .sel-ctrl:hover { border-color: var(--accent); color: var(--accent); }
    .icon-btn.active { background: #0c4a6e; border-color: var(--accent-dark); color: var(--accent); }

    .mob-cats {
      display: flex; gap: 6px; overflow-x: auto; padding: 8px 14px 2px 14px; scrollbar-width: none;
    }
    .mob-cats::-webkit-scrollbar { display: none; }
    .cat-pill {
      background: var(--card); border: 1px solid var(--border); color: var(--muted);
      border-radius: 16px; padding: 5px 12px; font-size: 12px; font-weight: 600;
      white-space: nowrap; cursor: pointer; flex-shrink: 0;
    }
    .cat-pill.active { background: #0c4a6e; border-color: var(--accent-dark); color: var(--accent); }

    .subbar {
      display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap;
      gap: 8px; padding: 10px 14px 6px 14px;
    }
    .crumbs { display: flex; align-items: center; flex-wrap: wrap; gap: 4px; font-size: 13px; }
    .crumb { color: var(--accent); font-weight: 600; cursor: pointer; padding: 2px 4px; border-radius: 4px; }
    .crumb:hover { background: rgba(56, 189, 248, 0.12); }
    .crumb-sep { color: #52525b; }
    .sub-actions { display: flex; align-items: center; gap: 6px; margin-left: auto; flex-wrap: wrap; }
    .stats-txt { font-size: 12px; color: var(--dim); }

    .up-banner {
      display: none; margin: 6px 14px; padding: 10px 12px;
      background: #102318; border: 1px solid #166534; border-radius: 10px;
    }
    .up-track { height: 6px; background: #1e293b; border-radius: 3px; overflow: hidden; margin-top: 6px; }
    .up-fill { height: 100%; width: 0%; background: var(--green); transition: width .15s; }
    .up-txt { font-size: 12px; color: #86efac; font-weight: 600; }

    .mob-upload-bar { display: flex; gap: 8px; padding: 6px 14px 8px 14px; align-items: center; }
    .btn-up-primary {
      flex: 1; background: linear-gradient(135deg, #16a34a, #15803d); color: #fff;
      border: none; border-radius: 9px; padding: 10px 14px; font-size: 13px; font-weight: 700; cursor: pointer;
    }
    .sel-dest {
      background: var(--card); border: 1px solid var(--border); color: var(--text);
      border-radius: 9px; padding: 9px 8px; font-size: 12px; outline: none;
    }

    .content { flex: 1; padding: 6px 14px 96px 14px; }

    .chk-box {
      width: 20px; height: 20px; border-radius: 5px; border: 1.8px solid #52525b;
      background: rgba(18, 18, 22, 0.85); display: flex; align-items: center; justify-content: center;
      cursor: pointer; flex-shrink: 0; font-size: 12px; font-weight: 900; color: #fff;
    }
    .chk-box.checked { background: var(--accent-dark); border-color: var(--accent); }

    /* 列表视图 */
    .list-view .file-row {
      display: flex; align-items: center; justify-content: space-between; gap: 10px;
      background: var(--panel); border: 1px solid var(--border); border-radius: 10px;
      padding: 9px 12px; margin-bottom: 7px;
    }
    .list-view .file-row:hover { background: var(--card-hover); border-color: #3f3f46; }
    .list-view .file-row.folder { cursor: pointer; }
    .list-view .file-row.selected { border-color: var(--accent); background: #0c2638; }
    .list-view .file-row.downloaded { background: #0d1f15; border-color: #166534; }
    .row-left { display: flex; align-items: center; gap: 10px; min-width: 0; flex: 1; }
    .row-thumb {
      width: 44px; height: 44px; border-radius: 7px; object-fit: cover;
      background: #1f1f26; flex-shrink: 0; cursor: pointer;
    }
    .file-badge {
      width: 44px; height: 44px; border-radius: 7px; flex-shrink: 0;
      display: flex; align-items: center; justify-content: center;
      font-size: 11px; font-weight: 800; background: #1e293b; color: var(--accent);
      border: 1px solid #334155;
    }
    .file-badge.dir { background: #292011; color: #fbbf24; border-color: #78350f; font-size: 20px; }
    .file-badge.arc { background: #2b193d; color: #c084fc; border-color: #581c87; }
    .file-badge.vid { background: #2c141d; color: #fb7185; border-color: #881337; }
    .row-info { min-width: 0; flex: 1; }
    .row-name { font-size: 13.5px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .row-sub { font-size: 11px; color: var(--dim); margin-top: 2px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .star-tag { color: #fbbf24; font-weight: 700; margin-left: 4px; }
    .btn-dl {
      background: var(--accent-dark); color: #fff; border: none; border-radius: 7px;
      padding: 7px 13px; font-size: 12px; font-weight: 700; text-decoration: none; flex-shrink: 0; cursor: pointer;
    }
    .btn-dl:hover { background: #0369a1; }
    .btn-dl.done { background: #16a34a; }

    /* 网格视图 */
    .grid-view {
      display: grid; grid-template-columns: repeat(auto-fill, minmax(160px, 1fr)); gap: 12px;
    }
    .grid-card {
      position: relative; background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
      padding: 10px; display: flex; flex-direction: column; gap: 8px;
      transition: transform .12s, border-color .12s, background .12s;
    }
    .grid-card:hover { background: var(--card-hover); border-color: #3f3f46; transform: translateY(-2px); }
    .grid-card.folder { cursor: pointer; }
    .grid-card.selected { border-color: var(--accent); background: #0c2638; }
    .grid-card.downloaded { background: #0d1f15; border-color: #166534; }
    .grid-chk { position: absolute; top: 14px; left: 14px; z-index: 4; }
    .grid-star {
      position: absolute; top: 14px; right: 14px; z-index: 4;
      background: rgba(0,0,0,0.72); border: 1px solid #fbbf24; color: #fbbf24;
      border-radius: 5px; padding: 1px 5px; font-size: 10px; font-weight: 700;
    }
    .grid-preview {
      width: 100%; height: 118px; border-radius: 8px; background: #0e0e12;
      display: flex; align-items: center; justify-content: center; overflow: hidden; cursor: pointer;
    }
    .grid-preview img { width: 100%; height: 100%; object-fit: cover; display: block; }
    .grid-preview .big-icon { font-size: 40px; }
    .grid-preview .ext-pill {
      padding: 8px 14px; border-radius: 8px; font-size: 13px; font-weight: 800;
      background: #1e293b; color: var(--accent); border: 1px solid #334155;
    }
    .grid-preview .ext-pill.arc { background: #2b193d; color: #c084fc; border-color: #581c87; }
    .grid-preview .ext-pill.vid { background: #2c141d; color: #fb7185; border-color: #881337; }
    .grid-name {
      font-size: 12.5px; font-weight: 600; color: var(--text);
      white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }
    .grid-foot { display: flex; align-items: center; justify-content: space-between; gap: 6px; margin-top: auto; }
    .grid-size { font-size: 11px; color: var(--dim); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .grid-dl {
      background: #1e293b; color: var(--accent); border: 1px solid #0369a1;
      border-radius: 6px; padding: 4px 10px; font-size: 11px; font-weight: 700; text-decoration: none;
    }
    .grid-dl:hover { background: var(--accent-dark); color: #fff; }
    .grid-dl.done { background: #16a34a; border-color: #16a34a; color: #fff; }

    /* 批量操作浮动条 */
    .batch-dock {
      display: none; position: fixed; bottom: 16px; left: 50%; transform: translateX(-50%);
      z-index: 60; background: rgba(20, 20, 26, 0.95); backdrop-filter: blur(12px);
      border: 1px solid var(--accent-dark); border-radius: 14px;
      padding: 10px 16px; gap: 10px; align-items: center; flex-wrap: wrap;
      box-shadow: 0 10px 30px rgba(0,0,0,0.75); max-width: 94vw;
    }
    .batch-dock.show { display: flex; }
    .batch-info { font-size: 13px; font-weight: 700; color: var(--accent); margin-right: 4px; }
    .btn-zip {
      background: linear-gradient(135deg, #7c3aed, #6d28d9); color: #fff; border: none;
      border-radius: 8px; padding: 8px 14px; font-size: 12.5px; font-weight: 700; cursor: pointer;
    }

    /* 灯箱 */
    .lightbox {
      display: none; position: fixed; inset: 0; z-index: 100;
      background: rgba(5, 5, 8, 0.96); flex-direction: column;
    }
    .lightbox.open { display: flex; }
    .lb-stage {
      flex: 1; position: relative; overflow: hidden;
      display: flex; align-items: center; justify-content: center;
      touch-action: none; cursor: grab;
    }
    .lb-stage:active { cursor: grabbing; }
    .lb-img {
      max-width: 96vw; max-height: 82vh; object-fit: contain;
      transform-origin: center center; transition: transform 0.05s linear;
      user-select: none; -webkit-user-drag: none;
    }
    .lb-loading {
      position: absolute; top: 14px; left: 50%; transform: translateX(-50%);
      background: rgba(14,14,18,0.88); border: 1px solid var(--accent-dark); color: var(--accent);
      padding: 5px 14px; border-radius: 16px; font-size: 12px; font-weight: 600; display: none;
    }
    .lb-bar {
      display: flex; align-items: center; justify-content: center; gap: 8px; flex-wrap: wrap;
      background: var(--panel); border-top: 1px solid var(--border); padding: 10px 14px;
    }
    .lb-name { font-size: 12.5px; font-weight: 600; color: var(--text); max-width: 240px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

    @media (min-width: 768px) {
      .app { flex-direction: row; height: 100vh; overflow: hidden; }
      .sidebar {
        display: flex; flex-direction: column; width: 236px; flex-shrink: 0;
        background: var(--panel); border-right: 1px solid var(--border);
        padding: 16px 12px; gap: 12px;
      }
      .side-brand { padding: 4px 6px 10px 6px; border-bottom: 1px solid var(--border); }
      .side-title { font-size: 17px; font-weight: 800; color: var(--text); margin-top: 2px; }
      .side-root { font-size: 11px; color: var(--dim); margin-top: 4px; word-break: break-all; }
      .nav-list { display: flex; flex-direction: column; gap: 4px; }
      .nav-item {
        display: flex; align-items: center; gap: 10px; padding: 9px 12px;
        border-radius: 8px; font-size: 13px; font-weight: 600; color: var(--muted);
        cursor: pointer; border: 1px solid transparent; transition: all .12s;
      }
      .nav-item:hover { background: var(--card); color: var(--text); }
      .nav-item.active { background: #0c4a6e; border-color: var(--accent-dark); color: var(--accent); }
      .side-upload {
        margin-top: auto; background: var(--card); border: 1px dashed #3f3f46;
        border-radius: 10px; padding: 12px; display: flex; flex-direction: column; gap: 8px;
      }
      .side-upload.dragover { border-color: var(--accent); background: #0c4a6e; }
      .side-stats { font-size: 11px; color: var(--dim); padding: 0 4px; line-height: 1.5; }
      .main { height: 100vh; overflow-y: auto; }
      .mob-brand, .mob-cats, .mob-upload-bar { display: none; }
      .topbar { padding: 12px 20px; }
      .subbar { padding: 12px 20px 8px 20px; }
      .content { padding: 8px 20px 96px 20px; }
    }
    .empty { text-align: center; color: var(--dim); padding: 48px 10px; font-size: 14px; grid-column: 1 / -1; }
  </style>
</head>
<body>
  <div class="app">
    <aside class="sidebar">
      <div class="side-brand">
        <div class="brand-tag">ANICROP DRIVE</div>
        <div class="side-title">☁️ 局域网私有云</div>
        <div class="side-root">挂载根目录: __ROOT_NAME__</div>
      </div>

      <div class="nav-list">
        <div class="nav-item active" id="nav_all" onclick="setCat('all')"><span>📁</span><span>全部文件</span></div>
        <div class="nav-item" id="nav_img" onclick="setCat('img')"><span>🖼️</span><span>图片 &amp; RAW</span></div>
        <div class="nav-item" id="nav_arc" onclick="setCat('arc')"><span>🗜️</span><span>压缩包 (RAR/ZIP)</span></div>
        <div class="nav-item" id="nav_vid" onclick="setCat('vid')"><span>🎬</span><span>视频素材</span></div>
        <div class="nav-item" id="nav_other" onclick="setCat('other')"><span>📄</span><span>其他文件</span></div>
      </div>

      <div class="side-upload" id="dropZone">
        <div style="font-size:12px;font-weight:700;color:#e4e4e7;">📤 传文件到电脑</div>
        <select id="sideUploadDest" class="sel-dest" onchange="syncUploadDest(this.value)">
          <option value="current">传到当前浏览目录</option>
          <option value="__inbox__">传到 mobile_upload</option>
        </select>
        <button class="btn-up-primary" onclick="document.getElementById('uploadInput').click()">选择 / 拖入文件</button>
      </div>

      <div class="side-stats" id="sideStats">Everything 索引就绪</div>
    </aside>

    <main class="main">
      <header class="topbar">
        <div class="mob-brand">
          <div>
            <div class="brand-tag">ANICROP DRIVE</div>
            <div class="root-name">☁️ __ROOT_NAME__</div>
          </div>
          <button class="icon-btn" onclick="refreshIndex()">🔄 刷新</button>
        </div>
        <div class="top-row">
          <div class="search-wrap">
            <input id="searchInput" class="search-input" type="search"
                   placeholder="🔍 Everything 全局秒搜（文件名 / 路径 / .cr3 .rw2 .rar）..."
                   oninput="onSearchInput()">
            <button class="search-clear" onclick="clearSearch()">✕</button>
          </div>
          <button class="icon-btn" id="btnViewToggle" onclick="toggleViewMode()">▦ 网格</button>
          <button class="icon-btn" id="btnDeskRefresh" onclick="refreshIndex()" style="display:none;">🔄 刷新索引</button>
        </div>
      </header>

      <div class="mob-cats">
        <div class="cat-pill active" id="pill_all" onclick="setCat('all')">📁 全部</div>
        <div class="cat-pill" id="pill_img" onclick="setCat('img')">🖼️ 图片/RAW</div>
        <div class="cat-pill" id="pill_arc" onclick="setCat('arc')">🗜️ 压缩包</div>
        <div class="cat-pill" id="pill_vid" onclick="setCat('vid')">🎬 视频</div>
        <div class="cat-pill" id="pill_other" onclick="setCat('other')">📄 其他</div>
      </div>

      <div class="mob-upload-bar">
        <select id="mobUploadDest" class="sel-dest" onchange="syncUploadDest(this.value)">
          <option value="current">存当前目录</option>
          <option value="__inbox__">存 mobile_upload</option>
        </select>
        <button class="btn-up-primary" onclick="document.getElementById('uploadInput').click()">📤 选文件回传电脑</button>
      </div>
      <input type="file" id="uploadInput" multiple style="display:none;" onchange="handleUpload(this.files)">

      <div class="up-banner" id="upBox">
        <div class="up-txt" id="upTxt">准备上传...</div>
        <div class="up-track"><div class="up-fill" id="upFill"></div></div>
      </div>

      <div class="subbar">
        <div class="crumbs" id="crumbBar"></div>
        <div class="sub-actions">
          <span class="stats-txt" id="statsTxt"></span>
          <select id="fmtSelect" class="sel-ctrl" onchange="onFilterChanged()">
            <option value="all">全部格式</option>
            <option value="jpg">仅 JPG / 常规图</option>
            <option value="raw">仅 RAW 原片</option>
          </select>
          <select id="sortSelect" class="sel-ctrl" onchange="onFilterChanged()">
            <option value="ctime_desc">创建日期 (新→旧)</option>
            <option value="ctime_asc">创建日期 (旧→新)</option>
            <option value="name">文件名 (A→Z)</option>
            <option value="size_desc">文件大小 (大→小)</option>
            <option value="rating">⭐ 打星优先 (高→低)</option>
          </select>
          <button class="icon-btn" onclick="toggleSelectAll()">☑ 全选</button>
        </div>
      </div>

      <div class="content">
        <div id="listBox" class="list-view"></div>
        <div id="loadMoreBox" style="display:none;text-align:center;padding:18px 0;">
          <button class="icon-btn" id="btnLoadMore" onclick="loadMore()" style="padding:9px 22px;">⬇ 加载更多</button>
        </div>
      </div>
    </main>
  </div>

  <div class="batch-dock" id="batchDock">
    <span class="batch-info" id="batchInfo">已选 0 个文件</span>
    <button class="btn-dl" onclick="batchDirectDownload()">⚡ 逐个直下</button>
    <button class="btn-zip" onclick="batchZipDownload()">📦 纯镜像秒解包下载</button>
    <button class="icon-btn" onclick="clearSelection()">取消</button>
  </div>

  <!-- 灯箱 -->
  <div class="lightbox" id="lightbox">
    <div class="lb-stage" id="lbStage">
      <div class="lb-loading" id="lbLoading">正在加载完整高清图...</div>
      <button class="icon-btn" onclick="event.stopPropagation();stepLightbox(-1)" style="position:absolute;left:12px;z-index:10;padding:12px 14px;font-size:18px;opacity:0.78;">‹</button>
      <img id="lbImg" class="lb-img" src="" onload="document.getElementById('lbLoading').style.display='none'">
      <button class="icon-btn" onclick="event.stopPropagation();stepLightbox(1)" style="position:absolute;right:12px;z-index:10;padding:12px 14px;font-size:18px;opacity:0.78;">›</button>
    </div>
    <div class="lb-bar">
      <span class="lb-name" id="lbName"></span>
      <span class="stats-txt" id="lbCounter"></span>
      <button class="icon-btn" onclick="stepLightbox(-1)">‹ 上一张</button>
      <button class="icon-btn" onclick="stepLightbox(1)">下一张 ›</button>
      <button class="icon-btn" onclick="zoomLightbox(1.4)">🔍 放大</button>
      <button class="icon-btn" onclick="resetLightboxZoom()">还原 1:1</button>
      <a id="lbDl" class="btn-dl" href="#" download>⬇ 下载原文件</a>
      <button class="icon-btn" onclick="closeLightbox()">✕ 关闭</button>
    </div>
  </div>

  <script>
    let curDir = "";
    let curCat = "all";
    let viewMode = window.innerWidth >= 768 ? "grid" : "list";
    let uploadDestVal = "current";
    let searchTimer = null;
    let curItems = [];
    let curOffset = 0;
    let hasMore = false;
    let isLoadingMore = false;
    let totalCountAll = 0;
    let selectedMap = new Map();

    const IMG_EXTS = new Set([".jpg",".jpeg",".png",".webp",".bmp",".cr3",".cr2",".arw",".nef",".dng",".orf",".rw2"]);
    const ARC_EXTS = new Set([".zip",".rar",".7z",".tar",".gz"]);
    const VID_EXTS = new Set([".mp4",".mov",".mkv",".avi",".webm"]);

    const deskRefBtn = document.getElementById("btnDeskRefresh");
    if (deskRefBtn && window.innerWidth >= 768) {
      deskRefBtn.style.display = "inline-block";
    }

    function updateViewBtn() {
      const b = document.getElementById("btnViewToggle");
      if (b) b.innerText = viewMode === "grid" ? "☰ 列表" : "▦ 网格";
    }
    updateViewBtn();

    function toggleViewMode() {
      viewMode = (viewMode === "grid") ? "list" : "grid";
      updateViewBtn();
      renderItems();
    }

    function syncUploadDest(v) {
      uploadDestVal = v;
      document.getElementById("sideUploadDest").value = v;
      document.getElementById("mobUploadDest").value = v;
    }

    function fmtSize(b) {
      if (b < 1024) return b + " B";
      if (b < 1048576) return (b / 1024).toFixed(1) + " KB";
      if (b < 1073741824) return (b / 1048576).toFixed(1) + " MB";
      return (b / 1073741824).toFixed(2) + " GB";
    }

    function escHtml(s) {
      return String(s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;");
    }

    function setCat(c) {
      curCat = c;
      for (const k of ["all","img","arc","vid","other"]) {
        const n = document.getElementById("nav_" + k);
        const p = document.getElementById("pill_" + k);
        if (n) n.classList.toggle("active", k === c);
        if (p) p.classList.toggle("active", k === c);
      }
      loadList();
    }

    function onFilterChanged() { loadList(); }

    function enterDir(d) {
      curDir = d;
      curCat = "all";
      for (const k of ["all","img","arc","vid","other"]) {
        const n = document.getElementById("nav_" + k);
        const p = document.getElementById("pill_" + k);
        if (n) n.classList.toggle("active", k === "all");
        if (p) p.classList.toggle("active", k === "all");
      }
      document.getElementById("searchInput").value = "";
      loadList();
    }

    function clearSearch() {
      document.getElementById("searchInput").value = "";
      loadList();
    }

    function onSearchInput() {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(loadList, 160);
    }

    async function refreshIndex() {
      document.getElementById("statsTxt").innerText = "索引重建中...";
      await fetch("/api/refresh", { method: "POST" });
      loadList();
    }

    function renderCrumbs(q) {
      const bar = document.getElementById("crumbBar");
      if (!bar) return;
      if (q) {
        bar.innerHTML = `<span class="crumb" onclick="clearSearch()">🏠 根目录</span> <span class="crumb-sep">›</span> <span style="color:#4ade80;font-weight:700;">Everything 搜索: "${escHtml(q)}"</span>`;
        return;
      }
      if (curCat !== "all") {
        const names = { img:"🖼️ 全部图片 & RAW", arc:"🗜️ 全部压缩包", vid:"🎬 全部视频", other:"📄 其他文件" };
        bar.innerHTML = `<span class="crumb" onclick="enterDir('')">🏠 根目录</span> <span class="crumb-sep">›</span> <span style="color:var(--accent);font-weight:700;">${names[curCat]}</span>`;
        return;
      }
      const parts = curDir ? curDir.split("/") : [];
      let html = `<span class="crumb" onclick="enterDir('')">🏠 根目录</span>`;
      let acc = "";
      for (const p of parts) {
        acc = acc ? (acc + "/" + p) : p;
        const target = acc;
        html += ` <span class="crumb-sep">›</span> <span class="crumb" onclick="enterDir('${escHtml(target)}')">${escHtml(p)}</span>`;
      }
      bar.innerHTML = html;
    }

    function updateLoadMoreUI() {
      const lmBox = document.getElementById("loadMoreBox");
      const lmBtn = document.getElementById("btnLoadMore");
      if (!lmBox || !lmBtn) return;
      if (hasMore) {
        lmBox.style.display = "block";
        lmBtn.innerText = isLoadingMore ? "⏳ 正在加载..." : `⬇ 加载更多 (已加载 ${curItems.length} / ${totalCountAll})`;
      } else {
        lmBox.style.display = "none";
      }
    }

    async function loadList() {
      try {
        curOffset = 0;
        hasMore = false;
        isLoadingMore = false;
        const q = document.getElementById("searchInput").value.trim();
        const sort = document.getElementById("sortSelect").value;
        const fmt = document.getElementById("fmtSelect").value;
        renderCrumbs(q);
        const url = `/api/list?dir=${encodeURIComponent(curDir)}&q=${encodeURIComponent(q)}&sort=${sort}&cat=${curCat}&fmt=${fmt}&offset=0&limit=200`;
        const resp = await fetch(url);
        if (!resp.ok) throw new Error("HTTP " + resp.status);
        const data = await resp.json();
        curItems = data.items || [];
        curOffset = curItems.length;
        hasMore = Boolean(data.has_more);
        totalCountAll = data.total || curItems.length;
        const statStr = `${data.dir_count} 文件夹 · ${data.file_count} 文件`;
        document.getElementById("statsTxt").innerText = statStr;
        const ss = document.getElementById("sideStats");
        if (ss) ss.innerText = `当前视图: ${statStr}`;
        renderItems(0);
      } catch (err) {
        document.getElementById("listBox").innerHTML = `<div class="empty">⚠️ 加载异常: ${escHtml(err.message || err)}</div>`;
      }
    }

    async function loadMore() {
      if (!hasMore || isLoadingMore) return;
      isLoadingMore = true;
      updateLoadMoreUI();
      try {
        const q = document.getElementById("searchInput").value.trim();
        const sort = document.getElementById("sortSelect").value;
        const fmt = document.getElementById("fmtSelect").value;
        const url = `/api/list?dir=${encodeURIComponent(curDir)}&q=${encodeURIComponent(q)}&sort=${sort}&cat=${curCat}&fmt=${fmt}&offset=${curOffset}&limit=200`;
        const resp = await fetch(url);
        if (!resp.ok) throw new Error("HTTP " + resp.status);
        const data = await resp.json();
        const batch = data.items || [];
        const startIdx = curItems.length;
        curItems = curItems.concat(batch);
        curOffset = curItems.length;
        hasMore = Boolean(data.has_more);
        isLoadingMore = false;
        renderItems(startIdx);
      } catch (err) {
        isLoadingMore = false;
        updateLoadMoreUI();
      }
    }

    function renderItems(startIdx = 0) {
      const q = document.getElementById("searchInput").value.trim();
      const box = document.getElementById("listBox");
      box.className = (viewMode === "grid") ? "grid-view" : "list-view";

      if (!curItems.length) {
        box.innerHTML = `<div class="empty">当前目录下没有匹配的文件</div>`;
        updateBatchDock();
        updateLoadMoreUI();
        return;
      }

      let html = "";
      const isGlobal = Boolean(q) || curCat !== "all";
      for (let i = startIdx; i < curItems.length; i++) {
        const it = curItems[i];
        const relEsc = escHtml(it.rel);
        const nameEsc = escHtml(it.name);
        const dlUrl = `/file/${encodeURIComponent(it.rel)}`;
        const isImg = IMG_EXTS.has(it.ext);
        const isArc = ARC_EXTS.has(it.ext);
        const isVid = VID_EXTS.has(it.ext);
        const badgeCls = isArc ? "arc" : (isVid ? "vid" : "");
        const extLabel = escHtml((it.ext || "FILE").replace(".","").toUpperCase().slice(0,5));
        const isSel = selectedMap.has(it.rel);
        const starStr = it.rating > 0 ? "★".repeat(it.rating) : "";

        if (viewMode === "grid") {
          if (it.is_dir) {
            html += `
              <div class="grid-card folder" onclick="enterDir('${relEsc}')">
                <div class="grid-preview"><span class="big-icon">📁</span></div>
                <div class="grid-name" title="${nameEsc}">${nameEsc}</div>
                <div class="grid-foot"><span class="grid-size">${isGlobal ? escHtml(it.parent || "根目录") : "文件夹"}</span></div>
              </div>`;
          } else {
            const pvHtml = isImg
              ? `<img src="/thumb?rel=${encodeURIComponent(it.rel)}" loading="lazy" onclick="openLightbox('${relEsc}','${nameEsc}')">`
              : `<span class="ext-pill ${badgeCls}">${extLabel}</span>`;
            const starHtml = starStr ? `<span class="grid-star">${starStr}</span>` : "";
            html += `
              <div class="grid-card ${isSel ? "selected" : ""}" id="card_${i}">
                <div class="chk-box grid-chk ${isSel ? "checked" : ""}" onclick="event.stopPropagation();toggleSelect(${i})">${isSel ? "✓" : ""}</div>
                ${starHtml}
                <div class="grid-preview">${pvHtml}</div>
                <div class="grid-name" title="${nameEsc}">${nameEsc}</div>
                <div class="grid-foot">
                  <span class="grid-size">${fmtSize(it.size)}</span>
                  <a href="${dlUrl}" download="${nameEsc}" class="grid-dl" onclick="markDl(this,'card_${i}')">⬇ 直下</a>
                </div>
              </div>`;
          }
        } else {
          if (it.is_dir) {
            html += `
              <div class="file-row folder" onclick="enterDir('${relEsc}')">
                <div class="row-left">
                  <div class="file-badge dir">📁</div>
                  <div class="row-info">
                    <div class="row-name">${nameEsc}</div>
                    <div class="row-sub">${isGlobal ? "路径: " + escHtml(it.parent || "根目录") : "文件夹 · 点击进入"}</div>
                  </div>
                </div>
                <span style="color:var(--dim);font-size:18px;">›</span>
              </div>`;
          } else {
            const iconHtml = isImg
              ? `<img class="row-thumb" src="/thumb?rel=${encodeURIComponent(it.rel)}" loading="lazy" onclick="openLightbox('${relEsc}','${nameEsc}')">`
              : `<div class="file-badge ${badgeCls}">${extLabel}</div>`;
            const pathMeta = isGlobal ? `${escHtml(it.parent || "根目录")} · ` : "";
            const starHtml = starStr ? `<span class="star-tag">${starStr}</span>` : "";
            html += `
              <div class="file-row ${isSel ? "selected" : ""}" id="card_${i}">
                <div class="row-left">
                  <div class="chk-box ${isSel ? "checked" : ""}" onclick="event.stopPropagation();toggleSelect(${i})">${isSel ? "✓" : ""}</div>
                  ${iconHtml}
                  <div class="row-info">
                    <div class="row-name">${nameEsc}${starHtml}</div>
                    <div class="row-sub">${pathMeta}${fmtSize(it.size)}</div>
                  </div>
                </div>
                <a href="${dlUrl}" download="${nameEsc}" class="btn-dl" onclick="markDl(this,'card_${i}')">⬇ 直下</a>
              </div>`;
          }
        }
      }
      if (startIdx === 0) box.innerHTML = html;
      else box.insertAdjacentHTML("beforeend", html);
      updateBatchDock();
      updateLoadMoreUI();
    }

    function _checkScrollLoadMore(el) {
      if (!hasMore || isLoadingMore) return;
      const scrollBottom = el === window
        ? (window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 450)
        : (el.scrollTop + el.clientHeight >= el.scrollHeight - 450);
      if (scrollBottom) loadMore();
    }
    window.addEventListener("scroll", () => _checkScrollLoadMore(window), { passive: true });
    const mainEl = document.querySelector(".main");
    if (mainEl) mainEl.addEventListener("scroll", () => _checkScrollLoadMore(mainEl), { passive: true });

    function toggleSelect(i) {
      const it = curItems[i];
      if (!it || it.is_dir) return;
      if (selectedMap.has(it.rel)) selectedMap.delete(it.rel);
      else selectedMap.set(it.rel, { name: it.name, size: it.size });
      renderItems();
    }

    function toggleSelectAll() {
      const files = curItems.filter(it => !it.is_dir);
      if (!files.length) return;
      const allSel = files.every(it => selectedMap.has(it.rel));
      if (allSel) files.forEach(it => selectedMap.delete(it.rel));
      else files.forEach(it => selectedMap.set(it.rel, { name: it.name, size: it.size }));
      renderItems();
    }

    function clearSelection() {
      selectedMap.clear();
      renderItems();
    }

    function updateBatchDock() {
      const dock = document.getElementById("batchDock");
      if (!dock) return;
      if (selectedMap.size === 0) {
        dock.classList.remove("show");
        return;
      }
      let totalB = 0;
      selectedMap.forEach(v => totalB += v.size);
      document.getElementById("batchInfo").innerText = `已选 ${selectedMap.size} 个 (${fmtSize(totalB)})`;
      dock.classList.add("show");
    }

    function batchDirectDownload() {
      const entries = Array.from(selectedMap.entries());
      entries.forEach(([rel, info], idx) => {
        setTimeout(() => {
          const a = document.createElement("a");
          a.href = `/file/${encodeURIComponent(rel)}`;
          a.download = info.name;
          document.body.appendChild(a);
          a.click();
          a.remove();
        }, idx * 350);
      });
    }

    async function batchZipDownload() {
      const rels = Array.from(selectedMap.keys());
      if (!rels.length) return;
      const dock = document.getElementById("batchDock");
      const info = document.getElementById("batchInfo");
      const oldTxt = info.innerText;
      info.innerText = "⚡ 正在生成 ZIP_STORED 秒解包...";
      try {
        const resp = await fetch("/api/zip_ticket", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ files: rels })
        });
        const data = await resp.json();
        if (data && data.url) {
          window.location.href = data.url;
          info.innerText = "🎉 正在下载专属秒解包！";
        } else {
          info.innerText = "❌ 打包失败";
        }
      } catch (e) {
        info.innerText = "❌ 网络异常";
      }
      setTimeout(() => info.innerText = oldTxt, 4000);
    }

    // ===== 高清完整图灯箱 (跟手锚点放大 + 边界锁死 + 微信/QQ 滑动动画 + 缩略图秒顶 + 页面级缓存) =====
    let lbScale = 1, lbX = 0, lbY = 0;
    let lbDrag = false, lbStartX = 0, lbStartY = 0;
    let pinchDist0 = 0;
    let lbPhotoList = [], lbCurIdx = -1;
    let swipeX0 = 0, swipeY0 = 0, swipeDx = 0, isSwiping = false;
    let lbLoadToken = 0;
    const previewCache = new Map();
    const previewInflight = new Map();

    const stage = document.getElementById("lbStage");
    const lbImgEl = document.getElementById("lbImg");

    function clampLbPan() {
      const bw = lbImgEl.clientWidth || 0;
      const bh = lbImgEl.clientHeight || 0;
      const maxX = Math.max(0, (bw * lbScale - stage.clientWidth) / 2);
      const maxY = Math.max(0, (bh * lbScale - stage.clientHeight) / 2);
      lbX = Math.max(-maxX, Math.min(maxX, lbX));
      lbY = Math.max(-maxY, Math.min(maxY, lbY));
    }

    function applyLbTransform(withAnim = false) {
      lbImgEl.style.transition = withAnim ? "transform 0.22s cubic-bezier(0.22, 1, 0.36, 1), opacity 0.18s ease" : "none";
      lbImgEl.style.transform = `translate3d(${lbX}px, ${lbY}px, 0) scale(${lbScale})`;
    }

    function resetLightboxZoom(withAnim = false) {
      lbScale = 1; lbX = 0; lbY = 0;
      lbImgEl.style.opacity = "1";
      applyLbTransform(withAnim);
    }

    function zoomLightboxAt(mult, clientX, clientY, withAnim = false) {
      const rect = stage.getBoundingClientRect();
      const cx = rect.left + rect.width / 2;
      const cy = rect.top + rect.height / 2;
      const ax = (clientX !== undefined ? clientX : cx) - cx;
      const ay = (clientY !== undefined ? clientY : cy) - cy;

      const oldScale = lbScale;
      const newScale = Math.max(1.0, Math.min(8.0, oldScale * mult));
      if (newScale <= 1.01) {
        lbScale = 1.0; lbX = 0; lbY = 0;
      } else {
        const ratio = newScale / oldScale;
        lbX = ax - (ax - lbX) * ratio;
        lbY = ay - (ay - lbY) * ratio;
        lbScale = newScale;
        clampLbPan();
      }
      applyLbTransform(withAnim);
    }

    function zoomLightbox(mult) {
      zoomLightboxAt(mult, undefined, undefined, true);
    }

    function fetchFullPreviewCached(rel) {
      if (previewCache.has(rel)) return Promise.resolve(previewCache.get(rel));
      if (previewInflight.has(rel)) return previewInflight.get(rel);
      const p = fetch(`/preview?rel=${encodeURIComponent(rel)}`)
        .then(r => { if (!r.ok) throw new Error("preview failed"); return r.blob(); })
        .then(blob => {
          const url = URL.createObjectURL(blob);
          previewCache.set(rel, url);
          previewInflight.delete(rel);
          return url;
        })
        .catch(() => { previewInflight.delete(rel); return null; });
      previewInflight.set(rel, p);
      return p;
    }

    function prefetchNeighbor(idx) {
      if (idx < 0 || idx >= lbPhotoList.length) return;
      const rel = lbPhotoList[idx].rel;
      if (!previewCache.has(rel) && !previewInflight.has(rel)) fetchFullPreviewCached(rel);
    }

    function _loadLightboxByIdx(idx, enterDir = 0) {
      if (idx < 0 || idx >= lbPhotoList.length) return;
      lbCurIdx = idx;
      const it = lbPhotoList[idx];
      const token = ++lbLoadToken;

      document.getElementById("lbName").innerText = it.name;
      const lc = document.getElementById("lbCounter");
      if (lc) lc.innerText = `${idx + 1} / ${lbPhotoList.length}`;
      const dl = document.getElementById("lbDl");
      dl.href = `/file/${encodeURIComponent(it.rel)}`;
      dl.download = it.name;

      lbScale = 1; lbY = 0;
      lbX = enterDir === 0 ? 0 : (enterDir > 0 ? Math.min(180, stage.clientWidth * 0.35) : -Math.min(180, stage.clientWidth * 0.35));
      lbImgEl.style.opacity = enterDir === 0 ? "1" : "0.35";
      applyLbTransform(false);

      const loadingEl = document.getElementById("lbLoading");
      if (previewCache.has(it.rel)) {
        loadingEl.style.display = "none";
        lbImgEl.src = previewCache.get(it.rel);
        prefetchNeighbor(idx + 1);
        prefetchNeighbor(idx - 1);
      } else {
        lbImgEl.src = `/thumb?rel=${encodeURIComponent(it.rel)}`;
        loadingEl.style.display = "block";
        fetchFullPreviewCached(it.rel).then(blobUrl => {
          if (token !== lbLoadToken) return;
          loadingEl.style.display = "none";
          if (blobUrl) lbImgEl.src = blobUrl;
          prefetchNeighbor(idx + 1);
          prefetchNeighbor(idx - 1);
        });
      }

      if (enterDir !== 0) {
        requestAnimationFrame(() => {
          requestAnimationFrame(() => {
            lbX = 0;
            lbImgEl.style.opacity = "1";
            applyLbTransform(true);
          });
        });
      }
    }

    function openLightbox(rel, name) {
      lbPhotoList = curItems.filter(it => !it.is_dir && IMG_EXTS.has(it.ext));
      const idx = lbPhotoList.findIndex(it => it.rel === rel);
      document.getElementById("lightbox").classList.add("open");
      if (idx >= 0) _loadLightboxByIdx(idx, 0);
      else { lbPhotoList = [{ rel, name }]; _loadLightboxByIdx(0, 0); }
    }

    function stepLightbox(delta) {
      if (!lbPhotoList.length) return;
      const nxt = lbCurIdx + delta;
      if (nxt < 0 || nxt >= lbPhotoList.length) {
        lbX = 0; lbImgEl.style.opacity = "1";
        applyLbTransform(true);
        return;
      }
      lbImgEl.style.transition = "transform 0.16s ease-out, opacity 0.15s ease-out";
      lbImgEl.style.transform = `translate3d(${delta > 0 ? -stage.clientWidth * 0.45 : stage.clientWidth * 0.45}px, 0, 0) scale(1)`;
      lbImgEl.style.opacity = "0";
      setTimeout(() => _loadLightboxByIdx(nxt, delta), 130);
    }

    function closeLightbox() {
      lbLoadToken++;
      document.getElementById("lightbox").classList.remove("open");
      document.getElementById("lbLoading").style.display = "none";
      lbImgEl.src = "";
    }

    window.addEventListener("keydown", e => {
      if (!document.getElementById("lightbox").classList.contains("open")) return;
      if (e.key === "ArrowLeft") stepLightbox(-1);
      else if (e.key === "ArrowRight") stepLightbox(1);
      else if (e.key === "Escape") closeLightbox();
    });

    stage.addEventListener("wheel", e => {
      e.preventDefault();
      zoomLightboxAt(e.deltaY < 0 ? 1.18 : 0.85, e.clientX, e.clientY, false);
    }, { passive: false });

    stage.addEventListener("dblclick", e => {
      if (lbScale > 1.15) resetLightboxZoom(true);
      else zoomLightboxAt(2.5, e.clientX, e.clientY, true);
    });

    stage.addEventListener("mousedown", e => {
      if (lbScale <= 1.01) return;
      lbDrag = true; lbStartX = e.clientX - lbX; lbStartY = e.clientY - lbY;
    });
    window.addEventListener("mousemove", e => {
      if (!lbDrag) return;
      lbX = e.clientX - lbStartX; lbY = e.clientY - lbStartY;
      clampLbPan();
      applyLbTransform(false);
    });
    window.addEventListener("mouseup", () => { lbDrag = false; });

    stage.addEventListener("touchstart", e => {
      if (e.touches.length === 1) {
        if (lbScale > 1.02) {
          lbDrag = true; isSwiping = false;
          lbStartX = e.touches[0].clientX - lbX;
          lbStartY = e.touches[0].clientY - lbY;
        } else {
          lbDrag = false; isSwiping = true;
          swipeX0 = e.touches[0].clientX;
          swipeY0 = e.touches[0].clientY;
          swipeDx = 0;
        }
      } else if (e.touches.length === 2) {
        lbDrag = false; isSwiping = false;
        pinchDist0 = Math.hypot(
          e.touches[0].clientX - e.touches[1].clientX,
          e.touches[0].clientY - e.touches[1].clientY
        );
        pinchMidX = (e.touches[0].clientX + e.touches[1].clientX) / 2;
        pinchMidY = (e.touches[0].clientY + e.touches[1].clientY) / 2;
      }
    }, { passive: false });

    stage.addEventListener("touchmove", e => {
      e.preventDefault();
      if (e.touches.length === 1 && lbDrag && lbScale > 1.02) {
        lbX = e.touches[0].clientX - lbStartX;
        lbY = e.touches[0].clientY - lbStartY;
        clampLbPan();
        applyLbTransform(false);
      } else if (e.touches.length === 1 && isSwiping) {
        const dx = e.touches[0].clientX - swipeX0;
        const dy = e.touches[0].clientY - swipeY0;
        if (Math.abs(dx) > Math.abs(dy) * 0.8) {
          const atStart = (lbCurIdx === 0 && dx > 0);
          const atEnd = (lbCurIdx === lbPhotoList.length - 1 && dx < 0);
          swipeDx = (atStart || atEnd) ? dx * 0.32 : dx;
          lbX = swipeDx;
          applyLbTransform(false);
        }
      } else if (e.touches.length === 2 && pinchDist0 > 0) {
        const d = Math.hypot(
          e.touches[0].clientX - e.touches[1].clientX,
          e.touches[0].clientY - e.touches[1].clientY
        );
        const midX = (e.touches[0].clientX + e.touches[1].clientX) / 2;
        const midY = (e.touches[0].clientY + e.touches[1].clientY) / 2;
        zoomLightboxAt(d / pinchDist0, midX, midY, false);
        pinchDist0 = d;
        pinchMidX = midX;
        pinchMidY = midY;
      }
    }, { passive: false });

    stage.addEventListener("touchend", () => {
      if (isSwiping) {
        if (Math.abs(swipeDx) > 55) {
          const delta = swipeDx < 0 ? 1 : -1;
          const nxt = lbCurIdx + delta;
          if (nxt >= 0 && nxt < lbPhotoList.length) stepLightbox(delta);
          else { lbX = 0; applyLbTransform(true); }
        } else {
          lbX = 0; applyLbTransform(true);
        }
      }
      lbDrag = false; isSwiping = false; swipeDx = 0; pinchDist0 = 0;
    });

    function markDl(btn, cardId) {
      btn.classList.add("done");
      btn.innerText = "✓ 已下";
      const c = document.getElementById(cardId);
      if (c) c.classList.add("downloaded");
    }

    function handleUpload(files) {
      if (!files || !files.length) return;
      const box = document.getElementById("upBox");
      const fill = document.getElementById("upFill");
      const txt = document.getElementById("upTxt");
      box.style.display = "block";
      const targetDir = (uploadDestVal === "__inbox__") ? "__inbox__" : curDir;

      let idx = 0;
      function uploadNext() {
        if (idx >= files.length) {
          txt.innerText = `🎉 全部 ${files.length} 个文件已上传完成！`;
          document.getElementById("uploadInput").value = "";
          loadList();
          return;
        }
        const f = files[idx];
        const xhr = new XMLHttpRequest();
        const t0 = performance.now();
        xhr.open("POST", `/upload?dir=${encodeURIComponent(targetDir)}&name=${encodeURIComponent(f.name)}`);
        xhr.upload.onprogress = function(e) {
          if (e.lengthComputable) {
            const pct = Math.round((e.loaded / e.total) * 100);
            const sec = Math.max(0.05, (performance.now() - t0) / 1000);
            const mbps = ((e.loaded / 1048576) / sec).toFixed(1);
            fill.style.width = pct + "%";
            txt.innerText = `上传中 [${idx + 1}/${files.length}] ${f.name} · ${pct}% (${mbps} MB/s)`;
          }
        };
        xhr.onload = () => { idx++; uploadNext(); };
        xhr.onerror = () => { idx++; uploadNext(); };
        xhr.send(f);
      }
      uploadNext();
    }

    const dz = document.getElementById("dropZone");
    if (dz) {
      dz.addEventListener("dragover", e => { e.preventDefault(); dz.classList.add("dragover"); });
      dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
      dz.addEventListener("drop", e => {
        e.preventDefault(); dz.classList.remove("dragover");
        if (e.dataTransfer.files && e.dataTransfer.files.length) handleUpload(e.dataTransfer.files);
      });
    }

    loadList();
  </script>
</body>
</html>
"""


# ==============================================================================
# 4. HTTP 服务端实现 (刀法一纯生肉秒解包 + 刀法二纯正 HTTP 200 点射直传)
# ==============================================================================
_DOWNLOAD_TICKETS: dict[str, dict] = {}


class AirLinkRequestHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _send_json(self, obj: dict, code: int = 200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        global _CURRENT_TARGET_DIR
        client_ip = self.client_address[0]
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if not _CURRENT_TARGET_DIR or not Path(_CURRENT_TARGET_DIR).exists():
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"No root directory mounted.")
            return

        target_dir = Path(_CURRENT_TARGET_DIR).resolve()

        if path in ("/", ""):
            _BRIDGE_SIGNALS.sig_log.emit(f"📱 设备 [{client_ip}] 打开 Everything 网盘", "SUCCESS")
            root_name = target_dir.name or str(target_dir)
            body = HTML_TEMPLATE.replace("__ROOT_NAME__", root_name).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/list":
            cur_dir = qs.get("dir", [""])[0].strip("/")
            query = qs.get("q", [""])[0].strip().lower()
            sort_by = qs.get("sort", ["ctime_desc"])[0]
            cat = qs.get("cat", ["all"])[0]
            fmt = qs.get("fmt", ["all"])[0]

            with _INDEX_LOCK:
                snapshot = list(_INDEX_ENTRIES)

            if query or cat != "all":
                matched = snapshot
                if query:
                    tokens = [t for t in query.split() if t]
                    matched = [
                        it for it in matched
                        if all((tok in it["rel"].lower() or tok in it["name"].lower()) for tok in tokens)
                    ]
                if cat == "img":
                    matched = [it for it in matched if not it["is_dir"] and it["ext"] in _IMAGE_THUMB_EXTS]
                elif cat == "arc":
                    matched = [it for it in matched if not it["is_dir"] and it["ext"] in _ARC_EXTS]
                elif cat == "vid":
                    matched = [it for it in matched if not it["is_dir"] and it["ext"] in _VID_EXTS]
                elif cat == "other":
                    known = _IMAGE_THUMB_EXTS | _ARC_EXTS | _VID_EXTS
                    matched = [it for it in matched if not it["is_dir"] and it["ext"] not in known]
            else:
                matched = [it for it in snapshot if it["parent"] == cur_dir]

            if fmt == "jpg":
                matched = [it for it in matched if it["is_dir"] or it["ext"] not in _RAW_EXTS]
            elif fmt == "raw":
                matched = [it for it in matched if it["is_dir"] or it["ext"] not in _JPG_EXTS]

            def _tier(it: dict) -> int:
                if it["is_dir"]:
                    return 0
                if it["ext"] in _IMAGE_THUMB_EXTS:
                    return 1
                return 2

            if sort_by == "ctime_desc":
                matched.sort(key=lambda x: (_tier(x), -x["ctime"], _nat_sort_key(x["name"])))
            elif sort_by == "ctime_asc":
                matched.sort(key=lambda x: (_tier(x), x["ctime"], _nat_sort_key(x["name"])))
            elif sort_by == "size_desc":
                matched.sort(key=lambda x: (_tier(x), -x["size"], _nat_sort_key(x["name"])))
            elif sort_by == "rating":
                matched.sort(key=lambda x: (_tier(x), -x["rating"], _nat_sort_key(x["name"])))
            else:
                matched.sort(key=lambda x: (_tier(x), _nat_sort_key(x["name"])))

            try:
                offset = max(0, int(qs.get("offset", ["0"])[0]))
            except ValueError:
                offset = 0
            try:
                limit = max(1, min(1000, int(qs.get("limit", ["200"])[0])))
            except ValueError:
                limit = 200

            page_items = matched[offset : offset + limit]
            dir_cnt = sum(1 for x in matched if x["is_dir"])
            file_cnt = len(matched) - dir_cnt
            self._send_json({
                "items": page_items,
                "dir_count": dir_cnt,
                "file_count": file_cnt,
                "total": len(matched),
                "has_more": (offset + len(page_items)) < len(matched),
            })
            return

        if path == "/thumb":
            rel = qs.get("rel", [""])[0]
            target = _safe_resolve_under_root(rel)
            if target is None or not target.is_file():
                self.send_response(404)
                self.end_headers()
                return

            cache_key = f"{target}_{target.stat().st_mtime}"
            img_bytes = _THUMB_LRU.get(cache_key)
            if img_bytes is None:
                img_bytes = _get_disk_cached_thumb(target)
                if img_bytes is None:
                    try:
                        from album import load_photo_qimage
                        from PySide6.QtCore import QBuffer, QIODevice
                        qimg = load_photo_qimage(str(target), light=True)
                        if not qimg.isNull():
                            sc = qimg.scaled(256, 256, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                            buf = QBuffer()
                            buf.open(QIODevice.WriteOnly)
                            sc.save(buf, "JPG", 82)
                            img_bytes = bytes(buf.data())
                    except Exception:
                        img_bytes = None
                if img_bytes:
                    _THUMB_LRU[cache_key] = img_bytes
                    while len(_THUMB_LRU) > 240:
                        _THUMB_LRU.popitem(last=False)

            if img_bytes:
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "max-age=3600")
                self.send_header("Content-Length", str(len(img_bytes)))
                self.end_headers()
                self.wfile.write(img_bytes)
                return
            self.send_response(404)
            self.end_headers()
            return

        if path == "/preview":
            rel = qs.get("rel", [""])[0]
            target = _safe_resolve_under_root(rel)
            if target is None or not target.is_file():
                self.send_response(404)
                self.end_headers()
                return

            ext = target.suffix.lower()
            if ext in _JPG_EXTS:
                f_size = target.stat().st_size
                ctype = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "private, max-age=86400")
                self.send_header("Content-Length", str(f_size))
                self.end_headers()
                try:
                    with open(target, "rb") as f:
                        while True:
                            chunk = f.read(1024 * 1024)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
                return

            # RAW 格式全尺寸快速预览提取
            cache_key = f"pv_{target}_{target.stat().st_mtime}"
            pv_bytes = _PREVIEW_LRU.get(cache_key)
            if pv_bytes is None:
                try:
                    from album import load_photo_qimage
                    from PySide6.QtCore import QBuffer, QIODevice
                    qimg = load_photo_qimage(str(target), light=False)
                    if not qimg.isNull():
                        buf = QBuffer()
                        buf.open(QIODevice.WriteOnly)
                        qimg.save(buf, "JPG", 92)
                        pv_bytes = bytes(buf.data())
                        _PREVIEW_LRU[cache_key] = pv_bytes
                        while len(_PREVIEW_LRU) > 8:
                            _PREVIEW_LRU.popitem(last=False)
                except Exception:
                    pv_bytes = None

            if pv_bytes:
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "private, max-age=86400")
                self.send_header("Content-Length", str(len(pv_bytes)))
                self.end_headers()
                try:
                    self.wfile.write(pv_bytes)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
                return
            self.send_response(404)
            self.end_headers()
            return

        # ---------------- 刀法一：ZIP_STORED 纯生肉秒解包 (100% 沿用老代码双层架构) ----------------
        if path.startswith("/download_stored_bundle/") or path == "/download_stored_bundle":
            # 支持动态票据与直接下载
            ticket = qs.get("ticket", [""])[0]
            ticket_info = _DOWNLOAD_TICKETS.pop(ticket, None)

            if ticket_info:
                file_targets = ticket_info["files"]
                task_name = ticket_info["task_name"]
                sub_folder = ticket_info["sub_folder"]
            else:
                # 默认全量
                valid_exts = {".cr3", ".cr2", ".arw", ".nef", ".dng", ".jpg", ".jpeg", ".xmp", ".png"}
                file_targets = [f for f in target_dir.iterdir() if f.is_file() and f.suffix.lower() in valid_exts]
                if target_dir.name.lower() in ("cr3", "raw", "jpg", "jpg2"):
                    task_name = target_dir.parent.name or "Cosplay_RAW"
                    sub_folder = target_dir.name
                else:
                    task_name = _CURRENT_TASK_NAME if _CURRENT_TASK_NAME and _CURRENT_TASK_NAME.lower() not in ("cr3", "raw") else target_dir.name
                    sub_folder = "cr3"

            zip_filename = f"{task_name}.zip"
            encoded_fn = urllib.parse.quote(zip_filename)
            _BRIDGE_SIGNALS.sig_log.emit(f"⚡ 设备 [{client_ip}] 提取专属包: {zip_filename} (严格封装: {task_name}/{sub_folder}/)...", "INFO")

            # 严格按照老代码：在目标目录下建临时 zip，发完立刻删，绝不造成磁盘空间冲突
            temp_zip = target_dir / f"__airlink_temp_{int(time.time() * 1000)}.zip"
            try:
                with zipfile.ZipFile(temp_zip, 'w', compression=zipfile.ZIP_STORED) as zf:
                    for f in file_targets:
                        # 核心反制点：显式写入双层目录！流萤/cr3/IMG_xxxx.CR3
                        zf.write(f, arcname=f"{task_name}/{sub_folder}/{f.name}")

                zip_size = temp_zip.stat().st_size
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", f'attachment; filename="{encoded_fn}"; filename*=UTF-8\'\'{encoded_fn}')
                self.send_header("Content-Length", str(zip_size))
                self.end_headers()

                t0 = time.time()
                with open(temp_zip, 'rb') as f_zip:
                    while True:
                        chunk = f_zip.read(2 * 1024 * 1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)

                elapsed = max(0.1, time.time() - t0)
                speed = (zip_size / (1024 * 1024)) / elapsed
                _BRIDGE_SIGNALS.sig_log.emit(f"🎉 投送完成: {zip_filename} ({zip_size/(1024*1024):.1f}MB) 耗时 {elapsed:.1f}s ({speed:.1f} MB/s)", "SUCCESS")
            except Exception as e:
                _BRIDGE_SIGNALS.sig_log.emit(f"❌ 传输中断: {e}", "WARN")
            finally:
                if temp_zip.exists():
                    try:
                        temp_zip.unlink()
                    except Exception:
                        pass
            return

        # ---------------- 刀法二：单张大拇指点射直取 (完全还原老代码 HTTP 200 流，绝无 206 截断 Bug) ----------------
        if path.startswith("/file/"):
            raw_fn = urllib.parse.unquote(path[6:])
            target_f = _safe_resolve_under_root(raw_fn)
            if target_f is None or not target_f.exists() or not target_f.is_file():
                self.send_response(404)
                self.end_headers()
                return

            f_size = target_f.stat().st_size
            encoded_fn = urllib.parse.quote(target_f.name)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", f'attachment; filename="{encoded_fn}"; filename*=UTF-8\'\'{encoded_fn}')
            self.send_header("Content-Length", str(f_size))
            self.end_headers()

            t0 = time.time()
            try:
                with open(target_f, 'rb') as f:
                    while True:
                        chunk = f.read(1024 * 1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                elapsed = max(0.05, time.time() - t0)
                mb = f_size / (1024 * 1024)
                _BRIDGE_SIGNALS.sig_log.emit(f"⚡ [PC➔iPad] 单张直发完成: {target_f.name} ({mb:.1f}MB · {mb/elapsed:.1f} MB/s)", "INFO")
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except Exception as e:
                _BRIDGE_SIGNALS.sig_log.emit(f"⚠️ 传输中断: {e}", "WARN")
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        global _CURRENT_TARGET_DIR
        client_ip = self.client_address[0]
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/api/refresh":
            _rebuild_index(_CURRENT_TARGET_DIR)
            self._send_json({"ok": True})
            return

        # 批量打包票据交换：严格继承老代码的 {task_name}/{sub_folder}/ 规则
        if parsed.path == "/api/zip_ticket":
            try:
                ln = int(self.headers.get("Content-Length", "0"))
                data = json.loads(self.rfile.read(ln).decode("utf-8", errors="ignore"))
                rels = data.get("files", [])
            except Exception:
                rels = []

            root_p = Path(_CURRENT_TARGET_DIR).resolve()
            if root_p.name.lower() in ("cr3", "raw", "jpg", "jpg2"):
                task_name = root_p.parent.name or "Cosplay_RAW"
                sub_folder = root_p.name
            else:
                task_name = _CURRENT_TASK_NAME if _CURRENT_TASK_NAME and _CURRENT_TASK_NAME.lower() not in ("cr3", "raw") else root_p.name
                sub_folder = "cr3"

            valid_targets = []
            for r in rels:
                tf = _safe_resolve_under_root(r)
                if tf is not None and tf.is_file():
                    valid_targets.append(tf)

            if not valid_targets:
                self._send_json({"url": ""}, code=400)
                return

            ticket_id = f"tk_{int(time.time()*1000)}"
            _DOWNLOAD_TICKETS[ticket_id] = {
                "files": valid_targets,
                "task_name": task_name,
                "sub_folder": sub_folder,
            }
            # 强化链接：直接以 /{task_name}.zip 结尾，iOS Safari 触发最完美的归档下载
            download_url = f"/download_stored_bundle/{urllib.parse.quote(task_name)}.zip?ticket={ticket_id}"
            self._send_json({"url": download_url})
            return

        # ---------------- 成片回传 (iPad ➔ PC) ----------------
        if parsed.path == "/upload":
            fn = Path(urllib.parse.unquote(qs.get("name", [f"upload_{int(time.time())}.bin"])[0])).name
            req_dir = qs.get("dir", ["__inbox__"])[0].strip("/")
            content_len = int(self.headers.get("Content-Length", 0))

            if not _CURRENT_TARGET_DIR or content_len <= 0:
                self.send_response(400)
                self.end_headers()
                return

            p_curr = Path(_CURRENT_TARGET_DIR).resolve()
            if req_dir == "__inbox__":
                base_dir = p_curr.parent if p_curr.name.lower() in ("cr3", "jpg", "jpg2", "raw") else p_curr
                upload_dir = base_dir / "ipad_upload"
            else:
                upload_dir = _safe_resolve_under_root(req_dir)
                if upload_dir is None:
                    self.send_response(403)
                    self.end_headers()
                    return

            upload_dir.mkdir(parents=True, exist_ok=True)
            dst_file = upload_dir / fn
            if dst_file.exists():
                stem, suf = dst_file.stem, dst_file.suffix
                idx = 1
                while dst_file.exists():
                    dst_file = upload_dir / f"{stem} ({idx}){suf}"
                    idx += 1

            _BRIDGE_SIGNALS.sig_log.emit(f"📥 [iPad➔PC] 正在接收成片: {dst_file.name} ({content_len/(1024*1024):.1f}MB)...", "INFO")
            t0 = time.time()
            remaining = content_len
            try:
                with open(dst_file, "wb") as f_out:
                    while remaining > 0:
                        chunk_size = min(remaining, 1024 * 1024)
                        chunk = self.rfile.read(chunk_size)
                        if not chunk:
                            break
                        f_out.write(chunk)
                        remaining -= len(chunk)

                elapsed = max(0.05, time.time() - t0)
                speed = (content_len / (1024 * 1024)) / elapsed
                _BRIDGE_SIGNALS.sig_log.emit(f"🎉 [iPad➔PC] 成片已存盘: {dst_file.name} 耗时 {elapsed:.1f}s ({speed:.1f} MB/s)", "SUCCESS")
                threading.Thread(target=_rebuild_index, args=(_CURRENT_TARGET_DIR,), daemon=True).start()
                _BRIDGE_SIGNALS.sig_upload_finished.emit()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"OK")
            except Exception as e:
                _BRIDGE_SIGNALS.sig_log.emit(f"❌ 接收中断 {fn}: {e}", "WARN")
                self.send_response(500)
                self.end_headers()
            return

        self.send_response(404)
        self.end_headers()


# ==============================================================================
# 5. PC 端工作台主面板 (AirLinkPageWidget)
# ==============================================================================
class AirLinkPageWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.server = None
        self.server_thread = None
        self.server_port = 9527
        self.lan_ips = _get_all_lan_ips()
        self.current_ip = self.lan_ips[0][0]
        self.target_dir = ""
        self.task_name = "Cosplay_RAW"

        self._init_ui()
        _BRIDGE_SIGNALS.sig_log.connect(self._append_log)
        _BRIDGE_SIGNALS.sig_upload_finished.connect(self._refresh_stats)
        _BRIDGE_SIGNALS.sig_index_ready.connect(self._on_index_ready)

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        top_card = QFrame()
        top_card.setStyleSheet("background-color: #141418; border: 1px solid #27272f; border-radius: 8px; padding: 12px;")
        tc_layout = QHBoxLayout(top_card)

        lbl_title = QLabel("📡 移动端局域极速快传站 (Air-Link // iOS 专属优化版)")
        lbl_title.setStyleSheet("font-size: 15px; font-weight: bold; color: #38bdf8;")
        tc_layout.addWidget(lbl_title)
        tc_layout.addStretch()

        self.lbl_server_status = QLabel("● 服务就绪 (未点火)")
        self.lbl_server_status.setStyleSheet("color: #a1a1aa; font-weight: bold; font-size: 12px;")
        tc_layout.addWidget(self.lbl_server_status)
        layout.addWidget(top_card)

        splitter = QSplitter(Qt.Horizontal)
        splitter.setStyleSheet("QSplitter::handle { background-color: #27272f; width: 1px; }")

        left_pane = QWidget()
        lp_layout = QVBoxLayout(left_pane)
        lp_layout.setContentsMargins(0, 0, 10, 0)
        lp_layout.setSpacing(12)

        grp_src = QGroupBox("📁 1. 投送与接收目录")
        src_v = QVBoxLayout(grp_src)
        src_v.setSpacing(8)

        src_v.addWidget(QLabel("当前工作根目录 (CR3 / ARW / RAW):"))
        h_dir = QHBoxLayout()
        self.edit_dir = QLineEdit()
        self.edit_dir.setPlaceholderText("选择或自动同步暗房导出的 RAW 文件夹...")
        self.edit_dir.textChanged.connect(self._on_dir_changed)
        h_dir.addWidget(self.edit_dir)

        btn_browse = QPushButton("浏览...")
        btn_browse.clicked.connect(self._browse_dir)
        h_dir.addWidget(btn_browse)
        src_v.addLayout(h_dir)

        h_task = QHBoxLayout()
        h_task.addWidget(QLabel("任务/角色名:"))
        self.edit_task = QLineEdit("Cosplay_RAW")
        self.edit_task.setFixedWidth(140)
        self.edit_task.textChanged.connect(self._on_task_changed)
        h_task.addWidget(self.edit_task)
        h_task.addStretch()
        src_v.addLayout(h_task)

        self.info_box = QFrame()
        self.info_box.setStyleSheet("background-color: #18181e; border: 1px solid #27272f; border-radius: 6px; padding: 10px;")
        ib_layout = QVBoxLayout(self.info_box)
        ib_layout.setSpacing(6)
        self.lbl_stat_count = QLabel("• 索引状态: 尚未挂载目录")
        self.lbl_stat_count.setStyleSheet("color: #38bdf8; font-weight: 600;")
        ib_layout.addWidget(self.lbl_stat_count)
        self.lbl_stat_uploaded = QLabel("• iPad已回传成片 (ipad_upload): 0 张")
        self.lbl_stat_uploaded.setStyleSheet("color: #4ade80; font-weight: 600;")
        ib_layout.addWidget(self.lbl_stat_uploaded)
        src_v.addWidget(self.info_box)

        h_open = QHBoxLayout()
        btn_reidx = QPushButton("🔄 重建索引")
        btn_reidx.clicked.connect(self._trigger_reindex)
        h_open.addWidget(btn_reidx)

        self.btn_open_upload = QPushButton("📂 打开 ipad_upload")
        self.btn_open_upload.setStyleSheet("QPushButton { background-color: #1c1917; border: 1px solid #78350f; color: #fbbf24; font-weight: bold; padding: 6px; border-radius: 4px; } QPushButton:hover { background-color: #292524; }")
        self.btn_open_upload.clicked.connect(self._open_uploaded_dir)
        h_open.addWidget(self.btn_open_upload)
        src_v.addLayout(h_open)

        lp_layout.addWidget(grp_src)

        grp_ctrl = QGroupBox("⚙️ 2. 服务通道控制")
        ctrl_v = QVBoxLayout(grp_ctrl)
        ctrl_v.setSpacing(10)

        h_ip = QHBoxLayout()
        h_ip.addWidget(QLabel("局域网网卡 IP:"))
        self.combo_ip = QComboBox()
        for ip_val, lbl in self.lan_ips:
            self.combo_ip.addItem(f"{ip_val}  [{lbl}]", ip_val)
        self.combo_ip.currentIndexChanged.connect(self._on_ip_changed)
        h_ip.addWidget(self.combo_ip, stretch=1)
        btn_ref_ip = QPushButton("刷新")
        btn_ref_ip.clicked.connect(self._refresh_ips)
        h_ip.addWidget(btn_ref_ip)
        ctrl_v.addLayout(h_ip)

        h_port = QHBoxLayout()
        h_port.addWidget(QLabel("监听端口:"))
        self.edit_port = QLineEdit(str(self.server_port))
        self.edit_port.setFixedWidth(80)
        h_port.addWidget(self.edit_port)
        h_port.addStretch()
        ctrl_v.addLayout(h_port)

        self.btn_toggle_server = QPushButton("⚡ 点火启动局域网快传通道")
        self.btn_toggle_server.setStyleSheet("QPushButton { background-color: #0284c7; color: white; font-weight: bold; padding: 10px; font-size: 13px; border-radius: 6px; } QPushButton:hover { background-color: #0369a1; }")
        self.btn_toggle_server.clicked.connect(self._toggle_server)
        ctrl_v.addWidget(self.btn_toggle_server)
        lp_layout.addWidget(grp_ctrl)
        lp_layout.addStretch()

        splitter.addWidget(left_pane)

        right_pane = QWidget()
        rp_layout = QVBoxLayout(right_pane)
        rp_layout.setContentsMargins(10, 0, 0, 0)
        rp_layout.setSpacing(12)

        grp_qr = QGroupBox("📱 3. iPad / 手机扫码直连 (ISO 真二维码)")
        qr_h = QHBoxLayout(grp_qr)
        qr_h.setSpacing(16)

        self.qr_widget = QrCodeWidget()
        qr_h.addWidget(self.qr_widget, alignment=Qt.AlignCenter)

        qr_info_v = QVBoxLayout()
        qr_info_v.setSpacing(8)
        qr_info_v.addWidget(QLabel("👉 iPad 自带相机直接扫码 (默认已锁定物理网卡):"))

        self.lbl_url = QLabel("http://--:--")
        self.lbl_url.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.lbl_url.setStyleSheet("color: #38bdf8; font-size: 14px; font-weight: bold; font-family: Consolas, monospace; background: #18181e; padding: 6px; border-radius: 4px; border: 1px solid #27272f;")
        qr_info_v.addWidget(self.lbl_url)

        h_btns = QHBoxLayout()
        btn_copy = QPushButton("📋 复制链接")
        btn_copy.clicked.connect(self._copy_url)
        h_btns.addWidget(btn_copy)

        btn_test = QPushButton("🌐 本机测试打开")
        btn_test.clicked.connect(self._open_in_browser)
        h_btns.addWidget(btn_test)
        h_btns.addStretch()
        qr_info_v.addLayout(h_btns)

        lbl_hint_guide = QLabel(
            "💡 双武器库已满血就绪：\n"
            "1. 勾选多张点「📦 纯镜像秒解包下载」：底层 100% 沿用老代码 zipfile.ZIP_STORED 机制 + {角色名}/{子目录}/ 结构，iPad「文件」点开 0.1 秒秒解，绝不卡死！\n"
            "2. 列表点【⬇ 直下】：纯正 HTTP 200 流式单发，彻底消灭 Range 嗅探导致的 2 字节截断 Bug！"
        )
        lbl_hint_guide.setWordWrap(True)
        lbl_hint_guide.setStyleSheet("color: #71717a; font-size: 11px; margin-top: 4px; line-height: 1.45;")
        qr_info_v.addWidget(lbl_hint_guide)
        qr_info_v.addStretch()

        qr_h.addLayout(qr_info_v)
        rp_layout.addWidget(grp_qr)

        grp_log = QGroupBox("🖥️ 局域网实时双向传输流 (下载/上传全感知)")
        log_v = QVBoxLayout(grp_log)
        self.console = QTextEdit()
        self.console.setReadOnly(True)
        self.console.setStyleSheet("background-color: #09090b; border: 1px solid #27272f; border-radius: 6px; font-family: Consolas, monospace; font-size: 11px; color: #d4d4d8; padding: 8px;")
        log_v.addWidget(self.console)
        rp_layout.addWidget(grp_log)

        splitter.addWidget(right_pane)
        splitter.setSizes([430, 670])
        layout.addWidget(splitter)

        self._start_server()

    def set_export_context(self, target_dir: str, task_name: str = ""):
        if target_dir and os.path.exists(target_dir):
            self.edit_dir.setText(target_dir)
        if task_name:
            self.task_name = task_name
            self.edit_task.setText(task_name)
        self._start_server()

    def _browse_dir(self):
        d = QFileDialog.getExistingDirectory(self, "选择待投送的 RAW 目录", self.edit_dir.text() or "")
        if d:
            self.edit_dir.setText(d)

    def _on_dir_changed(self, text: str):
        global _CURRENT_TARGET_DIR, _CURRENT_TASK_NAME
        self.target_dir = text.strip()
        _CURRENT_TARGET_DIR = self.target_dir

        p = Path(self.target_dir)
        if p.exists() and p.is_dir():
            if p.name.lower() in ("cr3", "jpg", "jpg2", "raw"):
                auto_task_name = p.parent.name
            else:
                auto_task_name = p.name
            if auto_task_name:
                self.edit_task.setText(auto_task_name)
                _CURRENT_TASK_NAME = auto_task_name

        self._trigger_reindex()
        self._refresh_stats()

    def _on_task_changed(self, text: str):
        global _CURRENT_TASK_NAME
        self.task_name = text.strip() or "Cosplay_RAW"
        _CURRENT_TASK_NAME = self.task_name

    def _trigger_reindex(self):
        if not self.target_dir or not os.path.isdir(self.target_dir):
            self.lbl_stat_count.setText("• 索引状态: 尚未挂载有效目录")
            return
        self.lbl_stat_count.setText("• 索引状态: 正在后台递归扫描全部子文件...")
        threading.Thread(target=_rebuild_index, args=(self.target_dir,), daemon=True).start()

    def _on_index_ready(self, dir_cnt: int, file_cnt: int):
        self.lbl_stat_count.setText(f"• Everything 索引就绪: {dir_cnt} 个子文件夹 · {file_cnt} 个文件")

    def _refresh_stats(self):
        p = Path(self.target_dir)
        if p.exists() and p.is_dir():
            base_dir = p.parent if p.name.lower() in ("cr3", "jpg", "jpg2", "raw") else p
            up_dir = base_dir / "ipad_upload"
            up_cnt = len([f for f in up_dir.iterdir() if f.is_file()]) if up_dir.exists() else 0
            self.lbl_stat_uploaded.setText(f"• iPad已回传成片 (ipad_upload): {up_cnt} 张")
        else:
            self.lbl_stat_uploaded.setText("• iPad已回传成片 (ipad_upload): 0 张")

    def _open_uploaded_dir(self):
        p = Path(self.target_dir)
        if not p.exists():
            return
        base_dir = p.parent if p.name.lower() in ("cr3", "jpg", "jpg2", "raw") else p
        up_dir = base_dir / "ipad_upload"
        up_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(up_dir))
        except Exception:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(up_dir)))

    def _refresh_ips(self):
        self.lan_ips = _get_all_lan_ips()
        self.combo_ip.blockSignals(True)
        self.combo_ip.clear()
        for ip_val, lbl in self.lan_ips:
            self.combo_ip.addItem(f"{ip_val}  [{lbl}]", ip_val)
        self.combo_ip.blockSignals(False)
        self._on_ip_changed()

    def _on_ip_changed(self, _idx=None):
        ip = self.combo_ip.currentData()
        if not ip:
            return
        self.current_ip = str(ip).strip()
        if self.server:
            url = f"http://{self.current_ip}:{self.server_port}"
            self.lbl_url.setText(url)
            self.qr_widget.set_text(url)

    def _toggle_server(self):
        if self.server:
            self._stop_server()
        else:
            self._start_server()

    def _start_server(self):
        if self.server:
            return
        try:
            self.server_port = int(self.edit_port.text().strip() or "9527")
        except ValueError:
            self.server_port = 9527

        self.current_ip = str(self.combo_ip.currentData() or _get_all_lan_ips()[0][0]).strip()
        url = f"http://{self.current_ip}:{self.server_port}"

        try:
            self.server = ThreadingHTTPServer(("0.0.0.0", self.server_port), AirLinkRequestHandler)
            self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
            self.server_thread.start()

            self.lbl_server_status.setText(f"● 服务运行中 [{self.server_port}]")
            self.lbl_server_status.setStyleSheet("color: #4ade80; font-weight: bold; font-size: 12px;")
            self.btn_toggle_server.setText("🛑 挂断停止快传通道")
            self.btn_toggle_server.setStyleSheet("QPushButton { background-color: #7f1d1d; color: white; font-weight: bold; padding: 10px; font-size: 13px; border-radius: 6px; } QPushButton:hover { background-color: #991b1b; }")
            self.lbl_url.setText(url)
            self.qr_widget.set_text(url)
            self._append_log(f"🚀 快传通道点火成功: {url}", "SUCCESS")
        except Exception as e:
            self._append_log(f"❌ 服务启动失败: {e}", "ERROR")

    def _stop_server(self):
        if self.server:
            try:
                self.server.shutdown()
                self.server.server_close()
            except Exception:
                pass
            self.server = None
            self.server_thread = None

        self.lbl_server_status.setText("● 服务已停止")
        self.lbl_server_status.setStyleSheet("color: #ef4444; font-weight: bold; font-size: 12px;")
        self.btn_toggle_server.setText("⚡ 点火启动局域网快传通道")
        self.btn_toggle_server.setStyleSheet("QPushButton { background-color: #0284c7; color: white; font-weight: bold; padding: 10px; font-size: 13px; border-radius: 6px; } QPushButton:hover { background-color: #0369a1; }")
        self.qr_widget.set_text("")
        self._append_log("🛑 快传服务已关闭", "INFO")

    def _copy_url(self):
        from PySide6.QtGui import QGuiApplication
        QGuiApplication.clipboard().setText(self.lbl_url.text())
        self._append_log(f"📋 链接已复制: {self.lbl_url.text()}", "INFO")

    def _open_in_browser(self):
        QDesktopServices.openUrl(QUrl(self.lbl_url.text()))

    def _append_log(self, text: str, level: str = "INFO"):
        color_map = {"INFO": "#d4d4d8", "SUCCESS": "#4ade80", "WARN": "#facc15", "ERROR": "#f87171"}
        color = color_map.get(level.upper(), "#d4d4d8")
        tm = time.strftime("%H:%M:%S")
        self.console.append(f'<span style="color: #71717a;">[{tm}]</span> <span style="color: {color};">{text}</span>')