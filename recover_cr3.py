# -*- coding: utf-8 -*-
"""
recover_cr3.py - 因 _embed_gps_into_cr3 / _write_cr3 导致 mdat 偏移错位的 CR3 无损抢救工具
用法:
    python recover_cr3.py "D:\损坏的CR3目录"
    python recover_cr3.py "D:\损坏的单张.CR3"
说明:
    默认将修复后的 CR3 输出到原目录下的 recovered/ 文件夹，不覆盖原文件。
"""
import re
import struct
import sys
from pathlib import Path

XMP_UUID = bytes.fromhex("BE7ACFCB97A942E89C71999491E3AFAC")


def walk_top_boxes(data: bytes):
    off = 0
    n = len(data)
    while off + 8 <= n:
        size = int.from_bytes(data[off : off + 4], "big")
        typ = data[off + 4 : off + 8]
        hdr = 8
        if size == 1:
            if off + 16 > n:
                break
            size = int.from_bytes(data[off + 8 : off + 16], "big")
            hdr = 16
        elif size == 0:
            size = n - off
        if size < hdr or off + size > n:
            break
        yield off, hdr, size, typ
        off += size


def find_orig_mdat_off_from_ctbo(moov_bytes: bytes, mdat_size: int) -> int | None:
    pos = moov_bytes.find(b"CTBO")
    while pos >= 4:
        if pos + 8 <= len(moov_bytes):
            nb = struct.unpack_from(">I", moov_bytes, pos + 4)[0]
            if 1 <= nb <= 20 and pos + 8 + nb * 20 <= len(moov_bytes):
                for i in range(nb):
                    _idx, ent_off, ent_sz = struct.unpack_from(">IQQ", moov_bytes, pos + 8 + i * 20)
                    if ent_sz == mdat_size:
                        return ent_off
        pos = moov_bytes.find(b"CTBO", pos + 4)
    return None


def fit_packet_to_len(pkt: bytes, target_len: int) -> bytes | None:
    if len(pkt) == target_len:
        return pkt
    if len(pkt) > target_len:
        # 优先压掉空白
        pkt = re.sub(rb"[ \t\r\n]+", b" ", pkt)
        if len(pkt) > target_len:
            # 空间实在不够时剥掉 GPS 属性保底保住 RAW 像素
            pkt = re.sub(rb'\s*exif:GPS\w+="[^"]*"', b"", pkt)
            if len(pkt) > target_len:
                return None
    pad = target_len - len(pkt)
    end_m = b"<?xpacket end="
    p = pkt.rfind(end_m)
    if p >= 0:
        return pkt[:p] + (b" " * pad) + pkt[p:]
    return pkt + (b" " * pad)


def recover_one_cr3(src_path: Path, out_dir: Path) -> tuple[bool, str]:
    data = src_path.read_bytes()
    if len(data) < 32 or data[4:8] != b"ftyp":
        return False, "非有效 CR3 文件"

    boxes = list(walk_top_boxes(data))
    moov_box = next((b for b in boxes if b[3] == b"moov"), None)
    mdat_box = next((b for b in boxes if b[3] == b"mdat"), None)
    xmp_boxes = [b for b in boxes if b[3] == b"uuid" and data[b[0] + b[1] : b[0] + b[1] + 16] == XMP_UUID]

    if not moov_box or not mdat_box:
        return False, "缺少 moov 或 mdat 盒"

    moov_off, _mh, moov_sz, _ = moov_box
    mdat_off, _mdh, mdat_sz, _ = mdat_box
    moov_bytes = data[moov_off : moov_off + moov_sz]

    orig_mdat_off = find_orig_mdat_off_from_ctbo(moov_bytes, mdat_sz)
    if orig_mdat_off is None:
        return False, "未在 CTBO 中匹配到 mdat 基准偏移"

    out_data = None

    # 情况 1: XMP_UUID 被追加在了 mdat 之后 (EOF)，直接剥离末尾多余盒还原
    trailing_xmp = [b for b in xmp_boxes if b[0] > mdat_off]
    if mdat_off == orig_mdat_off and trailing_xmp:
        cut_off = trailing_xmp[0][0]
        out_data = data[:cut_off]
        msg = f"剥离 mdat 尾部追加盒 ({len(data) - cut_off}B)"

    # 情况 2: mdat 前方的 XMP_UUID 盒被改长/改短，导致 mdat 整体移位
    elif mdat_off != orig_mdat_off:
        front_xmp = [b for b in xmp_boxes if b[0] < mdat_off]
        if not front_xmp:
            return False, f"mdat 偏移差 {mdat_off - orig_mdat_off}B，但前方未找到 XMP_UUID 盒"
        x_off, x_hdr, x_sz, _ = front_xmp[0]
        delta = mdat_off - orig_mdat_off
        orig_xmp_sz = x_sz - delta
        orig_pkt_len = orig_xmp_sz - x_hdr - 16
        if orig_pkt_len <= 0:
            return False, f"计算出的原 XMP 长度异常 ({orig_pkt_len})"

        cur_pkt = data[x_off + x_hdr + 16 : x_off + x_sz]
        repaired_pkt = fit_packet_to_len(cur_pkt, orig_pkt_len)
        if repaired_pkt is None:
            return False, f"XMP 无法压缩至原长度 {orig_pkt_len}B"

        if x_hdr == 8:
            repaired_box = orig_xmp_sz.to_bytes(4, "big") + b"uuid" + XMP_UUID + repaired_pkt
        else:
            repaired_box = (1).to_bytes(4, "big") + b"uuid" + orig_xmp_sz.to_bytes(8, "big") + XMP_UUID + repaired_pkt

        out_data = data[:x_off] + repaired_box + data[x_off + x_sz :]
        msg = f"精准回正 XMP 长度 ({x_sz} -> {orig_xmp_sz}B, 消除偏移 {delta:+d}B)"
    else:
        return False, "mdat 偏移本身完全正常，无需修复"

    # 二次校验修复后的 mdat 偏移是否 100% 回归 orig_mdat_off
    new_boxes = list(walk_top_boxes(out_data))
    new_mdat = next((b for b in new_boxes if b[3] == b"mdat"), None)
    if not new_mdat or new_mdat[0] != orig_mdat_off:
        return False, "二次校验未对齐，放弃写入"

    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / src_path.name
    dst.write_bytes(out_data)
    return True, msg


def main():
    if len(sys.argv) < 2:
        print('用法: python recover_cr3.py "损坏的CR3目录或文件路径"')
        return
    target = Path(sys.argv[1].strip('"'))
    if target.is_file():
        files = [target]
        out_dir = target.parent / "recovered"
    elif target.is_dir():
        files = sorted([f for f in target.iterdir() if f.is_file() and f.suffix.lower() == ".cr3"])
        out_dir = target / "recovered"
    else:
        print(f"❌ 路径不存在: {target}")
        return

    print(f"🩺 扫描到 {len(files)} 个 CR3，开始校验 CTBO 与 mdat 物理偏移...")
    ok_cnt = 0
    for f in files:
        ok, info = recover_one_cr3(f, out_dir)
        flag = "✅" if ok else "⏭️"
        print(f"  {flag} {f.name}: {info}")
        if ok:
            ok_cnt += 1
    print(f"\n🎉 抢救完成！共修复 {ok_cnt} 张，输出目录: {out_dir}")


if __name__ == "__main__":
    main()