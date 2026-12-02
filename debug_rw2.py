# -*- coding: utf-8 -*-
"""
debug_rw2.py - 松下 .RW2 深度 X 光透视探针 (纯标准库)
用法:
    python debug_rw2.py "你的照片.RW2"
"""
import re
import struct
import sys
from pathlib import Path

_TYPE_SIZE = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8}


def read_ifd(buf: bytes, endian: str, ifd_off: int, base_off: int = 0) -> dict:
    """读取 TIFF IFD，返回 {tag: (ftype, count, val_bytes, raw4, val_off)}"""
    out = {}
    try:
        if ifd_off <= 0 or ifd_off + 2 > len(buf):
            return out
        num = struct.unpack_from(endian + "H", buf, ifd_off)[0]
        if num <= 0 or num > 400 or ifd_off + 2 + num * 12 > len(buf):
            return out
        for i in range(num):
            ep = ifd_off + 2 + i * 12
            tag, ftype, count = struct.unpack_from(endian + "HHI", buf, ep)
            raw4 = buf[ep + 8 : ep + 12]
            total = _TYPE_SIZE.get(ftype, 1) * count
            if total <= 4:
                val = raw4[:total]
                vo = ep + 8
            else:
                vo = base_off + struct.unpack_from(endian + "I", raw4)[0]
                val = buf[vo : vo + total] if 0 <= vo < len(buf) else b""
            out[tag] = (ftype, count, val, raw4, vo)
    except Exception as e:
        print(f"  [!] read_ifd 异常 @0x{ifd_off:X}: {e}")
    return out


def dump_panasonic_mn(tiff: bytes, endian: str, mn_off: int, label: str):
    mn = tiff[mn_off:]
    print(f"\n--- [{label}] Panasonic MakerNote @0x{mn_off:X}, 前32B={mn[:32]} ---")
    if not mn.startswith(b"Panasonic\x00\x00\x00"):
        print("  ⚠️ 头部不是标准的 b'Panasonic\\x00\\x00\\x00'")
        return

    # 12 字节头之后是小端 IFD
    mn_ifd_off = mn_off + 12
    entries = read_ifd(tiff, "<", mn_ifd_off, base_off=0)
    print(f"  • MakerNote 条目数: {len(entries)}")
    print(f"  • 全部 Tag: {[hex(t) for t in sorted(entries)]}")

    focus_tags = {
        0x000F: "AFMode",
        0x004D: "AFPointPosition (X, Y)",
        0x004E: "FaceDetInfo",
        0x0061: "FaceRecInfo",
        0x0065: "Title",
        0x0089: "PhotoStyle",
        0x00AB: "TouchAE / Subject?",
        0x00B9: "Rating/Tag?",
    }

    for t in sorted(entries):
        ftype, count, val, raw4, vo = entries[t]
        tag_desc = focus_tags.get(t, "")
        if t in focus_tags or t in (0x0001, 0x0002, 0x0003, 0x004B, 0x004C, 0x0051, 0x0052):
            extra = ""
            if t == 0x004D and len(val) >= 16:
                n1, d1, n2, d2 = struct.unpack_from("<4I", val, 0)
                x = n1 / d1 if d1 else -1
                y = n2 / d2 if d2 else -1
                extra = f" => 归一化中心: X={x:.4f} ({n1}/{d1}), Y={y:.4f} ({n2}/{d2})"
            elif ftype == 3 and len(val) >= 2:
                shorts = list(struct.unpack_from(f"<{min(count, 16)}H", val, 0))
                extra = f" => uint16={shorts}"
            elif ftype == 4 and len(val) >= 4:
                longs = list(struct.unpack_from(f"<{min(count, 8)}I", val, 0))
                extra = f" => uint32={longs}"
            elif ftype == 2:
                s_val = val.split(b"\x00")[0]
                extra = f" => str={s_val!r}"
            print(f"  ★ 0x{t:04X} ({tag_desc or 'Misc'}): type={ftype} cnt={count} @0x{vo:X}{extra}")


