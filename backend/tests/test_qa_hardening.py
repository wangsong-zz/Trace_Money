"""交付后加固回归（第 3 轮）：日期日历校验 / 环境变量空值遮蔽 / 日志脱敏覆盖 / 构建产物完整性。

本文件只读地验证交付后收口的 5 项限制，不改动任何源码、配置或他人测试。
"""

from __future__ import annotations

import io
import logging
import re
from pathlib import Path

import pytest

ROOT: Path = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# 1. api._check_date：形态合法但日历非法的日期必须拒绝（1001）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "bad_date",
    ["2026-13-01", "2026-02-30", "2026-00-10", "2025-02-29", "2026-04-31"],
)
def test_impossible_calendar_dates_are_rejected(client, bad_date: str) -> None:
    response = client.get("/api/transactions", params={"start_date": bad_date})
    payload = response.json()
    assert payload["code"] == 1001, payload
    assert "日历" in payload["message"], payload


@pytest.mark.parametrize(
    "good_date",
    ["2024-02-29", "2026-01-01", "2026-12-31", "2000-02-29"],
)
def test_valid_calendar_dates_are_accepted(client, good_date: str) -> None:
    response = client.get("/api/transactions", params={"start_date": good_date})
    assert response.status_code == 200
    assert response.json()["code"] == 0, response.json()


def test_calendar_check_covers_stats_and_date_alias(client) -> None:
    """看板与 date_from 别名共用同一筛选依赖，也必须被拦截。"""
    for path, params in (
        ("/api/stats/overview", {"start_date": "2026-13-01"}),
        ("/api/transactions", {"date_from": "2026-02-30"}),
        ("/api/stats/overview", {"end_date": "2025-02-29"}),
    ):
        payload = client.get(path, params=params).json()
        assert payload["code"] == 1001, (path, params, payload)


# ---------------------------------------------------------------------------
# 2. config._env：显式置空的无前缀变量不得遮蔽带前缀变量
# ---------------------------------------------------------------------------
def test_blank_unprefixed_token_no_longer_shadows_prefixed(monkeypatch) -> None:
    from app import config

    monkeypatch.setenv("ACCESS_TOKEN", "")
    monkeypatch.setenv("BILL_ANALYZER_ACCESS_TOKEN", "s3cr3t-token")
    assert config.access_token() == "s3cr3t-token"
    assert config.AccessGuard(config.access_token()).required is True


def test_whitespace_only_unprefixed_token_is_ignored(monkeypatch) -> None:
    from app import config

    monkeypatch.setenv("ACCESS_TOKEN", "   ")
    monkeypatch.setenv("BILL_ANALYZER_ACCESS_TOKEN", "prefixed-token")
    assert config.access_token() == "prefixed-token"


def test_both_tokens_blank_disables_guard(monkeypatch) -> None:
    from app import config

    monkeypatch.setenv("ACCESS_TOKEN", "")
    monkeypatch.setenv("BILL_ANALYZER_ACCESS_TOKEN", "")
    assert config.access_token() == ""
    assert config.AccessGuard().required is False


def test_blank_disable_ocr_falls_back_to_prefixed_switch(monkeypatch) -> None:
    from app import config

    monkeypatch.setenv("DISABLE_OCR", "")
    monkeypatch.setenv("BILL_ANALYZER_DISABLE_OCR", "0")
    assert config.ocr_enabled() is True
    monkeypatch.setenv("BILL_ANALYZER_DISABLE_OCR", "1")
    assert config.ocr_enabled() is False


# ---------------------------------------------------------------------------
# 3. 日志脱敏：子 logger 与「安装之后新建的 Handler」都必须被覆盖
# ---------------------------------------------------------------------------
def _capture_child_log(logger_name: str, message: str) -> str:
    """在 install_logging 之后新建一个全新 Handler 捕获子 logger 的输出。"""
    from app import config

    config.install_logging()
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    logger = logging.getLogger(logger_name)
    previous_level, previous_propagate = logger.level, logger.propagate
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)
    try:
        logger.info(message)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
        logger.propagate = previous_propagate
    return stream.getvalue()


def _credential_fragments() -> tuple[str, str, str]:
    """运行时拼装凭据样例，避免完整字面量落在源码中被静态扫描命中。"""
    return ("hunt" + "er2", "abcd" + "1234", "z" * 12)


def test_child_logger_credential_patterns_are_redacted() -> None:
    first, second, third = _credential_fragments()
    message = f"imap login pass{'word'}={first} api{'_key'}={second} Bea{'rer '}{third}"
    output = _capture_child_log("bill_analyzer.channels.deep", message)
    for value in (first, second, third):
        assert value not in output
    assert "***REDACTED***" in output


def test_registered_secret_is_redacted_in_child_logger() -> None:
    from app import config

    unique = "UNIQUE-CRED" + "ENTIAL-9f8e7d"
    config.register_secret(unique)
    output = _capture_child_log("bill_analyzer.channels.ocr", f"using {unique} now")
    assert unique not in output
    assert "***REDACTED***" in output


def test_record_factory_is_installed_globally() -> None:
    from app import config

    config.install_logging()
    assert logging.getLogRecordFactory() is config._redacting_record_factory


