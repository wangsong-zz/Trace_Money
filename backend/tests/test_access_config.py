"""账户与安全 · 访问口令状态机回归（S0 / S0' / S1 / S2 / S3 / S4 / S5）。

覆盖：env 仅首次播种、持久化哈希为唯一事实来源、``enabled`` 绝不 true→false、
``locked`` 恒 false、source 语义、三处联动、重启恢复、PBKDF2 不可逆、
``GET /api/settings`` 不回显凭据、日志脱敏与 401 门禁契约零回归。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

from app import access, config, db
from app.main import create_app
from app.schemas import BizError

UNAUTHORIZED_MESSAGE: str = "未授权：访问口令缺失或错误"
SEED_TOKEN: str = "seed-token-12345"
APP_DIR: Path = Path(__file__).resolve().parents[1] / "app"


def _set_env(monkeypatch: pytest.MonkeyPatch, token: str) -> None:
    """把 env 口令设置成指定值（无前缀变量显式置空，走带前缀分支）。"""
    monkeypatch.setenv("ACCESS_TOKEN", "")
    monkeypatch.setenv("BILL_ANALYZER_ACCESS_TOKEN", token)


@contextmanager
def _running(monkeypatch: pytest.MonkeyPatch, token: str = "") -> Iterator[tuple[Any, TestClient]]:
    """构造并启动一个应用；返回 ``(application, client)`` 便于检查 app.state。"""
    _set_env(monkeypatch, token)
    application = create_app()
    with TestClient(application) as client:
        yield application, client


def _headers(token: str) -> dict[str, str]:
    return {"X-Access-Token": token}


def _status(client: TestClient, token: str = "") -> dict[str, Any]:
    response = client.get("/api/access/config", headers=_headers(token))
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _put(client: TestClient, token: str, body: dict[str, Any]) -> Any:
    return client.put("/api/access/config", headers=_headers(token), json=body)


_USE_TOKEN: str = "__USE_CURRENT_TOKEN__"


def _change(token: str, new: str, current: str | None = _USE_TOKEN) -> dict[str, Any]:
    """``current`` 省略 = 用当前口令；``None`` = 不带该字段；字符串 = 指定值。"""
    body: dict[str, Any] = {"new_token": new, "confirm_new_token": new}
    if current == _USE_TOKEN:
        body["current_token"] = token
    elif current is not None:
        body["current_token"] = current
    return body


def _db_row() -> str | None:
    connection = db.connect()
    try:
        row = connection.execute(
            "SELECT value FROM settings WHERE key = ?", (access.ACCESS_CREDENTIAL_KEY,)
        ).fetchone()
        return str(row[0]) if row is not None else None
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# S0 / S0'
# ---------------------------------------------------------------------------
def test_s0_seed_from_env_on_first_boot(access_client) -> None:
    """S0：无 record + env 非空 → 播种哈希，source=seed_from_env，原 env 口令可用。"""
    client, seed = access_client
    state = _status(client, seed)
    assert state == {
        "enabled": True,
        "source": "seed_from_env",
        "locked": False,
        "updated_at": state["updated_at"],
    }
    assert state["updated_at"]
    assert client.get("/api/meta/enums", headers=_headers(seed)).status_code == 200
    denied = client.get("/api/meta/enums")
    assert denied.status_code == 401 and denied.json()["code"] == 1002
    assert denied.json()["message"] == UNAUTHORIZED_MESSAGE
    assert client.get("/api/health").status_code == 200


def test_s0_prime_empty_env_disables_gate(isolated_environment: Path, monkeypatch) -> None:
    """S0'：无 record + env 空 → 不写盘、无门禁、界面可「立即设置」。"""
    with _running(monkeypatch, "") as (_application, client):
        assert _status(client) == {
            "enabled": False, "source": "none", "locked": False, "updated_at": None,
        }
        assert client.get("/api/meta/enums").status_code == 200
        assert _db_row() is None


def test_s0_seed_is_idempotent_on_second_start(isolated_environment: Path, monkeypatch) -> None:
    """重复重启不会重新播种：source 与 updated_at 保持不变。"""
    with _running(monkeypatch, SEED_TOKEN) as (_app1, client1):
        first = _status(client1, SEED_TOKEN)
    with _running(monkeypatch, SEED_TOKEN) as (_app2, client2):
        second = _status(client2, SEED_TOKEN)
        assert second == first
        assert client2.get("/api/meta/enums", headers=_headers(SEED_TOKEN)).status_code == 200


