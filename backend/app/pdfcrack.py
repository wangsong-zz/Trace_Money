"""加密 PDF 的 6 位数字打开口令恢复（本地、只读、仅用于自己收到的账单）。

只支持 PDF Standard V1/R2、V1/R3（RC4 40 位）——中行电子流水用的就是这种。
用 OpenSSL ``libcrypto`` 的 MD5/RC4 做计算；库不可用时自动降级到纯 Python。
全流程不写 PDF、不改邮件已读状态。
"""
from __future__ import annotations

import ctypes
import hashlib
import re
import struct
import time
from typing import Any, Callable

PASSWORD_PADDING = bytes.fromhex(
    "28bf4e5e4e758a4164004e56fffa01082e2e00b6d0683e802f0ca9fe6453697a"
)


class EncryptedPDFError(ValueError):
    """PDF 不是可处理的标准加密格式。"""


# ---------------------------------------------------------------------------
# 参数提取
# ---------------------------------------------------------------------------
def extract_params(data: bytes) -> dict[str, Any]:
    """从 PDF 原始字节里取 Standard security handler 的校验参数。"""
    idx = data.find(b"/Standard")
    if idx < 0:
        raise EncryptedPDFError("PDF 未使用 Standard 安全处理器")

    chunk = data[idx:idx + 2048]

    def grab(pattern: bytes, cast: Callable[[bytes], Any]) -> Any:
        match = re.search(pattern, chunk)
        if not match:
            raise EncryptedPDFError(f"加密字典缺少 {pattern!r}")
        return cast(match.group(1))

    to_bytes = lambda raw: bytes.fromhex(raw.decode("ascii"))
    id_match = re.search(rb"/ID\s*\[\s*<([0-9A-Fa-f]+)>", data)
    if not id_match:
        raise EncryptedPDFError("PDF 缺少文件标识符 /ID")

    return {
        "V": grab(rb"/V\s+(\d+)", int),
        "R": grab(rb"/R\s+(\d+)", int),
        "Length": grab(rb"/Length\s+(\d+)", int),
        "P": grab(rb"/P\s+(-?\d+)", int),
        "O": grab(rb"/O\s*<([0-9A-Fa-f]+)>", to_bytes),
        "U": grab(rb"/U\s*<([0-9A-Fa-f]+)>", to_bytes),
        "ID": bytes.fromhex(id_match.group(1).decode("ascii")),
    }


# ---------------------------------------------------------------------------
# 计算后端
# ---------------------------------------------------------------------------
def _rc4_pure(key: bytes, data: bytes) -> bytes:
    state = list(range(256))
    j = 0
    for i in range(256):
        j = (j + state[i] + key[i % len(key)]) & 0xFF
        state[i], state[j] = state[j], state[i]
    out = bytearray(len(data))
    i = j = 0
    for offset, byte in enumerate(data):
        i = (i + 1) & 0xFF
        j = (j + state[i]) & 0xFF
        state[i], state[j] = state[j], state[i]
        out[offset] = byte ^ state[(state[i] + state[j]) & 0xFF]
    return bytes(out)


class PureBackend:
    """无外部依赖的纯 Python 后端（慢，但到处可用）。"""

    name = "pure"

    @staticmethod
    def md5(data: bytes) -> bytes:
        return hashlib.md5(data).digest()

    @staticmethod
    def rc4(key: bytes, data: bytes) -> bytes:
        return _rc4_pure(key, data)


class CryptodomeBackend:
    """hashlib(MD5) + Cryptodome 的 C 版 RC4，调用开销远低于逐次 ctypes。"""

    name = "cryptodome"

    @staticmethod
    def md5(data: bytes) -> bytes:
        return hashlib.md5(data).digest()

    @staticmethod
    def rc4(key: bytes, data: bytes) -> bytes:
        from Cryptodome.Cipher import ARC4

        return ARC4.new(key).encrypt(data)


class _LibcryptoRC4:
    """只把 RC4 交给 libcrypto，MD5 用 hashlib（少一半跨语言调用）。"""

    def __init__(self) -> None:
        lib = ctypes.CDLL("libcrypto.so.3")
        lib.RC4_set_key.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p]
        lib.RC4_set_key.restype = None
        lib.RC4.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_void_p]
        lib.RC4.restype = None
        self.lib = lib
        self.key_buf = ctypes.create_string_buffer(512)  # RC4_KEY 实际 264 字节
        self.out_buf = ctypes.create_string_buffer(64)

    @staticmethod
    def md5(data: bytes) -> bytes:
        return hashlib.md5(data).digest()

    def rc4(self, key: bytes, data: bytes) -> bytes:
        if len(data) > len(self.out_buf):
            self.out_buf = ctypes.create_string_buffer(len(data))
        self.lib.RC4_set_key(self.key_buf, len(key), key)
        self.lib.RC4(self.key_buf, len(data), data, self.out_buf)
        return self.out_buf.raw[:len(data)]


class OpenSSLBackend(_LibcryptoRC4):
    """libcrypto 后端（保留 md5 接口一致性）。"""

    name = "openssl"


class HybridBackend(_LibcryptoRC4):
    name = "hybrid"


def get_backend(name: str = "auto") -> Any:
    if name == "pure":
        return PureBackend()
    # Cryptodome 的 ARC4 在目标容器上不稳定（会段错误），默认不用它。
    if name in ("auto", "openssl", "hybrid"):
        try:
            return OpenSSLBackend()
        except (OSError, AttributeError):
            if name in ("openssl", "hybrid"):
                raise
    if name == "cryptodome":
        return CryptodomeBackend()
    return PureBackend()


