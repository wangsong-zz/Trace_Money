"""QA 第 2 轮独立回归：T05 通道全链路 + 第 1 轮核心结论防破坏。

边界：仅新增本文件；不改任何源码 / 前端 / 他人测试 / 文档。
数据全部为本文件自造的脱敏合成样例，不复用 ``test_api.py`` 的用例与常量。
所有网络行为用 SpyImap / monkeypatch 注入，不连真实邮箱、不加载 OCR 模型。
"""

from __future__ import annotations

import ast
import imaplib
import io
import json
import logging
import re
import socket
from contextlib import contextmanager
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Iterator

import pytest

from app import channels, config
from app.db import connect
from app.schemas import ErrorCode, MailConfigOut, SecretOut

BACKEND_DIR: Path = Path(__file__).resolve().parents[1]
APP_DIR: Path = BACKEND_DIR / "app"
FRONTEND_DIR: Path = BACKEND_DIR.parent / "frontend"
FIXTURES_DIR: Path = Path(__file__).resolve().parent / "fixtures"

# 故意包含 URL / shell / JSON 敏感字符，验证加密与脱敏不依赖字符白名单
MAIL_PASSWORD: str = "QA:p@ss/word?#&=中'"
SECRET_VALUE: str = "z!p@2025#中文'&=?"
CSV_HEADER: str = (
    "交易时间,金额(元),收/支,交易对方,商品,交易单号,支付方式,当前状态,备注\n"
)
LOG_METHODS: frozenset[str] = frozenset(
    {"debug", "info", "warning", "error", "exception", "critical"}
)


# ---------------------------------------------------------------------------
# 公共夹具 / 工具
# ---------------------------------------------------------------------------
@contextmanager
def _connection() -> Iterator[Any]:
    """短连接直读 SQLite，断言绕过 API 的落库真相。"""
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


def _csv_bytes(serial: str, amount: str = "12.34", merchant: str = "QA便利店") -> bytes:
    """自造一行账单 CSV（文件名中性，来源完全由 source_hint / 名称决定）。"""
    row = (
        f"2025-10-08 12:34:56,{amount},支出,{merchant},QA饮料,"
        f"{serial},零钱,支付成功,QA第2轮合成\n"
    )
    return (CSV_HEADER + row).encode("utf-8-sig")


def _mail_bytes(
    attachments: list[tuple[str, bytes]],
    sender: str = "bills@qa.invalid",
    subject: str = "QA合成账单",
) -> bytes:
    """构造 RFC822 邮件，附件名为中性名，避免文件名触发来源识别。"""
    message = EmailMessage()
    message["From"] = sender
    message["Subject"] = subject
    message.set_content("QA 第 2 轮独立回归合成邮件，无任何真实凭据。")
    for name, blob in attachments:
        message.add_attachment(
            blob, maintype="application", subtype="octet-stream", filename=name
        )
    return message.as_bytes()


class SpyImap:
    """记录全部调用的假 IMAP 客户端；写状态方法一旦被调用即留痕。"""

    def __init__(
        self,
        messages: dict[str, bytes] | None = None,
        login_error: BaseException | None = None,
    ) -> None:
        self.messages: dict[str, bytes] = messages or {}
        self.login_error: BaseException | None = login_error
        self.calls: list[tuple[Any, ...]] = []

    def login(self, user: str, password: str) -> tuple[str, Any]:
        self.calls.append(("login", user, password))
        if self.login_error is not None:
            raise self.login_error
        return "OK", [b"LOGIN completed"]

    def select(self, folder: str, readonly: bool = False) -> tuple[str, Any]:
        self.calls.append(("select", folder, readonly))
        return "OK", [b"1"]

    def search(self, charset: Any, criteria: str) -> tuple[str, Any]:
        self.calls.append(("search", charset, criteria))
        return "OK", [" ".join(self.messages).encode("ascii")]

    def fetch(self, uid: bytes, spec: str) -> tuple[str, Any]:
        self.calls.append(("fetch", uid, spec))
        raw = self.messages[uid.decode("ascii")]
        return "OK", [(b"1 (BODY[] {%d}" % len(raw), raw), b")"]

    def store(self, *args: Any, **kwargs: Any) -> tuple[str, Any]:
        self.calls.append(("store", args, kwargs))
        return "NO", []

    def expunge(self) -> tuple[str, Any]:
        self.calls.append(("expunge",))
        return "OK", []

    def close(self) -> tuple[str, Any]:
        self.calls.append(("close",))
        return "OK", []

    def logout(self) -> tuple[str, Any]:
        self.calls.append(("logout",))
        return "BYE", [b"LOGOUT completed"]


def _inject_imap(monkeypatch: pytest.MonkeyPatch, spy: SpyImap) -> None:
    """替换模块级 IMAP 工厂；MailService 每次请求重新取该全局。"""
    monkeypatch.setattr(channels, "_default_imap_client", lambda cfg: spy)


def _mail_config(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "enabled": True,
        "host": "imap.qa.invalid",
        "port": 993,
        "username": "qa@qa.invalid",
        "password": MAIL_PASSWORD,
        "folder": "INBOX",
        "use_ssl": True,
        "mark_as_read": False,
        "interval_minutes": 30,
    }
    payload.update(overrides)
    return payload


def _assert_envelope(response: Any, code: int | None = None) -> dict[str, Any]:
    """统一契约：HTTP 200 + 恰好 {code,data,message} 三键。"""
    assert response.status_code == 200, response.text[:300]
    body = response.json()
    assert set(body) == {"code", "data", "message"}, body
    if code is not None:
        assert body["code"] == code, body
    return body


def _ok(response: Any) -> dict[str, Any]:
    """成功响应。"""
    return _assert_envelope(response, 0)


def _assert_envelope_shape(response: Any) -> dict[str, Any]:
    """业务异常响应：HTTP 可为 4xx，但不得 500，且仍是统一三键信封。"""
    assert response.status_code != 500, response.text[:300]
    body = response.json()
    assert set(body) == {"code", "data", "message"}, body
    return body


def _screenshot() -> bytes:
    return (FIXTURES_DIR / "wechat_screenshot.png").read_bytes()


