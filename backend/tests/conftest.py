"""pytest 公共夹具：临时 DATA_DIR + 独立 SQLite + TestClient。

默认关闭定时调度与 OCR（纯离线、无后台副作用），静态目录指向不存在的路径，
用于验证「不构建前端时 /api 完整可用」的降级提示页。
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from typing import Iterator

import pytest

BACKEND_DIR: Path = Path(__file__).resolve().parents[1]
FIXTURES_DIR: Path = Path(__file__).resolve().parent / "fixtures"
FIXTURE_FILES: tuple[str, ...] = (
    "wechat.csv", "alipay.csv", "alipay.xlsx", "cmb.csv", "cmb.xlsx", "labels.json",
    # T05：招行 PDF 文本表格 / 合成截图 / 传统 ZipCrypto 加密附件
    "cmb.pdf", "wechat_screenshot.png", "encrypted_bills.zip",
    # 中国银行多页流水（明文 + RC4-40/R3 加密，口令 123456）
    "boc_statement.pdf", "boc_statement_encrypted.pdf",
)

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


@pytest.fixture(scope="session", autouse=True)
def ensure_fixtures() -> None:
    """缺失时自动生成脱敏合成 fixtures（无需手工预跑脚本）。"""
    if all((FIXTURES_DIR / name).is_file() for name in FIXTURE_FILES):
        return
    script = FIXTURES_DIR / "make_fixtures.py"
    spec = importlib.util.spec_from_file_location("bill_fixtures_generator", script)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 fixtures 生成脚本：{script}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.main()


@pytest.fixture(autouse=True)
def isolated_environment(tmp_path: Path) -> Iterator[Path]:
    """每个用例独占数据目录与 SQLite 库，避免用例间状态串扰。"""
    data_root = tmp_path / "data"
    data_root.mkdir(parents=True, exist_ok=True)
    os.environ["DATA_DIR"] = str(data_root)
    os.environ["DB_PATH"] = str(data_root / "bill.db")
    os.environ["STATIC_DIR"] = str(tmp_path / "dist_missing")
    os.environ["BILL_ANALYZER_DATA_DIR"] = str(data_root)
    os.environ["BILL_ANALYZER_STATIC_DIR"] = str(tmp_path / "dist_missing")
    os.environ["ACCESS_TOKEN"] = ""
    os.environ["BILL_ANALYZER_ACCESS_TOKEN"] = ""
    os.environ["BILL_ANALYZER_DISABLE_SCHEDULER"] = "1"
    os.environ["BILL_ANALYZER_DISABLE_OCR"] = "1"
    # 加密附件仍会走一遍自动口令恢复，但把空间压到 2 位，避免用例里跑满 10^6
    os.environ["BILL_ANALYZER_ZIP_AUTO_CRACK_DIGITS"] = "2"
    yield data_root


@pytest.fixture()
def repo(isolated_environment: Path):
    """已建表的 Repository。"""
    from app.db import Repository, init_database

    init_database()
    repository = Repository()
    try:
        yield repository
    finally:
        repository.close()


@pytest.fixture()
def client(isolated_environment: Path):
    """FastAPI TestClient（触发 lifespan 建库迁移）。"""
    from fastapi.testclient import TestClient
    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


@pytest.fixture()
def access_client(isolated_environment: Path, monkeypatch: pytest.MonkeyPatch):
    """带 env 播种口令的 TestClient：用于 S0「首启 + env 非空」场景。

    ``isolated_environment`` 的 env 置空语义完全不变；此处只在该用例内
    覆盖带前缀变量，让 ``create_app()`` 构造 store 时读到播种种子。
    """
    from fastapi.testclient import TestClient
    from app.main import create_app

    monkeypatch.setenv("ACCESS_TOKEN", "")
    monkeypatch.setenv("BILL_ANALYZER_ACCESS_TOKEN", "seed-token-12345")
    with TestClient(create_app()) as test_client:
        yield test_client, "seed-token-12345"
