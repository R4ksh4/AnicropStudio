# -*- coding: utf-8 -*-
"""
timeline_view.py - Anicrop Studio 苹果 Cover Flow 风格双层手势时间轴
1. 视觉规范: 纯黑镜面 (#000000) + 银灰高光微边 + 左右各 4 张透视斜插 + 金属胶囊滑轨
2. 纯手势流:
   - Level 1 (文件夹轴): 仅展示纯净专辑封面 -> 上划松手(轴下坠+封面居中展开)进照片轴
   - Level 2 (Cover Flow): 照片 3D 透视 -> 下滑松手退回文件夹轴 / 上划松手进大图检视
3. 零黑屏机制: 进文件夹时先批量捞取 thumbs/ 现成磁盘缓存，缺失的由中心向两侧并发补图
"""

import hashlib
import math
import os
import re
from collections import OrderedDict
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import (
    QEasingCurve, QPointF, QRectF, QSettings, Qt, QThreadPool, QTimer, Signal
)
from PySide6.QtGui import (
    QBrush, QColor, QFont, QFontMetrics, QImage, QKeyEvent,
    QLinearGradient, QMouseEvent, QPainter, QPainterPath, QPen,
    QPixmap, QPolygonF, QTransform, QWheelEvent
)
from PySide6.QtWidgets import QWidget

from cache_layout import get_thumbs_dir


