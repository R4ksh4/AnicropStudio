# -*- coding: utf-8 -*-
"""
clipboard_wheel.py - Windows 资源管理器剪贴板互通 + 顶部滑入式通知 + Alt 战术轮盘
"""

import math
import os
import shutil
import struct
import subprocess
import tempfile
import time
from pathlib import Path

from PySide6.QtCore import (
    QEasingCurve, QEvent, QMimeData, QObject, QPointF, QRectF,
    QSettings, Qt, QTimer, QUrl, Signal
)

from PySide6.QtGui import (
    QBrush, QColor, QCursor, QFont, QFontMetrics, QLinearGradient,
    QPainter, QPainterPath, QPen, QPixmap, QRadialGradient
)

from PySide6.QtWidgets import (
    QAbstractSpinBox, QApplication, QComboBox, QDialog, QFileDialog,
    QFrame, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QPlainTextEdit, QPushButton, QTextEdit, QVBoxLayout, QWidget
)


# ==============================================================================
# 1. Windows 资源管理器级剪贴板引擎 (CF_HDROP + Preferred DropEffect)
# ==============================================================================
def copy_files_to_clipboard(file_paths: list[str], is_cut: bool = False) -> tuple[bool, int]:
    """将文件列表写入系统剪贴板，完全兼容 Windows 资源管理器复制/剪切"""
    valid = [str(Path(p).resolve()) for p in file_paths if p and os.path.exists(p)]
    if not valid:
        return False, 0

    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(p) for p in valid])
    # Windows Shell 协议: 1 = DROPEFFECT_COPY, 2 = DROPEFFECT_MOVE (剪切)
    effect_bytes = struct.pack("<I", 2 if is_cut else 1)
    mime.setData("Preferred DropEffect", effect_bytes)

    QApplication.clipboard().setMimeData(mime)
    return True, len(valid)


def paste_files_from_clipboard(dest_dir: str) -> dict:
    """从系统剪贴板读取文件并复制/移动到目标目录"""
    if not dest_dir or not os.path.isdir(dest_dir):
        return {"ok": False, "msg": "当前未打开有效文件夹"}

    mime = QApplication.clipboard().mimeData()
    if mime is None or not mime.hasUrls():
        return {"ok": False, "msg": "剪贴板中没有文件"}

    src_paths = []
    for u in mime.urls():
        if u.isLocalFile():
            lp = u.toLocalFile()
            if lp and os.path.exists(lp):
                src_paths.append(Path(lp))

    if not src_paths:
        return {"ok": False, "msg": "剪贴板中没有有效本地文件"}

    is_move = False
    if mime.hasFormat("Preferred DropEffect"):
        raw = bytes(mime.data("Preferred DropEffect"))
        if len(raw) >= 4:
            effect = struct.unpack("<I", raw[:4])[0]
            if effect == 2:
                is_move = True

    dst_root = Path(dest_dir).resolve()
    done_cnt = 0
    skip_cnt = 0

    for src in src_paths:
        try:
            src_resolved = src.resolve()
            dst = dst_root / src.name

            # 剪切到同目录直接跳过，复制到同目录自动生成 "- 副本"
            if src_resolved.parent == dst_root:
                if is_move:
                    skip_cnt += 1
                    continue
                stem, suf = src.stem, src.suffix
                idx = 1
                while dst.exists():
                    tag = " - 副本" if idx == 1 else f" - 副本 ({idx})"
                    dst = dst_root / f"{stem}{tag}{suf}"
                    idx += 1
            else:
                if dst.exists():
                    stem, suf = src.stem, src.suffix
                    idx = 1
                    while dst.exists():
                        dst = dst_root / f"{stem} ({idx}){suf}"
                        idx += 1

            if src.is_dir():
                if is_move:
                    shutil.move(str(src), str(dst))
                else:
                    shutil.copytree(str(src), str(dst))
            else:
                if is_move:
                    shutil.move(str(src), str(dst))
                else:
                    shutil.copy2(str(src), str(dst))
            done_cnt += 1
        except Exception:
            pass

    if is_move and done_cnt > 0:
        QApplication.clipboard().clear()

    action_word = "移动" if is_move else "粘贴"
    if done_cnt == 0 and skip_cnt > 0:
        return {"ok": False, "msg": "文件已在当前目录中"}
    return {
        "ok": done_cnt > 0,
        "count": done_cnt,
        "is_move": is_move,
        "msg": f"已{action_word} {done_cnt} 个文件到当前目录"
    }

