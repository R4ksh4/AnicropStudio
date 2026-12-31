# -*- coding: utf-8 -*-
"""
lens_badge.py - Anicrop Studio 镜头官方血统徽章识别器（零依赖，EXIF & 水印共用）
仅采信 LensModel 字符串，不碰易被副厂冒充的 LensType 数字 ID。
"""

import html
import re


# 尼康 F 口金圈核心主力白名单（EXIF 不含 Gold Ring 字符）
_NIKON_GOLD_PATTERNS = [
    re.compile(p, re.IGNORECASE) for p in (
        r"\b14-24\s*mm\s*f/?2\.8\b",
        r"\b24-70\s*mm\s*f/?2\.8\b",
        r"\b70-200\s*mm\s*f/?2\.8\b",
        r"\b28-70\s*mm\s*f/?2\.8\b",
        r"\b17-35\s*mm\s*f/?2\.8\b",
        r"\b200-400\s*mm\s*f/?4\b",
        r"\b120-300\s*mm\s*f/?2\.8\b",
        r"\b16-35\s*mm\s*f/?4\b",
        r"\b24-120\s*mm\s*f/?4\b",
        r"\b70-200\s*mm\s*f/?4\b",
        r"\b14\s*mm\s*f/?2\.8\b",
        r"\b24\s*mm\s*f/?1\.4\b",
        r"\b28\s*mm\s*f/?1\.4\b",
        r"\b35\s*mm\s*f/?1\.4\b",
        r"\b58\s*mm\s*f/?1\.4\b",
        r"\b85\s*mm\s*f/?1\.4\b",
        r"\b105\s*mm\s*f/?1\.4\b",
        r"\b200\s*mm\s*f/?2\b",
        r"\b300\s*mm\s*f/?2\.8\b",
        r"\b400\s*mm\s*f/?2\.8\b",
        r"\b500\s*mm\s*f/?4\b",
        r"\b600\s*mm\s*f/?4\b",
    )
]

# 富士 XF 红标（Red Badge）白名单
_FUJI_RED_BADGE_PATTERNS = [
    re.compile(p, re.IGNORECASE) for p in (
        r"\b(XF)\s*8-16\s*mm\s*F?\s*2\.8\b",
        r"\b(XF)\s*16-55\s*mm\s*F?\s*2\.8\b",
        r"\b(XF)\s*50-140\s*mm\s*F?\s*2\.8\b",
        r"\b(XF)\s*100-400\s*mm\s*F?\s*4\.5-5\.6\b",
        r"\b(XF)\s*150-600\s*mm\s*F?\s*5\.6-8\b",
        r"\b(XF)\s*200\s*mm\s*F?\s*2\b",
    )
]

_RE_LEICA_WORD = re.compile(r"\b(LEICA)\b", re.IGNORECASE)
_RE_LEICA_LINE = re.compile(
    r"\b(NOCTILUX|APO-SUMMICRON|APO-SUMMILUX|SUMMILUX|SUMMICRON|SUMMARIT|SUPER-ELMAR|ELMARIT|ELMAR)\b",
    re.IGNORECASE,
)
_RE_SIGMA_ART = re.compile(r"(?:\|\s*|\s)(Art)\b|(?:\|\s*)(A)(?=\s|$|\d)", re.IGNORECASE)
_RE_SONY_GM = re.compile(r"\b(GM|G\s*Master)\b", re.IGNORECASE)
_RE_SONY_SEL_GM = re.compile(r"SEL\w*(GM)2?\b", re.IGNORECASE)
_RE_SONY_G = re.compile(r"(?<=\s)(G)(?=\s|$|OSS)", re.IGNORECASE)
_RE_SONY_SEL_G = re.compile(r"SEL\w*F\d+(G)\b", re.IGNORECASE)
_RE_NIKON_Z_S = re.compile(
    r"(?:f\s*/\s*\d+(?:\.\d+)?(?:\s*-\s*\d+(?:\.\d+)?)?(?:\s+(?:VR|MC|Micro|DX|PZ))*)\s+(S)(?=\s|$)",
    re.IGNORECASE,
)
_RE_CANON_L = re.compile(
    r"(?:f\s*/?\s*\d+(?:\.\d+)?(?:\s*-\s*\d+(?:\.\d+)?)?\s*)(L)(?=\s|$|[0-9])",
    re.IGNORECASE,
)


