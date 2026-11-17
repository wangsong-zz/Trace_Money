"""账户与安全 · 导入邮箱流程回归（R2 / R3 / R7）。

覆盖：临时配置试连不落库、4001/4002/4003 降级契约、账号变更阻断、
清空配置只清连接凭据并保留 mail_rules / mail_logs / 账单数据。
"""

from __future__ import annotations

import imaplib
import socket
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import channels, config, db

FIXTURES_DIR: Path = Path(__file__).resolve().parent / "fixtures"
SAVED_PASSWORD: str = "saved-imap-secret"


class FakeImap:
    """最小 IMAP fake：记录 login / select 参数，可注入登录异常与 SELECT 失败。"""

    def __init__(self, login_error: BaseException | None = None, select_status: str = "OK") -> None:
        self._login_error: BaseException | None = login_error
        self._select_status: str = select_status
        self.login_args: tuple[str, str] | None = None
        self.select_args: tuple[str, bool] | None = None
        self.logged_out: bool = False

    def login(self, username: str, password: str) -> None:
        if self._login_error is not None:
            raise self._login_error
        self.login_args = (username, password)

    def select(self, mailbox: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        self.select_args = (mailbox, readonly)
        return self._select_status, [b"1"]

    def logout(self) -> None:
        self.logged_out = True


def _inject(monkeypatch: pytest.MonkeyPatch, fake: FakeImap) -> None:
    monkeypatch.setattr(channels, "_default_imap_client", lambda cfg: fake)


def _mail_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "enabled": True,
        "host": "imap.saved.invalid",
        "port": 993,
        "username": "saved@qa.invalid",
        "password": SAVED_PASSWORD,
        "folder": "INBOX",
        "use_ssl": True,
        "mark_as_read": False,
        "interval_minutes": 30,
    }
    payload.update(overrides)
    return payload


def _temp_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "host": "imap.temporary.invalid",
        "port": 993,
        "username": "temp@qa.invalid",
        "password": "temporary-secret",
        "folder": "INBOX",
        "use_ssl": True,
    }
    payload.update(overrides)
    return payload


def _snapshot() -> dict[str, int]:
    connection = db.connect()
    try:
        return {
            "mail_logs": int(connection.execute("SELECT COUNT(*) FROM mail_logs").fetchone()[0]),
            "mail_rules": int(connection.execute("SELECT COUNT(*) FROM mail_rules").fetchone()[0]),
            "transactions": int(connection.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]),
            "raw_transactions": int(connection.execute("SELECT COUNT(*) FROM raw_transactions").fetchone()[0]),
            "settings": int(connection.execute("SELECT COUNT(*) FROM settings").fetchone()[0]),
        }
    finally:
        connection.close()


def _mail_row() -> dict[str, Any]:
    connection = db.connect()
    try:
        row = connection.execute("SELECT * FROM mail_config WHERE id = 1").fetchone()
        return dict(row) if row is not None else {}
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# R7：临时配置试连
# ---------------------------------------------------------------------------
def test_temporary_test_connection_does_not_persist(client: TestClient, monkeypatch) -> None:
    """带 body 的试连使用表单当前值，不写 mail_config / 不新增日志或设置项。"""
    assert client.put("/api/mail/config", json=_mail_payload()).status_code == 200
    before_row = _mail_row()
    before = _snapshot()
    fake = FakeImap()
    _inject(monkeypatch, fake)

    response = client.post("/api/mail/test", json=_temp_payload(folder="账单"))
    assert response.status_code == 200
    body = response.json()
    assert body["code"] == 0 and body["data"]["success"] is True
    assert fake.login_args == ("temp@qa.invalid", "temporary-secret")
    assert fake.select_args == (channels._encode_mailbox("账单"), True)
    assert fake.logged_out is True
    assert _mail_row() == before_row
    assert _snapshot() == before
    assert "temporary-secret" not in response.text


