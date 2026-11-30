# -*- coding: utf-8 -*-
"""
debug_gps.py - 照片 GPS 与地名匹配深度取证探针
用法:
    python debug_gps.py "你的照片路径.jpg"
"""
import sys
import os
import struct
import re
from pathlib import Path

# 尝试引用 map_view 中的算法
try:
    from map_view import (
        extract_photo_gps, wgs84_to_gcj02, resolve_offline_location,
        _out_of_china, load_gps_cache, get_app_cache_root
    )
    HAS_MAP_VIEW = True
except Exception:
    HAS_MAP_VIEW = False


def probe_file(file_path: str):
    p = Path(file_path)
    if not p.exists():
        print(f"❌ 文件不存在: {file_path}")
        return

    print("=" * 70)
    print(f"🔬 [GPS 取证探针] 目标文件: {p.name}")
    print(f"📁 绝对路径: {p.resolve()}")
    print(f"📦 文件大小: {p.stat().st_size / (1024*1024):.2f} MB")
    print("-" * 70)

    # 1. 物理检查头部
    with open(p, "rb") as f:
        head = f.read(524288)  # 扫前 512KB

    print(f"• 头部标记: {head[:4].hex().upper()}")
    has_exif = b"Exif\x00\x00" in head
    has_xmp = b"<x:xmpmeta" in head
    print(f"• 包含 Exif 标记: {has_exif}")
    print(f"• 包含 XMP 标记: {has_xmp}")

    # 2. 物理扫描 Tag 0x8825 (GPSInfo IFD)
    pos = 0
    gps_tag_hits = []
    # 0x8825 在小端为 \x25\x88\x04\x00 或 \x25\x88\x03\x00，在大端为 \x88\x25
    for pattern in (b"\x25\x88\x04\x00", b"\x25\x88\x03\x00", b"\x88\x25\x00\x04", b"\x88\x25\x00\x03"):
        pos = 0
        while True:
            idx = head.find(pattern, pos)
            if idx == -1:
                break
            gps_tag_hits.append((idx, pattern))
            pos = idx + 4

    print(f"• 命中 0x8825 (GPSInfo) 结构偏移: {[hex(x[0]) for x in gps_tag_hits]}")

    # 3. 扫描 XMP 里的经纬度明文
    xmp_lat = re.findall(rb'GPSLatitude\s*=\s*"([^"]+)"', head) + re.findall(rb'<exif:GPSLatitude>([^<]+)</exif:GPSLatitude>', head)
    xmp_lon = re.findall(rb'GPSLongitude\s*=\s*"([^"]+)"', head) + re.findall(rb'<exif:GPSLongitude>([^<]+)</exif:GPSLongitude>', head)
    print(f"• XMP 经纬度明文片段: Lat={xmp_lat}, Lon={xmp_lon}")

    # 4. 同名 .xmp 伴侣文件检查
    sidecar = p.with_suffix(".xmp")
    print(f"• 同名 .xmp 伴侣文件存在: {sidecar.exists()}")
    if sidecar.exists():
        sc_data = sidecar.read_bytes()
        sc_lat = re.findall(rb'GPSLatitude\s*=\s*"([^"]+)"', sc_data)
        sc_lon = re.findall(rb'GPSLongitude\s*=\s*"([^"]+)"', sc_data)
        print(f"  -> .xmp 内容: Lat={sc_lat}, Lon={sc_lon}")

    # 5. 调用项目内置提取器
    if HAS_MAP_VIEW:
        print("-" * 70)
        gps = extract_photo_gps(str(p))
        if gps is None:
            print("❌ extract_photo_gps() 返回: 【None】(未能成功提取出有效经纬度！)")
        else:
            w_lat, w_lon = gps
            print(f"✅ extract_photo_gps() 成功提取 WGS-84 原始坐标:")
            print(f"   -> 纬度 (Lat): {w_lat:.6f}")
            print(f"   -> 经度 (Lon): {w_lon:.6f}")
            out_cn = _out_of_china(w_lat, w_lon)
            print(f"   -> 是否在海外 (_out_of_china): {out_cn}")

            g_lat, g_lon = wgs84_to_gcj02(w_lat, w_lon)
            print(f"✅ 转换高德火星坐标 (GCJ-02):")
            print(f"   -> 纠偏后 Lat: {g_lat:.6f}")
            print(f"   -> 纠偏后 Lon: {g_lon:.6f}")

            matched_loc = resolve_offline_location(w_lat, w_lon)
            print(f"🏷️ 本地 34 省市离线地名库匹配结果:")
            print(f"   -> 【{matched_loc}】")
            print(f"   -> 是否包含 '上海': {'上海' in matched_loc}")
            print(f"   -> 是否包含 '中国': {'中国' in matched_loc}")

    print("=" * 70)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        probe_file(sys.argv[1])
    else:
        # 自动搜当前目录下的第一张照片测试
        cands = list(Path(".").glob("*.jpg")) + list(Path(".").glob("*.JPG")) + list(Path(".").glob("*.cr3")) + list(Path(".").glob("*.CR3"))
        if cands:
            print(f"未指定文件，自动对当前目录下第一张照片进行探测: {cands[0].name}")
            probe_file(str(cands[0]))
        else:
            print('用法: python debug_gps.py "你的照片路径.jpg"')