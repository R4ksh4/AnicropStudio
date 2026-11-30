# -*- coding: utf-8 -*-
"""
photo_classifier.py - Anicrop Studio 四段式超级混合分类引擎 (零 PyTorch 依赖)
流水线 (RTX 30系+ CUDA 旗舰模式):
  Pass 1: SCRFD-10G (人脸专用) -> 锁定 人像 / 多人
  Pass 2: ViT-B/16 ImageNet-1k FP16 (动物/飞鸟专用) -> 输出 飞鸟 / 猫 / 狗 / 动物 专精概率
  Pass 3: Swin-Food101 FP16 (美食专用) -> 输出 美食专精概率
  Pass 4: CLIP ViT-L/14 + YOLOv8n -> 提取全量语义与目标框置信度，与专用模型二次融合裁决
降级保底 (无 CUDA / 低配): 自动切回 YOLOv8n 轻量引擎
"""

import hashlib
import json
import os
import re
import subprocess
import traceback
import urllib.request
from pathlib import Path

import cv2
import numpy as np
from PySide6.QtCore import QThread, Signal
from cache_layout import get_meta_dir, get_thumbs_dir

VALID_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
RAW_IMAGE_EXTS = {".cr3", ".cr2", ".arw", ".nef", ".dng", ".orf", ".rw2"}

CLIP_CATEGORY_PROMPTS = [
    ("人像", [
        "a portrait photo of a real person or cosplayer",
        "a photograph of a human face",
    ]),
    ("美食/餐饮", [
        "a photo of cooked Chinese food, noodles, rice, or meat dish in a bowl",
        "a photo of pizza, hamburger, sandwich, or fried food on a plate",
        "a dining table with cooked food, snacks, and drinks",
    ]),
    ("摄影器材", [
        "a photo of studio lighting equipment, softbox, or light stand",
        "a photo of a camera lens or tripod on a table",
    ]),
    ("物品", [
        "a photo of a mechanical keyboard, mouse, laptop, or computer",
        "a photo of a smartphone or electronic gadget on a desk",
    ]),
    ("屏幕/截图", [
        "a photo of a glowing smartphone screen or computer monitor displaying an interface",
        "a photo of a computer monitor or TV displaying an anime game",
    ]),
    ("动物(猫)", [
        "a real photograph of a live cat or kitten",
    ]),
    ("动物(狗)", [
        "a real photograph of a live dog or puppy",
    ]),
    ("飞鸟", [
        "a clear photograph of a real bird, duck, or goose",
        "a wildlife photo of a bird flying or standing on water or tree",
    ]),
    ("风景", [
        "a scenic nature landscape photograph of mountains, sky, or sea",
        "a beautiful outdoor sunset, forest, or lake scenery",
    ]),
    ("夜景", [
        "a nighttime photo of burning sparklers, fireworks, or bright lights in the dark",
        "a nighttime photo of a glowing neon sign or illuminated shopfront",
    ]),
    ("建筑/街景", [
        "a photo of city architecture, modern buildings, or outdoor street view",
    ]),
    ("交通/街拍", [
        "a photo of a car, motorcycle, train, or vehicle on the road",
    ]),
    ("静物/其他", [
        "a photo of a paper document, QR code poster, or printed receipt",
        "a photo of rocks, stone texture, dirt ground, snow, or bare tree branches",
        "a photo of legs wearing socks on a bed, blanket, or plain wall and door",
    ]),
]

# ImageNet-1k 动物与飞鸟精确类别索引区间
_IMAGENET_BIRD_IDS = set(range(7, 25)) | set(range(80, 101)) | set(range(127, 147))
_IMAGENET_CAT_IDS = set(range(281, 294))
_IMAGENET_DOG_IDS = set(range(151, 269))
_IMAGENET_WILD_ANIMAL_IDS = (
    set(range(1, 7)) | set(range(25, 80)) | set(range(101, 127))
    | set(range(269, 281)) | set(range(294, 398))
)

_CLS_PERSON = {0}
_CLS_BIRD = {14}
_CLS_ANIMAL = {15, 16, 17, 18, 19, 20, 21, 22, 23}
_CLS_VEHICLE = {1, 2, 3, 4, 5, 6, 7, 8}
_CLS_FOOD_ITEMS = {46, 47, 48, 49, 50, 51, 52, 53, 54, 55}
_CLS_DINING_WARE = {39, 40, 41, 42, 43, 44, 45}
_CLS_ITEMS = {
    24: "背包", 25: "雨伞", 26: "手提包", 28: "旅行箱",
    67: "手机", 72: "屏幕/显示器", 73: "电脑/笔记本", 74: "鼠标",
    76: "键盘", 77: "手机", 84: "书本", 85: "时钟", 86: "花瓶"
}
_COCO_CN_NAMES = {
    0: "人像", 14: "飞鸟", 15: "猫", 16: "狗", 17: "马", 18: "羊", 19: "牛",
    20: "大象", 21: "熊", 22: "斑马", 23: "长颈鹿"
}