# ---------------------------------------------------------------------------
# S1 / S2
# ---------------------------------------------------------------------------
def test_s1_first_set_from_none_ignores_current_token(isolated_environment: Path, monkeypatch) -> None:
    """S1：source=none 首次设置跳过并忽略 current_token。"""
    with _running(monkeypatch, "") as (application, client):
        response = _put(client, "", _change("", "brand-new-8899", current="totally-wrong"))
        assert response.status_code == 200, response.text
        state = response.json()["data"]
        assert state["enabled"] is True and state["source"] == "ui"
        assert state["locked"] is False and state["updated_at"]
        assert application.state.access_required is True
        assert client.get("/api/meta/enums", headers=_headers("brand-new-8899")).status_code == 200
        assert client.get("/api/health").json()["data"]["access_required"] is True


def test_s2_change_requires_current_token(isolated_environment: Path, monkeypatch) -> None:
    """S2：已启用时缺 current_token → 422/1001 + 明确原因。"""
    with _running(monkeypatch, SEED_TOKEN) as (_application, client):
        response = _put(client, SEED_TOKEN, _change(SEED_TOKEN, "another-pass-77", current=None))
        assert response.status_code == 422 and response.json()["code"] == 1001
        assert "当前访问口令" in response.json()["message"]
        assert _status(client, SEED_TOKEN)["source"] == "seed_from_env"


def test_s2_wrong_current_returns_1002_with_guard_message(isolated_environment: Path, monkeypatch) -> None:
    """S2：body 当前口令错 → 401/1002，message 与 guard 逐字一致。"""
    with _running(monkeypatch, SEED_TOKEN) as (_application, client):
        response = _put(client, SEED_TOKEN, _change(SEED_TOKEN, "another-pass-77", current="wrong-one"))
        assert response.status_code == 401 and response.json()["code"] == 1002
        assert response.json()["data"] is None
        assert response.json()["message"] == UNAUTHORIZED_MESSAGE
        assert _status(client, SEED_TOKEN)["enabled"] is True


def test_s2_change_then_old_token_401_new_token_200(isolated_environment: Path, monkeypatch) -> None:
    """S2 换票：成功响应仍以旧口令放行，之后旧口令立即 401、新口令 200。"""
    with _running(monkeypatch, SEED_TOKEN) as (_application, client):
        response = _put(client, SEED_TOKEN, _change(SEED_TOKEN, "replacement-2468"))
        assert response.status_code == 200, response.text
        assert response.json()["data"]["source"] == "ui"
        assert client.get("/api/meta/enums", headers=_headers(SEED_TOKEN)).status_code == 401
        assert client.get("/api/meta/enums", headers=_headers("replacement-2468")).status_code == 200


def test_s2_strength_and_consistency_errors(isolated_environment: Path, monkeypatch) -> None:
    """强度 <8 / 两次不一致 / 与当前相同 → 422/1001，且不改变状态。"""
    cases = (
        _change(SEED_TOKEN, "short"),
        {"current_token": SEED_TOKEN, "new_token": "long-enough-11", "confirm_new_token": "different-22"},
        _change(SEED_TOKEN, SEED_TOKEN),
    )
    with _running(monkeypatch, SEED_TOKEN) as (_application, client):
        for body in cases:
            response = _put(client, SEED_TOKEN, body)
            assert response.status_code == 422, (body, response.text)
            assert response.json()["code"] == 1001
            assert response.json()["message"]
            assert _status(client, SEED_TOKEN)["source"] == "seed_from_env"


def test_s2_empty_new_token_is_rejected(isolated_environment: Path, monkeypatch) -> None:
    """new_token 为空 → 422/1001（不是放空口令导致门禁被绕过）。"""
    with _running(monkeypatch, SEED_TOKEN) as (_application, client):
        response = _put(client, SEED_TOKEN, _change(SEED_TOKEN, ""))
        assert response.status_code == 422 and response.json()["code"] == 1001
        assert client.get("/api/health").json()["data"]["access_required"] is True


# ---------------------------------------------------------------------------
# S3 / S4 / S5
# ---------------------------------------------------------------------------
def test_s3_restart_ignores_env_even_if_changed(isolated_environment: Path, monkeypatch) -> None:
    """S3：重启后以持久化哈希为准；env 改成别的值或置空都不影响。"""
    with _running(monkeypatch, SEED_TOKEN) as (_app1, client1):
        assert _put(client1, SEED_TOKEN, _change(SEED_TOKEN, "persisted-1357")).status_code == 200
    for restarted_env in ("a-totally-different-env", ""):
        with _running(monkeypatch, restarted_env) as (_app2, client2):
            state = _status(client2, "persisted-1357")
            assert state["enabled"] is True and state["source"] == "ui"
            assert client2.get("/api/meta/enums", headers=_headers("persisted-1357")).status_code == 200
            assert client2.get("/api/meta/enums", headers=_headers(SEED_TOKEN)).status_code == 401
            if restarted_env:
                assert client2.get("/api/meta/enums", headers=_headers(restarted_env)).status_code == 401


