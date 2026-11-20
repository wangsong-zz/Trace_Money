"""应用配置、运行时路径、密钥存储、访问口令守卫与日志脱敏。

配置优先级（:func:`get_settings`）：**环境变量 > settings 表 > 内置默认**。
所有路径均通过函数读取环境变量，便于测试用临时目录覆盖而无需重新导入模块。
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Final

try:  # pragma: no cover - starlette 由 fastapi 提供，缺失时仍能导入本模块做静态检查
    from starlette.requests import Request
    from starlette.responses import JSONResponse
except ImportError:  # pragma: no cover
    Request = Any  # type: ignore[assignment,misc]
    JSONResponse = None  # type: ignore[assignment]

try:
    from cryptography.fernet import Fernet, InvalidToken

    _FERNET_AVAILABLE: bool = True
except ImportError:  # pragma: no cover
    Fernet = None  # type: ignore[assignment]
    InvalidToken = Exception  # type: ignore[assignment,misc]
    _FERNET_AVAILABLE = False

if TYPE_CHECKING:  # 仅类型检查，运行期绝不 import app.access（避免循环依赖）
    from app.access import TokenVerifier


PROJECT_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
ENV_PREFIX: Final[str] = "BILL_ANALYZER_"
DEFAULT_TIMEZONE: Final[str] = "Asia/Shanghai"

# 401 响应体唯一文案：guard 未授权、端点内 current_token 校验失败共用，逐字一致。
UNAUTHORIZED_MESSAGE: Final[str] = "未授权：访问口令缺失或错误"

try:
    from zoneinfo import ZoneInfo

    LOCAL_TZ: tzinfo = ZoneInfo(DEFAULT_TIMEZONE)
except Exception:  # pragma: no cover - Windows 无 tzdata 时退化为固定 +08:00（中国无夏令时）
    LOCAL_TZ = timezone(timedelta(hours=8), "UTC+08:00")

LOGGER: Final[logging.Logger] = logging.getLogger("bill_analyzer.config")

STAT_CALIBER_TEXT: Final[str] = (
    "统计口径：仅统计 v_effective_transactions 视图；merged 组只取代表行，"
    "neutral（还款/转账）不计入收支与占比、不参与重复检测；退款归 income/退款；"
    "金额恒为正数并以 direction 表达收支；合并保留全部原始行、绝不物理删除。"
)

DEFAULT_SETTINGS: Final[dict[str, Any]] = {
    "time_window_days": 3,
    "similarity_threshold": 0.75,
    # §3.4.3 五项权重（含 S_amount 基线），与 §7.9 的四项摘要冲突时以本节为准
    "weights": {
        "w_amount": 0.30,
        "w_time": 0.15,
        "w_text": 0.30,
        "w_cross": 0.20,
        "w_method": 0.05,
    },
    "same_source_penalty": 0.85,
    "timezone": DEFAULT_TIMEZONE,
    "currency": "CNY",
    "stat_caliber_text": STAT_CALIBER_TEXT,
    "ocr_provider": "rapidocr",
    "ocr_timeout_seconds": 10,
    "ocr_unload_after_seconds": 300,
    "mail_pull_interval_minutes": 30,
    "zip_auto_crack": True,
    "zip_auto_crack_digits": 6,
    # 中行流水 PDF 每份独立 6 位数字口令：全部候选失败时自动恢复
    "pdf_auto_crack": True,
    "pdf_crack_max_seconds": 300,
    # 同日 + 同店 + 同额 + 出自不同账单 + 时间相符的组直接合并（不进入人工审核队列）
    "auto_merge_same_store": True,
}

# 环境变量 -> settings 键；值按 JSON 解析（数字/布尔/对象），解析失败按字符串处理
ENV_SETTING_KEYS: Final[dict[str, str]] = {
    f"{ENV_PREFIX}TIME_WINDOW_DAYS": "time_window_days",
    f"{ENV_PREFIX}SIMILARITY_THRESHOLD": "similarity_threshold",
    f"{ENV_PREFIX}SAME_SOURCE_PENALTY": "same_source_penalty",
    f"{ENV_PREFIX}TIMEZONE": "timezone",
    f"{ENV_PREFIX}CURRENCY": "currency",
    f"{ENV_PREFIX}OCR_PROVIDER": "ocr_provider",
    f"{ENV_PREFIX}OCR_TIMEOUT_SECONDS": "ocr_timeout_seconds",
    f"{ENV_PREFIX}OCR_UNLOAD_AFTER_SECONDS": "ocr_unload_after_seconds",
    f"{ENV_PREFIX}MAIL_PULL_INTERVAL_MINUTES": "mail_pull_interval_minutes",
    f"{ENV_PREFIX}ZIP_AUTO_CRACK": "zip_auto_crack",
    f"{ENV_PREFIX}ZIP_AUTO_CRACK_DIGITS": "zip_auto_crack_digits",
    f"{ENV_PREFIX}PDF_AUTO_CRACK": "pdf_auto_crack",
    f"{ENV_PREFIX}PDF_CRACK_MAX_SECONDS": "pdf_crack_max_seconds",
    f"{ENV_PREFIX}AUTO_MERGE_SAME_STORE": "auto_merge_same_store",
    "TZ": "timezone",
}


def _env(name: str, default: str = "") -> str:
    """读取环境变量，优先无前缀名再取 ``BILL_ANALYZER_`` 前缀名。

    显式置空（或纯空白）的变量不视为有效值，否则一个空 ``ACCESS_TOKEN``
    会把 ``BILL_ANALYZER_ACCESS_TOKEN`` 静默遮蔽，导致口令守卫失效。
    """
    for candidate in (name, f"{ENV_PREFIX}{name}"):
        value = os.environ.get(candidate)
        if value is not None and value.strip():
            return value
    return default


def ensure_dir(path: Path) -> Path:
    """确保目录存在并返回其 Path。"""
    resolved = Path(path).expanduser()
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def data_dir() -> Path:
    """运行时数据根目录。"""
    return Path(_env("DATA_DIR", str(PROJECT_ROOT / "data"))).expanduser().resolve()


def db_path() -> Path:
    """SQLite 主库路径。"""
    custom = _env("DB_PATH", "")
    if custom:
        return Path(custom).expanduser().resolve()
    return data_dir() / "bill.db"


def secret_key_path() -> Path:
    """Fernet 主密钥文件路径。"""
    custom = _env("SECRET_KEY_PATH", "")
    if custom:
        return Path(custom).expanduser().resolve()
    return data_dir() / ".secret_key"


def static_dir() -> Path:
    """前端构建产物目录；缺失时 main.py 降级为提示页。"""
    return Path(_env("STATIC_DIR", str(PROJECT_ROOT / "frontend" / "dist"))).expanduser().resolve()


def uploads_dir() -> Path:
    """上传文件落地目录。"""
    return ensure_dir(data_dir() / "uploads")


def exports_dir() -> Path:
    """导出 CSV 落地目录。"""
    return ensure_dir(data_dir() / "exports")


def logs_dir() -> Path:
    """日志落地目录。"""
    return ensure_dir(data_dir() / "logs")


def models_dir() -> Path:
    """本地 OCR 模型目录。"""
    return ensure_dir(data_dir() / "models")


def access_token() -> str:
    """访问口令（env）；仅用于首次启动播种与日志脱敏登记，不参与运行期判定。"""
    return _env("ACCESS_TOKEN", "").strip()


def ocr_engines_available() -> bool:
    """探测本地 OCR 引擎是否可导入（不加载模型）。"""
    import importlib.util

    return any(
        importlib.util.find_spec(name) is not None
        for name in ("rapidocr_onnxruntime", "pytesseract")
    )


def scheduler_enabled() -> bool:
    """是否允许启动定时调度（测试环境默认关闭）。"""
    return _env("DISABLE_SCHEDULER", "0") not in ("1", "true", "TRUE", "yes")


def ocr_enabled() -> bool:
    """是否允许启动 OCR 后台能力（默认关闭，调用时按需加载）。"""
    return _env("DISABLE_OCR", "1") not in ("1", "true", "TRUE", "yes")


def now_iso() -> str:
    """当前 Asia/Shanghai 时间的 ISO 字符串（秒精度，带 +08:00）。"""
    return datetime.now(LOCAL_TZ).isoformat(timespec="seconds")


def _decode_setting(value: Any) -> Any:
    """把 settings 表中的文本还原为 Python 值。"""
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text:
        return ""
    if text[0] in "[{":
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?\d+\.\d+", text):
        return float(text)
    if text.lower() in ("true", "false"):
        return text.lower() == "true"
    return text


def _encode_setting(value: Any) -> str:
    """把 Python 值序列化为 settings 表可存储文本。"""
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _load_settings_table() -> dict[str, Any]:
    """从 settings 表读取已保存配置；数据库/表不存在时返回空字典。"""
    database = db_path()
    if not database.exists():
        return {}
    result: dict[str, Any] = {}
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(str(database), timeout=5)
        cursor = connection.execute("SELECT key, value FROM settings")
        for key, value in cursor.fetchall():
            result[str(key)] = _decode_setting(value)
    except sqlite3.Error as exc:
        LOGGER.debug("读取 settings 表失败（可忽略）: %s", exc)
    finally:
        if connection is not None:
            connection.close()
    return result


def _load_env_overrides() -> dict[str, Any]:
    """读取环境变量覆盖项。"""
    result: dict[str, Any] = {}
    for env_name, setting_key in ENV_SETTING_KEYS.items():
        raw = os.environ.get(env_name)
        if raw is None:
            continue
        result[setting_key] = _decode_setting(raw)
    return result


def get_settings() -> dict[str, Any]:
    """返回合并后的配置：环境变量 > settings 表 > 内置默认。"""
    merged: dict[str, Any] = {key: json.loads(json.dumps(value, ensure_ascii=False))
                              for key, value in DEFAULT_SETTINGS.items()}
    merged.update(_load_settings_table())
    merged.update(_load_env_overrides())
    return merged


def get_setting(key: str, default: Any = None) -> Any:
    """读取单个配置项。"""
    return get_settings().get(key, DEFAULT_SETTINGS.get(key, default))


def save_settings(values: dict[str, Any], connection: sqlite3.Connection) -> None:
    """把配置写入 settings 表（调用方负责事务）。"""
    stamp = now_iso()
    for key, value in values.items():
        connection.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (str(key), _encode_setting(value), stamp),
        )


class SecretStore:
    """基于 Fernet 的本地凭据存储。

    密钥保存在 ``data/.secret_key``，首次使用自动生成并尽可能收紧文件权限。
    凭据只以密文写入 ``data/secrets`` 表，日志与 API 均不回显明文。
    **可逆**：只用于邮箱授权码与密码本，绝不用于登录口令（口令走 PBKDF2）。
    """

    def __init__(self, key_path: Path | None = None) -> None:
        self.key_path: Path = Path(key_path).expanduser() if key_path else secret_key_path()

    def _load_or_create_key(self) -> bytes:
        if self.key_path.exists():
            key = self.key_path.read_bytes().strip()
            if key:
                return key
        if not _FERNET_AVAILABLE:
            raise RuntimeError("cryptography 未安装，无法使用 Fernet 凭据存储")
        ensure_dir(self.key_path.parent)
        key = Fernet.generate_key()
        self.key_path.write_bytes(key)
        try:
            self.key_path.chmod(0o600)
        except OSError:  # pragma: no cover - Windows 文件权限语义不同
            LOGGER.debug("无法设置 .secret_key 权限为 600（当前平台限制）")
        return key

    def encrypt(self, plain: str) -> str:
        """加密明文并返回 URL-safe base64 密文字符串。"""
        if not _FERNET_AVAILABLE:
            raise RuntimeError("cryptography 未安装，无法使用 Fernet 凭据存储")
        cipher = Fernet(self._load_or_create_key())
        return cipher.encrypt(str(plain).encode("utf-8")).decode("ascii")

    def decrypt(self, cipher_text: str) -> str:
        """解密密文；密钥不匹配或密文损坏时抛出 RuntimeError。"""
        if not _FERNET_AVAILABLE:
            raise RuntimeError("cryptography 未安装，无法使用 Fernet 凭据存储")
        cipher = Fernet(self._load_or_create_key())
        try:
            return cipher.decrypt(str(cipher_text).encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError, UnicodeDecodeError) as exc:
            raise RuntimeError("凭据解密失败：密钥不匹配或密文已损坏") from exc


_REGISTERED_SECRETS: set[str] = set()

# JSON 字段名形态：现有 key=value 正则要求 "token" 后紧跟 = : ：，
# 命不中 {"new_token":"..."} / {"current_token":"..."}，故单独补一条三分组规则。
_JSON_SECRET_PATTERN: Final[re.Pattern[str]] = re.compile(
    r'(?i)("(?:current_token|new_token|confirm_new_token|access_token|token|password|secret)"\s*:\s*")([^"\\]*)(")'
)
_REDACT_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    _JSON_SECRET_PATTERN,
    re.compile(r"(?i)(password|passwd|pwd|secret|token|authorization|api[_-]?key|授权码|密码|凭据|口令)\s*[=:：]\s*([^\s,;&'\"}\]]+)"),
    re.compile(r"(?i)(bearer\s+)([A-Za-z0-9._\-]{8,})"),
    re.compile(r"(?i)(x-access-token\s*[=:：]\s*)([^\s,;&]+)"),
)
_REDACTION: Final[str] = "***REDACTED***"


def register_secret(value: str | None) -> None:
    """登记运行期敏感值，日志中出现时将被整体替换。"""
    if value and len(str(value)) >= 4:
        _REGISTERED_SECRETS.add(str(value))


def _redact_match(match: re.Match[str]) -> str:
    """按匹配分组数决定脱敏形式：三分组保留闭合引号，其余只保留前缀。"""
    if match.lastindex == 3:
        return f"{match.group(1)}{_REDACTION}{match.group(3)}"
    return f"{match.group(1)}{_REDACTION}"


class RedactingFilter(logging.Filter):
    """日志脱敏过滤器：屏蔽已登记密钥与常见 key=value / JSON 凭据模式。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - 日志格式化异常不应中断业务
            return True
        redacted = message
        for pattern in _REDACT_PATTERNS:
            redacted = pattern.sub(_redact_match, redacted)
        for secret_value in sorted(_REGISTERED_SECRETS, key=len, reverse=True):
            if secret_value in redacted:
                redacted = redacted.replace(secret_value, _REDACTION)
        record.msg = redacted
        record.args = ()
        return True


