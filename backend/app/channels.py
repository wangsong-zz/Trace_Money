"""T05 进阶通道：邮箱 IMAP、可选 OCR、进程内调度与加密密码本。

设计约束（docs/ARCHITECTURE.md §3.7.5 / §3.7.6 / §4.3 / §4.4 / §5.5）：

* 邮箱：``IMAP4_SSL`` + ``SELECT ... readonly`` + ``FETCH (BODY.PEEK[])``，
  **不设置 ``\\Seen``、不删信**，靠自维护 UID 集合实现幂等拉取；
* 附件：传统 ZipCrypto 用标准库 ``zipfile``，AES 用 ``pyzipper`` 兜底；
  解密解压后的可解析文件统一交给 :class:`app.services.ImportService`，
  ``channel=mail``，与手动上传共享同一套幂等 / 归一化 / 重复检测管线；
* OCR：Provider 可插拔、模型懒加载、``asyncio.Semaphore(1)`` 并发限 1、
  单张超时、空闲卸载；依赖缺失 / 识别失败返回 **HTTP 200 + code 5001/5002
  + 空候选**，前端切到纯手工录入，绝不阻塞主链路；
* OCR 入账：生成候选 CSV，注册 ``source=ocr`` 解析器后复用统一导入管线
  （``channel=ocr``），同样享受文件哈希 + 流水号幂等；
* 密码本：Fernet 密文入库，API 只回名称 + ``configured`` / ``has_value``。

表结构沿用 T01 既定的 15 张表，**不新增表、不新增列**：已处理邮件 UID 集合
存放于 ``settings`` 表的 ``mail.processed_uids`` 键（JSON 数组），并同时写入
``mail_logs.detail`` 便于审计追溯。``ocr_jobs.status`` / ``ocr_candidates.row_status``
使用 DDL 既定枚举值（``failed`` / ``discarded`` / ``success``），不引入 DDL 之外的取值。
"""

from __future__ import annotations

import asyncio
import base64
import email
import fnmatch
import hashlib
import imaplib
import importlib.util
import io
import json
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.header import decode_header, make_header
from pathlib import Path
from typing import Any, Callable, Sequence

from app import config
from app import pdfcrack
from app import zipcrack
from app.db import Repository
from app.parsers import PARSER_REGISTRY, ParseContext, register
from app.parsers.common import (
    ParseError,
    classify_direction,
    clean_text,
    read_delimited_rows,
    to_cents,
    to_time_triplet,
    warn,
)
from app.schemas import (
    CATEGORY_VALUES,
    DEFAULT_CATEGORY,
    DIRECTION_VALUES,
    SOURCE_VALUES,
    BizError,
    ErrorCode,
    ImportChannel,
    ImportFileResult,
    MailConfigIn,
    MailConfigOut,
    MailLogOut,
    MailPullResult,
    MailRuleIn,
    MailRuleOut,
    OcrCandidateOut,
    OcrCandidatePatch,
    OcrCommitRequest,
    OcrJobOut,
    OcrProviderOut,
    ParseResult,
    ParseWarning,
    RawRow,
    SecretIn,
    SecretOut,
    Source,
    TestConnectionResult,
)
from app.services import ImportContext, ImportService, cents_to_yuan, yuan_to_cents

LOGGER: logging.Logger = logging.getLogger("bill_analyzer.channels")

MAIL_TIMEOUT_SECONDS: int = 10
OCR_TIMEOUT_SECONDS: int = 10
MAX_OCR_IMAGE_BYTES: int = 15 * 1024 * 1024
PROCESSED_UIDS_KEY: str = "mail.processed_uids"
PROCESSED_UIDS_LIMIT: int = 5000
MAIL_JOB_ID: str = "mail_pull"
# 周期上限：7 天。原来卡在 1440（1 天），"每 2 天检查一次"会被私自压回 1 天。
MAX_PULL_INTERVAL_MINUTES: int = 10080
# 进程启动后先拉一次的时间；给数据库/网络留出就绪时间，避免开机瞬间抢连接。
BOOTSTRAP_PULL_DELAY_MINUTES: int = 3

ALLOWED_ATTACHMENT_EXTENSIONS: frozenset[str] = frozenset(
    {".csv", ".txt", ".xlsx", ".xlsm", ".pdf", ".zip"}
)
ALLOWED_IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif"}
)
SECRET_KEY_PATTERN: re.Pattern[str] = re.compile(r"^[\w.:\-\u4e00-\u9fff]{1,64}$")

# 按「发件人 / 主题 / 附件名」推断来源的规则表（与 parsers.SOURCE_MARKERS 互补）：
# 打开口令保护的 PDF 抽不出正文，附件名又常常是随机串（如 KA021e4760576b9726b0001.pdf），
# 唯一稳定的线索只剩邮件本身。命中即作为 source_hint 传给导入管线，
# 这样报错能精确成「PDF 需要口令（2004）」而不是「无法识别来源（2002）」。
MAIL_SOURCE_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (Source.BOC.value, ("中国银行", "中行", "bank-of-china", "boc.cn", "boc.com")),
    (Source.CMB.value, ("招商银行", "招行", "cmbchina")),
    (Source.ALIPAY.value, ("支付宝", "alipay", "蚂蚁金服")),
    (Source.WECHAT.value, ("微信支付", "微信账单", "财付通", "wechat", "wxpay", "tenpay")),
)


def infer_source_hint(
    sender: str = "", subject: str = "", file_names: Sequence[str] = ()
) -> str:
    """按发件人 / 主题 / 附件名推断来源提示；认不出来返回空串。

    空串表示"没有线索"，交给文件名规则与正文特征继续识别，不影响原有判别顺序。
    """
    blobs: list[str] = [str(sender or "").lower(), str(subject or "").lower()]
    blobs.extend(str(name or "").lower() for name in file_names)
    for source, keywords in MAIL_SOURCE_HINTS:
        for blob in blobs:
            if any(keyword in blob for keyword in keywords):
                return source
    return ""


def _safe_name(file_name: str) -> str:
    """去掉路径部分，只保留文件名，避免目录穿越。"""
    cleaned = str(file_name or "").replace("\\", "/").split("/")[-1].strip()
    return cleaned or "attachment.bin"


def _safe_error(exc: BaseException, secret: str = "") -> str:
    """把异常转成可展示文本，并抹掉可能混入的明文凭据。"""
    text = str(exc) or exc.__class__.__name__
    if secret and secret in text:
        text = text.replace(secret, "***REDACTED***")
    return text[:300]


def _decode_mime(value: str) -> str:
    """解码 MIME 编码的邮件头（发件人 / 主题 / 附件名）。"""
    try:
        return str(make_header(decode_header(str(value or ""))))
    except Exception:  # 畸形头不影响整封邮件
        return str(value or "")


# ---------------------------------------------------------------------------
# 1. 密码本（Fernet 密文入库，绝不明文回显）
# ---------------------------------------------------------------------------
class SecretBook:
    """加密凭据本：``secrets(key, cipher, updated_at)``。

    命名约定：``zip:<名称>`` / ``pdf:<名称>`` 分别作为加密附件候选密码，
    邮箱 IMAP 授权码单独存于 ``mail_config.secret_cipher``。
    """

    def __init__(
        self,
        repo: Repository | None = None,
        store: config.SecretStore | None = None,
    ) -> None:
        self.repo: Repository = repo or Repository()
        self._owns_repo: bool = repo is None
        self.store: config.SecretStore = store or config.SecretStore()

    def close(self) -> None:
        """关闭自行创建的连接。"""
        if self._owns_repo:
            self.repo.close()

    def list_items(self) -> list[SecretOut]:
        """列出凭据名称与更新时刻；不解密、不回显明文。"""
        rows = self.repo.query("SELECT key, cipher, updated_at FROM secrets ORDER BY key ASC")
        return [
            SecretOut(
                key=str(row["key"]),
                configured=bool(row["cipher"]),
                updated_at=str(row["updated_at"]),
            )
            for row in rows
        ]

    def put(self, payload: SecretIn) -> SecretOut:
        """新增 / 覆盖一条凭据（密文存储）。"""
        key = str(payload.key or "").strip()
        if not key or not SECRET_KEY_PATTERN.match(key):
            raise BizError.invalid_param("凭据名称须为 1~64 个字符（字母/数字/下划线/点/连字符/中文）")
        value = str(payload.value or "")
        if not value:
            raise BizError.invalid_param("凭据内容不能为空")
        try:
            cipher = self.store.encrypt(value)
        except RuntimeError as exc:
            raise BizError(int(ErrorCode.INTERNAL_ERROR), f"凭据加密失败：{exc}", 500) from exc
        config.register_secret(value)
        stamp = config.now_iso()
        with self.repo.transaction() as connection:
            connection.execute(
                "INSERT INTO secrets (key, cipher, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET cipher = excluded.cipher, "
                "updated_at = excluded.updated_at",
                (key, cipher, stamp),
            )
        LOGGER.info("密码本凭据已更新：key=%s（密文，不记录明文）", key)
        return SecretOut(key=key, configured=True, updated_at=stamp)

    def delete(self, key: str) -> bool:
        """删除一条凭据，返回是否命中。"""
        with self.repo.transaction() as connection:
            cursor = connection.execute("DELETE FROM secrets WHERE key = ?", (str(key),))
            return int(cursor.rowcount) > 0

    def get(self, key: str) -> str:
        """读取一条凭据明文（仅内部使用，绝不写入响应或日志）。"""
        row = self.repo.query_one("SELECT cipher FROM secrets WHERE key = ?", (str(key),))
        if row is None or not row["cipher"]:
            return ""
        try:
            return self.store.decrypt(str(row["cipher"]))
        except RuntimeError as exc:
            raise BizError(int(ErrorCode.INTERNAL_ERROR), f"凭据 {key} 解密失败：{exc}", 500) from exc

    def candidates(self, kind: str) -> list[str]:
        """返回某类凭据的全部候选明文（去空白、去重、跳过损坏项）。"""
        prefix = f"{kind}:"
        rows = self.repo.query(
            "SELECT key, cipher FROM secrets WHERE key = ? OR key LIKE ? ORDER BY key ASC",
            (kind, prefix + "%"),
        )
        values: list[str] = []
        for row in rows:
            if not row["cipher"]:
                continue
            try:
                plain = self.store.decrypt(str(row["cipher"])).strip()
            except RuntimeError:
                continue
            if plain and plain not in values:
                values.append(plain)
        return values


def _passwords(kind: str, explicit: str = "", book: SecretBook | None = None) -> list[str]:
    """合并显式密码与密码本候选，显式优先。"""
    result: list[str] = []
    if explicit and explicit.strip():
        result.append(explicit.strip())
    if book is not None:
        for value in book.candidates(kind):
            if value not in result:
                result.append(value)
    return result


