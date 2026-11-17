"""T05 自测：邮箱配置脱敏 / IMAP mock 幂等 / OCR 降级 / 密码本 / 口令门。

全部使用 fake / monkeypatch，**不连接真实邮箱、不下载真实 OCR 模型**。
本文件不触碰 ``test_qa_independent.py``（QA 并行产物）。
"""

from __future__ import annotations

import imaplib
import json
import socket
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest

from app import channels, config, db, db
from app.parsers.common import ParseError, read_pdf_rows
from app.schemas import ErrorCode

FIXTURES_DIR: Path = Path(__file__).resolve().parent / "fixtures"
MAIL_PASSWORD: str = "IMAP-AUTH-CODE-7788"
ZIP_PASSWORD: str = "demo-zip-2025"


def _labels() -> dict[str, Any]:
    """读取人工标注基准。"""
    return json.loads((FIXTURES_DIR / "labels.json").read_text(encoding="utf-8"))


def _mail_config_payload(**overrides: Any) -> dict[str, Any]:
    """构造一份完整但完全虚构的 IMAP 配置。"""
    payload: dict[str, Any] = {
        "enabled": True,
        "host": "imap.example.invalid",
        "port": 993,
        "username": "demo@example.invalid",
        "password": MAIL_PASSWORD,
        "folder": "INBOX",
        "use_ssl": True,
        "mark_as_read": False,
        "interval_minutes": 30,
    }
    payload.update(overrides)
    return payload


class FakeImap:
    """最小 IMAP 客户端 fake：记录调用、验证只读语义、按需注入失败。"""

    def __init__(
        self,
        messages: dict[str, bytes] | None = None,
        login_error: BaseException | None = None,
        fetch_error: BaseException | None = None,
    ) -> None:
        self.messages: dict[str, bytes] = messages or {}
        self.login_error: BaseException | None = login_error
        self.fetch_error: BaseException | None = fetch_error
        self.calls: list[str] = []

    def login(self, user: str, password: str) -> tuple[str, Any]:
        self.calls.append("login")
        if self.login_error is not None:
            raise self.login_error
        return "OK", [b"LOGIN completed"]

    def select(self, folder: str, readonly: bool = False) -> tuple[str, Any]:
        self.calls.append(f"select:{readonly}")
        assert readonly is True, "必须 readonly=True，避免改动邮件状态"
        return "OK", [b"1"]

    def search(self, charset: Any, criteria: str) -> tuple[str, Any]:
        self.calls.append("search")
        return "OK", [" ".join(self.messages.keys()).encode("ascii")]

    def fetch(self, uid: bytes, body: str) -> tuple[str, Any]:
        self.calls.append(f"fetch:{body}")
        assert body == "(BODY.PEEK[])", "必须使用 BODY.PEEK[]，不得设置 \\Seen"
        if self.fetch_error is not None:
            raise self.fetch_error
        raw = self.messages[uid.decode("ascii")]
        return "OK", [(b"1 (BODY[] {n}", raw), b")"]

    def logout(self) -> tuple[str, Any]:
        self.calls.append("logout")
        return "BYE", [b"LOGOUT completed"]


def _mail_bytes(attachments: list[tuple[str, bytes]], subject: str = "12月账单（合成样例）") -> bytes:
    """构造一封带附件的 RFC822 邮件（内容全部为脱敏合成数据）。"""
    message = EmailMessage()
    message["From"] = "bills@example.invalid"
    message["Subject"] = subject
    message.set_content("账单附件见下；本邮件为 pytest 合成数据。")
    for name, blob in attachments:
        message.add_attachment(
            blob, maintype="application", subtype="octet-stream", filename=name
        )
    return message.as_bytes()


def _fake_client(monkeypatch: pytest.MonkeyPatch, fake: FakeImap) -> None:
    """把 IMAP 客户端工厂替换为 fake。"""
    monkeypatch.setattr(channels, "_default_imap_client", lambda cfg: fake)