def analyze_tiff_block(tiff: bytes, label: str):
    print(f"\n================ {label} (len={len(tiff)}) ================")
    print(f"• 头部魔数: {tiff[:8]} ({tiff[:4].hex().upper()})")
    if tiff[:4] not in (b"II*\x00", b"MM\x00*", b"IIU\x00"):
        print("❌ 非已知 TIFF / RW2 头")
        return

    endian = "<" if tiff[:2] == b"II" else ">"
    ifd0_off = struct.unpack_from(endian + "I", tiff, 4)[0]
    e0 = read_ifd(tiff, endian, ifd0_off)
    print(f"• IFD0 @0x{ifd0_off:X} 条目数={len(e0)} | Tags={[hex(t) for t in sorted(e0)]}")

    if 0x0112 in e0:
        ov = struct.unpack_from(endian + "H", e0[0x0112][2], 0)[0]
        print(f"• 方向 (0x0112 Orientation) = {ov}")
    if 0x010F in e0:
        make_b = e0[0x010F][2].split(b"\x00")[0]
        print(f"• 品牌 (0x010F Make) = {make_b!r}")
    if 0x0110 in e0:
        model_b = e0[0x0110][2].split(b"\x00")[0]
        print(f"• 机身 (0x0110 Model) = {model_b!r}")
    if 0x02BC in e0:
        xmp_b = e0[0x02BC][2]
        print(f"• IFD0 含 0x02BC (XMP 包): len={len(xmp_b)} @0x{e0[0x02BC][4]:X}")
        m = re.search(rb'xmp:Rating\s*=\s*"([^"]+)"', xmp_b) or re.search(rb'<xmp:Rating>([^<]+)</xmp:Rating>', xmp_b)
        print(f"  -> XMP Rating = {m.group(1) if m else '未找到'}")

    # 寻找 MakerNote (IFD0 或 ExifIFD)
    mn_off = None
    if 0x927C in e0:
        mn_off = e0[0x927C][4]
        dump_panasonic_mn(tiff, endian, mn_off, f"{label} -> IFD0:0x927C")

    if 0x8769 in e0:
        exif_off = struct.unpack_from(endian + "I", e0[0x8769][3], 0)[0]
        sub = read_ifd(tiff, endian, exif_off)
        print(f"• ExifIFD @0x{exif_off:X} 条目数={len(sub)}, 有 MakerNote(0x927C)={0x927C in sub}")
        if 0x927C in sub:
            dump_panasonic_mn(tiff, endian, sub[0x927C][4], f"{label} -> ExifIFD:0x927C")

    # 检查内嵌预览图 (0x002E JpgFromRaw)
    if 0x002E in e0:
        _, cnt, jpg_bytes, _, vo = e0[0x002E]
        print(f"• 命中内嵌预览 0x002E (JpgFromRaw): len={len(jpg_bytes)} (count={cnt}) @0x{vo:X}, head={jpg_bytes[:4].hex().upper()}")
        if jpg_bytes.startswith(b"\xff\xd8"):
            # 解析内嵌 JPEG 内部的 APP1 EXIF
            idx = 2
            while idx < len(jpg_bytes) - 4:
                if jpg_bytes[idx] != 0xFF:
                    break
                mk = jpg_bytes[idx + 1]
                if mk in (0xD9, 0xDA):
                    break
                ln = int.from_bytes(jpg_bytes[idx + 2 : idx + 4], "big")
                if mk == 0xE1:
                    body = jpg_bytes[idx + 4 : idx + 2 + ln]
                    if body.startswith(b"Exif\x00\x00"):
                        analyze_tiff_block(body[6:], "内嵌预览 JPEG -> APP1 EXIF")
                        break
                idx += 2 + ln


def main():
    if len(sys.argv) < 2:
        print('用法: python debug_rw2.py "你的照片.RW2"')
        return
    p = Path(sys.argv[1])
    if not p.exists():
        print(f"❌ 文件不存在: {p}")
        return

    data = p.read_bytes()
    print(f"🔬 [RW2 探针] {p.name} ({len(data)/(1024*1024):.2f} MB)")

    # 扫描全局 XMP
    xmp_idx = data.find(b"<x:xmpmeta", 0, min(len(data), 8 * 1024 * 1024))
    print(f"• 前 8MB 存在 <x:xmpmeta: {xmp_idx >= 0} (offset={xmp_idx})")
    if xmp_idx >= 0:
        chunk = data[xmp_idx : xmp_idx + 65536]
        m = re.search(rb'xmp:Rating\s*=\s*"([^"]+)"', chunk) or re.search(rb'<xmp:Rating>([^<]+)</xmp:Rating>', chunk)
        print(f"  -> 内嵌 XMP Rating: {m.group(1) if m else '无'}")

    sidecar = p.with_suffix(".xmp")
    print(f"• 同名 .xmp 伴侣存在: {sidecar.exists()}")

    analyze_tiff_block(data, "RW2 主容器")


if __name__ == "__main__":
    main()