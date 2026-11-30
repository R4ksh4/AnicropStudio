# -*- coding: utf-8 -*-
"""
face_cluster.py - Anicrop Studio 高精度人脸识别与人物聚类引擎 (时序阻断 + 同框排斥 + 防串人版)
"""

import hashlib
import json
import os
import re
import traceback
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from PySide6.QtCore import QThread, Signal
from cache_layout import get_avatars_dir, get_thumbs_dir

VALID_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
RAW_IMAGE_EXTS = {".cr3", ".cr2", ".arw", ".nef", ".dng", ".orf", ".rw2"}

# 独立角色至少需要的照片数；少于此数量的角色簇统一归入“其他”。
MIN_CHARACTER_PHOTO_COUNT = 10

_ARCFACE_DST = np.array([
    [38.2946, 51.6963],
    [73.5318, 51.5014],
    [56.0252, 71.7366],
    [41.5493, 92.3655],
    [70.7299, 92.2041],
], dtype=np.float32)


def _download_arcface(target_path: Path) -> bool:
    urls = [
        "https://modelscope.cn/api/v1/models/cunkai/ComfyUI_Notebook/repo?Revision=master&FilePath=buffalo_l/w600k_r50.onnx",
        "https://hf-mirror.com/lithiumice/insightface/resolve/main/models/buffalo_l/w600k_r50.onnx",
        "https://huggingface.co/lithiumice/insightface/resolve/main/models/buffalo_l/w600k_r50.onnx",
    ]
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0"}
    tmp = target_path.with_suffix(".onnx.tmp")
    for u in urls:
        try:
            print(f"⚡ [FaceCluster] 正在下载 ArcFace 人脸识别模型 w600k_r50.onnx (~166MB):\n   -> {u}")
            req = urllib.request.Request(u, headers=headers)
            with urllib.request.urlopen(req, timeout=180) as resp, open(tmp, "wb") as f:
                while True:
                    buf = resp.read(256 * 1024)
                    if not buf:
                        break
                    f.write(buf)
            if tmp.exists() and tmp.stat().st_size > 100 * 1024 * 1024:
                os.replace(tmp, target_path)
                print("✅ [FaceCluster] w600k_r50.onnx 下载校验通过！")
                return True
        except Exception as e:
            print(f"⚠️ [FaceCluster] 下载异常 ({e})，切换备用源...")
            if tmp.exists():
                try:
                    tmp.unlink()
                except Exception:
                    pass
    return False


def _get_photo_ts(fp: str) -> float:
    """提取照片真实拍摄时间戳，用于时空流连续性判定"""
    p = Path(fp)
    try:
        with open(p, "rb") as f:
            head = f.read(131072)
        m = re.search(
            rb'(?:DateTimeOriginal|CreateDate)[=>"\s]{1,4}(\d{4})[-:](\d{2})[-:](\d{2})[T ](\d{2}):(\d{2}):(\d{2})',
            head,
        )
        if not m:
            m = re.search(rb'(\d{4}):(\d{2}):(\d{2}) (\d{2}):(\d{2}):(\d{2})', head)
        if m:
            y, mo, d, hh, mm, ss = (int(x) for x in m.groups())
            return datetime(y, mo, d, hh, mm, ss).timestamp()
    except Exception:
        pass
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def _get_dynamic_threshold(dt_sec: float) -> float:
    """
    时序动态阻断门槛算法:
    - 0 ~ 12 分钟 (同场次连续拍摄): 门槛 = 0.50
    - 12 ~ 40 分钟 (转场过渡区): 线性自适应爬升 0.50 -> 0.63
    - > 40 分钟 (跨场次偶遇同角色不同妹子): 锁死 0.63 严苛高门槛，同款假发美瞳直接斩断！
    """
    if dt_sec <= 720.0:
        return 0.50
    elif dt_sec <= 2400.0:
        ratio = (dt_sec - 720.0) / (2400.0 - 720.0)
        return 0.50 + 0.13 * ratio
    else:
        return 0.63