def _detect_default_archiver() -> str:
    """自动嗅探本机常见压缩软件路径 (WinRAR / 7-Zip / Bandizip)"""
    candidates = [
        r"C:\Program Files\WinRAR\WinRAR.exe",
        r"C:\Program Files (x86)\WinRAR\WinRAR.exe",
        r"C:\Program Files\7-Zip\7zG.exe",
        r"C:\Program Files\7-Zip\7z.exe",
        r"C:\Program Files\Bandizip\Bandizip.exe",
        r"C:\Program Files\Bandizip\bz.exe",
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return ""


class ExportActionDialog(QDialog):
    """强制弹出的战术动作台：导出 / 在外部软件(PS)打开 / 指定软件压缩"""

    def __init__(self, parent_widget: QWidget, valid_files: list[str], raw_files: list[str]):
        super().__init__(parent_widget)
        self.valid_files = valid_files
        self.raw_files = raw_files
        self.st = QSettings("AnicropGeeks", "AnicropStudio")
        self.chosen_action = None  # "export" | "open_app" | "compress"
        self.export_mode = "jpg"
        self.target_app_path = ""
        self.target_archiver_path = ""
        self.archive_ext = ".zip"

        self.setWindowTitle("⚡ 导出与外部联动中心")
        self.resize(540, 340)
        self.setStyleSheet("""
            QDialog { background-color: #141418; color: #e4e4e7; }
            QLabel { color: #e4e4e7; font-size: 12px; }
            QFrame.Card { background-color: #18181e; border: 1px solid #27272f; border-radius: 6px; padding: 8px; }
            QLineEdit, QComboBox {
                background-color: #121216; border: 1px solid #3f3f46;
                border-radius: 4px; padding: 5px 8px; color: #ffffff; font-size: 11px;
            }
            QLineEdit:focus, QComboBox:focus { border-color: #38bdf8; }
            QPushButton {
                background-color: #27272a; border: 1px solid #3f3f46;
                border-radius: 5px; padding: 6px 12px; font-weight: bold; color: #e4e4e7;
            }
            QPushButton:hover { border-color: #38bdf8; color: #38bdf8; }
            QPushButton#PrimaryBtn { background-color: #0284c7; border: none; color: #ffffff; }
            QPushButton#PrimaryBtn:hover { background-color: #0369a1; }
            QPushButton#GreenBtn { background-color: #16a34a; border: none; color: #ffffff; }
            QPushButton#GreenBtn:hover { background-color: #15803d; }
            QPushButton#PurpleBtn { background-color: #7c3aed; border: none; color: #ffffff; }
            QPushButton#PurpleBtn:hover { background-color: #6d28d9; }
        """)
        self._init_ui()

    def _init_ui(self):
        v = QVBoxLayout(self)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(12)

        raw_cnt = len(self.raw_files)
        tot_cnt = len(self.valid_files)
        summary = f"已锁定 {tot_cnt} 个文件（其中包含 {raw_cnt} 个 RAW 文件）" if raw_cnt else f"已锁定 {tot_cnt} 个图片文件"
        lbl_top = QLabel(f"🎯 {summary}")
        lbl_top.setStyleSheet("color: #38bdf8; font-weight: bold; font-size: 13px;")
        v.addWidget(lbl_top)

        # 1. 导出区
        c_exp = QFrame()
        c_exp.setProperty("class", "Card")
        ce_l = QHBoxLayout(c_exp)
        ce_l.addWidget(QLabel("📤 导出方式:"))
        self.combo_exp = QComboBox()
        if raw_cnt > 0:
            self.combo_exp.addItem("📦 全部导出 (RAW + 转 JPG)", "all")
            self.combo_exp.addItem("🎞️ 仅导出 RAW 原片", "raw")
            self.combo_exp.addItem("📷 仅导出 / 转出 JPG", "jpg")
        else:
            self.combo_exp.addItem("📷 直接导出原图", "jpg")
        ce_l.addWidget(self.combo_exp, stretch=1)
        btn_exp = QPushButton("导出到目录...")
        btn_exp.setObjectName("PrimaryBtn")
        btn_exp.clicked.connect(self._on_export)
        ce_l.addWidget(btn_exp)
        v.addWidget(c_exp)

        # 2. 在其他软件打开 (PS / 像素蛋糕 / LR)
        c_app = QFrame()
        c_app.setProperty("class", "Card")
        ca_l = QVBoxLayout(c_app)
        ca_l.setSpacing(6)
        ca_l.addWidget(QLabel("🎨 在其他软件中打开 (如 Photoshop / 像素蛋糕 / Lightroom):"))
        h_app = QHBoxLayout()
        self.edit_app = QLineEdit(str(self.st.value("ext_open_app_path", "")))
        self.edit_app.setPlaceholderText("指定外部软件 .exe 路径 (如 Photoshop.exe)...")
        h_app.addWidget(self.edit_app, stretch=1)
        btn_b_app = QPushButton("浏览...")
        btn_b_app.clicked.connect(self._browse_app)
        h_app.addWidget(btn_b_app)
        btn_open_app = QPushButton("🚀 打开")
        btn_open_app.setObjectName("GreenBtn")
        btn_open_app.clicked.connect(self._on_open_app)
        h_app.addWidget(btn_open_app)
        ca_l.addLayout(h_app)
        v.addWidget(c_app)

        # 3. 打包压缩 (指定 WinRAR / 7-Zip / Bandizip)
        c_zip = QFrame()
        c_zip.setProperty("class", "Card")
        cz_l = QVBoxLayout(c_zip)
        cz_l.setSpacing(6)
        cz_l.addWidget(QLabel("🗜️ 打包压缩 (支持指定 WinRAR / 7-Zip / Bandizip):"))
        h_zip = QHBoxLayout()
        saved_arch = str(self.st.value("ext_archiver_path", "")) or _detect_default_archiver()
        self.edit_arch = QLineEdit(saved_arch)
        self.edit_arch.setPlaceholderText("指定压缩软件 .exe (如 WinRAR.exe / 7zG.exe)...")
        h_zip.addWidget(self.edit_arch, stretch=1)
        btn_b_arch = QPushButton("浏览...")
        btn_b_arch.clicked.connect(self._browse_archiver)
        h_zip.addWidget(btn_b_arch)
        self.combo_arch_ext = QComboBox()
        self.combo_arch_ext.addItems([".zip", ".rar", ".7z"])
        self.combo_arch_ext.setFixedWidth(64)
        h_zip.addWidget(self.combo_arch_ext)
        btn_comp = QPushButton("📦 压缩...")
        btn_comp.setObjectName("PurpleBtn")
        btn_comp.clicked.connect(self._on_compress)
        h_zip.addWidget(btn_comp)
        cz_l.addLayout(h_zip)
        v.addWidget(c_zip)

        h_bot = QHBoxLayout()
        h_bot.addStretch()
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        h_bot.addWidget(btn_cancel)
        v.addLayout(h_bot)

    def _browse_app(self):
        f, _ = QFileDialog.getOpenFileName(self, "选择外部修图/看图软件", self.edit_app.text() or r"C:\Program Files", "可执行文件 (*.exe);;所有文件 (*.*)")
        if f:
            self.edit_app.setText(f)

    def _browse_archiver(self):
        f, _ = QFileDialog.getOpenFileName(self, "选择压缩软件 (WinRAR / 7-Zip / Bandizip)", self.edit_arch.text() or r"C:\Program Files", "可执行文件 (*.exe);;所有文件 (*.*)")
        if f:
            self.edit_arch.setText(f)

    def _on_export(self):
        self.chosen_action = "export"
        self.export_mode = self.combo_exp.currentData()
        self.accept()

    def _on_open_app(self):
        app_p = self.edit_app.text().strip().strip('"')
        if not app_p or not os.path.isfile(app_p):
            QMessageBox.warning(self, "路径无效", "请先指定有效的外部软件 .exe 路径！")
            return
        self.st.setValue("ext_open_app_path", app_p)
        self.target_app_path = app_p
        self.chosen_action = "open_app"
        self.accept()

    def _on_compress(self):
        arch_p = self.edit_arch.text().strip().strip('"')
        if not arch_p or not os.path.isfile(arch_p):
            QMessageBox.warning(self, "路径无效", "请先指定有效的压缩软件 .exe（如 WinRAR.exe / 7zG.exe）！")
            return
        self.st.setValue("ext_archiver_path", arch_p)
        self.target_archiver_path = arch_p
        self.archive_ext = self.combo_arch_ext.currentText()
        self.chosen_action = "compress"
        self.accept()


def _show_done_location_dialog(parent_widget: QWidget, title: str, message: str, target_path: str, is_file: bool = False):
    """导出/压缩完成弹窗，支持一键打开资源管理器并定位到文件或目录"""
    dlg = QDialog(parent_widget)
    dlg.setWindowTitle(title)
    dlg.setFixedWidth(420)
    dlg.setStyleSheet("""
        QDialog { background-color: #141418; color: #e4e4e7; }
        QLabel { color: #e4e4e7; font-size: 13px; line-height: 1.5; }
        QPushButton {
            background-color: #27272a; border: 1px solid #3f3f46;
            border-radius: 5px; padding: 6px 16px; font-weight: bold; color: #e4e4e7;
        }
        QPushButton:hover { border-color: #38bdf8; color: #38bdf8; }
        QPushButton#OpenLocBtn { background-color: #0284c7; border: none; color: #ffffff; }
        QPushButton#OpenLocBtn:hover { background-color: #0369a1; }
    """)
    v = QVBoxLayout(dlg)
    v.setContentsMargins(18, 18, 18, 16)
    v.setSpacing(14)

    lbl = QLabel(message)
    lbl.setWordWrap(True)
    v.addWidget(lbl)

    btns = QHBoxLayout()
    btns.addStretch()
    btn_open = QPushButton("📂 打开文件位置")
    btn_open.setObjectName("OpenLocBtn")

    def _open_loc():
        abs_p = os.path.normpath(os.path.abspath(target_path))
        try:
            if is_file and os.path.exists(abs_p):
                subprocess.Popen(f'explorer /select,"{abs_p}"')
            elif os.path.exists(abs_p):
                os.startfile(abs_p)
        except Exception:
            pass
        dlg.accept()

    btn_open.clicked.connect(_open_loc)
    btns.addWidget(btn_open)

    btn_ok = QPushButton("确定")
    btn_ok.clicked.connect(dlg.accept)
    btns.addWidget(btn_ok)
    v.addLayout(btns)

    dlg.exec()

def _crop_qimage_norm(qimg, rect_tuple: tuple[float, float, float, float]):
    if qimg.isNull():
        return qimg
    nx, ny, nw, nh = rect_tuple
    w, h = qimg.width(), qimg.height()
    if w <= 0 or h <= 0:
        return qimg
    cx = max(0, min(w - 1, int(round(nx * w))))
    cy = max(0, min(h - 1, int(round(ny * h))))
    cw = max(1, min(w - cx, int(round(nw * w))))
    ch = max(1, min(h - cy, int(round(nh * h))))
    return qimg.copy(cx, cy, cw, ch)


def _export_cropped_image(fp: str, rect_tuple: tuple[float, float, float, float], dst_path: Path) -> bool:
    from album import is_raw_file, load_photo_qimage, save_qimage_with_zipped, _find_companion_jpg
    from raw_fusion import is_rawpy_available, is_low_res_raw_preview, is_raw_decode_enabled, fuse_raw_with_sooc_color

    src = Path(fp)
    if is_raw_file(fp):
        companion = _find_companion_jpg(src)
        if companion and companion.exists():
            img = load_photo_qimage(str(companion))
            meta_src = str(companion)
        else:
            img = load_photo_qimage(fp)
            if not img.isNull() and is_rawpy_available() and (is_low_res_raw_preview(img) or is_raw_decode_enabled()):
                fused = fuse_raw_with_sooc_color(fp, img, half_size=False)
                if not fused.isNull():
                    img = fused
            meta_src = fp
    else:
        img = load_photo_qimage(fp)
        meta_src = fp

    if img.isNull():
        return False
    cropped = _crop_qimage_norm(img, rect_tuple)
    if cropped.isNull():
        return False
    if dst_path.suffix.lower() == ".png":
        return cropped.save(str(dst_path), "PNG")
    return save_qimage_with_zipped(cropped, str(dst_path), meta_src)


def direct_export_files(parent_widget: QWidget, file_paths: list[str], crop_map: dict | None = None) -> dict:
    """强制弹出战术动作台：支持导出 / 在其他软件(PS等)打开 / 指定软件压缩（支持保留预裁剪导出）"""
    from album import deliver_jpg_file, is_raw_file, load_photo_qimage, save_qimage_with_zipped
    from raw_fusion import is_rawpy_available, is_low_res_raw_preview, is_raw_decode_enabled, fuse_raw_with_sooc_color

    valid = [p for p in file_paths if p and os.path.exists(p)]
    if not valid:
        return {"ok": False, "msg": "没有可处理的有效文件"}

    crop_map = crop_map or {}
    raw_files = [p for p in valid if is_raw_file(p)]
    dlg = ExportActionDialog(parent_widget, valid, raw_files)
    if dlg.exec() != QDialog.Accepted or not dlg.chosen_action:
        return {"ok": False, "canceled": True, "msg": "已取消"}

    def _prepare_cropped_temp_list() -> tuple[list[str], str]:
        if not crop_map:
            return valid, ""
        tmp_dir = tempfile.mkdtemp(prefix="anicrop_crop_")
        out_list = []
        for fp in valid:
            if fp in crop_map:
                s = Path(fp)
                ext_out = ".png" if s.suffix.lower() == ".png" else ".jpg"
                dst_tmp = Path(tmp_dir) / f"{s.stem}_crop{ext_out}"
                if _export_cropped_image(fp, crop_map[fp], dst_tmp):
                    out_list.append(str(dst_tmp))
                else:
                    out_list.append(fp)
            else:
                out_list.append(fp)
        return out_list, tmp_dir

    # 分支 1: 在外部软件 (PS / 像素蛋糕 / LR) 打开
    if dlg.chosen_action == "open_app":
        try:
            open_targets, _tmp_dir = _prepare_cropped_temp_list()
            subprocess.Popen([dlg.target_app_path, *open_targets])
            app_name = Path(dlg.target_app_path).stem
            return {"ok": True, "msg": f"已调用 {app_name} 打开 {len(open_targets)} 个文件"}
        except Exception as e:
            return {"ok": False, "msg": f"启动外部软件失败: {e}"}

    # 分支 2: 调用指定压缩软件 (WinRAR / 7-Zip / Bandizip) 打包
    if dlg.chosen_action == "compress":
        first_p = Path(valid[0])
        ext = dlg.archive_ext
        default_arc = str(first_p.parent / f"{first_p.parent.name}_{len(valid)}张{ext}")
        out_arc, _ = QFileDialog.getSaveFileName(
            parent_widget, "保存压缩包", default_arc,
            f"压缩包 (*{ext});;所有文件 (*.*)"
        )
        if not out_arc:
            return {"ok": False, "canceled": True, "msg": "已取消压缩"}

        arch_exe = dlg.target_archiver_path
        exe_low = Path(arch_exe).name.lower()
        comp_targets, tmp_crop_dir = _prepare_cropped_temp_list()
        list_fd, list_path = tempfile.mkstemp(prefix="anicrop_zip_", suffix=".txt")
        try:
            if "winrar" in exe_low or exe_low == "rar.exe":
                list_enc = "utf-16"
                cmd = [arch_exe, "a", "-ep1", "-scul", out_arc, f"@{list_path}"]
            elif "7z" in exe_low:
                list_enc = "utf-8"
                cmd = [arch_exe, "a", "-scsUTF-8", out_arc, f"@{list_path}"]
            elif "bandizip" in exe_low or exe_low == "bz.exe":
                list_enc = "utf-8-sig"
                cmd = [arch_exe, "c", out_arc, f"@{list_path}"]
            else:
                list_enc = "utf-8-sig"
                cmd = [arch_exe, "a", out_arc, *comp_targets]

            with os.fdopen(list_fd, "w", encoding=list_enc) as lf:
                for fp in comp_targets:
                    lf.write(fp + "\n")

            QApplication.setOverrideCursor(Qt.WaitCursor)
            try:
                subprocess.run(cmd, check=False)
            finally:
                QApplication.restoreOverrideCursor()

            if os.path.exists(out_arc):
                _show_done_location_dialog(
                    parent_widget,
                    "🗜️ 压缩完成",
                    f"✅ 已打包压缩 {len(comp_targets)} 个文件！\n\n压缩包位置：\n{out_arc}",
                    out_arc,
                    is_file=True,
                )
                return {"ok": True, "msg": f"已打包压缩 {len(comp_targets)} 个文件 ➔ {Path(out_arc).name}"}
            return {"ok": False, "msg": "压缩软件未生成目标压缩包"}
        except Exception as e:
            return {"ok": False, "msg": f"压缩异常: {e}"}
        finally:
            try:
                if os.path.exists(list_path):
                    os.remove(list_path)
                if tmp_crop_dir and os.path.isdir(tmp_crop_dir):
                    shutil.rmtree(tmp_crop_dir, ignore_errors=True)
            except Exception:
                pass

    # 分支 3: 常规导出到文件夹
    export_mode = dlg.export_mode
    dest_dir = QFileDialog.getExistingDirectory(parent_widget, f"选择导出目标文件夹 ({len(valid)} 个源项目)", "")
    if not dest_dir:
        return {"ok": False, "canceled": True, "msg": "已取消导出"}

    dst_root = Path(dest_dir)
    exported_cnt = 0

    def _safe_dst(path_obj: Path) -> Path:
        if not path_obj.exists():
            return path_obj
        stem, suf = path_obj.stem, path_obj.suffix
        i = 1
        while True:
            cand = dst_root / f"{stem} ({i}){suf}"
            if not cand.exists():
                return cand
            i += 1

    QApplication.setOverrideCursor(Qt.WaitCursor)
    try:
        for fp in valid:
            src = Path(fp)
            is_r = is_raw_file(fp)
            has_crop = fp in crop_map

            if is_r:
                if export_mode in ("raw", "all"):
                    shutil.copy2(src, _safe_dst(dst_root / src.name))
                    exported_cnt += 1
                if export_mode in ("jpg", "all"):
                    if has_crop:
                        jpg_dst = _safe_dst(dst_root / f"{src.stem}_crop.jpg")
                        if _export_cropped_image(fp, crop_map[fp], jpg_dst):
                            exported_cnt += 1
                    else:
                        from album import _find_companion_jpg
                        companion = _find_companion_jpg(src)
                        if companion and companion.exists():
                            if deliver_jpg_file(companion, _safe_dst(dst_root / f"{src.stem}.jpg"), meta_src=str(companion)):
                                exported_cnt += 1
                        else:
                            img = load_photo_qimage(fp)
                            if not img.isNull():
                                if is_rawpy_available() and (is_low_res_raw_preview(img) or is_raw_decode_enabled()):
                                    fused = fuse_raw_with_sooc_color(fp, img, half_size=False)
                                    if not fused.isNull():
                                        img = fused
                                jpg_dst = _safe_dst(dst_root / f"{src.stem}.jpg")
                                if save_qimage_with_zipped(img, str(jpg_dst), fp):
                                    exported_cnt += 1
            else:
                if export_mode in ("jpg", "all"):
                    if has_crop:
                        out_ext = ".png" if src.suffix.lower() == ".png" else ".jpg"
                        crop_dst = _safe_dst(dst_root / f"{src.stem}_crop{out_ext}")
                        if _export_cropped_image(fp, crop_map[fp], crop_dst):
                            exported_cnt += 1
                    else:
                        if deliver_jpg_file(src, _safe_dst(dst_root / src.name), meta_src=fp):
                            exported_cnt += 1
            QApplication.processEvents()
    finally:
        QApplication.restoreOverrideCursor()

    if exported_cnt > 0:
        _show_done_location_dialog(
            parent_widget,
            "📤 导出完成",
            f"✅ 成功导出 {exported_cnt} 个文件！\n\n保存目录：\n{dst_root}",
            str(dst_root),
            is_file=False,
        )
    return {"ok": exported_cnt > 0, "count": exported_cnt, "msg": f"成功导出 {exported_cnt} 个文件到 {dst_root.name}"}

# ==============================================================================
# 2. 顶部滑入式极客通知弹窗 (滑入 -> 停留 5 秒 -> 动画倒放滑出)
# ==============================================================================
class ToastNotification(QWidget):
    def __init__(self, parent: QWidget, text: str, level: str = "success"):
        super().__init__(parent)
        self.text = text
        self.level = level

        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_DeleteOnClose, True)

        self._font = QFont("Microsoft YaHei UI", 10, QFont.Bold)
        fm = QFontMetrics(self._font)
        tw = fm.horizontalAdvance(self.text)
        self._box_w = max(160, min(520, tw + 68))
        self._box_h = 40
        self.resize(self._box_w + 20, self._box_h + 24)

        self._phase = "in"
        self._progress = 0.0
        self._t0 = time.perf_counter()
        self._in_dur = 0.24
        self._hold_dur = 5.0
        self._out_dur = 0.24

        self._ease_out = QEasingCurve(QEasingCurve.OutCubic)
        self._ease_in = QEasingCurve(QEasingCurve.InCubic)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(16)

        self._update_geometry()
        self.show()
        self.raise_()

    def _update_geometry(self):
        p = self.parentWidget()
        if p is None:
            return
        t = self._ease_out.valueForProgress(self._progress) if self._phase == "in" else (
            1.0 if self._phase == "hold" else self._ease_in.valueForProgress(self._progress)
        )
        start_y = -self.height()
        target_y = 44
        cur_y = int(start_y + (target_y - start_y) * t)
        cur_x = (p.width() - self.width()) // 2
        self.move(cur_x, cur_y)

    def _tick(self):
        now = time.perf_counter()
        elapsed = now - self._t0

        if self._phase == "in":
            self._progress = min(1.0, elapsed / self._in_dur)
            if self._progress >= 1.0:
                self._phase = "hold"
                self._t0 = now
        elif self._phase == "hold":
            self._progress = 1.0
            if elapsed >= self._hold_dur:
                self._phase = "out"
                self._t0 = now
        elif self._phase == "out":
            self._progress = max(0.0, 1.0 - elapsed / self._out_dur)
            if self._progress <= 0.0:
                self._timer.stop()
                self.close()
                return

        self._update_geometry()
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        alpha_mul = min(1.0, max(0.0, self._progress))
        painter.setOpacity(alpha_mul)

        box_r = QRectF(10, 6, self._box_w, self._box_h)

        for spread, a in ((6, 35), (3, 65)):
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(0, 0, 0, a))
            painter.drawRoundedRect(box_r.adjusted(-spread * 0.4, spread * 0.3, spread * 0.4, spread * 0.9), 20, 20)

        accent_map = {
            "success": ("#22c55e", "✓"),
            "cut":     ("#facc15", "✂"),
            "info":    ("#38bdf8", "i"),
            "warn":    ("#f97316", "!"),
            "error":   ("#ef4444", "✕"),
        }
        accent_hex, icon_char = accent_map.get(self.level, ("#38bdf8", "i"))
        accent_col = QColor(accent_hex)

        painter.setBrush(QColor(20, 20, 26, 242))
        painter.setPen(QPen(QColor(accent_col.red(), accent_col.green(), accent_col.blue(), 140), 1.2))
        painter.drawRoundedRect(box_r, 20, 20)

        icon_r = QRectF(box_r.left() + 10, box_r.top() + (box_r.height() - 22) / 2.0, 22, 22)
        painter.setBrush(accent_col)
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(icon_r)

        painter.setFont(QFont("Segoe UI", 10, QFont.Bold))
        painter.setPen(QColor("#09090b"))
        painter.drawText(icon_r, Qt.AlignCenter, icon_char)

        txt_r = QRectF(icon_r.right() + 10, box_r.top(), box_r.right() - icon_r.right() - 20, box_r.height())
        painter.setFont(self._font)
        painter.setPen(QColor("#f4f4f5"))
        painter.drawText(txt_r, Qt.AlignVCenter | Qt.AlignLeft, self.text)


