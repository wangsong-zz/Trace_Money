"""访问口令的持久化、校验与状态机（PBKDF2-HMAC-SHA256 单向哈希）。

运行时**唯一事实来源**是 ``settings`` 表中 ``key = 'access_credential'`` 的记录。
环境变量 ``BILL_ANALYZER_ACCESS_TOKEN`` 只在「首次启动且无持久化项」时作为播种
种子；播种完成后完全不参与运行期判定、不锁定界面。``locked`` 恒为 ``False``。

设计约束（架构 v1 / 主理人决策 A1、A3、A6）：

* 不新增表 / 字段 / 迁移，``SCHEMA_VERSION`` 保持 3；
* 明文与可逆密文**零落库**；Fernet ``SecretStore`` 仍只用于邮箱授权码与密码本；
* 单 worker 部署：``threading.RLock`` 串行化内存态，``BEGIN IMMEDIATE`` 短事务写盘；
* 端点不提供任何关闭 / 删除分支，``enabled`` 只能 false→true 或保持 true；
* ``source`` 取值范围 ``none | seed_from_env | ui | maintenance``；
* 依赖方向 ``access -> config, db, schemas``，无回边（``config`` 只在函数内延迟导入本模块）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import sqlite3
import threading
from typing import Any, Final, Protocol

from app import config, db
from app.schemas import BizError, ErrorCode

LOGGER: Final[logging.Logger] = logging.getLogger("bill_analyzer.access")

# settings 表专用 key：不含 "token" 字样，避免被日志脱敏正则误匹配；
# SettingsOut 未声明该字段，Pydantic 默认忽略，故 GET /api/settings 不会回显。
ACCESS_CREDENTIAL_KEY: Final[str] = "access_credential"
PBKDF2_ITERATIONS: Final[int] = 210_000
SALT_BYTES: Final[int] = 16

_RECORD_VERSION: Final[int] = 1
_ALGORITHM: Final[str] = "pbkdf2_sha256"
_VALID_SOURCES: Final[frozenset[str]] = frozenset(
    {"none", "seed_from_env", "ui", "maintenance"}
)
_UNAUTHORIZED_MESSAGE: Final[str] = config.UNAUTHORIZED_MESSAGE


class TokenVerifier(Protocol):
    """口令校验器接口；``required`` 决定门禁是否启用，``verify`` 必须常量时间。"""

    @property
    def required(self) -> bool:
        """是否启用口令校验。"""
        raise NotImplementedError

    def verify(self, supplied: str) -> bool:
        """校验请求头携带的口令。"""
        raise NotImplementedError


class StaticTokenVerifier:
    """播种前兜底 / ``AccessGuard(str)`` 兼容：只在内存持有 env 明文。

    仅在「全新空库 + env 非空」且 lifespan startup 尚未执行时短暂存在；
    Starlette 在 startup 完成后才接受连接，届时已换成 :class:`HashedTokenVerifier`。
    """

    def __init__(self, token: str = "") -> None:
        self._token: str = (token or "").strip()

    @property
    def required(self) -> bool:
        """env 明文非空即启用门禁。"""
        return bool(self._token)

    def verify(self, supplied: str) -> bool:
        """常量时间比较；空口令一律拒绝。"""
        if not self._token:
            return False
        return secrets.compare_digest(str(supplied or ""), self._token)


class NullTokenVerifier:
    """``source=none``：未启用门禁，不校验、不放行任何口令。"""

    @property
    def required(self) -> bool:
        """恒为 False。"""
        return False

    def verify(self, supplied: str) -> bool:
        """恒为 False（``supplied`` 仅为满足接口契约）。"""
        del supplied
        return False


class HashedTokenVerifier:
    """运行时唯一形态：PBKDF2 派生 + ``hmac.compare_digest`` 常量时间比较。"""

    def __init__(self, record: dict[str, Any]) -> None:
        self._record: dict[str, Any] = dict(record)

    @property
    def required(self) -> bool:
        """存在持久化记录即恒为 True。"""
        return True

    def verify(self, supplied: str) -> bool:
        """按记录内的 salt / iter 重新派生并常量时间比对。"""
        return _verify_record(self._record, supplied)


def _derive(plain: str, salt: str, iterations: int) -> str:
    """PBKDF2-HMAC-SHA256 派生，返回 URL-safe base64 字符串。"""
    raw_salt = base64.urlsafe_b64decode(salt.encode("ascii"))
    digest = hashlib.pbkdf2_hmac(
        "sha256", plain.encode("utf-8"), raw_salt, int(iterations)
    )
    return base64.urlsafe_b64encode(digest).decode("ascii")


def _verify_record(record: dict[str, Any], supplied: str) -> bool:
    """校验明文是否匹配哈希记录；任何格式异常都安全返回 False。"""
    if not supplied:
        return False
    try:
        iterations = int(record["iter"])
        salt = str(record["salt"])
        expected = str(record["hash"])
        if iterations <= 0 or not salt or not expected:
            return False
        derived = _derive(supplied, salt, iterations)
    except (KeyError, TypeError, ValueError, UnicodeError):
        return False
    return hmac.compare_digest(derived, expected)


def _make_record(plain: str, source: str) -> dict[str, Any]:
    """生成一条新的哈希记录（每次重新加盐），仅含不可逆派生值。"""
    salt = base64.urlsafe_b64encode(secrets.token_bytes(SALT_BYTES)).decode("ascii")
    return {
        "v": _RECORD_VERSION,
        "alg": _ALGORITHM,
        "iter": PBKDF2_ITERATIONS,
        "salt": salt,
        "hash": _derive(plain, salt, PBKDF2_ITERATIONS),
        "source": source if source in _VALID_SOURCES else "ui",
        "updated_at": config.now_iso(),
    }


class AccessCredentialStore:
    """访问口令持久化存储：内存态 + SQLite ``settings`` 表。

    每次 ``load/write`` 都使用 ``db.connect()`` 短连接（WAL + busy_timeout 已配置）。
    实例只在 ``create_app()`` 中 new 一次并挂到 ``application.state.access_store``，
    端点经 ``Request.app.state`` 取用，不引入全局单例。
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._record: dict[str, Any] | None = None
        # 播种种子在构造时快照一次；此后 env 变化不再影响运行期判定。
        self._env_seed: str = config.access_token().strip()
        self._load()

    # ------------------------------ 磁盘读写 ------------------------------
    @staticmethod
    def _valid_record(record: dict[str, Any]) -> bool:
        """校验记录结构，防止损坏数据把门禁锁死。"""
        try:
            return (
                int(record.get("v", 0)) == _RECORD_VERSION
                and str(record.get("alg") or "") == _ALGORITHM
                and bool(record.get("salt"))
                and bool(record.get("hash"))
            )
        except (TypeError, ValueError):
            return False

    def _load(self) -> None:
        """只读装载持久化记录；DB / 表不存在时容错返回，不创建文件、不写盘。"""
        database = config.db_path()
        if not database.exists():
            return
        connection: sqlite3.Connection | None = None
        try:
            connection = db.connect()
            row = connection.execute(
                "SELECT value FROM settings WHERE key = ?", (ACCESS_CREDENTIAL_KEY,)
            ).fetchone()
            if row is None:
                return
            parsed = config._decode_setting(str(row[0] or ""))
            if isinstance(parsed, dict) and self._valid_record(parsed):
                self._record = dict(parsed)
            else:
                LOGGER.warning("访问口令记录格式非法，已忽略")
        except sqlite3.Error as exc:
            LOGGER.debug("读取访问口令记录失败（可忽略）：%s", exc)
        finally:
            if connection is not None:
                connection.close()

    def _write(self, record: dict[str, Any]) -> None:
        """把记录 UPSERT 进 ``settings`` 表（BEGIN IMMEDIATE 短事务）。"""
        value = config._encode_setting(record)
        stamp = config.now_iso()
        connection: sqlite3.Connection | None = None
        try:
            connection = db.connect()
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                "updated_at = excluded.updated_at",
                (ACCESS_CREDENTIAL_KEY, value, stamp),
            )
            connection.execute("COMMIT")
        except Exception:
            if connection is not None:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    LOGGER.debug("访问口令写入回滚失败（可忽略）")
            raise
        finally:
            if connection is not None:
                connection.close()

    # ------------------------------ 状态机 ------------------------------
    def bootstrap(self) -> dict[str, Any]:
        """lifespan startup：无持久化项且 env 非空时用 env 明文播种一次（S0）。

        S3（记录已存在）时此方法是 no-op，env 非空 / 空**均被忽略**。
        播种成功后登记 env 明文用于日志脱敏（幂等），并立即换掉明文校验器。
        """
        with self._lock:
            self._load()
            if self._record is None and self._env_seed:
                record = _make_record(self._env_seed, "seed_from_env")
                self._write(record)
                self._record = record
                config.register_secret(self._env_seed)
                LOGGER.info(
                    "访问口令已由环境变量播种到 SQLite（source=seed_from_env），"
                    "此后 env 不再参与运行期校验"
                )
            return self.status()

    def verifier(self) -> TokenVerifier:
        """返回与当前内存态匹配的校验器（调用方应立即装入同一 guard 实例）。"""
        with self._lock:
            if self._record is not None:
                return HashedTokenVerifier(self._record)
            if self._env_seed:
                return StaticTokenVerifier(self._env_seed)
            return NullTokenVerifier()

    def status(self) -> dict[str, Any]:
        """对外状态：只含 4 个字段，绝不含 hash / salt / 明文。"""
        with self._lock:
            record = self._record
            if record is None:
                return {
                    "enabled": False,
                    "source": "none",
                    "locked": False,
                    "updated_at": None,
                }
            source = str(record.get("source") or "ui")
            if source not in ("seed_from_env", "ui", "maintenance"):
                source = "ui"
            return {
                "enabled": True,
                "source": source,
                "locked": False,
                "updated_at": str(record.get("updated_at") or config.now_iso()),
            }

    def set(
        self,
        current_token: str | None,
        new_token: str,
        confirm_new_token: str,
        source: str = "ui",
    ) -> dict[str, Any]:
        """设置 / 修改口令（S1 / S2 / S5），成功返回最新状态。

        校验顺序固定：当前口令 → 新口令长度 → 两次一致 → 不得与当前相同 → 写盘。
        ``source=none``（首次设置）跳过并忽略 ``current_token``。
        失败抛 ``BizError``：1002（当前口令错）/ 1001（参数）/ 9000（写盘失败）。
        """
        with self._lock:
            enabled = self._record is not None
            verifier = self.verifier()
            if enabled:
                if not current_token:
                    raise BizError.invalid_param("请输入当前访问口令")
                if not verifier.verify(current_token):
                    raise BizError.unauthorized(_UNAUTHORIZED_MESSAGE)
            if not new_token or len(new_token) < 8:
                raise BizError.invalid_param("新访问口令长度至少 8 位")
            if new_token != confirm_new_token:
                raise BizError.invalid_param("两次输入的新口令不一致")
            if enabled and verifier.verify(new_token):
                raise BizError.invalid_param("新口令不能与当前口令相同")

            target = source if source in ("ui", "maintenance") else "ui"
            record = _make_record(new_token, target)
            try:
                self._write(record)
            except Exception as exc:
                LOGGER.warning("访问口令写入失败（事务已回滚）")
                raise BizError(
                    int(ErrorCode.INTERNAL_ERROR),
                    "服务内部错误，请查看服务端日志",
                    500,
                ) from exc
            self._record = record
            return self.status()

    def clear_for_maintenance(self) -> dict[str, Any]:
        """离线维护用（S4）：删除持久化项并复位内存态。

        **不暴露给任何 HTTP 端点**；仅离线脚本 / 测试调用。进程重启后由
        ``create_app()`` 重新读取 env，env 非空时回到 S0、空时回到 S0'。
        """
        with self._lock:
            connection: sqlite3.Connection | None = None
            try:
                connection = db.connect()
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "DELETE FROM settings WHERE key = ?", (ACCESS_CREDENTIAL_KEY,)
                )
                connection.execute("COMMIT")
            except Exception:
                if connection is not None:
                    try:
                        connection.execute("ROLLBACK")
                    except sqlite3.Error:
                        LOGGER.debug("访问口令清空回滚失败（可忽略）")
                raise
            finally:
                if connection is not None:
                    connection.close()
            self._record = None
            self._env_seed = ""
            return self.status()


__all__ = [
    "ACCESS_CREDENTIAL_KEY",
    "PBKDF2_ITERATIONS",
    "SALT_BYTES",
    "TokenVerifier",
    "StaticTokenVerifier",
    "HashedTokenVerifier",
    "NullTokenVerifier",
    "AccessCredentialStore",
    "_make_record",
]
