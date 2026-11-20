from __future__ import annotations

import pytest

from app import pdfcrack

# 2026-11-20 中国银行流水样本的真实校验参数（口令已破解并入库，明文不写入测试）
PARAMS = {
    "V": 1,
    "R": 3,
    "Length": 40,
    "P": -28,
    "O": bytes.fromhex("917365f9b055eea548c8eb5a473740a52f0612e6495957e1e1520772f75bdc98"),
    "U": bytes.fromhex("3dcf23d71d6b60aa447083ceefede8a628bf4e5e4e758a4164004e56fffa0108"),
    "ID": bytes.fromhex("8fac60ec9a65fcbd569c3e7a802f9559"),
}
PASSWORD = "354033"


def test_pure_backend_verifies_known_password():
    assert pdfcrack.verify_password(PASSWORD.encode(), PARAMS, pdfcrack.PureBackend()) is True
    assert pdfcrack.verify_password(b"000000", PARAMS, pdfcrack.PureBackend()) is False


def test_backends_agree():
    pure = pdfcrack.PureBackend()
    try:
        fast = pdfcrack.CryptodomeBackend()
        import Cryptodome  # noqa: F401
    except ImportError:
        try:
            fast = pdfcrack.OpenSSLBackend()
        except (OSError, AttributeError):
            pytest.skip("Cryptodome / libcrypto 均不可用")
    for value in (PASSWORD, "000000", "999999"):
        key_pure = pdfcrack.compute_encryption_key(value.encode(), PARAMS, pure)
        key_fast = pdfcrack.compute_encryption_key(value.encode(), PARAMS, fast)
        assert key_pure == key_fast
        u_pure = pdfcrack.compute_u(key_pure, PARAMS, pure)
        u_fast = pdfcrack.compute_u(key_fast, PARAMS, fast)
        assert u_pure == u_fast


def test_crack_narrow_range():
    found = pdfcrack.crack_6digit(
        PARAMS, start=354030, end=354035, max_seconds=30, backend=pdfcrack.PureBackend()
    )
    assert found == PASSWORD


def test_extract_params_rejects_plain_pdf():
    with pytest.raises(pdfcrack.EncryptedPDFError):
        pdfcrack.extract_params(b"%PDF-1.4\nno encryption here")