def test_s4_delete_record_then_restart_with_env_returns_to_s0(isolated_environment: Path, monkeypatch) -> None:
    """S4：运维删记录 + 重启，env 非空 → 回 S0 重新播种。"""
    with _running(monkeypatch, SEED_TOKEN) as (_app1, client1):
        assert _db_row() is not None
    connection = db.connect()
    try:
        connection.execute("DELETE FROM settings WHERE key = ?", (access.ACCESS_CREDENTIAL_KEY,))
    finally:
        connection.close()
    with _running(monkeypatch, "fresh-env-2468") as (_app2, client2):
        state = _status(client2, "fresh-env-2468")
        assert state["source"] == "seed_from_env" and state["enabled"] is True
        assert client2.get("/api/meta/enums", headers=_headers(SEED_TOKEN)).status_code == 401


def test_s4_delete_record_then_restart_without_env_returns_to_s0_prime(isolated_environment: Path, monkeypatch) -> None:
    """S4：运维删记录 + 重启，env 空 → 回 S0'（无门禁）。"""
    with _running(monkeypatch, SEED_TOKEN) as (_app1, client1):
        assert _db_row() is not None
    connection = db.connect()
    try:
        connection.execute("DELETE FROM settings WHERE key = ?", (access.ACCESS_CREDENTIAL_KEY,))
    finally:
        connection.close()
    with _running(monkeypatch, "") as (_app2, client2):
        assert _status(client2)["source"] == "none"
        assert client2.get("/api/meta/enums").status_code == 200


def test_s5_maintenance_force_record(isolated_environment: Path, monkeypatch) -> None:
    """S5：离线脚本写 source=maintenance 记录 → 指定口令立即生效。"""
    with _running(monkeypatch, "") as (_app1, _client1):
        record = access._make_record("maintenance-8899", "maintenance")
        connection = db.connect()
        try:
            connection.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                "updated_at = excluded.updated_at",
                (access.ACCESS_CREDENTIAL_KEY, config._encode_setting(record), config.now_iso()),
            )
        finally:
            connection.close()
    with _running(monkeypatch, "") as (_app2, client2):
        state = _status(client2, "maintenance-8899")
        assert state["source"] == "maintenance" and state["enabled"] is True
        assert state["locked"] is False
        assert client2.get("/api/meta/enums", headers=_headers("maintenance-8899")).status_code == 200
        assert client2.get("/api/meta/enums").status_code == 401


def test_clear_for_maintenance_resets_in_process_state(isolated_environment: Path, monkeypatch) -> None:
    """离线维护方法删记录并复位内存态，且不提供任何关闭端点。"""
    with _running(monkeypatch, SEED_TOKEN) as (application, client):
        store: access.AccessCredentialStore = application.state.access_store
        assert store.status()["enabled"] is True
        assert store.clear_for_maintenance() == {
            "enabled": False, "source": "none", "locked": False, "updated_at": None,
        }
        assert _db_row() is None
        assert client.delete("/api/access/config", headers=_headers(SEED_TOKEN)).status_code != 200


# ---------------------------------------------------------------------------
# 不变量 / 契约
# ---------------------------------------------------------------------------
def test_enabled_never_goes_true_to_false(isolated_environment: Path, monkeypatch) -> None:
    """任何失败分支都不放宽门禁；无关闭 / 删除端点。"""
    with _running(monkeypatch, SEED_TOKEN) as (application, client):
        failures = (
            _put(client, SEED_TOKEN, _change(SEED_TOKEN, "short")),
            _put(client, SEED_TOKEN, _change(SEED_TOKEN, "bad-bad-bad-1", current="wrong")),
            _put(client, SEED_TOKEN, _change(SEED_TOKEN, "ok-new-token-1", current=None)),
        )
        assert all(response.status_code in (401, 422) for response in failures)
        assert _status(client, SEED_TOKEN)["enabled"] is True
        assert application.state.access_required is True
        assert client.get("/api/health").json()["data"]["access_required"] is True
        assert client.delete("/api/access/config", headers=_headers(SEED_TOKEN)).status_code in (404, 405)