def detect_lens_badge(lens_str: str) -> dict | None:
    """
    识别镜头官方等级标识。
    返回字典或 None:
      {
        "kind": str,
        "label": str,
        "color_dark_bg": str,
        "color_light_bg": str,
        "ring_dot": bool,         # True 时无独立标志字母，绘制空心小色环
        "boxed": bool,            # True 时绘制极简微框（Sigma Art）
        "span": (start, end) | None,
      }
    """
    s = str(lens_str or "").strip()
    if not s or s in ("--", "未知镜头"):
        return None
    up = s.upper()

    # 1. Leica 徕卡红标（兼容松下 Leica DG）
    m = _RE_LEICA_WORD.search(s) or _RE_LEICA_LINE.search(s)
    if m:
        return {
            "kind": "leica",
            "label": "Leica",
            "color_dark_bg": "#DC2626",
            "color_light_bg": "#DC2626",
            "ring_dot": False,
            "boxed": False,
            "span": m.span(1),
        }

    # 2. Sigma Art（官方银黑金属标，排除 C / Contemporary 与 S / Sports）
    if "SIGMA" in up or re.search(r"\|\s*(?:Art|A)\b", s, re.IGNORECASE):
        m = _RE_SIGMA_ART.search(s)
        if m:
            grp = 1 if m.group(1) else 2
            return {
                "kind": "sigma_art",
                "label": "Art",
                "color_dark_bg": "#E4E4E7",
                "color_light_bg": "#18181B",
                "ring_dot": False,
                "boxed": True,
                "span": m.span(grp),
            }

    # 3. Sony GM 大师橙 / G 银灰
    m = _RE_SONY_GM.search(s) or _RE_SONY_SEL_GM.search(s)
    if m:
        return {
            "kind": "sony_gm",
            "label": "GM",
            "color_dark_bg": "#F97316",
            "color_light_bg": "#EA580C",
            "ring_dot": False,
            "boxed": False,
            "span": m.span(1),
        }
    if any(k in up for k in ("FE ", "E ", "SONY", "SEL")):
        m = _RE_SONY_G.search(s) or _RE_SONY_SEL_G.search(s)
        if m:
            return {
                "kind": "sony_g",
                "label": "G",
                "color_dark_bg": "#CBD5E1",
                "color_light_bg": "#475569",
                "ring_dot": False,
                "boxed": False,
                "span": m.span(1),
            }

    # 4. Nikon Z S-Line / F 口金圈白名单
    if "NIKKOR" in up or "NIKON" in up:
        if re.search(r"\bZ\b", up):
            m = _RE_NIKON_Z_S.search(s)
            if m:
                return {
                    "kind": "nikon_s",
                    "label": "S",
                    "color_dark_bg": "#FACC15",
                    "color_light_bg": "#CA8A04",
                    "ring_dot": False,
                    "boxed": False,
                    "span": m.span(1),
                }
        else:
            for pat in _NIKON_GOLD_PATTERNS:
                if pat.search(s):
                    return {
                        "kind": "nikon_gold",
                        "label": "金圈",
                        "color_dark_bg": "#FACC15",
                        "color_light_bg": "#CA8A04",
                        "ring_dot": True,
                        "boxed": False,
                        "span": None,
                    }

    # 5. Fujifilm XF 红标白名单
    if "XF" in up and "TAMRON" not in up and "SIGMA" not in up:
        for pat in _FUJI_RED_BADGE_PATTERNS:
            m = pat.search(s)
            if m:
                return {
                    "kind": "fuji_red",
                    "label": "XF红标",
                    "color_dark_bg": "#DC2626",
                    "color_light_bg": "#DC2626",
                    "ring_dot": False,
                    "boxed": False,
                    "span": m.span(1),
                }

    # 6. Canon L 红圈（明确排除其它品牌避免误撞）
    other_brand = any(k in up for k in ("SONY", "NIKKOR", "NIKON", "FUJI", "FUJINON", "XF", "SIGMA", "TAMRON", "LEICA", "LUMIX", "PANASONIC"))
    if not other_brand:
        m = _RE_CANON_L.search(s)
        if m:
            return {
                "kind": "canon_l",
                "label": "L",
                "color_dark_bg": "#F01E40",
                "color_light_bg": "#DC2626",
                "ring_dot": False,
                "boxed": False,
                "span": m.span(1),
            }

    return None


def badge_color(badge: dict, is_light_bg: bool = False) -> str:
    return badge["color_light_bg"] if is_light_bg else badge["color_dark_bg"]


def format_lens_rich_html(
    lens_str: str,
    default_color: str = "#f4f4f5",
    is_light_bg: bool = False,
    font_size_px: int | None = None,
    font_family: str | None = None,
) -> str:
    """将整段镜头文本统一包裹在同样式 span 中，避免 Qt RichText 裸文本与内联 span 分裂渲染"""
    s = str(lens_str or "--")
    base_parts = []
    if font_family:
        base_parts.append(f"font-family:{html.escape(font_family, quote=True)};")
    if font_size_px is not None:
        base_parts.append(f"font-size:{int(font_size_px)}px;")
    base_style = "".join(base_parts)

    badge = detect_lens_badge(s)
    if not badge or badge.get("span") is None:
        return f'<span style="{base_style}color:{default_color};">{html.escape(s)}</span>'

    col = badge_color(badge, is_light_bg=is_light_bg)
    a, b = badge["span"]
    parts = []
    if a > 0:
        parts.append(f'<span style="{base_style}color:{default_color};">{html.escape(s[:a])}</span>')
    parts.append(f'<span style="{base_style}color:{col};">{html.escape(s[a:b])}</span>')
    if b < len(s):
        parts.append(f'<span style="{base_style}color:{default_color};">{html.escape(s[b:])}</span>')
    return "".join(parts)