# ==============================================================================
# 3. Alt 战术轮盘 (iOS 4 UIAlertView 拟物圆拱水晶按键)
# ==============================================================================
def _make_beveled_sector_path(
    cx: float, cy: float, r_in: float, r_out: float,
    mid_deg: float, half_gap: float = 3.5, corner_r: float = 5.0
) -> QPainterPath:
    """生成带物理凹槽与圆角倒角的扇形实体按钮路径"""
    a_in_off = math.degrees(math.asin(min(0.85, half_gap / max(1.0, r_in))))
    a_out_off = math.degrees(math.asin(min(0.85, half_gap / max(1.0, r_out))))

    in_span = max(4.0, 90.0 - 2.0 * a_in_off)
    out_span = max(4.0, 90.0 - 2.0 * a_out_off)

    out_start = -mid_deg - out_span / 2.0
    out_end = -mid_deg + out_span / 2.0
    in_start = -mid_deg + in_span / 2.0
    in_end = -mid_deg - in_span / 2.0

    path = QPainterPath()
    outer_rect = QRectF(cx - r_out, cy - r_out, r_out * 2.0, r_out * 2.0)
    inner_rect = QRectF(cx - r_in, cy - r_in, r_in * 2.0, r_in * 2.0)

    c_out_deg = math.degrees(corner_r / max(1.0, r_out))
    c_in_deg = math.degrees(corner_r / max(1.0, r_in))

    def _pt(r: float, qt_deg: float) -> QPointF:
        rad = math.radians(-qt_deg)
        return QPointF(cx + math.cos(rad) * r, cy + math.sin(rad) * r)

    p_out_s_in = _pt(r_out - corner_r, out_start)
    p_out_s_arc = _pt(r_out, out_start + c_out_deg)
    p_out_s_corner = _pt(r_out, out_start)

    p_out_e_corner = _pt(r_out, out_end)
    p_out_e_in = _pt(r_out - corner_r, out_end)

    p_in_s_out = _pt(r_in + corner_r, in_start)
    p_in_s_arc = _pt(r_in, in_start - c_in_deg)
    p_in_s_corner = _pt(r_in, in_start)

    p_in_e_corner = _pt(r_in, in_end)
    p_in_e_out = _pt(r_in + corner_r, in_end)

    path.moveTo(p_out_s_in)
    path.quadTo(p_out_s_corner, p_out_s_arc)
    path.arcTo(outer_rect, out_start + c_out_deg, out_span - 2.0 * c_out_deg)
    path.quadTo(p_out_e_corner, p_out_e_in)
    path.lineTo(p_in_s_out)
    path.quadTo(p_in_s_corner, p_in_s_arc)
    path.arcTo(inner_rect, in_start - c_in_deg, -(in_span - 2.0 * c_in_deg))
    path.quadTo(p_in_e_corner, p_in_e_out)
    path.closeSubpath()
    return path