def _crack_pdf_password(path: Path, max_seconds: int) -> str | None:
    """用独立子进程恢复 6 位数字 PDF 口令；失败返回 None，绝不影响主进程。

    以 ``subprocess`` 而非 ``multiprocessing.Pool`` 启动，是为了避免在
    APScheduler 线程 / uvicorn 线程池里 fork 造成死锁。子进程内部才做多核并行。
    """
    try:
        params = pdfcrack.extract_params(path.read_bytes())
    except (OSError, pdfcrack.EncryptedPDFError):
        return None
    workers = max(1, min(4, os.cpu_count() or 1))
    command = [
        sys.executable, "-m", "app.pdfcrack",
        "--o", params["O"].hex(),
        "--u", params["U"].hex(),
        "--id", params["ID"].hex(),
        "--p", str(params["P"]),
        "--length", str(params["Length"]),
        "--r", str(params["R"]),
        "--workers", str(workers),
        "--max-seconds", str(max_seconds),
    ]
    try:
        completed = subprocess.run(
            command,
            cwd=str(Path(__file__).resolve().parent.parent),
            capture_output=True,
            text=True,
            timeout=max_seconds + 30,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if completed.returncode != 0:
        return None
    for line in reversed((completed.stdout or "").splitlines()):
        candidate = line.strip()
        if re.fullmatch(r"\d{6}", candidate):
            return candidate
    return None


# ---------------------------------------------------------------------------
# 2. 加密 ZIP 解压（传统 ZipCrypto + pyzipper AES 兜底）
# ---------------------------------------------------------------------------
def _write_members(
    members: list[tuple[str, bytes]], target_dir: Path
) -> list[Path]:
    """把解压出的成员写到临时目录；扁平化文件名并过滤扩展名。"""
    config.ensure_dir(target_dir)
    paths: list[Path] = []
    for name, blob in members:
        safe = _safe_name(name)
        suffix = Path(safe).suffix.lower()
        if suffix not in ALLOWED_ATTACHMENT_EXTENSIONS:
            continue
        target = target_dir / f"{uuid.uuid4().hex[:10]}_{safe}"
        try:
            target.write_bytes(blob)
        except OSError as exc:
            LOGGER.warning("写出附件 %s 失败：%s", safe, exc)
            continue
        paths.append(target)
    return paths


def _read_zip_members(
    archive: Any, passwords: Sequence[str]
) -> list[tuple[str, bytes]]:
    """从 ZipFile / AESZipFile 中读取全部成员，逐个尝试密码。"""
    infos = [info for info in archive.infolist() if not info.is_dir()]
    if not infos:
        raise ParseError(2004, "ZIP 压缩包内没有文件")
    candidates: list[str] = list(passwords) or [""]
    last_error: BaseException | None = None
    for password in candidates:
        try:
            archive.setpassword(password.encode("utf-8"))
            blobs: list[tuple[str, bytes]] = []
            for info in infos:
                blobs.append((info.filename, archive.read(info.filename)))
            return blobs
        except Exception as exc:  # 密码错误 / AES 不兼容，继续尝试下一个
            last_error = exc
            continue
    raise ParseError(
        int(ErrorCode.ENCRYPTED_PASSWORD_REQUIRED),
        f"加密 ZIP 密码缺失或不正确（{_safe_error(last_error or RuntimeError('unknown'))}）",
    )


def resolve_passwords(
    kind: str, explicit: str = "", book: SecretBook | None = None
) -> list[str]:
    """公开入口：合并显式密码与密码本候选（``kind`` 为 ``zip`` / ``pdf``）。"""
    return _passwords(kind, explicit, book)


def _unzip(source: Path, passwords: Sequence[str], target_dir: Path) -> list[Path]:
    """按给定候选口令解压一次；全部失败抛 2004。"""
    standard_error: BaseException | None = None
    try:
        with zipfile.ZipFile(str(source)) as archive:
            return _write_members(_read_zip_members(archive, passwords), target_dir)
    except ParseError:
        raise
    except Exception as exc:  # AES / 压缩方式不兼容，转 pyzipper
        standard_error = exc

    if importlib.util.find_spec("pyzipper") is None:
        raise ParseError(
            int(ErrorCode.ENCRYPTED_PASSWORD_REQUIRED),
            f"无法解压加密 ZIP（缺少 pyzipper 且标准库失败：{_safe_error(standard_error or RuntimeError('unknown'))}）",
        )
    try:
        import pyzipper

        with pyzipper.AESZipFile(str(source)) as archive:
            return _write_members(_read_zip_members(archive, passwords), target_dir)
    except ParseError:
        raise
    except Exception as exc:
        raise ParseError(
            int(ErrorCode.ENCRYPTED_PASSWORD_REQUIRED),
            f"无法解压加密 ZIP：{_safe_error(exc)}",
        ) from exc


def extract_archive(
    path: Path,
    passwords: Sequence[str],
    target_dir: Path,
    auto_crack: bool = False,
    report: dict[str, Any] | None = None,
) -> list[Path]:
    """解压 ZIP 附件；非 ZIP 原样返回。

    先走标准库 ``zipfile``（传统 ZipCrypto，覆盖微信 / 支付宝常见导出），
    失败时再用 ``pyzipper.AESZipFile`` 处理 AES 加密包。

    ``auto_crack=True`` 时，候选口令全部落空会再尝试恢复 6 位纯数字口令：
    支付宝 / 微信账单的口令只通过 App 内消息推送，邮件里根本拿不到，
    与其等人抄一遍，不如本地几十秒穷举出来（见 :mod:`app.zipcrack`）。
    """
    source = Path(path)
    if source.suffix.lower() != ".zip":
        return [source]
    if not source.is_file():
        raise ParseError(2004, f"ZIP 附件不存在：{source.name}")

    try:
        return _unzip(source, passwords, target_dir)
    except ParseError as exc:
        if not auto_crack or int(exc.code) != int(ErrorCode.ENCRYPTED_PASSWORD_REQUIRED):
            raise
        try:
            digits = int(config.get_setting("zip_auto_crack_digits", zipcrack.DEFAULT_DIGITS))
        except (TypeError, ValueError):
            digits = zipcrack.DEFAULT_DIGITS
        result = zipcrack.crack(source, digits=max(1, min(9, digits)))
        if result is None:
            raise
        if report is not None:
            report.update({
                "cracked": True,
                "cracked_digits": result.digits,
                "cracked_seconds": round(result.elapsed, 1),
            })
        LOGGER.info(
            "加密 ZIP %s 已恢复 %d 位数字口令（耗时 %.1fs），改用该口令重新解压",
            source.name, result.digits, result.elapsed,
        )
        return _unzip(source, [result.password], target_dir)


def expand_upload_paths(
    paths: Sequence[Path],
    passwords: Sequence[str],
    work_dir: Path,
    auto_crack: bool = False,
    reports: dict[str, dict[str, Any]] | None = None,
) -> list[Path]:
    """批量展开上传文件里的 ZIP（非 ZIP 原样保留），供统一导入管线消费。"""
    expanded: list[Path] = []
    for path in paths:
        source = Path(path)
        if source.suffix.lower() != ".zip":
            expanded.append(source)
            continue
        report: dict[str, Any] = {}
        try:
            expanded.extend(
                extract_archive(
                    source, passwords, work_dir / f"x_{uuid.uuid4().hex[:10]}",
                    auto_crack=auto_crack, report=report,
                )
            )
        except ParseError as exc:
            LOGGER.info("附件 %s 解压失败：%s", source.name, exc.reason)
            # 保留原 ZIP，交给导入管线记录为带 2004 原因的逐文件失败结果
            expanded.append(source)
        if report and reports is not None:
            reports[source.name] = report
    return expanded


# ---------------------------------------------------------------------------
# 3. 邮箱 IMAP（BODY.PEEK + UID 幂等 + 附件复用导入管线）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class MailMessage:
    """一封邮件的轻量视图（不含正文，避免把凭据写进日志）。"""

    uid: str = ""
    sender: str = ""
    subject: str = ""
    attachments: list[tuple[str, bytes]] = field(default_factory=list)


@dataclass(frozen=True)
class PullOutcome:
    """立即拉取的内部结果：业务码 + 对外数据。"""

    code: int = 0
    result: MailPullResult = field(default_factory=MailPullResult)


@dataclass(frozen=True)
class TestOutcome:
    """测试连接的内部结果：业务码 + 对外数据。"""

    code: int = 0
    result: TestConnectionResult = field(default_factory=TestConnectionResult)


def _default_imap_client(cfg: dict[str, Any]) -> Any:
    """创建 IMAP 客户端；测试可整体替换本函数以注入 fake。"""
    host = str(cfg.get("host") or "")
    port = int(cfg.get("port") or 993)
    if bool(cfg.get("use_ssl", True)):
        return imaplib.IMAP4_SSL(host, port, timeout=MAIL_TIMEOUT_SECONDS)
    return imaplib.IMAP4(host, port, timeout=MAIL_TIMEOUT_SECONDS)


def _close_client(client: Any) -> None:
    """尽力登出 IMAP 客户端；失败只记 debug（连接可能已断开）。"""
    if client is None:
        return
    try:
        client.logout()
    except Exception:
        LOGGER.debug("IMAP logout 失败（可忽略）")


# ---------------------------------------------------------------------------
# 2.5 文件夹名编码（IMAP 修改版 UTF-7，RFC 3501 §5.1.3）
# ---------------------------------------------------------------------------
# ``imaplib`` 会以 ASCII 编码命令参数，中文文件夹名（QQ / 163 的默认命名习惯）
# 直接传进去会抛 UnicodeEncodeError；协议层要求先用修改版 UTF-7 编码。
# 约定：数据库里存人类可读名（如「账单」），只在真正发命令时才编码。
def _encode_mailbox(name: str) -> str:
    """把文件夹名编码为 IMAP 修改版 UTF-7；纯 ASCII 名原样返回。"""
    text = str(name or "").strip() or "INBOX"
    if all(0x20 <= ord(char) <= 0x7E for char in text):
        return text
    chunks: list[str] = []
    pending: list[str] = []

    def _flush() -> None:
        if not pending:
            return
        raw = "".join(pending).encode("utf-16-be")
        encoded = base64.b64encode(raw).decode("ascii").rstrip("=")
        chunks.append("&" + encoded.replace("/", ",") + "-")
        pending.clear()

    for char in text:
        if 0x20 <= ord(char) <= 0x7E:
            _flush()
            chunks.append("&-" if char == "&" else char)
        else:
            pending.append(char)
    _flush()
    return "".join(chunks)


def _decode_mailbox(name: str) -> str:
    """把 IMAP 修改版 UTF-7 还原为人类可读名；已是明文则原样返回。"""
    text = str(name or "")
    if "&" not in text:
        return text
    out: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char != "&":
            out.append(char)
            index += 1
            continue
        end = text.find("-", index)
        if end < 0:
            out.append(text[index:])
            break
        token = text[index + 1 : end]
        if not token:
            out.append("&")
        else:
            padded = token.replace(",", "/")
            padded += "=" * (-len(padded) % 4)
            try:
                out.append(base64.b64decode(padded).decode("utf-16-be"))
            except (ValueError, UnicodeDecodeError):
                out.append(text[index : end + 1])
        index = end + 1
    return "".join(out)


_LIST_PATTERN: re.Pattern[str] = re.compile(
    r'^\((?P<flags>[^)]*)\)\s+(?P<delim>"[^"]*"|NIL)\s+(?P<name>.+)$'
)


def _parse_list_line(raw: str) -> tuple[str, str] | None:
    """解析 ``LIST`` 的一行，返回 ``(可读名, flags)``；无法解析返回 None。"""
    match = _LIST_PATTERN.match(str(raw or "").strip())
    if match is None:
        return None
    name = match.group("name").strip()
    if len(name) >= 2 and name.startswith('"') and name.endswith('"'):
        name = name[1:-1]
    return _decode_mailbox(name), match.group("flags")


def _parse_mail_message(uid: str, raw: bytes) -> MailMessage:
    """把 RFC822 原始字节解析为 MailMessage，只保留附件字节。"""
    message = email.message_from_bytes(raw)
    attachments: list[tuple[str, bytes]] = []
    for part in message.walk():
        if part.get_content_maintype() == "multipart":
            continue
        name = _decode_mime(part.get_filename() or "")
        if not name:
            continue
        try:
            payload = part.get_payload(decode=True) or b""
        except Exception:  # 单个附件解码失败不影响其它附件
            payload = b""
        if payload:
            attachments.append((_safe_name(name), payload))
    return MailMessage(
        uid=uid,
        sender=_decode_mime(message.get("From", "")),
        subject=_decode_mime(message.get("Subject", "")),
        attachments=attachments,
    )


class MailService:
    """邮箱配置 / 规则 / 拉取 / 日志服务。"""

    def __init__(
        self,
        repo: Repository | None = None,
        store: config.SecretStore | None = None,
        client_factory: Callable[[dict[str, Any]], Any] | None = None,
    ) -> None:
        self.repo: Repository = repo or Repository()
        self._owns_repo: bool = repo is None
        self.store: config.SecretStore = store or config.SecretStore()
        self._client_factory: Callable[[dict[str, Any]], Any] = (
            client_factory or _default_imap_client
        )

    def close(self) -> None:
        """关闭自行创建的连接。"""
        if self._owns_repo:
            self.repo.close()

    # ------------------------------ 配置 ---------------------------------
    def _ensure_row(self) -> dict[str, Any]:
        """确保 id=1 的单行配置存在并返回。"""
        row = self.repo.query_one("SELECT * FROM mail_config WHERE id = 1")
        if row is None:
            stamp = config.now_iso()
            self.repo.execute(
                "INSERT OR IGNORE INTO mail_config (id, enabled, host, port, username, "
                "secret_cipher, folder, use_ssl, mark_as_read, interval_minutes, "
                "last_pull_at, created_at, updated_at) "
                "VALUES (1, 0, '', 993, '', '', 'INBOX', 1, 0, 30, NULL, ?, ?)",
                (stamp, stamp),
            )
            row = self.repo.query_one("SELECT * FROM mail_config WHERE id = 1")
        assert row is not None
        return row

    def _effective(self, row: dict[str, Any]) -> dict[str, Any]:
        """把数据库行转成内部配置（含解密后的授权码，仅驻留内存）。"""
        cipher = str(row.get("secret_cipher") or "")
        password = ""
        if cipher:
            try:
                password = self.store.decrypt(cipher)
            except RuntimeError as exc:
                LOGGER.warning("邮箱授权码解密失败：%s", exc)
        return {
            "enabled": bool(row["enabled"]),
            "host": str(row["host"] or ""),
            "port": int(row["port"] or 993),
            "username": str(row["username"] or ""),
            "password": password,
            "folder": str(row["folder"] or "INBOX"),
            "use_ssl": bool(row["use_ssl"]),
            "mark_as_read": bool(row["mark_as_read"]),
            "interval_minutes": int(row["interval_minutes"] or 30),
            "complete": bool(row["host"] and row["username"] and password),
        }

    def get_config(self) -> MailConfigOut:
        """读取邮箱配置（脱敏，只回 ``secret_configured``）。"""
        row = self._ensure_row()
        return MailConfigOut(
            id=1,
            enabled=bool(row["enabled"]),
            host=str(row["host"] or ""),
            port=int(row["port"] or 993),
            username=str(row["username"] or ""),
            secret_configured=bool(row["secret_cipher"]),
            folder=str(row["folder"] or "INBOX"),
            use_ssl=bool(row["use_ssl"]),
            mark_as_read=bool(row["mark_as_read"]),
            interval_minutes=int(row["interval_minutes"] or 30),
            last_pull_at=row["last_pull_at"],
        )

    def save_config(self, payload: MailConfigIn) -> MailConfigOut:
        """写入邮箱配置；密码为空表示沿用既有密文。"""
        host = str(payload.host or "").strip()
        username = str(payload.username or "").strip()
        port = int(payload.port or 993)
        interval = int(payload.interval_minutes or 30)
        if not 1 <= port <= 65535:
            raise BizError.invalid_param("IMAP 端口须在 1~65535 之间")
        if not 1 <= interval <= MAX_PULL_INTERVAL_MINUTES:
            raise BizError.invalid_param(
                f"拉取周期须在 1~{MAX_PULL_INTERVAL_MINUTES} 分钟之间（2880 = 2 天）"
            )

        row = self._ensure_row()
        # 账号变更阻断：换了 host / username 却仍沿用旧账号的授权码，用户会误以为
        # 保存成功，实际下一次拉取必然登录失败。前端先拦一次，这里再兜底一次。
        previous_host = str(row["host"] or "").strip()
        previous_username = str(row["username"] or "").strip()
        account_changed = host != previous_host or username != previous_username
        if account_changed and not payload.password and str(row["secret_cipher"] or ""):
            raise BizError.invalid_param("邮箱账号已变更，请填写新的 IMAP 授权码")

        cipher = str(row["secret_cipher"] or "")
        if payload.password:
            try:
                cipher = self.store.encrypt(payload.password)
            except RuntimeError as exc:
                raise BizError(int(ErrorCode.INTERNAL_ERROR), f"授权码加密失败：{exc}", 500) from exc
            config.register_secret(payload.password)
        if payload.enabled and not (host and username and cipher):
            raise BizError(
                int(ErrorCode.MAIL_CONFIG_MISSING),
                "启用邮箱拉取前须填写 host / 账号 / IMAP 授权码",
                400,
            )
        stamp = config.now_iso()
        with self.repo.transaction() as connection:
            connection.execute(
                "UPDATE mail_config SET enabled = ?, host = ?, port = ?, username = ?, "
                "secret_cipher = ?, folder = ?, use_ssl = ?, mark_as_read = ?, "
                "interval_minutes = ?, updated_at = ? WHERE id = 1",
                (
                    1 if payload.enabled else 0, host, port, username, cipher,
                    str(payload.folder or "INBOX").strip() or "INBOX",
                    1 if payload.use_ssl else 0,
                    1 if payload.mark_as_read else 0,
                    interval, stamp,
                ),
            )
            # 与通用设置里的同名项保持单一事实来源：否则 settings 表里的旧值会覆盖
            # 这里的 interval，出现「界面显示 60 分钟、实际每 30 分钟跑一次」的错位。
            config.save_settings({"mail_pull_interval_minutes": interval}, connection)
        reload_scheduler()
        return self.get_config()

    # ------------------------------ 规则 ---------------------------------
    def list_rules(self) -> list[MailRuleOut]:
        """列出全部邮件筛选规则。"""
        rows = self.repo.query(
            "SELECT * FROM mail_rules ORDER BY priority ASC, id ASC"
        )
        return [self._rule_out(row) for row in rows]

    @staticmethod
    def _rule_out(row: dict[str, Any]) -> MailRuleOut:
        """数据库行 -> 输出模型。"""
        return MailRuleOut(
            id=int(row["id"]),
            name=str(row["name"] or ""),
            sender_pattern=str(row["sender_pattern"] or ""),
            subject_pattern=str(row["subject_pattern"] or ""),
            source_hint=row["source_hint"],
            enabled=bool(row["enabled"]),
            priority=int(row["priority"] or 100),
            created_at=str(row["created_at"]),
        )

    @staticmethod
    def _validate_rule(payload: MailRuleIn) -> None:
        """规则参数校验。"""
        if not str(payload.sender_pattern or "").strip() and not str(payload.subject_pattern or "").strip():
            raise BizError.invalid_param("发件人匹配串与主题匹配串至少填写一个")
        hint = str(payload.source_hint or "").strip()
        if hint and hint not in SOURCE_VALUES:
            raise BizError.invalid_param(f"非法来源提示：{hint}")

    def create_rule(self, payload: MailRuleIn) -> MailRuleOut:
        """新增邮件筛选规则。"""
        self._validate_rule(payload)
        stamp = config.now_iso()
        with self.repo.transaction() as connection:
            cursor = connection.execute(
                "INSERT INTO mail_rules (name, sender_pattern, subject_pattern, source_hint, "
                "enabled, priority, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    str(payload.name or "").strip(),
                    str(payload.sender_pattern or "").strip(),
                    str(payload.subject_pattern or "").strip(),
                    str(payload.source_hint or "").strip() or None,
                    1 if payload.enabled else 0,
                    int(payload.priority or 100),
                    stamp,
                ),
            )
            rule_id = int(cursor.lastrowid)
        row = self.repo.query_one("SELECT * FROM mail_rules WHERE id = ?", (rule_id,))
        assert row is not None
        return self._rule_out(row)

    def update_rule(self, rule_id: int, payload: MailRuleIn) -> MailRuleOut:
        """更新邮件筛选规则。"""
        self._validate_rule(payload)
        existing = self.repo.query_one("SELECT id FROM mail_rules WHERE id = ?", (rule_id,))
        if existing is None:
            raise BizError.not_found(f"邮件规则 {rule_id} 不存在")
        with self.repo.transaction() as connection:
            connection.execute(
                "UPDATE mail_rules SET name = ?, sender_pattern = ?, subject_pattern = ?, "
                "source_hint = ?, enabled = ?, priority = ? WHERE id = ?",
                (
                    str(payload.name or "").strip(),
                    str(payload.sender_pattern or "").strip(),
                    str(payload.subject_pattern or "").strip(),
                    str(payload.source_hint or "").strip() or None,
                    1 if payload.enabled else 0,
                    int(payload.priority or 100),
                    rule_id,
                ),
            )
        row = self.repo.query_one("SELECT * FROM mail_rules WHERE id = ?", (rule_id,))
        assert row is not None
        return self._rule_out(row)

    def delete_rule(self, rule_id: int) -> bool:
        """删除邮件筛选规则。"""
        with self.repo.transaction() as connection:
            cursor = connection.execute("DELETE FROM mail_rules WHERE id = ?", (rule_id,))
            return int(cursor.rowcount) > 0

    @staticmethod
    def _pattern_matches(pattern: str, value: str) -> bool:
        """通配符 / 子串匹配（大小写不敏感）。"""
        needle = str(pattern or "").strip().lower()
        if not needle:
            return True
        haystack = str(value or "").lower()
        if any(char in needle for char in "*?["):
            return fnmatch.fnmatch(haystack, needle)
        return needle in haystack

    def _match_rule(
        self, message: MailMessage, enabled_rules: Sequence[MailRuleOut] | None = None
    ) -> MailRuleOut | None:
        """按优先级返回首个命中的启用规则；无规则时默认放行。"""
        rules = list(enabled_rules) if enabled_rules is not None else [
            rule for rule in self.list_rules() if rule.enabled
        ]
        if not rules:
            return None
        for rule in rules:
            if self._pattern_matches(rule.sender_pattern, message.sender) and self._pattern_matches(
                rule.subject_pattern, message.subject
            ):
                return rule
        return None

    # ------------------------------ 连接 ---------------------------------
    def _temporary_config(self, override: dict[str, Any]) -> dict[str, Any]:
        """构造仅本次请求内存使用的临时 IMAP 配置。

        ``override["password"]`` 为空时沿用已保存密文的解密值，所以「测试连接」
        不需要用户重新输入授权码；其余字段一律取表单当前值（含选中的 folder）。
        本方法**只读** mail_config，不写库、不记日志、不 reload_scheduler、
        不 register_secret。
        """
        row = self.repo.query_one("SELECT * FROM mail_config WHERE id = 1")
        saved_password = ""
        if row is not None:
            cipher = str(row.get("secret_cipher") or "")
            if cipher:
                try:
                    saved_password = self.store.decrypt(cipher)
                except RuntimeError:
                    LOGGER.debug("邮箱授权码解密失败（可忽略）")
        password = str(override.get("password") or "") or saved_password
        host = str(override.get("host") or "").strip()
        username = str(override.get("username") or "").strip()
        try:
            port = int(override.get("port") or 993)
        except (TypeError, ValueError):
            port = 993
        folder = str(override.get("folder") or "INBOX").strip() or "INBOX"
        return {
            "enabled": True,
            "host": host,
            "port": port,
            "username": username,
            "password": password,
            "folder": folder,
            "use_ssl": bool(override.get("use_ssl", True)),
            "mark_as_read": False,
            "interval_minutes": 30,
            "complete": bool(host and username and password),
        }

    def _probe(self, cfg: dict[str, Any]) -> TestOutcome:
        """IMAP 连通性探测主体：已保存配置与临时配置试连复用同一套 4001/4002/4003。"""
        if not cfg["complete"]:
            return TestOutcome(
                int(ErrorCode.MAIL_CONFIG_MISSING),
                TestConnectionResult(success=False, message="邮箱配置缺失：请填写 host / 账号 / IMAP 授权码"),
            )
        client: Any = None
        try:
            client = self._client_factory(cfg)
            client.login(cfg["username"], cfg["password"])
        except (socket.timeout, TimeoutError, asyncio.TimeoutError) as exc:
            _close_client(client)
            return TestOutcome(
                int(ErrorCode.MAIL_TIMEOUT),
                TestConnectionResult(success=False, message=f"邮箱连接超时：{_safe_error(exc, cfg['password'])}"),
            )
        except Exception as exc:
            _close_client(client)
            return TestOutcome(
                int(ErrorCode.MAIL_CONNECTION_FAILED),
                TestConnectionResult(
                    success=False,
                    message=f"邮箱连接失败：{_safe_error(exc, cfg['password'])}",
                ),
            )
        # 登录成功后再单独校验文件夹：账号通但文件夹名写错时，报错要指向文件夹而不是账号。
        try:
            status, _ = client.select(_encode_mailbox(cfg["folder"]), readonly=True)
            if status != "OK":
                raise RuntimeError(f"SELECT 返回 {status}")
        except Exception as exc:
            _close_client(client)
            return TestOutcome(
                int(ErrorCode.MAIL_CONNECTION_FAILED),
                TestConnectionResult(
                    success=False,
                    message=(
                        f"已连通邮箱，但文件夹「{cfg['folder']}」不可用："
                        f"{_safe_error(exc, cfg['password'])}"
                    ),
                ),
            )
        _close_client(client)
        return TestOutcome(
            0,
            TestConnectionResult(
                success=True,
                message=f"连接成功：{cfg['host']}:{cfg['port']} / {cfg['folder']}（只读，不改变已读态）",
            ),
        )

    def test_connection(self, override: dict[str, Any] | None = None) -> TestOutcome:
        """测试 IMAP 连通性：返回 ``4001/4002/4003`` 之一或成功。

        ``override is None`` 时走已保存配置（老前端 / 老测试行为不变）；传入
        临时配置时用表单当前值试连，不落库、不触发调度。
        """
        if override is None:
            cfg = self._effective(self._ensure_row())
        else:
            cfg = self._temporary_config(override)
        return self._probe(cfg)

    def clear_config(self) -> MailConfigOut:
        """清空连接凭据，保留 ``mail_rules`` / ``mail_logs`` 与全部账单表。

        只重置 ``enabled / host / username / secret_cipher / folder``，
        端口 / SSL / 周期等展示性字段保持原值；随后重载调度（未启用不注册作业）。
        """
        self._ensure_row()
        with self.repo.transaction() as connection:
            connection.execute(
                "UPDATE mail_config SET enabled = 0, host = '', username = '', "
                "secret_cipher = '', folder = 'INBOX', updated_at = ? WHERE id = 1",
                (config.now_iso(),),
            )
        reload_scheduler()
        return self.get_config()

    def list_folders(self) -> tuple[int, list[dict[str, Any]], str]:
        """列出可选文件夹（名称已从修改版 UTF-7 还原为可读中文）。"""
        cfg = self._effective(self._ensure_row())
        if not cfg["complete"]:
            return (
                int(ErrorCode.MAIL_CONFIG_MISSING),
                [],
                "邮箱配置缺失：请填写 host / 账号 / IMAP 授权码",
            )
        client: Any = None
        try:
            client = self._client_factory(cfg)
            client.login(cfg["username"], cfg["password"])
            status, rows = client.list()
            if status != "OK":
                return (int(ErrorCode.MAIL_CONNECTION_FAILED), [], f"IMAP LIST 失败：{status}")
        except (socket.timeout, TimeoutError, asyncio.TimeoutError) as exc:
            return (int(ErrorCode.MAIL_TIMEOUT), [], f"邮箱连接超时：{_safe_error(exc, cfg['password'])}")
        except Exception as exc:
            return (
                int(ErrorCode.MAIL_CONNECTION_FAILED),
                [],
                f"邮箱连接失败：{_safe_error(exc, cfg['password'])}",
            )
        finally:
            if client is not None:
                try:
                    client.logout()
                except Exception:
                    LOGGER.debug("IMAP logout 失败（可忽略）")

        folders: list[dict[str, Any]] = []
        for row in rows or []:
            if not isinstance(row, (bytes, bytearray)):
                continue
            parsed = _parse_list_line(bytes(row).decode("utf-8", errors="replace"))
            if parsed is None:
                continue
            name, flags = parsed
            if "\\Noselect" in flags:
                continue
            folders.append({
                "name": name,
                "selectable": True,
                "current": name == cfg["folder"],
            })
        folders.sort(key=lambda item: (item["name"] != "INBOX", item["name"]))
        return (0, folders, "ok")

    def _fetch_all(self, cfg: dict[str, Any]) -> list[MailMessage]:
        """只读拉取全部邮件；``BODY.PEEK[]`` 不设置 ``\\Seen``、不删信。"""
        client = self._client_factory(cfg)
        messages: list[MailMessage] = []
        try:
            client.login(cfg["username"], cfg["password"])
            client.select(_encode_mailbox(cfg["folder"]), readonly=True)
            status, data = client.search(None, "ALL")
            if status != "OK":
                raise RuntimeError(f"IMAP SEARCH 失败：{status}")
            uid_bytes = (data[0] or b"") if data else b""
            for uid in uid_bytes.split():
                status, parts = client.fetch(uid, "(BODY.PEEK[])")
                raw: bytes | None = None
                for part in parts or []:
                    if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
                        raw = bytes(part[1])
                        break
                if raw is None:
                    continue
                messages.append(_parse_mail_message(uid.decode("ascii", errors="ignore"), raw))
            return messages
        finally:
            try:
                client.logout()
            except Exception:
                LOGGER.debug("IMAP logout 失败（可忽略）")

    # ------------------------------ 拉取 ---------------------------------
    @staticmethod
    def _uids_key(folder: str) -> str:
        """UID 只在单个文件夹内唯一（受 UIDVALIDITY 隔离），必须按文件夹分键；
        否则换了扫描目录后，新目录里同名 UID 会被误判成「已处理」而整批跳过。"""
        name = str(folder or "").strip() or "INBOX"
        return f"{PROCESSED_UIDS_KEY}::{name}"

    def _load_processed_uids(self, folder: str) -> list[str]:
        """从 ``settings`` 表读取某个文件夹的已处理 UID 集合（不改表结构）。"""
        value = config.get_setting(self._uids_key(folder), None)
        if value is None and str(folder or "").strip() in ("", "INBOX"):
            # 兼容早期版本写入的全局键（当时只有 INBOX 一个扫描目录）
            value = config.get_setting(PROCESSED_UIDS_KEY, [])
        if isinstance(value, list):
            return [str(item) for item in value]
        if isinstance(value, str) and value.strip().startswith("["):
            try:
                parsed = json.loads(value)
                if isinstance(parsed, list):
                    return [str(item) for item in parsed]
            except json.JSONDecodeError:
                return []
        return []

    def _save_processed_uids(self, folder: str, uids: Sequence[str]) -> None:
        """把某个文件夹的 UID 集合写回 ``settings`` 表（限量保留最近的记录）。"""
        payload = list(uids)[-PROCESSED_UIDS_LIMIT:]
        with self.repo.transaction() as connection:
            config.save_settings({self._uids_key(folder): payload}, connection)

    @staticmethod
    def _new_log(repo: Repository) -> int:
        """插入一条 running 拉取日志并返回 id。"""
        with repo.transaction() as connection:
            cursor = connection.execute(
                "INSERT INTO mail_logs (started_at, status, message, detail) VALUES (?, 'running', '', '[]')",
                (config.now_iso(),),
            )
            return int(cursor.lastrowid)

    def _finish_log(
        self,
        log_id: int,
        status: str,
        mails_scanned: int,
        files_found: int,
        files_imported: int,
        message: str,
        detail: list[dict[str, Any]],
    ) -> None:
        """结束拉取日志（append-only，不覆盖其它日志）。"""
        with self.repo.transaction() as connection:
            connection.execute(
                "UPDATE mail_logs SET finished_at = ?, status = ?, mails_scanned = ?, "
                "files_found = ?, files_imported = ?, message = ?, detail = ? WHERE id = ?",
                (
                    config.now_iso(), status, int(mails_scanned), int(files_found),
                    int(files_imported), str(message)[:500],
                    json.dumps(detail, ensure_ascii=False), log_id,
                ),
            )

    def pull(self, trigger: str = "manual") -> PullOutcome:
        """立即 / 定时拉取，返回业务码与汇总结果。

        所有失败都写日志，且不影响主服务；同一 UID 只处理一次。
        """
        row = self._ensure_row()
        cfg = self._effective(row)
        log_id = self._new_log(self.repo)
        if not cfg["complete"]:
            message = "邮箱配置缺失：请填写 host / 账号 / IMAP 授权码"
            self._finish_log(log_id, "failed", 0, 0, 0, message, [{"error": message}])
            return PullOutcome(
                int(ErrorCode.MAIL_CONFIG_MISSING),
                MailPullResult(mail_log_id=log_id, message=message),
            )

        try:
            messages = self._fetch_all(cfg)
        except (socket.timeout, TimeoutError, asyncio.TimeoutError) as exc:
            message = f"邮箱拉取超时：{_safe_error(exc, cfg['password'])}"
            self._finish_log(log_id, "failed", 0, 0, 0, message, [{"error": message}])
            return PullOutcome(
                int(ErrorCode.MAIL_TIMEOUT),
                MailPullResult(mail_log_id=log_id, message=message),
            )
        except Exception as exc:
            message = f"邮箱连接失败：{_safe_error(exc, cfg['password'])}"
            self._finish_log(log_id, "failed", 0, 0, 0, message, [{"error": message}])
            return PullOutcome(
                int(ErrorCode.MAIL_CONNECTION_FAILED),
                MailPullResult(mail_log_id=log_id, message=message),
            )

        processed = self._load_processed_uids(cfg["folder"])
        processed_set = set(processed)
        all_rules = self.list_rules()
        enabled_rules = [rule for rule in all_rules if rule.enabled]
        has_rules = bool(all_rules)
        work_dir = config.uploads_dir() / f"mail_{uuid.uuid4().hex[:12]}"
        config.ensure_dir(work_dir)
        book = SecretBook(self.repo, self.store)
        zip_passwords = _passwords("zip", "", book)
        # PDF 口令是**候选列表**：密码本里配了多条 pdf:* 时逐条尝试，
        # 只取第一条会让后面全部失效（中行流水口令 123456 就是这么被漏掉的）。
        pdf_passwords = _passwords("pdf", "", book)
        auto_crack = bool(config.get_setting("zip_auto_crack", True))
        groups: dict[str, list[Path]] = {}
        pending_uids: dict[str, list[Path]] = {}
        detail: list[dict[str, Any]] = []
        files_found = 0
        matched_uids: list[str] = []
        import_ids: list[int] = []
        files_imported = 0
        partial = False

        for message in messages:
            uid = str(message.uid)
            if uid in processed_set:
                detail.append({"uid": uid, "status": "skipped", "reason": "已处理（幂等）"})
                continue
            rule = self._match_rule(message, enabled_rules)
            if rule is None and has_rules:
                detail.append({"uid": uid, "status": "skipped", "reason": "未命中邮件规则"})
                matched_uids.append(uid)
                continue
            hint = str(rule.source_hint or "") if rule is not None else ""
            hint = hint if hint in SOURCE_VALUES else ""
            if not hint:
                # 邮件规则没给来源时，用发件人 / 主题 / 附件名兜底：
                # 加密 PDF 抽不到正文，这一步决定报错是 2004 还是 2002。
                hint = infer_source_hint(
                    message.sender, message.subject, [name for name, _ in message.attachments]
                )
            attachment_paths: list[Path] = []
            zip_blocked = False
            for name, blob in message.attachments:
                suffix = Path(name).suffix.lower()
                if suffix not in ALLOWED_ATTACHMENT_EXTENSIONS:
                    continue
                files_found += 1
                target = work_dir / f"{uuid.uuid4().hex[:10]}_{name}"
                try:
                    target.write_bytes(blob)
                except OSError as exc:
                    partial = True
                    detail.append({"uid": uid, "file": name, "status": "failed", "reason": str(exc)})
                    continue
                if suffix == ".zip":
                    report: dict[str, Any] = {}
                    try:
                        extracted = extract_archive(
                            target, zip_passwords, work_dir / f"x_{uuid.uuid4().hex[:10]}",
                            auto_crack=auto_crack, report=report,
                        )
                        attachment_paths.extend(extracted)
                    except ParseError as exc:
                        partial = True
                        zip_blocked = True
                        detail.append({"uid": uid, "file": name, "status": "failed", "reason": exc.reason})
                        continue
                    if report:
                        detail.append({
                            "uid": uid,
                            "file": name,
                            "status": "password_recovered",
                            "digits": report.get("cracked_digits"),
                            "seconds": report.get("cracked_seconds"),
                        })
                else:
                    attachment_paths.append(target)
            # 有附件要入库的邮件先不入"已处理"：等导入结果出来再定，
            # 全部失败时留到下一轮自动重试（否则加密附件补到口令也永远不会再试）。
            # zip_blocked 的邮件仍按既有语义记为已处理，但它已解出的附件照常入库。
            if attachment_paths:
                groups.setdefault(hint, []).extend(attachment_paths)
            deferred = bool(attachment_paths) and not zip_blocked
            if deferred:
                pending_uids[uid] = list(attachment_paths)
            if zip_blocked:
                # 仍然记为已处理：否则每轮拉取都会重扫、重跑一遍口令恢复。
                # 需要补导时，在导入中心点"全量重扫"会清空幂等标记再跑一次。
                detail.append({
                    "uid": uid,
                    "status": "password_required",
                    "reason": "加密附件未解开，补到口令后可用全量重扫重试",
                })
            if not deferred:
                matched_uids.append(uid)
            detail.append({
                "uid": uid,
                "status": "matched",
                "sender": message.sender,
                "subject": message.subject,
                "files": len(attachment_paths),
                "source_hint": hint,
            })

        triggered_by = "schedule" if trigger == "schedule" else "manual"
        pdf_auto_crack = bool(config.get_setting("pdf_auto_crack", True))
        pdf_crack_max_seconds = int(config.get_setting("pdf_crack_max_seconds", 300))
        imported_ok: dict[Path, bool] = {}
        for hint, paths in groups.items():
            if not paths:
                continue
            for path, item in self._import_with_passwords(
                paths, hint, triggered_by, pdf_passwords,
                book=book, auto_crack=pdf_auto_crack,
                max_seconds=pdf_crack_max_seconds, detail=detail,
            ):
                imported_ok[path] = item.status in ("success", "skipped")
                if item.import_id is not None and int(item.import_id) not in import_ids:
                    import_ids.append(int(item.import_id))
                if item.status == "success":
                    files_imported += 1
                else:
                    partial = True
                    detail.append({
                        "uid": "batch",
                        "file": item.file_name,
                        "status": item.status,
                        "reason": item.message,
                    })

        for uid, paths in pending_uids.items():
            if any(imported_ok.get(path, False) for path in paths):
                matched_uids.append(uid)
                continue
            # 一封邮件的附件**全部**导入失败：不写幂等标记，下一轮自动重试。
            partial = True
            detail.append({
                "uid": uid,
                "status": "retry_pending",
                "reason": "附件全部导入失败，未记为已处理，下一轮拉取会自动重试",
            })

        if matched_uids:
            self._save_processed_uids(cfg["folder"], processed + matched_uids)
        with self.repo.transaction() as connection:
            connection.execute(
                "UPDATE mail_config SET last_pull_at = ?, updated_at = ? WHERE id = 1",
                (config.now_iso(), config.now_iso()),
            )
        status = "partial" if partial else "success"
        message_text = (
            f"扫描 {len(messages)} 封，新处理 {len(matched_uids)} 封，"
            f"发现附件 {files_found} 个，成功入库 {files_imported} 个文件"
        )
        detail.append({
            "trigger": trigger,
            "processed_uids": matched_uids,
            "import_ids": import_ids,
            "zip_passwords_used": len(zip_passwords),
            "pdf_passwords_used": len(pdf_passwords),
        })
        self._finish_log(
            log_id, status, len(messages), files_found, files_imported, message_text, detail
        )
        return PullOutcome(
            0,
            MailPullResult(
                mail_log_id=log_id,
                files_found=files_found,
                files_imported=files_imported,
                message=message_text,
            ),
        )

    def _import_with_passwords(
        self,
        paths: Sequence[Path],
        hint: str,
        triggered_by: str,
        pdf_passwords: Sequence[str],
        *,
        book: SecretBook | None = None,
        auto_crack: bool = False,
        max_seconds: int = 180,
        detail: list[dict[str, Any]] | None = None,
    ) -> list[tuple[Path, ImportFileResult]]:
        """按 PDF 口令候选逐个重试导入，返回 ``[(附件路径, 导入结果)]``。

        口令密码本允许多条 ``pdf:*`` 候选，但 :class:`ImportContext` 只承载一条；
        这里做的是"第一条失败（2004）就换下一条重试"——只有报 2004 的文件才会重跑，
        已成功的文件不会被重复导入（哈希幂等也兜了一层）。
        中行流水密码是每份独立的 6 位数字，全部候选失败后可选自动恢复并重试。
        """
        candidates: list[str] = [str(item) for item in pdf_passwords if str(item)] or [""]
        pending: list[Path] = list(paths)
        resolved: list[tuple[Path, ImportFileResult]] = []
        unresolved: dict[Path, ImportFileResult] = {}
        for index, password in enumerate(candidates):
            if not pending:
                break
            context = ImportContext(
                channel=ImportChannel.MAIL.value,
                source_hint=hint,
                triggered_by=triggered_by,
                zip_password="",
                pdf_password=password,
            )
            batch = ImportService(self.repo).run(pending, context)
            has_next = index + 1 < len(candidates)
            retry: list[Path] = []
            for path, item in zip(pending, batch.files):
                needs_password = (
                    item.status == "failed"
                    and int(item.code) == int(ErrorCode.ENCRYPTED_PASSWORD_REQUIRED)
                )
                if needs_password:
                    if has_next:
                        retry.append(path)
                    else:
                        unresolved[path] = item
                    continue
                resolved.append((path, item))
            pending = retry

        if auto_crack and hint == Source.BOC.value and unresolved:
            for path, failed_item in list(unresolved.items()):
                if path.suffix.lower() != ".pdf":
                    continue
                if detail is not None:
                    detail.append({
                        "uid": "batch", "file": path.name, "status": "pdf_crack_started",
                        "reason": "口令候选全部失败，开始 6 位数字恢复",
                    })
                password = _crack_pdf_password(path, max_seconds)
                if not password:
                    if detail is not None:
                        detail.append({
                            "uid": "batch", "file": path.name, "status": "pdf_crack_failed",
                            "reason": "6 位数字恢复未找到口令（可能超时或非 6 位数字）",
                        })
                    continue
                if book is not None:
                    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:8]
                    try:
                        book.put(SecretIn(
                            key=f"pdf:中行流水-auto-{digest}", value=password,
                        ))
                    except (BizError, OSError):
                        LOGGER.debug("保存自动恢复的 PDF 口令失败，不影响本次导入")
                context = ImportContext(
                    channel=ImportChannel.MAIL.value,
                    source_hint=hint,
                    triggered_by=triggered_by,
                    zip_password="",
                    pdf_password=password,
                )
                item = ImportService(self.repo).run([path], context).files[0]
                if item.status in ("success", "skipped"):
                    unresolved.pop(path, None)
                    resolved.append((path, item))
                    if detail is not None:
                        detail.append({
                            "uid": "batch", "file": path.name, "status": "pdf_crack_success",
                            "import_id": item.import_id, "inserted_rows": item.inserted_rows,
                        })
                else:
                    unresolved[path] = item
        resolved.extend(unresolved.items())
        return resolved

    def list_logs(self, page: int = 1, size: int = 50) -> tuple[list[MailLogOut], int]:
        """分页查询拉取日志。"""
        total = int(self.repo.scalar("SELECT COUNT(*) FROM mail_logs"))
        rows = self.repo.query(
            "SELECT * FROM mail_logs ORDER BY id DESC LIMIT ? OFFSET ?",
            (int(size), (int(page) - 1) * int(size)),
        )
        items: list[MailLogOut] = []
        for row in rows:
            try:
                detail = json.loads(str(row["detail"] or "[]"))
            except json.JSONDecodeError:
                detail = []
            items.append(
                MailLogOut(
                    id=int(row["id"]),
                    started_at=str(row["started_at"]),
                    finished_at=row["finished_at"],
                    status=str(row["status"]),
                    mails_scanned=int(row["mails_scanned"]),
                    files_found=int(row["files_found"]),
                    files_imported=int(row["files_imported"]),
                    message=str(row["message"] or ""),
                    detail=detail if isinstance(detail, list) else [],
                )
            )
        return items, total