def test_temporary_test_connection_empty_password_reuses_saved_cipher(
    client: TestClient, monkeypatch
) -> None:
    """Q6：password 留空 = 沿用已保存密文的解密值。"""
    assert client.put("/api/mail/config", json=_mail_payload()).status_code == 200
    fake = FakeImap()
    _inject(monkeypatch, fake)
    response = client.post(
        "/api/mail/test",
        json=_temp_payload(host="imap.saved.invalid", username="saved@qa.invalid", password=""),
    )
    assert response.status_code == 200 and response.json()["code"] == 0
    assert fake.login_args == ("saved@qa.invalid", SAVED_PASSWORD)


def test_temporary_test_connection_incomplete_returns_4002(client: TestClient, monkeypatch) -> None:
    """临时配置缺 host / 账号 / 授权码 → HTTP 200 + 4002，且不落库。"""
    before = _snapshot()
    fake = FakeImap()
    _inject(monkeypatch, fake)
    response = client.post(
        "/api/mail/test",
        json={"host": "", "port": 993, "username": "", "password": "",
              "folder": "INBOX", "use_ssl": True},
    )
    assert response.status_code == 200 and response.json()["code"] == 4002
    assert response.json()["data"]["success"] is False
    assert fake.login_args is None
    assert _snapshot() == before


def test_temporary_test_connection_login_failure_returns_4001(client: TestClient, monkeypatch) -> None:
    """登录失败 → 4001，异常文本中的明文继续被 _safe_error 抹掉。"""
    fake = FakeImap(login_error=imaplib.IMAP4.error(f"auth failed for {SAVED_PASSWORD}"))
    _inject(monkeypatch, fake)
    response = client.post("/api/mail/test", json=_temp_payload(password=SAVED_PASSWORD))
    assert response.status_code == 200 and response.json()["code"] == 4001
    assert SAVED_PASSWORD not in response.text
    assert "***REDACTED***" in response.text


def test_temporary_test_connection_timeout_returns_4003(client: TestClient, monkeypatch) -> None:
    """连接超时 → 4003。"""
    _inject(monkeypatch, FakeImap(login_error=socket.timeout("timed out")))
    response = client.post("/api/mail/test", json=_temp_payload())
    assert response.status_code == 200 and response.json()["code"] == 4003
    assert response.json()["data"]["success"] is False


def test_temporary_test_connection_bad_folder_returns_4001_with_hint(
    client: TestClient, monkeypatch
) -> None:
    """选中文件夹不可用时报错指向文件夹，满足「试连可校验该文件夹可用」。"""
    _inject(monkeypatch, FakeImap(select_status="NO"))
    response = client.post("/api/mail/test", json=_temp_payload(folder="账单"))
    assert response.status_code == 200 and response.json()["code"] == 4001
    assert "文件夹" in response.json()["data"]["message"]


def test_test_connection_without_body_keeps_legacy_behavior(
    client: TestClient, monkeypatch
) -> None:
    """不带 body 时仍读取已保存配置（老前端 / 老测试零回归）。"""
    assert client.put("/api/mail/config", json=_mail_payload()).status_code == 200
    fake = FakeImap()
    _inject(monkeypatch, fake)
    response = client.post("/api/mail/test")
    assert response.status_code == 200 and response.json()["code"] == 0
    assert fake.login_args == ("saved@qa.invalid", SAVED_PASSWORD)
    assert fake.select_args == ("INBOX", True)


def test_test_connection_invalid_body_returns_1001(client: TestClient) -> None:
    """非法参数（port 非整数）→ 422/1001。"""
    response = client.post("/api/mail/test", json=_temp_payload(port="not-a-port"))
    assert response.status_code == 422 and response.json()["code"] == 1001