class AltRadialWheelOverlay(QWidget):
    sig_action_triggered = Signal(str)

    SECTORS = [
        ("copy",   "复制", "Ctrl+C", -90.0),   # 上
        ("export", "导出", "Ctrl+S",   0.0),   # 右
        ("cut",    "剪切", "Ctrl+X",  90.0),   # 下
        ("paste",  "粘贴", "Ctrl+V", 180.0),   # 左
    ]

    def __init__(self, parent: QWidget, center_pos: QPointF):
        super().__init__(parent)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self.setMouseTracking(True)

        try:
            self._bg_snapshot = parent.grab() if (parent is not None and parent.isVisible()) else QPixmap()
        except Exception:
            self._bg_snapshot = QPixmap()

        self.setGeometry(parent.rect())

        self._r_outer = 138.0
        self._r_inner = 36.0
        margin = self._r_outer + 24.0
        cx = max(margin, min(self.width() - margin, center_pos.x()))
        cy = max(margin, min(self.height() - margin, center_pos.y()))
        self._center = QPointF(cx, cy)

        self._active_action: str | None = None
        self._progress = 0.0
        self._t0 = time.perf_counter()
        self._ease = QEasingCurve(QEasingCurve.OutBack)
        self._ease.setOvershoot(0.75)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._on_tick)
        self._timer.start(16)

        self.show()
        self.raise_()

    def _on_tick(self):
        self._progress = min(1.0, (time.perf_counter() - self._t0) / 0.32)
        if self._progress >= 1.0:
            self._timer.stop()
        self.update()

    def update_cursor(self, pos: QPointF):
        dx = pos.x() - self._center.x()
        dy = pos.y() - self._center.y()
        dist = math.hypot(dx, dy)
        if dist < self._r_inner:
            new_act = None
        else:
            ang = math.degrees(math.atan2(dy, dx))
            if -135.0 <= ang < -45.0:
                new_act = "copy"
            elif -45.0 <= ang < 45.0:
                new_act = "export"
            elif 45.0 <= ang < 135.0:
                new_act = "cut"
            else:
                new_act = "paste"

        if new_act != self._active_action:
            self._active_action = new_act
            self.update()

    def finish_and_execute(self):
        act = self._active_action
        self._timer.stop()
        self.close()
        if act:
            self.sig_action_triggered.emit(act)

    def mouseMoveEvent(self, event):
        self.update_cursor(event.position())

    def mousePressEvent(self, event):
        self.update_cursor(event.position())
        self.finish_and_execute()
        event.accept()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        # 绝对防崩：从属实例读取快照
        bg_snap = getattr(self, "_bg_snapshot", None)
        if bg_snap is not None and not bg_snap.isNull():
            painter.drawPixmap(0, 0, bg_snap)
            painter.fillRect(self.rect(), QColor(6, 10, 18, int(75 * min(1.0, self._progress * 1.4))))
        else:
            painter.fillRect(self.rect(), QColor(6, 10, 18, 160))

        p = self._progress

        def _cos_lerp(a: float, b: float, u: float) -> float:
            u = max(0.0, min(1.0, u))
            return a + (b - a) * (0.5 - 0.5 * math.cos(math.pi * u))

        # iOS 4 经典三段式弹簧：爆发展开(1.10) -> 明显回弹(0.94) -> 稳稳归位(1.00)
        if p < 0.46:
            t_btn = _cos_lerp(0.05, 1.10, p / 0.46)
        elif p < 0.76:
            t_btn = _cos_lerp(1.10, 0.94, (p - 0.46) / 0.30)
        else:
            t_btn = _cos_lerp(0.94, 1.00, (p - 0.76) / 0.24)

        # 中间圆先行锚定，4 个按钮与外壳围绕中间圆向外展开并回弹
        pc = min(1.0, p / 0.65)
        if pc < 0.60:
            t_center = _cos_lerp(0.20, 1.06, pc / 0.60)
        else:
            t_center = _cos_lerp(1.06, 1.00, (pc - 0.60) / 0.40)

        t = max(0.05, t_btn)
        r_center = self._r_inner * t_center
        r_housing = r_center + (self._r_outer - self._r_inner) * t_btn
        r_btn_out = r_center + (self._r_outer - 8.0 - self._r_inner) * t_btn
        r_btn_in = r_center + 6.0 * t_btn
        cx, cy = self._center.x(), self._center.y()

        # 1. 拟物深沉外投影
        for spread, alpha in ((14, 38), (7, 75), (2, 120)):
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(0, 0, 0, alpha))
            painter.drawEllipse(QPointF(cx, cy + spread * 0.45), r_housing + spread, r_housing + spread)

        # 2. 外壳：iOS 4 经典深海军蓝通透玻璃底座
        housing_g = QLinearGradient(cx, cy - r_housing, cx, cy + r_housing)
        housing_g.setColorAt(0.00, QColor(52, 74, 112, 120))
        housing_g.setColorAt(0.48, QColor(24, 38, 68, 138))
        housing_g.setColorAt(0.52, QColor(14, 24, 48, 150))
        housing_g.setColorAt(1.00, QColor(10, 18, 38, 160))
        painter.setBrush(QBrush(housing_g))
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(QPointF(cx, cy), r_housing, r_housing)

        # 外壳上半部微弱弧形玻璃反光（还原 iOS 4 顶部冷白高光罩）
        painter.save()
        housing_clip = QPainterPath()
        housing_clip.addEllipse(QPointF(cx, cy), r_housing - 1.0, r_housing - 1.0)
        painter.setClipPath(housing_clip)
        gloss_g = QLinearGradient(cx, cy - r_housing, cx, cy)
        gloss_g.setColorAt(0.0, QColor(220, 235, 255, 42))
        gloss_g.setColorAt(1.0, QColor(220, 235, 255, 0))
        painter.setBrush(QBrush(gloss_g))
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(QPointF(cx, cy - r_housing * 0.42), r_housing * 1.15, r_housing * 0.72)
        painter.restore()

        # 枪灰钛金属双层细包边（压暗不抢戏）
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QColor(135, 152, 182, 110), 1.3))
        painter.drawEllipse(QPointF(cx, cy), r_housing - 0.8, r_housing - 0.8)
        painter.setPen(QPen(QColor(3, 7, 16, 230), 1.4))
        painter.drawEllipse(QPointF(cx, cy), r_housing + 0.5, r_housing + 0.5)

        # 3. 四颗独立 iOS 4 锐利水晶按键（深海军蓝 + 50% 玻璃切线 + 底部回光）
        r_mid = (r_btn_in + r_btn_out) * 0.50
        for act_key, title, sub, mid_deg in self.SECTORS:
            is_act = (self._active_action == act_key)
            sec_path = _make_beveled_sector_path(
                cx, cy, r_btn_in, r_btn_out, mid_deg,
                half_gap=4.2 * t, corner_r=5.0 * t
            )
            brect = sec_path.boundingRect()

            # 3.1 底部凹槽加厚投影（双层：深沉近影 + 柔和扩散）
            painter.save()
            painter.translate(0, 2.5)
            painter.setBrush(QColor(2, 5, 14, 95))
            painter.setPen(Qt.NoPen)
            painter.drawPath(sec_path)
            painter.translate(0, -1.0)
            painter.setBrush(QColor(2, 5, 14, 135))
            painter.drawPath(sec_path)
            painter.restore()

            # 3.2 平滑圆柱凸起渐变（上半部提亮，亮 -> 深 -> 浅，微透玻璃）
            btn_g = QLinearGradient(brect.left(), brect.top(), brect.left(), brect.bottom())
            if is_act:
                btn_g.setColorAt(0.00, QColor(210, 224, 245, 182))
                btn_g.setColorAt(0.32, QColor(136, 158, 192, 178))
                btn_g.setColorAt(0.62, QColor(50, 74, 116, 184))
                btn_g.setColorAt(1.00, QColor(84, 114, 158, 186))
            else:
                btn_g.setColorAt(0.00, QColor(148, 168, 198, 165))
                btn_g.setColorAt(0.32, QColor(78, 98, 134, 162))
                btn_g.setColorAt(0.62, QColor(22, 38, 70, 174))
                btn_g.setColorAt(1.00, QColor(46, 68, 108, 180))

            painter.setBrush(QBrush(btn_g))
            painter.setPen(Qt.NoPen)
            painter.drawPath(sec_path)

            # 3.3 顶部 1px 迎光高光棱（加亮上缘反光）
            painter.save()
            painter.setClipPath(sec_path)
            painter.translate(0, 1.0)
            bevel_g = QLinearGradient(brect.left(), brect.top(), brect.left(), brect.bottom())
            bevel_g.setColorAt(0.00, QColor(255, 255, 255, 225 if is_act else 155))
            bevel_g.setColorAt(0.35, QColor(255, 255, 255, 55 if is_act else 32))
            bevel_g.setColorAt(1.00, QColor(255, 255, 255, 0))
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(QBrush(bevel_g), 1.4))
            painter.drawPath(sec_path)
            painter.restore()

            # 3.4 凹槽外刻加厚深蓝黑包边 (1.8px 立体隔离)
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(QColor(4, 10, 22, 238), 1.8))
            painter.drawPath(sec_path)

        # 4. 中心圆钮 (同步 iOS 4 深海蓝内凹水晶质感)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(2, 6, 16, 95))
        painter.drawEllipse(QPointF(cx, cy + 1.5), r_center, r_center)

        c_grad = QLinearGradient(cx, cy - r_center, cx, cy + r_center)
        c_grad.setColorAt(0.00, QColor(102, 124, 156, 145))
        c_grad.setColorAt(0.32, QColor(52, 72, 106, 158))
        c_grad.setColorAt(0.62, QColor(20, 35, 65, 172))
        c_grad.setColorAt(1.00, QColor(40, 60, 96, 178))
        painter.setBrush(QBrush(c_grad))
        painter.setPen(QPen(QColor(5, 12, 26, 225), 1.3))
        painter.drawEllipse(QPointF(cx, cy), r_center, r_center)

        c_bevel_g = QLinearGradient(cx, cy - r_center, cx, cy + r_center)
        c_bevel_g.setColorAt(0.0, QColor(220, 235, 255, 130))
        c_bevel_g.setColorAt(0.5, QColor(220, 235, 255, 20))
        c_bevel_g.setColorAt(1.0, QColor(220, 235, 255, 0))
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QBrush(c_bevel_g), 1.0))
        painter.drawEllipse(QPointF(cx, cy), r_center - 1.0, r_center - 1.0)

        painter.setFont(QFont("Microsoft YaHei UI", 9, QFont.Bold))
        center_txt = {"copy": "复制", "cut": "剪切", "paste": "粘贴", "export": "导出"}.get(self._active_action, "ALT")
        c_rect = QRectF(cx - r_center, cy - r_center, r_center * 2, r_center * 2)
        painter.setPen(QColor(0, 0, 0, 220))
        painter.drawText(c_rect.adjusted(0, -1, 0, -1), Qt.AlignCenter, center_txt)
        painter.setPen(QColor("#ffffff") if self._active_action else QColor("#cbd5e1"))
        painter.drawText(c_rect, Qt.AlignCenter, center_txt)

        # 5. iOS 4 标志性浮雕字 (白字 + 底部 1px 黑色内刻深影)
        if self._progress > 0.35:
            for act_key, title, sub, mid_deg in self.SECTORS:
                is_act = (self._active_action == act_key)
                rad = math.radians(mid_deg)
                tx = cx + math.cos(rad) * r_mid
                ty = cy + math.sin(rad) * r_mid

                painter.setFont(QFont("Microsoft YaHei UI", 11, QFont.Bold))
                painter.setPen(QColor(0, 0, 0, 225))
                painter.drawText(QRectF(tx - 40, ty - 17, 80, 20), Qt.AlignCenter, title)
                painter.setPen(QColor("#ffffff"))
                painter.drawText(QRectF(tx - 40, ty - 16, 80, 20), Qt.AlignCenter, title)

                painter.setFont(QFont("Consolas", 8, QFont.Bold if is_act else QFont.Normal))
                painter.setPen(QColor(0, 0, 0, 200))
                painter.drawText(QRectF(tx - 40, ty + 3, 80, 14), Qt.AlignCenter, sub)
                painter.setPen(QColor("#e2e8f0") if is_act else QColor("#94a3b8"))
                painter.drawText(QRectF(tx - 40, ty + 4, 80, 14), Qt.AlignCenter, sub)