def _nat_sort_key(p: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", Path(p).name)]


def _make_reflection_pixmap(pix: QPixmap) -> QPixmap:
    """生成纯黑底镜面地板倒影"""
    if pix.isNull():
        return QPixmap()
    w, h = pix.width(), pix.height()
    refl_h = max(16, int(h * 0.42))
    flipped = pix.transformed(QTransform().scale(1.0, -1.0))
    crop = flipped.copy(0, 0, w, min(refl_h, h))

    out = QPixmap(crop.size())
    out.fill(Qt.transparent)
    p = QPainter(out)
    p.drawPixmap(0, 0, crop)
    grad = QLinearGradient(0, 0, 0, out.height())
    grad.setColorAt(0.0, QColor(0, 0, 0, 130))
    grad.setColorAt(0.50, QColor(0, 0, 0, 225))
    grad.setColorAt(1.0, QColor(0, 0, 0, 255))
    p.fillRect(out.rect(), grad)
    p.end()
    return out


class TimelineCoverFlowWidget(QWidget):
    sig_open_photo = Signal(str, list)
    sig_folder_changed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)

        self.mode = "folders"  # "folders" | "photos"
        self.active_folder_path: str | None = None
        self.folder_items: list[dict] = []
        self.photo_items: list[dict] = []
        self.photo_paths: list[str] = []

        self.thumb_cache: dict[str, QPixmap] = {}
        self._refl_cache: OrderedDict[str, QPixmap] = OrderedDict()
        self._folder_cache_resolver = None
        self._photo_filter_fn = None
        self._current_photo_cache_dir: Path | None = None
        self._pending_tasks = set()
        self._requested_paths = set()
        self._batch_loading = False
        self._batch_done = 0
        self._batch_total = 0
        self._batch_gen_id = 0

        # 双层位置状态 (60fps Lerp)
        self.folder_pos = 0.0
        self.folder_target = 0.0
        self.photo_pos = 0.0
        self.photo_target = 0.0

        # 交互与物理手势状态
        self._drag_kind = None  # "scrub" | "flick" | "swipe_h"
        self._drag_start = QPointF()
        self._drag_last = QPointF()
        self._flick_dy = 0.0
        self._flick_target_dy = 0.0
        self._flick_up_threshold = -62.0
        self._flick_down_threshold = 68.0

        # 转场动画状态机: None | "enter_folder" | "photo_fan_in" | "exit_folder" | "folder_rise_in"
        self._trans_phase = None
        self._trans_progress = 0.0
        self._trans_folder_idx = 0
        self._ease_out = QEasingCurve(QEasingCurve.OutCubic)

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(16)
        self._anim_timer.timeout.connect(self._on_anim_tick)

    # --------------------------------------------------------------------------
    # 数据装载与外部过滤联动
    # --------------------------------------------------------------------------
    def load_folders(self, sub_dirs: list[str], thumb_cache: dict, cache_resolver, photo_filter_fn=None):
        self.thumb_cache = thumb_cache
        self._folder_cache_resolver = cache_resolver
        self._photo_filter_fn = photo_filter_fn

        items = []
        for sd in sub_dirs:
            p = Path(sd)
            try:
                st = p.stat()
                ts = min(st.st_ctime, st.st_mtime)
            except OSError:
                ts = 0.0
            d_str = datetime.fromtimestamp(ts).strftime("%Y.%m.%d") if ts > 0 else "--"
            items.append({"path": sd, "name": p.name, "ts": ts, "date_str": d_str})

        items.sort(key=lambda x: (x["ts"], _nat_sort_key(x["path"])))
        self.folder_items = items

        # 若当前已经在看某个子文件夹的 Cover Flow，且该文件夹仍在过滤结果内，直接原地刷新照片轴
        if self.mode == "photos" and self.active_folder_path:
            matched_idx = next((i for i, it in enumerate(items) if it["path"] == self.active_folder_path), -1)
            if matched_idx >= 0:
                self.folder_target = float(matched_idx)
                self.folder_pos = float(matched_idx)
                self._reload_active_folder_photos(preserve_photo=True)
                return

        self.mode = "folders"
        self.active_folder_path = None
        self._trans_phase = None
        init_idx = max(0, len(items) - 1) if items else 0
        self.folder_target = float(init_idx)
        self.folder_pos = float(init_idx)
        self._flick_dy = 0.0
        self._flick_target_dy = 0.0
        self.update()

    def load_photos(self, photo_paths: list[str], cache_dir: Path | None, thumb_cache: dict, from_folder_axis: bool = False):
        self.thumb_cache = thumb_cache
        self._current_photo_cache_dir = cache_dir
        self._refl_cache.clear()
        self._requested_paths.clear()

        if not from_folder_axis:
            self.folder_items = []
            self.active_folder_path = None

        items = []
        for fp in photo_paths:
            try:
                st = os.stat(fp)
                ts = min(st.st_ctime, st.st_mtime)
            except OSError:
                ts = 0.0
            d_str = datetime.fromtimestamp(ts).strftime("%Y.%m.%d %H:%M") if ts > 0 else "--"
            items.append({"path": fp, "name": Path(fp).name, "ts": ts, "date_str": d_str})

        items.sort(key=lambda x: (x["ts"], _nat_sort_key(x["path"])))
        self.photo_items = items
        self.photo_paths = [x["path"] for x in items]
        self.mode = "photos"

        self.photo_target = 0.0
        self.photo_pos = 0.0
        self._flick_dy = 0.0
        self._flick_target_dy = 0.0

        # 秒级预捞磁盘已有缩略图
        self._preload_disk_thumbs_fast()
        self._batch_gen_id += 1
        self._batch_loading = False

        tl_mode = str(QSettings("AnicropGeeks", "AnicropStudio").value("timeline_cache_mode", "fast"))
        if tl_mode == "full":
            self._start_full_prewarm()
        else:
            self._ensure_window_thumbs()
        self.update()

    def _reload_active_folder_photos(self, preserve_photo: bool = False):
        if not self.active_folder_path:
            return
        cur_fp = self.photo_paths[int(round(self.photo_pos))] if (preserve_photo and self.photo_paths) else ""
        photos = self._collect_folder_photos(self.active_folder_path)
        cdir = self._folder_cache_resolver(Path(self.active_folder_path)) if self._folder_cache_resolver else None
        self.load_photos(photos, cdir, self.thumb_cache, from_folder_axis=True)
        if cur_fp:
            self.sync_photo_path(cur_fp)

    def _collect_folder_photos(self, folder_path_str: str) -> list[str]:
        if self._photo_filter_fn is not None:
            return self._photo_filter_fn(folder_path_str)
        from album import VALID_IMAGE_EXTS, RAW_IMAGE_EXTS
        allowed = VALID_IMAGE_EXTS | RAW_IMAGE_EXTS
        out = []
        try:
            for entry in Path(folder_path_str).iterdir():
                if entry.is_file() and entry.suffix.lower() in allowed:
                    out.append(str(entry))
        except Exception:
            pass
        return out

    def sync_photo_path(self, photo_path: str):
        if self.mode == "photos" and photo_path in self.photo_paths:
            idx = float(self.photo_paths.index(photo_path))
            self.photo_target = idx
            self.photo_pos = idx
            self._ensure_window_thumbs()
            self.update()

    # --------------------------------------------------------------------------
    # 物理转场动画调度（上划进入 / 下滑返回）
    # --------------------------------------------------------------------------
    def _start_enter_folder(self, idx: int):
        if not (0 <= idx < len(self.folder_items)):
            return
        folder_path = self.folder_items[idx]["path"]
        photos = self._collect_folder_photos(folder_path)
        if not photos:
            return

        self.active_folder_path = folder_path
        self._trans_folder_idx = idx
        self._trans_phase = "enter_folder"
        self._trans_progress = 0.0
        if not self._anim_timer.isActive():
            self._anim_timer.start()

    def _commit_enter_folder(self):
        try:
            idx = self._trans_folder_idx
            folder_path = self.folder_items[idx]["path"]
            photos = self._collect_folder_photos(folder_path)
            cdir = self._folder_cache_resolver(Path(folder_path)) if self._folder_cache_resolver else None
            self.load_photos(photos, cdir, self.thumb_cache, from_folder_axis=True)
            self.sig_folder_changed.emit(folder_path)
            self._trans_phase = "photo_fan_in"
            self._trans_progress = 0.0
            if not self._anim_timer.isActive():
                self._anim_timer.start()
        except Exception:
            self._trans_phase = None
            self.update()

    def _start_exit_folder(self):
        if not self.folder_items:
            return
        self._trans_phase = "exit_folder"
        self._trans_progress = 0.0
        if not self._anim_timer.isActive():
            self._anim_timer.start()

    def _commit_exit_folder(self):
        self._batch_gen_id += 1
        self._batch_loading = False
        self.mode = "folders"
        self.active_folder_path = None
        self.sig_folder_changed.emit("")
        self._flick_dy = 0.0
        self._flick_target_dy = 0.0
        self._trans_phase = "folder_rise_in"
        self._trans_progress = 0.0
        if not self._anim_timer.isActive():
            self._anim_timer.start()

    # --------------------------------------------------------------------------
    # 极速磁盘预读 + 由近到远滑窗补图
    # --------------------------------------------------------------------------
    def _preload_disk_thumbs_fast(self):
        """只查 thumbs/ 磁盘缓存，把现成缩略图全量秒读进内存（快划不黑框的关键）"""
        cdir = self._current_photo_cache_dir
        if not cdir or not self.photo_paths:
            return
        thumbs_dir = get_thumbs_dir(cdir)
        try:
            existing_names = set(os.listdir(thumbs_dir))
        except Exception:
            existing_names = set()
        if not existing_names:
            return

        for fp in self.photo_paths:
            if fp in self.thumb_cache:
                continue
            try:
                mt = os.path.getmtime(fp)
                fname = f"{hashlib.md5(f'{fp}_{mt}'.encode('utf-8')).hexdigest()}.jpg"
                if fname in existing_names:
                    pix = QPixmap(str(thumbs_dir / fname))
                    if not pix.isNull():
                        self.thumb_cache[fp] = pix
            except Exception:
                pass

    def _start_full_prewarm(self):
        cdir = self._current_photo_cache_dir
        if not cdir or not self.photo_paths:
            return
        missing = [fp for fp in self.photo_paths if fp not in self.thumb_cache and os.path.exists(fp)]
        if not missing:
            return

        self._batch_gen_id += 1
        cur_gen = self._batch_gen_id
        self._batch_loading = True
        self._batch_done = 0
        self._batch_total = len(missing)
        self.update()

        from album import ThumbnailTask
        pool = QThreadPool.globalInstance()
        pool.setMaxThreadCount(min(6, os.cpu_count() or 4))

        for fp in missing:
            self._requested_paths.add(fp)
            t = ThumbnailTask(fp, cdir, provisional_ok=False, skip_meta=True)
            t.setAutoDelete(False)
            self._pending_tasks.add(t)
            t.signals.loaded.connect(self._on_thumb_loaded)
            t.signals.task_done.connect(lambda _p, gid=cur_gen, task=t: self._on_batch_task_done(gid, task))
            pool.start(t)

    def _on_batch_task_done(self, gid: int, task):
        self._pending_tasks.discard(task)
        if gid != self._batch_gen_id:
            return
        self._batch_done += 1
        if self._batch_done >= self._batch_total:
            self._batch_loading = False
        self.update()
    
    def _ensure_window_thumbs(self):
        if self.mode != "photos" or not self.photo_items:
            return
        center = int(round(self.photo_target))
        cdir = self._current_photo_cache_dir
        if not cdir:
            return

        from album import ThumbnailTask
        pool = QThreadPool.globalInstance()

        # 由中心向两侧扩散排队（先亮中间和左右4张，再补外围）
        offsets = [0]
        for d in range(1, 20):
            offsets.append(d)
            offsets.append(-d)

        for off in offsets:
            i = center + off
            if not (0 <= i < len(self.photo_items)):
                continue
            fp = self.photo_items[i]["path"]
            if fp in self.thumb_cache or fp in self._requested_paths or not os.path.exists(fp):
                continue
            self._requested_paths.add(fp)
            t = ThumbnailTask(fp, cdir, provisional_ok=True, skip_meta=True)
            t.setAutoDelete(False)
            self._pending_tasks.add(t)
            t.signals.loaded.connect(self._on_thumb_loaded)
            t.signals.task_done.connect(lambda _p, task=t: self._pending_tasks.discard(task))
            pool.start(t)

    def _on_thumb_loaded(self, fp: str, qimg: QImage):
        if not qimg.isNull():
            self.thumb_cache[fp] = QPixmap.fromImage(qimg)
            self._refl_cache.pop(fp, None)
            self.update()

    def _get_reflection(self, fp: str, pix: QPixmap) -> QPixmap:
        if fp in self._refl_cache:
            self._refl_cache.move_to_end(fp)
            return self._refl_cache[fp]
        refl = _make_reflection_pixmap(pix)
        self._refl_cache[fp] = refl
        while len(self._refl_cache) > 36:
            self._refl_cache.popitem(last=False)
        return refl

    # --------------------------------------------------------------------------
    # 动画 Tick
    # --------------------------------------------------------------------------
    def _cur_items(self) -> list[dict]:
        return self.folder_items if self.mode == "folders" else self.photo_items

    def _get_pos(self) -> float:
        return self.folder_pos if self.mode == "folders" else self.photo_pos

    def _get_target(self) -> float:
        return self.folder_target if self.mode == "folders" else self.photo_target

    def _set_target(self, val: float):
        n = len(self._cur_items())
        clamped = max(0.0, min(float(max(0, n - 1)), val))
        if self.mode == "folders":
            self.folder_target = clamped
        else:
            self.photo_target = clamped
            self._ensure_window_thumbs()
        if not self._anim_timer.isActive():
            self._anim_timer.start()

    def _on_anim_tick(self):
        changed = False

        if self._trans_phase == "enter_folder":
            self._trans_progress = min(1.0, self._trans_progress + 0.058)
            changed = True
            if self._trans_progress >= 1.0:
                self._commit_enter_folder()
        elif self._trans_phase == "photo_fan_in":
            self._trans_progress = min(1.0, self._trans_progress + 0.075)
            changed = True
            if self._trans_progress >= 1.0:
                self._trans_phase = None
        elif self._trans_phase == "exit_folder":
            self._trans_progress = min(1.0, self._trans_progress + 0.062)
            changed = True
            if self._trans_progress >= 1.0:
                self._commit_exit_folder()
        elif self._trans_phase == "folder_rise_in":
            self._trans_progress = min(1.0, self._trans_progress + 0.070)
            changed = True
            if self._trans_progress >= 1.0:
                self._trans_phase = None

        if self.mode == "folders":
            diff = self.folder_target - self.folder_pos
            if abs(diff) > 0.002:
                self.folder_pos += diff * 0.25
                changed = True
            elif abs(diff) > 0:
                self.folder_pos = self.folder_target
                changed = True
        else:
            diff = self.photo_target - self.photo_pos
            if abs(diff) > 0.002:
                self.photo_pos += diff * 0.25
                changed = True
            elif abs(diff) > 0:
                self.photo_pos = self.photo_target
                changed = True

        if self._drag_kind != "flick":
            f_diff = self._flick_target_dy - self._flick_dy
            if abs(f_diff) > 0.4:
                self._flick_dy += f_diff * 0.30
                changed = True
            elif abs(self._flick_dy) > 0:
                self._flick_dy = 0.0
                changed = True

        if not changed:
            self._anim_timer.stop()
        self.update()

    def _scrubber_rect(self) -> QRectF:
        w, h = self.width(), self.height()
        margin = max(70.0, w * 0.10)
        return QRectF(margin, h - 46.0, max(160.0, w - margin * 2.0), 22.0)

    def _folder_base_sz(self) -> float:
        return max(115.0, min(280.0, self.height() * 0.27))

    def _folder_axis_y(self) -> float:
        avail_h = max(240.0, self.height() - 108.0)
        hero_sz = self._folder_base_sz() * 1.48
        return avail_h * 0.50 + hero_sz * 0.52 - 6.0

    def _cover_flow_hero_h(self) -> float:
        return max(220.0, min(780.0, (self.height() - 125.0) * 0.66))

    def _cover_flow_floor_y(self) -> float:
        avail_h = max(240.0, self.height() - 108.0)
        hero_h = self._cover_flow_hero_h()
        return avail_h * 0.50 + hero_h * 0.42

    def _center_card_hit_rect(self) -> QRectF:
        w = self.width()
        if self.mode == "folders":
            sz = self._folder_base_sz() * 1.48
            axis_y = self._folder_axis_y()
            return QRectF((w - sz) / 2.0, axis_y - sz * 1.04 - 22.0 + self._flick_dy, sz, sz)
        else:
            hero_h = self._cover_flow_hero_h()
            hero_w = hero_h * 1.42
            floor_y = self._cover_flow_floor_y()
            return QRectF((w - hero_w) / 2.0, floor_y - hero_h + self._flick_dy, hero_w, hero_h)

    # --------------------------------------------------------------------------
    # 绘制逻辑（纯黑苹果风 + 物理转场）
    # --------------------------------------------------------------------------
    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)

        painter.fillRect(self.rect(), QColor("#000000"))
        self._card_hit_rects = []
        items = self._cur_items()
        if not items:
            painter.setPen(QColor("#71717a"))
            painter.setFont(QFont("Microsoft YaHei UI", 13))
            painter.drawText(self.rect(), Qt.AlignCenter, "当前筛选条件下没有内容")
            return

        if self.mode == "folders":
            self._paint_folder_timeline(painter, items)
        else:
            self._paint_cover_flow(painter, items)

        # 转场掉落期间平滑淡出滑块
        hud_alpha = 1.0
        if self._trans_phase in ("enter_folder", "exit_folder"):
            hud_alpha = max(0.0, 1.0 - self._ease_out.valueForProgress(self._trans_progress) * 1.4)
        elif self._trans_phase == "folder_rise_in":
            hud_alpha = self._ease_out.valueForProgress(self._trans_progress)

        if hud_alpha > 0.02:
            painter.save()
            painter.setOpacity(hud_alpha)
            self._paint_scrubber(painter, items)
            painter.restore()

        if self._batch_loading and self._batch_total > 0 and self.mode == "photos":
            self._paint_prewarm_progress(painter)

    def _paint_folder_timeline(self, painter: QPainter, items: list[dict]):
        w, h = self.width(), self.height()
        axis_y = self._folder_axis_y()
        pos = self.folder_pos
        center_idx = int(round(pos))

        # 转场偏移：enter_folder 时非焦点与轴往下掉；folder_rise_in 时从底下升起来
        drop_offset = 0.0
        other_alpha = 1.0
        t_enter = 0.0
        if self._trans_phase == "enter_folder":
            t_enter = self._ease_out.valueForProgress(self._trans_progress)
            drop_offset = t_enter * (h * 0.52)
            other_alpha = max(0.0, 1.0 - t_enter * 1.35)
        elif self._trans_phase == "folder_rise_in":
            t_rise = self._ease_out.valueForProgress(self._trans_progress)
            drop_offset = (1.0 - t_rise) * (h * 0.45)
            other_alpha = t_rise

        # 1. 时间轴线
        if other_alpha > 0.01:
            painter.save()
            painter.setOpacity(other_alpha)
            painter.setPen(QPen(QColor(255, 255, 255, 42), 1.5))
            painter.drawLine(QPointF(24, axis_y + drop_offset), QPointF(w - 24, axis_y + drop_offset))
            painter.restore()

        base_sz = self._folder_base_sz()
        spacing = base_sz * 1.24
        max_vis = int(w / spacing) + 3
        start_i = max(0, center_idx - max_vis)
        end_i = min(len(items) - 1, center_idx + max_vis)
        order = sorted(range(start_i, end_i + 1), key=lambda i: -abs(i - pos))

        for i in order:
            item = items[i]
            diff = i - pos
            abs_d = abs(diff)
            mag = math.exp(-(abs_d ** 2) / 1.35)
            scale = 0.86 + 0.62 * mag
            card_sz = base_sz * scale
            is_hero = (i == center_idx)

            cx = w / 2.0 + diff * spacing
            lift = (self._flick_dy if is_hero else 0.0) - 22.0 * mag
            cy = axis_y - card_sz * 0.54 + lift

            if is_hero and self._trans_phase == "enter_folder":
                # 选中封面平滑飞入屏幕正中并展开到 Cover Flow 主角大小！
                hero_h = self._cover_flow_hero_h()
                pix = self.thumb_cache.get(item["path"])
                aspect = (pix.width() / float(max(1, pix.height()))) if (pix and not pix.isNull()) else 1.35
                dst_h = hero_h
                dst_w = min(hero_h * 1.45, max(hero_h * 0.62, dst_h * aspect))
                floor_y = self._cover_flow_floor_y()
                dst_cx = w / 2.0
                dst_cy = floor_y - dst_h / 2.0

                cur_cx = cx + (dst_cx - cx) * t_enter
                cur_cy = cy + (dst_cy - cy) * t_enter
                cur_w = card_sz + (dst_w - card_sz) * t_enter
                cur_h = card_sz + (dst_h - card_sz) * t_enter
                card_r = QRectF(cur_cx - cur_w / 2.0, cur_cy - cur_h / 2.0, cur_w, cur_h)
            else:
                if other_alpha <= 0.01:
                    continue
                cy += drop_offset
                card_r = QRectF(cx - card_sz / 2.0, cy - card_sz / 2.0, card_sz, card_sz)

            painter.save()
            if not (is_hero and self._trans_phase == "enter_folder"):
                painter.setOpacity(other_alpha)

            # 轴上银灰刻度点
            if not (is_hero and self._trans_phase == "enter_folder"):
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(255, 255, 255, 200 if mag > 0.65 else 75))
                painter.drawEllipse(QPointF(cx, axis_y + 12.0 + drop_offset), 3.5 + 2.0 * mag, 3.5 + 2.0 * mag)

            # 纯净专辑封面图（纯黑底 + 银白边框）
            pix = self.thumb_cache.get(item["path"])
            rad = 6.0 * (1.0 - t_enter) if (is_hero and self._trans_phase == "enter_folder") else 6.0
            clip_p = QPainterPath()
            clip_p.addRoundedRect(card_r, rad, rad)
            painter.save()
            painter.setClipPath(clip_p)
            if pix and not pix.isNull():
                sc_pix = pix.scaled(card_r.size().toSize(), Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
                sx = (sc_pix.width() - int(card_r.width())) // 2
                sy = (sc_pix.height() - int(card_r.height())) // 2
                painter.drawPixmap(card_r.topLeft(), sc_pix, QRectF(sx, sy, card_r.width(), card_r.height()))
            else:
                painter.fillRect(card_r, QColor("#121215"))
                painter.setPen(QColor("#71717a"))
                painter.setFont(QFont("Microsoft YaHei UI", 11))
                painter.drawText(card_r, Qt.AlignCenter, item["name"][:4])

            if mag < 0.75 and not (is_hero and self._trans_phase == "enter_folder"):
                painter.fillRect(card_r, QColor(0, 0, 0, int((1.0 - mag) * 115)))
            painter.restore()

            # 苹果风格极细银灰框
            border_col = QColor(255, 255, 255, 130 if is_hero else 45)
            painter.setPen(QPen(border_col, 1.5 if is_hero else 1.0))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(card_r, rad, rad)

            self._card_hit_rects.append((i, card_r))

            # 轴下方名称与日期（纯净白/银灰）
            if not (is_hero and self._trans_phase == "enter_folder"):
                lbl_w = max(card_sz + 24.0, 140.0)
                name_r = QRectF(cx - lbl_w / 2.0, axis_y + 22.0 + drop_offset, lbl_w, 22.0)
                painter.setFont(QFont("Microsoft YaHei UI", 10 if is_hero else 9, QFont.Bold if is_hero else QFont.Normal))
                painter.setPen(QColor("#ffffff") if is_hero else QColor("#a1a1aa"))
                elided = QFontMetrics(painter.font()).elidedText(item["name"], Qt.ElideMiddle, int(lbl_w))
                painter.drawText(name_r, Qt.AlignCenter, elided)

                date_r = QRectF(cx - lbl_w / 2.0, axis_y + 43.0 + drop_offset, lbl_w, 16.0)
                painter.setFont(QFont("Consolas", 8))
                painter.setPen(QColor("#d4d4d8") if is_hero else QColor("#52525b"))
                painter.drawText(date_r, Qt.AlignCenter, item["date_str"])

            # 上划提示浮标（黑银玻璃）
            if is_hero and self._flick_dy < -14.0 and self._trans_phase is None:
                ready = self._flick_dy <= self._flick_up_threshold
                tip_txt = "⬆ 松手进入文件夹" if ready else "⬆ 继续上划进入..."
                tip_r = QRectF(cx - 85.0, card_r.top() - 32.0, 170.0, 24.0)
                painter.setBrush(QColor(255, 255, 255, 235) if ready else QColor(24, 24, 28, 220))
                painter.setPen(QPen(QColor(255, 255, 255, 120), 1.0))
                painter.drawRoundedRect(tip_r, 12, 12)
                painter.setPen(QColor("#000000") if ready else QColor("#e4e4e7"))
                painter.setFont(QFont("Microsoft YaHei UI", 9, QFont.Bold))
                painter.drawText(tip_r, Qt.AlignCenter, tip_txt)

            painter.restore()

    def _paint_cover_flow(self, painter: QPainter, items: list[dict]):
        """Level 2: 早期乔布斯 iTunes / iPod 经典 3D 透视 Cover Flow（左右各 4 张）"""
        w, h = self.width(), self.height()
        pos = self.photo_pos
        center_idx = int(round(pos))

        hero_h = self._cover_flow_hero_h()
        floor_y = self._cover_flow_floor_y()

        # 严格限制左右各 4 张！
        max_side = 4
        start_i = max(0, center_idx - max_side)
        end_i = min(len(items) - 1, center_idx + max_side)
        order = sorted(range(start_i, end_i + 1), key=lambda i: -abs(i - pos))

        fan_factor = 1.0
        drop_y = 0.0
        if self._trans_phase == "photo_fan_in":
            fan_factor = self._ease_out.valueForProgress(self._trans_progress)
        elif self._trans_phase == "exit_folder":
            t_ex = self._ease_out.valueForProgress(self._trans_progress)
            fan_factor = max(0.0, 1.0 - t_ex * 1.25)
            drop_y = t_ex * (h * 0.45)

        for i in order:
            item = items[i]
            fp = item["path"]
            diff = i - pos
            abs_d = abs(diff)
            sign = 1.0 if diff > 0 else (-1.0 if diff < 0 else 0.0)
            tilt = min(1.0, abs_d)
            is_hero = (i == center_idx)

            pix = self.thumb_cache.get(fp)
            aspect = (pix.width() / float(max(1, pix.height()))) if (pix and not pix.isNull()) else 1.5

            card_h = hero_h * (1.0 - 0.13 * min(1.0, abs_d / 2.5))
            card_w = min(hero_h * 1.45, max(hero_h * 0.62, card_h * aspect))

            if abs_d <= 1.0:
                offset_x = diff * (card_w * 0.64 + 48.0) * fan_factor
            else:
                offset_x = sign * ((card_w * 0.64 + 48.0) + (abs_d - 1.0) * 68.0) * fan_factor

            cx = w / 2.0 + offset_x
            lift = (self._flick_dy if is_hero else 0.0) + drop_y
            bot_y = floor_y + lift
            top_y = bot_y - card_h

            squeeze = 1.0 - 0.45 * tilt
            half_w = (card_w * squeeze) / 2.0
            persp_dy = card_h * 0.14 * tilt

            if diff < 0:
                tl = QPointF(cx - half_w, top_y - persp_dy * 0.4)
                tr = QPointF(cx + half_w, top_y + persp_dy)
                br = QPointF(cx + half_w, bot_y - persp_dy)
                bl = QPointF(cx - half_w, bot_y + persp_dy * 0.4)
            elif diff > 0:
                tl = QPointF(cx - half_w, top_y + persp_dy)
                tr = QPointF(cx + half_w, top_y - persp_dy * 0.4)
                br = QPointF(cx + half_w, bot_y + persp_dy * 0.4)
                bl = QPointF(cx - half_w, bot_y - persp_dy)
            else:
                tl = QPointF(cx - half_w, top_y)
                tr = QPointF(cx + half_w, top_y)
                br = QPointF(cx + half_w, bot_y)
                bl = QPointF(cx - half_w, bot_y)

            dest_poly = QPolygonF([tl, tr, br, bl])

            painter.save()
            if not is_hero and self._trans_phase in ("photo_fan_in", "exit_folder"):
                painter.setOpacity(fan_factor)
            elif is_hero and self._trans_phase == "exit_folder":
                painter.setOpacity(max(0.0, 1.0 - self._trans_progress))

            # 1. 地板镜面倒影
            if pix and not pix.isNull() and lift > -45.0:
                refl = self._get_reflection(fp, pix)
                if not refl.isNull():
                    rh = refl.height() * (card_h / float(max(1, pix.height())))
                    refl_poly = QPolygonF([bl, br, QPointF(br.x(), br.y() + rh), QPointF(bl.x(), bl.y() + rh)])
                    src_r = QPolygonF([
                        QPointF(0, 0), QPointF(refl.width(), 0),
                        QPointF(refl.width(), refl.height()), QPointF(0, refl.height())
                    ])
                    t_refl = QTransform()
                    if QTransform.quadToQuad(src_r, refl_poly, t_refl):
                        painter.save()
                        painter.setOpacity(0.55 * max(0.0, 1.0 - abs_d / 4.8) * (fan_factor if not is_hero else 1.0))
                        painter.setTransform(t_refl, True)
                        painter.drawPixmap(0, 0, refl)
                        painter.restore()

            # 2. 透视主体照片
            if pix and not pix.isNull():
                src_poly = QPolygonF([
                    QPointF(0, 0), QPointF(pix.width(), 0),
                    QPointF(pix.width(), pix.height()), QPointF(0, pix.height())
                ])
                t_mat = QTransform()
                if QTransform.quadToQuad(src_poly, dest_poly, t_mat):
                    painter.save()
                    painter.setTransform(t_mat, True)
                    painter.drawPixmap(0, 0, pix)
                    painter.restore()
            else:
                painter.setBrush(QColor("#111113"))
                painter.setPen(QColor("#27272a"))
                painter.drawPolygon(dest_poly)

            # 两侧景深微暗
            if abs_d > 0.1:
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(0, 0, 0, min(150, int(abs_d * 34))))
                painter.drawPolygon(dest_poly)

            # 极细果味银灰边框（彻底去蓝）
            painter.setBrush(Qt.NoBrush)
            edge_alpha = 95 if (is_hero and abs_d < 0.25) else 32
            painter.setPen(QPen(QColor(255, 255, 255, edge_alpha), 1.0))
            painter.drawPolygon(dest_poly)

            self._card_hit_rects.append((i, dest_poly.boundingRect()))

            # 上划 / 下滑手势引导提示
            if is_hero and abs(self._flick_dy) > 14.0 and self._trans_phase is None:
                if self._flick_dy < 0:
                    ready = self._flick_dy <= self._flick_up_threshold
                    tip_txt = "⬆ 松手进入大图验焦" if ready else "⬆ 继续上划进入大图..."
                    tip_r = QRectF(cx - 88.0, top_y - 34.0, 176.0, 24.0)
                elif self.folder_items:
                    ready = self._flick_dy >= self._flick_down_threshold
                    tip_txt = "⬇ 松手返回文件夹轴" if ready else "⬇ 继续下滑返回..."
                    tip_r = QRectF(cx - 88.0, top_y - 34.0, 176.0, 24.0)
                else:
                    tip_txt = ""
                    tip_r = QRectF()

                if tip_txt:
                    painter.setBrush(QColor(255, 255, 255, 235) if ready else QColor(24, 24, 28, 220))
                    painter.setPen(QPen(QColor(255, 255, 255, 120), 1.0))
                    painter.drawRoundedRect(tip_r, 12, 12)
                    painter.setPen(QColor("#000000") if ready else QColor("#e4e4e7"))
                    painter.setFont(QFont("Microsoft YaHei UI", 9, QFont.Bold))
                    painter.drawText(tip_r, Qt.AlignCenter, tip_txt)

            painter.restore()

    def _paint_prewarm_progress(self, painter: QPainter):
        w, h = self.width(), self.height()
        bw, bh = 380.0, 62.0
        bx, by = (w - bw) / 2.0, 22.0
        box_r = QRectF(bx, by, bw, bh)

        painter.save()
        painter.setBrush(QColor(14, 14, 18, 232))
        painter.setPen(QPen(QColor(255, 255, 255, 85), 1.0))
        painter.drawRoundedRect(box_r, 10, 10)

        pct = int(min(100, (self._batch_done / float(max(1, self._batch_total))) * 100))
        painter.setFont(QFont("Microsoft YaHei UI", 9, QFont.Bold))
        painter.setPen(QColor("#f4f4f5"))
        painter.drawText(
            QRectF(bx + 14, by + 8, bw - 28, 20),
            Qt.AlignCenter,
            f"正在生成全量高清缩略图: {self._batch_done} / {self._batch_total} ({pct}%)",
        )

        bar_r = QRectF(bx + 18, by + 36, bw - 36, 10.0)
        painter.setPen(QPen(QColor(255, 255, 255, 45), 1.0))
        painter.setBrush(QColor(28, 28, 34))
        painter.drawRoundedRect(bar_r, 5, 5)

        fill_w = max(0.0, (bar_r.width() - 2.0) * (self._batch_done / float(max(1, self._batch_total))))
        if fill_w > 0:
            fill_r = QRectF(bar_r.left() + 1.0, bar_r.top() + 1.0, fill_w, bar_r.height() - 2.0)
            fg = QLinearGradient(fill_r.left(), fill_r.top(), fill_r.left(), fill_r.bottom())
            fg.setColorAt(0.0, QColor(240, 240, 245))
            fg.setColorAt(1.0, QColor(145, 145, 155))
            painter.setPen(Qt.NoPen)
            painter.setBrush(QBrush(fg))
            painter.drawRoundedRect(fill_r, 4, 4)
        painter.restore()

    def _paint_scrubber(self, painter: QPainter, items: list[dict]):
        """底部苹果经典金属/石墨黑胶囊滑轨 (无蓝！)"""
        w, h = self.width(), self.height()
        n = len(items)
        pos = self._get_pos()
        cur_idx = max(0, min(n - 1, int(round(pos))))
        cur_item = items[cur_idx]

        # 滑块上方双行信息（纯白 + 银灰）
        painter.setFont(QFont("Microsoft YaHei UI", 11, QFont.Bold))
        painter.setPen(QColor("#ffffff"))
        painter.drawText(QRectF(20, h - 98.0, w - 40, 22), Qt.AlignCenter, cur_item["name"])

        sub_hint = "上划封面进入" if self.mode == "folders" else ("上划看大图 · 下划返回" if self.folder_items else "上划看大图")
        painter.setFont(QFont("Segoe UI", 9))
        painter.setPen(QColor("#a1a1aa"))
        painter.drawText(QRectF(20, h - 75.0, w - 40, 18), Qt.AlignCenter, f"{cur_item['date_str']}   ({cur_idx + 1} / {n})   ·   {sub_hint}")

        # 金属胶囊滑轨底座
        tr = self._scrubber_rect()
        r_rad = tr.height() / 2.0
        track_g = QLinearGradient(tr.left(), tr.top(), tr.left(), tr.bottom())
        track_g.setColorAt(0.0, QColor(22, 22, 26, 235))
        track_g.setColorAt(0.5, QColor(12, 12, 14, 245))
        track_g.setColorAt(1.0, QColor(34, 34, 40, 235))
        painter.setBrush(QBrush(track_g))
        painter.setPen(QPen(QColor(255, 255, 255, 70), 1.0))
        painter.drawRoundedRect(tr, r_rad, r_rad)

        # 左右 ◀ ▶ 微调端点
        painter.setFont(QFont("Segoe UI", 8, QFont.Bold))
        painter.setPen(QColor("#a1a1aa"))
        painter.drawText(QRectF(tr.left() + 4, tr.top(), 18, tr.height()), Qt.AlignCenter, "◀")
        painter.drawText(QRectF(tr.right() - 22, tr.top(), 18, tr.height()), Qt.AlignCenter, "▶")

        inner_l = tr.left() + 24.0
        inner_r = tr.right() - 24.0
        knob_w = 54.0
        knob_h = tr.height() - 6.0
        usable_w = max(10.0, (inner_r - inner_l) - knob_w)

        ratio = (pos / float(max(1, n - 1))) if n > 1 else 0.5
        knob_x = inner_l + ratio * usable_w
        knob_r = QRectF(knob_x, tr.top() + 3.0, knob_w, knob_h)

        # 石墨银光泽滑块按钮
        knob_g = QLinearGradient(knob_r.left(), knob_r.top(), knob_r.left(), knob_r.bottom())
        knob_g.setColorAt(0.0, QColor(125, 125, 134, 240))
        knob_g.setColorAt(0.45, QColor(62, 62, 70, 245))
        knob_g.setColorAt(0.55, QColor(36, 36, 42, 250))
        knob_g.setColorAt(1.0, QColor(78, 78, 86, 245))
        painter.setBrush(QBrush(knob_g))
        painter.setPen(QPen(QColor(255, 255, 255, 130), 1.0))
        painter.drawRoundedRect(knob_r, knob_h / 2.0, knob_h / 2.0)

    # --------------------------------------------------------------------------
    # 手势 / 滑块 / 滚轮 / 键盘输入
    # --------------------------------------------------------------------------
    def _scrub_to_x(self, x: float):
        items = self._cur_items()
        if len(items) <= 1:
            return
        tr = self._scrubber_rect()
        inner_l = tr.left() + 24.0
        inner_r = tr.right() - 24.0
        ratio = max(0.0, min(1.0, (x - inner_l) / max(1.0, inner_r - inner_l)))
        self._set_target(ratio * (len(items) - 1))

    def mousePressEvent(self, event: QMouseEvent):
        self.setFocus()
        if event.button() != Qt.LeftButton or self._trans_phase is not None:
            return
        pos = event.position()
        tr = self._scrubber_rect().adjusted(-8, -8, 8, 8)
        if tr.contains(pos):
            # 点左右小箭头直接步进一张
            if pos.x() < tr.left() + 32:
                self._set_target(float(int(round(self._get_target())) - 1))
                return
            if pos.x() > tr.right() - 32:
                self._set_target(float(int(round(self._get_target())) + 1))
                return
            self._drag_kind = "scrub"
            self._scrub_to_x(pos.x())
            event.accept()
            return

        if self._center_card_hit_rect().contains(pos):
            self._drag_kind = "flick"
            self._drag_start = pos
            self._drag_last = pos
            self._flick_dy = 0.0
            self._flick_target_dy = 0.0
            event.accept()
            return

        self._drag_kind = "swipe_h"
        self._drag_start = pos
        self._drag_last = pos
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent):
        if self._trans_phase is not None:
            return
        pos = event.position()
        if self._drag_kind == "scrub":
            self._scrub_to_x(pos.x())
            event.accept()
        elif self._drag_kind == "flick":
            dy = pos.y() - self._drag_start.y()
            dx = pos.x() - self._drag_last.x()
            self._drag_last = pos
            if abs(dy) > 8.0 or dy < 0:
                self._flick_dy = max(-150.0, min(130.0, dy))
                self._flick_target_dy = self._flick_dy
            if abs(dx) > 1.5 and abs(dy) < 28.0:
                self._set_target(self._get_target() - dx / 95.0)
            self.update()
            event.accept()
        elif self._drag_kind == "swipe_h":
            dy_total = pos.y() - self._drag_start.y()
            dx_total = pos.x() - self._drag_start.x()
            if abs(dy_total) > 18.0 and abs(dy_total) > abs(dx_total) * 1.2:
                self._drag_kind = "flick"
                self._flick_dy = max(-150.0, min(130.0, dy_total))
                self._flick_target_dy = self._flick_dy
                self.update()
                event.accept()
                return
            dx = pos.x() - self._drag_last.x()
            self._drag_last = pos
            self._set_target(self._get_target() - dx / 95.0)
            event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent):
        if event.button() != Qt.LeftButton:
            return
        kind = self._drag_kind
        self._drag_kind = None

        if kind == "flick":
            if self._flick_dy <= self._flick_up_threshold:
                cur_idx = int(round(self._get_target()))
                self._flick_dy = 0.0
                self._flick_target_dy = 0.0
                if self.mode == "folders":
                    self._start_enter_folder(cur_idx)
                elif 0 <= cur_idx < len(self.photo_paths):
                    self.sig_open_photo.emit(self.photo_paths[cur_idx], self.photo_paths)
                return
            elif self._flick_dy >= self._flick_down_threshold and self.mode == "photos" and self.folder_items:
                self._flick_dy = 0.0
                self._flick_target_dy = 0.0
                self._start_exit_folder()
                return

            self._flick_target_dy = 0.0
            if not self._anim_timer.isActive():
                self._anim_timer.start()

        # 单击任意缩略图（非拖拽）时，自动丝滑滚动聚焦过去
        if kind in ("flick", "swipe_h") and (event.position() - self._drag_start).manhattanLength() < 7.0:
            cur_center = int(round(self._get_target()))
            for idx, r in reversed(getattr(self, "_card_hit_rects", [])):
                if r.contains(event.position()):
                    if idx != cur_center:
                        self._set_target(float(idx))
                    event.accept()
                    return

        self._set_target(float(int(round(self._get_target()))))
        event.accept()

    def mouseDoubleClickEvent(self, event: QMouseEvent):
        if event.button() == Qt.LeftButton and self._center_card_hit_rect().contains(event.position()):
            cur_idx = int(round(self._get_target()))
            if self.mode == "folders":
                self._start_enter_folder(cur_idx)
            elif 0 <= cur_idx < len(self.photo_paths):
                self.sig_open_photo.emit(self.photo_paths[cur_idx], self.photo_paths)
            event.accept()

    def wheelEvent(self, event: QWheelEvent):
        delta = event.angleDelta().y() or event.angleDelta().x()
        if delta != 0:
            step = -1.0 if delta > 0 else 1.0
            self._set_target(float(int(round(self._get_target())) + step))
            event.accept()

    def keyPressEvent(self, event: QKeyEvent):
        k = event.key()
        if k in (Qt.Key_Left, Qt.Key_A):
            self._set_target(float(int(round(self._get_target())) - 1))
            event.accept()
        elif k in (Qt.Key_Right, Qt.Key_D):
            self._set_target(float(int(round(self._get_target())) + 1))
            event.accept()
        elif k in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Up):
            cur_idx = int(round(self._get_target()))
            if self.mode == "folders":
                self._start_enter_folder(cur_idx)
            elif 0 <= cur_idx < len(self.photo_paths):
                self.sig_open_photo.emit(self.photo_paths[cur_idx], self.photo_paths)
            event.accept()
        elif k in (Qt.Key_Backspace, Qt.Key_Escape, Qt.Key_Down) and self.mode == "photos" and self.folder_items:
            self._start_exit_folder()
            event.accept()
        else:
            super().keyPressEvent(event)