def _create_degraded_job(client: Any) -> int:
    """在 DISABLE_OCR=1 下建一个可用于手工录入的任务。"""
    created = client.post(
        "/api/ocr/jobs",
        files={"image": ("qa_t05_shot.png", _screenshot(), "image/png")},
    )
    body = _assert_envelope(created)
    assert body["code"] in (int(ErrorCode.OCR_UNAVAILABLE), int(ErrorCode.OCR_FAILED))
    assert body["data"]["candidates"] == []
    job_id = int(body["data"]["job"]["id"])
    assert job_id > 0
    return job_id


# ---------------------------------------------------------------------------
# 1. 邮箱配置脱敏 / 业务码 / 统一契约
# ---------------------------------------------------------------------------
class TestMailConfigAndEnvelope:
    def test_config_masks_secret_and_blank_password_reuses_cipher(self, client, monkeypatch):
        """特殊字符授权码密文入库；GET 无明文；留空再次 PUT 沿用既有密文。"""
        _ok(client.put("/api/mail/config", json=_mail_config()))
        put_text = client.get("/api/mail/config").text
        data = client.get("/api/mail/config").json()["data"]
        assert data["secret_configured"] is True
        for banned in ("password", "secret_cipher", "cipher", MAIL_PASSWORD):
            assert banned not in data and banned not in put_text
        assert "password" not in MailConfigOut.model_fields

        with _connection() as conn:
            cipher = str(
                conn.execute("SELECT secret_cipher FROM mail_config WHERE id = 1").fetchone()[0]
            )
        assert cipher and cipher != MAIL_PASSWORD
        assert config.SecretStore().decrypt(cipher) == MAIL_PASSWORD

        # 新增业务规则（R2①）：账号变更但授权码留空必须阻断，避免沿用旧账号密文。
        blocked = client.put(
            "/api/mail/config", json=_mail_config(password="", host="imap.alt.qa.invalid")
        )
        assert blocked.status_code == 422 and blocked.json()["code"] == 1001
        assert "邮箱账号已变更" in blocked.json()["message"]

        # 原用例意图不变：账号未变、授权码留空 → 沿用既有密文。
        again = client.put("/api/mail/config", json=_mail_config(password="", interval_minutes=45))
        _ok(again)
        with _connection() as conn:
            cipher2 = str(
                conn.execute("SELECT secret_cipher FROM mail_config WHERE id = 1").fetchone()[0]
            )
        assert cipher2 == cipher, "留空授权码必须沿用已存密文，不得清空或重加密"
        fetched = client.get("/api/mail/config").json()["data"]
        assert fetched["host"] == "imap.qa.invalid"
        assert fetched["interval_minutes"] == 45
        assert fetched["secret_configured"] is True
        assert MAIL_PASSWORD not in json.dumps(fetched, ensure_ascii=False)

        spy = SpyImap()
        _inject_imap(monkeypatch, spy)
        assert _assert_envelope(client.post("/api/mail/test"), 0)["data"]["success"] is True
        logins = [call for call in spy.calls if call[0] == "login"]
        assert logins and logins[0][2] == MAIL_PASSWORD, "留空后仍须解密出原授权码登录"

    def test_test_and_pull_degrade_with_business_codes_over_http_200(self, client, monkeypatch):
        """未配置 4002 / 连接失败 4001 / 超时 4003，且全为 HTTP 200 而非 500。"""
        test_missing = client.post("/api/mail/test")
        pull_missing = client.post("/api/mail/pull")
        test_body = _assert_envelope(test_missing, int(ErrorCode.MAIL_CONFIG_MISSING))
        pull_body = _assert_envelope(pull_missing, int(ErrorCode.MAIL_CONFIG_MISSING))
        assert test_body["data"]["success"] is False
        assert pull_body["data"]["files_found"] == 0

        _ok(client.put("/api/mail/config", json=_mail_config()))
        for error, expected in (
            (imaplib.IMAP4.error("QA auth rejected"), int(ErrorCode.MAIL_CONNECTION_FAILED)),
            (socket.timeout("QA timed out"), int(ErrorCode.MAIL_TIMEOUT)),
        ):
            _inject_imap(monkeypatch, SpyImap(login_error=error))
            test_resp = client.post("/api/mail/test")
            pull_resp = client.post("/api/mail/pull", json={"trigger": "manual"})
            for response in (test_resp, pull_resp):
                _assert_envelope(response, expected)
                assert response.status_code == 200
                assert MAIL_PASSWORD not in response.text, "错误信息不得回显授权码"
        logs = client.get("/api/mail/logs?page=1&size=50").json()["data"]
        # 仅 /pull 写日志：1 次未配置 + 2 轮各 1 次连接失败/超时
        assert logs["total"] == 3
        assert all(item["status"] == "failed" for item in logs["items"])

    def test_mail_endpoints_and_rules_crud_use_uniform_envelope(self, client):
        """logs/rules/scheduler 查询与规则 CRUD 全部统一 {code,data,message}。"""
        for response in (
            client.get("/api/mail/logs"),
            client.get("/api/mail/rules"),
            client.get("/api/mail/scheduler"),
            client.post("/api/mail/scheduler/reload"),
        ):
            _assert_envelope(response)
        assert client.get("/api/mail/rules").json()["data"] == []

        rule = {
            "name": "QA规则-甲", "sender_pattern": "*@a.qa", "subject_pattern": "账单",
            "source_hint": "alipay", "enabled": True, "priority": 7,
        }
        created = _ok(client.post("/api/mail/rules", json=rule))["data"]
        assert created["source_hint"] == "alipay"
        rule_id = int(created["id"])
        updated = _ok(
            client.patch(f"/api/mail/rules/{rule_id}", json={**rule, "enabled": False,
                                                             "source_hint": "cmb"})
        )["data"]
        assert updated["enabled"] is False and updated["source_hint"] == "cmb"
        assert _ok(client.delete(f"/api/mail/rules/{rule_id}"))["data"]["id"] == rule_id
        assert client.get("/api/mail/rules").json()["data"] == []

        bad = client.post("/api/mail/rules", json={**rule, "sender_pattern": "",
                                                   "subject_pattern": ""})
        bad_hint = client.post("/api/mail/rules", json={**rule, "source_hint": "not-a-source"})
        missing = client.delete("/api/mail/rules/999999")
        for response in (bad, bad_hint, missing):
            _assert_envelope_shape(response)
        assert bad.json()["code"] == int(ErrorCode.INVALID_PARAM)
        assert bad_hint.json()["code"] == int(ErrorCode.INVALID_PARAM)
        assert missing.json()["code"] == int(ErrorCode.RESOURCE_NOT_FOUND)

    def test_invalid_pull_trigger_is_not_a_500(self, client):
        """非法 trigger 走 1001 业务异常，不是未处理异常。"""
        response = client.post("/api/mail/pull", json={"trigger": "nightly"})
        assert response.status_code == 422
        body = response.json()
        assert set(body) == {"code", "data", "message"}
        assert body["code"] == int(ErrorCode.INVALID_PARAM)