def test_locked_is_always_false_and_source_is_closed_set(isolated_environment: Path, monkeypatch) -> None:
    """locked 恒 false；source 只在四个取值内。"""
    allowed = {"none", "seed_from_env", "ui", "maintenance"}
    with _running(monkeypatch, "") as (_application, client):
        states = [_status(client)]
        assert _put(client, "", _change("", "first-token-11")).status_code == 200
        states.append(_status(client, "first-token-11"))
        assert _put(client, "first-token-11", _change("first-token-11", "second-token-22")).status_code == 200
        states.append(_status(client, "second-token-22"))
    # 持久化记录已存在，env 非空也被忽略；仍以界面最后一次设置的口令为准。
    with _running(monkeypatch, SEED_TOKEN) as (_application, client):
        states.append(_status(client, "second-token-22"))
        assert client.get("/api/meta/enums", headers=_headers(SEED_TOKEN)).status_code == 401
    for state in states:
        assert state["locked"] is False
        assert state["source"] in allowed
        assert set(state) == {"enabled", "source", "locked", "updated_at"}


def test_three_places_stay_in_sync(isolated_environment: Path, monkeypatch) -> None:
    """guard.required / app.state.access_required / health.access_required 同值。"""
    with _running(monkeypatch, "") as (application, client):
        def _check() -> None:
            health_required = client.get("/api/health").json()["data"]["access_required"]
            assert application.state.access_guard.required is health_required
            assert application.state.access_required is health_required

        _check()
        assert _put(client, "", _change("", "sync-token-1357")).status_code == 200
        _check()
        assert application.state.access_guard.required is True
    with _running(monkeypatch, SEED_TOKEN) as (application, client):
        _check_application = application
        assert _check_application.state.access_required is True
        assert client.get("/api/health").json()["data"]["access_required"] is True


def test_guard_replace_verifier_is_in_place() -> None:
    """replace_verifier 原地替换同一实例、required 动态变化，兼容 AccessGuard(str)。"""
    guard = config.AccessGuard("legacy-token-1")
    assert guard.required is True
    original = guard
    guard.replace_verifier(access.NullTokenVerifier())
    assert guard is original and guard.required is False
    guard.replace_verifier(access.HashedTokenVerifier(access._make_record("hash-token-1", "ui")))
    assert guard.required is True
    assert config.AccessGuard().required is False
    assert config.AccessGuard(config.access_token()).required is bool(config.access_token())


def test_access_endpoints_are_not_whitelisted(isolated_environment: Path, monkeypatch) -> None:
    """/api/access/config 的 GET / PUT 都受 guard 保护，/api/health 仍放行。"""
    with _running(monkeypatch, SEED_TOKEN) as (_application, client):
        for response in (
            client.get("/api/access/config"),
            client.put("/api/access/config", json=_change(SEED_TOKEN, "bypass-9999")),
        ):
            assert response.status_code == 401
            assert response.json() == {
                "code": 1002, "data": None, "message": UNAUTHORIZED_MESSAGE,
            }
        assert client.get("/api/health").status_code == 200


def test_env_seed_keeps_qa_401_contract(isolated_environment: Path, monkeypatch) -> None:
    """兼容既有 QA 用例：env 播种时 access_required=true 且错误口令 401/1002。"""
    with _running(monkeypatch, "qa-secret-9527") as (_application, client):
        assert client.get("/api/health").json()["data"]["access_required"] is True
        for path in ("/api/meta/enums", "/api/duplicates", "/api/stats/overview"):
            denied = client.get(path)
            assert denied.status_code == 401 and denied.json()["code"] == 1002
        assert client.get("/api/stats/overview", headers=_headers("qa-secret-9527")).status_code == 200


# ---------------------------------------------------------------------------
# 存储 / 脱敏 / 并发
# ---------------------------------------------------------------------------
def test_pbkdf2_record_is_irreversible_and_no_plaintext_in_db(isolated_environment: Path, monkeypatch) -> None:
    """DB 只含 PBKDF2 哈希记录，明文与可逆密文零落库。"""
    with _running(monkeypatch, SEED_TOKEN) as (_application, client):
        assert _put(client, SEED_TOKEN, _change(SEED_TOKEN, "db-safe-24680")).status_code == 200
        raw = _db_row()
        assert raw is not None
        record = json.loads(raw)
        assert record["v"] == 1 and record["alg"] == "pbkdf2_sha256"
        assert record["iter"] == 210000
        assert record["source"] == "ui"
        assert len(record["salt"]) >= 20 and len(record["hash"]) >= 40
        assert SEED_TOKEN not in raw and "db-safe-24680" not in raw
        assert record["hash"] != "db-safe-24680"
        # Fernet 密文形态（gAAAAA...）绝不出现
        assert "gAAAAA" not in raw
        assert client.get("/api/access/config", headers=_headers("db-safe-24680")).status_code == 200