# ---------------------------------------------------------------------------
# 4. 进程内定时调度（APScheduler BackgroundScheduler，禁止 Celery/Redis）
# ---------------------------------------------------------------------------
try:  # pragma: no cover - 可选依赖，缺失时调度优雅关闭
    from apscheduler.schedulers.background import BackgroundScheduler

    _SCHEDULER_CLASS: Any = BackgroundScheduler
except ImportError:  # pragma: no cover
    _SCHEDULER_CLASS = None

_SCHEDULER_LOCK: threading.Lock = threading.Lock()
_SCHEDULER: Any | None = None


def _read_mail_config_row() -> dict[str, Any] | None:
    """独立连接读取邮箱配置单行（调度线程不能复用请求连接）。"""
    repo = Repository()
    try:
        return repo.query_one(
            "SELECT enabled, host, username, secret_cipher, interval_minutes "
            "FROM mail_config WHERE id = 1"
        )
    except Exception as exc:  # 表尚未建立时视为未配置
        LOGGER.debug("读取邮箱配置失败（调度跳过）：%s", exc)
        return None
    finally:
        repo.close()


def _scheduled_pull() -> None:
    """定时拉取入口：异常只记日志，绝不影响主服务。"""
    repo = Repository()
    try:
        outcome = MailService(repo).pull(trigger="schedule")
        if outcome.code != 0:
            LOGGER.warning("定时邮件拉取未完成：code=%s %s", outcome.code, outcome.result.message)
        else:
            LOGGER.info("定时邮件拉取完成：%s", outcome.result.message)
    except Exception as exc:  # pragma: no cover - 后台任务兜底
        LOGGER.warning("定时邮件拉取异常：%s", exc)
    finally:
        repo.close()