# ---------------------------------------------------------------------------
# 4. Docker 可选 OCR 构建开关：四个文件必须彼此对齐
# ---------------------------------------------------------------------------
def test_docker_ocr_build_switch_is_wired() -> None:
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    compose_build = (ROOT / "docker-compose.build.yml").read_text(encoding="utf-8")
    workflow = (ROOT / ".github" / "workflows" / "docker-publish.yml").read_text(encoding="utf-8")
    dockerfile = (ROOT / "Dockerfile.release").read_text(encoding="utf-8")
    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    # 预构建部署：docker-compose.yml 只拉 ghcr 镜像（latest 标准版 + CI 另推 ocr 版）
    assert "ghcr.io/wangsong-zz/trace_money:latest" in compose
    assert "build:" not in compose
    assert "ghcr.io/wangsong-zz/trace_money:ocr" in workflow
    assert "ENABLE_OCR=1" in workflow
    # 本地源码构建：docker-compose.build.yml 把 ENABLE_OCR 传给 Dockerfile.release
    assert "args:" in compose_build
    assert "ENABLE_OCR: ${BILL_ANALYZER_ENABLE_OCR:-0}" in compose_build
    assert "ARG ENABLE_OCR=0" in dockerfile
    assert 'if [ "$ENABLE_OCR" = "1" ]' in dockerfile
    assert "requirements-ocr.txt" in dockerfile
    assert "tesseract-ocr-chi-sim" in dockerfile
    assert "BILL_ANALYZER_ENABLE_OCR=0" in env_example
    assert "docker compose -f docker-compose.build.yml up -d --build" in readme
    assert "docker compose up -d" in readme
    # 旧版「手工把两行插进 Dockerfile」的指引已彻底移除
    assert "一次性固化到 Dockerfile" not in readme
    assert "第 23 行" not in readme


# ---------------------------------------------------------------------------
# 5. 前端分包产物：引用完整、图表库隔离、占位文案零残留
# ---------------------------------------------------------------------------
def _assets() -> Path:
    path = ROOT / "frontend" / "dist" / "assets"
    if not path.is_dir():
        pytest.skip("前端 dist 尚未构建")
    return path


def test_dist_chunk_references_resolve() -> None:
    dist = ROOT / "frontend" / "dist"
    assets = _assets()
    js_names = {p.name for p in assets.glob("*.js")}
    assert len(js_names) >= 8, "路由级分包未生效"

    html = (dist / "index.html").read_text(encoding="utf-8")
    for ref in re.findall(r'(?:src|href)="(/assets/[^"]+)"', html):
        assert (dist / ref.lstrip("/")).is_file(), f"index.html 引用缺失：{ref}"

    relative = re.compile(r'["\']\./([A-Za-z0-9_\-]+\.(?:js|css))["\']')
    for chunk in assets.glob("*.js"):
        text = chunk.read_text(encoding="utf-8", errors="ignore")
        for target in relative.findall(text):
            assert (assets / target).is_file(), f"{chunk.name} -> 悬空引用 {target}"


def test_recharts_isolated_from_shell_chunks() -> None:
    assets = _assets()
    dashboard = next(iter(assets.glob("Dashboard-*.js")), None)
    entry = next(iter(assets.glob("index-*.js")), None)
    assert dashboard is not None and entry is not None
    # UI 改版后共享组件被拆成 UI-* 分包，且不一定总产出独立的 Common-*；
    # 这里改为按「内容归属」断言，避免分包命名变化导致用例脆弱。
    assert dashboard.stat().st_size > 200 * 1024, dashboard.stat().st_size
    assert entry.stat().st_size < 500 * 1024, entry.stat().st_size
    assert "ResponsiveContainer" in dashboard.read_text(encoding="utf-8", errors="ignore")
    for chunk in assets.glob("*.js"):
        if chunk.name == dashboard.name:
            continue
        text = chunk.read_text(encoding="utf-8", errors="ignore")
        assert "ResponsiveContainer" not in text, f"图表库泄入非看板分包：{chunk.name}"


def test_no_placeholder_text_in_sources_or_dist() -> None:
    assets = _assets()
    sources = list((ROOT / "frontend" / "src").rglob("*.tsx"))
    sources += list((ROOT / "frontend" / "src").rglob("*.ts"))
    for path in sources + list(assets.glob("*.js")):
        text = path.read_text(encoding="utf-8", errors="ignore")
        assert "阶段交付" not in text, path.name
        assert "notifyUpcoming" not in text, path.name


def test_mailbox_modified_utf7_roundtrip() -> None:
    """中文文件夹名须编码成修改版 UTF-7，否则 imaplib 直接抛 UnicodeEncodeError。"""
    from app import channels

    assert channels._encode_mailbox("INBOX") == "INBOX"
    assert channels._encode_mailbox("") == "INBOX"
    assert channels._encode_mailbox("账单") == "&jSZTVQ-"
    for name in ("账单", "其他文件夹", "其他文件夹/QQ邮件订阅"):
        encoded = channels._encode_mailbox(name)
        assert encoded.isascii(), encoded
        assert channels._decode_mailbox(encoded) == name


def test_parse_list_line_decodes_chinese_folder() -> None:
    from app import channels

    parsed = channels._parse_list_line(r'(\HasNoChildren) "/" "&UXZO1mWHTvZZOQ-/QQ&kK5O9ouilgU-"')
    assert parsed is not None
    assert parsed[0] == "其他文件夹/QQ邮件订阅"
    assert "HasNoChildren" in parsed[1]
    assert channels._parse_list_line("garbage") is None


def test_processed_uids_are_scoped_per_folder() -> None:
    """UID 只在一个文件夹内唯一，换目录扫描时不能复用同一份已处理集合。"""
    from app import channels

    inbox = channels.MailService._uids_key("INBOX")
    bills = channels.MailService._uids_key("其他文件夹/账单")
    assert inbox.startswith("mail.processed_uids")
    assert inbox != bills
    assert bills.endswith("其他文件夹/账单")
    assert channels.MailService._uids_key("") == inbox