# ---------------------------------------------------------------------------
# R2①：账号变更阻断
# ---------------------------------------------------------------------------
def test_save_config_blocks_account_change_without_new_password(client: TestClient) -> None:
    """换 host / username 且授权码留空 → 422/1001，配置不被改动。"""
    assert client.put("/api/mail/config", json=_mail_payload()).status_code == 200
    original = _mail_row()
    for changed in (
        _mail_payload(host="imap.changed.invalid", password=""),
        _mail_payload(username="changed@qa.invalid", password=""),
    ):
        response = client.put("/api/mail/config", json=changed)
        assert response.status_code == 422 and response.json()["code"] == 1001
        assert "邮箱账号已变更" in response.json()["message"]
    assert _mail_row()["host"] == original["host"]
    assert _mail_row()["username"] == original["username"]


def test_save_config_allows_unchanged_account_with_empty_password(client: TestClient) -> None:
    """账号未变更、授权码留空 → 沿用旧密文（既有行为不变）。"""
    assert client.put("/api/mail/config", json=_mail_payload()).status_code == 200
    original_cipher = _mail_row()["secret_cipher"]
    response = client.put("/api/mail/config", json=_mail_payload(password="", interval_minutes=60))
    assert response.status_code == 200
    assert response.json()["data"]["interval_minutes"] == 60
    assert response.json()["data"]["secret_configured"] is True
    assert _mail_row()["secret_cipher"] == original_cipher


def test_save_config_allows_account_change_with_new_password(client: TestClient) -> None:
    """账号变更但填了新授权码 → 正常保存。"""
    assert client.put("/api/mail/config", json=_mail_payload()).status_code == 200
    response = client.put(
        "/api/mail/config",
        json=_mail_payload(host="imap.new.invalid", password="brand-new-imap-secret"),
    )
    assert response.status_code == 200
    assert response.json()["data"]["host"] == "imap.new.invalid"
    assert _mail_row()["host"] == "imap.new.invalid"


# ---------------------------------------------------------------------------
# R2③：清空配置
# ---------------------------------------------------------------------------
def test_delete_mail_config_preserves_rules_logs_and_bill_data(client: TestClient) -> None:
    """DELETE 只清连接凭据；mail_rules / mail_logs / 账单数据一律保留。"""
    assert client.put("/api/mail/config", json=_mail_payload()).status_code == 200

    rule = client.post(
        "/api/mail/rules",
        json={"name": "微信账单", "sender_pattern": "wechat", "subject_pattern": "",
              "source_hint": "wechat", "enabled": True, "priority": 100},
    )
    assert rule.status_code == 200

    csv_bytes = (FIXTURES_DIR / "wechat.csv").read_bytes()
    imported = client.post(
        "/api/imports/upload",
        files=[("files", ("wechat.csv", csv_bytes, "text/csv"))],
    )
    assert imported.status_code == 200

    connection = db.connect()
    try:
        connection.execute(
            "INSERT INTO mail_logs (started_at, finished_at, status, mails_scanned, "
            "files_found, files_imported, message, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (config.now_iso(), config.now_iso(), "success", 1, 1, 1, "qa-log", "[]"),
        )
    finally:
        connection.close()

    before = _snapshot()
    assert before["mail_rules"] >= 1
    assert before["mail_logs"] >= 1
    assert before["transactions"] >= 1

    response = client.delete("/api/mail/config")
    assert response.status_code == 200, response.text
    cleared = response.json()["data"]
    assert cleared["enabled"] is False
    assert cleared["host"] == "" and cleared["username"] == ""
    assert cleared["secret_configured"] is False
    assert cleared["folder"] == "INBOX"

    after = _snapshot()
    for key in ("mail_rules", "mail_logs", "transactions", "raw_transactions"):
        assert after[key] == before[key], key
    row = _mail_row()
    assert row["secret_cipher"] == "" and row["host"] == "" and row["username"] == ""


def test_delete_mail_config_is_idempotent(client: TestClient) -> None:
    """无配置时清空也是 200，且不新建任何账单 / 日志行。"""
    before = _snapshot()
    for _ in range(2):
        response = client.delete("/api/mail/config")
        assert response.status_code == 200
        assert response.json()["data"]["secret_configured"] is False
    after = _snapshot()
    assert after["transactions"] == before["transactions"]
    assert after["mail_logs"] == before["mail_logs"]