def reload_scheduler(bootstrap: bool = False) -> dict[str, Any]:
    """按当前配置注册 / 重排定时作业；``enabled=false`` 时不注册。

    Args:
        bootstrap: 进程启动时为 True，此时把首次执行安排在几分钟后，
            这样"开机自启"不只是守着定时器，而是开机就先查一遍新账单。
    """
    global _SCHEDULER
    row = _read_mail_config_row()
    interval = int((row or {}).get("interval_minutes") or 30)
    try:
        interval = max(
            1, min(MAX_PULL_INTERVAL_MINUTES, int(config.get_setting("mail_pull_interval_minutes", interval)))
        )
    except (TypeError, ValueError):
        interval = max(1, min(MAX_PULL_INTERVAL_MINUTES, interval))
    enabled = bool(
        row
        and row["enabled"]
        and row["host"]
        and row["username"]
        and row["secret_cipher"]
        and config.scheduler_enabled()
        and _SCHEDULER_CLASS is not None
    )
    with _SCHEDULER_LOCK:
        if not enabled:
            if _SCHEDULER is not None:
                try:
                    _SCHEDULER.remove_job(MAIL_JOB_ID)
                except Exception:
                    pass
                try:
                    _SCHEDULER.shutdown(wait=False)
                except Exception:
                    pass
                _SCHEDULER = None
            return {
                "interval_minutes": interval,
                "enabled": False,
                "registered": False,
                "reason": "邮箱未启用 / 配置不完整 / 调度被禁用 / APScheduler 缺失",
            }
        if _SCHEDULER is None:
            _SCHEDULER = _SCHEDULER_CLASS(daemon=True)
            _SCHEDULER.start()
        try:
            existing = _SCHEDULER.get_job(MAIL_JOB_ID)
            now = datetime.now()
            first_run = (
                now + timedelta(minutes=BOOTSTRAP_PULL_DELAY_MINUTES) if bootstrap else None
            )
            # reschedule 会把 next_run_time 重算成"现在 + 新周期"。如果之前已排定
            # 一次更早的执行（开机首拉还没跑、用户刚保存配置），这个更早的时间要留住，
            # 否则改个周期就把"马上要跑的首次检查"推到 2 天后。
            pending = getattr(existing, "next_run_time", None) if existing is not None else None
            # APScheduler 的 next_run_time 带时区，datetime.now() 不带，直接比会抛
            # "can't compare offset-naive and offset-aware datetimes"，拿同一时区的 now 对齐。
            ref_now = datetime.now(pending.tzinfo) if pending is not None and pending.tzinfo else now
            if existing is None:
                job_kwargs: dict[str, Any] = {}
                if first_run is not None:
                    job_kwargs["next_run_time"] = first_run
                _SCHEDULER.add_job(
                    _scheduled_pull,
                    trigger="interval",
                    minutes=interval,
                    id=MAIL_JOB_ID,
                    max_instances=1,
                    coalesce=True,
                    replace_existing=True,
                    **job_kwargs,
                )
            else:
                _SCHEDULER.reschedule_job(MAIL_JOB_ID, trigger="interval", minutes=interval)
                target = first_run
                if (
                    target is None
                    and pending is not None
                    and ref_now < pending <= ref_now + timedelta(minutes=interval)
                ):
                    target = pending
                if target is not None:
                    _SCHEDULER.modify_job(MAIL_JOB_ID, next_run_time=target)
        except Exception as exc:  # 注册失败不影响主服务
            LOGGER.warning("注册定时邮件拉取失败：%s", exc)
            return {
                "interval_minutes": interval,
                "enabled": True,
                "registered": False,
                "reason": _safe_error(exc),
            }
        LOGGER.info("定时邮件拉取已注册：每 %s 分钟（enabled=true）", interval)
        return {
            "interval_minutes": interval,
            "enabled": True,
            "registered": True,
            "reason": "",
            "next_run_at": _job_next_run_at(),
        }


