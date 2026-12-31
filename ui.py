from watermark_ui import WatermarkPageWidget
from inpaint_ui import InpaintPageWidget
from airlink_ui import AirLinkPageWidget
from photo_converter_ui import PhotoConverterPageWidget
from boot_flash import BootFlash
import sys
import os
import shutil
import math
from pathlib import Path
from PySide6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QLabel, 
    QLineEdit, QPushButton, QFileDialog, QCheckBox, QProgressBar, QSlider,
    QTextEdit, QFrame, QMessageBox, QGroupBox, QStackedWidget, QComboBox,
    QTabWidget, QDialog, QApplication, QSizePolicy, QDoubleSpinBox
)
from PySide6.QtCore import Qt, Signal, QSettings, QUrl, QObject, QRunnable, QThreadPool, QTimer, QPointF, QSize
from PySide6.QtGui import (
    QTextCursor, QDragEnterEvent, QDragMoveEvent, QDragLeaveEvent, QDropEvent,
    QDesktopServices, QPainter, QColor, QFont, QFontMetricsF, QImage
)

from raw_sorter import RawSorterWorker
from album import (
    AlbumPageWidget, RawGalleryPageWidget, DarkroomPageWidget, parse_photo_exif, get_app_cache_root,
    DEFAULT_SHORTCUTS, FIXED_SHORTCUTS, load_shortcuts, save_shortcut, reset_shortcuts
)
from indicator_sphere import IndicatorSphere
from splash_overlay import SplashOverlay
from clipboard_wheel import TacticalClipboardController
from lens_badge import badge_color, detect_lens_badge, format_lens_rich_html

DARK_STYLE_SHEET = """
QMainWindow {
    background-color: #0e0e11;
}

QWidget {
    color: #e4e4e7;
    font-family: "Microsoft YaHei UI", "Segoe UI", "Microsoft YaHei", sans-serif;
    font-size: 13px;
}

#TopNavWidget {
    background-color: #141418;
    border-bottom: 1px solid #27272f;
}

#AppTitleLabel {
    font-size: 13px;
    font-weight: bold;
    color: #38bdf8;
    padding-left: 6px;
    padding-right: 14px;
}

QPushButton.NavTab {
    background-color: transparent;
    border: none;
    border-bottom: 2px solid transparent;
    padding: 4px 12px 6px 12px;
    font-weight: 600;
    font-size: 12px;
    color: #a1a1aa;
}

QPushButton.NavTab:hover {
    color: #f4f4f5;
    background-color: #1f1f24;
}

QPushButton.NavTabActive {
    color: #38bdf8;
    border-bottom: 2px solid #38bdf8;
    background-color: #18181e;
}

QPushButton.NavTabDisabled {
    color: #52525b;
}

#LeftRailWidget {
    background-color: #141418;
    border-right: 1px solid #27272f;
}

QGroupBox {
    background-color: #141418;
    border: 1px solid #27272f;
    border-radius: 8px;
    margin-top: 12px;
    padding-top: 14px;
    font-weight: bold;
    color: #38bdf8;
}

QGroupBox::title {
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 4px;
}

QFrame.DropBox {
    background-color: #18181e;
    border: 2px dashed #3f3f46;
    border-radius: 8px;
    padding: 8px;
}

QFrame.DropBoxHover {
    background-color: #0c4a6e;
    border: 2px dashed #38bdf8;
}

QFrame.DropBoxReady {
    background-color: #18181e;
    border: 1px solid #0284c7;
}

QLineEdit, QComboBox {
    background-color: #1c1c22;
    border: 1px solid #3f3f46;
    border-radius: 6px;
    padding: 6px 10px;
    color: #fafafa;
}

QLineEdit:focus, QComboBox:focus {
    border: 1px solid #38bdf8;
    background-color: #202028;
}

QComboBox QAbstractItemView {
    background-color: #141418;
    border: 1px solid #3f3f46;
    selection-background-color: #0284c7;
    color: #f4f4f5;
    padding: 4px;
}

QPushButton {
    background-color: #1f1f24;
    border: 1px solid #3f3f46;
    border-radius: 6px;
    padding: 6px 14px;
    font-weight: 500;
}

QPushButton:hover {
    background-color: #2f2f38;
}

QPushButton#PrimaryBtn {
    background-color: #0284c7;
    border: 1px solid #0284c7;
    color: #ffffff;
    font-weight: bold;
    padding: 8px 20px;
    font-size: 14px;
}

QPushButton#PrimaryBtn:hover {
    background-color: #0369a1;
}

QPushButton#DangerBtn {
    background-color: #991b1b;
    border: 1px solid #991b1b;
    color: #ffffff;
    font-weight: bold;
}

QProgressBar {
    background-color: #1f1f24;
    border: 1px solid #3f3f46;
    border-radius: 6px;
    text-align: center;
    color: #f4f4f5;
    font-weight: bold;
    height: 18px;
}

QProgressBar::chunk {
    background-color: #0284c7;
    border-radius: 5px;
}

QTextEdit#LogConsole {
    background-color: #09090b;
    border: 1px solid #27272f;
    border-radius: 6px;
    font-family: "Consolas", "Cascadia Code", monospace;
    font-size: 12px;
    color: #d4d4d8;
    padding: 8px;
}

QTabWidget::pane {
    border: 1px solid #27272f;
    background-color: #141418;
    border-radius: 6px;
}

QTabBar::tab {
    background-color: #18181e;
    color: #a1a1aa;
    padding: 8px 16px;
    margin-right: 4px;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
    font-weight: bold;
}

QTabBar::tab:selected {
    background-color: #141418;
    color: #38bdf8;
    border-bottom: 2px solid #38bdf8;
}

QScrollArea {
    background-color: transparent;
    border: none;
}

QScrollArea > QWidget > QWidget {
    background-color: transparent;
}
"""


class PathDropBox(QFrame):
    path_changed = Signal(str)
    sig_log_notify = Signal(str, str)

    def __init__(self, title: str, subtitle: str, parent=None):
        super().__init__(parent)
        self.title_text = title
        self.subtitle_text = subtitle
        self.current_path = ""
        self.setAcceptDrops(True)
        self.setProperty("class", "DropBox")
        self._init_ui()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)

        header_layout = QHBoxLayout()
        self.lbl_title = QLabel(self.title_text)
        self.lbl_title.setStyleSheet("font-weight: bold; color: #f4f4f5; font-size: 13px;")
        self.lbl_title.setAcceptDrops(False)
        header_layout.addWidget(self.lbl_title)

        header_layout.addStretch()

        self.btn_browse = QPushButton("📁 浏览...")
        self.btn_browse.setAcceptDrops(False)
        self.btn_browse.clicked.connect(self._on_browse_clicked)
        header_layout.addWidget(self.btn_browse)

        self.btn_clear = QPushButton("✕ 清空")
        self.btn_clear.setAcceptDrops(False)
        self.btn_clear.setVisible(False)
        self.btn_clear.clicked.connect(self.clear_path)
        header_layout.addWidget(self.btn_clear)

        layout.addLayout(header_layout)

        self.edit_path = QLineEdit()
        self.edit_path.setPlaceholderText(self.subtitle_text)
        self.edit_path.setAcceptDrops(False)
        self.edit_path.textChanged.connect(self._on_text_changed)
        layout.addWidget(self.edit_path)

        self.lbl_hint = QLabel("💡 拖拽文件夹扔到此方框内，或点击右上角浏览")
        self.lbl_hint.setStyleSheet("color: #71717a; font-size: 11px;")
        self.lbl_hint.setAcceptDrops(False)
        layout.addWidget(self.lbl_hint)

    def dragEnterEvent(self, event: QDragEnterEvent):
        mime = event.mimeData()
        if mime.hasUrls() or mime.hasFormat("text/uri-list"):
            event.acceptProposedAction()
            self.setProperty("class", "DropBox DropBoxHover")
            self.style().polish(self)
            self.sig_log_notify.emit(f"🎯 识别到拖拽移入: [{self.title_text}]", "INFO")
        else:
            event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent):
        self._refresh_box_style()
        event.accept()

    def dropEvent(self, event: QDropEvent):
        mime = event.mimeData()
        if mime.hasUrls():
            urls = mime.urls()
            if urls:
                local_path = urls[0].toLocalFile()
                p = Path(local_path)
                target_dir = str(p if p.is_dir() else p.parent)
                self.set_path(target_dir)
                self.sig_log_notify.emit(f"✅ 成功吸附路径: {target_dir}", "SUCCESS")
                event.acceptProposedAction()
        self._refresh_box_style()

    def _on_browse_clicked(self):
        selected_dir = QFileDialog.getExistingDirectory(self, f"选择 {self.title_text}", self.current_path or "")
        if selected_dir:
            self.set_path(selected_dir)

    def _on_text_changed(self, text: str):
        self.current_path = text.strip()
        self.btn_clear.setVisible(bool(self.current_path))
        self._refresh_box_style()
        self.path_changed.emit(self.current_path)

    def _refresh_box_style(self):
        self.setProperty("class", "DropBox DropBoxReady" if self.current_path else "DropBox")
        self.style().polish(self)

    def set_path(self, path: str):
        self.edit_path.setText(path)

    def get_path(self) -> str:
        return self.edit_path.text().strip()

    def clear_path(self):
        self.edit_path.clear()


class LogConsole(QTextEdit):
    def __init__(self):
        super().__init__()
        self.setObjectName("LogConsole")
        self.setReadOnly(True)

    def append_log(self, text: str, level: str = "INFO"):
        color_map = {"INFO": "#d4d4d8", "SUCCESS": "#4ade80", "WARN": "#facc15", "ERROR": "#f87171"}
        color = color_map.get(level.upper(), "#d4d4d8")
        self.append(f'<span style="color: {color};">{text}</span>')
        self.moveCursor(QTextCursor.End)


