"""ZipCrypto 数字口令恢复（``app.zipcrack``）回归。

覆盖四件事：
1. 校验字节过滤器 + deflate 前缀校验能唯一定位真口令，且能处理前导零；
2. 端到端 ``crack()`` 走独立子进程仍能返回正确口令；
3. 未加密包 / 非纯数字口令一律快速放弃，不做无意义的 10^6 扫描；
4. ``extract_archive(auto_crack=True)`` 能在口令全落空时自动补救并继续解压。
"""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path

import pytest

TESTS_DIR: Path = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from _zipcrypto_fixture import build  # noqa: E402  （tests 目录内的合成工具）

from app import channels, zipcrack  # noqa: E402

PAYLOAD: bytes = (
    "交易时间,交易分类,交易对方,商品说明,收/支,金额,收/付款方式,交易状态\n"
    + "2026-01-01 08:00:00,转账,示例商户,备注,支出,12.00,余额,交易成功\n" * 30
).encode("gbk")


def _encrypted(tmp_path: Path, password: str) -> Path:
    """造一个口令为 ``password`` 的传统 ZipCrypto 账单包。"""
    return build(tmp_path / "bills.zip", password, PAYLOAD)


def test_filter_pinpoints_true_password(tmp_path: Path) -> None:
    """过滤器只放行真口令（含前导零），并在 10^4 空间内命中。"""
    source = _encrypted(tmp_path, "0427")
    probed = zipcrack.probe(source)
    assert probed is not None
    assert zipcrack._check_header(b"9999", probed) is None
    state = zipcrack._check_header(b"0427", probed)
    assert state is not None
    assert zipcrack._prefix_ok(state, probed.prefix) is True

    found = ""
    for value in range(10_000):
        candidate = "%04d" % value
        state = zipcrack._check_header(candidate.encode(), probed)
        if state is None or not zipcrack._prefix_ok(state, probed.prefix):
            continue
        if zipcrack._verify(str(source), probed.member, candidate):
            found = candidate
            break
    assert found == "0427"


def test_crack_end_to_end(tmp_path: Path) -> None:
    """子进程 + 多进程池的真实路径返回正确口令。"""
    source = _encrypted(tmp_path, "0427")
    result = zipcrack.crack(source, digits=4, budget_seconds=120)
    assert result is not None, "未能恢复 4 位口令"
    assert result.password == "0427"
    assert result.digits == 4


def test_unencrypted_zip_is_skipped(tmp_path: Path) -> None:
    """未加密包不做穷举，直接返回 None。"""
    plain = tmp_path / "plain.zip"
    with zipfile.ZipFile(plain, "w") as archive:
        archive.writestr("a.csv", "x")
    assert zipcrack.probe(plain) is None
    assert zipcrack.crack(plain, digits=4) is None


def test_non_numeric_password_is_not_bruteforced(tmp_path: Path) -> None:
    """非纯数字口令不在数字空间内，扫描完应放弃而不是报错。"""
    source = _encrypted(tmp_path, "demo-zip-2025")
    assert zipcrack.crack(source, digits=2, budget_seconds=60) is None


def test_extract_archive_autocracks_and_reports(tmp_path: Path, monkeypatch) -> None:
    """口令全落空时自动恢复口令、继续解压，并把结果写进 report。"""
    source = _encrypted(tmp_path, "0427")
    monkeypatch.setattr(
        channels.config,
        "get_setting",
        lambda key, default=None: 4 if key == "zip_auto_crack_digits" else default,
    )
    report: dict = {}
    paths = channels.extract_archive(
        source, ["wrong", ""], tmp_path / "out", auto_crack=True, report=report
    )
    assert report.get("cracked") is True
    assert report.get("cracked_digits") == 4
    assert len(paths) == 1
    assert paths[0].read_bytes().startswith("交易时间".encode("gbk"))


def test_extract_archive_without_autocrack_still_raises(tmp_path: Path) -> None:
    """关闭自动恢复时保持原语义：抛 2004，由导入管线记逐文件失败。"""
    source = _encrypted(tmp_path, "0427")
    with pytest.raises(Exception) as excinfo:
        channels.extract_archive(source, ["wrong"], tmp_path / "out", auto_crack=False)
    assert getattr(excinfo.value, "code", None) == 2004