class FaceRecognizer:
    _rec_session = None

    @classmethod
    def _get_rec_session(cls):
        if cls._rec_session is None:
            import onnxruntime as ort
            assets_dir = Path(__file__).resolve().parent / "assets"
            assets_dir.mkdir(parents=True, exist_ok=True)
            model_path = assets_dir / "w600k_r50.onnx"

            if not model_path.exists() or model_path.stat().st_size < 100 * 1024 * 1024:
                if not _download_arcface(model_path):
                    raise RuntimeError(f"无法下载 w600k_r50.onnx，请手动放入: {model_path}")

            opts = ort.SessionOptions()
            opts.log_severity_level = 3
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            opts.intra_op_num_threads = min(8, os.cpu_count() or 4)

            try:
                cls._rec_session = ort.InferenceSession(
                    str(model_path), sess_options=opts, providers=["CUDAExecutionProvider", "CPUExecutionProvider"]
                )
            except Exception:
                cls._rec_session = ort.InferenceSession(
                    str(model_path), sess_options=opts, providers=["CPUExecutionProvider"]
                )
            print(f"🚀 [FaceCluster] ArcFace 识别引擎就绪！执行端: 【{cls._rec_session.get_providers()[0]}】")
        return cls._rec_session

    @classmethod
    def extract_faces(cls, bgr: np.ndarray) -> list[dict]:
        """SCRFD-10G 严格筛主角人脸 + 5点对齐 + ArcFace 批量提取特征"""
        if bgr is None or bgr.size == 0:
            return []
        from focus_inspector import FocusInspector

        orig_h, orig_w = bgr.shape[:2]
        scale = 640.0 / max(orig_w, orig_h)
        gw, gh = max(32, int(orig_w * scale)), max(32, int(orig_h * scale))
        pad_w, pad_h = (gw + 31) // 32 * 32, (gh + 31) // 32 * 32
        resized = cv2.resize(bgr, (gw, gh), interpolation=cv2.INTER_LINEAR)
        pad_img = np.zeros((pad_h, pad_w, 3), dtype=np.uint8)
        pad_img[:gh, :gw] = resized

        faces = FocusInspector._detect_faces_on_chip(pad_img)
        if not faces:
            return []

        # 严格过滤：SCRFD 置信度 >= 0.65 且含完整 5 点关键点
        valid = [f for f in faces if f.get("score", 0.0) >= 0.65 and f.get("kps") and len(f["kps"]) == 5]
        if not valid:
            return []

        max_area = max(f["box"][2] * f["box"][3] for f in valid)
        img_area_sc = float(gw * gh)
        # 彻底干掉路人：人脸面积必须 >= 0.45% 全图 且 >= 最大脸的 28%
        valid = [
            f for f in valid
            if (f["box"][2] * f["box"][3]) >= max_area * 0.28
            and (f["box"][2] * f["box"][3]) / img_area_sc >= 0.0045
        ]
        if not valid:
            return []

        aligned_list = []
        meta_list = []
        for f in valid:
            kps_orig = np.array([(px / scale, py / scale) for (px, py) in f["kps"]], dtype=np.float32)
            M, _ = cv2.estimateAffinePartial2D(kps_orig, _ARCFACE_DST, method=cv2.LMEDS)
            if M is None:
                continue
            aligned = cv2.warpAffine(bgr, M, (112, 112), borderValue=0.0)
            bx, by, bw, bh = f["box"]
            ox, oy, ow, oh = bx / scale, by / scale, bw / scale, bh / scale
            pad_x, pad_y = ow * 0.22, oh * 0.22
            x1 = max(0, int(ox - pad_x))
            y1 = max(0, int(oy - pad_y))
            x2 = min(orig_w, int(ox + ow + pad_x))
            y2 = min(orig_h, int(oy + oh + pad_y))
            crop = bgr[y1:y2, x1:x2]
            avatar = cv2.resize(crop, (96, 96), interpolation=cv2.INTER_AREA) if crop.size > 0 else cv2.resize(aligned, (96, 96))

            aligned_list.append(aligned)
            meta_list.append({
                "area": (ow * oh) / float(orig_w * orig_h),
                "score": float(f["score"]),
                "avatar_bgr": avatar,
            })

        if not aligned_list:
            return []

        rec_sess = cls._get_rec_session()
        in_info = rec_sess.get_inputs()[0]
        in_name = in_info.name
        is_dynamic_batch = not isinstance(in_info.shape[0], int) or in_info.shape[0] != 1

        embs = []
        if is_dynamic_batch and len(aligned_list) > 1:
            blobs = cv2.dnn.blobFromImages(aligned_list, 1.0 / 127.5, (112, 112), (127.5, 127.5, 127.5), swapRB=True)
            out_batch = rec_sess.run(None, {in_name: blobs})[0].astype(np.float32)
            for row in out_batch:
                embs.append(row)
        else:
            for al in aligned_list:
                blob = cv2.dnn.blobFromImage(al, 1.0 / 127.5, (112, 112), (127.5, 127.5, 127.5), swapRB=True)
                embs.append(rec_sess.run(None, {in_name: blob})[0][0].astype(np.float32))

        out_list = []
        for emb, meta in zip(embs, meta_list):
            norm = float(np.linalg.norm(emb))
            if norm < 1e-6:
                continue
            meta["emb"] = emb / norm
            out_list.append(meta)
        return out_list


