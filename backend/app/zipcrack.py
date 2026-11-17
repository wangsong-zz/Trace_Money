"""加密 ZIP 的纯数字口令离线恢复（传统 ZipCrypto）。

背景：支付宝 / 微信导出的账单 zip 用 ZipCrypto 加密，口令是 6 位纯数字，
只通过 App 内消息推送（服务消息 / 消息盒子），邮件正文和附件里都没有。
好消息是这类加密的"校验字节"只有 8 位，配合 10^6 的口令空间，
在本机几十秒内即可穷举出正确口令，完全不需要经过手机。

三级筛选（越往后越贵，命中率越低）：
1. ``_check_header``：每个候选只解 12 字节加密头，比对校验字节，
   单核约 1.5 万次/秒，256 个候选里放行 1 个；
2. ``_prefix_ok``：放行的候选再解 64 字节正文首部做 raw-deflate 试探，
   随机密钥几乎必然 inflate 报错，实测 10^6 里只剩真口令；
3. ``zipfile.read``：仅对极少数幸存者做完整解压复核，杜绝假阳性。

工程约束：
* 只处理 ZipCrypto（flag bit0 且压缩方法非 AES），AES 每候选要跑 PBKDF2，
  穷举不现实，直接跳过；
* 扫描放在独立子进程里跑，父进程持有超时兜底，不会卡死调度线程；
* 绝不写入日志或响应明文，调用方只当作"又一个可用密码"。
"""
from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import time
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path

DEFAULT_DIGITS = 6
DEFAULT_WORKERS = 3
DEFAULT_BUDGET_SECONDS = 240
_PREFIX_BYTES = 64

_LOCAL_HEADER = 30
_AES_COMPRESS_TYPE = 99
_DEFLATE = 8
_FLAG_ENCRYPTED = 0x0001
_FLAG_DATA_DESCRIPTOR = 0x0008


def _build_table() -> tuple[int, ...]:
    """ZipCrypto 用的 CRC32 查表。"""
    table = []
    for index in range(256):
        value = index
        for _ in range(8):
            value = (value >> 1) ^ 0xEDB88320 if value & 1 else value >> 1
        table.append(value)
    return tuple(table)


_TABLE = _build_table()


@dataclass(frozen=True)
class CrackResult:
    """一次口令恢复的结果。"""

    password: str
    digits: int
    elapsed: float

    def as_dict(self) -> dict[str, object]:
        return {"password": self.password, "digits": self.digits, "elapsed": round(self.elapsed, 2)}


@dataclass(frozen=True)
class _Probe:
    """从本地文件头取到的穷举所需素材。"""

    member: str
    header: bytes     # 12 字节加密头
    prefix: bytes     # 紧随其后的 64 字节密文（deflate 成员才有意义）
    expect: int       # 期望的校验字节
    deflate: bool