# ---------------------------------------------------------------------------
# 2. IMAP 只读 / 幂等 / 规则来源提示 / 失败隔离
# ---------------------------------------------------------------------------
class TestImapReadOnlyAndIdempotency:
    def test_fetch_uses_body_peek_and_uid_idempotency(self, client, monkeypatch):
        """BODY.PEEK[] + readonly + 不 STORE/删信；同一 UID 第二次零入库。"""
        _ok(client.put("/api/mail/config", json=_mail_config()))
        spy = SpyImap(
            {"81001": _mail_bytes([("statement.csv", _csv_bytes("QA-IDEM-1001"))],
                                  sender="bills@wechat.qa")}
        )
        _inject_imap(monkeypatch, spy)

        first = _assert_envelope(client.post("/api/mail/pull", json={"trigger": "manual"}), 0)
        assert first["data"]["files_found"] == 1
        assert first["data"]["files_imported"] == 1
        assert len(first["data"]["import_ids"]) == 1

        fetches = [call for call in spy.calls if call[0] == "fetch"]
        assert fetches and all(call[2] == "(BODY.PEEK[])" for call in fetches)
        selects = [call for call in spy.calls if call[0] == "select"]
        assert selects and all(call[2] is True for call in selects)
        assert not any(call[0] in ("store", "expunge", "close") for call in spy.calls)
        assert not any("\\Seen" in str(call) for call in spy.calls)

        with _connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM raw_transactions").fetchone()[0] == 1
            processed = str(
                conn.execute(
                    "SELECT value FROM settings WHERE key = ?", (channels.MailService._uids_key("INBOX"),)
                ).fetchone()[0]
            )
        assert "81001" in json.loads(processed)

        second = _assert_envelope(client.post("/api/mail/pull", json={"trigger": "manual"}), 0)
        assert second["data"]["files_found"] == 0
        assert second["data"]["files_imported"] == 0
        assert second["data"]["import_ids"] == []
        with _connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM raw_transactions").fetchone()[0] == 1
        latest = client.get("/api/mail/logs?page=1&size=10").json()["data"]["items"][0]
        assert latest["mails_scanned"] == 1
        assert any("已处理（幂等）" in str(entry) for entry in latest["detail"])

    def test_rule_source_hint_drives_parser_selection(self, client, monkeypatch):
        """中性文件名 + 同一张表：规则 hint=wechat/cmb 决定实际解析器与入库 source。"""
        _ok(client.put("/api/mail/config", json=_mail_config()))
        for payload in (
            {"name": "QA-W", "sender_pattern": "*@wechat.qa", "subject_pattern": "QA*",
             "source_hint": "wechat", "enabled": True, "priority": 5},
            {"name": "QA-C", "sender_pattern": "*@cmb.qa", "subject_pattern": "QA*",
             "source_hint": "cmb", "enabled": True, "priority": 10},
        ):
            _ok(client.post("/api/mail/rules", json=payload))
        spy = SpyImap({
            "82001": _mail_bytes([("statement.csv", _csv_bytes("QA-WX-9001"))],
                                 sender="bill@wechat.qa", subject="QA微信"),
            "82002": _mail_bytes([("statement.csv", _csv_bytes("QA-CMB-9001", "18.88"))],
                                 sender="bill@cmb.qa", subject="QA招行"),
        })
        _inject_imap(monkeypatch, spy)
        pulled = _assert_envelope(client.post("/api/mail/pull"), 0)["data"]
        assert pulled["files_found"] == 2 and pulled["files_imported"] == 2
        with _connection() as conn:
            sources = {row[0] for row in conn.execute("SELECT source FROM transactions")}
            hints = {row[0] for row in conn.execute("SELECT source_hint FROM imports")}
            channels_set = {row[0] for row in conn.execute("SELECT channel FROM imports")}
        assert sources == {"wechat", "cmb"}, "source_hint 必须决定解析器与入库来源"
        assert hints == {"wechat", "cmb"}
        assert channels_set == {"mail"}

    def test_no_rules_and_bad_zip_fail_only_that_attachment(self, client, monkeypatch):
        """空规则默认放行；错误密码 ZIP 只坏该文件，不影响同批 CSV 与整批流程。"""
        _ok(client.put("/api/mail/config", json=_mail_config()))
        assert client.get("/api/mail/rules").json()["data"] == []
        bad_zip = (FIXTURES_DIR / "encrypted_bills.zip").read_bytes()
        spy = SpyImap({
            "83001": _mail_bytes([("qa_wechat_good.csv", _csv_bytes("QA-ZIP-OK-2001"))],
                                 sender="bills@qa.invalid", subject="QA正常账单"),
            "83002": _mail_bytes([("locked_bills.zip", bad_zip)],
                                 sender="bills@qa.invalid", subject="QA坏包"),
        })
        _inject_imap(monkeypatch, spy)
        first = _assert_envelope(client.post("/api/mail/pull"), 0)["data"]
        assert first["files_found"] == 2
        assert first["files_imported"] == 1
        log = client.get("/api/mail/logs?page=1&size=10").json()["data"]["items"][0]
        assert log["mails_scanned"] == 2
        assert log["status"] in ("success", "partial")
        assert any(entry.get("status") == "failed" for entry in log["detail"])
        with _connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 1
            processed = json.loads(
                str(conn.execute(
                    "SELECT value FROM settings WHERE key = ?", (channels.MailService._uids_key("INBOX"),)
                ).fetchone()[0])
            )
        assert {"83001", "83002"} <= set(processed)
        second = _assert_envelope(client.post("/api/mail/pull"), 0)["data"]
        assert second["files_found"] == 0 and second["files_imported"] == 0