# ---------------------------------------------------------------------------
# F1 / F2：邮箱配置与密码本脱敏
# ---------------------------------------------------------------------------
def test_mail_config_is_encrypted_and_masked(client) -> None:
    """F1：授权码 Fernet 密文入库，API 只回 ``secret_configured``。"""
    response = client.put("/api/mail/config", json=_mail_config_payload())
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["secret_configured"] is True
    assert "password" not in data
    assert "secret_cipher" not in data
    assert MAIL_PASSWORD not in response.text

    fetched = client.get("/api/mail/config").json()["data"]
    assert fetched["secret_configured"] is True
    assert fetched["host"] == "imap.example.invalid"
    assert MAIL_PASSWORD not in json.dumps(fetched, ensure_ascii=False)

    from app.db import connect

    connection = connect()
    try:
        cipher = connection.execute(
            "SELECT secret_cipher FROM mail_config WHERE id = 1"
        ).fetchone()[0]
    finally:
        connection.close()
    assert cipher and cipher != MAIL_PASSWORD
    assert config.SecretStore().decrypt(str(cipher)) == MAIL_PASSWORD


def test_secret_book_never_returns_plaintext(client) -> None:
    """F1/F2：密码本只回名称 + configured/has_value，明文不出现在任何响应或日志。"""
    created = client.post(
        "/api/secrets", json={"key": "zip:demo", "value": "ZIP-SECRET-2468"}
    )
    assert created.status_code == 200
    item = created.json()["data"]
    assert item["configured"] is True and item["has_value"] is True
    assert "value" not in item and "cipher" not in item
    assert "ZIP-SECRET-2468" not in created.text

    listed = client.get("/api/secrets")
    assert listed.status_code == 200
    assert listed.json()["data"][0]["key"] == "zip:demo"
    assert "ZIP-SECRET-2468" not in listed.text

    from app.db import connect

    connection = connect()
    try:
        cipher = connection.execute(
            "SELECT cipher FROM secrets WHERE key = 'zip:demo'"
        ).fetchone()[0]
    finally:
        connection.close()
    assert cipher != "ZIP-SECRET-2468"
    assert config.SecretStore().decrypt(str(cipher)) == "ZIP-SECRET-2468"

    removed = client.delete("/api/secrets/zip:demo")
    assert removed.status_code == 200
    assert client.get("/api/secrets").json()["data"] == []


# ---------------------------------------------------------------------------
# E1：测试连接错误码 + mock 立即拉取幂等
# ---------------------------------------------------------------------------
def test_mail_test_connection_error_codes(client, monkeypatch) -> None:
    """4002 配置缺失 / 4001 连接失败 / 4003 超时 / 0 成功。"""
    missing = client.post("/api/mail/test")
    assert missing.status_code == 200
    assert missing.json()["code"] == int(ErrorCode.MAIL_CONFIG_MISSING)
    assert missing.json()["data"]["success"] is False

    assert client.put("/api/mail/config", json=_mail_config_payload()).status_code == 200

    _fake_client(monkeypatch, FakeImap())
    success = client.post("/api/mail/test")
    assert success.json()["code"] == 0
    assert success.json()["data"]["success"] is True

    _fake_client(monkeypatch, FakeImap(login_error=imaplib.IMAP4.error("auth failed")))
    failed = client.post("/api/mail/test")
    assert failed.json()["code"] == int(ErrorCode.MAIL_CONNECTION_FAILED)
    assert "auth failed" in failed.json()["data"]["message"]

    _fake_client(monkeypatch, FakeImap(login_error=socket.timeout("timed out")))
    timeout = client.post("/api/mail/test")
    assert timeout.json()["code"] == int(ErrorCode.MAIL_TIMEOUT)
    assert MAIL_PASSWORD not in timeout.text


