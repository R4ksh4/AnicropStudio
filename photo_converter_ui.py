# -*- coding: utf-8 -*-
"""
photo_converter_ui.py - Anicrop Studio 批量照片格式转换与压缩工作台
零新增依赖，基于 PySide6 原生 QImage 编码 + 复用 album.py 的 RAW 解码与 EXIF/XMP 注入管线。
"""

import os
import sys
from pathlib import Path

from PySide6.QtCore import (
    Qt, QSize, QThread, Signal, QSettings, QBuffer, QIODevice, QUrl
)
from PySide6.QtGui import (
    QImage, QImageWriter, QColor, QPainter, QDesktopServices
)
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QFileDialog, QComboBox, QSlider, QCheckBox, QSpinBox,
    QDoubleSpinBox, QLineEdit, QProgressBar, QTreeWidget,
    QTreeWidgetItem, QHeaderView, QAbstractItemView, QFrame,
    QMessageBox, QGroupBox, QApplication
)

try:
    from album import (
        load_photo_qimage,
        _extract_jpeg_meta_segments,
        VALID_IMAGE_EXTS,
        RAW_IMAGE_EXTS,
        is_raw_file,
    )
except Exception:
    VALID_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
    RAW_IMAGE_EXTS = {".cr3", ".cr2", ".arw", ".nef", ".dng", ".orf", ".rw2"}

    def is_raw_file(file_path: str) -> bool:
        return Path(file_path).suffix.lower() in RAW_IMAGE_EXTS

    def load_photo_qimage(file_path: str, light: bool = False) -> QImage:
        from PySide6.QtGui import QImageReader
        reader = QImageReader(file_path)
        reader.setAutoTransform(True)
        return reader.read()

    def _extract_jpeg_meta_segments(src_path: str) -> list[bytes]:
        return []


SOURCE_EXTS = VALID_IMAGE_EXTS | RAW_IMAGE_EXTS | {".tif", ".tiff"}

# (key, 下拉显示文案, Qt 格式名, 输出后缀)
FORMAT_OPTIONS = [
    ("jpg", "JPG (.jpg)", "JPG", ".jpg"),
    ("png", "PNG (.png)", "PNG", ".png"),
    ("webp", "WebP (.webp)", "WEBP", ".webp"),
    ("tif", "TIFF (.tif)", "TIFF", ".tif"),
    ("bmp", "BMP (.bmp)", "BMP", ".bmp"),
    ("keep", "保留原格式（仅压缩/调质）", None, None),
]

RESIZE_OPTIONS = [
    ("none", "不缩放（保持原始分辨率）", 0),
    ("4096", "限制长边 ≤ 4096 px (4K)", 4096),
    ("2560", "限制长边 ≤ 2560 px (2K)", 2560),
    ("2048", "限制长边 ≤ 2048 px", 2048),
    ("1920", "限制长边 ≤ 1920 px (1080P)", 1920),
    ("1280", "限制长边 ≤ 1280 px", 1280),
    ("custom", "自定义长边上限...", -1),
]


def _human_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024.0:.1f} KB"
    return f"{num_bytes / (1024.0 * 1024.0):.2f} MB"


def _supported_qt_formats() -> set[str]:
    fmts = set()
    for b in QImageWriter.supportedImageFormats():
        name = bytes(b).decode("ascii", errors="ignore").upper()
        if name == "JPEG":
            fmts.add("JPG")
        elif name == "TIF":
            fmts.add("TIFF")
        else:
            fmts.add(name)
    if "JPEG" in {bytes(b).decode("ascii", errors="ignore").upper() for b in QImageWriter.supportedImageFormats()}:
        fmts.add("JPG")
    return fmts


def _resolve_target_format(fmt_key: str, src_path: Path) -> tuple[str, str]:
    if fmt_key == "keep":
        ext = src_path.suffix.lower()
        if ext in (".jpg", ".jpeg"):
            return "JPG", ".jpg"
        if ext == ".png":
            return "PNG", ".png"
        if ext == ".webp":
            return "WEBP", ".webp"
        if ext in (".tif", ".tiff"):
            return "TIFF", ".tif"
        if ext == ".bmp":
            return "BMP", ".bmp"
        # RAW 或其他不支持原格式回写的输入，统一回落到 JPG
        return "JPG", ".jpg"
    for key, _label, qt_fmt, ext in FORMAT_OPTIONS:
        if key == fmt_key and qt_fmt and ext:
            return qt_fmt, ext
    return "JPG", ".jpg"


def _flatten_alpha(img: QImage, bg_color: QColor) -> QImage:
    if not img.hasAlphaChannel():
        return img
    canvas = QImage(img.size(), QImage.Format_RGB32)
    canvas.fill(bg_color)
    painter = QPainter(canvas)
    painter.drawImage(0, 0, img)
    painter.end()
    return canvas


