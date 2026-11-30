# -*- coding: utf-8 -*-
"""
character_ui.py - Anicrop Studio 圆形角色头像墙 & 角色修正/删除/合并工作台
"""

import os
from pathlib import Path

from PySide6.QtCore import (
    QEasingCurve, QEvent, QMimeData, QParallelAnimationGroup, QPoint,
    QPropertyAnimation, QRect, QRectF, Qt, QTimer, Signal
)
from PySide6.QtGui import QColor, QDrag, QFont, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QDialog, QGridLayout, QHBoxLayout, QInputDialog,
    QLabel, QLineEdit, QMessageBox, QPushButton, QScrollArea, QVBoxLayout, QWidget
)

from face_cluster import save_face_cache
from cache_layout import get_thumbs_dir


class CircularAvatarWidget(QWidget):
    """高分屏抗锯齿圆形头像控件"""
    def __init__(self, avatar_path: str = "", size: int = 116, fallback_text: str = "?", parent=None):
        super().__init__(parent)
        self.avatar_size = size
        self.fallback_text = fallback_text
        self.is_hovered = False
        self.is_selected = False
        self._pix = QPixmap(avatar_path) if (avatar_path and os.path.exists(avatar_path)) else QPixmap()
        self.setFixedSize(size + 10, size + 10)

    def set_hovered(self, hovered: bool):
        if self.is_hovered != hovered:
            self.is_hovered = hovered
            self.update()

    def set_selected(self, selected: bool):
        if self.is_selected != selected:
            self.is_selected = selected
            self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)

        r = float(self.avatar_size)
        cx, cy = (self.width() - r) / 2.0, (self.height() - r) / 2.0

        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(0, 0, 0, 110))
        painter.drawEllipse(int(cx), int(cy + 3), int(r), int(r))

        path = QPainterPath()
        path.addEllipse(cx, cy, r, r)

        painter.save()
        painter.setClipPath(path)
        if not self._pix.isNull():
            dpr = max(1.0, self.devicePixelRatioF())
            target_px = int(r * dpr)
            scaled = self._pix.scaled(target_px, target_px, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            scaled.setDevicePixelRatio(dpr)
            sx = (scaled.width() - target_px) // 2
            sy = (scaled.height() - target_px) // 2
            painter.drawPixmap(int(cx), int(cy), int(r), int(r), scaled, sx, sy, target_px, target_px)
        else:
            painter.fillRect(int(cx), int(cy), int(r), int(r), QColor("#202026"))
            painter.setPen(QColor("#a1a1aa"))
            painter.setFont(QFont("Microsoft YaHei UI", max(16, int(r // 3)), QFont.Bold))
            painter.drawText(int(cx), int(cy), int(r), int(r), Qt.AlignCenter, self.fallback_text)
        painter.restore()

        if self.is_selected:
            painter.setPen(QPen(QColor("#38bdf8"), 3.2))
        elif self.is_hovered:
            painter.setPen(QPen(QColor("#38bdf8"), 2.4))
        else:
            painter.setPen(QPen(QColor(255, 255, 255, 36), 1.4))
        painter.setBrush(Qt.NoBrush)
        painter.drawEllipse(int(cx), int(cy), int(r), int(r))

        if self.is_selected:
            bx, by = int(cx + r - 22), int(cy + r - 22)
            painter.setBrush(QColor("#0284c7"))
            painter.setPen(QPen(QColor("#ffffff"), 1.5))
            painter.drawEllipse(bx, by, 22, 22)
            painter.setPen(QColor("#ffffff"))
            painter.setFont(QFont("Segoe UI", 10, QFont.Bold))
            painter.drawText(bx, by, 22, 22, Qt.AlignCenter, "✓")


class CharacterCard(QWidget):
    """无边框极简圆形头像卡"""
    DRAG_MIME_TYPE = "application/x-anicrop-character"

    sig_clicked = Signal(str)
    sig_double_clicked = Signal(str)

    def __init__(self, cluster: dict, avatar_size: int = 116, allow_rename: bool = True, parent=None):
        super().__init__(parent)
        self.pid = cluster["id"]
        self.pname = cluster["name"]
        self.allow_rename = allow_rename
        self._press_pos = None
        self._dragging = False
        self._lift_ghost = None
        self._lift_animation = None
        self._long_press_timer = QTimer(self)
        self._long_press_timer.setSingleShot(True)
        self._long_press_timer.setInterval(500)
        self._long_press_timer.timeout.connect(self._begin_drag)

        self.setFixedSize(avatar_size + 32, avatar_size + 58)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("单击选中 · 双击查看照片 · 长按拖拽" if allow_rename else "点击选中/取消")

        v = QVBoxLayout(self)
        v.setContentsMargins(6, 6, 6, 4)
        v.setSpacing(6)
        v.setAlignment(Qt.AlignTop | Qt.AlignHCenter)

        fallback = "···" if self.pid == "person_others" else self.pname[:1]
        self.avatar = CircularAvatarWidget(cluster.get("avatar_path", ""), size=avatar_size, fallback_text=fallback)
        v.addWidget(self.avatar, alignment=Qt.AlignCenter)

        lbl_name = QLabel(self.pname)
        lbl_name.setAlignment(Qt.AlignCenter)
        lbl_name.setStyleSheet("color: #f4f4f5; font-weight: 600; font-size: 13px; background: transparent;")
        v.addWidget(lbl_name)

        lbl_cnt = QLabel(f"{cluster.get('count', 0)} 张")
        lbl_cnt.setAlignment(Qt.AlignCenter)
        lbl_cnt.setStyleSheet("color: #71717a; font-size: 11px; background: transparent;")
        v.addWidget(lbl_cnt)

    def enterEvent(self, event):
        self.avatar.set_hovered(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.avatar.set_hovered(False)
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            if not self.allow_rename:
                self.sig_clicked.emit(self.pid)
            else:
                self._press_pos = event.position().toPoint()
                self._long_press_timer.start()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.allow_rename and self._press_pos is not None and not self._dragging:
            distance = (event.position().toPoint() - self._press_pos).manhattanLength()
            if distance > 12:
                self._long_press_timer.stop()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self.allow_rename and event.button() == Qt.LeftButton:
            was_pressed = self._press_pos is not None
            self._long_press_timer.stop()
            self._press_pos = None
            if was_pressed and not self._dragging:
                self.sig_clicked.emit(self.pid)
            self._dragging = False
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if self.allow_rename and event.button() == Qt.LeftButton:
            self._long_press_timer.stop()
            self._press_pos = None
            self.sig_double_clicked.emit(self.pid)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def _begin_drag(self):
        if (
            not self.allow_rename
            or self._press_pos is None
            or self.pid == "person_others"
            or self._dragging
        ):
            return

        self._dragging = True
        self.sig_clicked.emit(self.pid)
        pixmap = self._build_circular_drag_pixmap()

        ghost = QLabel()
        ghost.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        ghost.setAttribute(Qt.WA_TranslucentBackground)
        ghost.setAttribute(Qt.WA_ShowWithoutActivating)
        ghost.setAttribute(Qt.WA_TransparentForMouseEvents)
        ghost.setPixmap(pixmap)
        ghost.setScaledContents(True)

        center = self.avatar.mapToGlobal(self.avatar.rect().center())
        final_w, final_h = pixmap.width(), pixmap.height()
        start_w, start_h = int(final_w * 0.76), int(final_h * 0.76)
        start_rect = QRect(
            center.x() - start_w // 2,
            center.y() - start_h // 2,
            start_w,
            start_h,
        )
        end_rect = QRect(
            center.x() - final_w // 2,
            center.y() - final_h // 2 - 30,
            final_w,
            final_h,
        )
        ghost.setGeometry(start_rect)
        ghost.setWindowOpacity(0.25)
        ghost.show()
        self._lift_ghost = ghost

        animation = QParallelAnimationGroup(self)
        geometry_anim = QPropertyAnimation(ghost, b"geometry")
        geometry_anim.setDuration(180)
        geometry_anim.setStartValue(start_rect)
        geometry_anim.setEndValue(end_rect)
        geometry_anim.setEasingCurve(QEasingCurve.OutCubic)
        animation.addAnimation(geometry_anim)

        opacity_anim = QPropertyAnimation(ghost, b"windowOpacity")
        opacity_anim.setDuration(180)
        opacity_anim.setStartValue(0.25)
        opacity_anim.setEndValue(1.0)
        opacity_anim.setEasingCurve(QEasingCurve.OutQuad)
        animation.addAnimation(opacity_anim)

        self._lift_animation = animation
        animation.finished.connect(lambda: self._launch_circular_drag(pixmap))
        animation.start()

    def _build_circular_drag_pixmap(self) -> QPixmap:
        diameter = max(144, int(self.avatar.avatar_size * 1.25))
        canvas_size = diameter + 32
        pixmap = QPixmap(canvas_size, canvas_size)
        pixmap.fill(Qt.transparent)

        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)

        circle_rect = QRectF(12.0, 6.0, float(diameter), float(diameter))
        shadow_rect = QRectF(16.0, 16.0, float(diameter), float(diameter))
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(0, 0, 0, 125))
        painter.drawEllipse(shadow_rect)

        clip_path = QPainterPath()
        clip_path.addEllipse(circle_rect)
        painter.save()
        painter.setClipPath(clip_path)
        source = self.avatar.grab()
        painter.drawPixmap(circle_rect, source, QRectF(source.rect()))
        painter.restore()

        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QColor("#38bdf8"), 3.0))
        painter.drawEllipse(circle_rect)
        painter.end()
        return pixmap

    def _launch_circular_drag(self, pixmap: QPixmap):
        if self._lift_ghost is not None:
            self._lift_ghost.hide()
            self._lift_ghost.deleteLater()
            self._lift_ghost = None
        self._lift_animation = None

        if not self._dragging or self._press_pos is None:
            return

        drag = QDrag(self)
        mime = QMimeData()
        mime.setData(self.DRAG_MIME_TYPE, self.pid.encode("utf-8"))
        drag.setMimeData(mime)
        drag.setPixmap(pixmap)
        drag.setHotSpot(QPoint(pixmap.width() // 2, pixmap.height() // 2 - 10))
        drag.exec(Qt.MoveAction)

        self._press_pos = None
        self._dragging = False


class CharacterGridWidget(QWidget):
    """排序模式 -> 角色模式：手机相册风格平铺圆形人物墙"""
    sig_character_selected = Signal(str)
    sig_cluster_requested = Signal()
    sig_rename_requested = Signal(str, str)
    sig_merge_requested = Signal(str, str)
    sig_delete_requested = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._clusters = []
        self._cards = {}
        self.selected_pid = None
        self._renaming = False
        self._init_ui()

    def _init_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(12)

        top = QHBoxLayout()
        self.lbl_title = QLabel("人物与角色 (0)")
        self.lbl_title.setStyleSheet("color: #f4f4f5; font-weight: bold; font-size: 15px;")
        top.addWidget(self.lbl_title)

        lbl_tip = QLabel("单击选中 · 双击进入 · 长按拖拽合并 / 拖到其他删除")
        lbl_tip.setStyleSheet("color: #71717a; font-size: 12px; margin-left: 10px;")
        top.addWidget(lbl_tip)
        top.addStretch()

        btn_style = (
            "QPushButton { background: #1f1f24; border: 1px solid #3f3f46; border-radius: 6px; padding: 5px 12px; font-weight: 600; color: #e4e4e7; }"
            "QPushButton:hover { border-color: #38bdf8; color: #38bdf8; }"
            "QPushButton:disabled { color: #52525b; border-color: #27272f; }"
        )

        self.edit_rename = QLineEdit()
        self.edit_rename.setPlaceholderText("输入角色名称，回车保存")
        self.edit_rename.setFixedWidth(180)
        self.edit_rename.setVisible(False)
        self.edit_rename.returnPressed.connect(self._finish_rename)
        top.addWidget(self.edit_rename)

        self.btn_rename = QPushButton("重命名")
        self.btn_rename.setStyleSheet(btn_style)
        self.btn_rename.setEnabled(False)
        self.btn_rename.clicked.connect(self._on_rename_clicked)
        top.addWidget(self.btn_rename)

        btn_rescan = QPushButton("🔄 重新聚类")
        btn_rescan.setStyleSheet(
            "QPushButton { background: #1f1f24; border: 1px solid #3f3f46; border-radius: 6px; padding: 5px 14px; font-weight: 600; color: #e4e4e7; }"
            "QPushButton:hover { border-color: #38bdf8; color: #38bdf8; }"
        )
        btn_rescan.clicked.connect(self.sig_cluster_requested.emit)
        top.addWidget(btn_rescan)
        root.addLayout(top)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setStyleSheet("QScrollArea { border: none; background: #0e0e11; }")
        self.grid_host = QWidget()
        self.grid_host.setStyleSheet("background: #0e0e11;")
        self.grid_host.setAcceptDrops(True)
        self.grid_host.installEventFilter(self)
        self.scroll.viewport().setAcceptDrops(True)
        self.scroll.viewport().installEventFilter(self)
        self.grid_layout = QGridLayout(self.grid_host)
        self.grid_layout.setContentsMargins(12, 8, 12, 24)
        self.grid_layout.setHorizontalSpacing(20)
        self.grid_layout.setVerticalSpacing(22)
        self.scroll.setWidget(self.grid_host)
        root.addWidget(self.scroll, stretch=1)

    def set_clusters(self, clusters: list[dict]):
        self._clusters = list(clusters)
        if self._clusters and not any(c["id"] == "person_others" for c in self._clusters):
            self._clusters.append({"id": "person_others", "name": "其他", "avatar_path": "", "count": 0})
        valid_ids = {c["id"] for c in self._clusters}
        if self.selected_pid not in valid_ids:
            self.selected_pid = None
        self._set_renaming(False)
        self._relayout_grid()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._relayout_grid()

    def _relayout_grid(self):
        while self.grid_layout.count():
            item = self.grid_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self._cards = {}

        for r in range(self.grid_layout.rowCount()):
            self.grid_layout.setRowStretch(r, 0)
        for c in range(self.grid_layout.columnCount()):
            self.grid_layout.setColumnStretch(c, 0)

        if not self._clusters:
            self.lbl_title.setText("人物与角色 (未扫描)")
            empty_box = QWidget()
            ev = QVBoxLayout(empty_box)
            ev.setAlignment(Qt.AlignCenter)
            ev.setSpacing(12)
            lbl = QLabel("当前目录尚未提取人物角色")
            lbl.setStyleSheet("color: #71717a; font-size: 14px;")
            ev.addWidget(lbl, alignment=Qt.AlignCenter)
            btn = QPushButton("🚀 立即识别人物")
            btn.setStyleSheet("QPushButton { background: #0284c7; color: #fff; font-weight: bold; padding: 8px 22px; border-radius: 6px; border: none; } QPushButton:hover { background: #0369a1; }")
            btn.clicked.connect(self.sig_cluster_requested.emit)
            ev.addWidget(btn, alignment=Qt.AlignCenter)
            self.grid_layout.addWidget(empty_box, 0, 0)
            self._refresh_rename_button()
            return

        self.lbl_title.setText(f"人物与角色 ({len(self._clusters)})")
        avail_w = max(240, self.scroll.viewport().width() - 40)
        cols = max(2, avail_w // 168)

        for idx, cl in enumerate(self._clusters):
            card = CharacterCard(cl, avatar_size=116, allow_rename=True)
            card.sig_clicked.connect(self._select_character)
            card.sig_double_clicked.connect(self.sig_character_selected.emit)
            card.avatar.set_selected(card.pid == self.selected_pid)
            self._cards[card.pid] = card
            self.grid_layout.addWidget(card, idx // cols, idx % cols, Qt.AlignTop | Qt.AlignLeft)

        total_rows = (len(self._clusters) + cols - 1) // cols
        self.grid_layout.setRowStretch(total_rows, 1)
        self.grid_layout.setColumnStretch(cols, 1)
        self._refresh_rename_button()

    def _select_character(self, pid: str):
        if pid not in self._cards:
            return
        self._set_renaming(False)
        self.selected_pid = pid
        for card_pid, card in self._cards.items():
            card.avatar.set_selected(card_pid == pid)
        self._refresh_rename_button()

    def _refresh_rename_button(self):
        self.btn_rename.setEnabled(
            self.selected_pid in self._cards and self.selected_pid != "person_others"
        )

    def _on_rename_clicked(self):
        if self.selected_pid not in self._cards or self.selected_pid == "person_others":
            return
        if self._renaming:
            self._finish_rename()
            return

        cluster = next((c for c in self._clusters if c["id"] == self.selected_pid), None)
        if cluster is None:
            return
        self._set_renaming(True)
        self.edit_rename.setText(cluster["name"])
        self.edit_rename.setFocus()
        self.edit_rename.selectAll()

    def _finish_rename(self):
        if not self._renaming or self.selected_pid not in self._cards:
            return
        pid = self.selected_pid
        new_name = self.edit_rename.text().strip()
        old_name = self._cards[pid].pname
        self._set_renaming(False)
        if new_name and new_name != old_name:
            self.sig_rename_requested.emit(pid, new_name)

    def _set_renaming(self, active: bool):
        self._renaming = active
        if not hasattr(self, "edit_rename"):
            return
        self.edit_rename.setVisible(active)
        self.btn_rename.setText("保存" if active else "重命名")
        if not active:
            self.edit_rename.clearFocus()

    def eventFilter(self, watched, event):
        drop_widgets = (self.grid_host, self.scroll.viewport())
        if watched in drop_widgets:
            if event.type() in (QEvent.DragEnter, QEvent.DragMove):
                if event.mimeData().hasFormat(CharacterCard.DRAG_MIME_TYPE):
                    event.acceptProposedAction()
                    return True
            elif event.type() == QEvent.Drop:
                self._handle_character_drop(watched, event)
                return True
        return super().eventFilter(watched, event)

    def _drop_target_pid(self, watched, position: QPoint) -> str | None:
        global_pos = watched.mapToGlobal(position)
        for pid, card in self._cards.items():
            card_rect = QRect(card.mapToGlobal(QPoint(0, 0)), card.size())
            if card_rect.contains(global_pos):
                return pid
        return None

    def _handle_character_drop(self, watched, event):
        mime = event.mimeData()
        if not mime.hasFormat(CharacterCard.DRAG_MIME_TYPE):
            event.ignore()
            return

        src_pid = bytes(mime.data(CharacterCard.DRAG_MIME_TYPE)).decode("utf-8")
        dst_pid = self._drop_target_pid(watched, event.position().toPoint())
        if not src_pid or not dst_pid or src_pid == dst_pid or src_pid == "person_others":
            event.ignore()
            return

        if dst_pid == "person_others":
            self.sig_delete_requested.emit(src_pid)
        else:
            self.sig_merge_requested.emit(src_pid, dst_pid)
        event.acceptProposedAction()


class CharacterMultiPickerDialog(QDialog):
    """多选圆形头像弹窗（用于「删除人物」或「合并人物」）"""
    def __init__(self, clusters: list[dict], title: str, tip: str, min_select: int = 1, confirm_text: str = "确认", parent=None):
        super().__init__(parent)
        self.min_select = min_select
        self.selected_pids: list[str] = []
        self._cards: dict[str, CharacterCard] = {}
        self.setWindowTitle(title)
        self.resize(620, 460)
        self.setStyleSheet(
            "QDialog { background-color: #121216; color: #f4f4f5; }"
            "QPushButton { background-color: #27272a; border: 1px solid #3f3f46; border-radius: 6px; padding: 6px 16px; font-weight: bold; color: #e4e4e7; }"
            "QPushButton:hover { border-color: #38bdf8; color: #38bdf8; }"
        )

        v = QVBoxLayout(self)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(12)

        lbl = QLabel(tip)
        lbl.setStyleSheet("color: #38bdf8; font-weight: bold; font-size: 13px;")
        v.addWidget(lbl)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border: 1px solid #27272f; background: #0e0e11; border-radius: 8px; }")
        host = QWidget()
        host.setStyleSheet("background: #0e0e11;")
        grid = QGridLayout(host)
        grid.setContentsMargins(14, 14, 14, 14)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(14)

        valid_list = [c for c in clusters if c["id"] != "person_others"]
        cols = 4
        for idx, cl in enumerate(valid_list):
            card = CharacterCard(cl, avatar_size=82, allow_rename=False)
            card.sig_clicked.connect(self._toggle_card)
            self._cards[cl["id"]] = card
            grid.addWidget(card, idx // cols, idx % cols, Qt.AlignTop | Qt.AlignLeft)
        grid.setRowStretch((len(valid_list) + cols - 1) // cols, 1)
        grid.setColumnStretch(cols, 1)

        scroll.setWidget(host)
        v.addWidget(scroll, stretch=1)

        btns = QHBoxLayout()
        btns.addStretch()
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        btns.addWidget(btn_cancel)

        self.btn_ok = QPushButton(confirm_text)
        self.btn_ok.setStyleSheet("QPushButton { background-color: #0284c7; border: none; color: #fff; } QPushButton:hover { background-color: #0369a1; }")
        self.btn_ok.clicked.connect(self._on_confirm)
        btns.addWidget(self.btn_ok)
        v.addLayout(btns)

    def _toggle_card(self, pid: str):
        if pid in self.selected_pids:
            self.selected_pids.remove(pid)
            self._cards[pid].avatar.set_selected(False)
        else:
            self.selected_pids.append(pid)
            self._cards[pid].avatar.set_selected(True)

    def _on_confirm(self):
        if len(self.selected_pids) < self.min_select:
            QMessageBox.information(self, "提示", f"请至少选择 {self.min_select} 个人物头像！")
            return
        self.accept()


class CharacterPickerDialog(QDialog):
    """「将角色修正至」弹窗：平铺圆形角色头像供用户快速点选或新建"""
    def __init__(self, clusters: list[dict], target_count: int, parent=None):
        super().__init__(parent)
        self.selected_pid = None
        self.new_char_name = ""
        self.setWindowTitle(f"将选中的 {target_count} 张照片修正至角色")
        self.resize(620, 460)
        self.setStyleSheet(
            "QDialog { background-color: #121216; color: #f4f4f5; }"
            "QPushButton { background-color: #27272a; border: 1px solid #3f3f46; border-radius: 6px; padding: 6px 14px; font-weight: bold; color: #e4e4e7; }"
            "QPushButton:hover { border-color: #38bdf8; color: #38bdf8; }"
        )

        v = QVBoxLayout(self)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(12)

        head = QHBoxLayout()
        lbl = QLabel(f"点击头像，将选中的 {target_count} 张照片归入对应角色：")
        lbl.setStyleSheet("color: #e4e4e7; font-weight: bold; font-size: 13px;")
        head.addWidget(lbl)
        head.addStretch()

        btn_new = QPushButton("➕ 新建角色...")
        btn_new.setStyleSheet("QPushButton { background-color: #0284c7; border: none; color: #fff; } QPushButton:hover { background-color: #0369a1; }")
        btn_new.clicked.connect(self._on_new_character)
        head.addWidget(btn_new)
        v.addLayout(head)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border: 1px solid #27272f; background: #0e0e11; border-radius: 8px; }")
        host = QWidget()
        host.setStyleSheet("background: #0e0e11;")
        grid = QGridLayout(host)
        grid.setContentsMargins(14, 14, 14, 14)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(14)

        show_list = list(clusters)
        if not any(c["id"] == "person_others" for c in show_list):
            show_list.append({"id": "person_others", "name": "其他", "avatar_path": "", "count": 0})

        cols = 4
        for idx, cl in enumerate(show_list):
            card = CharacterCard(cl, avatar_size=82, allow_rename=False)
            card.sig_clicked.connect(self._on_pick)
            grid.addWidget(card, idx // cols, idx % cols, Qt.AlignTop | Qt.AlignLeft)
        grid.setRowStretch((len(show_list) + cols - 1) // cols, 1)
        grid.setColumnStretch(cols, 1)

        scroll.setWidget(host)
        v.addWidget(scroll, stretch=1)

        btns = QHBoxLayout()
        btns.addStretch()
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        btns.addWidget(btn_cancel)
        v.addLayout(btns)

    def _on_pick(self, pid: str):
        self.selected_pid = pid
        self.accept()

    def _on_new_character(self):
        name, ok = QInputDialog.getText(self, "新建角色", "输入新角色 / Coser 名称:")
        if ok and name.strip():
            self.selected_pid = "__NEW__"
            self.new_char_name = name.strip()
            self.accept()


def _recompute_counts(clusters: list[dict], p_map: dict[str, list[str]]) -> list[dict]:
    counts = {}
    for _fp, pids in p_map.items():
        for pid in pids:
            counts[pid] = counts.get(pid, 0) + 1
    for c in clusters:
        c["count"] = counts.get(c["id"], 0)
    return clusters


def reassign_photos_to_character(
    cache_dir,
    face_clusters: list[dict],
    photo_people: dict[str, list[str]],
    target_photos: list[str],
    target_pid: str,
    new_name: str = "",
) -> tuple[list[dict], dict[str, list[str]]]:
    clusters = [dict(c) for c in face_clusters]
    p_map = {k: list(v) for k, v in photo_people.items()}

    if target_pid == "__NEW__":
        idx = 1
        existing_ids = {c["id"] for c in clusters}
        while f"person_{idx}" in existing_ids:
            idx += 1
        target_pid = f"person_{idx}"
        av_path = ""
        if cache_dir and target_photos:
            import hashlib
            try:
                mt = os.path.getmtime(target_photos[0])
                ck = hashlib.md5(f"{target_photos[0]}_{mt}".encode("utf-8")).hexdigest()
                cand = get_thumbs_dir(cache_dir) / f"{ck}.jpg"
                if cand.exists():
                    av_path = str(cand)
            except Exception:
                pass
        insert_pos = len(clusters)
        for i, c in enumerate(clusters):
            if c["id"] == "person_others":
                insert_pos = i
                break
        clusters.insert(insert_pos, {"id": target_pid, "name": new_name, "avatar_path": av_path, "count": 0})
    elif target_pid == "person_others" and not any(c["id"] == "person_others" for c in clusters):
        clusters.append({"id": "person_others", "name": "其他", "avatar_path": "", "count": 0})

    for fp in target_photos:
        p_map[fp] = [target_pid]

    clusters = _recompute_counts(clusters, p_map)
    save_face_cache(cache_dir, {"clusters": clusters, "photo_people": p_map})
    return clusters, p_map


def delete_characters(
    cache_dir,
    face_clusters: list[dict],
    photo_people: dict[str, list[str]],
    pids_to_delete: list[str],
) -> tuple[list[dict], dict[str, list[str]]]:
    """删除选中人物，将名下照片统一归入「其他」"""
    del_set = set(pids_to_delete) - {"person_others"}
    clusters = [dict(c) for c in face_clusters if c["id"] not in del_set]
    p_map = {k: list(v) for k, v in photo_people.items()}

    if not any(c["id"] == "person_others" for c in clusters):
        clusters.append({"id": "person_others", "name": "其他", "avatar_path": "", "count": 0})

    for fp, pids in p_map.items():
        kept = [p for p in pids if p not in del_set]
        p_map[fp] = kept if kept else ["person_others"]

    clusters = _recompute_counts(clusters, p_map)
    save_face_cache(cache_dir, {"clusters": clusters, "photo_people": p_map})
    return clusters, p_map


def merge_characters(
    cache_dir,
    face_clusters: list[dict],
    photo_people: dict[str, list[str]],
    pids_to_merge: list[str],
    merged_name: str,
) -> tuple[list[dict], dict[str, list[str]]]:
    """将多个选中的人物合并为第 1 个选中的主人物"""
    if len(pids_to_merge) < 2:
        return face_clusters, photo_people
    keep_pid = pids_to_merge[0]
    drop_set = set(pids_to_merge[1:])

    clusters = [dict(c) for c in face_clusters if c["id"] not in drop_set]
    for c in clusters:
        if c["id"] == keep_pid:
            c["name"] = merged_name
            break

    p_map = {}
    for fp, pids in photo_people.items():
        new_pids = []
        for p in pids:
            target = keep_pid if p in drop_set else p
            if target not in new_pids:
                new_pids.append(target)
        p_map[fp] = new_pids

    clusters = _recompute_counts(clusters, p_map)
    save_face_cache(cache_dir, {"clusters": clusters, "photo_people": p_map})
    return clusters, p_map