def _key_state(password: bytes) -> tuple[int, int, int]:
    """由口令派生 ZipCrypto 的三个内部密钥。"""
    k0, k1, k2 = 0x12345678, 0x23456789, 0x34567890
    for char in password:
        k0 = (k0 >> 8) ^ _TABLE[(k0 ^ char) & 0xFF]
        k1 = ((k1 + (k0 & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
        k2 = (k2 >> 8) ^ _TABLE[(k2 ^ (k1 >> 24)) & 0xFF]
    return k0, k1, k2


def _check_header(password: bytes, probe: _Probe) -> tuple[int, int, int] | None:
    """解 12 字节加密头；校验字节对上则返回头解完后的密钥状态。"""
    k0, k1, k2 = _key_state(password)
    header = probe.header
    for char in header[:11]:
        temp = (k2 | 2) & 0xFFFF
        plain = char ^ (((temp * (temp ^ 1)) >> 8) & 0xFF)
        k0 = (k0 >> 8) ^ _TABLE[(k0 ^ plain) & 0xFF]
        k1 = ((k1 + (k0 & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
        k2 = (k2 >> 8) ^ _TABLE[(k2 ^ (k1 >> 24)) & 0xFF]
    temp = (k2 | 2) & 0xFFFF
    if (header[11] ^ (((temp * (temp ^ 1)) >> 8) & 0xFF)) != probe.expect:
        return None
    # 第 12 字节也参与密钥更新
    plain = header[11] ^ (((temp * (temp ^ 1)) >> 8) & 0xFF)
    k0 = (k0 >> 8) ^ _TABLE[(k0 ^ plain) & 0xFF]
    k1 = ((k1 + (k0 & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
    k2 = (k2 >> 8) ^ _TABLE[(k2 ^ (k1 >> 24)) & 0xFF]
    return k0, k1, k2


def _prefix_ok(state: tuple[int, int, int], prefix: bytes) -> bool:
    """用密钥状态解正文首部，交给 raw-deflate 判断是否像真数据。"""
    if not prefix:
        return True
    k0, k1, k2 = state
    plain = bytearray()
    for char in prefix:
        temp = (k2 | 2) & 0xFFFF
        value = char ^ (((temp * (temp ^ 1)) >> 8) & 0xFF)
        plain.append(value)
        k0 = (k0 >> 8) ^ _TABLE[(k0 ^ value) & 0xFF]
        k1 = ((k1 + (k0 & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
        k2 = (k2 >> 8) ^ _TABLE[(k2 ^ (k1 >> 24)) & 0xFF]
    try:
        # 不收 max_length：必须把 64 字节全部成功解出来才算像真数据，
        # 否则随机密钥很容易靠第一个符号蒙过去（实测放行率会高 20 倍）。
        zlib.decompressobj(-15).decompress(bytes(plain))
    except zlib.error:
        return False
    return True


def probe(path: Path | str) -> _Probe | None:
    """读取首个成员的加密头；非 ZipCrypto 加密返回 ``None``。"""
    source = Path(path)
    try:
        with zipfile.ZipFile(str(source)) as archive:
            infos = [info for info in archive.infolist() if not info.is_dir()]
            if not infos:
                return None
            info = infos[0]
            if not info.flag_bits & _FLAG_ENCRYPTED or info.compress_type == _AES_COMPRESS_TYPE:
                return None
            offset = int(info.header_offset)
            with open(source, "rb") as handle:
                handle.seek(offset)
                raw = handle.read(_LOCAL_HEADER + len(info.filename) + 64 + 12 + _PREFIX_BYTES)
    except (OSError, zipfile.BadZipFile):
        return None
    if len(raw) < _LOCAL_HEADER or raw[:4] != b"PK\x03\x04":
        return None
    flag = struct.unpack_from("<H", raw, 6)[0]
    crc = struct.unpack_from("<I", raw, 14)[0]
    mod_time = struct.unpack_from("<H", raw, 10)[0]
    name_len = struct.unpack_from("<H", raw, 26)[0]
    extra_len = struct.unpack_from("<H", raw, 28)[0]
    start = _LOCAL_HEADER + name_len + extra_len
    header = raw[start:start + 12]
    if len(header) < 12:
        return None
    prefix = raw[start + 12:start + 12 + _PREFIX_BYTES] if info.compress_type == _DEFLATE else b""
    expect = (mod_time >> 8) & 0xFF if flag & _FLAG_DATA_DESCRIPTOR else (crc >> 24) & 0xFF
    return _Probe(
        member=info.filename,
        header=header,
        prefix=prefix,
        expect=expect,
        deflate=info.compress_type == _DEFLATE,
    )


def _verify(path: str, member: str, password: str) -> bool:
    """用标准库真正解一次，排除校验字节的假阳性。"""
    try:
        with zipfile.ZipFile(path) as archive:
            archive.setpassword(password.encode("utf-8"))
            archive.read(member)
        return True
    except Exception:
        return False


def _scan(path: str, probed: _Probe, digits: int, start: int, stop: int) -> str:
    """扫描 ``[start, stop)`` 区间的纯数字口令，命中且复核通过则返回。"""
    width = "%0*d"
    for value in range(start, stop):
        candidate = width % (digits, value)
        encoded = candidate.encode("utf-8")
        state = _check_header(encoded, probed)
        if state is None:
            continue
        if not _prefix_ok(state, probed.prefix):
            continue
        if _verify(path, probed.member, candidate):
            return candidate
    return ""


def _worker(args: tuple[str, int, int, int]) -> str:
    """子进程任务入口：``(path, digits, start, stop)``，probe 在子进程内重算。"""
    path, digits, start, stop = args
    probed = probe(path)
    if probed is None:
        return ""
    return _scan(path, probed, digits, start, stop)


def _run_pool(path: str, digits: int, workers: int) -> str:
    """在独立进程内起多进程池穷举，命中即终止其余分片。"""
    import multiprocessing as mp

    if probe(path) is None:
        return ""
    total = 10 ** digits
    shard = max(1, total // workers + 1)
    tasks = [(path, digits, begin, min(begin + shard, total)) for begin in range(0, total, shard)]
    pool = mp.Pool(processes=max(1, min(workers, len(tasks))))
    try:
        for found in pool.imap_unordered(_worker, tasks, chunksize=1):
            if found:
                pool.terminate()
                return found
        pool.close()
    finally:
        pool.join()
    return ""


def crack(
    path: Path | str,
    *,
    digits: int = DEFAULT_DIGITS,
    workers: int | None = None,
    budget_seconds: float = DEFAULT_BUDGET_SECONDS,
) -> CrackResult | None:
    """恢复纯数字口令；非 ZipCrypto、超时或未命中都返回 ``None``。"""
    source = Path(path)
    if not source.is_file() or probe(source) is None:
        return None
    count = workers or max(1, min(DEFAULT_WORKERS, (os.cpu_count() or 2) - 1))
    started = time.time()
    try:
        completed = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "_scan", str(source), str(digits), str(count)],
            capture_output=True,
            text=True,
            timeout=max(5.0, float(budget_seconds)),
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    for line in reversed(completed.stdout.strip().splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        password = str(payload.get("password") or "")
        if password:
            return CrackResult(password=password, digits=digits, elapsed=time.time() - started)
    return None


def main(argv: list[str]) -> int:
    """命令行入口：``zipcrack.py _scan <path> <digits> <workers>``。"""
    if len(argv) >= 5 and argv[1] == "_scan":
        path, digits, workers = argv[2], int(argv[3]), int(argv[4])
        print(json.dumps({"password": _run_pool(path, digits, workers)}, ensure_ascii=False))
        return 0
    if len(argv) >= 2:
        result = crack(argv[1])
        print(json.dumps(result.as_dict() if result else {"password": ""}, ensure_ascii=False))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
