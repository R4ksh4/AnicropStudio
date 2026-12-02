# -*- coding: utf-8 -*-
"""
panasonic_af.py - 松下（Panasonic Lumix）AF 对焦点提取引擎
适配：Lumix G / GX / GH / S 系列 (.RW2 内嵌 JPEG 及原生 JPG)
协议依据：Panasonic MakerNote (b'Panasonic\\x00\\x00\\x00') Tag 0x004D (AFPointPosition)
输出契约：[{"rect": QRectF(rx, ry, rw, rh), "in_focus": True}]
"""

import struct
from PySide6.QtCore import QRectF

_EXIF_IFD_TAG = 0x8769
_MAKERNOTE_TAG = 0x927C
_PANA_AF_POINT_POS = 0x004D
_PANA_LENS_TYPE = 0x0051
_PANA_DEFAULT_BOX_RATIO = 0.042


def _rotate_norm(nx: float, ny: float, nw: float, nh: float, orientation: int):
    if orientation == 6:
        return 1.0 - ny, nx, nh, nw
    if orientation == 8:
        return ny, 1.0 - nx, nh, nw
    if orientation == 3:
        return 1.0 - nx, 1.0 - ny, nw, nh
    if orientation == 2:
        return 1.0 - nx, ny, nw, nh
    if orientation == 4:
        return nx, 1.0 - ny, nw, nh
    return nx, ny, nw, nh


def _find_panasonic_makernote(tiff_data: bytes) -> int | None:
    if len(tiff_data) < 16 or tiff_data[:4] not in (b"II*\x00", b"MM\x00*", b"IIU\x00"):
        return None
    endian = "<" if tiff_data[:2] == b"II" else ">"
    try:
        ifd0_off = struct.unpack_from(endian + "I", tiff_data, 4)[0]
        if ifd0_off <= 0 or ifd0_off + 2 > len(tiff_data):
            return None
        num_e = struct.unpack_from(endian + "H", tiff_data, ifd0_off)[0]
        exif_off = None
        for i in range(min(num_e, 200)):
            ep = ifd0_off + 2 + i * 12
            if ep + 12 > len(tiff_data):
                break
            tag = struct.unpack_from(endian + "H", tiff_data, ep)[0]
            if tag == _MAKERNOTE_TAG:
                vo = struct.unpack_from(endian + "I", tiff_data, ep + 8)[0]
                if vo + 12 <= len(tiff_data) and tiff_data[vo:].startswith(b"Panasonic\x00\x00\x00"):
                    return vo
            elif tag == _EXIF_IFD_TAG:
                exif_off = struct.unpack_from(endian + "I", tiff_data, ep + 8)[0]

        if exif_off and exif_off + 2 <= len(tiff_data):
            n2 = struct.unpack_from(endian + "H", tiff_data, exif_off)[0]
            for j in range(min(n2, 200)):
                q = exif_off + 2 + j * 12
                if q + 12 > len(tiff_data):
                    break
                if struct.unpack_from(endian + "H", tiff_data, q)[0] == _MAKERNOTE_TAG:
                    vo = struct.unpack_from(endian + "I", tiff_data, q + 8)[0]
                    if vo + 12 <= len(tiff_data) and tiff_data[vo:].startswith(b"Panasonic\x00\x00\x00"):
                        return vo
    except Exception:
        pass
    return None


def _panasonic_af_core(tiff_data: bytes, endian: str = "<", orientation: int = 1) -> list:
    mn_off = _find_panasonic_makernote(tiff_data)
    if mn_off is None:
        return []

    try:
        mn_ifd_off = mn_off + 12
        if mn_ifd_off + 2 > len(tiff_data):
            return []
        cnt = struct.unpack_from("<H", tiff_data, mn_ifd_off)[0]
        if cnt <= 0 or cnt > 400 or mn_ifd_off + 2 + cnt * 12 > len(tiff_data):
            return []

        for i in range(cnt):
            p = mn_ifd_off + 2 + i * 12
            tag, ftype, count = struct.unpack_from("<HHI", tiff_data, p)
            if tag == _PANA_AF_POINT_POS and ftype == 5 and count >= 2:
                vo = struct.unpack_from("<I", tiff_data, p + 8)[0]
                if vo + 16 <= len(tiff_data):
                    n1, d1, n2, d2 = struct.unpack_from("<4I", tiff_data, vo)
                    if d1 > 0 and d2 > 0:
                        nx = n1 / float(d1)
                        ny = n2 / float(d2)
                        if 0.0 < nx < 1.0 and 0.0 < ny < 1.0:
                            nw = _PANA_DEFAULT_BOX_RATIO
                            nh = _PANA_DEFAULT_BOX_RATIO
                            rcx, rcy, rw, rh = _rotate_norm(nx, ny, nw, nh, orientation)
                            rx = max(0.0, min(rcx - rw / 2.0, 1.0 - rw))
                            ry = max(0.0, min(rcy - rh / 2.0, 1.0 - rh))
                            return [{
                                "rect": QRectF(rx, ry, rw, rh),
                                "in_focus": True,
                            }]
    except Exception:
        pass
    return []


def _panasonic_lens_from_tiff(tiff_data: bytes) -> str:
    """从 Panasonic MakerNote 0x0051 兜底提取镜头名称"""
    mn_off = _find_panasonic_makernote(tiff_data)
    if mn_off is None:
        return ""
    try:
        mn_ifd_off = mn_off + 12
        cnt = struct.unpack_from("<H", tiff_data, mn_ifd_off)[0]
        for i in range(min(cnt, 400)):
            p = mn_ifd_off + 2 + i * 12
            if p + 12 > len(tiff_data):
                break
            tag, ftype, count = struct.unpack_from("<HHI", tiff_data, p)
            if tag == _PANA_LENS_TYPE and ftype == 2 and count > 4:
                vo = struct.unpack_from("<I", tiff_data, p + 8)[0]
                if vo + count <= len(tiff_data):
                    return tiff_data[vo : vo + count].split(b"\x00")[0].decode("utf-8", errors="ignore").strip()
    except Exception:
        pass
    return ""