# ==============================================================================
# 4. 全局快捷键与 Alt 轮盘控制器
# ==============================================================================

class TacticalClipboardController(QObject):
    def __init__(self, main_window):
        super().__init__(main_window)
        self.win = main_window
        self._wheel: AltRadialWheelOverlay | None = None
        self._active_toast: ToastNotification | None = None
        self._alt_held = False

        self._cut_watch_files: set[str] = set()

    def show_toast(self, msg: str, level: str = "success"):
        if self._active_toast is not None:
            try:
                self._active_toast.close()
            except Exception:
                pass
            self._active_toast = None
        self._active_toast = ToastNotification(self.win, msg, level=level)

    def _get_target_files_for_clipboard(self) -> list[str]:
        idx = self.win.stack.currentIndex()
        if idx == 0:
            album = self.win.page_album
            if album.page_stack.currentIndex() == 2:
                p = album.photo_viewer.get_active_path()
                return [p] if p else []
            sel = album.gallery.delegate.selected_set
            if sel:
                return list(sel)
            cur = album.gallery.currentIndex()
            if cur.isValid() and not bool(cur.data(album.model.ROLE_IS_DIR)):
                fp = cur.data(Qt.UserRole)
                return list(album.gallery.delegate.burst_groups.get(fp, [fp]))
        elif idx == 1:
            dr = self.win.page_darkroom
            if dr.stack.currentIndex() == 1:
                p = dr.photo_viewer.get_active_path()
                return [p] if p else []
            cur = dr.gallery.currentIndex()
            if cur.isValid():
                fp = cur.data(Qt.UserRole)
                return list(dr.gallery.delegate.burst_groups.get(fp, [fp]))
        return []

    def _set_cut_visual_state(self, cut_paths: set[str]):
        album = self.win.page_album
        if hasattr(album.gallery.delegate, "cut_set"):
            album.gallery.delegate.cut_set = set(cut_paths)
            album.gallery.viewport().update()

    def execute_action(self, action: str):
        cur_tab = self.win.stack.currentIndex()

        if action in ("copy", "cut"):
            files = self._get_target_files_for_clipboard()
            if not files:
                self.show_toast("请先选中或聚焦照片", "warn")
                return
            is_cut = (action == "cut")
            ok, cnt = copy_files_to_clipboard(files, is_cut=is_cut)
            if ok:
                if is_cut:
                    self._cut_watch_files = set(files)
                    self._set_cut_visual_state(self._cut_watch_files)
                    self.show_toast(f"已剪切 {cnt} 张照片（切到目标目录或资源管理器 Ctrl+V 移动）", "cut")
                else:
                    self._cut_watch_files.clear()
                    self._set_cut_visual_state(set())
                    self.show_toast(f"复制成功（{cnt} 张照片已写入系统剪贴板）", "success")

        elif action == "paste":
            if cur_tab == 0:
                album = self.win.page_album
                if not album.current_dir or not os.path.isdir(album.current_dir):
                    self.show_toast("请先打开目标文件夹再粘贴", "warn")
                    return
                res = paste_files_from_clipboard(album.current_dir)
                if res.get("ok"):
                    if res.get("is_move"):
                        # 清理失效的剪切状态与已选集合
                        album.gallery.delegate.selected_set.difference_update(self._cut_watch_files)
                        self._cut_watch_files.clear()
                        self._set_cut_visual_state(set())
                        album._on_selection_updated()
                    self.show_toast(res["msg"], "success")
                    album.load_folder(album.current_dir, record_history=False)
                else:
                    self.show_toast(res.get("msg", "粘贴失败"), "warn")
            else:
                self.show_toast("请在「漫展画廊相册」中粘贴文件", "info")

        

        elif action == "export":
            if cur_tab not in (0, 1):
                self.show_toast("直接导出快捷键仅在画廊和暗房生效", "info")
                return

            active_viewer = None
            if cur_tab == 0:
                album = self.win.page_album
                if album.page_stack.currentIndex() == 2:
                    active_viewer = album.photo_viewer
                files = self._get_target_files_for_clipboard()
            else:
                dr = self.win.page_darkroom
                if dr.stack.currentIndex() == 1:
                    active_viewer = dr.photo_viewer
                    p = dr.photo_viewer.get_active_path()
                    files = [p] if p else []
                else:
                    # 暗房网格中优先导出当前已挑选/保留的好片；若全空则取当前高亮卡片
                    kept = [p for p in dr.all_darkroom_photos if p not in dr.gallery.delegate.hidden_set]
                    if kept:
                        files = kept
                    else:
                        files = self._get_target_files_for_clipboard()

            if not files:
                self.show_toast("请先选中或聚焦要导出的照片", "warn")
                return

            crop_map = None
            if active_viewer is not None and hasattr(active_viewer, "get_active_crop_info"):
                c_info = active_viewer.get_active_crop_info()
                if c_info is not None:
                    c_path, c_rect = c_info
                    if c_path in files:
                        ratio_lbl = active_viewer.get_active_crop_label() if hasattr(active_viewer, "get_active_crop_label") else ""
                        box = QMessageBox(self.win)
                        box.setWindowTitle("✂️ 检测到预裁剪状态")
                        box.setIcon(QMessageBox.Question)
                        box.setText(
                            f"检测到当前照片处于预裁剪状态（比例: {ratio_lbl or '自定义'}）。\n\n"
                            f"导出时是否保留裁切区域？"
                        )
                        btn_crop = box.addButton("✂️ 保留裁切导出", QMessageBox.YesRole)
                        btn_orig = box.addButton("📷 导出完整原图", QMessageBox.NoRole)
                        btn_cancel = box.addButton("取消", QMessageBox.RejectRole)
                        box.setDefaultButton(btn_crop)
                        box.exec()
                        clicked = box.clickedButton()
                        if clicked is btn_cancel:
                            return
                        if clicked is btn_crop:
                            crop_map = {c_path: (c_rect.x(), c_rect.y(), c_rect.width(), c_rect.height())}

            res = direct_export_files(self.win, files, crop_map=crop_map)
            if res.get("canceled"):
                return
            if res.get("ok"):
                self.show_toast(res["msg"], "success")
            else:
                self.show_toast(res.get("msg", "导出失败"), "error")

    def _is_tactical_context_active(self) -> bool:
        """仅在画廊(0)/暗房(1)主界面且未处于弹窗、文本输入态时允许触发"""
        if not self.win.isActiveWindow():
            return False
        if QApplication.activeModalWidget() is not None or QApplication.activePopupWidget() is not None:
            return False
        if self.win.stack.currentIndex() not in (0, 1):
            return False
        fw = QApplication.focusWidget()
        if isinstance(fw, (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox)):
            return False
        return True

    def eventFilter(self, obj, event):
        etype = event.type()

        # 0. 用户从 Windows 资源管理器粘贴完切回本软件时，自动检测剪切文件是否已被移走并刷新画廊
        if etype == QEvent.WindowActivate and obj is self.win and self._cut_watch_files:
            gone = {p for p in self._cut_watch_files if not os.path.exists(p)}
            if gone:
                self._cut_watch_files -= gone
                album = self.win.page_album
                album.gallery.delegate.selected_set -= gone
                if hasattr(album.gallery.delegate, "cut_set"):
                    album.gallery.delegate.cut_set -= gone
                album._on_selection_updated()
                if album.current_dir and os.path.isdir(album.current_dir):
                    album.load_folder(album.current_dir, record_history=False)
                self.show_toast(f"检测到 {len(gone)} 张剪切照片已移出，画廊已同步更新", "info")

        # 失焦时（如 Alt+Tab 切走）自动收起轮盘，防止卡死在按住状态
        if etype == QEvent.WindowDeactivate and obj is self.win and self._alt_held:
            self._alt_held = False
            if self._wheel is not None:
                w = self._wheel
                self._wheel = None
                w.close()

        # 1. 长按 Alt 唤醒战术轮盘，鼠标划动选择，松开 Alt 执行（仅限画廊/暗房）
        if etype == QEvent.KeyPress and event.key() == Qt.Key_Alt:
            if not self._alt_held:
                if (event.modifiers() & (Qt.ControlModifier | Qt.ShiftModifier)) or not self._is_tactical_context_active():
                    return super().eventFilter(obj, event)
            if not event.isAutoRepeat() and not self._alt_held:
                self._alt_held = True
                local_pos = self.win.mapFromGlobal(QCursor.pos())
                self._wheel = AltRadialWheelOverlay(self.win, QPointF(local_pos))
                self._wheel.sig_action_triggered.connect(self.execute_action)
                return True
            return True

        if etype == QEvent.KeyRelease and event.key() == Qt.Key_Alt:
            if not event.isAutoRepeat() and self._alt_held:
                self._alt_held = False
                if self._wheel is not None:
                    w = self._wheel
                    self._wheel = None
                    w.finish_and_execute()
                return True

        if self._alt_held and self._wheel is not None and etype == QEvent.MouseMove:
            local_pos = self.win.mapFromGlobal(QCursor.pos())
            self._wheel.update_cursor(QPointF(local_pos))
            return True

        # 2. Ctrl+C / Ctrl+X / Ctrl+V / Ctrl+S 快捷键（严格限制仅在画廊/暗房且非输入态生效）
        if etype == QEvent.ShortcutOverride or etype == QEvent.KeyPress:
            mods = event.modifiers()
            if (mods & Qt.ControlModifier) and not (mods & Qt.AltModifier):
                k = event.key()
                if k in (Qt.Key_C, Qt.Key_X, Qt.Key_V, Qt.Key_S) and self._is_tactical_context_active():
                    if etype == QEvent.KeyPress:
                        act_map = {
                            Qt.Key_C: "copy",
                            Qt.Key_X: "cut",
                            Qt.Key_V: "paste",
                            Qt.Key_S: "export",
                        }
                        self.execute_action(act_map[k])
                    event.accept()
                    return True

        return super().eventFilter(obj, event)