# ---------------------------------------------------------------------------
# 3. OCR 降级全链路
# ---------------------------------------------------------------------------
class TestOcrDegradedPipeline:
    def test_degraded_full_manual_commit_chain(self, client):
        """5001+空候选→增行→校对→软删除→入账→统一管线→视图可见。"""
        assert config.ocr_enabled() is False
        created = client.post(
            "/api/ocr/jobs",
            files={"image": ("qa_t05_shot.png", _screenshot(), "image/png")},
        )
        body = _assert_envelope(created)
        assert body["code"] in (int(ErrorCode.OCR_UNAVAILABLE), int(ErrorCode.OCR_FAILED))
        assert body["data"]["candidates"] == []
        assert body["data"]["job"]["status"] == "failed"
        job_id = int(body["data"]["job"]["id"])
        assert job_id > 0
        providers = _ok(client.get("/api/ocr/providers"))["data"]
        assert providers["enabled"] is False and providers["available"] is False
        assert providers["concurrency_limit"] == 1

        first = _ok(client.post(
            f"/api/ocr/jobs/{job_id}/candidates",
            json={"occurred_at": "2025-11-05 09:10:11", "amount": "19.90",
                  "direction": "expense", "merchant": "QA原始商户", "title": "QA原始条目",
                  "category": "餐饮", "note": "QA-A"},
        ))["data"]
        second = _ok(client.post(
            f"/api/ocr/jobs/{job_id}/candidates",
            json={"occurred_at": "2025-11-05 09:20:11", "amount": "7.30",
                  "merchant": "QA待丢弃", "title": "QA丢弃条目"},
        ))["data"]

        patched = _ok(client.patch(
            f"/api/ocr/candidates/{first['id']}",
            json={"occurred_at": "2025-11-06 10:20:30", "amount": "63.45",
                  "merchant": "校对后商户", "title": "校对后标题", "category": "购物",
                  "note": "QA-PATCH"},
        ))["data"]
        assert patched["amount"] == "63.45" and patched["merchant"] == "校对后商户"

        job = _ok(client.get(f"/api/ocr/jobs/{job_id}"))["data"]
        assert job["job"]["candidate_count"] == 2
        by_id = {item["id"]: item for item in job["candidates"]}
        assert by_id[first["id"]]["amount"] == "63.45"
        assert by_id[first["id"]]["merchant"] == "校对后商户"
        assert by_id[first["id"]]["title"] == "校对后标题"
        assert by_id[first["id"]]["category"] == "购物"
        assert by_id[first["id"]]["note"] == "QA-PATCH"
        assert by_id[first["id"]]["occurred_at"] == "2025-11-06 10:20:30"
        assert by_id[second["id"]]["amount"] == "7.30"

        deleted = _ok(client.delete(f"/api/ocr/candidates/{second['id']}"))["data"]
        assert deleted["id"] == second["id"]
        after_delete = _ok(client.get(f"/api/ocr/jobs/{job_id}"))["data"]
        assert after_delete["job"]["candidate_count"] == 1
        assert {item["id"]: item for item in after_delete["candidates"]}[second["id"]]["row_status"] == "discarded"
        assert len(after_delete["candidates"]) == 2, "DELETE 必须是软标记，不得物理删除"

        committed = _ok(client.post(
            f"/api/ocr/jobs/{job_id}/commit",
            json={"candidate_ids": [first["id"]], "discard_others": False},
        ))["data"]
        assert committed["inserted_rows"] == 1
        assert committed["committed_candidates"] == 1
        assert committed["skipped_rows"] == 0
        assert committed["import_id"] > 0

        txns = _ok(client.get("/api/transactions?sources=ocr"))["data"]
        assert txns["total"] == 1
        txn = txns["items"][0]
        assert txn["amount"] == "63.45"
        assert txn["merchant"] == "校对后商户"
        assert txn["title"] == "校对后标题"
        assert txn["category"] == "购物"
        assert txn["note"] == "QA-PATCH"
        assert txn["source"] == "ocr" and txn["direction"] == "expense"
        assert txn["occurred_at"].startswith("2025-11-06T10:20:30")

        with _connection() as conn:
            imp = dict(conn.execute(
                "SELECT * FROM imports WHERE id = ?", (committed["import_id"],)
            ).fetchone())
            assert imp["channel"] == "ocr" and imp["triggered_by"] == "ocr_commit"
            assert imp["inserted_rows"] == 1
            raw = conn.execute("SELECT * FROM raw_transactions").fetchall()
            assert len(raw) == 1 and raw[0]["source"] == "ocr"
            payload = json.loads(raw[0]["raw_payload"])
            assert payload["channel"] == "ocr" and "ocr_raw_text" in payload
            assert conn.execute(
                "SELECT COUNT(*) FROM v_effective_transactions WHERE id = ?", (txn["id"],)
            ).fetchone()[0] == 1
        final_job = _ok(client.get(f"/api/ocr/jobs/{job_id}"))["data"]
        assert {item["id"]: item for item in final_job["candidates"]}[first["id"]]["row_status"] == "committed"

    def test_empty_candidate_commit_and_repeat_commit_are_safe(self, client):
        """空候选 commit=1001；重复 commit 不 500、不重复入库。"""
        job_id = _create_degraded_job(client)
        empty = client.post(f"/api/ocr/jobs/{job_id}/commit", json={})
        assert empty.status_code != 500
        assert empty.json()["code"] == int(ErrorCode.INVALID_PARAM)
        with _connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 0

        candidate = _ok(client.post(
            f"/api/ocr/jobs/{job_id}/candidates",
            json={"occurred_at": "2025-04-05 06:07:08", "amount": "8.80",
                  "merchant": "QA幂等商户"},
        ))["data"]
        payload = {"candidate_ids": [candidate["id"]], "discard_others": True}
        assert _ok(client.post(f"/api/ocr/jobs/{job_id}/commit", json=payload))["data"]["inserted_rows"] == 1
        repeated = client.post(f"/api/ocr/jobs/{job_id}/commit", json=payload)
        assert repeated.status_code != 500
        assert repeated.json()["code"] == int(ErrorCode.INVALID_PARAM)
        with _connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM imports").fetchone()[0] == 1

    def test_disable_ocr_off_but_dependencies_missing_degrades(self, client, monkeypatch):
        """DISABLE_OCR=0 但引擎依赖缺失：5001 + 空候选 + 可用 job.id，绝不 500。"""
        monkeypatch.setenv("BILL_ANALYZER_DISABLE_OCR", "0")
        monkeypatch.setattr(channels.RapidOcrProvider, "available", lambda self: False)
        monkeypatch.setattr(channels.TesseractProvider, "available", lambda self: False)
        assert config.ocr_enabled() is True
        created = client.post(
            "/api/ocr/jobs",
            files={"image": ("qa_t05_shot.png", _screenshot(), "image/png")},
        )
        body = _assert_envelope(created, int(ErrorCode.OCR_UNAVAILABLE))
        assert body["data"]["candidates"] == []
        job_id = int(body["data"]["job"]["id"])
        assert job_id > 0
        providers = _ok(client.get("/api/ocr/providers"))["data"]
        assert providers["enabled"] is True and providers["available"] is False
        assert providers["providers"] == []
        added = _ok(client.post(
            f"/api/ocr/jobs/{job_id}/candidates",
            json={"occurred_at": "2025-03-04 05:06:07", "amount": "5.00", "merchant": "QA降级录入"},
        ))["data"]
        assert added["amount"] == "5.00"

    def test_ocr_upload_validation_never_returns_500(self, client):
        """非法扩展名 / 空图片 / 非法来源提示均为 1001，非未处理异常。"""
        cases = (
            {"files": {"image": ("a.txt", b"x", "text/plain")}},
            {"files": {"image": ("empty.png", b"", "image/png")}},
            {"files": {"image": ("s.png", _screenshot(), "image/png")},
             "data": {"source_hint": "not-a-source"}},
        )
        for kwargs in cases:
            response = client.post("/api/ocr/jobs", **kwargs)
            assert response.status_code != 500
            assert response.json()["code"] == int(ErrorCode.INVALID_PARAM)


