import struct, sys
from pathlib import Path

p = Path(sys.argv[1].strip('"'))
data = p.read_bytes()
print(f"文件: {p.name} | 总大小: {len(data)} 字节 | 头16B: {data[:16].hex()}")

off, n = 0, len(data)
while off + 8 <= n:
    sz = int.from_bytes(data[off:off+4], "big")
    typ = data[off+4:off+8]
    hdr = 8
    if sz == 1:
        sz = int.from_bytes(data[off+8:off+16], "big")
        hdr = 16
    elif sz == 0:
        sz = n - off
    extra = ""
    if typ == b"uuid" and off + hdr + 16 <= n:
        extra = " uuid=" + data[off+hdr:off+hdr+16].hex().upper()
    print(f"  Box {typ!r} @ 0x{off:X} ({off}) | hdr={hdr} | size={sz}{extra}")
    if typ == b"moov":
        moov = data[off:off+sz]
        cp = moov.find(b"CTBO")
        if cp >= 0:
            nb = struct.unpack_from(">I", moov, cp + 4)[0]
            print(f"    CTBO nb={nb}:")
            for i in range(min(nb, 10)):
                idx, eo, es = struct.unpack_from(">IQQ", moov, cp + 8 + i * 20)
                print(f"      [{idx}] off=0x{eo:X} ({eo}) size={es}")
        c64 = moov.find(b"co64")
        if c64 >= 0:
            cnt = struct.unpack_from(">I", moov, c64 + 8)[0]
            first_c = struct.unpack_from(">Q", moov, c64 + 12)[0]
            print(f"    co64 cnt={cnt} first_chunk=0x{first_c:X} ({first_c})")
    if sz < hdr or off + sz > n:
        print(f"  !! 异常截断: off={off}, sz={sz}, n={n}")
        break
    off += sz
print(f"扫描结束于 0x{off:X} ({off}) / {n}")