def test_mail_pull_mock_is_idempotent_and_readonly(client, monkeypatch) -> None:
    """E1：BODY.PEEK 不改已读态、不删信、不重复导入同一封邮件。"""
    assert client.put("/api/mail/config", json=_mail_config_payload()).status_code == 200
    wechat_bytes = (FIXTURES_DIR / "wechat.csv").read_bytes()
    raw = _mail_bytes([("wechat.csv", wechat_bytes)])
    fake = FakeImap({"1001": raw})
    _fake_client(monkeypatch, fake)

    first = client.post("/api/mail/pull", json={"trigger": "manual"})
    assert first.status_code == 200
    body = first.json()
    assert body["code"] == 0
    assert body["data"]["files_found"] == 1
    assert body["data"]["files_imported"] == 1
    assert len(body["data"]["import_ids"]) == 1

    from app.db import connect

    connection = connect()
    try:
        assert connection.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 8
        assert connection.execute("SELECT COUNT(*) FROM v_effective_transactions").fetchone()[0] == 5
        processed = connection.execute(
            "SELECT value FROM settings WHERE key = ?", (channels.MailService._uids_key("INBOX"),)
        ).fetchone()[0]
    finally:
        connection.close()
    assert "1001" in str(processed)

    logs = client.get("/api/mail/logs?page=1&size=20").json()["data"]
    assert logs["total"] == 1
    assert logs["items"][0]["mails_scanned"] == 1
    assert logs["items"][0]["status"] in ("success", "partial")
    assert any("processed_uids" in str(entry) for entry in logs["items"][0]["detail"])

    assert "fetch:(BODY.PEEK[])" in fake.calls
    assert "select:True" in fake.calls
    assert not any(call.startswith(("store", "expunge", "close")) for call in fake.calls)

    second = client.post("/api/mail/pull", json={"trigger": "manual"})
    assert second.status_code == 200
    assert second.json()["code"] == 0
    assert second.json()["data"]["files_found"] == 0
    assert second.json()["data"]["files_imported"] == 0
    connection = connect()
    try:
        assert connection.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 8
    finally:
        connection.close()


def test_mail_rules_crud_and_pull_without_config(client) -> None:
    """规则 CRUD + 未配置邮箱时立即拉取返回 4002 并写失败日志。"""
    created = client.post(
        "/api/mail/rules",
        json={"name": "微信账单", "sender_pattern": "*@example.invalid",
              "subject_pattern": "*账单*", "source_hint": "wechat",
              "enabled": True, "priority": 10},
    )
    assert created.status_code == 200
    rule_id = int(created.json()["data"]["id"])
    assert len(client.get("/api/mail/rules").json()["data"]) == 1
    updated = client.patch(
        f"/api/mail/rules/{rule_id}",
        json={"name": "微信账单", "sender_pattern": "*@example.invalid",
              "subject_pattern": "*对账单*", "source_hint": "wechat",
              "enabled": False, "priority": 5},
    )
    assert updated.json()["data"]["enabled"] is False
    assert client.delete(f"/api/mail/rules/{rule_id}").status_code == 200
    assert client.get("/api/mail/rules").json()["data"] == []

    pull = client.post("/api/mail/pull")
    assert pull.status_code == 200
    assert pull.json()["code"] == int(ErrorCode.MAIL_CONFIG_MISSING)
    logs = client.get("/api/mail/logs").json()["data"]
    assert logs["items"][0]["status"] == "failed"


# ---------------------------------------------------------------------------
# E2：OCR 降级 5001/5002 + 手工录入入账
# ---------------------------------------------------------------------------
def test_ocr_unavailable_degrades_to_manual_entry(client) -> None:
    """5001：HTTP 200 + 空候选；随后手工新增 / 校对 / 确认入账。"""
    image = (FIXTURES_DIR / "wechat_screenshot.png").read_bytes()
    created = client.post(
        "/api/ocr/jobs",
        files={"image": ("wechat_screenshot.png", image, "image/png")},
        data={"source_hint": "wechat"},
    )
    assert created.status_code == 200
    body = created.json()
    assert body["code"] in (
        int(ErrorCode.OCR_UNAVAILABLE), int(ErrorCode.OCR_FAILED)
    )
    assert body["data"]["candidates"] == []
    job_id = int(body["data"]["job"]["id"])
    assert body["data"]["job"]["status"] == "failed"

    added = client.post(
        f"/api/ocr/jobs/{job_id}/candidates",
        json={
            "occurred_at": "2025-12-01 08:30:00", "amount": "38.00",
            "direction": "expense", "merchant": "示例餐饮店",
            "title": "午餐", "category": "餐饮", "note": "手工录入",
        },
    )
    assert added.status_code == 200
    candidate = added.json()["data"]
    assert candidate["amount"] == "38.00"
    assert candidate["row_status"] == "edited"

    patched = client.patch(
        f"/api/ocr/candidates/{candidate['id']}",
        json={"amount": "42.50", "merchant": "示例超市"},
    )
    assert patched.status_code == 200
    assert patched.json()["data"]["amount"] == "42.50"

    committed = client.post(
        f"/api/ocr/jobs/{job_id}/commit",
        json={"candidate_ids": [candidate["id"]], "discard_others": True},
    )
    assert committed.status_code == 200
    assert committed.json()["data"]["inserted_rows"] == 1

    txns = client.get("/api/transactions?sources=ocr").json()["data"]
    assert txns["total"] == 1
    assert txns["items"][0]["amount"] == "42.50"
    assert txns["items"][0]["merchant"] == "示例超市"
    assert txns["items"][0]["source"] == "ocr"

    job = client.get(f"/api/ocr/jobs/{job_id}").json()["data"]
    assert job["candidates"][0]["row_status"] == "committed"