# ---------------------------------------------------------------------------
# 4. 密码本与日志脱敏
# ---------------------------------------------------------------------------
class TestSecretsAndLogRedaction:
    def test_secret_book_never_returns_plaintext(self, client):
        """空库 / 新增 / 覆盖 / 列表均只有 key/configured/has_value/updated_at。"""
        assert _ok(client.get("/api/secrets"))["data"] == []
        created = client.post("/api/secrets", json={"key": "zip:qa-2025", "value": SECRET_VALUE})
        item = _ok(created)["data"]
        assert set(item) == {"key", "configured", "has_value", "updated_at"}
        assert item["configured"] is True and item["has_value"] is True
        assert SECRET_VALUE not in created.text
        listed = client.get("/api/secrets")
        _ok(listed)
        assert SECRET_VALUE not in listed.text
        assert "value" not in SecretOut.model_fields and "cipher" not in SecretOut.model_fields
        with _connection() as conn:
            cipher = str(conn.execute(
                "SELECT cipher FROM secrets WHERE key = 'zip:qa-2025'"
            ).fetchone()[0])
        assert cipher != SECRET_VALUE
        assert config.SecretStore().decrypt(cipher) == SECRET_VALUE

        overwritten = client.post("/api/secrets", json={"key": "zip:qa-2025", "value": "QA-NEW-8888"})
        assert _ok(overwritten)["data"]["has_value"] is True
        assert "QA-NEW-8888" not in overwritten.text
        with _connection() as conn:
            new_cipher = str(conn.execute(
                "SELECT cipher FROM secrets WHERE key = 'zip:qa-2025'"
            ).fetchone()[0])
        assert config.SecretStore().decrypt(new_cipher) == "QA-NEW-8888"

        missing = client.delete("/api/secrets/not-exist-qa")
        assert missing.status_code != 500
        assert missing.json()["code"] == int(ErrorCode.RESOURCE_NOT_FOUND)
        assert _ok(client.delete("/api/secrets/zip:qa-2025"))["data"]["key"] == "zip:qa-2025"
        assert _ok(client.get("/api/secrets"))["data"] == []
        for payload in ({"key": "../bad key", "value": "x"}, {"key": "ok", "value": ""}):
            response = client.post("/api/secrets", json=payload)
            assert response.status_code != 500
            assert response.json()["code"] == int(ErrorCode.INVALID_PARAM)

    def test_log_redaction_and_no_credential_logging(self):
        """RedactingFilter 屏蔽已登记密钥；channels.py 日志调用不传凭据变量。"""
        secret = "QA-LOG-SECRET-31415"
        config.register_secret(secret)
        record = logging.LogRecord(
            "qa", logging.INFO, __file__, 1,
            "password=%s bearer=%s x-access-token: %s", (secret, secret, secret), None,
        )
        assert config.RedactingFilter().filter(record) is True
        text = record.getMessage()
        assert secret not in text and "***REDACTED***" in text

        config.install_logging()
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        root = logging.getLogger()
        root.addHandler(handler)
        try:
            root.warning("authorization=%s", secret)
        finally:
            root.removeHandler(handler)
        assert secret not in stream.getvalue()

        banned = ("password", "secret", "cipher", "token", "credential", "授权码", "密码", "凭据")
        tree = ast.parse((APP_DIR / "channels.py").read_text(encoding="utf-8"))
        violations: list[tuple[int, str]] = []
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in LOG_METHODS
            ):
                for arg in node.args:
                    for sub in ast.walk(arg):
                        if isinstance(sub, ast.Name) and any(word in sub.id.lower() for word in banned):
                            violations.append((node.lineno, sub.id))
        assert violations == [], f"日志调用疑似传入凭据变量：{violations}"


