"""手工构造一个 ZipCrypto 加密包，用于验证 zipcrack 的正确性（纯标准库）。"""
import struct
import zlib
from pathlib import Path

_TABLE = []
for _i in range(256):
    _c = _i
    for _ in range(8):
        _c = (_c >> 1) ^ 0xEDB88320 if _c & 1 else _c >> 1
    _TABLE.append(_c)


def _keystream(password: bytes, data: bytes, encrypt: bool) -> bytes:
    k0, k1, k2 = 0x12345678, 0x23456789, 0x34567890
    for c in password:
        k0 = (k0 >> 8) ^ _TABLE[(k0 ^ c) & 0xFF]
        k1 = ((k1 + (k0 & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
        k2 = (k2 >> 8) ^ _TABLE[(k2 ^ (k1 >> 24)) & 0xFF]
    out = bytearray()
    for c in data:
        t = (k2 | 2) & 0xFFFF
        out.append(c ^ (((t * (t ^ 1)) >> 8) & 0xFF))
        plain = c if encrypt else out[-1]
        k0 = (k0 >> 8) ^ _TABLE[(k0 ^ plain) & 0xFF]
        k1 = ((k1 + (k0 & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
        k2 = (k2 >> 8) ^ _TABLE[(k2 ^ (k1 >> 24)) & 0xFF]
    return bytes(out)


def build(path: Path, password: str, payload: bytes, name: str = "账单.csv") -> Path:
    raw_name = name.encode("gbk")
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    compressor = zlib.compressobj(9, zlib.DEFLATED, -15)
    packed = compressor.compress(payload) + compressor.flush()
    header = bytes(range(1, 12)) + bytes([(crc >> 24) & 0xFF])
    body = _keystream(password.encode(), header + packed, encrypt=True)
    local = struct.pack(
        "<IHHHHHIIIHH", 0x04034B50, 20, 0x0001, 8, 0, 0x21, crc, len(body), len(payload),
        len(raw_name), 0,
    ) + raw_name
    central = struct.pack(
        "<IHHHHHHIIIHHHHHII", 0x02014B50, 20, 20, 0x0001, 8, 0, 0x21, crc, len(body),
        len(payload), len(raw_name), 0, 0, 0, 0, 0, 0,
    ) + raw_name
    cd_offset = len(local) + len(body)
    eocd = struct.pack(
        "<IHHHHIIH", 0x06054B50, 0, 0, 1, 1, len(central), cd_offset, 0
    )
    path.write_bytes(local + body + central + eocd)
    return path


if __name__ == "__main__":
    import subprocess
    import sys
    import time

    target = build(Path("/tmp/fixture.zip") if sys.platform != "win32" else Path("tmp_fixture.zip"),
                   "0427", "交易时间,交易分类\n2026-01-01,转账\n".encode("gbk"))
    proc = subprocess.run([sys.executable, "-m", "app.zipcrack", str(target)],
                          capture_output=True, text=True, cwd="backend")
    print(proc.stdout.strip(), proc.stderr.strip()[-400:])