class LensBadgeLabel(QLabel):
    """原生 QLabel 镜头徽章：与右侧参数值共用字体、字重、颜色和 ClearType 渲染。

    整行只保留一种字体；红 L 仅通过同一段富文本改变颜色，不再自行离屏绘制，
    因此不会出现镜头行发灰、发虚、与参数栏清晰度不一致的问题。
    """

    def __init__(
        self,
        text: str = "--",
        default_color: str = "#ffffff",
        font_size_px: int = 11,
        badge_size_delta: int = 0,
        badge_y_offset: float = 0.0,
        is_light_bg: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self._lens_text = ""
        self._default_color = default_color
        self._font_size_px = max(1, int(font_size_px))
        self._is_light_bg = bool(is_light_bg)
        self._badge_size_delta = int(badge_size_delta)
        self._badge_y_offset = float(badge_y_offset)
        self._badge_span = None
        self._badge_kind = None
        self._badge_color = default_color

        self.setObjectName("LensBadgeLabel")
        self.setTextFormat(Qt.RichText)
        self.setWordWrap(True)
        self.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.setTextInteractionFlags(Qt.NoTextInteraction)
        self._apply_native_style()
        self.set_lens_text(text)

    def _apply_native_style(self):
        # 与 add_prop() 里的参数值 QLabel 完全同源：Segoe UI / 11px / 600 / 纯白。
        self.setStyleSheet(
            f"QLabel#LensBadgeLabel {{ color: {self._default_color}; font-size: {self._font_size_px}px; "
            "font-weight: 600; font-family: 'Segoe UI', 'Consolas', sans-serif; "
            "background: transparent; border: none; }"
        )

    def _render_native_text(self):
        super().setText(format_lens_rich_html(
            self._lens_text,
            default_color=self._default_color,
            is_light_bg=self._is_light_bg,
        ))

    def set_lens_text(self, lens_str: str):
        s = str(lens_str or "--")
        badge = detect_lens_badge(s)
        span = badge.get("span") if badge else None
        kind = badge.get("kind") if badge else None
        col = badge_color(badge, is_light_bg=self._is_light_bg) if badge else self._default_color
        if s == self._lens_text and span == self._badge_span and kind == self._badge_kind and col == self._badge_color:
            return
        self._lens_text = s
        self._badge_span = span
        self._badge_kind = kind
        self._badge_color = col
        self._render_native_text()

    def setText(self, text: str):
        self.set_lens_text(text)

    def text(self) -> str:
        return self._lens_text

    def set_default_color(self, color: str):
        if color != self._default_color:
            self._default_color = color
            if self._badge_span is None:
                self._badge_color = color
            self._apply_native_style()
            self._render_native_text()

    def set_font_pixel_size(self, px: int):
        px = max(1, int(px))
        if px != self._font_size_px:
            self._font_size_px = px
            self._apply_native_style()
            self._render_native_text()


class _KeyCaptureDialog(QDialog):
    """模态按键捕获：按一个 A~Z 字母键完成绑定，Esc 取消"""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.key_name = ""
        self.setWindowTitle("设置快捷键")
        self.setModal(True)
        self.setFixedSize(340, 120)
        v = QVBoxLayout(self)
        lbl = QLabel("请按下新的快捷键（仅限 A ~ Z 字母键）\n按 Esc 取消")
        lbl.setAlignment(Qt.AlignCenter)
        v.addWidget(lbl)

    def keyPressEvent(self, event):
        k = event.key()
        if k == Qt.Key_Escape:
            self.reject()
            return
        if Qt.Key_A <= k <= Qt.Key_Z:
            self.key_name = chr(k)
            self.accept()


class _CacheInfoSignals(QObject):
    completed = Signal(dict)


class _CacheInfoTask(QRunnable):
    """在线程池中分类统计 thumbs / avatars / meta 缓存占用"""

    def __init__(self, root: Path, parent=None):
        super().__init__()
        self.root = root
        self.setAutoDelete(False)
        self.signals = _CacheInfoSignals(parent)

    def run(self):
        try:
            from cache_layout import scan_cache_breakdown
            stats = scan_cache_breakdown(self.root)
            if hasattr(self, "signals") and self.signals is not None:
                self.signals.completed.emit(stats)
        except (RuntimeError, Exception):
            pass


# ==============================================================================
# 系统设置组件
# ==============================================================================
class SettingsPageWidget(QWidget):
    sig_default_path_changed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.worker = None
        self._cache_info_running = False
        self._cache_info_refresh_pending = False
        self._init_ui()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        self.settings_tabs = QTabWidget()

        # ---------------- 子页 1: 常规与缓存 ----------------
        general_page = QWidget()
        g_layout = QVBoxLayout(general_page)
        g_layout.setContentsMargins(16, 16, 16, 16)
        g_layout.setSpacing(16)

        group_pref = QGroupBox("⚙️ 通用体验偏好")
        gp_layout = QVBoxLayout(group_pref)
        gp_layout.setSpacing(14)

        gp_layout.addWidget(QLabel("📁 1. 默认相册根路径 (画廊相册启动时优先加载):"))
        h1 = QHBoxLayout()
        self.edit_default_album = QLineEdit()
        self.edit_default_album.setPlaceholderText("留空则不自动加载...")
        h1.addWidget(self.edit_default_album)

        btn_browse = QPushButton("浏览...")
        btn_browse.clicked.connect(self._browse_default_path)
        h1.addWidget(btn_browse)

        btn_clear = QPushButton("清除")
        btn_clear.clicked.connect(self._clear_default_path)
        h1.addWidget(btn_clear)
        gp_layout.addLayout(h1)

        hint1 = QLabel("💡 提示：设置后，画廊相册启动将默认打开该目录。")
        hint1.setStyleSheet("color: #71717a; font-size: 11px;")
        gp_layout.addWidget(hint1)

        self.cb_show_face_rect = QCheckBox("🎯 显示人脸雷达检测框 (蓝色虚线框)")
        self.cb_show_face_rect.setStyleSheet("color: #e4e4e7; font-weight: 500;")
        _st = QSettings("AnicropGeeks", "AnicropStudio")
        self.cb_show_face_rect.setChecked(_st.value("show_face_radar_rect", True, type=bool))
        self.cb_show_face_rect.toggled.connect(self._on_toggle_show_face_rect)
        gp_layout.addWidget(self.cb_show_face_rect)

        hint_face = QLabel("💡 提示：关闭后仅隐藏蓝色虚线人脸框，R 键双眼极速特写与绿框合焦检测依旧完全生效。")
        hint_face.setStyleSheet("color: #71717a; font-size: 11px;")
        gp_layout.addWidget(hint_face)

        gp_layout.addWidget(QLabel("🖱️ 2. 鼠标滚轮滚动平滑度 (单次滚动位移距离):"))
        h_scroll = QHBoxLayout()
        self.slider_scroll_step = QSlider(Qt.Horizontal)
        self.slider_scroll_step.setRange(20, 180)
        self.slider_scroll_step.setValue(60)
        self.slider_scroll_step.setFixedWidth(200)
        h_scroll.addWidget(self.slider_scroll_step)

        self.lbl_scroll_step_val = QLabel("60 px (顺滑)")
        self.lbl_scroll_step_val.setStyleSheet("color: #38bdf8; font-weight: bold; font-size: 12px;")
        h_scroll.addWidget(self.lbl_scroll_step_val)
        h_scroll.addStretch()
        gp_layout.addLayout(h_scroll)

        hint_scroll = QLabel("💡 提示：数值越小滚动越细腻如丝，数值越大翻页越快；即时生效无需重启。")
        hint_scroll.setStyleSheet("color: #71717a; font-size: 11px;")
        gp_layout.addWidget(hint_scroll)

        gp_layout.addWidget(QLabel("🗺️ 地图滚轮灵敏度 (控制地图缩放与平移幅度):"))
        h_map_wheel = QHBoxLayout()
        self.slider_map_wheel = QSlider(Qt.Horizontal)
        self.slider_map_wheel.setRange(10, 150)
        self.slider_map_wheel.setValue(40)
        self.slider_map_wheel.setFixedWidth(200)
        h_map_wheel.addWidget(self.slider_map_wheel)

        self.lbl_map_wheel_val = QLabel("40% (高德原味)")
        self.lbl_map_wheel_val.setStyleSheet("color: #38bdf8; font-weight: bold; font-size: 12px;")
        h_map_wheel.addWidget(self.lbl_map_wheel_val)
        h_map_wheel.addStretch()
        gp_layout.addLayout(h_map_wheel)

        hint_map_wheel = QLabel("💡 提示：默认 40% 接近高德原生阻尼手感；数值越小越细腻，即时生效无需重启。")
        hint_map_wheel.setStyleSheet("color: #71717a; font-size: 11px;")
        gp_layout.addWidget(hint_map_wheel)

        from raw_fusion import (
            is_raw_decode_enabled, set_raw_decode_enabled,
            get_raw_decode_scope, set_raw_decode_scope,
            has_shown_raw_warning, set_shown_raw_warning, RAW_COLOR_WARNING_MSG
        )
        gp_layout.addWidget(QLabel("🎞️ 3. RAW 格式反马赛克硬件解析引擎 (解决老微单 1080P 草图):"))
        
        raw_box = QFrame()
        raw_box.setStyleSheet("background-color: #18181e; border: 1px solid #27272f; border-radius: 6px; padding: 10px;")
        raw_box_layout = QVBoxLayout(raw_box)
        raw_box_layout.setSpacing(8)

        self.cb_raw_decode_enable = QCheckBox("开启 RAW 硬件反马赛克解析 (提供传感器物理满血锐度)")
        self.cb_raw_decode_enable.setChecked(is_raw_decode_enabled())
        self.cb_raw_decode_enable.setStyleSheet("color: #38bdf8; font-weight: bold;")
        raw_box_layout.addWidget(self.cb_raw_decode_enable)

        h_scope = QHBoxLayout()
        h_scope.addWidget(QLabel("解析范围:"))
        self.combo_raw_scope = QComboBox()
        self.combo_raw_scope.addItem("👁️ 仅人脸 / 双眼特写区域 (按 R 键或放大时解析，兼顾秒开与验焦)", "face")
        self.combo_raw_scope.addItem("🔬 整张照片全量解析 (切图全量反马赛克，输出满血 2400W 像素)", "full")
        self.combo_raw_scope.setEnabled(self.cb_raw_decode_enable.isChecked())
        idx_sc = self.combo_raw_scope.findData(get_raw_decode_scope())
        if idx_sc >= 0: self.combo_raw_scope.setCurrentIndex(idx_sc)
        h_scope.addWidget(self.combo_raw_scope, stretch=1)
        raw_box_layout.addLayout(h_scope)

        def _on_toggle_raw_enable(checked: bool):
            # 开启时强制弹出警告确认，点“否”直接退回，绝不被注册表已读状态吞掉
            if checked:
                ret = QMessageBox.warning(
                    self, "RAW 解析与色彩原理说明", RAW_COLOR_WARNING_MSG,
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No
                )
                if ret != QMessageBox.Yes:
                    self.cb_raw_decode_enable.blockSignals(True)
                    self.cb_raw_decode_enable.setChecked(False)
                    self.cb_raw_decode_enable.blockSignals(False)
                    return

            set_raw_decode_enabled(checked)
            self.combo_raw_scope.setEnabled(checked)

        self.cb_raw_decode_enable.toggled.connect(_on_toggle_raw_enable)
        self.combo_raw_scope.currentIndexChanged.connect(lambda: set_raw_decode_scope(self.combo_raw_scope.currentData()))
        gp_layout.addWidget(raw_box)

        hint_raw = QLabel("💡 提示：关闭时为 0ms 纯机内直出图；开启时提供传感器物理级满血锐度（仅可在设置中配置，大图模式不可更改）。")
        hint_raw.setStyleSheet("color: #71717a; font-size: 11px;")
        gp_layout.addWidget(hint_raw)

        # 导出时为 A6500 等老机型附带 .xmp 伴侣文件
        self.cb_xmp_sidecar = QCheckBox("导出时附带同名 .xmp 伴侣文件 (本地不创建，仅导出时送达交付目录)")
        _st_sc = QSettings("AnicropGeeks", "AnicropStudio")
        self.cb_xmp_sidecar.setChecked(_st_sc.value("enable_xmp_sidecar", True, type=bool))
        self.cb_xmp_sidecar.setStyleSheet("color: #e4e4e7; font-weight: 500; margin-top: 6px;")
        self.cb_xmp_sidecar.toggled.connect(lambda val: QSettings("AnicropGeeks", "AnicropStudio").setValue("enable_xmp_sidecar", val))
        gp_layout.addWidget(self.cb_xmp_sidecar)

        hint_xmp = QLabel("💡 提示：本地打星 100% 纯净零污染；仅在暗房一键导出时，在交付目录 (cr3 / iPad共享) 中自动伴随生成 1KB .xmp 文件供 Lightroom / 移动端识别。")
        hint_xmp.setStyleSheet("color: #71717a; font-size: 11px;")
        gp_layout.addWidget(hint_xmp)

        gp_layout.addWidget(QLabel("📦 4. 连拍聚类识别算法强度 (针对半自动快速单点与微调姿态):"))
        self.combo_burst_sensitivity = QComboBox()
        self.combo_burst_sensitivity.addItem("🏭 原厂模式 (纯硬件 · 只认相机/手机硬件连拍标识，单拍绝不合并)", "hardware")
        self.combo_burst_sensitivity.addItem("⚡ 正常模式 (推荐 · 硬件连拍优先隔离封组 + 残余散片 20s 智能归组)", "normal")
        self.combo_burst_sensitivity.addItem("🔒 严格模式 (硬件连拍优先隔离封组 + 残余散片 4s 严苛匹配)", "strict")
        self.combo_burst_sensitivity.addItem("🌊 宽松模式 (不拆快门波次 · 同机位 20s 内连续拍摄全部聚拢)", "loose")
        _st_burst = QSettings("AnicropGeeks", "AnicropStudio")
        saved_burst_sens = _st_burst.value("burst_sensitivity", "normal")
        idx_burst = self.combo_burst_sensitivity.findData(saved_burst_sens)
        if idx_burst >= 0:
            self.combo_burst_sensitivity.setCurrentIndex(idx_burst)
        self.combo_burst_sensitivity.currentIndexChanged.connect(
            lambda: QSettings("AnicropGeeks", "AnicropStudio").setValue(
                "burst_sensitivity", self.combo_burst_sensitivity.currentData()
            )
        )
        gp_layout.addWidget(self.combo_burst_sensitivity)

        hint_burst_sens = QLabel("💡 提示：【原厂】只信机身硬件连拍标签；【正常/严格】硬件段强锁隔离、其余散片独立判断；【宽松】同场景 20 秒内一锅端。")
        hint_burst_sens.setStyleSheet("color: #71717a; font-size: 11px;")
        gp_layout.addWidget(hint_burst_sens)

        gp_layout.addWidget(QLabel("🧪 4. 暗房选片模式选择 (决定初始状态与选片心流):"))
        self.combo_cull_mode = QComboBox()
        self.combo_cull_mode.addItem("批量亮片选暗片（默认全保留，手动剔除废片）", "reject")
        self.combo_cull_mode.addItem("批量暗片选亮片（默认全压暗，手动精选好片）", "pick")
        self.combo_cull_mode.currentIndexChanged.connect(self._on_cull_mode_changed)
        gp_layout.addWidget(self.combo_cull_mode)

        self.lbl_restart_hint = QLabel("💡 更改暗房模式后，重启软件即可彻底生效。")
        self.lbl_restart_hint.setStyleSheet("color: #71717a; font-size: 11px;")
        gp_layout.addWidget(self.lbl_restart_hint)

        gp_layout.addWidget(QLabel("🗄️ 5. 缩略图缓存 (.cache):"))
        self.lbl_cache_path = QLabel()
        self.lbl_cache_path.setStyleSheet("color: #38bdf8; font-size: 11px; font-family: Consolas, monospace;")
        self.lbl_cache_path.setTextInteractionFlags(Qt.TextSelectableByMouse)
        gp_layout.addWidget(self.lbl_cache_path)

        self.lbl_cache_size = QLabel()
        self.lbl_cache_size.setStyleSheet("color: #f4f4f5; font-size: 12px; font-weight: bold;")
        gp_layout.addWidget(self.lbl_cache_size)

        h3 = QHBoxLayout()
        h3.setSpacing(6)
        self.btn_clear_thumbs = QPushButton("🖼️ 仅清缩略图")
        self.btn_clear_thumbs.clicked.connect(lambda: self._clear_cache("thumbs"))
        h3.addWidget(self.btn_clear_thumbs)

        self.btn_clear_avatars = QPushButton("🧑‍🤝‍🧑 仅清头像人脸")
        self.btn_clear_avatars.clicked.connect(lambda: self._clear_cache("avatars"))
        h3.addWidget(self.btn_clear_avatars)

        self.btn_clear_meta = QPushButton("📍 仅清 GPS/星级/分类")
        self.btn_clear_meta.clicked.connect(lambda: self._clear_cache("meta"))
        h3.addWidget(self.btn_clear_meta)

        self.btn_clear_cache = QPushButton("🧨 全部清空")
        self.btn_clear_cache.setObjectName("DangerBtn")
        self.btn_clear_cache.clicked.connect(lambda: self._clear_cache("all"))
        h3.addWidget(self.btn_clear_cache)

        btn_refresh_cache = QPushButton("🔄 刷新")
        btn_refresh_cache.clicked.connect(self._refresh_cache_info)
        h3.addWidget(btn_refresh_cache)
        h3.addStretch()
        gp_layout.addLayout(h3)

        hint3 = QLabel("💡 提示：缩略图、头像聚类、GPS/星级等元数据已彻底分仓存储；换新版本时可直接迁移 avatars 与 meta 目录。")
        hint3.setStyleSheet("color: #71717a; font-size: 11px;")
        gp_layout.addWidget(hint3)

# ---------------- 导出规则与命名自定义 (修复 QSS 污染 + 支持默认路径) ----------------
        gp_layout.addWidget(QLabel("📦 6. 暗房导出规则、命名定制与默认路径:"))
        
        export_box = QFrame()
        export_box.setObjectName("ExportBox")
        export_box.setStyleSheet("""
            QFrame#ExportBox {
                background-color: #18181e;
                border: 1px solid #27272f;
                border-radius: 8px;
                padding: 14px;
            }
            QFrame#ExportBox QLabel {
                border: none;
                background: transparent;
                color: #e4e4e7;
                font-size: 12px;
                padding: 0px;
            }
            QFrame#ExportBox QCheckBox {
                border: none;
                background: transparent;
                color: #f4f4f5;
                font-size: 12px;
                font-weight: 500;
                min-height: 26px;
                padding: 0px;
            }
            QFrame#ExportBox QLineEdit {
                background-color: #141418;
                border: 1px solid #3f3f46;
                border-radius: 4px;
                padding: 5px 8px;
                color: #ffffff;
                font-size: 12px;
                min-height: 22px;
            }
            QFrame#ExportBox QLineEdit:focus {
                border: 1px solid #38bdf8;
                background-color: #1a1a22;
            }
            QFrame#ExportBox QPushButton {
                background-color: #27272a;
                border: 1px solid #3f3f46;
                border-radius: 4px;
                padding: 5px 12px;
                font-size: 12px;
                font-weight: bold;
                color: #e4e4e7;
                min-height: 22px;
            }
            QFrame#ExportBox QPushButton:hover {
                background-color: #3f3f46;
                color: #38bdf8;
            }
        """)
        eb_layout = QVBoxLayout(export_box)
        eb_layout.setSpacing(12)

        # 1. 文件夹开关与命名
        h_exp1 = QHBoxLayout()
        self.cb_exp_all = QCheckBox("导出完整暗房全量照片 (粗选全量)")
        h_exp1.addWidget(self.cb_exp_all)
        h_exp1.addStretch()
        h_exp1.addWidget(QLabel("文件夹名:"))
        self.edit_name_all = QLineEdit("jpg")
        self.edit_name_all.setFixedWidth(110)
        h_exp1.addWidget(self.edit_name_all)
        eb_layout.addLayout(h_exp1)

        h_exp2 = QHBoxLayout()
        self.cb_exp_sel = QCheckBox("导出精选出片照片 (未隐藏/已点亮)")
        h_exp2.addWidget(self.cb_exp_sel)
        h_exp2.addStretch()
        h_exp2.addWidget(QLabel("文件夹名:"))
        self.edit_name_sel = QLineEdit("jpg2")
        self.edit_name_sel.setFixedWidth(110)
        h_exp2.addWidget(self.edit_name_sel)
        eb_layout.addLayout(h_exp2)

        h_exp3 = QHBoxLayout()
        self.cb_exp_raw = QCheckBox("导出匹配 RAW 生肉 (CR3/ARW)")
        h_exp3.addWidget(self.cb_exp_raw)
        h_exp3.addStretch()
        h_exp3.addWidget(QLabel("文件夹名:"))
        self.edit_name_raw = QLineEdit("cr3")
        self.edit_name_raw.setFixedWidth(110)
        h_exp3.addWidget(self.edit_name_raw)
        eb_layout.addLayout(h_exp3)

        # 导出相对路径通配符模板 (带问号气泡示例)
        h_tpl = QHBoxLayout()
        h_tpl.setSpacing(6)
        h_tpl.addWidget(QLabel("📁 导出相对路径模板 (支持通配符):"))

        lbl_help_tpl = QLabel("?")
        lbl_help_tpl.setFixedSize(15, 15)
        lbl_help_tpl.setAlignment(Qt.AlignCenter)
        lbl_help_tpl.setCursor(Qt.PointingHandCursor)
        lbl_help_tpl.setStyleSheet("""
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

        def _on_tpl_help_press(event):
            if event.button() == Qt.LeftButton:
                event.accept()
                return
            QLabel.mousePressEvent(lbl_help_tpl, event)

        def _on_tpl_help_release(event):
            if event.button() == Qt.LeftButton:
                from PySide6.QtCore import QPoint, QRect
                from PySide6.QtWidgets import QToolTip
                event.accept()
                def _pop_tip():
                    pt = lbl_help_tpl.mapToGlobal(QPoint(lbl_help_tpl.width() // 2, lbl_help_tpl.height() + 4))
                    QToolTip.showText(pt, lbl_help_tpl.toolTip(), lbl_help_tpl, QRect(), 15000)
                QTimer.singleShot(0, _pop_tip)
                return
            QLabel.mouseReleaseEvent(lbl_help_tpl, event)

        lbl_help_tpl.mousePressEvent = _on_tpl_help_press
        lbl_help_tpl.mouseReleaseEvent = _on_tpl_help_release
        lbl_help_tpl.setToolTip(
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
        h_tpl.addWidget(lbl_help_tpl)

        self.edit_path_template = QLineEdit("{coser_name}")
        self.edit_path_template.setPlaceholderText("默认为 {coser_name}，支持 {date}/{coser_name} 等")
        h_tpl.addWidget(self.edit_path_template, stretch=1)
        eb_layout.addLayout(h_tpl)

        lbl_tpl_hint = QLabel("💡 可用通配符：{coser_name} 或 {name} (角色名)、{date} (年月日)、{year}、{month}、{day}；支持使用 / 自动创建多层子目录。")
        lbl_tpl_hint.setStyleSheet("color: #71717a; font-size: 11px;")
        eb_layout.addWidget(lbl_tpl_hint)

        # 分割线
        sep_exp = QFrame()
        sep_exp.setFrameShape(QFrame.HLine)
        sep_exp.setStyleSheet("border-top: 1px solid #27272f; max-height: 1px;")
        eb_layout.addWidget(sep_exp)

        # 2. 默认工作根目录路径 (本地)
        eb_layout.addWidget(QLabel("📁 默认本地工作根目录 (包含全量 RAW 素材，导出时默认选中):"))
        h_def_work = QHBoxLayout()
        self.edit_def_work_dir = QLineEdit()
        self.edit_def_work_dir.setPlaceholderText("留空则每次手动选择...")
        h_def_work.addWidget(self.edit_def_work_dir)
        btn_b_def_work = QPushButton("浏览...")
        h_def_work.addWidget(btn_b_def_work)
        eb_layout.addLayout(h_def_work)

        # 3. 默认移动端修图根目录 (iPad)
        eb_layout.addWidget(QLabel("📱 默认移动端/异地修图根目录 (本机共享给 iPad 的目录，导出时默认选中):"))
        h_def_remote = QHBoxLayout()
        self.edit_def_remote_dir = QLineEdit()
        self.edit_def_remote_dir.setPlaceholderText("留空则不默认填入，如 D:\\iPad_Share...")
        h_def_remote.addWidget(self.edit_def_remote_dir)
        btn_b_def_remote = QPushButton("浏览...")
        h_def_remote.addWidget(btn_b_def_remote)
        eb_layout.addLayout(h_def_remote)

        # 分割线
        sep_jpg = QFrame()
        sep_jpg.setFrameShape(QFrame.HLine)
        sep_jpg.setStyleSheet("border-top: 1px solid #27272f; max-height: 1px;")
        eb_layout.addWidget(sep_jpg)

        # 4. 导出图片体积超限提醒（默认关闭；打开后仅提醒，不自动压缩）
        self.cb_export_size_warn = QCheckBox("🔔 导出时检测图片体积上限（仅提醒，不自动压缩）")
        eb_layout.addWidget(self.cb_export_size_warn)

        h_exp_max = QHBoxLayout()
        h_exp_max.addWidget(QLabel("最大图片大小提醒阈值:"))
        self.spin_export_max_mb = QDoubleSpinBox()
        self.spin_export_max_mb.setRange(0.2, 500.0)
        self.spin_export_max_mb.setSingleStep(1.0)
        self.spin_export_max_mb.setDecimals(1)
        self.spin_export_max_mb.setValue(30.0)
        self.spin_export_max_mb.setSuffix(" MB")
        self.spin_export_max_mb.setFixedWidth(100)
        self.spin_export_max_mb.setStyleSheet("""
            QDoubleSpinBox {
                background-color: #141418;
                border: 1px solid #3f3f46;
                border-radius: 4px;
                padding: 4px 8px;
                color: #38bdf8;
                font-size: 12px;
                font-weight: bold;
                min-height: 22px;
            }
            QDoubleSpinBox:focus { border: 1px solid #38bdf8; }
            QDoubleSpinBox:disabled { color: #52525b; border-color: #27272f; }
        """)
        h_exp_max.addWidget(self.spin_export_max_mb)
        h_exp_max.addStretch()
        eb_layout.addLayout(h_exp_max)

        hint_exp = QLabel("💡 提示：默认关闭；开启后导出完成时仅提醒超出上限的图片（不会自动压缩或改动原图）。需要压缩或转格式请前往「🔄 照片转换」页。")
        hint_exp.setStyleSheet("color: #71717a; font-size: 11px;")
        eb_layout.addWidget(hint_exp)

        gp_layout.addWidget(export_box)

        # 持久化读取与绑定
        _st_exp = QSettings("AnicropGeeks", "AnicropStudio")
        self.cb_exp_all.setChecked(_st_exp.value("export_enable_all_jpg", True, type=bool))
        self.edit_name_all.setText(str(_st_exp.value("export_name_all_jpg", "jpg")))
        self.cb_exp_sel.setChecked(_st_exp.value("export_enable_selected_jpg", True, type=bool))
        self.edit_name_sel.setText(str(_st_exp.value("export_name_selected_jpg", "jpg2")))
        self.cb_exp_raw.setChecked(_st_exp.value("export_enable_raw", True, type=bool))
        self.edit_name_raw.setText(str(_st_exp.value("export_name_raw", "cr3")))
        self.edit_def_work_dir.setText(str(_st_exp.value("last_work_root_dir", "")))
        self.edit_def_remote_dir.setText(str(_st_exp.value("export_remote_path", "")))

        saved_warn_on = _st_exp.value("export_size_warn_enabled", False, type=bool)
        try:
            saved_max_mb = max(0.2, min(500.0, float(_st_exp.value("export_jpg_max_mb", 30.0))))
        except (TypeError, ValueError):
            saved_max_mb = 30.0

        self.cb_export_size_warn.setChecked(saved_warn_on)
        self.spin_export_max_mb.setValue(saved_max_mb)
        self.spin_export_max_mb.setEnabled(saved_warn_on)

        def _on_toggle_size_warn(v: bool):
            QSettings("AnicropGeeks", "AnicropStudio").setValue("export_size_warn_enabled", bool(v))
            self.spin_export_max_mb.setEnabled(bool(v))

        self.cb_export_size_warn.toggled.connect(_on_toggle_size_warn)
        self.spin_export_max_mb.valueChanged.connect(
            lambda v: QSettings("AnicropGeeks", "AnicropStudio").setValue("export_jpg_max_mb", float(v))
        )

        self.cb_exp_all.toggled.connect(lambda v: QSettings("AnicropGeeks", "AnicropStudio").setValue("export_enable_all_jpg", v))
        self.edit_name_all.textChanged.connect(lambda v: QSettings("AnicropGeeks", "AnicropStudio").setValue("export_name_all_jpg", v.strip() or "jpg"))
        self.cb_exp_sel.toggled.connect(lambda v: QSettings("AnicropGeeks", "AnicropStudio").setValue("export_enable_selected_jpg", v))
        self.edit_name_sel.textChanged.connect(lambda v: QSettings("AnicropGeeks", "AnicropStudio").setValue("export_name_selected_jpg", v.strip() or "jpg2"))
        self.cb_exp_raw.toggled.connect(lambda v: QSettings("AnicropGeeks", "AnicropStudio").setValue("export_enable_raw", v))
        self.edit_name_raw.textChanged.connect(lambda v: QSettings("AnicropGeeks", "AnicropStudio").setValue("export_name_raw", v.strip() or "cr3"))

        saved_tpl = str(_st_exp.value("export_path_template", "{coser_name}")) or "{coser_name}"
        self.edit_path_template.setText(saved_tpl)
        self.edit_path_template.textChanged.connect(lambda v: QSettings("AnicropGeeks", "AnicropStudio").setValue("export_path_template", v.strip() or "{coser_name}"))

        self.edit_def_work_dir.textChanged.connect(lambda v: QSettings("AnicropGeeks", "AnicropStudio").setValue("last_work_root_dir", v.strip()))
        self.edit_def_remote_dir.textChanged.connect(lambda v: QSettings("AnicropGeeks", "AnicropStudio").setValue("export_remote_path", v.strip()))

        def _on_browse_def_work():
            d = QFileDialog.getExistingDirectory(self, "选择默认本地工作根目录", self.edit_def_work_dir.text() or "")
            if d:
                self.edit_def_work_dir.setText(d)
        btn_b_def_work.clicked.connect(_on_browse_def_work)

        def _on_browse_def_remote():
            d = QFileDialog.getExistingDirectory(self, "选择默认移动端修图根目录", self.edit_def_remote_dir.text() or "")
            if d:
                self.edit_def_remote_dir.setText(d)
        btn_b_def_remote.clicked.connect(_on_browse_def_remote)

        from map_view import _decrypt_secret, _encrypt_secret
        gp_layout.addWidget(QLabel("🗺️ 7. 高德地图 Web JS API 密钥 (DPAPI 本机加密存储):"))
        h_amap = QHBoxLayout()
        self.edit_amap_key = QLineEdit(_decrypt_secret(str(QSettings("AnicropGeeks", "AnicropStudio").value("amap_js_key", ""))))
        self.edit_amap_key.setEchoMode(QLineEdit.Password)
        self.edit_amap_key.setPlaceholderText("高德 Web端(JS API) Key...")
        self.edit_amap_key.textChanged.connect(lambda v: QSettings("AnicropGeeks", "AnicropStudio").setValue("amap_js_key", _encrypt_secret(v.strip())))
        h_amap.addWidget(self.edit_amap_key)

        self.edit_amap_sec = QLineEdit(_decrypt_secret(str(QSettings("AnicropGeeks", "AnicropStudio").value("amap_js_sec", ""))))
        self.edit_amap_sec.setEchoMode(QLineEdit.Password)
        self.edit_amap_sec.setPlaceholderText("安全密钥 (securityJsCode)...")
        self.edit_amap_sec.textChanged.connect(lambda v: QSettings("AnicropGeeks", "AnicropStudio").setValue("amap_js_sec", _encrypt_secret(v.strip())))
        h_amap.addWidget(self.edit_amap_sec)
        gp_layout.addLayout(h_amap)

        self.cb_gps_perf_mode = QCheckBox("⚡ GPS 写入性能模式 (同目录存在 JPG 时，按文件名将 JPG 的 GPS 直接写入 RAW)")
        self.cb_gps_perf_mode.setStyleSheet("color: #4ade80; font-weight: 500;")
        self.cb_gps_perf_mode.setChecked(QSettings("AnicropGeeks", "AnicropStudio").value("gps_sync_perf_mode", False, type=bool))
        self.cb_gps_perf_mode.toggled.connect(
            lambda val: QSettings("AnicropGeeks", "AnicropStudio").setValue("gps_sync_perf_mode", val)
        )
        gp_layout.addWidget(self.cb_gps_perf_mode)
        hint_gps_perf = QLabel("💡 提示：开启后可跳过大体积 RAW 的时间戳与轨迹插值计算，直接复用同名 JPG 的坐标；单 RAW 仍自动回退轨迹匹配。")
        hint_gps_perf.setStyleSheet("color: #71717a; font-size: 11px;")
        gp_layout.addWidget(hint_gps_perf)

        from win_integration import (
            is_system_integrated, register_system_integration,
            unregister_system_integration, open_windows_default_apps_settings
        )

        gp_layout.addWidget(QLabel("🪟 9. Windows 系统集成与默认应用管理:"))
        win_box = QFrame()
        win_box.setStyleSheet("background-color: #18181e; border: 1px solid #27272f; border-radius: 6px; padding: 10px;")
        wb_l = QVBoxLayout(win_box)
        wb_l.setSpacing(8)

        self.lbl_win_status = QLabel()
        self._refresh_win_integration_status()
        wb_l.addWidget(self.lbl_win_status)

        h_wb = QHBoxLayout()
        h_wb.setSpacing(8)

        btn_reg = QPushButton("🔗 一键注册右键菜单 & 开始菜单搜索")
        btn_reg.setStyleSheet("QPushButton { background-color: #0284c7; color: white; font-weight: bold; padding: 6px 14px; } QPushButton:hover { background-color: #0369a1; }")
        btn_reg.clicked.connect(self._on_register_system)
        h_wb.addWidget(btn_reg)

        btn_default = QPushButton("⚙️ 打开系统「默认应用」设置")
        btn_default.setStyleSheet("QPushButton { background-color: #27272a; border: 1px solid #3f3f46; font-weight: bold; padding: 6px 14px; } QPushButton:hover { border-color: #38bdf8; color: #38bdf8; }")
        btn_default.setToolTip("注册后点击此处打开 Windows 设置，可直接将 Anicrop Studio 设为默认照片/RAW查看器")
        btn_default.clicked.connect(open_windows_default_apps_settings)
        h_wb.addWidget(btn_default)

        btn_unreg = QPushButton("🗑️ 清理系统集成")
        btn_unreg.setObjectName("DangerBtn")
        btn_unreg.clicked.connect(self._on_unregister_system)
        h_wb.addWidget(btn_unreg)

        h_wb.addStretch()
        wb_l.addLayout(h_wb)

        hint_win = QLabel(
            "💡 纯用户级绿色注册 (免 UAC 弹窗)：\n"
            "• 注册后按 Win+S 搜 Anicrop 秒出，任何文件夹右键可见「📸 在 Anicrop Studio 中打开」；\n"
            "• 点击「打开系统默认应用设置」，可将 JPG/PNG/CR3/ARW/NEF 一键指派给本软件；\n"
            "• 外部直接双击或右键打开照片时，毫秒级直达大图验焦与对焦框！"
        )
        hint_win.setStyleSheet("color: #71717a; font-size: 11px; line-height: 1.4;")
        wb_l.addWidget(hint_win)
        gp_layout.addWidget(win_box)

        self.cb_item_subclass = QCheckBox("🏷️ 物品分类显示具体子类名 (如 物品(手机) / 默认关闭仅显示 物品)")
        self.cb_item_subclass.setStyleSheet("color: #e4e4e7; font-weight: 500;")
        _st_cls = QSettings("AnicropGeeks", "AnicropStudio")
        self.cb_item_subclass.setChecked(_st_cls.value("classify_show_item_detail", False, type=bool))
        self.cb_item_subclass.toggled.connect(
            lambda val: QSettings("AnicropGeeks", "AnicropStudio").setValue("classify_show_item_detail", val)
        )
        gp_layout.addWidget(self.cb_item_subclass)
        hint_item_sub = QLabel("💡 提示：开启后物品标签带具体名称如 物品(手机)；关闭后保持清爽统一标为 物品。")
        hint_item_sub.setStyleSheet("color: #71717a; font-size: 11px;")
        gp_layout.addWidget(hint_item_sub)

        g_layout.addWidget(group_pref)
        g_layout.addStretch()

        # ---------------- 给常规设置套上优雅的平滑滚动条 ----------------
        from PySide6.QtWidgets import QScrollArea
        scroll_general = QScrollArea()
        scroll_general.setWidgetResizable(True)
        scroll_general.setStyleSheet("QScrollArea { border: none; background: transparent; }")
        scroll_general.setWidget(general_page)
        self.settings_tabs.addTab(scroll_general, "常规偏好")

        # ---------------- 子页 2: RAW 分流调度工具 ----------------
        sorter_page = self._build_sorter_tab()
        self.settings_tabs.addTab(sorter_page, "⚡ RAW 分流归档")

        # ---------------- 子页 3: 照片格式转换与压缩 ----------------
        self.converter_page = PhotoConverterPageWidget(self)
        self.settings_tabs.addTab(self.converter_page, "🔄 照片转换")

        # ---------------- 子页 3: 快捷键自定义 ----------------
        shortcut_page = self._build_shortcut_page()
        self.settings_tabs.addTab(shortcut_page, "快捷键映射")

        # ---------------- 子页 4: 关于与许可 (独立关于子页) ----------------
        about_page = self._build_about_page()
        self.settings_tabs.addTab(about_page, "关于与许可")

        layout.addWidget(self.settings_tabs)

        settings = QSettings("AnicropGeeks", "AnicropStudio")
        saved_path = settings.value("default_album_path", "")
        self.edit_default_album.setText(saved_path)
        saved_step = int(settings.value("mouse_scroll_step", 60))
        self.slider_scroll_step.setValue(saved_step)
        self._update_scroll_step_label(saved_step)
        self.slider_scroll_step.valueChanged.connect(self._on_scroll_step_changed)
        
        

        self.combo_cull_mode.blockSignals(True)
        saved_mode = settings.value("darkroom_cull_mode", "reject")
        idx = 1 if saved_mode == "pick" else 0
        self.combo_cull_mode.setCurrentIndex(idx)
        self.combo_cull_mode.blockSignals(False)

    def _update_map_wheel_label(self, val: int):
        desc = "细腻" if val <= 30 else ("高德原味" if val <= 60 else "极速")
        self.lbl_map_wheel_val.setText(f"{val}% ({desc})")

    def _on_map_wheel_changed(self, val: int):
        self._update_map_wheel_label(val)
        settings = QSettings("AnicropGeeks", "AnicropStudio")
        settings.setValue("map_wheel_sensitivity", val)
        win = self.window()
        if hasattr(win, "page_album") and hasattr(win.page_album, "map_view"):
            win.page_album.map_view.apply_wheel_sensitivity(val)

    def _build_sorter_tab(self) -> QWidget:
        tab = QWidget()
        work_layout = QVBoxLayout(tab)
        work_layout.setContentsMargins(12, 12, 12, 12)
        work_layout.setSpacing(10)

        path_group = QGroupBox("📁 路径配置（大方框支持将文件夹直接扔入）")
        path_layout = QVBoxLayout(path_group)
        self.box_jpg2 = PathDropBox("1. 细筛精选照片目录 (jpg2)", "拖入装有细筛 JPG 的文件夹，或点击浏览...")
        path_layout.addWidget(self.box_jpg2)
        self.box_raw_src = PathDropBox("2. RAW 全量源目录 (机械盘 / SD卡)", "拖入包含全量 CR3/ARW 的原始照片池...")
        path_layout.addWidget(self.box_raw_src)
        self.box_cr3_dst = PathDropBox("3. RAW 目标输出目录 (cr3/arw)", "拖入希望导出存放筛选 RAW 的最终目录...")
        path_layout.addWidget(self.box_cr3_dst)
        work_layout.addWidget(path_group)

        control_group = QGroupBox("⚙️ 调度策略与任务控制")
        control_layout = QVBoxLayout(control_group)
        opts_layout = QHBoxLayout()
        self.cb_strict_cr3 = QCheckBox("严格锁死 RAW 后缀 (.cr3 / .arw)")
        self.cb_strict_cr3.setChecked(True)
        self.cb_strict_cr3.setEnabled(False)
        opts_layout.addWidget(self.cb_strict_cr3)

        self.cb_tolerance = QCheckBox("开启相机前缀容错 (IMG_/_MG_/DSC)")
        self.cb_tolerance.setChecked(True)
        opts_layout.addWidget(self.cb_tolerance)

        self.cb_skip_exist = QCheckBox("目标文件已存在时自动跳过")
        self.cb_skip_exist.setChecked(True)
        opts_layout.addWidget(self.cb_skip_exist)
        opts_layout.addStretch()
        control_layout.addLayout(opts_layout)

        btns_layout = QHBoxLayout()
        self.btn_start = QPushButton("⚡ 开始分流调度")
        self.btn_start.setObjectName("PrimaryBtn")
        self.btn_start.clicked.connect(self._start_task)
        btns_layout.addWidget(self.btn_start)

        self.btn_cancel = QPushButton("🛑 中止任务")
        self.btn_cancel.setObjectName("DangerBtn")
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.clicked.connect(self._cancel_task)
        btns_layout.addWidget(self.btn_cancel)

        btns_layout.addStretch()
        control_layout.addLayout(btns_layout)
        work_layout.addWidget(control_group)

        progress_group = QGroupBox("📊 执行进度")
        progress_layout = QVBoxLayout(progress_group)
        self.progress_bar = QProgressBar()
        self.progress_bar.setValue(0)
        progress_layout.addWidget(self.progress_bar)

        self.lbl_status = QLabel("就绪: 等待拖入路径并启动分流任务")
        self.lbl_status.setStyleSheet("color: #a1a1aa;")
        progress_layout.addWidget(self.lbl_status)
        work_layout.addWidget(progress_group)

        log_group = QGroupBox("🖥️ 终端日志控制台")
        log_layout = QVBoxLayout(log_group)
        self.console = LogConsole()
        log_layout.addWidget(self.console)

        log_actions = QHBoxLayout()
        log_actions.addStretch()
        btn_clear_log = QPushButton("清空控制台")
        btn_clear_log.clicked.connect(self.console.clear)
        log_actions.addWidget(btn_clear_log)
        log_layout.addLayout(log_actions)
        work_layout.addWidget(log_group)

        self.box_jpg2.sig_log_notify.connect(self.console.append_log)
        self.box_raw_src.sig_log_notify.connect(self.console.append_log)
        self.box_cr3_dst.sig_log_notify.connect(self.console.append_log)

        return tab

    def _start_task(self):
        jpg2_path = self.box_jpg2.get_path()
        raw_src_path = self.box_raw_src.get_path()
        cr3_dst_path = self.box_cr3_dst.get_path()

        if not jpg2_path or not raw_src_path or not cr3_dst_path:
            QMessageBox.warning(self, "路径缺失", "请先将对应目录拖入方框中！")
            return

        settings = QSettings("AnicropGeeks", "AnicropStudio")
        settings.setValue("last_raw_source_dir", raw_src_path)

        self.btn_start.setEnabled(False)
        self.btn_cancel.setEnabled(True)
        self.progress_bar.setValue(0)
        self.lbl_status.setText("正在执行分流调度...")

        self.worker = RawSorterWorker(
            jpg2_dir=jpg2_path,
            raw_source_dir=raw_src_path,
            cr3_dest_dir=cr3_dst_path,
            tolerance_prefix=self.cb_tolerance.isChecked(),
            skip_existing=self.cb_skip_exist.isChecked()
        )
        self.worker.sig_log.connect(self.console.append_log)
        self.worker.sig_progress.connect(self._on_progress)
        self.worker.sig_finished.connect(self._on_finished)
        self.worker.start()

    def _cancel_task(self):
        if self.worker and self.worker.isRunning():
            self.console.append_log("⚠️ 收到用户中止指令...", "WARN")
            self.worker.cancel()
            self.btn_cancel.setEnabled(False)

    def _on_progress(self, current: int, total: int, filename: str):
        percent = int((current / total) * 100) if total > 0 else 0
        self.progress_bar.setValue(percent)
        self.lbl_status.setText(f"搬运中 [{current}/{total}] ({percent}%): {filename}")

    def _on_finished(self, summary: dict):
        self.btn_start.setEnabled(True)
        self.btn_cancel.setEnabled(False)
        if summary.get("canceled", False):
            self.lbl_status.setText("🛑 任务已取消")
            return
        if not summary.get("success", False):
            self.lbl_status.setText("❌ 任务异常终止")
            QMessageBox.critical(self, "任务失败", summary.get("error", "未知错误"))
            return

        self.progress_bar.setValue(100)
        self.lbl_status.setText("✅ 分流任务全部完成！")
        msg = (
            f"分流统计报告：\n\n"
            f"• 细筛 JPG 总量: {summary['total_jpg']} 张\n"
            f"• 成功匹配 RAW: {summary['matched_count']} 张\n"
            f"• 实际写入新文件: {summary['copied_count']} 张\n"
            f"• 缺失 RAW 孤儿图: {summary['orphan_count']} 张\n"
            f"• 总耗时: {summary['elapsed_sec']:.2f} 秒"
        )
        QMessageBox.information(self, "调度完成", msg)

    def _build_shortcut_page(self) -> QWidget:
        from PySide6.QtWidgets import QScrollArea
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")

        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(16)

        group = QGroupBox("⌨️ 检视与对比快捷键（点击按键徽章，按下 A~Z 字母即可改绑）")
        g = QVBoxLayout(group)
        g.setSpacing(10)

        self._shortcut_key_btns = {}
        sc = load_shortcuts()
        for action, (default, desc, alt) in DEFAULT_SHORTCUTS.items():
            row = QHBoxLayout()
            lbl = QLabel(desc)
            lbl.setMinimumWidth(240)
            row.addWidget(lbl)

            key_btn = QPushButton(sc[action])
            key_btn.setFixedWidth(90)
            key_btn.setStyleSheet("QPushButton { font-weight: bold; color: #38bdf8; border: 1px solid #3f3f46; border-radius: 4px; padding: 4px 10px; background-color: #18181e; font-family: Consolas, monospace; } QPushButton:hover { border-color: #38bdf8; }")
            key_btn.clicked.connect(lambda checked=False, a=action, b=key_btn: self._capture_shortcut(a, b))
            self._shortcut_key_btns[action] = key_btn
            row.addWidget(key_btn)

            alt_lbl = QLabel(f"固定备用键: {alt}" if alt else "")
            alt_lbl.setStyleSheet("color: #71717a; font-size: 11px;")
            row.addWidget(alt_lbl)
            row.addStretch()
            g.addLayout(row)
        v.addWidget(group)

        group2 = QGroupBox("🔒 系统保留快捷键（与交互体系深度绑定，不可修改）")
        g2 = QVBoxLayout(group2)
        g2.setSpacing(6)
        for keys, desc in FIXED_SHORTCUTS:
            row = QHBoxLayout()
            k = QLabel(keys)
            k.setMinimumWidth(170)
            k.setStyleSheet("font-weight: bold; color: #a1a1aa; font-family: Consolas, monospace;")
            row.addWidget(k)
            row.addWidget(QLabel(desc))
            row.addStretch()
            g2.addLayout(row)
        v.addWidget(group2)

        h = QHBoxLayout()
        btn_reset = QPushButton("↩️ 恢复默认快捷键")
        btn_reset.clicked.connect(self._reset_shortcuts)
        h.addWidget(btn_reset)
        hint = QLabel("💡 仅允许绑定 A~Z 字母键；修改即时生效，无需重启；冲突按键会被拒绝。")
        hint.setStyleSheet("color: #71717a; font-size: 11px;")
        h.addWidget(hint)
        h.addStretch()
        v.addLayout(h)
        v.addStretch()
        scroll.setWidget(page)
        return scroll

    def _build_about_page(self) -> QWidget:
        from PySide6.QtWidgets import QScrollArea
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")

        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(14)

        group_about = QGroupBox("📜 关于项目与开源协议")
        about_layout = QVBoxLayout(group_about)
        about_layout.setSpacing(12)
        about_layout.setContentsMargins(16, 18, 16, 16)

        try:
            from main import APP_VERSION
        except Exception:
            APP_VERSION = "Beta 8.0.0"
        lbl_app_info = QLabel(f"Anicrop Studio ({APP_VERSION})")
        lbl_app_info.setStyleSheet("font-size: 15px; font-weight: bold; color: #38bdf8;")
        about_layout.addWidget(lbl_app_info)


        lbl_desc = QLabel(
            "Anicrop Studio 是一款专为二次元漫展返图流与高频选片打造的高性能本地工作台。\n"
            "本项目基于 Apache License 2.0 协议完全免费开源，不包含任何商业收费模块，且不收集、不上报用户照片及隐私数据。"
        )
        lbl_desc.setWordWrap(True)
        lbl_desc.setStyleSheet("color: #d4d4d8; font-size: 12px; line-height: 1.5;")
        about_layout.addWidget(lbl_desc)

        # 防倒卖与版权警示框
        notice_frame = QFrame()
        notice_frame.setStyleSheet("""
            QFrame {
                background-color: #1c1917;
                border: 1px solid #78350f;
                border-radius: 6px;
                padding: 12px;
            }
            QLabel {
                color: #fbbf24;
                font-size: 12px;
                line-height: 1.5;
            }
        """)
        notice_layout = QVBoxLayout(notice_frame)
        notice_layout.setContentsMargins(8, 6, 8, 6)
        lbl_notice = QLabel(
            "⚠️ 正版与防侵权声明：\n"
            "本软件源代码与便携发布包仅在官方 GitHub 仓库和作者粉丝群公开分发，以及作者内部测试包私发。\n"
            "根据 Apache License 2.0 条款，任何二次分发、衍生开发均须保留原始版权声明及许可证文本。\n"
            "若您通过电商平台或其他有偿渠道购买了本软件，说明该渠道存在违规侵权销售行为，建议向平台举报并申请全额退款。"
        )
        lbl_notice.setWordWrap(True)
        notice_layout.addWidget(lbl_notice)
        about_layout.addWidget(notice_frame)

        # 官方直达跳转按钮组
        links_layout = QHBoxLayout()
        links_layout.setSpacing(10)

        btn_repo = QPushButton("🌐 GitHub 官方开源仓库")
        btn_repo.setStyleSheet("""
            QPushButton {
                background-color: #0284c7;
                color: #ffffff;
                font-weight: bold;
                padding: 7px 16px;
                font-size: 12px;
                border-radius: 4px;
            }
            QPushButton:hover { background-color: #0369a1; }
        """)
        btn_repo.clicked.connect(lambda: QDesktopServices.openUrl(QUrl("https://github.com/R4ksh4/AnicropStudio")))
        links_layout.addWidget(btn_repo)

        btn_releases = QPushButton("📦 历史版本下载和更新")
        btn_releases.setStyleSheet("""
            QPushButton {
                background-color: #27272a;
                color: #e4e4e7;
                font-weight: 500;
                padding: 7px 16px;
                font-size: 12px;
                border: 1px solid #3f3f46;
                border-radius: 4px;
            }
            QPushButton:hover { background-color: #3f3f46; color: #38bdf8; }
        """)
        btn_releases.clicked.connect(lambda: QDesktopServices.openUrl(QUrl("https://github.com/R4ksh4/AnicropStudio/tags")))
        links_layout.addWidget(btn_releases)

        btn_author = QPushButton("👤 开发者主页 (R4ksh4)")
        btn_author.setStyleSheet("""
            QPushButton {
                background-color: #27272a;
                color: #e4e4e7;
                font-weight: 500;
                padding: 7px 16px;
                font-size: 12px;
                border: 1px solid #3f3f46;
                border-radius: 4px;
            }
            QPushButton:hover { background-color: #3f3f46; color: #38bdf8; }
        """)
        btn_author.clicked.connect(lambda: QDesktopServices.openUrl(QUrl("https://github.com/R4ksh4")))
        links_layout.addWidget(btn_author)
        lbl_signature = QLabel("Design by R4ksh4")
        lbl_signature.setStyleSheet("font-size: 20px; font-weight: 600;  font-family: Consolas, 'Segoe UI', monospace; margin-top: 4px;")
        about_layout.addWidget(lbl_signature)

        links_layout.addStretch()
        about_layout.addLayout(links_layout)

        v.addWidget(group_about)
        v.addStretch()

        scroll.setWidget(page)
        return scroll

    def _capture_shortcut(self, action: str, btn: QPushButton):
        dlg = _KeyCaptureDialog(self)
        if dlg.exec() != QDialog.Accepted or not dlg.key_name:
            return
        name = dlg.key_name
        sc = load_shortcuts()
        for a, cur in sc.items():
            if a != action and cur == name:
                QMessageBox.warning(self, "快捷键冲突", f"按键 {name} 已绑定到「{DEFAULT_SHORTCUTS[a][1]}」。\n请换一个按键。")
                return
        save_shortcut(action, name)
        btn.setText(name)

    def _reset_shortcuts(self):
        reset_shortcuts()
        sc = load_shortcuts()
        for a, b in self._shortcut_key_btns.items():
            b.setText(sc[a])

    def _browse_default_path(self):
        d = QFileDialog.getExistingDirectory(self, "选择默认相册根目录", self.edit_default_album.text() or "")
        if d:
            self.edit_default_album.setText(d)
            settings = QSettings("AnicropGeeks", "AnicropStudio")
            settings.setValue("default_album_path", d)
            self.sig_default_path_changed.emit(d)

    def _clear_default_path(self):
        self.edit_default_album.clear()
        settings = QSettings("AnicropGeeks", "AnicropStudio")
        settings.setValue("default_album_path", "")
        self.sig_default_path_changed.emit("")

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh_cache_info()

    def _refresh_cache_info(self, rerun_if_busy: bool = False):
        root = get_app_cache_root()
        self.lbl_cache_path.setText(f"📁 {root}")
        if self._cache_info_running:
            if rerun_if_busy:
                self._cache_info_refresh_pending = True
            return

        self._cache_info_running = True
        self._cache_info_refresh_pending = False
        self.lbl_cache_size.setText("当前占用: 正在后台统计...")
        task = _CacheInfoTask(root, parent=self)
        self._cur_cache_task = task
        task.signals.completed.connect(self._on_cache_info_ready)
        QThreadPool.globalInstance().start(task)

    @staticmethod
    def _fmt_bytes(b: int) -> str:
        if b >= 1024 ** 3:
            return f"{b / 1024 ** 3:.2f} GB"
        if b >= 1024 ** 2:
            return f"{b / 1024 ** 2:.1f} MB"
        return f"{b / 1024:.0f} KB"

    def _on_cache_info_ready(self, stats: dict):
        t_b, t_c = stats.get("thumbs", [0, 0])
        a_b, a_c = stats.get("avatars", [0, 0])
        m_b, m_c = stats.get("meta", [0, 0])
        o_b, o_c = stats.get("other", [0, 0])
        tot_b = t_b + a_b + m_b + o_b
        tot_c = t_c + a_c + m_c + o_c
        self.lbl_cache_size.setText(
            f"总计: {self._fmt_bytes(tot_b)} ({tot_c} 文件)  |  "
            f"缩略图: {self._fmt_bytes(t_b)} ({t_c})  ·  "
            f"头像: {self._fmt_bytes(a_b)} ({a_c})  ·  "
            f"元数据: {self._fmt_bytes(m_b)} ({m_c})"
        )
        self._cache_info_running = False

        self._cache_info_running = False
        self._cur_cache_task = None

        if self._cache_info_refresh_pending:
            self._cache_info_refresh_pending = False
            self._refresh_cache_info()

    def _clear_cache(self, bucket: str = "all"):
        from cache_layout import clear_cache_bucket
        root = get_app_cache_root()
        name_map = {
            "thumbs": "所有缩略图缓存 (thumbs)",
            "avatars": "所有人脸聚类与头像缓存 (avatars)",
            "meta": "所有 GPS / 打星 / AI 分类元数据 (meta)",
            "all": "全部缓存目录",
        }
        ret = QMessageBox.question(
            self, "确认清除缓存",
            f"将删除以下内容（不影响任何原始照片）：\n• 范围: {name_map.get(bucket, bucket)}\n• 根目录: {root}\n\n确认清除？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if ret != QMessageBox.Yes:
            return
        deleted, failed = clear_cache_bucket(root, bucket)
        if failed:
            QMessageBox.warning(self, "部分清除", f"已清除 {deleted} 项，{failed} 项被占用无法删除。")
        else:
            QMessageBox.information(self, "清除完成", f"已清理 {name_map.get(bucket, bucket)}（共移除 {deleted} 项）。")
        self._refresh_cache_info(rerun_if_busy=True)

    def _update_scroll_step_label(self, val: int):
        desc = "细腻" if val <= 40 else ("顺滑" if val <= 90 else "高速")
        self.lbl_scroll_step_val.setText(f"{val} px ({desc})")

    def _on_scroll_step_changed(self, val: int):
        self._update_scroll_step_label(val)
        settings = QSettings("AnicropGeeks", "AnicropStudio")
        settings.setValue("mouse_scroll_step", val)
        win = self.window()
        if hasattr(win, "page_album"):
            win.page_album.apply_scroll_step(val)
        if hasattr(win, "page_darkroom"):
            win.page_darkroom.apply_scroll_step(val)

    def _on_cull_mode_changed(self):
        mode_val = self.combo_cull_mode.currentData()
        settings = QSettings("AnicropGeeks", "AnicropStudio")
        settings.setValue("darkroom_cull_mode", mode_val)
        self.lbl_restart_hint.setText(f"⚠️ 设置已保存：【{self.combo_cull_mode.currentText()}】，重启应用后生效！")
        self.lbl_restart_hint.setStyleSheet("color: #facc15; font-weight: bold; font-size: 11px;")

    def _on_toggle_show_face_rect(self, checked: bool):
        settings = QSettings("AnicropGeeks", "AnicropStudio")
        settings.setValue("show_face_radar_rect", checked)
        win = self.window()
        if hasattr(win, "page_album"):
            win.page_album.photo_viewer.update()
        if hasattr(win, "page_darkroom"):
            win.page_darkroom.photo_viewer.update()

    def _refresh_win_integration_status(self):
        from win_integration import is_system_integrated
        is_reg = is_system_integrated()
        if is_reg:
            self.lbl_win_status.setText("● 已成功集成到 Windows 系统 (右键菜单 / 开始菜单 / 默认应用就绪)")
            self.lbl_win_status.setStyleSheet("color: #4ade80; font-weight: bold; font-size: 12px;")
        else:
            self.lbl_win_status.setText("○ 尚未集成到系统 (右键菜单与开始菜单快捷方式未生成)")
            self.lbl_win_status.setStyleSheet("color: #a1a1aa; font-weight: 500; font-size: 12px;")

    def _on_register_system(self):
        from win_integration import register_system_integration
        if register_system_integration():
            self._refresh_win_integration_status()
            QMessageBox.information(
                self, "集成成功",
                "🎉 系统集成已全部完成！\n\n"
                "1. 现在按【Win + S】搜 Anicrop 即可秒开；\n"
                "2. 任何文件夹或空白处右键可见「📸 在 Anicrop Studio 中打开」；\n"
                "3. 照片/RAW 右键「打开方式」已加入 Anicrop Studio。\n\n"
                "若要完全取代系统自带看图软件，点击旁边的「⚙️ 打开系统默认应用设置」设为默认即可！"
            )
        else:
            QMessageBox.warning(self, "注册失败", "注册表写入受阻，请检查防病毒软件拦截日志。")

    def _on_unregister_system(self):
        from win_integration import unregister_system_integration
        if unregister_system_integration():
            self._refresh_win_integration_status()
            QMessageBox.information(self, "清理完成", "已彻底清除所有注册表右键菜单与开始菜单快捷方式，零残留。")
        else:
            QMessageBox.warning(self, "清理失败", "部分注册表键值未能删除。")


# ==============================================================================
# 主程序窗口
# ==============================================================================
class MainWindow(QMainWindow):
    def __init__(self, initial_target: str = ""):
        super().__init__()
        self.initial_target = initial_target
        try:
            from main import APP_VERSION
        except Exception:
            APP_VERSION = "Beta 8.0.0"
        self.setWindowTitle(f"Anicrop Studio - 二次元漫展返图流极客工作台 [{APP_VERSION}]")
        self.resize(1320, 880)
        self.setMinimumSize(1024, 720)
        self.setStyleSheet(DARK_STYLE_SHEET)

        self.is_cinema_mode = False
        self.prev_window_state = Qt.WindowNoState
        self.prev_geometry = None

        # 开机遮罩（由 main.py 决定是否启动）
        self.splash_overlay = None

        self._init_ui()

        self._clipboard_ctrl = TacticalClipboardController(self)
        QApplication.instance().installEventFilter(self._clipboard_ctrl)
        
    def _init_ui(self):
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        self.root_layout = QVBoxLayout(central_widget)
        self.root_layout.setContentsMargins(0, 0, 0, 0)
        self.root_layout.setSpacing(0)

        # 1. 顶部全局导航
        self.top_nav = QWidget()
        self.top_nav.setObjectName("TopNavWidget")
        self.top_nav.setFixedHeight(36)
        top_nav_layout = QHBoxLayout(self.top_nav)
        top_nav_layout.setContentsMargins(10, 0, 10, 0)
        top_nav_layout.setSpacing(2)

        title_lbl = QLabel("ANICROP STUDIO")
        title_lbl.setObjectName("AppTitleLabel")
        top_nav_layout.addWidget(title_lbl)

        self.btn_tab_album = QPushButton("🖼️ 漫展画廊相册")
        self.btn_tab_album.setProperty("class", "NavTab NavTabActive")
        self.btn_tab_album.clicked.connect(lambda: self._switch_tab(0))
        top_nav_layout.addWidget(self.btn_tab_album)

        self.btn_tab_darkroom = QPushButton("🧪 极客暗房工坊")
        self.btn_tab_darkroom.setProperty("class", "NavTab")
        self.btn_tab_darkroom.setToolTip("全格式统一选片暗房")
        self.btn_tab_darkroom.clicked.connect(lambda: self._switch_tab(1))
        top_nav_layout.addWidget(self.btn_tab_darkroom)

        self.btn_tab_inpaint = QPushButton("🪄 AI 魔法消除&&溶图工作台")
        self.btn_tab_inpaint.setProperty("class", "NavTab")
        self.btn_tab_inpaint.setToolTip("AI 网页背景修补 + 原图无损缝合的魔法消除工作台")
        self.btn_tab_inpaint.clicked.connect(lambda: self._switch_tab(2))
        top_nav_layout.addWidget(self.btn_tab_inpaint)

        self.btn_tab_watermark = QPushButton("🏷️ 参数画框水印")
        self.btn_tab_watermark.setProperty("class", "NavTab")
        self.btn_tab_watermark.clicked.connect(lambda: self._switch_tab(3))
        top_nav_layout.addWidget(self.btn_tab_watermark)

        self.btn_tab_airlink = QPushButton("📡 隔空极速快传")
        self.btn_tab_airlink.setProperty("class", "NavTab")
        self.btn_tab_airlink.setToolTip("移动端局域极速快传站 (iOS 优化版)")
        self.btn_tab_airlink.clicked.connect(lambda: self._switch_tab(4))
        top_nav_layout.addWidget(self.btn_tab_airlink)

        self.btn_tab_settings = QPushButton("⚙️ 系统偏好设置")
        self.btn_tab_settings.setProperty("class", "NavTab")
        self.btn_tab_settings.clicked.connect(lambda: self._switch_tab(5))
        top_nav_layout.addWidget(self.btn_tab_settings)

        top_nav_layout.addStretch()
        self.root_layout.addWidget(self.top_nav)

        # 2. 下部主体
        self.body_widget = QWidget()
        self.body_layout = QHBoxLayout(self.body_widget)
        self.body_layout.setContentsMargins(8, 4, 8, 8)
        self.body_layout.setSpacing(8)

        # 2.1 左侧辅助栏
        self.left_rail = QWidget()
        self.left_rail.setObjectName("LeftRailWidget")
        self.left_rail.setFixedWidth(250)
        self.left_layout = QVBoxLayout(self.left_rail)
        self.left_layout.setContentsMargins(12, 12, 12, 12)
        self.left_layout.setSpacing(10)

        self.rail_title = QLabel("📌 空间看板")
        self.rail_title.setStyleSheet("font-weight: bold; color: #38bdf8;")
        self.left_layout.addWidget(self.rail_title)

        # 状态指示球体
        self.indicator = IndicatorSphere(
            size=226,
            header_left="R4ksh4_ChooseAgent.exe",
            header_right="v0.3",
        )
        self.left_layout.addWidget(self.indicator, alignment=Qt.AlignCenter)

        # 专业 EXIF 检查面板
        from PySide6.QtWidgets import QGridLayout
        self.exif_group = QFrame()
        self.exif_group.setObjectName("ExifCard")
        self.exif_group.setStyleSheet("""
            QFrame#ExifCard {
                background-color: #141418;
                border: 1px solid #27272f;
                border-radius: 8px;
                padding: 8px;
            }
            QLabel {
                border: none;
                background: transparent;
            }
        """)
        exif_vlayout = QVBoxLayout(self.exif_group)
        exif_vlayout.setContentsMargins(6, 6, 6, 6)
        exif_vlayout.setSpacing(8)

        lbl_exif_header = QLabel("EXIF 拍摄参数")
        lbl_exif_header.setStyleSheet("color: #38bdf8; font-weight: bold; font-size: 11px;")
        exif_vlayout.addWidget(lbl_exif_header)

        gear_box = QVBoxLayout()
        gear_box.setSpacing(2)
        self.lbl_exif_camera = QLabel("--")
        self.lbl_exif_camera.setStyleSheet("color: #ffffff; font-weight: bold; font-size: 13px;")
        gear_box.addWidget(self.lbl_exif_camera)

        lens_row = QHBoxLayout()
        lens_row.setContentsMargins(0, 0, 0, 0)
        lens_row.setSpacing(6)
        self.lbl_exif_lens = LensBadgeLabel("--", default_color="#ffffff", font_size_px=11, is_light_bg=False)
        lens_row.addWidget(self.lbl_exif_lens, 1)
        self.lbl_exif_lens_badge = QLabel("")
        self.lbl_exif_lens_badge.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.lbl_exif_lens_badge.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.lbl_exif_lens_badge.setVisible(False)
        lens_row.addWidget(self.lbl_exif_lens_badge, 0, Qt.AlignTop)
        gear_box.addLayout(lens_row)
        exif_vlayout.addLayout(gear_box)

        sep = QFrame()
        sep.setFrameShape(QFrame.HLine)
        sep.setStyleSheet("border-top: 1px solid #27272f; max-height: 1px;")
        exif_vlayout.addWidget(sep)

        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(5)

        def add_prop(row_idx, label_text, attr_name):
            lbl = QLabel(label_text)
            lbl.setStyleSheet("color: #a1a1aa; font-size: 11px;")
            val = QLabel("--")
            val.setStyleSheet("color: #ffffff; font-size: 11px; font-weight: 600; font-family: 'Segoe UI', 'Consolas', sans-serif;")
            grid.addWidget(lbl, row_idx, 0)
            grid.addWidget(val, row_idx, 1)
            setattr(self, attr_name, val)

        add_prop(0, "光圈", "val_exif_aperture")
        add_prop(1, "快门", "val_exif_shutter")
        add_prop(2, "感光度", "val_exif_iso")
        add_prop(3, "焦距", "val_exif_focal")
        add_prop(4, "曝光补偿", "val_exif_ev")
        add_prop(5, "原始像素", "val_exif_dim")
        add_prop(6, "文件大小", "val_exif_size")
        add_prop(7, "拍摄时间", "val_exif_date")

        exif_vlayout.addLayout(grid)
        self.left_layout.addWidget(self.exif_group)

        self.lbl_rail_hint = QLabel("")
        self.lbl_rail_hint.setWordWrap(True)
        self.lbl_rail_hint.setStyleSheet("color: #71717a; font-size: 11px;")
        self.left_layout.addWidget(self.lbl_rail_hint)

        self.left_layout.addStretch()
        self.body_layout.addWidget(self.left_rail)

        # 2.2 多页面堆栈容器
        self.stack = QStackedWidget()

        # Page 0: 漫展画廊相册
        self.page_album = AlbumPageWidget()
        self.page_album.sig_selection_changed.connect(self._on_photo_selected)
        self.page_album.sig_toggle_cinema_fullscreen.connect(self._toggle_cinema_fullscreen)
        self.page_album.sig_enter_darkroom.connect(self._on_enter_darkroom_requested)
        self.stack.addWidget(self.page_album)

        # Page 1: 极客暗房
        self.page_darkroom = DarkroomPageWidget()
        self.page_darkroom.sig_selection_changed.connect(self._on_photo_selected)
        self.page_darkroom.sig_toggle_cinema_fullscreen.connect(self._toggle_cinema_fullscreen)
        self.page_darkroom.sig_return_to_gallery.connect(lambda: self._switch_tab(0))
        self.stack.addWidget(self.page_darkroom)

        # Page 2: AI 魔法消除工作台 (挂载底图加载与 EXIF 看板联动)
        self.page_inpaint = InpaintPageWidget()
        self.page_inpaint.sig_photo_loaded.connect(lambda p: self._on_photo_selected(p, 0, 1))
        self.stack.addWidget(self.page_inpaint)

        # Page 3: 参数画框水印工作台 (独立模块)
        self.page_watermark = WatermarkPageWidget()
        self.stack.addWidget(self.page_watermark)

        # Page 4: 移动端局域极速快传站 (Air-Link 挂载点)
        self.page_airlink = AirLinkPageWidget()
        self.stack.addWidget(self.page_airlink)

        # Page 5: 系统偏好设置
        self.page_settings = SettingsPageWidget()
        self.page_settings.sig_default_path_changed.connect(self._on_default_path_updated)
        self.stack.addWidget(self.page_settings)
        self.body_layout.addWidget(self.stack, stretch=1)

        # 全宽工具面板挂载
        self.toolbar_stack = QStackedWidget()
        self.toolbar_stack.addWidget(self.page_album.header_widget)
        self.toolbar_stack.addWidget(self.page_darkroom.header_widget)
        self.root_layout.addWidget(self.toolbar_stack)
        self.root_layout.addWidget(self.body_widget, stretch=1)

        # 监听大图检视模式
        self.page_album.sig_viewer_active.connect(self._on_viewer_active_changed)
        self.page_darkroom.sig_viewer_active.connect(self._on_viewer_active_changed)

        self._switch_tab(0)
        self.page_darkroom.restore_session()

        if self.initial_target and os.path.exists(self.initial_target):
            QTimer.singleShot(80, lambda: self._handle_external_target(self.initial_target))

    def _handle_external_target(self, target_path: str):
        p = Path(target_path)
        if p.is_dir():
            self._switch_tab(0)
            self.page_album.load_folder(str(p), record_history=True)
        elif p.is_file():
            self._switch_tab(0)
            self.page_album.open_photo_direct(str(p))

    def start_boot_splash(self):
        """由 main.py 首次启动时调用"""
        self.splash_overlay = SplashOverlay(self)
        self.splash_overlay.setGeometry(0, 0, self.width(), self.height())
        self.splash_overlay.sig_finished.connect(self._on_splash_done)
        self.splash_overlay.start()
        self.splash_overlay.raise_()
        self.splash_overlay.setFocus()

    def _on_splash_done(self):
        if self.splash_overlay:
            self.splash_overlay.deleteLater()
            self.splash_overlay = None

        from boot_flash import BootFlash
        steps = [
            (0,   self.body_widget),
            (2000,   self.toolbar_stack),   # 0.3s 开始闪
            (6000,  self.top_nav),          # 前一个闪完 0.2s 后开始
            (10000,  self.left_rail),
            (12000,  self.stack),
        ]
        self.boot_flash = BootFlash(self, steps, flash_duration=3000)
        self.boot_flash.start()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if getattr(self, "splash_overlay", None):
            self.splash_overlay.setGeometry(0, 0, self.width(), self.height())

    def _switch_tab(self, index: int):
        self.stack.setCurrentIndex(index)
        if index < 2:
            self.toolbar_stack.setVisible(True)
            self.toolbar_stack.setCurrentIndex(index)
        else:
            self.toolbar_stack.setVisible(False)

        tabs = [
            self.btn_tab_album, self.btn_tab_darkroom, self.btn_tab_inpaint,
            self.btn_tab_watermark, self.btn_tab_airlink, self.btn_tab_settings
        ]
        for i, b in enumerate(tabs):
            b.setProperty("class", "NavTab NavTabActive" if i == index else "NavTab")
            b.style().polish(b)

        # 魔法消除模块同步放行点亮 EXIF 拍摄参数面板
        self.exif_group.setVisible(index in (0, 1, 2))

        title_map = {
            0: "🖼️ 漫展画廊初筛",
            1: "🧪 极客暗房工坊",
            2: "🪄 AI 魔法消除&&溶图工作台",
            3: "🏷️ 参数画框工作台",
            4: "📡 移动端隔空快传",
            5: "⚙️ 系统全局偏好"
        }
        self.rail_title.setText(title_map.get(index, "📌 空间看板"))
        
    def _refresh_lens_cert_badge(self, lens_str: str):
        badge = detect_lens_badge(lens_str)
        if not badge:
            self.lbl_exif_lens_badge.setVisible(False)
            return

        kind = badge.get("kind", "")
        badge_map = {
            "canon_l":    ("L",     "#F01E40"),
            "sony_gm":    ("GM",    "#F97316"),
            "sony_g":     ("G",     "#CBD5E1"),
            "nikon_s":    ("S",     "#FACC15"),
            "nikon_gold": ("金圈",  "#FACC15"),
            "fuji_red":   ("XF",    "#F01E40"),
            "sigma_art":  ("Art",   "#E4E4E7"),
            "leica":      ("Leica", "#F01E40"),
        }
        text, fg_hex = badge_map.get(kind, (badge.get("label", ""), badge_color(badge, False)))
        f = self.lbl_exif_lens_badge.font()
        f.setStyleStrategy(QFont.NoSubpixelAntialias)
        self.lbl_exif_lens_badge.setFont(f)
        self.lbl_exif_lens_badge.setText(text)
        self.lbl_exif_lens_badge.setStyleSheet(
            f"QLabel {{"
            f"  background-color: transparent;"
            f"  border: none;"
            f"  padding: 0px 2px;"
            f"  color: {fg_hex};"
            f"  font-family: 'Segoe UI', 'Microsoft YaHei UI', sans-serif;"
            f"  font-size: 12px;"
            f"  font-weight: bold;"
            f"}}"
        )
        self.lbl_exif_lens_badge.adjustSize()
        self.lbl_exif_lens_badge.setVisible(True)

    def _on_photo_selected(self, file_path: str, idx: int, total: int):
        exif = parse_photo_exif(file_path)
        self.lbl_exif_camera.setText(exif['camera'])
        self.lbl_exif_lens.set_lens_text(exif['lens'])
        self._refresh_lens_cert_badge(exif['lens'])
        self.val_exif_aperture.setText(exif['aperture'])
        self.val_exif_shutter.setText(exif['shutter'])
        self.val_exif_iso.setText(exif['iso'])
        self.val_exif_focal.setText(exif['focal'])
        self.val_exif_ev.setText(exif['ev'])
        self.val_exif_dim.setText(exif['dimensions'])
        self.val_exif_size.setText(exif['size'])
        self.val_exif_date.setText(exif['date'])

    def _on_default_path_updated(self, path: str):
        if path and Path(path).exists() and Path(path).is_dir():
            self.page_album.load_folder(path, record_history=True)

    def _on_enter_darkroom_requested(self, selected_photos: list, thumb_cache: dict, source_dir: str):
        self.page_darkroom.load_from_gallery(selected_photos, thumb_cache, source_dir)
        self._switch_tab(1)

    def _win32_enter_borderless_fullscreen(self) -> bool:
        if os.name != "nt":
            return False
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32

            class _RECT(ctypes.Structure):
                _fields_ = [
                    ("left", ctypes.c_long),
                    ("top", ctypes.c_long),
                    ("right", ctypes.c_long),
                    ("bottom", ctypes.c_long),
                ]

            class _MONITORINFO(ctypes.Structure):
                _fields_ = [
                    ("cbSize", ctypes.c_ulong),
                    ("rcMonitor", _RECT),
                    ("rcWork", _RECT),
                    ("dwFlags", ctypes.c_ulong),
                ]

            user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.GetWindowLongW.restype = ctypes.c_long
            user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
            user32.SetWindowLongW.restype = ctypes.c_long
            user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
            user32.GetWindowRect.restype = wintypes.BOOL
            user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
            user32.MonitorFromWindow.restype = wintypes.HMONITOR
            user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
            user32.GetMonitorInfoW.restype = wintypes.BOOL
            user32.SetWindowPos.argtypes = [
                wintypes.HWND, wintypes.HWND,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                ctypes.c_uint,
            ]
            user32.SetWindowPos.restype = wintypes.BOOL

            hwnd = wintypes.HWND(int(self.winId()))
            GWL_STYLE = -16
            GWL_EXSTYLE = -20
            WS_CAPTION = 0x00C00000
            WS_THICKFRAME = 0x00040000
            WS_MINIMIZEBOX = 0x00020000
            WS_MAXIMIZEBOX = 0x00010000
            WS_SYSMENU = 0x00080000
            WS_EX_DLGMODALFRAME = 0x00000001
            WS_EX_WINDOWEDGE = 0x00000100
            WS_EX_CLIENTEDGE = 0x00000200
            WS_EX_STATICEDGE = 0x00020000
            MONITOR_DEFAULTTONEAREST = 2
            SWP_FRAMECHANGED = 0x0020
            SWP_SHOWWINDOW = 0x0040
            SWP_NOOWNERZORDER = 0x0200

            prev_style = user32.GetWindowLongW(hwnd, GWL_STYLE)
            prev_exstyle = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            prev_rect = _RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(prev_rect)):
                return False

            hmon = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
            mi = _MONITORINFO()
            mi.cbSize = ctypes.sizeof(_MONITORINFO)
            if not user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                return False

            self._win32_fs_saved = (
                prev_style,
                prev_exstyle,
                (prev_rect.left, prev_rect.top, prev_rect.right, prev_rect.bottom),
            )

            chrome_mask = WS_CAPTION | WS_THICKFRAME | WS_MINIMIZEBOX | WS_MAXIMIZEBOX | WS_SYSMENU
            ex_chrome_mask = WS_EX_DLGMODALFRAME | WS_EX_WINDOWEDGE | WS_EX_CLIENTEDGE | WS_EX_STATICEDGE
            user32.SetWindowLongW(hwnd, GWL_STYLE, prev_style & ~chrome_mask)
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, prev_exstyle & ~ex_chrome_mask)

            mr = mi.rcMonitor
            user32.SetWindowPos(
                hwnd,
                wintypes.HWND(0),
                mr.left, mr.top, mr.right - mr.left, mr.bottom - mr.top,
                SWP_FRAMECHANGED | SWP_NOOWNERZORDER | SWP_SHOWWINDOW,
            )
            return True
        except Exception:
            self._win32_fs_saved = None
            return False

    def _win32_exit_borderless_fullscreen(self) -> bool:
        saved = getattr(self, "_win32_fs_saved", None)
        if os.name != "nt" or not saved:
            return False
        self._win32_fs_saved = None
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
            user32.SetWindowLongW.restype = ctypes.c_long
            user32.SetWindowPos.argtypes = [
                wintypes.HWND, wintypes.HWND,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                ctypes.c_uint,
            ]
            user32.SetWindowPos.restype = wintypes.BOOL

            hwnd = wintypes.HWND(int(self.winId()))
            GWL_STYLE = -16
            GWL_EXSTYLE = -20
            SWP_NOZORDER = 0x0004
            SWP_FRAMECHANGED = 0x0020
            SWP_SHOWWINDOW = 0x0040
            SWP_NOOWNERZORDER = 0x0200

            prev_style, prev_exstyle, (l, t, r, b) = saved
            user32.SetWindowLongW(hwnd, GWL_STYLE, prev_style)
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, prev_exstyle)
            user32.SetWindowPos(
                hwnd,
                wintypes.HWND(0),
                l, t, r - l, b - t,
                SWP_NOZORDER | SWP_FRAMECHANGED | SWP_NOOWNERZORDER | SWP_SHOWWINDOW,
            )
            return True
        except Exception:
            return False

    def _toggle_cinema_fullscreen(self):
        if not self.is_cinema_mode:
            self.is_cinema_mode = True
            self.prev_window_state = self.windowState()
            self.prev_geometry = self.geometry()

            self.setUpdatesEnabled(False)
            try:
                self.top_nav.setVisible(False)
                self.left_rail.setVisible(False)
                self.toolbar_stack.setVisible(False)
                self.body_layout.setContentsMargins(0, 0, 0, 0)

                if not self._win32_enter_borderless_fullscreen():
                    self.showFullScreen()

                if self.stack.currentIndex() == 0:
                    self.page_album.photo_viewer.set_pure_fullscreen_mode(True)
                elif self.stack.currentIndex() == 1:
                    self.page_darkroom.photo_viewer.set_pure_fullscreen_mode(True)
            finally:
                self.setUpdatesEnabled(True)
                self.update()
        else:
            self.is_cinema_mode = False
            self.setUpdatesEnabled(False)
            try:
                if not self._win32_exit_borderless_fullscreen():
                    if bool(self.prev_window_state & Qt.WindowMaximized):
                        self.showMaximized()
                    else:
                        self.showNormal()
                        if hasattr(self, 'prev_geometry') and self.prev_geometry:
                            self.setGeometry(self.prev_geometry)

                self.top_nav.setVisible(True)
                self.left_rail.setVisible(True)
                self.toolbar_stack.setVisible(self.stack.currentIndex() < 2)
                self.body_layout.setContentsMargins(8, 4, 8, 8)

                if self.stack.currentIndex() == 0:
                    self.page_album.photo_viewer.set_pure_fullscreen_mode(False)
                elif self.stack.currentIndex() == 1:
                    self.page_darkroom.photo_viewer.set_pure_fullscreen_mode(False)
            finally:
                self.setUpdatesEnabled(True)
                self.update()

    def _on_viewer_active_changed(self, active: bool):
        if self.is_cinema_mode:
            self.toolbar_stack.setVisible(False)
        else:
            if self.stack.currentIndex() < 2:
                self.toolbar_stack.setVisible(True)

    def _shutdown_all_services(self):
        if getattr(self, "_services_shut_down", False):
            return
        self._services_shut_down = True

        # 1. 停止状态球定时器
        try:
            if hasattr(self, "indicator") and self.indicator and hasattr(self.indicator, "timer"):
                self.indicator.timer.stop()
        except Exception:
            pass

        # 2. 停止画廊后台线程池与异步任务
        try:
            alb = getattr(self, "page_album", None)
            if alb is not None:
                alb._load_gen_id += 1
                alb._thumb_pool.clear()
                alb._upgrade_pool.clear()
                for attr in ("_classify_worker", "_face_worker", "_burst_worker"):
                    w = getattr(alb, attr, None)
                    if w is not None and w.isRunning():
                        w.cancel()
                mv = getattr(alb, "map_view", None)
                if mv is not None:
                    if hasattr(mv, "_theme_timer"):
                        mv._theme_timer.stop()
                    for attr in ("_scan_worker", "_prewarm_worker"):
                        w = getattr(mv, attr, None)
                        if w is not None and w.isRunning():
                            w.cancel()
                    wv = getattr(mv, "web_view", None)
                    if wv is not None:
                        wv.stop()
                        wv.setPage(None)
                        wv.deleteLater()
        except Exception:
            pass

        # 3. 停止暗房后台任务
        try:
            dr = getattr(self, "page_darkroom", None)
            if dr is not None and hasattr(dr, "_cancel_darkroom_burst_worker"):
                dr._cancel_darkroom_burst_worker()
        except Exception:
            pass

        # 4. 释放魔法消除内嵌 Chromium WebEngine
        try:
            inp = getattr(self, "page_inpaint", None)
            if inp is not None:
                wv = getattr(inp, "web_view", None)
                if wv is not None:
                    wv.stop()
                    wv.setPage(None)
                    wv.deleteLater()
        except Exception:
            pass

        # 5. 停止水印批量线程
        try:
            wm = getattr(self, "page_watermark", None)
            if wm is not None and getattr(wm, "worker", None) and wm.worker.isRunning():
                wm.worker.cancel()
        except Exception:
            pass

        # 5.5 停止照片转换后台线程
        try:
            ps = getattr(self, "page_settings", None)
            conv = getattr(ps, "converter_page", None) if ps is not None else None
            if conv is not None and getattr(conv, "_worker", None) and conv._worker.isRunning():
                conv._worker.cancel()
                conv._worker.wait(500)
        except Exception:
            pass
        
        # 6. 关闭局域网快传与地图本地 HTTP 服务
        try:
            air = getattr(self, "page_airlink", None)
            if air is not None and getattr(air, "server", None) is not None:
                air._stop_server()
        except Exception:
            pass
        try:
            from map_view import MapGalleryWidget
            MapGalleryWidget.shutdown_server()
        except Exception:
            pass

        # 7. 清空全局线程池未开始任务
        try:
            QThreadPool.globalInstance().clear()
        except Exception:
            pass

    def closeEvent(self, event):
        self._shutdown_all_services()
        super().closeEvent(event)