def _encode_qimage(img: QImage, qt_fmt: str, quality: int) -> bytes:
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    if qt_fmt in ("JPG", "WEBP"):
        q = max(1, min(100, int(quality)))
    elif qt_fmt == "PNG":
        # Qt 中 PNG quality: 0=最高压缩最小体积, 100=最快最小压缩
        q = max(0, min(100, int(quality)))
    else:
        q = -1
    ok = img.save(buf, qt_fmt, q)
    if not ok:
        return b""
    return bytes(buf.data())


def _inject_jpeg_meta(jpg_bytes: bytes, meta_payload: bytes) -> bytes:
    if not meta_payload or jpg_bytes[:2] != b"\xff\xd8":
        return jpg_bytes
    insert_pos = 2
    if len(jpg_bytes) > 4 and jpg_bytes[2:4] == b"\xff\xe0":
        app0_len = int.from_bytes(jpg_bytes[4:6], "big")
        insert_pos = 2 + 2 + app0_len
    return jpg_bytes[:insert_pos] + meta_payload + jpg_bytes[insert_pos:]


def _encode_with_limit(
    img: QImage,
    qt_fmt: str,
    quality: int,
    max_bytes: int | None,
    meta_payload: bytes = b"",
) -> bytes:
    raw_bytes = _encode_qimage(img, qt_fmt, quality)
    if not raw_bytes:
        return b""

    payload_limit = max(65536, max_bytes - len(meta_payload)) if max_bytes is not None else None
    if payload_limit is None or len(raw_bytes) <= payload_limit:
        return _inject_jpeg_meta(raw_bytes, meta_payload) if qt_fmt == "JPG" else raw_bytes

    # 有损格式优先二分降质量，尽量保住原始分辨率
    if qt_fmt in ("JPG", "WEBP"):
        lo, hi = 15, max(15, int(quality) - 1)
        best = b""
        while lo <= hi:
            mid = (lo + hi) // 2
            cand = _encode_qimage(img, qt_fmt, mid)
            if not cand:
                break
            if len(cand) <= payload_limit:
                best = cand
                lo = mid + 1
            else:
                hi = mid - 1
        if best:
            return _inject_jpeg_meta(best, meta_payload) if qt_fmt == "JPG" else best

        cand_min = _encode_qimage(img, qt_fmt, 10)
        if cand_min and len(cand_min) <= payload_limit:
            return _inject_jpeg_meta(cand_min, meta_payload) if qt_fmt == "JPG" else cand_min

    # 无损格式或画质已降到底仍超限：按比例逐步微缩死守大小上限
    scales = (0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3)
    try_q = min(int(quality), 85) if qt_fmt in ("JPG", "WEBP") else (0 if qt_fmt == "PNG" else -1)
    for sc in scales:
        sw = max(1, int(round(img.width() * sc)))
        sh = max(1, int(round(img.height() * sc)))
        scaled = img.scaled(sw, sh, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        cand = _encode_qimage(scaled, qt_fmt, try_q)
        if cand and len(cand) <= payload_limit:
            return _inject_jpeg_meta(cand, meta_payload) if qt_fmt == "JPG" else cand

    return _inject_jpeg_meta(raw_bytes, meta_payload) if qt_fmt == "JPG" else raw_bytes


def _unique_output_path(dst_dir: Path, stem: str, ext: str, overwrite: bool) -> Path:
    cand = dst_dir / f"{stem}{ext}"
    if overwrite or not cand.exists():
        return cand
    idx = 1
    while True:
        cand_i = dst_dir / f"{stem} ({idx}){ext}"
        if not cand_i.exists():
            return cand_i
        idx += 1


class PhotoConvertWorker(QThread):
    sig_item_done = Signal(int, bool, str, int, int)  # (row, ok, status_text, src_bytes, dst_bytes)
    sig_progress = Signal(int, int, str)
    sig_finished = Signal(dict)

    def __init__(self, files: list[str], config: dict):
        super().__init__()
        self.files = list(files)
        self.config = dict(config)
        self._cancel = False

    def cancel(self):
        self._cancel = True

    def run(self):
        fmt_key = self.config.get("fmt_key", "jpg")
        quality = int(self.config.get("quality", 92))
        limit_enabled = bool(self.config.get("limit_enabled", False))
        max_mb = float(self.config.get("max_mb", 30.0))
        max_bytes = max(65536, int(max_mb * 1024 * 1024)) if limit_enabled else None
        keep_exif = bool(self.config.get("keep_exif", True))
        max_long_edge = int(self.config.get("max_long_edge", 0))
        bg_color = QColor("#000000" if self.config.get("bg_color", "white") == "black" else "#ffffff")
        out_mode = self.config.get("out_mode", "subdir")
        out_dir_str = str(self.config.get("out_dir", "")).strip()
        overwrite = (out_mode == "overwrite")
        supported = _supported_qt_formats()

        total = len(self.files)
        ok_cnt = 0
        fail_cnt = 0
        total_src_bytes = 0
        total_dst_bytes = 0
        last_out_dir = ""

        for row, fp in enumerate(self.files):
            if self._cancel:
                break
            src_path = Path(fp)
            self.sig_progress.emit(row, total, f"正在处理 ({row + 1}/{total}): {src_path.name}")

            try:
                src_bytes = src_path.stat().st_size
            except OSError:
                fail_cnt += 1
                self.sig_item_done.emit(row, False, "文件不存在", 0, 0)
                continue

            qt_fmt, out_ext = _resolve_target_format(fmt_key, src_path)
            if qt_fmt not in supported:
                fail_cnt += 1
                self.sig_item_done.emit(row, False, f"当前环境不支持 {qt_fmt} 编码", src_bytes, 0)
                continue

            if out_mode == "custom" and out_dir_str:
                dst_dir = Path(out_dir_str)
            elif out_mode == "overwrite":
                dst_dir = src_path.parent
            else:
                dst_dir = src_path.parent / "converted"

            try:
                dst_dir.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                fail_cnt += 1
                self.sig_item_done.emit(row, False, f"创建目录失败: {e}", src_bytes, 0)
                continue
            last_out_dir = str(dst_dir)

            img = load_photo_qimage(fp)
            if img.isNull():
                fail_cnt += 1
                self.sig_item_done.emit(row, False, "无法解码图像", src_bytes, 0)
                continue

            if max_long_edge > 0 and max(img.width(), img.height()) > max_long_edge:
                img = img.scaled(
                    QSize(max_long_edge, max_long_edge),
                    Qt.KeepAspectRatio,
                    Qt.SmoothTransformation,
                )

            if qt_fmt in ("JPG", "BMP") and img.hasAlphaChannel():
                img = _flatten_alpha(img, bg_color)

            meta_payload = b""
            if keep_exif and qt_fmt == "JPG":
                try:
                    segs = _extract_jpeg_meta_segments(fp)
                    if segs:
                        meta_payload = b"".join(segs)
                except Exception:
                    meta_payload = b""

            encoded = _encode_with_limit(img, qt_fmt, quality, max_bytes, meta_payload)
            if not encoded:
                fail_cnt += 1
                self.sig_item_done.emit(row, False, f"{qt_fmt} 编码失败", src_bytes, 0)
                continue

            dst_path = _unique_output_path(dst_dir, src_path.stem, out_ext, overwrite=overwrite)
            try:
                if overwrite and dst_path == src_path:
                    tmp_path = dst_path.with_suffix(dst_path.suffix + ".anicrop_tmp")
                    tmp_path.write_bytes(encoded)
                    os.replace(tmp_path, dst_path)
                else:
                    dst_path.write_bytes(encoded)
            except Exception as e:
                fail_cnt += 1
                self.sig_item_done.emit(row, False, f"写入失败: {e}", src_bytes, 0)
                continue

            dst_bytes = len(encoded)
            ok_cnt += 1
            total_src_bytes += src_bytes
            total_dst_bytes += dst_bytes
            ratio = ((src_bytes - dst_bytes) / float(src_bytes) * 100.0) if src_bytes > 0 else 0.0
            delta_tag = f"-{ratio:.1f}%" if ratio >= 0 else f"+{abs(ratio):.1f}%"
            status = f"✅ {qt_fmt} · {img.width()}×{img.height()} · {_human_size(dst_bytes)} ({delta_tag})"
            self.sig_item_done.emit(row, True, status, src_bytes, dst_bytes)

        self.sig_progress.emit(ok_cnt + fail_cnt, total, "已取消" if self._cancel else "转换完成")
        self.sig_finished.emit({
            "canceled": self._cancel,
            "total": total,
            "ok": ok_cnt,
            "fail": fail_cnt,
            "src_bytes": total_src_bytes,
            "dst_bytes": total_dst_bytes,
            "last_out_dir": last_out_dir,
        })


class PhotoConverterPageWidget(QWidget):
    """可嵌入设置对话框「🔄 照片转换」Tab 或独立窗口的批量格式转换与压缩工具"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.st = QSettings("AnicropGeeks", "AnicropStudio")
        self._files: list[str] = []
        self._file_set: set[str] = set()
        self._worker: PhotoConvertWorker | None = None
        self._last_out_dir = ""
        self.setAcceptDrops(True)
        self._init_ui()
        self._load_prefs()
        self._refresh_format_hints()

    def _init_ui(self):
        self.setStyleSheet("""
            QWidget { background-color: #141418; color: #e4e4e7; font-size: 12px; }
            QGroupBox {
                border: 1px solid #27272f; border-radius: 6px; margin-top: 8px;
                padding: 10px 10px 8px 10px; font-weight: bold; color: #a1a1aa;
            }
            QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; color: #38bdf8; }
            QPushButton {
                background-color: #27272a; border: 1px solid #3f3f46; border-radius: 5px;
                padding: 5px 12px; font-weight: 600; color: #e4e4e7;
            }
            QPushButton:hover { background-color: #3f3f46; border-color: #38bdf8; color: #ffffff; }
            QPushButton:disabled { background-color: #18181b; color: #52525b; border-color: #27272a; }
            QPushButton#PrimaryBtn { background-color: #0284c7; border: none; color: #ffffff; padding: 6px 18px; }
            QPushButton#PrimaryBtn:hover { background-color: #0369a1; }
            QComboBox, QLineEdit, QSpinBox, QDoubleSpinBox {
                background-color: #1c1c22; border: 1px solid #3f3f46; border-radius: 4px;
                padding: 4px 8px; color: #f4f4f5;
            }
            QTreeWidget {
                background-color: #101014; border: 1px solid #27272f; border-radius: 6px;
                color: #e4e4e7; alternate-background-color: #15151a;
            }
            QHeaderView::section {
                background-color: #18181e; color: #a1a1aa; border: none;
                border-bottom: 1px solid #27272f; padding: 5px 8px; font-weight: bold;
            }
            QProgressBar {
                background-color: #1f1f24; border: 1px solid #3f3f46; border-radius: 4px;
                text-align: center; color: #f4f4f5; font-weight: bold; height: 18px;
            }
            QProgressBar::chunk { background-color: #0284c7; border-radius: 3px; }
            QCheckBox { color: #e4e4e7; spacing: 6px; }
        """)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 10)
        root.setSpacing(8)

        # 1. 待转换队列操作行
        top_btns = QHBoxLayout()
        top_btns.setSpacing(6)
        self.btn_add_files = QPushButton("📄 添加图片")
        self.btn_add_files.clicked.connect(self._on_add_files)
        top_btns.addWidget(self.btn_add_files)

        self.btn_add_folder = QPushButton("📁 添加文件夹")
        self.btn_add_folder.clicked.connect(self._on_add_folder)
        top_btns.addWidget(self.btn_add_folder)

        self.cb_recursive = QCheckBox("含子目录")
        top_btns.addWidget(self.cb_recursive)

        top_btns.addStretch()

        self.btn_remove = QPushButton("移除选中")
        self.btn_remove.clicked.connect(self._on_remove_selected)
        top_btns.addWidget(self.btn_remove)

        self.btn_clear = QPushButton("清空列表")
        self.btn_clear.clicked.connect(self._on_clear_files)
        top_btns.addWidget(self.btn_clear)
        root.addLayout(top_btns)

        # 2. 文件列表（支持直接拖入图片或文件夹）
        self.tree = QTreeWidget()
        self.tree.setColumnCount(4)
        self.tree.setHeaderLabels(["文件名", "原格式", "原体积", "状态"])
        self.tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.tree.setRootIsDecorated(False)
        self.tree.setAlternatingRowColors(True)
        self.tree.setMinimumHeight(135)
        hdr = self.tree.header()
        hdr.setSectionResizeMode(0, QHeaderView.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        root.addWidget(self.tree, stretch=1)

        lbl_drop_tip = QLabel("💡 支持直接把图片或文件夹拖进上方列表（支持 JPG / PNG / WebP / TIFF / BMP 及全系相机 RAW 内嵌预览直转）")
        lbl_drop_tip.setStyleSheet("color: #71717a; font-size: 11px;")
        root.addWidget(lbl_drop_tip)

        # 3. 转换与压缩参数组
        grp = QGroupBox("转换与压缩参数")
        gv = QVBoxLayout(grp)
        gv.setSpacing(8)

        # 3a. 输出格式 + 质量滑块
        r_fmt = QHBoxLayout()
        r_fmt.setSpacing(10)
        r_fmt.addWidget(QLabel("目标格式:"))
        self.combo_format = QComboBox()
        self.combo_format.setMinimumWidth(185)
        supported = _supported_qt_formats()
        for key, label, qt_fmt, _ext in FORMAT_OPTIONS:
            show_lbl = label if (qt_fmt is None or qt_fmt in supported) else f"{label} (不可用)"
            self.combo_format.addItem(show_lbl, key)
        self.combo_format.currentIndexChanged.connect(self._on_params_changed)
        r_fmt.addWidget(self.combo_format)

        self.lbl_quality_title = QLabel("照片质量:")
        r_fmt.addWidget(self.lbl_quality_title)
        self.slider_quality = QSlider(Qt.Horizontal)
        self.slider_quality.setRange(10, 100)
        self.slider_quality.setValue(92)
        self.slider_quality.valueChanged.connect(self._on_quality_changed)
        r_fmt.addWidget(self.slider_quality, stretch=1)

        self.lbl_quality_val = QLabel("92%")
        self.lbl_quality_val.setFixedWidth(40)
        self.lbl_quality_val.setStyleSheet("color: #38bdf8; font-weight: bold;")
        r_fmt.addWidget(self.lbl_quality_val)
        gv.addLayout(r_fmt)

        self.lbl_fmt_hint = QLabel("")
        self.lbl_fmt_hint.setStyleSheet("color: #71717a; font-size: 11px;")
        gv.addWidget(self.lbl_fmt_hint)

        # 3b. 大小上限压缩 + 分辨率缩放
        r_limit = QHBoxLayout()
        r_limit.setSpacing(8)
        self.cb_limit_size = QCheckBox("限制最大文件体积:")
        self.cb_limit_size.toggled.connect(self._on_params_changed)
        r_limit.addWidget(self.cb_limit_size)

        self.spin_max_mb = QDoubleSpinBox()
        self.spin_max_mb.setRange(0.2, 500.0)
        self.spin_max_mb.setSingleStep(1.0)
        self.spin_max_mb.setDecimals(1)
        self.spin_max_mb.setValue(30.0)
        self.spin_max_mb.setSuffix(" MB")
        self.spin_max_mb.setFixedWidth(92)
        self.spin_max_mb.valueChanged.connect(self._save_prefs)
        r_limit.addWidget(self.spin_max_mb)

        r_limit.addSpacing(12)
        r_limit.addWidget(QLabel("尺寸上限:"))
        self.combo_resize = QComboBox()
        for key, label, _val in RESIZE_OPTIONS:
            self.combo_resize.addItem(label, key)
        self.combo_resize.currentIndexChanged.connect(self._on_params_changed)
        r_limit.addWidget(self.combo_resize)

        self.spin_resize_custom = QSpinBox()
        self.spin_resize_custom.setRange(256, 16384)
        self.spin_resize_custom.setSingleStep(128)
        self.spin_resize_custom.setValue(2048)
        self.spin_resize_custom.setSuffix(" px")
        self.spin_resize_custom.setFixedWidth(92)
        self.spin_resize_custom.valueChanged.connect(self._save_prefs)
        r_limit.addWidget(self.spin_resize_custom)
        r_limit.addStretch()
        gv.addLayout(r_limit)

        # 3c. EXIF 保留 + 透明通道底色
        r_opt = QHBoxLayout()
        r_opt.setSpacing(14)
        self.cb_keep_exif = QCheckBox("保留 EXIF / XMP / 打星元数据 (JPG 输出)")
        self.cb_keep_exif.setChecked(True)
        self.cb_keep_exif.toggled.connect(self._save_prefs)
        r_opt.addWidget(self.cb_keep_exif)

        r_opt.addWidget(QLabel("透明图转 JPG/BMP 底色:"))
        self.combo_bg = QComboBox()
        self.combo_bg.addItem("纯白", "white")
        self.combo_bg.addItem("纯黑", "black")
        self.combo_bg.currentIndexChanged.connect(self._save_prefs)
        r_opt.addWidget(self.combo_bg)
        r_opt.addStretch()
        gv.addLayout(r_opt)

        # 3d. 输出位置
        r_out = QHBoxLayout()
        r_out.setSpacing(8)
        r_out.addWidget(QLabel("输出位置:"))
        self.combo_out_mode = QComboBox()
        self.combo_out_mode.addItem("原目录新建 converted 子文件夹（推荐）", "subdir")
        self.combo_out_mode.addItem("指定统一输出目录", "custom")
        self.combo_out_mode.addItem("同目录直接覆盖原文件（慎用）", "overwrite")
        self.combo_out_mode.currentIndexChanged.connect(self._on_params_changed)
        r_out.addWidget(self.combo_out_mode)

        self.edit_out_dir = QLineEdit()
        self.edit_out_dir.setPlaceholderText("选择目标输出目录...")
        self.edit_out_dir.textChanged.connect(self._save_prefs)
        r_out.addWidget(self.edit_out_dir, stretch=1)

        self.btn_browse_out = QPushButton("浏览...")
        self.btn_browse_out.clicked.connect(self._on_browse_out_dir)
        r_out.addWidget(self.btn_browse_out)
        gv.addLayout(r_out)

        root.addWidget(grp)

        # 4. 进度与底部执行栏
        self.progress = QProgressBar()
        self.progress.setValue(0)
        root.addWidget(self.progress)

        bot = QHBoxLayout()
        bot.setSpacing(8)
        self.lbl_summary = QLabel("待转换: 0 张")
        self.lbl_summary.setStyleSheet("color: #a1a1aa; font-weight: bold;")
        bot.addWidget(self.lbl_summary)
        bot.addStretch()

        self.btn_open_out = QPushButton("📁 打开输出目录")
        self.btn_open_out.setEnabled(False)
        self.btn_open_out.clicked.connect(self._on_open_out_dir)
        bot.addWidget(self.btn_open_out)

        self.btn_cancel = QPushButton("停止")
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.clicked.connect(self._on_cancel)
        bot.addWidget(self.btn_cancel)

        self.btn_start = QPushButton("⚡ 开始转换")
        self.btn_start.setObjectName("PrimaryBtn")
        self.btn_start.clicked.connect(self._on_start)
        bot.addWidget(self.btn_start)
        root.addLayout(bot)

    def _load_prefs(self):
        fmt_key = str(self.st.value("converter_target_fmt", "jpg"))
        idx = self.combo_format.findData(fmt_key)
        self.combo_format.blockSignals(True)
        self.combo_format.setCurrentIndex(max(0, idx))
        self.combo_format.blockSignals(False)

        self.slider_quality.blockSignals(True)
        try:
            self.slider_quality.setValue(max(10, min(100, int(self.st.value("converter_quality", 92)))))
        except (TypeError, ValueError):
            self.slider_quality.setValue(92)
        self.slider_quality.blockSignals(False)
        self.lbl_quality_val.setText(f"{self.slider_quality.value()}%")

        self.cb_limit_size.blockSignals(True)
        self.cb_limit_size.setChecked(self.st.value("converter_limit_enabled", False, type=bool))
        self.cb_limit_size.blockSignals(False)

        self.spin_max_mb.blockSignals(True)
        try:
            self.spin_max_mb.setValue(max(0.2, min(500.0, float(self.st.value("converter_max_mb", 30.0)))))
        except (TypeError, ValueError):
            self.spin_max_mb.setValue(30.0)
        self.spin_max_mb.blockSignals(False)

        self.cb_keep_exif.blockSignals(True)
        self.cb_keep_exif.setChecked(self.st.value("converter_keep_exif", True, type=bool))
        self.cb_keep_exif.blockSignals(False)

        self.cb_recursive.blockSignals(True)
        self.cb_recursive.setChecked(self.st.value("converter_recursive", False, type=bool))
        self.cb_recursive.blockSignals(False)

        rs_key = str(self.st.value("converter_resize_mode", "none"))
        idx_r = self.combo_resize.findData(rs_key)
        self.combo_resize.blockSignals(True)
        self.combo_resize.setCurrentIndex(max(0, idx_r))
        self.combo_resize.blockSignals(False)

        self.spin_resize_custom.blockSignals(True)
        try:
            self.spin_resize_custom.setValue(max(256, min(16384, int(self.st.value("converter_resize_custom", 2048)))))
        except (TypeError, ValueError):
            self.spin_resize_custom.setValue(2048)
        self.spin_resize_custom.blockSignals(False)

        bg_key = str(self.st.value("converter_bg_color", "white"))
        idx_bg = self.combo_bg.findData(bg_key)
        self.combo_bg.blockSignals(True)
        self.combo_bg.setCurrentIndex(max(0, idx_bg))
        self.combo_bg.blockSignals(False)

        om_key = str(self.st.value("converter_output_mode", "subdir"))
        idx_om = self.combo_out_mode.findData(om_key)
        self.combo_out_mode.blockSignals(True)
        self.combo_out_mode.setCurrentIndex(max(0, idx_om))
        self.combo_out_mode.blockSignals(False)

        self.edit_out_dir.blockSignals(True)
        self.edit_out_dir.setText(str(self.st.value("converter_output_dir", "") or ""))
        self.edit_out_dir.blockSignals(False)

    def _save_prefs(self, *_args):
        self.st.setValue("converter_target_fmt", self.combo_format.currentData())
        self.st.setValue("converter_quality", self.slider_quality.value())
        self.st.setValue("converter_limit_enabled", self.cb_limit_size.isChecked())
        self.st.setValue("converter_max_mb", float(self.spin_max_mb.value()))
        self.st.setValue("converter_keep_exif", self.cb_keep_exif.isChecked())
        self.st.setValue("converter_recursive", self.cb_recursive.isChecked())
        self.st.setValue("converter_resize_mode", self.combo_resize.currentData())
        self.st.setValue("converter_resize_custom", self.spin_resize_custom.value())
        self.st.setValue("converter_bg_color", self.combo_bg.currentData())
        self.st.setValue("converter_output_mode", self.combo_out_mode.currentData())
        self.st.setValue("converter_output_dir", self.edit_out_dir.text().strip())

    def _on_quality_changed(self, val: int):
        self.lbl_quality_val.setText(f"{val}%")
        self._save_prefs()

    def _on_params_changed(self, *_args):
        self._refresh_format_hints()
        self._save_prefs()

    def _refresh_format_hints(self):
        fmt_key = self.combo_format.currentData()
        if fmt_key == "png":
            self.lbl_quality_title.setText("压缩参数:")
            self.slider_quality.setEnabled(True)
            self.lbl_fmt_hint.setText("PNG 为无损格式：数值越低压缩率越高（体积略小、耗时稍长）；勾选体积上限后超限会自动缩图。")
        elif fmt_key in ("bmp", "tif"):
            self.lbl_quality_title.setText("照片质量:")
            self.slider_quality.setEnabled(False)
            self.lbl_fmt_hint.setText(f"{fmt_key.upper()} 为无损/未压缩格式，画质滑块不生效；勾选体积上限后超限会自动缩图。")
        elif fmt_key == "webp":
            self.lbl_quality_title.setText("照片质量:")
            self.slider_quality.setEnabled(True)
            self.lbl_fmt_hint.setText("WebP 兼顾体积与清晰度，支持透明通道；勾选体积上限后会自动二分寻优最高画质。")
        else:
            self.lbl_quality_title.setText("照片质量:")
            self.slider_quality.setEnabled(True)
            self.lbl_fmt_hint.setText("JPG / 保留原格式：推荐质量 90%~95%；勾选体积上限后会自动二分降质压到目标 MB 以内。")

        self.spin_max_mb.setEnabled(self.cb_limit_size.isChecked())
        self.spin_resize_custom.setVisible(self.combo_resize.currentData() == "custom")
        is_custom_out = self.combo_out_mode.currentData() == "custom"
        self.edit_out_dir.setEnabled(is_custom_out)
        self.btn_browse_out.setEnabled(is_custom_out)

    # ---------------- 拖拽导入 ----------------
    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                if url.isLocalFile():
                    event.acceptProposedAction()
                    return
        event.ignore()

    def dropEvent(self, event):
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if paths:
            self.add_paths(paths, recursive=self.cb_recursive.isChecked())
            event.acceptProposedAction()

    def add_paths(self, paths: list[str], recursive: bool = False):
        added = 0
        for raw_p in paths:
            p = Path(raw_p)
            if not p.exists():
                continue
            if p.is_file():
                if self._try_add_file(p):
                    added += 1
            elif p.is_dir():
                if recursive:
                    for root, _dirs, files in os.walk(p):
                        for fn in files:
                            if self._try_add_file(Path(root) / fn):
                                added += 1
                else:
                    for entry in p.iterdir():
                        if entry.is_file() and self._try_add_file(entry):
                            added += 1
        self._update_summary()
        return added

    def _try_add_file(self, p: Path) -> bool:
        ext = p.suffix.lower()
        if ext not in SOURCE_EXTS:
            return False
        norm = os.path.normcase(os.path.abspath(str(p)))
        if norm in self._file_set:
            return False
        try:
            sz = p.stat().st_size
        except OSError:
            return False
        self._file_set.add(norm)
        self._files.append(str(p))
        item = QTreeWidgetItem([p.name, ext.lstrip(".").upper(), _human_size(sz), "等待转换"])
        item.setToolTip(0, str(p))
        self.tree.addTopLevelItem(item)
        return True

    def _on_add_files(self):
        exts_glob = " ".join(f"*{e}" for e in sorted(SOURCE_EXTS))
        files, _ = QFileDialog.getOpenFileNames(
            self, "选择要转换的图片", "", f"支持的图片 ({exts_glob});;所有文件 (*.*)"
        )
        if files:
            self.add_paths(files, recursive=False)

    def _on_add_folder(self):
        d = QFileDialog.getExistingDirectory(self, "选择要批量转换的文件夹", "")
        if d:
            self.add_paths([d], recursive=self.cb_recursive.isChecked())

    def _on_remove_selected(self):
        if self._worker is not None and self._worker.isRunning():
            return
        rows = sorted({self.tree.indexOfTopLevelItem(it) for it in self.tree.selectedItems()}, reverse=True)
        for r in rows:
            if 0 <= r < len(self._files):
                norm = os.path.normcase(os.path.abspath(self._files[r]))
                self._file_set.discard(norm)
                self._files.pop(r)
                self.tree.takeTopLevelItem(r)
        self._update_summary()

    def _on_clear_files(self):
        if self._worker is not None and self._worker.isRunning():
            return
        self._files.clear()
        self._file_set.clear()
        self.tree.clear()
        self.progress.setValue(0)
        self._update_summary()

    def _on_browse_out_dir(self):
        d = QFileDialog.getExistingDirectory(self, "选择输出目录", self.edit_out_dir.text().strip() or "")
        if d:
            self.edit_out_dir.setText(d)

    def _update_summary(self):
        self.lbl_summary.setText(f"待转换: {len(self._files)} 张")

    def _on_start(self):
        if self._worker is not None and self._worker.isRunning():
            return
        if not self._files:
            QMessageBox.information(self, "列表为空", "请先添加或拖入要转换的图片 / 文件夹！")
            return

        out_mode = self.combo_out_mode.currentData()
        out_dir = self.edit_out_dir.text().strip()
        if out_mode == "custom" and not out_dir:
            QMessageBox.warning(self, "未指定输出目录", "请选择统一输出目录，或切换回「原目录新建 converted 子文件夹」。")
            return
        if out_mode == "overwrite":
            ret = QMessageBox.warning(
                self, "覆写确认",
                "当前选择「同目录直接覆盖原文件」，可能会直接覆盖原始图片（无法撤销）。\n\n确认继续？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No
            )
            if ret != QMessageBox.Yes:
                return

        rs_key = self.combo_resize.currentData()
        max_long_edge = 0
        for k, _lbl, val in RESIZE_OPTIONS:
            if k == rs_key:
                max_long_edge = self.spin_resize_custom.value() if val == -1 else val
                break

        cfg = {
            "fmt_key": self.combo_format.currentData(),
            "quality": self.slider_quality.value(),
            "limit_enabled": self.cb_limit_size.isChecked(),
            "max_mb": float(self.spin_max_mb.value()),
            "keep_exif": self.cb_keep_exif.isChecked(),
            "max_long_edge": max_long_edge,
            "bg_color": self.combo_bg.currentData(),
            "out_mode": out_mode,
            "out_dir": out_dir,
        }

        for i in range(self.tree.topLevelItemCount()):
            self.tree.topLevelItem(i).setText(3, "排队中...")
        self.progress.setMaximum(len(self._files))
        self.progress.setValue(0)
        self.btn_start.setEnabled(False)
        self.btn_add_files.setEnabled(False)
        self.btn_add_folder.setEnabled(False)
        self.btn_remove.setEnabled(False)
        self.btn_clear.setEnabled(False)
        self.btn_cancel.setEnabled(True)

        self._worker = PhotoConvertWorker(self._files, cfg)
        self._worker.sig_item_done.connect(self._on_item_done)
        self._worker.sig_progress.connect(self._on_progress)
        self._worker.sig_finished.connect(self._on_finished)
        self._worker.start()

    def _on_cancel(self):
        if self._worker is not None and self._worker.isRunning():
            self._worker.cancel()
            self.btn_cancel.setEnabled(False)

    def _on_item_done(self, row: int, ok: bool, status_text: str, _src_b: int, _dst_b: int):
        item = self.tree.topLevelItem(row)
        if item is None:
            return
        item.setText(3, status_text)
        item.setForeground(3, QColor("#4ade80" if ok else "#f87171"))

    def _on_progress(self, cur: int, total: int, msg: str):
        self.progress.setMaximum(max(1, total))
        self.progress.setValue(cur)
        self.lbl_summary.setText(msg)

    def _on_finished(self, res: dict):
        self.btn_start.setEnabled(True)
        self.btn_add_files.setEnabled(True)
        self.btn_add_folder.setEnabled(True)
        self.btn_remove.setEnabled(True)
        self.btn_clear.setEnabled(True)
        self.btn_cancel.setEnabled(False)

        self._last_out_dir = res.get("last_out_dir", "")
        self.btn_open_out.setEnabled(bool(self._last_out_dir and os.path.isdir(self._last_out_dir)))

        src_b = res.get("src_bytes", 0)
        dst_b = res.get("dst_bytes", 0)
        saved = src_b - dst_b
        pct = (saved / float(src_b) * 100.0) if src_b > 0 else 0.0
        tag = "已取消" if res.get("canceled") else "转换完成"
        saved_txt = f"节省 {_human_size(saved)} ({pct:.1f}%)" if saved >= 0 else f"增加 {_human_size(-saved)}"
        self.lbl_summary.setText(
            f"{tag} · 成功 {res['ok']} / 失败 {res['fail']} · {_human_size(src_b)} → {_human_size(dst_b)} ({saved_txt})"
        )

    def _on_open_out_dir(self):
        if not self._last_out_dir or not os.path.isdir(self._last_out_dir):
            return
        try:
            os.startfile(self._last_out_dir)
        except Exception:
            QDesktopServices.openUrl(QUrl.fromLocalFile(self._last_out_dir))


if __name__ == "__main__":
    app = QApplication(sys.argv)
    w = PhotoConverterPageWidget()
    w.setWindowTitle("Anicrop Studio - 照片转换与压缩")
    w.resize(780, 560)
    w.show()
    sys.exit(app.exec())