def start_scheduler() -> bool:
    """生命周期启动时调用；调度禁用或邮箱未启用时返回 False。"""
    if not config.scheduler_enabled():
        return False
    return bool(reload_scheduler(bootstrap=True).get("registered"))


def stop_scheduler() -> None:
    """生命周期关闭时调用。"""
    global _SCHEDULER
    with _SCHEDULER_LOCK:
        if _SCHEDULER is not None:
            try:
                _SCHEDULER.shutdown(wait=False)
            except Exception as exc:
                LOGGER.warning("关闭定时调度失败：%s", exc)
            _SCHEDULER = None


def _job_next_run_at() -> str:
    """当前作业的下次执行时间（ISO 串，便于接口核对）。"""
    job = _SCHEDULER.get_job(MAIL_JOB_ID) if _SCHEDULER is not None else None
    stamp = getattr(job, "next_run_time", None) if job is not None else None
    return stamp.isoformat() if stamp is not None else ""


def scheduler_status() -> dict[str, Any]:
    """返回调度当前状态（供配置中心展示）。"""
    with _SCHEDULER_LOCK:
        registered = bool(_SCHEDULER is not None and _SCHEDULER.get_job(MAIL_JOB_ID) is not None)
        next_run_at = _job_next_run_at()
    row = _read_mail_config_row()
    return {
        "enabled": bool(row and row["enabled"]),
        "registered": registered,
        "interval_minutes": int((row or {}).get("interval_minutes") or 30),
        "scheduler_allowed": config.scheduler_enabled(),
        "apscheduler_available": _SCHEDULER_CLASS is not None,
        "next_run_at": next_run_at,
    }