# ---------------------------------------------------------------------------
# 5. 前端契约静态比对
# ---------------------------------------------------------------------------
class TestFrontendContract:
    def test_t05_api_wrappers_match_backend_routes(self):
        """api.ts 的 21 个 T05 封装（路径 + 方法）与 api.py 636~866 行路由逐一相等。"""
        ts = (FRONTEND_DIR / "src" / "api.ts").read_text(encoding="utf-8")
        section = ts[ts.index("// ---- mail"):]
        call_pattern = re.compile(
            r"(?:request|requestEnvelope)[^(]*\( *(`[^`]*`|'[^']*'|\"[^\"]*\")"
        )
        frontend: list[tuple[str, str]] = []
        for block in re.split(r"\nexport function ", section)[1:]:
            match = call_pattern.search(block)
            assert match is not None, f"T05 封装未找到 request 调用：{block[:80]}"
            raw = match.group(1)[1:-1]
            method_hit = re.search(r"method: *'([A-Z]+)'", block[match.end():])
            method = method_hit.group(1) if method_hit else "GET"
            path = re.sub(r"[$][{][^}]*[}]", "{}", raw.split("?")[0])
            path = re.sub(r"[{][^}]*[}]", "{}", path)
            frontend.append((method, "/api" + path))

        py = (APP_DIR / "api.py").read_text(encoding="utf-8")
        prefixes = {"mail": "/mail", "ocr": "/ocr", "secrets": "/secrets"}
        backend: list[tuple[str, str]] = []
        # T05 段落起点按 T04 导出段的注释定位，避免把行号写死后每改一处就红。
        t05_start = py.index("# exports（T04）")
        t05_line = py[:t05_start].count("\n") + 1
        route_pattern = re.compile(
            r"@(mail|ocr|secrets)_router[.](get|post|put|patch|delete)\( *[\"']([^\"']*)[\"']"
        )
        for match in route_pattern.finditer(py):
            line = py[:match.start()].count("\n") + 1
            assert line >= t05_line, f"T05 路由串到交付段之前：line {line}"
            path = re.sub(r"[{][^}]*[}]", "{}", match.group(3))
            backend.append((match.group(2).upper(), "/api" + prefixes[match.group(1)] + path))

        # 断言两侧一一对应即可；不再把端点数量写死，避免每加一个接口就要改用例。
        assert len(frontend) == len(backend) >= 22, (len(frontend), len(backend))
        assert len(set(frontend)) == len(frontend) and len(set(backend)) == len(backend)
        assert set(frontend) == set(backend), (
            sorted(set(frontend) - set(backend)), sorted(set(backend) - set(frontend))
        )

    def test_dist_has_no_placeholder_and_settings_has_confirm_and_four_states(self):
        """src/dist 零占位文案；Settings 四个子页均有 加载/错误/空/正常 与二次确认。"""
        tokens = ("T05", "阶段交付", "notifyUpcoming")
        for root in (FRONTEND_DIR / "src", FRONTEND_DIR / "dist"):
            for file in root.rglob("*"):
                if not file.is_file():
                    continue
                try:
                    text = file.read_bytes().decode("utf-8")
                except UnicodeDecodeError:
                    continue
                for token in tokens:
                    assert token not in text, f"占位文案残留：{file} -> {token}"

        def assert_four_states(label, block):
            assert "useState(true)" in block, f"{label} 缺少加载态"
            assert "setError(" in block, f"{label} 缺少错误态"
            assert "empty=" in block and "StatePanel" in block, f"{label} 缺少空/正常四态"
            assert "ConfirmDialog" in block, f"{label} 破坏性操作缺二次确认"

        # 邮箱设置页已抽取为 MailAccountForm.tsx；Settings Tab0 现为 AccountSecurity.tsx。
        # 逐组件按其实际所在文件校验四态与二次确认，保持断言强度不变。
        pages = FRONTEND_DIR / "src" / "pages"
        settings = (pages / "Settings.tsx").read_text(encoding="utf-8")
        assert settings.count("ConfirmDialog") >= 3
        blocks = re.split(r"\nfunction ", settings)
        for name in ("CategoryRulesTab", "DetectionTab", "SecretsTab"):
            block = next(b for b in blocks if b.startswith(name + "("))
            assert_four_states(name, block)
        for extracted in ("MailAccountForm.tsx", "AccountSecurity.tsx"):
            assert_four_states(extracted, (pages / extracted).read_text(encoding="utf-8"))
        app = (FRONTEND_DIR / "src" / "App.tsx").read_text(encoding="utf-8")
        assert "pullMail" in app and "立即拉取" in app
        center = (FRONTEND_DIR / "src" / "pages" / "ImportCenter.tsx").read_text(encoding="utf-8")
        assert "OcrPanel" in center and "isOcrDegraded" in center


# ---------------------------------------------------------------------------
# 6. 第 1 轮核心结论防破坏
# ---------------------------------------------------------------------------
class TestRoundOneCoreInvariants:
    def test_round1_static_invariants(self):
        """VIEW 仍为 NOT EXISTS、duplicate.py 零写交易表、统计唯一走 VIEW。"""
        db_source = (APP_DIR / "db.py").read_text(encoding="utf-8")
        marker = "CREATE VIEW v_effective_transactions AS"
        view = db_source[db_source.index(marker):]
        view = view[:view.index('"""')]
        assert "NOT EXISTS" in view
        assert "duplicate_group_id" not in view
        assert "FROM transactions t" in view

        duplicate = (APP_DIR / "duplicate.py").read_text(encoding="utf-8")
        for table in ("transactions", "raw_transactions"):
            for verb in ("INSERT INTO", "UPDATE", "DELETE FROM"):
                assert re.search(verb + r" +" + table, duplicate, re.IGNORECASE) is None, (
                    f"duplicate.py 出现对 {table} 的写操作：{verb}"
                )

        services = (APP_DIR / "services.py").read_text(encoding="utf-8")
        stats = services[services.index("class StatsService"):services.index("class ExportService")]
        assert "v_effective_transactions" in stats
        assert re.search(r"FROM\s+transactions\b", stats) is None, "统计不得绕过 VIEW"

    def test_round1_runtime_invariants(self, client, monkeypatch):
        """CSV BOM / 访问口令 401+1002 / 金额整数分精确（ROUND_HALF_UP）。"""
        export = client.get("/api/exports/transactions.csv")
        assert export.status_code == 200
        assert export.content[:3] == b"\xef\xbb\xbf"

        cents_csv = (
            CSV_HEADER
            + "2025-08-01 08:00:00,0.005,支出,QA甲,QA品,QA-CENTS-1,零钱,支付成功,QA\n"
            + "2025-08-02 08:00:00,1.005,支出,QA乙,QA品,QA-CENTS-2,零钱,支付成功,QA\n"
        ).encode("utf-8-sig")
        uploaded = _ok(client.post(
            "/api/imports/upload",
            files=[("files", ("qa_wechat_cents.csv", cents_csv, "text/csv"))],
        ))["data"]
        assert uploaded["inserted_rows"] == 2
        with _connection() as conn:
            cents = [row[0] for row in conn.execute("SELECT amount_cent FROM transactions ORDER BY id")]
        assert cents == [1, 101]
        assert all(isinstance(value, int) for value in cents)

        monkeypatch.setenv("ACCESS_TOKEN", "QA-GUARD-90210")
        from fastapi.testclient import TestClient
        from app.main import create_app

        with TestClient(create_app()) as guarded:
            denied = guarded.get("/api/meta/enums")
            assert denied.status_code == 401
            assert denied.json()["code"] == int(ErrorCode.UNAUTHORIZED)
            allowed = guarded.get(
                "/api/meta/enums", headers={"X-Access-Token": "QA-GUARD-90210"}
            )
            assert allowed.status_code == 200 and allowed.json()["code"] == 0
            assert guarded.get("/api/health").status_code == 200