_LOGGING_INSTALLED: bool = False
_BASE_RECORD_FACTORY: Callable[..., logging.LogRecord] = logging.getLogRecordFactory()
_GLOBAL_REDACTOR: Final[RedactingFilter] = RedactingFilter()


def _redacting_record_factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
    """全局 LogRecord 工厂：记录创建的瞬间即脱敏。

    ``logger.addFilter`` 只对直接记录到该 logger 的消息生效，子 logger
    （如 ``bill_analyzer.channels``）不会继承父 logger 的 Filter；uvicorn
    后续的 ``dictConfig`` 也可能替换掉 Handler。放在工厂层可覆盖所有
    logger 与 Handler，且不受上述两者影响。
    """
    record = _BASE_RECORD_FACTORY(*args, **kwargs)
    _GLOBAL_REDACTOR.filter(record)
    return record


def install_logging(level: str = "INFO") -> None:
    """安装全局日志（含脱敏），重复调用幂等。

    三重保障：① 全局 LogRecord 工厂（覆盖全部 logger 与后续新增 Handler）；
    ② 父 logger 级 Filter；③ 现有 Handler 级 Filter。任一层生效即不会
    把明文凭据写进日志。
    """
    global _LOGGING_INSTALLED
    if _LOGGING_INSTALLED:
        return
    numeric_level = getattr(logging, str(level).upper(), logging.INFO)
    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    logging.setLogRecordFactory(_redacting_record_factory)
    for logger in (logging.getLogger(), logging.getLogger("uvicorn"),
                   logging.getLogger("uvicorn.error"), logging.getLogger("uvicorn.access"),
                   logging.getLogger("bill_analyzer")):
        logger.addFilter(_GLOBAL_REDACTOR)
        for handler in logger.handlers:
            handler.addFilter(_GLOBAL_REDACTOR)
    register_secret(access_token())
    _LOGGING_INSTALLED = True