def mail_configured() -> bool:
    """健康检查用：host / 账号 / 授权码密文是否齐备（不含明文）。"""
    row = _read_mail_config_row()
    return bool(row and row["host"] and row["username"] and row["secret_cipher"])


# ---------------------------------------------------------------------------
# 5. OCR Provider（可插拔、懒加载）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class OcrLine:
    """OCR 输出的一行文本及其置信度 / 包围盒。"""

    text: str = ""
    confidence: float = 0.0
    box: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)


class OcrProvider(ABC):
    """OCR 引擎接口：``available / load / unload / recognize``。"""

    name: str = "base"

    def __init__(self) -> None:
        self._engine: Any = None
        self.loaded: bool = False

    @abstractmethod
    def available(self) -> bool:
        """探测依赖是否可导入（不加载模型）。"""

    @abstractmethod
    def load(self) -> None:
        """懒加载模型 / 运行期对象。"""

    @abstractmethod
    def unload(self) -> None:
        """释放模型，降低空闲内存占用。"""

    @abstractmethod
    def recognize(self, image_bytes: bytes) -> list[OcrLine]:
        """识别一张图片，返回文本行。"""


def _box_tuple(box: Any) -> tuple[float, float, float, float]:
    """把四顶点坐标压成 ``(x0, y0, x1, y1)``。"""
    try:
        points = [(float(point[0]), float(point[1])) for point in box]
        xs = [point[0] for point in points]
        ys = [point[1] for point in points]
        return (min(xs), min(ys), max(xs), max(ys))
    except (TypeError, ValueError, IndexError):
        return (0.0, 0.0, 0.0, 0.0)


class RapidOcrProvider(OcrProvider):
    """默认 Provider：``rapidocr_onnxruntime``（ONNX CPU，含中文模型）。"""

    name: str = "rapidocr"

    def available(self) -> bool:
        """探测 rapidocr_onnxruntime 是否安装。"""
        return importlib.util.find_spec("rapidocr_onnxruntime") is not None

    def load(self) -> None:
        """首次调用时实例化 RapidOCR。"""
        if self.loaded:
            return
        from rapidocr_onnxruntime import RapidOCR

        self._engine = RapidOCR()
        self.loaded = True
        LOGGER.info("RapidOCR 模型已懒加载（仅调用时驻留）")

    def unload(self) -> None:
        """释放 ONNX 会话。"""
        self._engine = None
        self.loaded = False

    def recognize(self, image_bytes: bytes) -> list[OcrLine]:
        """返回 ``[box, text, score]`` 形式的文本行。"""
        if not self.loaded:
            self.load()
        result, _elapsed = self._engine(image_bytes)
        lines: list[OcrLine] = []
        for item in result or []:
            try:
                lines.append(
                    OcrLine(
                        text=str(item[1] or "").strip(),
                        confidence=float(item[2] or 0.0),
                        box=_box_tuple(item[0]),
                    )
                )
            except (IndexError, TypeError, ValueError):
                continue
        return [line for line in lines if line.text]


class TesseractProvider(OcrProvider):
    """备选 Provider：``pytesseract``（需系统级 tesseract + chi_sim）。"""

    name: str = "tesseract"

    def available(self) -> bool:
        """探测 pytesseract 与 Pillow 是否安装。"""
        return (
            importlib.util.find_spec("pytesseract") is not None
            and importlib.util.find_spec("PIL") is not None
        )

    def load(self) -> None:
        """导入 pytesseract（真正二进制由系统提供）。"""
        if self.loaded:
            return
        import pytesseract

        self._engine = pytesseract
        self.loaded = True
        LOGGER.info("Tesseract Provider 已加载")

    def unload(self) -> None:
        """释放模块引用。"""
        self._engine = None
        self.loaded = False

    def recognize(self, image_bytes: bytes) -> list[OcrLine]:
        """调用 ``image_to_string`` 并按行拆分。"""
        if not self.loaded:
            self.load()
        from PIL import Image

        image = Image.open(io.BytesIO(image_bytes))
        text = str(self._engine.image_to_string(image, lang="chi_sim+eng") or "")
        return [
            OcrLine(text=line.strip(), confidence=0.5)
            for line in text.splitlines()
            if line.strip()
        ]


_PROVIDER_CACHE: dict[str, OcrProvider] = {}
_PROVIDER_LOCK: threading.Lock = threading.Lock()
_OCR_SEMAPHORE: asyncio.Semaphore | None = None
_LAST_USED: dict[str, float] = {}
_IDLE_WATCHER: threading.Thread | None = None


def _provider(name: str) -> OcrProvider:
    """按名称取（并缓存）Provider 实例，保证模型跨请求只加载一次。"""
    key = "tesseract" if name == "tesseract" else "rapidocr"
    with _PROVIDER_LOCK:
        cached = _PROVIDER_CACHE.get(key)
        if cached is None:
            cached = TesseractProvider() if key == "tesseract" else RapidOcrProvider()
            _PROVIDER_CACHE[key] = cached
        return cached


def _semaphore() -> asyncio.Semaphore:
    """进程级并发限 1 的信号量。"""
    global _OCR_SEMAPHORE
    if _OCR_SEMAPHORE is None:
        _OCR_SEMAPHORE = asyncio.Semaphore(1)
    return _OCR_SEMAPHORE


def available_providers() -> list[OcrProvider]:
    """返回当前可用的 Provider 实例列表。"""
    instances = [_provider("rapidocr"), _provider("tesseract")]
    return [instance for instance in instances if instance.available()]


def ocr_available() -> bool:
    """健康检查用：OCR 开关 + 至少一个引擎可用。"""
    if not config.ocr_enabled():
        return False
    return bool(available_providers())


def prepare_engine() -> bool:
    """生命周期启动时的轻量探测（**不加载模型**，满足 A4）。"""
    return ocr_available()


def _idle_watch_loop(unload_after: int) -> None:
    """空闲超过阈值时卸载全部模型；守护线程，不阻塞进程退出。"""
    global _IDLE_WATCHER
    step = max(1, min(unload_after, 30))
    while True:
        time.sleep(step)
        with _PROVIDER_LOCK:
            now = time.monotonic()
            busy = any(
                now - _LAST_USED.get(name, 0.0) < unload_after
                for name in _PROVIDER_CACHE
            )
            if not busy:
                for instance in _PROVIDER_CACHE.values():
                    instance.unload()
                _LAST_USED.clear()
                _IDLE_WATCHER = None
                LOGGER.info("OCR 模型空闲超过 %ss，已卸载", unload_after)
                return


def _start_idle_watch(unload_after: int) -> None:
    """模型首次加载后启动空闲卸载守护线程。"""
    global _IDLE_WATCHER
    if unload_after <= 0 or _IDLE_WATCHER is not None:
        return
    with _PROVIDER_LOCK:
        if _IDLE_WATCHER is not None:
            return
        watcher = threading.Thread(
            target=_idle_watch_loop, args=(unload_after,), name="ocr-idle-unload", daemon=True
        )
        _IDLE_WATCHER = watcher
        watcher.start()


def release_engine() -> bool:
    """生命周期关闭 / 空闲卸载：释放全部 OCR 引擎缓存。"""
    global _OCR_SEMAPHORE, _IDLE_WATCHER
    with _PROVIDER_LOCK:
        for instance in _PROVIDER_CACHE.values():
            instance.unload()
        _LAST_USED.clear()
        _PROVIDER_CACHE.clear()
    _OCR_SEMAPHORE = None
    _IDLE_WATCHER = None
    return True


_DATE_RE: re.Pattern[str] = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?"
    r"(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_AMOUNT_RE: re.Pattern[str] = re.compile(r"(?:¥|￥)?\s*(\d[\d,]*\.?\d{0,2})")
_CHINESE_RE: re.Pattern[str] = re.compile(r"[\u4e00-\u9fff]{2,}")