# ---------------------------------------------------------------------------
# 7. 边界与异常
# ---------------------------------------------------------------------------
class TestBoundaryAndExceptions:
    def test_scheduler_disabled_never_registers(self, client, monkeypatch):
        """DISABLE_SCHEDULER=1 时即使邮箱配置完整也不注册后台作业。"""
        assert config.scheduler_enabled() is False
        assert channels.start_scheduler() is False
        assert channels._SCHEDULER is None
        _ok(client.put("/api/mail/config", json=_mail_config()))
        reload_resp = client.post("/api/mail/scheduler/reload")
        _assert_envelope(reload_resp)
        assert reload_resp.json()["data"]["registered"] is False
        status = _ok(client.get("/api/mail/scheduler"))["data"]
        assert status["registered"] is False and status["scheduler_allowed"] is False
        assert channels._SCHEDULER is None
        # 反向边界：允许调度但邮箱未启用时同样不注册（避免真正拉起后台线程）
        monkeypatch.setenv("BILL_ANALYZER_DISABLE_SCHEDULER", "0")
        assert config.scheduler_enabled() is True
        _ok(client.put("/api/mail/config", json=_mail_config(enabled=False)))
        assert channels.reload_scheduler()["registered"] is False
        assert channels.scheduler_status()["registered"] is False
        assert channels._SCHEDULER is None

    def test_two_day_pull_interval_is_accepted_and_synced(self, client):
        """2 天 = 2880 分钟：以前被 1 天上限卡成 400，现在要能存下来且两处一致。"""
        saved = _ok(client.put("/api/mail/config", json=_mail_config(interval_minutes=2880)))["data"]
        assert saved["interval_minutes"] == 2880
        assert _ok(client.get("/api/settings"))["data"]["mail_pull_interval_minutes"] == 2880
        # 通用设置改周期也要回写邮件配置，避免两个页面各说各话
        _ok(client.put("/api/settings", json={"mail_pull_interval_minutes": 1440}))
        assert _ok(client.get("/api/mail/config"))["data"]["interval_minutes"] == 1440
        # 超过 7 天仍然拒绝，别把调度周期写成天文数字（1001 -> HTTP 422）
        over = client.put("/api/mail/config", json=_mail_config(interval_minutes=20000))
        assert over.status_code == 422 and over.json()["code"] == int(ErrorCode.INVALID_PARAM)

    def test_bootstrap_schedules_first_pull_soon_after_start(self, monkeypatch):
        """开机自启不能只挂个 2 天的定时器：进程启动时第一次要在一两分钟后跑。"""
        captured: dict[str, Any] = {}

        class _FakeJob:
            next_run_time = None

        class _FakeScheduler:
            def __init__(self, daemon: bool = True) -> None:
                self.daemon = daemon
                self.jobs: dict[str, Any] = {}

            def start(self) -> None:
                captured["started"] = True

            def get_job(self, job_id: str) -> Any:
                return self.jobs.get(job_id)

            def add_job(self, func: Any, **kwargs: Any) -> None:
                captured["kwargs"] = kwargs
                job = _FakeJob()
                job.next_run_time = kwargs.get("next_run_time")
                self.jobs[kwargs["id"]] = job

            def remove_job(self, job_id: str) -> None:
                self.jobs.pop(job_id, None)

            def shutdown(self, wait: bool = False) -> None:
                return None

        monkeypatch.setenv("BILL_ANALYZER_DISABLE_SCHEDULER", "0")
        monkeypatch.setattr(channels, "_SCHEDULER", None)
        monkeypatch.setattr(channels, "_SCHEDULER_CLASS", _FakeScheduler)
        monkeypatch.setattr(
            channels,
            "_read_mail_config_row",
            lambda: {
                "enabled": 1,
                "host": "imap.qa.invalid",
                "username": "qa@qa.invalid",
                "secret_cipher": "cipher",
                "interval_minutes": 2880,
            },
        )
        monkeypatch.setattr(
            channels.config, "get_setting", lambda key, default=None: 2880 if key == "mail_pull_interval_minutes" else default
        )

        state = channels.reload_scheduler(bootstrap=True)
        assert state["registered"] is True and state["interval_minutes"] == 2880
        assert state["next_run_at"], "启动时应有明确的下次执行时间"
        first = captured["kwargs"]["next_run_time"]
        assert captured["kwargs"]["minutes"] == 2880
        delta = (first - channels.datetime.now()).total_seconds()
        assert 60 <= delta <= channels.BOOTSTRAP_PULL_DELAY_MINUTES * 60 + 30, delta
        monkeypatch.setattr(channels, "_SCHEDULER", None)

    def test_two_day_pull_interval_is_accepted_and_synced(self, client):
        """2 天 = 2880 分钟：以前被 1 天上限卡成 400，现在要能存下来且两处一致。"""
        saved = _ok(client.put("/api/mail/config", json=_mail_config(interval_minutes=2880)))["data"]
        assert saved["interval_minutes"] == 2880
        assert _ok(client.get("/api/settings"))["data"]["mail_pull_interval_minutes"] == 2880
        # 通用设置改周期也要回写邮件配置，避免两个页面各说各话
        _ok(client.put("/api/settings", json={"mail_pull_interval_minutes": 1440}))
        assert _ok(client.get("/api/mail/config"))["data"]["interval_minutes"] == 1440
        # 超过 7 天仍然拒绝，别把调度周期写成天文数字（1001 -> HTTP 422）
        over = client.put("/api/mail/config", json=_mail_config(interval_minutes=20000))
        assert over.status_code == 422 and over.json()["code"] == int(ErrorCode.INVALID_PARAM)

    def test_bootstrap_schedules_first_pull_soon_after_start(self, monkeypatch):
        """开机自启不能只挂个 2 天的定时器：进程启动时第一次要在一两分钟后跑。"""
        captured: dict[str, Any] = {}

        class _FakeJob:
            next_run_time = None

        class _FakeScheduler:
            def __init__(self, daemon: bool = True) -> None:
                self.daemon = daemon
                self.jobs: dict[str, Any] = {}

            def start(self) -> None:
                captured["started"] = True

            def get_job(self, job_id: str) -> Any:
                return self.jobs.get(job_id)

            def add_job(self, func: Any, **kwargs: Any) -> None:
                captured["kwargs"] = kwargs
                job = _FakeJob()
                job.next_run_time = kwargs.get("next_run_time")
                self.jobs[kwargs["id"]] = job

            def remove_job(self, job_id: str) -> None:
                self.jobs.pop(job_id, None)

            def shutdown(self, wait: bool = False) -> None:
                return None

        monkeypatch.setenv("BILL_ANALYZER_DISABLE_SCHEDULER", "0")
        monkeypatch.setattr(channels, "_SCHEDULER", None)
        monkeypatch.setattr(channels, "_SCHEDULER_CLASS", _FakeScheduler)
        monkeypatch.setattr(
            channels,
            "_read_mail_config_row",
            lambda: {
                "enabled": 1,
                "host": "imap.qa.invalid",
                "username": "qa@qa.invalid",
                "secret_cipher": "cipher",
                "interval_minutes": 2880,
            },
        )
        monkeypatch.setattr(
            channels.config, "get_setting", lambda key, default=None: 2880 if key == "mail_pull_interval_minutes" else default
        )

        state = channels.reload_scheduler(bootstrap=True)
        assert state["registered"] is True and state["interval_minutes"] == 2880
        assert state["next_run_at"], "启动时应有明确的下次执行时间"
        first = captured["kwargs"]["next_run_time"]
        assert captured["kwargs"]["minutes"] == 2880
        delta = (first - channels.datetime.now()).total_seconds()
        assert 60 <= delta <= channels.BOOTSTRAP_PULL_DELAY_MINUTES * 60 + 30, delta
        monkeypatch.setattr(channels, "_SCHEDULER", None)

    def test_reschedule_keeps_pending_first_run(self, monkeypatch):
        """改周期只调整间隔，不能把已排定的首次检查从"3 分钟后"推成"2 天后"。"""
        class _FakeJob:
            def __init__(self, next_run_time: Any = None) -> None:
                self.next_run_time = next_run_time

        class _FakeScheduler:
            def __init__(self, daemon: bool = True) -> None:
                self.jobs: dict[str, Any] = {}

            def start(self) -> None:
                return None

            def get_job(self, job_id: str) -> Any:
                return self.jobs.get(job_id)

            def add_job(self, func: Any, **kwargs: Any) -> None:
                self.jobs[kwargs["id"]] = _FakeJob(kwargs.get("next_run_time"))

            def reschedule_job(self, job_id: str, trigger: Any = None, minutes: Any = None) -> None:
                self.jobs[job_id] = _FakeJob(
                    channels.datetime.now() + channels.timedelta(minutes=minutes or 0)
                )

            def modify_job(self, job_id: str, next_run_time: Any = None) -> None:
                self.jobs[job_id].next_run_time = next_run_time

            def remove_job(self, job_id: str) -> None:
                self.jobs.pop(job_id, None)

            def shutdown(self, wait: bool = False) -> None:
                return None

        monkeypatch.setenv("BILL_ANALYZER_DISABLE_SCHEDULER", "0")
        monkeypatch.setattr(
            channels,
            "_read_mail_config_row",
            lambda: {
                "enabled": 1,
                "host": "imap.qa.invalid",
                "username": "qa@qa.invalid",
                "secret_cipher": "cipher",
                "interval_minutes": 2880,
            },
        )
        monkeypatch.setattr(
            channels.config, "get_setting", lambda key, default=None: 2880 if key == "mail_pull_interval_minutes" else default
        )
        pending = channels.datetime.now() + channels.timedelta(minutes=3)
        fake = _FakeScheduler()
        fake.jobs[channels.MAIL_JOB_ID] = _FakeJob(pending)
        monkeypatch.setattr(channels, "_SCHEDULER", fake)

        channels.reload_scheduler()
        assert fake.jobs[channels.MAIL_JOB_ID].next_run_time == pending
        # 真实 APScheduler 给的 next_run_time 是带时区的；naive 与 aware 混比会抛异常，
        # 这里用 aware 时间复现，必须同样保住这次排期。
        aware_pending = channels.datetime.now().astimezone() + channels.timedelta(minutes=3)
        fake.jobs[channels.MAIL_JOB_ID] = _FakeJob(aware_pending)
        channels.reload_scheduler()
        assert fake.jobs[channels.MAIL_JOB_ID].next_run_time == aware_pending
        # 已过期的排期（早于现在）不该被保留成"过去时间"，应由 reschedule 重算
        stale = channels.datetime.now() - channels.timedelta(minutes=10)
        fake.jobs[channels.MAIL_JOB_ID] = _FakeJob(stale)
        channels.reload_scheduler()
        assert fake.jobs[channels.MAIL_JOB_ID].next_run_time > channels.datetime.now()
        monkeypatch.setattr(channels, "_SCHEDULER", None)

    def test_bad_zip_and_pdf_password_isolated_in_upload_batch(self, client, monkeypatch):
        """错误 ZIP/PDF 密码只让各自文件失败(2004)，同批正常 CSV 仍入库。"""
        from app.parsers import builtin
        from app.parsers.common import ParseError

        def fake_pdf(path: Path, password: str = "") -> list[list[str]]:
            del path, password
            raise ParseError(int(ErrorCode.ENCRYPTED_PASSWORD_REQUIRED), "PDF 密码错误（QA 模拟）")

        monkeypatch.setattr(builtin, "read_pdf_rows", fake_pdf)
        good_csv = _csv_bytes("QA-UPLOAD-3001")
        locked_zip = (FIXTURES_DIR / "encrypted_bills.zip").read_bytes()
        response = client.post(
            "/api/imports/upload",
            files=[
                ("files", ("qa_wechat_good.csv", good_csv, "text/csv")),
                ("files", ("locked_bills.zip", locked_zip, "application/zip")),
                ("files", ("cmb_locked.pdf", b"%PDF-1.4 QA synthetic", "application/pdf")),
            ],
            data={"zip_password": "wrong-qa-pwd", "pdf_password": "wrong-qa-pdf"},
        )
        assert response.status_code == 200
        batch = _ok(response)["data"]
        assert batch["total_files"] == 3 and batch["inserted_rows"] == 1
        assert sum(1 for f in batch["files"] if f["status"] == "success") == 1
        failed = [f for f in batch["files"] if f["status"] == "failed"]
        assert len(failed) == 2
        assert all(f["code"] == int(ErrorCode.ENCRYPTED_PASSWORD_REQUIRED) for f in failed)
        with _connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 1