# ---------------------------------------------------------------------------
# PDF Standard 安全算法（Algorithm 3.2 / 3.4 / 3.5）
# ---------------------------------------------------------------------------
def compute_encryption_key(password: bytes, params: dict[str, Any], backend: Any) -> bytes:
    padded = (password + PASSWORD_PADDING)[:32]
    digest = backend.md5(
        padded + params["O"] + struct.pack("<L", params["P"] & 0xFFFFFFFF) + params["ID"]
    )
    n = 5
    if int(params["R"]) >= 3:
        n = int(params["Length"]) // 8
        for _ in range(50):
            digest = backend.md5(digest[:n])
    return digest[:n]


def compute_u(key: bytes, params: dict[str, Any], backend: Any) -> bytes:
    if int(params["R"]) == 2:
        return backend.rc4(key, PASSWORD_PADDING)
    h = backend.md5(PASSWORD_PADDING + params["ID"])
    result = backend.rc4(key, h)
    xor_key = bytearray(key)
    for i in range(1, 20):
        for pos, value in enumerate(key):
            xor_key[pos] = value ^ i
        result = backend.rc4(bytes(xor_key), result)
    return result + result


def verify_password(password: bytes, params: dict[str, Any], backend: Any = None) -> bool:
    backend = backend or get_backend()
    key = compute_encryption_key(password, params, backend)
    return compute_u(key, params, backend)[:16] == params["U"][:16]


def crack_6digit(
    params: dict[str, Any],
    *,
    start: int = 0,
    end: int = 1_000_000,
    max_seconds: float = 180.0,
    backend: Any = None,
) -> str | None:
    """顺序尝试 6 位数字口令，返回第一个命中值；超时返回 None。"""
    if int(params.get("R", 0)) not in (2, 3) or int(params.get("V", 0)) != 1:
        raise EncryptedPDFError(f"不支持的加密版本 V={params.get('V')} R={params.get('R')}")
    backend = backend or get_backend()
    deadline = time.monotonic() + max(1.0, float(max_seconds))
    u16 = params["U"][:16]
    for number in range(int(start), int(end)):
        if number % 4096 == 0 and time.monotonic() >= deadline:
            return None
        password = f"{number:06d}".encode("ascii")
        key = compute_encryption_key(password, params, backend)
        if compute_u(key, params, backend)[:16] == u16:
            return password.decode("ascii")
    return None


# ---------------------------------------------------------------------------
# 命令行入口：由邮件导入管线以独立子进程调用，避免从调度线程 fork
# ---------------------------------------------------------------------------
_WORKER_PARAMS: dict[str, Any] | None = None
_WORKER_BACKEND: Any = None
_WORKER_DEADLINE: float = 0.0


def _init_worker(params: dict[str, Any], max_seconds: float) -> None:
    global _WORKER_PARAMS, _WORKER_BACKEND, _WORKER_DEADLINE
    _WORKER_PARAMS = params
    _WORKER_BACKEND = get_backend()
    _WORKER_DEADLINE = time.monotonic() + max(1.0, float(max_seconds))


def _worker_range(bounds: tuple[int, int]) -> str | None:
    lo, hi = bounds
    u16 = _WORKER_PARAMS["U"][:16]
    for number in range(lo, hi):
        if number % 4096 == 0 and time.monotonic() >= _WORKER_DEADLINE:
            return None
        password = f"{number:06d}".encode("ascii")
        key = compute_encryption_key(password, _WORKER_PARAMS, _WORKER_BACKEND)
        if compute_u(key, _WORKER_PARAMS, _WORKER_BACKEND)[:16] == u16:
            return password.decode("ascii")
    return None


def main(argv: list[str] | None = None) -> int:
    import argparse
    import multiprocessing as mp

    parser = argparse.ArgumentParser(description="恢复 PDF Standard 6 位数字口令")
    parser.add_argument("--o", required=True)
    parser.add_argument("--u", required=True)
    parser.add_argument("--id", required=True)
    parser.add_argument("--p", required=True, type=int)
    parser.add_argument("--length", default=40, type=int)
    parser.add_argument("--r", default=3, type=int)
    parser.add_argument("--workers", default=1, type=int)
    parser.add_argument("--start", default=0, type=int)
    parser.add_argument("--end", default=1_000_000, type=int)
    parser.add_argument("--max-seconds", default=180.0, type=float)
    args = parser.parse_args(argv)

    params = {
        "V": 1,
        "R": args.r,
        "Length": args.length,
        "P": args.p,
        "O": bytes.fromhex(args.o),
        "U": bytes.fromhex(args.u),
        "ID": bytes.fromhex(args.id),
    }
    workers = max(1, min(8, int(args.workers)))
    start, end = int(args.start), int(args.end)
    step = max(1, (end - start) // workers)
    bounds = [(lo, min(end, lo + step)) for lo in range(start, end, step)]
    workers = min(workers, len(bounds))
    if workers == 1:
        _init_worker(params, args.max_seconds)
        found = _worker_range((start, end))
    else:
        with mp.Pool(workers, initializer=_init_worker,
                     initargs=(params, args.max_seconds)) as pool:
            for result in pool.imap_unordered(_worker_range, bounds):
                if result:
                    found = result
                    pool.terminate()
                    break
            else:
                found = None
    if found:
        print(found)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
