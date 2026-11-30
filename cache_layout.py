# -*- coding: utf-8 -*-
"""
cache_layout.py - Anicrop Studio 三分缓存目录结构管理器
结构:
  .cache/<文件夹名>/
    ├── .source_meta       (源目录路径标记)
    ├── thumbs/            (缩略图缓存 *.jpg)
    ├── avatars/           (人脸聚类缓存 ai_face_cache.json / ai_face_embs_v3.json / face_avatars/)
    └── meta/              (其他元数据 gps_cache.json / ratings_cache.json / ai_class_cache.json)
"""

import json
import os
import shutil
from pathlib import Path

_AVATAR_FILES = {"ai_face_cache.json", "ai_face_embs_v3.json"}
_META_FILES = {"gps_cache.json", "ratings_cache.json", "ai_class_cache.json"}


def get_thumbs_dir(cache_dir: Path | str) -> Path:
    d = Path(cache_dir) / "thumbs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_avatars_dir(cache_dir: Path | str) -> Path:
    d = Path(cache_dir) / "avatars"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_meta_dir(cache_dir: Path | str) -> Path:
    d = Path(cache_dir) / "meta"
    d.mkdir(parents=True, exist_ok=True)
    return d


def migrate_legacy_cache(cache_dir: Path | str):
    """无痛自动迁移老版本平铺缓存到 thumbs / avatars / meta 三个子目录"""
    root = Path(cache_dir)
    if not root.exists() or not root.is_dir():
        return

    thumbs_dir = None
    avatars_dir = None
    meta_dir = None

    try:
        entries = list(root.iterdir())
    except Exception:
        return

    moved_avatars_folder = False
    old_face_av = root / "face_avatars"
    if old_face_av.exists() and old_face_av.is_dir():
        avatars_dir = get_avatars_dir(root)
        dst_face_av = avatars_dir / "face_avatars"
        if not dst_face_av.exists():
            try:
                shutil.move(str(old_face_av), str(dst_face_av))
                moved_avatars_folder = True
            except Exception:
                pass

    for item in entries:
        name = item.name
        if name in (".source_meta", "thumbs", "avatars", "meta", "face_avatars"):
            continue
        try:
            if item.is_file():
                low = name.lower()
                if low.endswith(".jpg"):
                    if thumbs_dir is None:
                        thumbs_dir = get_thumbs_dir(root)
                    dst = thumbs_dir / name
                    if not dst.exists():
                        os.replace(item, dst)
                elif name in _AVATAR_FILES:
                    if avatars_dir is None:
                        avatars_dir = get_avatars_dir(root)
                    dst = avatars_dir / name
                    if not dst.exists():
                        os.replace(item, dst)
                elif name in _META_FILES:
                    if meta_dir is None:
                        meta_dir = get_meta_dir(root)
                    dst = meta_dir / name
                    if not dst.exists():
                        os.replace(item, dst)
        except Exception:
            pass

    if moved_avatars_folder and avatars_dir is not None:
        old_seg = f"{os.sep}face_avatars{os.sep}"
        new_seg = f"{os.sep}avatars{os.sep}face_avatars{os.sep}"
        for fn in _AVATAR_FILES:
            jf = avatars_dir / fn
            if jf.exists():
                try:
                    txt = jf.read_text(encoding="utf-8")
                    if old_seg in txt and new_seg not in txt:
                        jf.write_text(txt.replace(old_seg, new_seg), encoding="utf-8")
                    old_fwd = "/face_avatars/"
                    new_fwd = "/avatars/face_avatars/"
                    if old_fwd in txt and new_fwd not in txt:
                        jf.write_text(txt.replace(old_fwd, new_fwd), encoding="utf-8")
                except Exception:
                    pass


def scan_cache_breakdown(cache_root: Path) -> dict:
    """分类统计 .cache 下 thumbs / avatars / meta / other 各自占用的字节数与文件数"""
    stats = {
        "thumbs": [0, 0],
        "avatars": [0, 0],
        "meta": [0, 0],
        "other": [0, 0],
    }
    if not cache_root.exists():
        return stats

    try:
        for dirpath, _dirnames, filenames in os.walk(cache_root):
            rel = Path(dirpath).relative_to(cache_root)
            parts = rel.parts
            if len(parts) >= 2 and parts[1] in ("thumbs", "avatars", "meta"):
                bucket = parts[1]
            else:
                bucket = "other"

            for fn in filenames:
                fp = os.path.join(dirpath, fn)
                try:
                    sz = os.path.getsize(fp)
                    if bucket == "other":
                        low = fn.lower()
                        if low.endswith(".jpg") and "face_avatars" not in parts:
                            b = "thumbs"
                        elif fn in _AVATAR_FILES or "face_avatars" in parts:
                            b = "avatars"
                        elif fn in _META_FILES:
                            b = "meta"
                        else:
                            b = "other"
                    else:
                        b = bucket
                    stats[b][0] += sz
                    stats[b][1] += 1
                except OSError:
                    pass
    except Exception:
        pass
    return stats


def clear_cache_bucket(cache_root: Path, bucket: str) -> tuple[int, int]:
    """按类别精准清理缓存: bucket in ('thumbs', 'avatars', 'meta', 'all')"""
    deleted, failed = 0, 0
    if not cache_root.exists():
        return 0, 0

    if bucket == "all":
        for child in cache_root.iterdir():
            try:
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=False)
                else:
                    child.unlink()
                deleted += 1
            except Exception:
                failed += 1
        return deleted, failed

    for folder in cache_root.iterdir():
        if not folder.is_dir():
            continue
        target_sub = folder / bucket
        if target_sub.exists() and target_sub.is_dir():
            try:
                shutil.rmtree(target_sub, ignore_errors=False)
                deleted += 1
            except Exception:
                failed += 1

        # 顺手清理未迁移的老平铺残余
        for item in list(folder.iterdir()):
            if not item.is_file():
                continue
            hit = (
                (bucket == "thumbs" and item.suffix.lower() == ".jpg")
                or (bucket == "avatars" and item.name in _AVATAR_FILES)
                or (bucket == "meta" and item.name in _META_FILES)
            )
            if hit:
                try:
                    item.unlink()
                    deleted += 1
                except Exception:
                    failed += 1

        if bucket == "avatars":
            old_av = folder / "face_avatars"
            if old_av.exists() and old_av.is_dir():
                try:
                    shutil.rmtree(old_av, ignore_errors=False)
                    deleted += 1
                except Exception:
                    failed += 1

    return deleted, failed