def _format_occurred(match: re.Match[str]) -> str:
    """把正则命中的日期拼成 ``YYYY-MM-DD HH:MM:SS``。"""
    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    hour = int(match.group(4) or 0)
    minute = int(match.group(5) or 0)
    second = int(match.group(6) or 0)
    return f"{year:04d}-{month:02d}-{day:02d} {hour:02d}:{minute:02d}:{second:02d}"


def _candidate_from_text(
    text: str, occurred: str, amount_text: str, confidence: float
) -> dict[str, Any]:
    """把一行 OCR 文本结构化为候选行字典。"""
    words = _CHINESE_RE.findall(text)
    merchant = words[0] if words else "截图识别"
    title = words[1] if len(words) > 1 else (words[0] if words else "截图消费")
    direction, category, _is_refund = classify_direction("", "", title, merchant)
    try:
        amount_cent = to_cents(amount_text)
    except ValueError:
        amount_cent = 0
    return {
        "occurred_at": occurred,
        "amount_cent": amount_cent,
        "direction": direction if direction in DIRECTION_VALUES else "expense",
        "merchant": merchant[:60],
        "title": title[:80],
        "category": category if category in CATEGORY_VALUES else DEFAULT_CATEGORY,
        "note": "",
        "confidence": float(confidence),
        "raw_text": text[:300],
    }


def parse_ocr_lines(lines: Sequence[OcrLine]) -> list[dict[str, Any]]:
    """把 OCR 文本行转为结构化候选；无完整行时做一次兜底合并。"""
    texts = [line for line in lines if line.text.strip()]
    rows: list[dict[str, Any]] = []
    for line in texts:
        date_match = _DATE_RE.search(line.text)
        amounts = list(_AMOUNT_RE.finditer(line.text))
        if date_match and amounts:
            # 优先取带小数点的金额（日期里的 2025 / 12 / 01 也属于数字串）
            best = max(
                amounts,
                key=lambda item: (
                    1 if "." in item.group(1) else 0,
                    len(item.group(1).replace(",", "")),
                    -item.start(),
                ),
            )
            amount_text = best.group(1)
            rows.append(
                _candidate_from_text(
                    line.text, _format_occurred(date_match), amount_text, line.confidence
                )
            )
    if not rows and texts:
        date_match = next((m for line in texts for m in _DATE_RE.finditer(line.text)), None)
        amount_match = next((m for line in texts for m in _AMOUNT_RE.finditer(line.text)), None)
        if amount_match:
            occurred = _format_occurred(date_match) if date_match else datetime.now(
                config.LOCAL_TZ
            ).strftime("%Y-%m-%d %H:%M:%S")
            blob = " ".join(line.text for line in texts)
            rows.append(
                _candidate_from_text(blob, occurred, amount_match.group(1), 0.3)
            )
    return rows[:50]


# ---------------------------------------------------------------------------
# 6. OCR 服务（任务 / 候选 / 校对 / 入账）
# ---------------------------------------------------------------------------
class OcrService:
    """OCR 任务服务；Repo 由请求依赖注入，Provider 引擎进程级缓存。"""

    def __init__(self, repo: Repository, provider_name: str = "") -> None:
        self.repo: Repository = repo
        chosen = provider_name or str(config.get_setting("ocr_provider", "rapidocr") or "rapidocr")
        self.provider: OcrProvider = _provider(chosen)
        try:
            self.timeout: int = max(1, min(300, int(config.get_setting("ocr_timeout_seconds", OCR_TIMEOUT_SECONDS))))
        except (TypeError, ValueError):
            self.timeout = OCR_TIMEOUT_SECONDS
        try:
            self.unload_after: int = max(0, min(3600, int(config.get_setting("ocr_unload_after_seconds", 300))))
        except (TypeError, ValueError):
            self.unload_after = 300

    # ------------------------------ 任务 ---------------------------------
    def _insert_job(self, file_name: str) -> int:
        """新建 running 任务。"""
        with self.repo.transaction() as connection:
            cursor = connection.execute(
                "INSERT INTO ocr_jobs (file_name, file_path, provider, status, message, created_at) "
                "VALUES (?, '', ?, 'running', '', ?)",
                (str(file_name)[:200], self.provider.name, config.now_iso()),
            )
            return int(cursor.lastrowid)

    def _update_job(
        self, job_id: int, status: str, message: str, candidate_count: int
    ) -> None:
        """更新任务状态（取值限于 DDL CHECK）。"""
        with self.repo.transaction() as connection:
            connection.execute(
                "UPDATE ocr_jobs SET status = ?, message = ?, candidate_count = ?, "
                "finished_at = ? WHERE id = ?",
                (status, str(message)[:500], int(candidate_count), config.now_iso(), job_id),
            )

    def _job_row(self, job_id: int) -> dict[str, Any]:
        """读取任务行，不存在抛 3001。"""
        row = self.repo.query_one("SELECT * FROM ocr_jobs WHERE id = ?", (job_id,))
        if row is None:
            raise BizError.not_found(f"OCR 任务 {job_id} 不存在")
        return row

    @staticmethod
    def _job_out(row: dict[str, Any]) -> OcrJobOut:
        """数据库行 -> 输出模型。"""
        return OcrJobOut(
            id=int(row["id"]),
            file_name=str(row["file_name"] or ""),
            provider=str(row["provider"] or "rapidocr"),
            status=str(row["status"] or "pending"),
            candidate_count=int(row["candidate_count"] or 0),
            message=str(row["message"] or ""),
            created_at=str(row["created_at"]),
            finished_at=row["finished_at"],
        )

    @staticmethod
    def _candidate_out(row: dict[str, Any]) -> OcrCandidateOut:
        """数据库行 -> 输出模型（amount_cent -> 元字符串）。"""
        return OcrCandidateOut(
            id=int(row["id"]),
            job_id=int(row["job_id"]),
            row_no=int(row["row_no"]),
            occurred_at=str(row["occurred_at"] or ""),
            amount=cents_to_yuan(int(row["amount_cent"] or 0)),
            direction=str(row["direction"] or "expense"),
            merchant=str(row["merchant"] or ""),
            title=str(row["title"] or ""),
            category=str(row["category"] or DEFAULT_CATEGORY),
            note=str(row["note"] or ""),
            confidence=float(row["confidence"] or 0.0),
            row_status=str(row["row_status"] or "pending"),
        )

    def _degraded(
        self, job_id: int, code: int, message: str
    ) -> dict[str, Any]:
        """依赖缺失 / 超时 / 识别失败：HTTP 200 + code 5001/5002 + 空候选。"""
        self._update_job(job_id, "failed", message, 0)
        row = self._job_row(job_id)
        return {
            "code": int(code),
            "message": message,
            "data": {
                "job": self._job_out(row).model_dump(mode="json"),
                "candidates": [],
            },
        }

    async def create_job(
        self, file_name: str, image_bytes: bytes, source_hint: str = ""
    ) -> dict[str, Any]:
        """同步识别一张截图，返回 job + 候选（或优雅降级）。"""
        job_id = self._insert_job(file_name)
        if not config.ocr_enabled():
            return self._degraded(
                job_id,
                int(ErrorCode.OCR_UNAVAILABLE),
                "OCR 后台能力已禁用（BILL_ANALYZER_DISABLE_OCR=1），可直接使用手工录入",
            )
        if not self.provider.available():
            return self._degraded(
                job_id,
                int(ErrorCode.OCR_UNAVAILABLE),
                f"本地 OCR 引擎 {self.provider.name} 不可用（可选依赖未安装），请手工录入",
            )
        try:
            async with _semaphore():
                self.provider.load()
                with _PROVIDER_LOCK:
                    _LAST_USED[self.provider.name] = time.monotonic()
                _start_idle_watch(self.unload_after)
                lines = await asyncio.wait_for(
                    asyncio.to_thread(self.provider.recognize, image_bytes),
                    timeout=self.timeout,
                )
                with _PROVIDER_LOCK:
                    _LAST_USED[self.provider.name] = time.monotonic()
        except asyncio.TimeoutError:
            return self._degraded(
                job_id, int(ErrorCode.OCR_FAILED), f"OCR 识别超过 {self.timeout}s，请手工录入"
            )
        except Exception as exc:
            LOGGER.warning("OCR 识别失败：%s", exc)
            return self._degraded(
                job_id, int(ErrorCode.OCR_FAILED), f"OCR 识别失败：{_safe_error(exc)}，请手工录入"
            )
        if not lines:
            return self._degraded(
                job_id, int(ErrorCode.OCR_FAILED), "截图未识别到文本，请手工录入"
            )
        candidates = self._persist_candidates(job_id, lines, source_hint)
        self._update_job(job_id, "success", f"识别到 {len(candidates)} 条候选", len(candidates))
        row = self._job_row(job_id)
        return {
            "code": 0,
            "message": "ok",
            "data": {
                "job": self._job_out(row).model_dump(mode="json"),
                "candidates": [item.model_dump(mode="json") for item in candidates],
            },
        }

    def _persist_candidates(
        self, job_id: int, lines: Sequence[OcrLine], source_hint: str
    ) -> list[OcrCandidateOut]:
        """把结构化候选批量写入 ``ocr_candidates``。"""
        parsed = parse_ocr_lines(lines)
        hint = str(source_hint or "").strip()
        stamp = config.now_iso()
        ids: list[int] = []
        with self.repo.transaction() as connection:
            for index, item in enumerate(parsed, start=1):
                cursor = connection.execute(
                    "INSERT INTO ocr_candidates (job_id, row_no, occurred_at, amount_cent, "
                    "direction, merchant, title, source, payment_method, raw_serial_no, "
                    "category, note, raw_text, confidence, row_status, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'ocr', ?, ?, ?, ?, ?, ?, 'pending', ?)",
                    (
                        job_id, index, item["occurred_at"], int(item["amount_cent"]),
                        item["direction"], item["merchant"], item["title"],
                        hint if hint in SOURCE_VALUES else "", f"OCR-{job_id}-{index}",
                        item["category"], item["note"], item["raw_text"],
                        float(item["confidence"]), stamp,
                    ),
                )
                ids.append(int(cursor.lastrowid))
        if not ids:
            return []
        holders = ",".join("?" for _ in ids)
        rows = self.repo.query(
            f"SELECT * FROM ocr_candidates WHERE id IN ({holders}) ORDER BY row_no ASC", tuple(ids)
        )
        return [self._candidate_out(row) for row in rows]

    def get_job(self, job_id: int) -> dict[str, Any]:
        """查询任务状态 + 全部候选。"""
        row = self._job_row(job_id)
        rows = self.repo.query(
            "SELECT * FROM ocr_candidates WHERE job_id = ? ORDER BY row_no ASC", (job_id,)
        )
        return {
            "job": self._job_out(row).model_dump(mode="json"),
            "candidates": [self._candidate_out(item).model_dump(mode="json") for item in rows],
        }

    def providers(self) -> dict[str, Any]:
        """返回可用 Provider 与当前加载状态。"""
        available = available_providers()
        payload = OcrProviderOut(
            available=bool(available) and config.ocr_enabled(),
            providers=[item.name for item in available],
            timeout_seconds=self.timeout,
        ).model_dump(mode="json")
        payload.update(
            {
                "enabled": config.ocr_enabled(),
                "current_provider": self.provider.name,
                "loaded": self.provider.loaded,
                "unload_after_seconds": self.unload_after,
                "concurrency_limit": 1,
            }
        )
        return payload

    # ------------------------------ 校对 ---------------------------------
    def add_candidate(self, job_id: int, payload: OcrCandidatePatch) -> OcrCandidateOut:
        """手工新增候选（OCR 降级时的纯手工录入入口）。"""
        self._job_row(job_id)
        occurred = str(payload.occurred_at or "").strip() or datetime.now(
            config.LOCAL_TZ
        ).strftime("%Y-%m-%d %H:%M:%S")
        try:
            amount_cent = yuan_to_cents(str(payload.amount or "0.00"))
        except Exception as exc:
            raise BizError.invalid_param(f"金额不合法：{exc}") from exc
        direction = str(payload.direction or "expense")
        if direction not in DIRECTION_VALUES:
            raise BizError.invalid_param(f"非法收支方向：{direction}")
        category = str(payload.category or DEFAULT_CATEGORY)
        if category not in CATEGORY_VALUES:
            raise BizError.invalid_param(f"非法分类：{category}")
        row_no = int(self.repo.scalar(
            "SELECT COALESCE(MAX(row_no), 0) + 1 FROM ocr_candidates WHERE job_id = ?", (job_id,)
        ))
        stamp = config.now_iso()
        with self.repo.transaction() as connection:
            cursor = connection.execute(
                "INSERT INTO ocr_candidates (job_id, row_no, occurred_at, amount_cent, "
                "direction, merchant, title, source, payment_method, raw_serial_no, "
                "category, note, raw_text, confidence, row_status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'ocr', '', ?, ?, ?, ?, 1.0, 'edited', ?)",
                (
                    job_id, row_no, occurred, amount_cent, direction,
                    str(payload.merchant or "手工录入"), str(payload.title or "手工录入"),
                    f"OCR-M-{job_id}-{row_no}", category, str(payload.note or ""),
                    "手工录入", stamp,
                ),
            )
            candidate_id = int(cursor.lastrowid)
        self._sync_job_count(job_id)
        row = self.repo.query_one("SELECT * FROM ocr_candidates WHERE id = ?", (candidate_id,))
        assert row is not None
        return self._candidate_out(row)

    def patch_candidate(self, candidate_id: int, payload: OcrCandidatePatch) -> OcrCandidateOut:
        """编辑候选行字段。"""
        existing = self.repo.query_one(
            "SELECT * FROM ocr_candidates WHERE id = ?", (candidate_id,)
        )
        if existing is None:
            raise BizError.not_found(f"OCR 候选 {candidate_id} 不存在")
        updates: dict[str, Any] = {}
        if payload.occurred_at is not None:
            updates["occurred_at"] = str(payload.occurred_at)
        if payload.amount is not None:
            try:
                updates["amount_cent"] = yuan_to_cents(str(payload.amount))
            except Exception as exc:
                raise BizError.invalid_param(f"金额不合法：{exc}") from exc
        if payload.direction is not None:
            if payload.direction not in DIRECTION_VALUES:
                raise BizError.invalid_param(f"非法收支方向：{payload.direction}")
            updates["direction"] = payload.direction
        if payload.merchant is not None:
            updates["merchant"] = str(payload.merchant)
        if payload.title is not None:
            updates["title"] = str(payload.title)
        if payload.category is not None:
            if payload.category not in CATEGORY_VALUES:
                raise BizError.invalid_param(f"非法分类：{payload.category}")
            updates["category"] = payload.category
        if payload.note is not None:
            updates["note"] = str(payload.note)
        if payload.row_status is not None:
            if payload.row_status not in ("pending", "edited", "discarded"):
                raise BizError.invalid_param(f"非法候选状态：{payload.row_status}")
            updates["row_status"] = payload.row_status
        else:
            updates["row_status"] = "edited"
        if updates:
            assignments = ", ".join(f"{key} = ?" for key in updates)
            with self.repo.transaction() as connection:
                connection.execute(
                    f"UPDATE ocr_candidates SET {assignments} WHERE id = ?",
                    (*updates.values(), candidate_id),
                )
        self._sync_job_count(int(existing["job_id"]))
        row = self.repo.query_one("SELECT * FROM ocr_candidates WHERE id = ?", (candidate_id,))
        assert row is not None
        return self._candidate_out(row)

    def delete_candidate(self, candidate_id: int) -> int:
        """丢弃候选（软标记 ``discarded``，不物理删除）。"""
        existing = self.repo.query_one(
            "SELECT id, job_id FROM ocr_candidates WHERE id = ?", (candidate_id,)
        )
        if existing is None:
            raise BizError.not_found(f"OCR 候选 {candidate_id} 不存在")
        with self.repo.transaction() as connection:
            connection.execute(
                "UPDATE ocr_candidates SET row_status = 'discarded' WHERE id = ?", (candidate_id,)
            )
        self._sync_job_count(int(existing["job_id"]))
        return candidate_id

    def _sync_job_count(self, job_id: int) -> None:
        """同步任务的有效候选数（排除 discarded）。"""
        count = int(self.repo.scalar(
            "SELECT COUNT(*) FROM ocr_candidates WHERE job_id = ? AND row_status <> 'discarded'",
            (job_id,),
        ))
        with self.repo.transaction() as connection:
            connection.execute(
                "UPDATE ocr_jobs SET candidate_count = ? WHERE id = ?", (count, job_id)
            )

    # ------------------------------ 入账 ---------------------------------
    def commit(self, job_id: int, request: OcrCommitRequest) -> dict[str, Any]:
        """确认入账：生成候选 CSV，注册 ocr 解析器后复用统一导入管线。"""
        self._job_row(job_id)
        rows = self.repo.query(
            "SELECT * FROM ocr_candidates WHERE job_id = ? ORDER BY row_no ASC", (job_id,)
        )
        selected_ids = {int(value) for value in request.candidate_ids}
        candidates = [
            row for row in rows
            if row["row_status"] not in ("discarded", "committed")
            and (not selected_ids or int(row["id"]) in selected_ids)
        ]
        if not candidates:
            raise BizError.invalid_param("没有可入账的候选行，请先新增或校对候选")
        discarded_ids = [
            int(row["id"]) for row in rows
            if int(row["id"]) not in {int(item["id"]) for item in candidates}
            and row["row_status"] not in ("discarded", "committed")
        ]

        import csv

        target = config.uploads_dir() / f"ocr_commit_{job_id}_{uuid.uuid4().hex[:10]}.csv"
        header = [
            "occurred_at", "amount", "direction", "merchant", "title",
            "category", "note", "raw_serial_no", "raw_text",
        ]
        with target.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(header)
            for row in candidates:
                writer.writerow([
                    str(row["occurred_at"] or ""),
                    cents_to_yuan(int(row["amount_cent"] or 0)),
                    str(row["direction"] or "expense"),
                    str(row["merchant"] or ""),
                    str(row["title"] or ""),
                    str(row["category"] or DEFAULT_CATEGORY),
                    str(row["note"] or ""),
                    str(row["raw_serial_no"] or ""),
                    str(row["raw_text"] or ""),
                ])
        ensure_ocr_parser()
        context = ImportContext(
            channel=ImportChannel.OCR.value,
            source_hint=Source.OCR.value,
            triggered_by="ocr_commit",
            zip_password="",
            pdf_password="",
        )
        batch = ImportService(self.repo).run([target], context)
        item = batch.files[0] if batch.files else None
        import_id = int(item.import_id or 0) if item is not None else 0
        inserted = int(item.inserted_rows or 0) if item is not None else 0
        skipped = int(item.skipped_rows or 0) if item is not None else 0

        committed_ids = [int(row["id"]) for row in candidates]
        with self.repo.transaction() as connection:
            if committed_ids:
                holders = ",".join("?" for _ in committed_ids)
                connection.execute(
                    f"UPDATE ocr_candidates SET row_status = 'committed' WHERE id IN ({holders})",
                    tuple(committed_ids),
                )
            if request.discard_others and discarded_ids:
                holders = ",".join("?" for _ in discarded_ids)
                connection.execute(
                    f"UPDATE ocr_candidates SET row_status = 'discarded' WHERE id IN ({holders})",
                    tuple(discarded_ids),
                )
            connection.execute(
                "UPDATE ocr_jobs SET status = 'success', candidate_count = ?, message = ?, "
                "finished_at = ? WHERE id = ?",
                (
                    len(committed_ids),
                    f"确认入账 {len(committed_ids)} 条：import_id={import_id}, inserted={inserted}",
                    config.now_iso(),
                    job_id,
                ),
            )
        return {
            "import_id": import_id,
            "inserted_rows": inserted,
            "skipped_rows": skipped,
            "committed_candidates": len(committed_ids),
            "message": item.message if item is not None else "入账完成",
        }