class AccessGuard:
    """访问口令守卫：只拦截 ``/api/*``，放行 ``/api/health`` 与静态资源。

    以 :class:`starlette.middleware.base.BaseHTTPMiddleware` 的 dispatch 形式注册：
    ``app.add_middleware(BaseHTTPMiddleware, dispatch=guard)``。

    改造后 guard **不再持有明文口令**，而是持有可原地替换的
    :class:`app.access.TokenVerifier`。``required`` 为动态属性，因此
    ``/api/health`` 的闭包引用、middleware 持有的 dispatch 与
    ``app.state.access_required`` 始终指向同一实例、同一取值。
    """

    def __init__(self, token_or_verifier: "str | TokenVerifier" = "") -> None:
        if isinstance(token_or_verifier, str):
            # 延迟导入：config 模块此时已完全加载，不会形成 config ↔ access 循环。
            from app.access import StaticTokenVerifier

            token = (token_or_verifier or "").strip()
            self._verifier: Any = StaticTokenVerifier(token)
            register_secret(token)  # 兼容 AccessGuard(str) 旧测试：登记明文用于脱敏
        else:
            self._verifier = token_or_verifier

    @property
    def required(self) -> bool:
        """是否启用口令校验（动态读取当前校验器）。"""
        return bool(self._verifier.required)

    def replace_verifier(self, verifier: "TokenVerifier") -> None:
        """原地替换校验器：不重建 middleware、不重启进程。"""
        self._verifier = verifier

    async def __call__(self, request: Request, call_next: Callable[..., Any]) -> Any:
        path = request.url.path.rstrip("/") or "/"
        if not self.required or not path.startswith("/api/") or path == "/api/health":
            return await call_next(request)
        supplied = request.headers.get("X-Access-Token", "")
        if supplied and self._verifier.verify(supplied):
            return await call_next(request)
        return JSONResponse(
            status_code=401,
            content={"code": 1002, "data": None, "message": UNAUTHORIZED_MESSAGE},
        )