def load_class_cache(cache_dir: Path | None) -> dict[str, str]:
    if not cache_dir:
        return {}
    cf = get_meta_dir(cache_dir) / "ai_class_cache.json"
    if not cf.exists():
        return {}
    try:
        data = json.loads(cf.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        out: dict[str, str] = {}
        for fp, rec in data.items():
            if isinstance(rec, list) and len(rec) >= 2:
                try:
                    if os.path.exists(fp) and os.path.getmtime(fp) == rec[0]:
                        out[fp] = str(rec[1])
                except OSError:
                    pass
        return out
    except Exception:
        return {}


def save_class_cache(cache_dir: Path | None, full_records: dict[str, list]):
    if not cache_dir:
        return
    try:
        Path(cache_dir).mkdir(parents=True, exist_ok=True)
        cf = get_meta_dir(cache_dir) / "ai_class_cache.json"
        cf.write_text(json.dumps(full_records, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _should_show_item_detail() -> bool:
    try:
        from PySide6.QtCore import QSettings
        st = QSettings("AnicropGeeks", "AnicropStudio")
        return st.value("classify_show_item_detail", False, type=bool)
    except Exception:
        return False


def _download_file(urls: list[str], target_path: Path, min_bytes: int = 1024) -> bool:
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0"}
    tmp = target_path.with_suffix(target_path.suffix + ".tmp")
    for u in urls:
        try:
            print(f"⚡ [PhotoClassifier] 正在拉取模型 {target_path.name}:\n   -> {u}")
            req = urllib.request.Request(u, headers=headers)
            with urllib.request.urlopen(req, timeout=180) as resp, open(tmp, "wb") as f:
                while True:
                    buf = resp.read(256 * 1024)
                    if not buf:
                        break
                    f.write(buf)
            if tmp.exists() and tmp.stat().st_size >= min_bytes:
                os.replace(tmp, target_path)
                print(f"✅ [PhotoClassifier] {target_path.name} 就绪！")
                return True
        except Exception as e:
            print(f"⚠️ [PhotoClassifier] 下载异常 ({e})，切换备用源...")
            if tmp.exists():
                try:
                    tmp.unlink()
                except Exception:
                    pass
    return False


def _softmax(x: np.ndarray) -> np.ndarray:
    e = np.exp(x - np.max(x))
    return e / (np.sum(e) + 1e-8)


def _bytes_to_unicode() -> dict[int, str]:
    bs = list(range(ord("!"), ord("~") + 1)) + list(range(ord("¡"), ord("¬") + 1)) + list(range(ord("®"), ord("ÿ") + 1))
    cs = bs[:]
    n = 0
    for b in range(256):
        if b not in bs:
            bs.append(b)
            cs.append(256 + n)
            n += 1
    return dict(zip(bs, [chr(c) for c in cs]))


class _SimpleClipTokenizer:
    def __init__(self, vocab_path: Path, merges_path: Path):
        self.byte_encoder = _bytes_to_unicode()
        with open(vocab_path, "r", encoding="utf-8") as f:
            self.encoder = json.load(f)
        merges_lines = merges_path.read_text(encoding="utf-8").splitlines()
        merges = [tuple(line.split()) for line in merges_lines[1:] if line.strip() and len(line.split()) == 2]
        self.bpe_ranks = dict(zip(merges, range(len(merges))))
        self.cache = {"<|startoftext|>": "<|startoftext|>", "<|endoftext|>": "<|endoftext|>"}
        self.pat = re.compile(
            r"""<\|startoftext\|>|<\|endoftext\|>|'s|'t|'re|'ve|'m|'ll|'d|[a-zA-Z]+|[0-9]|[^\sa-zA-Z0-9]+""",
            re.IGNORECASE,
        )
        self.sot_id = self.encoder.get("<|startoftext|>", 49406)
        self.eot_id = self.encoder.get("<|endoftext|>", 49407)

    def _bpe(self, token: str) -> str:
        if token in self.cache:
            return self.cache[token]
        word = tuple(token[:-1]) + (token[-1] + "</w>",)
        pairs = set((word[i], word[i + 1]) for i in range(len(word) - 1))
        if not pairs:
            return token + "</w>"
        while True:
            bigram = min(pairs, key=lambda pair: self.bpe_ranks.get(pair, float("inf")))
            if bigram not in self.bpe_ranks:
                break
            first, second = bigram
            new_word = []
            i = 0
            while i < len(word):
                try:
                    j = word.index(first, i)
                    new_word.extend(word[i:j])
                    i = j
                except ValueError:
                    new_word.extend(word[i:])
                    break
                if word[i] == first and i < len(word) - 1 and word[i + 1] == second:
                    new_word.append(first + second)
                    i += 2
                else:
                    new_word.append(word[i])
                    i += 1
            word = tuple(new_word)
            if len(word) == 1:
                break
            pairs = set((word[i], word[i + 1]) for i in range(len(word) - 1))
        res = " ".join(word)
        self.cache[token] = res
        return res

    def encode_batch(self, texts: list[str], context_len: int = 77) -> tuple[np.ndarray, np.ndarray]:
        ids_mat = np.zeros((len(texts), context_len), dtype=np.int64)
        mask_mat = np.zeros((len(texts), context_len), dtype=np.int64)
        for row_i, text in enumerate(texts):
            clean = re.sub(r"\s+", " ", text).strip().lower()
            bpe_tokens = [self.sot_id]
            for token in self.pat.findall(clean):
                enc = "".join(self.byte_encoder[b] for b in token.encode("utf-8"))
                for bpe_t in self._bpe(enc).split(" "):
                    if bpe_t in self.encoder:
                        bpe_tokens.append(self.encoder[bpe_t])
            bpe_tokens = bpe_tokens[:context_len - 1] + [self.eot_id]
            n = len(bpe_tokens)
            ids_mat[row_i, :n] = bpe_tokens
            mask_mat[row_i, :n] = 1
        return ids_mat, mask_mat


def detect_high_end_gpu() -> tuple[bool, str]:
    try:
        import onnxruntime as ort
        if "CUDAExecutionProvider" not in ort.get_available_providers():
            return False, "未检测到 CUDAExecutionProvider"
        si = None
        if os.name == "nt":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            startupinfo=si,
            timeout=3,
        ).decode("utf-8", errors="ignore").strip()
        for line in out.splitlines():
            parts = [x.strip() for x in line.split(",")]
            if len(parts) >= 2:
                gpu_name = parts[0].upper()
                vram_mb = int(float(parts[1])) if parts[1].isdigit() else 0
                is_rtx_30_plus = any(tag in gpu_name for tag in ("RTX 30", "RTX 40", "RTX 50", "RTX A", "A100", "L40", "H100"))
                if is_rtx_30_plus or vram_mb >= 6000:
                    return True, f"{parts[0]} ({vram_mb} MB)"
        return False, out or "非 30 系以上高性能显卡"
    except Exception as e:
        return False, str(e)


class PhotoClassifier:
    _engine_mode = None          # "super_hybrid" 或 "yolo"
    _clip_vision_sess = None
    _clip_text_embeds = None
    _clip_cat_names = []
    _animal_sess = None          # ViT-B/16 ImageNet-1k 动物/飞鸟专用模型
    _food_sess = None            # Swin-Food101 美食专用模型
    _yolo_sess = None

    # --------------------------------------------------------------------------
    # 模型加载器 (按需加载并驻留 GPU)
    # --------------------------------------------------------------------------
    @classmethod
    def _load_ort_gpu(cls, model_path: Path):
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.log_severity_level = 3
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        opts.intra_op_num_threads = min(6, os.cpu_count() or 4)
        return ort.InferenceSession(str(model_path), sess_options=opts, providers=["CUDAExecutionProvider", "CPUExecutionProvider"])

    @classmethod
    def _ensure_super_hybrid(cls) -> bool:
        assets_dir = Path(__file__).resolve().parent / "assets"
        assets_dir.mkdir(parents=True, exist_ok=True)

        # 1. CLIP ViT-L/14
        if cls._clip_vision_sess is None or cls._clip_text_embeds is None:
            vision_path = assets_dir / "clip_l14_vision_fp16.onnx"
            embeds_path = assets_dir / "clip_l14_text_embeds.npz"
            prompt_sig = hashlib.md5((json.dumps(CLIP_CATEGORY_PROMPTS, ensure_ascii=False) + "_v4_balanced").encode("utf-8")).hexdigest()

            if not vision_path.exists() or vision_path.stat().st_size < 400 * 1024 * 1024:
                if not _download_file(
                    [
                        "https://hf-mirror.com/Xenova/clip-vit-large-patch14/resolve/main/onnx/vision_model_fp16.onnx",
                        "https://huggingface.co/Xenova/clip-vit-large-patch14/resolve/main/onnx/vision_model_fp16.onnx",
                    ],
                    vision_path, min_bytes=400 * 1024 * 1024
                ):
                    return False

            need_bake = True
            if embeds_path.exists():
                try:
                    npz = np.load(str(embeds_path))
                    if str(npz["sig"]) == prompt_sig:
                        cls._clip_cat_names = [str(x) for x in npz["names"]]
                        cls._clip_text_embeds = npz["embeds"].astype(np.float32)
                        need_bake = False
                except Exception:
                    pass

            if need_bake:
                text_path = assets_dir / "clip_l14_text.onnx"
                vocab_path = assets_dir / "clip_l14_vocab.json"
                merges_path = assets_dir / "clip_l14_merges.txt"
                if not vocab_path.exists():
                    if not _download_file(
                        ["https://hf-mirror.com/Xenova/clip-vit-large-patch14/resolve/main/vocab.json",
                         "https://huggingface.co/Xenova/clip-vit-large-patch14/resolve/main/vocab.json"],
                        vocab_path, min_bytes=50000
                    ):
                        return False
                if not merges_path.exists():
                    if not _download_file(
                        ["https://hf-mirror.com/Xenova/clip-vit-large-patch14/resolve/main/merges.txt",
                         "https://huggingface.co/Xenova/clip-vit-large-patch14/resolve/main/merges.txt"],
                        merges_path, min_bytes=50000
                    ):
                        return False
                if not text_path.exists() or text_path.stat().st_size < 100 * 1024 * 1024:
                    if not _download_file(
                        ["https://hf-mirror.com/Xenova/clip-vit-large-patch14/resolve/main/onnx/text_model.onnx",
                         "https://huggingface.co/Xenova/clip-vit-large-patch14/resolve/main/onnx/text_model.onnx"],
                        text_path, min_bytes=100 * 1024 * 1024
                    ):
                        return False

                import onnxruntime as ort
                tok = _SimpleClipTokenizer(vocab_path, merges_path)
                opts_t = ort.SessionOptions()
                opts_t.log_severity_level = 3
                text_sess = ort.InferenceSession(str(text_path), sess_options=opts_t, providers=["CPUExecutionProvider"])
                in_names = [inp.name for inp in text_sess.get_inputs()]
                out_names = [o.name for o in text_sess.get_outputs()]
                out_idx = out_names.index("text_embeds") if "text_embeds" in out_names else 0
                cat_names, cat_vecs = [], []
                for cname, plist in CLIP_CATEGORY_PROMPTS:
                    ids, mask = tok.encode_batch(plist, context_len=77)
                    feed = {"input_ids": ids}
                    if "attention_mask" in in_names:
                        feed["attention_mask"] = mask
                    emb = text_sess.run([out_names[out_idx]], feed)[0].astype(np.float32)
                    emb /= (np.linalg.norm(emb, axis=-1, keepdims=True) + 1e-8)
                    for row_vec in emb:
                        cat_names.append(cname)
                        cat_vecs.append(row_vec)
                cls._clip_cat_names = cat_names
                cls._clip_text_embeds = np.stack(cat_vecs, axis=0).astype(np.float32)
                np.savez(str(embeds_path), sig=prompt_sig, names=np.array(cat_names), embeds=cls._clip_text_embeds)
                del text_sess

            cls._clip_vision_sess = cls._load_ort_gpu(vision_path)

        # 2. 专用动物/飞鸟模型: ViT-B/16 ImageNet-1k FP16 (~170MB)
        if cls._animal_sess is None:
            animal_path = assets_dir / "vit_b16_imagenet_fp16.onnx"
            if not animal_path.exists() or animal_path.stat().st_size < 100 * 1024 * 1024:
                _download_file(
                    [
                        "https://hf-mirror.com/Xenova/vit-base-patch16-224/resolve/main/onnx/model_fp16.onnx",
                        "https://huggingface.co/Xenova/vit-base-patch16-224/resolve/main/onnx/model_fp16.onnx",
                    ],
                    animal_path, min_bytes=100 * 1024 * 1024
                )
            if animal_path.exists():
                cls._animal_sess = cls._load_ort_gpu(animal_path)

        # 3. 专用美食模型: Swin-Food101 FP16 (~177MB)
        if cls._food_sess is None:
            food_path = assets_dir / "swin_food101_fp16.onnx"
            if not food_path.exists() or food_path.stat().st_size < 100 * 1024 * 1024:
                _download_file(
                    [
                        "https://hf-mirror.com/onnx-community/swin-finetuned-food101-ONNX/resolve/main/onnx/model_fp16.onnx",
                        "https://huggingface.co/onnx-community/swin-finetuned-food101-ONNX/resolve/main/onnx/model_fp16.onnx",
                    ],
                    food_path, min_bytes=100 * 1024 * 1024
                )
            if food_path.exists():
                cls._food_sess = cls._load_ort_gpu(food_path)

        # 4. 顺手确保 YOLOv8n 也加载好
        cls._ensure_yolo(prefer_gpu=True)
        print("🚀 [PhotoClassifier] 四段式超级混合引擎 (SCRFD + ViT动物 + Swin美食 + CLIP_L14 + YOLO) 全部点火就绪！")
        return True

    # --------------------------------------------------------------------------
    # Pass 1: SCRFD-10G 人像专用
    # --------------------------------------------------------------------------
    @classmethod
    def _count_subject_faces(cls, bgr: np.ndarray) -> tuple[int, float]:
        try:
            from focus_inspector import FocusInspector
            orig_h, orig_w = bgr.shape[:2]
            scale = 640.0 / max(orig_w, orig_h)
            gw, gh = max(32, int(orig_w * scale)), max(32, int(orig_h * scale))
            pad_w, pad_h = (gw + 31) // 32 * 32, (gh + 31) // 32 * 32
            pad_img = np.zeros((pad_h, pad_w, 3), dtype=np.uint8)
            pad_img[:gh, :gw] = cv2.resize(bgr, (gw, gh))

            faces = FocusInspector._detect_faces_on_chip(pad_img)
            valid = [f for f in faces if f.get("score", 0.0) >= 0.55]
            if not valid:
                return 0, 0.0
            img_area_scaled = float(gw * gh)
            max_face_area = max((f["box"][2] * f["box"][3]) for f in valid)
            max_face_ratio = max_face_area / img_area_scaled
            main_faces = [f for f in valid if (f["box"][2] * f["box"][3]) >= max_face_area * 0.25]
            return len(main_faces), max_face_ratio
        except Exception:
            return 0, 0.0

    # --------------------------------------------------------------------------
    # Pass 2: ViT-B/16 ImageNet 动物与飞鸟专精探测
    # --------------------------------------------------------------------------
    @classmethod
    def _run_animal_specialist(cls, rgb_224: np.ndarray) -> tuple[float, float, float, float]:
        """返回: (bird_prob, cat_prob, dog_prob, wild_animal_prob)，仅当 Top-3 真实命中才计分"""
        if cls._animal_sess is None:
            return 0.0, 0.0, 0.0, 0.0
        try:
            arr = (rgb_224.astype(np.float32) / 255.0 - 0.5) / 0.5
            blob = np.transpose(arr, (2, 0, 1))[np.newaxis, :, :, :]
            inp = cls._animal_sess.get_inputs()[0]
            if "float16" in str(inp.type).lower():
                blob = blob.astype(np.float16)
            logits = cls._animal_sess.run(None, {inp.name: blob})[0][0].astype(np.float32)
            probs = _softmax(logits)

            top3 = set(int(x) for x in np.argsort(probs)[-3:])
            bird_p = float(np.sum(probs[list(_IMAGENET_BIRD_IDS)])) if (top3 & _IMAGENET_BIRD_IDS) else 0.0
            cat_p = float(np.sum(probs[list(_IMAGENET_CAT_IDS)])) if (top3 & _IMAGENET_CAT_IDS) else 0.0
            dog_p = float(np.sum(probs[list(_IMAGENET_DOG_IDS)])) if (top3 & _IMAGENET_DOG_IDS) else 0.0
            wild_p = float(np.sum(probs[list(_IMAGENET_WILD_ANIMAL_IDS)])) if (top3 & _IMAGENET_WILD_ANIMAL_IDS) else 0.0
            return bird_p, cat_p, dog_p, wild_p
        except Exception:
            return 0.0, 0.0, 0.0, 0.0

    # --------------------------------------------------------------------------
    # Pass 3: Swin-Food101 美食专精探测
    # --------------------------------------------------------------------------
    @classmethod
    def _run_food_specialist(cls, rgb_224: np.ndarray) -> float:
        """返回 Food-101 最高菜品置信度 (0.0~1.0)"""
        if cls._food_sess is None:
            return 0.0
        try:
            arr = rgb_224.astype(np.float32) / 255.0
            mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
            std = np.array([0.229, 0.224, 0.225], dtype=np.float32)
            arr = (arr - mean) / std
            blob = np.transpose(arr, (2, 0, 1))[np.newaxis, :, :, :]
            inp = cls._food_sess.get_inputs()[0]
            if "float16" in str(inp.type).lower():
                blob = blob.astype(np.float16)
            logits = cls._food_sess.run(None, {inp.name: blob})[0][0].astype(np.float32)
            probs = _softmax(logits)
            # Top-1 峰值 + Top-3 集中度：真食物概率极其尖锐，非食物分布分散
            top3_sum = float(np.sum(np.sort(probs)[-3:]))
            top1 = float(np.max(probs))
            return 0.65 * top1 + 0.35 * top3_sum
        except Exception:
            return 0.0

    # --------------------------------------------------------------------------
    # Pass 4 辅助: YOLOv8n 全量置信度读取
    # --------------------------------------------------------------------------
    @classmethod
    def _ensure_yolo(cls, prefer_gpu: bool = False):
        if cls._yolo_sess is None:
            import onnxruntime as ort
            assets_dir = Path(__file__).resolve().parent / "assets"
            assets_dir.mkdir(parents=True, exist_ok=True)
            model_path = assets_dir / "yolov8n.onnx"
            if not model_path.exists() or model_path.stat().st_size < 5 * 1024 * 1024:
                _download_file(
                    ["https://hf-mirror.com/SpotLab/YOLOv8Detection/resolve/main/yolov8n.onnx",
                     "https://huggingface.co/SpotLab/YOLOv8Detection/resolve/main/yolov8n.onnx"],
                    model_path, min_bytes=5 * 1024 * 1024
                )
            opts = ort.SessionOptions()
            opts.log_severity_level = 3
            opts.intra_op_num_threads = min(6, os.cpu_count() or 4)
            provs = ["CUDAExecutionProvider", "CPUExecutionProvider"] if prefer_gpu else ["CPUExecutionProvider"]
            try:
                cls._yolo_sess = ort.InferenceSession(str(model_path), sess_options=opts, providers=provs)
            except Exception:
                cls._yolo_sess = ort.InferenceSession(str(model_path), sess_options=opts, providers=["CPUExecutionProvider"])
        return cls._yolo_sess

    @classmethod
    def _run_yolo_signals(cls, bgr: np.ndarray) -> dict:
        sig = {
            "person_area": 0.0,
            "bird_conf": 0.0,
            "cat_conf": 0.0,
            "dog_conf": 0.0,
            "wild_conf": 0.0,
            "food_conf": 0.0,
            "dining_conf": 0.0,
            "item_name": "",
            "item_conf": 0.0,
            "vehicle_conf": 0.0,
        }
        try:
            session = cls._ensure_yolo()
            orig_h, orig_w = bgr.shape[:2]
            img_area = float(orig_w * orig_h)
            input_size = 640
            scale = min(input_size / float(orig_w), input_size / float(orig_h))
            nw, nh = max(1, int(orig_w * scale)), max(1, int(orig_h * scale))
            canvas = np.full((input_size, input_size, 3), 114, dtype=np.uint8)
            px, py = (input_size - nw) // 2, (input_size - nh) // 2
            canvas[py:py + nh, px:px + nw] = cv2.resize(bgr, (nw, nh), interpolation=cv2.INTER_LINEAR)

            blob = cv2.dnn.blobFromImage(canvas, 1.0 / 255.0, (input_size, input_size), swapRB=True)
            preds = np.squeeze(session.run(None, {session.get_inputs()[0].name: blob})[0]).T
            max_scores = np.max(preds[:, 4:], axis=1)
            valid_mask = max_scores >= 0.20
            if not np.any(valid_mask):
                return sig

            vp = preds[valid_mask]
            vs = max_scores[valid_mask]
            vc = np.argmax(vp[:, 4:], axis=1)
            boxes, confs, cids = [], [], []
            for row, sc, cid in zip(vp, vs, vc):
                boxes.append([
                    int((row[0] - row[2] / 2.0 - px) / scale),
                    int((row[1] - row[3] / 2.0 - py) / scale),
                    int(row[2] / scale),
                    int(row[3] / scale),
                ])
                confs.append(float(sc))
                cids.append(int(cid))

            for idx in np.array(cv2.dnn.NMSBoxes(boxes, confs, 0.20, 0.45)).flatten():
                cid, conf = cids[idx], confs[idx]
                ar = (max(1, boxes[idx][2]) * max(1, boxes[idx][3])) / img_area
                if cid in _CLS_PERSON and conf >= 0.40 and ar > 0.04:
                    sig["person_area"] += ar
                elif cid in _CLS_BIRD and ar > 0.005:
                    sig["bird_conf"] = max(sig["bird_conf"], conf)
                elif cid == 15 and ar > 0.015:
                    sig["cat_conf"] = max(sig["cat_conf"], conf)
                elif cid == 16 and ar > 0.015:
                    sig["dog_conf"] = max(sig["dog_conf"], conf)
                elif cid in _CLS_ANIMAL and ar > 0.015:
                    sig["wild_conf"] = max(sig["wild_conf"], conf)
                elif cid in _CLS_FOOD_ITEMS and ar > 0.015:
                    sig["food_conf"] = max(sig["food_conf"], conf)
                elif cid in _CLS_DINING_WARE and ar > 0.02:
                    sig["dining_conf"] = max(sig["dining_conf"], conf)
                elif cid in _CLS_ITEMS and not (cid == 28 and conf < 0.48) and ar > 0.03:
                    if conf > sig["item_conf"]:
                        sig["item_conf"] = conf
                        sig["item_name"] = _CLS_ITEMS[cid]
                elif cid in _CLS_VEHICLE and ar > 0.05:
                    sig["vehicle_conf"] = max(sig["vehicle_conf"], conf)
        except Exception:
            pass
        return sig

    # --------------------------------------------------------------------------
    # 四段式超级混合总裁决
    # --------------------------------------------------------------------------
    @classmethod
    def _classify_super_hybrid(cls, bgr: np.ndarray, debug: bool = False) -> str:
        rgb_224 = cv2.resize(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB), (224, 224), interpolation=cv2.INTER_CUBIC)

        # === Pass 1: SCRFD-10G 过人像 ===
        face_cnt, max_face_ratio = cls._count_subject_faces(bgr)

        # === Pass 2: ViT-B/16 ImageNet 动物/飞鸟专用 ===
        sp_bird, sp_cat, sp_dog, sp_wild = cls._run_animal_specialist(rgb_224)

        # === Pass 3: Swin-Food101 美食专用 ===
        sp_food = cls._run_food_specialist(rgb_224)

        # === Pass 4: 全量 CLIP ViT-L/14 + YOLOv8n ===
        arr = rgb_224.astype(np.float32) / 255.0
        mean = np.array([0.48145466, 0.4578275, 0.40821073], dtype=np.float32)
        std = np.array([0.26862954, 0.26130258, 0.27577711], dtype=np.float32)
        blob = np.transpose((arr - mean) / std, (2, 0, 1))[np.newaxis, :, :, :]
        inp = cls._clip_vision_sess.get_inputs()[0]
        if "float16" in str(inp.type).lower():
            blob = blob.astype(np.float16)
        out_names = [o.name for o in cls._clip_vision_sess.get_outputs()]
        out_name = "image_embeds" if "image_embeds" in out_names else out_names[0]
        img_emb = cls._clip_vision_sess.run([out_name], {inp.name: blob})[0][0].astype(np.float32)
        img_emb /= (np.linalg.norm(img_emb) + 1e-8)

        sims = cls._clip_text_embeds @ img_emb
        cat_max_sim = {}
        for cname, sv in zip(cls._clip_cat_names, sims):
            sv_f = float(sv)
            if cname not in cat_max_sim or sv_f > cat_max_sim[cname]:
                cat_max_sim[cname] = sv_f

        best_clip_cat = max(cat_max_sim, key=cat_max_sim.get)
        best_clip_sim = cat_max_sim[best_clip_cat]

        ysig = cls._run_yolo_signals(bgr)

        # 归一化 CLIP 对各特殊类别的置信度 (0.15~0.28 -> 0.0~1.0)
        def _clip_norm(cname: str) -> float:
            return float(np.clip((cat_max_sim.get(cname, 0.0) - 0.15) / 0.12, 0.0, 1.0))

        # 特殊品类【二次融合加权置信度】：专用模型 + CLIP + YOLO 三核交叉验算
        bird_fused = 0.48 * sp_bird + 0.30 * _clip_norm("飞鸟") + 0.22 * ysig["bird_conf"]
        cat_fused = 0.45 * sp_cat + 0.30 * _clip_norm("动物(猫)") + 0.25 * ysig["cat_conf"]
        dog_fused = 0.45 * sp_dog + 0.30 * _clip_norm("动物(狗)") + 0.25 * ysig["dog_conf"]
        wild_fused = 0.55 * sp_wild + 0.45 * ysig["wild_conf"]
        food_fused = 0.45 * sp_food + 0.30 * _clip_norm("美食/餐饮") + 0.25 * max(ysig["food_conf"], ysig["dining_conf"] * 0.85)

        if debug:
            print(f"  [Pass1 SCRFD] faces={face_cnt}, max_ratio={max_face_ratio:.4f}")
            print(f"  [Pass2 AnimalSpec] bird={sp_bird:.3f}, cat={sp_cat:.3f}, dog={sp_dog:.3f}, wild={sp_wild:.3f}")
            print(f"  [Pass3 FoodSpec]   food101={sp_food:.3f}")
            print(f"  [Pass4 CLIP]       top={best_clip_cat} ({best_clip_sim:.3f}) | food_sim={cat_max_sim.get('美食/餐饮',0):.3f}")
            print(f"  [Pass4 YOLO]       bird={ysig['bird_conf']:.2f}, cat={ysig['cat_conf']:.2f}, food={ysig['food_conf']:.2f}, ware={ysig['dining_conf']:.2f}")
            print(f"  [Fused]            bird={bird_fused:.3f}, cat={cat_fused:.3f}, dog={dog_fused:.3f}, food={food_fused:.3f}")

        # 1. 人像 / 多人 (SCRFD 主导，防屏幕游戏/大动物抢脸)
        if face_cnt >= 2 and max_face_ratio >= 0.0025:
            if not (best_clip_cat == "屏幕/截图" and best_clip_sim >= 0.22):
                return "多人"
        if face_cnt == 1 and max_face_ratio >= 0.0025:
            if best_clip_cat == "屏幕/截图" and best_clip_sim >= 0.22:
                return "屏幕/截图"
            if cat_fused >= 0.50:
                return "动物(猫)"
            if dog_fused >= 0.50:
                return "动物(狗)"
            if food_fused >= 0.52 and max_face_ratio < 0.005:
                return "美食/餐饮"
            return "人像"

        # 2. 动物 / 飞鸟 (严格交叉验证，拉高飞鸟与动物门槛防误杀)
        if bird_fused >= 0.58 or (sp_bird >= 0.60 and cat_max_sim.get("飞鸟", 0.0) >= 0.20) or ysig["bird_conf"] >= 0.48:
            return "飞鸟"
        if cat_fused >= 0.56 or (sp_cat >= 0.65 and cat_max_sim.get("动物(猫)", 0.0) >= 0.20) or ysig["cat_conf"] >= 0.48:
            return "动物(猫)"
        if dog_fused >= 0.56 or (sp_dog >= 0.65 and cat_max_sim.get("动物(狗)", 0.0) >= 0.20) or ysig["dog_conf"] >= 0.48:
            return "动物(狗)"
        if (wild_fused >= 0.62 or ysig["wild_conf"] >= 0.52) and food_fused < 0.42:
            return "动物"

        # 3. 美食 / 餐饮 (Swin-Food101 + CLIP + YOLO 三路融合：真餐盘 100% 进，白丝体重秤吧唧进不来)
        if food_fused >= 0.42 or ysig["food_conf"] >= 0.35 or (sp_food >= 0.68 and cat_max_sim.get("美食/餐饮", 0.0) >= 0.17):
            return "美食/餐饮"

        # 4. 背影人像 (无正脸时，需 CLIP + YOLO 躯干双认证)
        if best_clip_cat == "人像" and best_clip_sim >= 0.21 and ysig["person_area"] >= 0.15:
            return "人像"

        # 5. 其余类别由全量 CLIP + YOLO 裁决
        if best_clip_cat == "物品":
            if best_clip_sim >= 0.21 or ysig["item_conf"] >= 0.35:
                if _should_show_item_detail() and ysig["item_name"]:
                    return f"物品({ysig['item_name']})"
                return "物品"
            return "静物/其他"

        if best_clip_cat == "摄影器材":
            return "摄影器材" if _should_show_item_detail() else "物品"

        if best_clip_cat in ("动物(猫)", "动物(狗)", "飞鸟", "美食/餐饮"):
            # 前面融合裁决没过线的边缘误检，全部安全退回 静物/其他
            return "静物/其他"

        if best_clip_sim < 0.165:
            return "静物/其他"

        return best_clip_cat

    # --------------------------------------------------------------------------
    # 保底降级引擎 (YOLOv8n + 场景特征)
    # --------------------------------------------------------------------------
    @classmethod
    def _classify_scene_cv(cls, bgr: np.ndarray) -> str:
        small = cv2.resize(bgr, (160, 120), interpolation=cv2.INTER_AREA)
        hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
        h_ch, s_ch, v_ch = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
        if float(np.mean(v_ch)) < 60.0 and float(np.mean(v_ch > 215)) > 0.015:
            return "夜景"
        top_hsv = hsv[:40, :, :]
        top_blue = float(np.mean((top_hsv[:, :, 0] >= 90) & (top_hsv[:, :, 0] <= 130) & (top_hsv[:, :, 1] > 40) & (top_hsv[:, :, 2] > 90)))
        green = float(np.mean((h_ch >= 32) & (h_ch <= 85) & (s_ch > 45) & (v_ch > 40)))
        if top_blue > 0.30 or green > 0.32:
            return "风景"
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        gx = np.abs(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3))
        gy = np.abs(cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3))
        if float(np.mean((gx > 60) | (gy > 60))) > 0.25 and float(np.std(v_ch)) > 50.0 and float(np.mean(s_ch)) > 25.0:
            return "建筑/街景"
        return "静物/其他"

    @classmethod
    def _classify_yolo_fallback(cls, bgr: np.ndarray) -> str:
        face_cnt, max_face_ratio = cls._count_subject_faces(bgr)
        ysig = cls._run_yolo_signals(bgr)
        if face_cnt >= 2 and max_face_ratio >= 0.0025:
            return "多人"
        if face_cnt == 1 and max_face_ratio >= 0.0025:
            return "人像"
        if ysig["bird_conf"] >= 0.25:
            return "飞鸟"
        if ysig["cat_conf"] >= 0.25:
            return "动物(猫)"
        if ysig["dog_conf"] >= 0.25:
            return "动物(狗)"
        if ysig["wild_conf"] >= 0.25:
            return "动物"
        if ysig["food_conf"] >= 0.22 or ysig["dining_conf"] >= 0.28:
            return "美食/餐饮"
        if ysig["item_conf"] >= 0.28:
            return f"物品({ysig['item_name']})" if _should_show_item_detail() else "物品"
        if ysig["vehicle_conf"] >= 0.30:
            return "交通/街拍"
        return cls._classify_scene_cv(bgr)

    @classmethod
    def classify_bgr(cls, bgr: np.ndarray, debug: bool = False) -> str:
        if bgr is None or bgr.size == 0:
            return "未知"

        if cls._engine_mode is None:
            has_gpu, gpu_desc = detect_high_end_gpu()
            if has_gpu:
                try:
                    if cls._ensure_super_hybrid():
                        cls._engine_mode = "super_hybrid"
                    else:
                        cls._engine_mode = "yolo"
                except Exception as e:
                    print(f"⚠️ [PhotoClassifier] 超级混合引擎初始化失败 ({e})，自动降级为 YOLOv8n")
                    cls._engine_mode = "yolo"
            else:
                print(f"🛡️ [PhotoClassifier] 未命中高性能 CUDA ({gpu_desc})，启用 YOLOv8n 轻量引擎保流畅")
                cls._engine_mode = "yolo"

        if cls._engine_mode == "super_hybrid":
            return cls._classify_super_hybrid(bgr, debug=debug)
        return cls._classify_yolo_fallback(bgr)