# ---------------------------------------------------------------------------
# 7. OCR 候选 CSV 解析器（注册到 PARSER_REGISTRY，source=ocr）
# ---------------------------------------------------------------------------
def parse_ocr_candidates(path: Path, ctx: ParseContext | None = None) -> ParseResult:
    """解析 OCR 校对后生成的候选 CSV，产出统一 ``RawRow``。

    通过 :func:`ImportService` 复用与三家解析器完全相同的归一化 / 幂等 /
    事务写入路径；``source='ocr'``，``raw_serial_no`` 由候选行带入保证幂等。
    """
    del ctx  # 候选文件不需要来源提示或附件密码
    rows, encoding = read_delimited_rows(Path(path))
    if not rows:
        raise ParseError(2002, "OCR 候选文件为空")
    header = [clean_text(cell) for cell in rows[0]]
    indexes = {name: position for position, name in enumerate(header)}
    warnings: list[ParseWarning] = []
    parsed: list[RawRow] = []

    def cell(row: Sequence[Any], name: str) -> str:
        """按表头名取单元格，缺失返回空串。"""
        position = indexes.get(name, -1)
        return clean_text(row[position]) if 0 <= position < len(row) else ""

    for offset, row in enumerate(rows[1:], start=1):
        if not any(clean_text(value) for value in row):
            continue
        try:
            triplet = to_time_triplet(cell(row, "occurred_at"))
            amount_cent = to_cents(cell(row, "amount"))
            direction = cell(row, "direction") or "expense"
            if direction not in DIRECTION_VALUES:
                direction = "expense"
            category = cell(row, "category") or DEFAULT_CATEGORY
            if category not in CATEGORY_VALUES:
                category = DEFAULT_CATEGORY
            parsed.append(
                RawRow(
                    source_row_no=offset,
                    occurred_at=str(triplet["occurred_at"]),
                    occurred_ts=int(triplet["occurred_ts"]),
                    occurred_date=str(triplet["occurred_date"]),
                    amount_cent=int(amount_cent),
                    direction=direction,
                    merchant=cell(row, "merchant") or "截图识别",
                    title=cell(row, "title") or "截图识别",
                    source=Source.OCR.value,
                    payment_method="",
                    raw_serial_no=cell(row, "raw_serial_no") or None,
                    category=category,
                    note=cell(row, "note"),
                    raw_payload={
                        "columns": header,
                        "channel": "ocr",
                        "ocr_raw_text": cell(row, "raw_text"),
                    },
                    original_direction=direction,
                    original_amount_signed=cell(row, "amount"),
                    occurred_at_raw=cell(row, "occurred_at"),
                )
            )
        except (ValueError, ParseError) as exc:
            warnings.append(warn(offset, f"跳过该行：{exc}", "ROW_SKIPPED"))
    return ParseResult(
        source=Source.OCR.value,
        rows=parsed,
        warnings=warnings,
        meta={
            "format": "ocr_csv",
            "encoding": encoding,
            "header_fields": header,
            "data_rows": len(parsed),
            "warning_rows": len(warnings),
            "file_name": Path(path).name,
        },
    )


def ensure_ocr_parser() -> None:
    """惰性注册 ``source=ocr`` 解析器（先加载内置解析器，避免注册表短路）。"""
    from app.parsers import builtin  # noqa: F401  (导入即注册三家解析器)

    if Source.OCR.value not in PARSER_REGISTRY:
        register(Source.OCR)(parse_ocr_candidates)


__all__: list[str] = [
    "SecretBook",
    "MailService",
    "MailMessage",
    "PullOutcome",
    "TestOutcome",
    "OcrProvider",
    "RapidOcrProvider",
    "TesseractProvider",
    "OcrService",
    "OcrLine",
    "extract_archive",
    "expand_upload_paths",
    "resolve_passwords",
    "parse_ocr_lines",
    "parse_ocr_candidates",
    "ensure_ocr_parser",
    "available_providers",
    "ocr_available",
    "mail_configured",
    "prepare_engine",
    "release_engine",
    "start_scheduler",
    "stop_scheduler",
    "reload_scheduler",
    "scheduler_status",
]