def test_ocr_fake_provider_success_and_5002(client, monkeypatch) -> None:
    """fake Provider：成功识别 >=1 条候选；识别异常时降级 5002。"""
    from app import config as app_config

    monkeypatch.setattr(app_config, "ocr_enabled", lambda: True)
    monkeypatch.setattr(channels.RapidOcrProvider, "available", lambda self: True)
    monkeypatch.setattr(channels.RapidOcrProvider, "load", lambda self: None)
    monkeypatch.setattr(channels.RapidOcrProvider, "unload", lambda self: None)
    lines = [
        channels.OcrLine("2025-12-01 08:30 示例餐饮店 午餐 ¥38.00", 0.92),
        channels.OcrLine("2025-12-02 12:15 示例便利店 饮料 -6.50", 0.88),
    ]
    monkeypatch.setattr(
        channels.RapidOcrProvider, "recognize", lambda self, data: lines
    )
    image = (FIXTURES_DIR / "wechat_screenshot.png").read_bytes()
    created = client.post(
        "/api/ocr/jobs",
        files={"image": ("wechat_screenshot.png", image, "image/png")},
    )
    assert created.status_code == 200
    body = created.json()
    assert body["code"] == 0
    assert len(body["data"]["candidates"]) >= 1
    job_id = int(body["data"]["job"]["id"])
    assert body["data"]["job"]["status"] == "success"
    assert body["data"]["candidates"][0]["amount"] in ("38.00", "6.50")

    def broken(self: Any, data: bytes) -> list[channels.OcrLine]:
        del self, data
        raise RuntimeError("fake OCR engine crashed")

    monkeypatch.setattr(channels.RapidOcrProvider, "recognize", broken)
    failed = client.post(
        "/api/ocr/jobs",
        files={"image": ("wechat_screenshot.png", image, "image/png")},
    )
    assert failed.status_code == 200
    assert failed.json()["code"] == int(ErrorCode.OCR_FAILED)
    assert failed.json()["data"]["candidates"] == []

    providers = client.get("/api/ocr/providers").json()["data"]
    assert "concurrency_limit" in providers and providers["concurrency_limit"] == 1
    assert isinstance(providers["providers"], list)
    assert client.get(f"/api/ocr/jobs/{job_id}").status_code == 200


# ---------------------------------------------------------------------------
# A3/A4：health 字段 / 访问口令 1002
# ---------------------------------------------------------------------------
def test_health_reflects_optional_capabilities(client) -> None:
    """health 正确反映 ocr_available / mail_configured / access_required。"""
    health = client.get("/api/health").json()
    assert health["code"] == 0
    assert health["status"] == "ok"
    assert health["data"]["status"] == "ok"
    assert health["data"]["ocr_available"] is False
    assert health["data"]["mail_configured"] is False
    assert health["data"]["access_required"] is False
    assert health["data"]["schema_version"] == db.SCHEMA_VERSION
    assert health["data"]["frontend_available"] is False
    assert health["data"]["timezone"] == "Asia/Shanghai"

    assert client.put("/api/mail/config", json=_mail_config_payload()).status_code == 200
    assert client.get("/api/health").json()["data"]["mail_configured"] is True

    scheduler = client.post("/api/mail/scheduler/reload").json()
    assert scheduler["code"] == 0
    # 测试环境 DISABLE_SCHEDULER=1，绝不注册后台作业
    assert scheduler["data"]["registered"] is False
    assert client.get("/api/mail/scheduler").json()["data"]["scheduler_allowed"] is False