def load_face_cache(cache_dir: Path | None) -> dict:
    empty = {"clusters": [], "photo_people": {}}
    if not cache_dir:
        return empty
    cf = get_avatars_dir(cache_dir) / "ai_face_cache.json"
    if not cf.exists():
        return empty
    try:
        data = json.loads(cf.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "clusters" in data and "photo_people" in data:
            return data
    except Exception:
        pass
    return empty


def save_face_cache(cache_dir: Path | None, data: dict):
    if not cache_dir:
        return
    try:
        Path(cache_dir).mkdir(parents=True, exist_ok=True)
        cf = get_avatars_dir(cache_dir) / "ai_face_cache.json"
        cf.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def get_photo_group_key(fp: str) -> tuple[str, str]:
    """同一目录、同一照片编号的 JPG/RAW 视为同一张照片。"""
    p = Path(fp)
    low = p.stem.lower()
    if low.startswith(("img_", "_mg_", "dsc0", "_dsc")):
        low = low[4:]
    return (str(p.parent), low)


class FaceClusterWorker(QThread):
    sig_progress = Signal(int, int)
    sig_finished = Signal(dict)

    def __init__(self, photo_paths: list[str], cache_dir: Path | None):
        super().__init__()
        self.photo_paths = list(photo_paths)
        self.cache_dir = cache_dir
        self._canceled = False

    def cancel(self):
        self._canceled = True

    @staticmethod
    def _norm_pair_key(fp: str) -> tuple[str, str]:
        return get_photo_group_key(fp)

    def _count_unique_photos(self, photo_paths) -> int:
        return len({self._norm_pair_key(fp) for fp in photo_paths})

    def _load_bgr_fast(self, fp: str) -> np.ndarray | None:
        if self.cache_dir is not None:
            try:
                mt = os.path.getmtime(fp)
                ck = hashlib.md5(f"{fp}_{mt}".encode("utf-8")).hexdigest()
                cf = get_thumbs_dir(self.cache_dir) / f"{ck}.jpg"
                if cf.exists():
                    arr = np.fromfile(str(cf), dtype=np.uint8)
                    bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                    if bgr is not None and bgr.size > 0:
                        return bgr
            except Exception:
                pass

        ext = Path(fp).suffix.lower()
        if ext in VALID_IMAGE_EXTS:
            try:
                arr = np.fromfile(fp, dtype=np.uint8)
                bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                if bgr is not None and bgr.size > 0:
                    h, w = bgr.shape[:2]
                    if max(h, w) > 640:
                        sc = 640.0 / max(h, w)
                        bgr = cv2.resize(bgr, (int(w * sc), int(h * sc)), interpolation=cv2.INTER_LINEAR)
                    return bgr
            except Exception:
                pass
        elif ext in RAW_IMAGE_EXTS:
            try:
                from album import extract_raw_embedded_jpeg
                buf = extract_raw_embedded_jpeg(fp, light=True)
                if buf:
                    arr = np.frombuffer(buf, dtype=np.uint8)
                    bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                    if bgr is not None and bgr.size > 0:
                        h, w = bgr.shape[:2]
                        if max(h, w) > 640:
                            sc = 640.0 / max(h, w)
                            bgr = cv2.resize(bgr, (int(w * sc), int(h * sc)), interpolation=cv2.INTER_LINEAR)
                        return bgr
            except Exception:
                pass
        return None

    def _load_emb_cache(self) -> dict:
        if not self.cache_dir:
            return {}
        ef = get_avatars_dir(self.cache_dir) / "ai_face_embs_v3.json"
        if not ef.exists():
            return {}
        try:
            d = json.loads(ef.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _save_emb_cache(self, emb_cache: dict):
        if not self.cache_dir:
            return
        try:
            ef = get_avatars_dir(self.cache_dir) / "ai_face_embs_v3.json"
            ef.write_text(json.dumps(emb_cache, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def run(self):
        old_cache = load_face_cache(self.cache_dir)
        old_names = {c["id"]: c["name"] for c in old_cache.get("clusters", []) if "id" in c and "name" in c}
        emb_cache = self._load_emb_cache()

        groups: dict[tuple[str, str], list[str]] = {}
        for fp in self.photo_paths:
            groups.setdefault(self._norm_pair_key(fp), []).append(fp)

        group_items = []
        for _key, members in groups.items():
            members_sorted = sorted(members, key=lambda x: 0 if Path(x).suffix.lower() in VALID_IMAGE_EXTS else 1)
            group_items.append(members_sorted)

        total_groups = len(group_items)
        all_face_records = []
        avatar_dir = (get_avatars_dir(self.cache_dir) / "face_avatars") if self.cache_dir else (Path(__file__).resolve().parent / ".cache" / "face_avatars")
        avatar_dir.mkdir(parents=True, exist_ok=True)

        need_infer = []
        done_cnt = 0
        for members_sorted in group_items:
            if self._canceled:
                return
            rep_fp = members_sorted[0]
            try:
                mt = os.path.getmtime(rep_fp)
            except OSError:
                done_cnt += 1
                continue

            rec = emb_cache.get(rep_fp)
            if isinstance(rec, dict) and rec.get("mtime") == mt and "ts" in rec:
                ts = float(rec["ts"])
                for f in rec.get("faces", []):
                    all_face_records.append({
                        "members": members_sorted,
                        "ts": ts,
                        "emb": np.array(f["emb"], dtype=np.float32),
                        "area": float(f["area"]),
                        "score": float(f["score"]),
                        "avatar_path": f.get("avatar_path", ""),
                    })
                done_cnt += 1
            else:
                need_infer.append((rep_fp, mt, members_sorted))

        if done_cnt > 0:
            self.sig_progress.emit(done_cnt, total_groups)

        if need_infer:
            with ThreadPoolExecutor(max_workers=4) as io_pool:
                for (rep_fp, mt, members_sorted), bgr in zip(need_infer, io_pool.map(self._load_bgr_fast, [x[0] for x in need_infer])):
                    if self._canceled:
                        return
                    cached_faces = []
                    ts = _get_photo_ts(rep_fp)
                    if bgr is not None:
                        try:
                            faces = FaceRecognizer.extract_faces(bgr)
                            for f_idx, f in enumerate(faces):
                                fh = hashlib.md5(f"{rep_fp}_{f_idx}".encode("utf-8")).hexdigest()[:12]
                                tmp_av = avatar_dir / f"raw_{fh}.jpg"
                                ok, buf = cv2.imencode(".jpg", f["avatar_bgr"], [int(cv2.IMWRITE_JPEG_QUALITY), 85])
                                if ok:
                                    tmp_av.write_bytes(buf.tobytes())
                                av_str = str(tmp_av) if ok else ""
                                all_face_records.append({
                                    "members": members_sorted,
                                    "ts": ts,
                                    "emb": f["emb"],
                                    "area": f["area"],
                                    "score": f["score"],
                                    "avatar_path": av_str,
                                })
                                cached_faces.append({
                                    "emb": [round(float(v), 4) for v in f["emb"]],
                                    "area": round(f["area"], 5),
                                    "score": round(f["score"], 3),
                                    "avatar_path": av_str,
                                })
                        except Exception as e:
                            print(f"❌ [FaceCluster] 提取人脸失败 {rep_fp}: {e}")
                            traceback.print_exc()

                    emb_cache[rep_fp] = {"mtime": mt, "ts": ts, "faces": cached_faces}
                    done_cnt += 1
                    if done_cnt % 10 == 0 or done_cnt == total_groups:
                        self.sig_progress.emit(done_cnt, total_groups)

            self._save_emb_cache(emb_cache)

        if self._canceled:
            return

        # 优先拿最高清、最大面积的真脸作为建堆 Seed (骨骼特征最稳)
        all_face_records.sort(key=lambda r: r["area"] * r["score"], reverse=True)
        clusters_internal = []
        # cluster 结构: {"centroid": ndarray, "seed_emb": ndarray, "core_cnt": int, "avatar_path": str, "photos": set[str], "timestamps": list[float]}

        for rec in all_face_records:
            emb = rec["emb"]
            rec_ts = rec["ts"]
            best_cid = -1
            best_margin = -1.0

            for cid, cl in enumerate(clusters_internal):
                # 铁律 1: 同一张照片里检出的两个人脸，绝对禁止合并为同一人！
                if any(p in cl["photos"] for p in rec["members"]):
                    continue

                # 铁律 2: 动态时序阻断 (同场次 12min 内 0.50，跨场次 >40min 暴力拉升至 0.63)
                min_dt = min(abs(rec_ts - t) for t in cl["timestamps"]) if cl["timestamps"] else 0.0
                req_thresh = _get_dynamic_threshold(min_dt)

                sim_centroid = float(np.dot(cl["centroid"], emb))
                sim_seed = float(np.dot(cl["seed_emb"], emb))
                # 铁律 3: 种子锚点防多米诺漂移 (0.65 质心 + 0.35 初始高清脸)
                effective_sim = 0.65 * sim_centroid + 0.35 * sim_seed

                margin = effective_sim - req_thresh
                if margin >= 0.0 and margin > best_margin:
                    best_margin = margin
                    best_cid = cid

            if best_cid >= 0:
                cl = clusters_internal[best_cid]
                cl["photos"].update(rec["members"])
                cl["timestamps"].append(rec_ts)
                # 仅在同场次高纯度正脸下才允许微调质心，防止远距离不同照片拉偏质心
                min_dt = min(abs(rec_ts - t) for t in cl["timestamps"])
                if effective_sim >= 0.56 and min_dt <= 720.0:
                    n_prev = cl["core_cnt"]
                    new_c = (cl["centroid"] * n_prev + emb)
                    new_c /= (np.linalg.norm(new_c) + 1e-8)
                    cl["centroid"] = new_c
                    cl["core_cnt"] += 1
            else:
                clusters_internal.append({
                    "centroid": emb.copy(),
                    "seed_emb": emb.copy(),
                    "core_cnt": 1,
                    "avatar_path": rec["avatar_path"],
                    "photos": set(rec["members"]),
                    "timestamps": [rec_ts],
                })

        main_clusters = [
            c for c in clusters_internal
            if self._count_unique_photos(c["photos"]) >= MIN_CHARACTER_PHOTO_COUNT
        ]
        minor_clusters = [
            c for c in clusters_internal
            if self._count_unique_photos(c["photos"]) < MIN_CHARACTER_PHOTO_COUNT
        ]
        main_clusters.sort(key=lambda c: self._count_unique_photos(c["photos"]), reverse=True)

        clusters_out = []
        photo_people: dict[str, list[str]] = {}
        for idx, cl in enumerate(main_clusters, 1):
            pid = f"person_{idx}"
            pname = old_names.get(pid, f"人物 {idx}")
            clusters_out.append({
                "id": pid,
                "name": pname,
                "avatar_path": cl["avatar_path"],
                "count": self._count_unique_photos(cl["photos"]),
            })
            for fp in cl["photos"]:
                photo_people.setdefault(fp, []).append(pid)

        # 碎片单张 + 路人 + 无人脸照片统筹归入“其他”
        other_photos = set()
        for cl in minor_clusters:
            other_photos.update(cl["photos"])
        for fp in self.photo_paths:
            if fp not in photo_people:
                other_photos.add(fp)

        if other_photos:
            pid = "person_others"
            other_av = minor_clusters[0]["avatar_path"] if minor_clusters else ""
            clusters_out.append({
                "id": pid,
                "name": old_names.get(pid, "其他"),
                "avatar_path": other_av,
                "count": self._count_unique_photos(other_photos),
            })
            for fp in other_photos:
                photo_people.setdefault(fp, []).append(pid)

        out_data = {"clusters": clusters_out, "photo_people": photo_people}
        save_face_cache(self.cache_dir, out_data)
        self.sig_finished.emit(out_data)