def test_get_settings_does_not_leak_credential_material(isolated_environment: Path, monkeypatch) -> None:
    """A6/Q10：GET /api/settings 不回显 access_credential / hash / salt。"""
    with _running(monkeypatch, SEED_TOKEN) as (_application, client):
        assert _put(client, SEED_TOKEN, _change(SEED_TOKEN, "settings-safe-88")).status_code == 200
        response = client.get("/api/settings", headers=_headers("settings-safe-88"))
        assert response.status_code == 200
        data = response.json()["data"]
        assert "access_credential" not in data
        body = response.text.lower()
        for banned in ("access_credential", '"hash"', '"salt"', SEED_TOKEN.lower(),
                       "settings-safe-88", "pbkdf2"):
            assert banned not in body, banned


def test_redacting_filter_masks_json_token_fields() -> None:
    """N8：三分组 JSON 正则命中 {"new_token":"..."} 且保留闭合引号。"""
    from app import config as cfg

    redactor = cfg.RedactingFilter()
    secret = "json-secret-abc123"
    for field in ("current_token", "new_token", "confirm_new_token",
                  "access_token", "token", "password", "secret"):
        message = 'payload={"' + field + '":"' + secret + '"}'
        record = logging.LogRecord("qa", logging.INFO, __file__, 1, message, (), None)
        assert redactor.filter(record) is True
        text = record.getMessage()
        assert secret not in text, field
        assert "***REDACTED***" in text, field
        assert text.endswith('"}'), text
    # 既有 key=value 形态不受影响
    legacy = logging.LogRecord("qa", logging.INFO, __file__, 1,
                               "X-Access-Token: qa-secret-value-123", (), None)
    redactor.filter(legacy)
    assert "qa-secret-value-123" not in legacy.getMessage()


def test_access_endpoints_never_log_payload_or_headers(isolated_environment: Path, monkeypatch) -> None:
    """端点不打印请求体 / 请求头；运行期日志也不出现 X-Access-Token 或明文。"""
    source = (APP_DIR / "api.py").read_text(encoding="utf-8")
    start = source.index('@access_router.get("/config")')
    end = source.index("# mail（T05）", start)
    block = source[start:end]
    assert "LOGGER." not in block
    assert "print(" not in block
    assert "X-Access-Token" not in block

    with _running(monkeypatch, SEED_TOKEN) as (_application, client):
        stream_target = logging.getLogger()
        captured: list[str] = []

        class _Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                captured.append(record.getMessage())

        handler = _Capture()
        stream_target.addHandler(handler)
        try:
            assert _put(client, SEED_TOKEN, _change(SEED_TOKEN, "log-safe-13579")).status_code == 200
        finally:
            stream_target.removeHandler(handler)
        output = "\n".join(captured)
        assert "X-Access-Token" not in output
        assert SEED_TOKEN not in output
        assert "log-safe-13579" not in output


def test_concurrent_set_is_serialized(isolated_environment: Path, monkeypatch) -> None:
    """N4：RLock 串行化，8 线程用同一当前口令只有一个能成功。"""
    with _running(monkeypatch, SEED_TOKEN) as (application, _client):
        store: access.AccessCredentialStore = application.state.access_store
        successes: list[dict[str, Any]] = []
        failures: list[Exception] = []

        def worker(index: int) -> None:
            candidate = f"thread-token-{index:02d}"
            try:
                successes.append(store.set(SEED_TOKEN, candidate, candidate))
            except Exception as exc:  # noqa: BLE001 - 并发断言需要收集全部异常
                failures.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert len(successes) == 1, successes
        assert len(failures) == 7
        assert all(isinstance(error, BizError) for error in failures)
        assert store.status()["enabled"] is True


def test_corrupted_record_is_ignored_safely(isolated_environment: Path, monkeypatch) -> None:
    """损坏记录不会把门禁锁死：回落到 env 播种 / 无门禁的安全态。"""
    with _running(monkeypatch, "") as (_app1, _client1):
        connection = db.connect()
        try:
            connection.execute(
                "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                (access.ACCESS_CREDENTIAL_KEY, "not-json-at-all", config.now_iso()),
            )
        finally:
            connection.close()
    with _running(monkeypatch, "") as (application, client):
        assert application.state.access_guard.required is False
        assert _status(client)["source"] == "none"
        assert client.get("/api/meta/enums").status_code == 200