def test_access_guard_returns_1002(monkeypatch) -> None:
    """口令启用时 /api/* 返回 1002；/api/health 与静态资源放行。"""
    from fastapi.testclient import TestClient

    from app.main import create_app

    monkeypatch.setenv("ACCESS_TOKEN", "guard-token-7788")
    with TestClient(create_app()) as guarded:
        denied = guarded.get("/api/meta/enums")
        assert denied.status_code == 401
        assert denied.json()["code"] == int(ErrorCode.UNAUTHORIZED)
        assert "guard-token-7788" not in denied.text

        allowed = guarded.get(
            "/api/meta/enums", headers={"X-Access-Token": "guard-token-7788"}
        )
        assert allowed.status_code == 200
        assert allowed.json()["code"] == 0

        assert guarded.get("/api/health").status_code == 200
        assert guarded.get("/").status_code == 200  # 降级提示页仍可访问


# ---------------------------------------------------------------------------
# fixtures：PDF 文本表格 / 加密 ZIP / 合成截图
# ---------------------------------------------------------------------------
def test_cmb_pdf_fixture_matches_labels(repo) -> None:
    """cmb.pdf 通过 pdfplumber 提取 6 行，标注与 cmb.csv 完全一致。"""
    rows = read_pdf_rows(FIXTURES_DIR / "cmb.pdf")
    assert len(rows) == 7  # 1 表头 + 6 数据行
    assert rows[0] == ["交易日", "记账日", "交易摘要", "交易金额", "卡号末四位", "交易币种"]
    expected = _labels()["files"]["cmb.pdf"]["rows"]
    assert len(rows) - 1 == len(expected)
    assert rows[1][0] == expected[0]["occurred_date"]
    assert rows[1][3] == "-38.00"

    from app.services import ImportContext, ImportService

    batch = ImportService(repo).run(
        [FIXTURES_DIR / "cmb.pdf"], ImportContext(source_hint="cmb")
    )
    assert batch.files[0].status == "success"
    assert batch.files[0].inserted_rows == 6
    assert repo.scalar("SELECT COUNT(*) FROM v_effective_transactions") == 5


def test_encrypted_zip_fixture_roundtrip(client, tmp_path: Path) -> None:
    """传统 ZipCrypto：正确密码可解密导入；缺密码返回 2004。"""
    labels = _labels()["files"]["encrypted_bills.zip"]
    password = str(labels["password"])
    archive = FIXTURES_DIR / "encrypted_bills.zip"

    extracted = channels.extract_archive(archive, [password], tmp_path / "ok")
    assert len(extracted) == 1
    assert extracted[0].read_bytes().startswith(b"\xef\xbb\xbf")

    with pytest.raises(ParseError) as bad:
        channels.extract_archive(archive, [], tmp_path / "bad")
    assert bad.value.code == int(ErrorCode.ENCRYPTED_PASSWORD_REQUIRED)

    good = client.post(
        "/api/imports/upload",
        files=[("files", ("encrypted_bills.zip", archive.read_bytes(), "application/zip"))],
        data={"zip_password": password, "source_hint": ""},
    )
    assert good.status_code == 200
    assert good.json()["data"]["inserted_rows"] == 8

    wrong = client.post(
        "/api/imports/upload",
        files=[("files", ("encrypted_bills.zip", archive.read_bytes(), "application/zip"))],
        data={"zip_password": "not-the-password"},
    )
    assert wrong.status_code == 200
    assert wrong.json()["data"]["files"][0]["status"] == "failed"
    assert wrong.json()["data"]["files"][0]["code"] == int(
        ErrorCode.ENCRYPTED_PASSWORD_REQUIRED
    )


def test_screenshot_and_labels_are_synthetic() -> None:
    """PNG 可被 PIL 打开；labels.json 明确为脱敏合成数据。"""
    from PIL import Image

    image = Image.open(FIXTURES_DIR / "wechat_screenshot.png")
    assert image.size[0] >= 320 and image.size[1] >= 200
    labels = _labels()
    assert "脱敏合成" in labels["note"]
    assert labels["files"]["wechat_screenshot.png"]["source"] == "wechat"
    assert labels["files"]["cmb.pdf"]["password"] == ""