class ClassifyWorker(QThread):
    sig_item_done = Signal(str, str)
    sig_progress = Signal(int, int)
    sig_finished = Signal(dict)

    def __init__(self, photo_paths: list[str], cache_dir: Path | None):
        super().__init__()
        self.photo_paths = list(photo_paths)
        self.cache_dir = cache_dir
        self._canceled = False

    def cancel(self):
        self._canceled = True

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
                        scale = 640.0 / max(h, w)
                        bgr = cv2.resize(bgr, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
                    return bgr
            except Exception:
                pass

        if ext in RAW_IMAGE_EXTS:
            try:
                from album import extract_raw_embedded_jpeg
                buf = extract_raw_embedded_jpeg(fp, light=True)
                if buf:
                    arr = np.frombuffer(buf, dtype=np.uint8)
                    bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                    if bgr is not None and bgr.size > 0:
                        h, w = bgr.shape[:2]
                        if max(h, w) > 640:
                            scale = 640.0 / max(h, w)
                            bgr = cv2.resize(bgr, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
                        return bgr
            except Exception:
                pass

        return None

    @staticmethod
    def _norm_pair_key(fp: str) -> tuple[str, str]:
        p = Path(fp)
        low = p.stem.lower()
        if low.startswith(("img_", "_mg_", "dsc0", "_dsc")):
            low = low[4:]
        return (str(p.parent), low)

    def run(self):
        total = len(self.photo_paths)
        raw_cache = {}
        if self.cache_dir is not None:
            cf = get_meta_dir(self.cache_dir) / "ai_class_cache.json"
            if cf.exists():
                try:
                    raw_cache = json.loads(cf.read_text(encoding="utf-8"))
                    if not isinstance(raw_cache, dict):
                        raw_cache = {}
                except Exception:
                    raw_cache = {}

        # 按 (目录, 归一化编号) 合并 JPG + RAW，确保同一张照片只跑一遍推理
        groups: dict[tuple[str, str], list[str]] = {}
        for fp in self.photo_paths:
            key = self._norm_pair_key(fp)
            groups.setdefault(key, []).append(fp)

        results: dict[str, str] = {}
        done_cnt = 0

        for _key, members in groups.items():
            if self._canceled:
                return

            # 优先选 JPG 作为推理代表（解码最快且命中缩略图缓存）
            members_sorted = sorted(members, key=lambda x: 0 if Path(x).suffix.lower() in VALID_IMAGE_EXTS else 1)

            # 检查同组内是否已有有效缓存
            cat = None
            for fp in members_sorted:
                try:
                    mt = os.path.getmtime(fp)
                except OSError:
                    continue
                rec = raw_cache.get(fp)
                if isinstance(rec, list) and len(rec) >= 2 and rec[0] == mt and rec[1] != "未知":
                    cat = str(rec[1])
                    break

            # 缓存未命中：只用代表文件跑一次四段式模型
            if cat is None:
                rep_fp = members_sorted[0]
                bgr = self._load_bgr_fast(rep_fp)
                try:
                    cat = PhotoClassifier.classify_bgr(bgr) if bgr is not None else "未知"
                except Exception as e:
                    print(f"❌ [PhotoClassifier] 识别异常: {e}")
                    traceback.print_exc()
                    cat = "未知"

            # 将同一份结果同步写回同组全部成员 (JPG + CR3/ARW)
            for fp in members_sorted:
                try:
                    mt = os.path.getmtime(fp)
                    raw_cache[fp] = [mt, cat]
                except OSError:
                    pass
                results[fp] = cat
                self.sig_item_done.emit(fp, cat)
                done_cnt += 1
                if done_cnt % 10 == 0 or done_cnt == total:
                    self.sig_progress.emit(done_cnt, total)

        if not self._canceled:
            save_class_cache(self.cache_dir, raw_cache)
            self.sig_finished.emit(results)


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        print('用法: python photo_classifier.py "你的照片路径.jpg"')
        sys.exit(0)

    test_path = sys.argv[1]
    arr = np.fromfile(test_path, dtype=np.uint8)
    mat = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if mat is None:
        print("❌ 图片读取失败")
        sys.exit(1)

    has_gpu, desc = detect_high_end_gpu()
    print(f"🖥️ 硬件探测: has_high_end_gpu={has_gpu} | {desc}")
    cat = PhotoClassifier.classify_bgr(mat, debug=True)
    print(f"🎉 最终四段融合判定 ({PhotoClassifier._engine_mode}): 【{cat}】")