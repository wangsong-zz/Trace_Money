"""解析器注册表与来源识别。

* :data:`PARSER_REGISTRY` / :func:`register`：每个来源注册一个解析函数；
* :func:`detect_source`：文件名 + 文件头特征 + 显式 hint 识别四家来源
  （微信 / 支付宝 / 招商银行 / 中国银行）；
* :class:`ParseResult` / :class:`RawRow` / :class:`ParseWarning` 复用
  ``app.schemas`` 的唯一定义，避免重复实现。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable

from app.schemas import ErrorCode, ParseResult, ParseWarning, RawRow, Source
from app.parsers.common import ParseError, _is_password_error, peek_text

LOGGER: logging.Logger = logging.getLogger("bill_analyzer.parsers")

ParserFn = Callable[[Path, "ParseContext"], ParseResult]

PARSER_REGISTRY: dict[str, ParserFn] = {}
SUPPORTED_EXTENSIONS: frozenset[str] = frozenset({".csv", ".txt", ".xlsx", ".xlsm", ".pdf", ".zip"})


@dataclass(frozen=True)
class ParseContext:
    """单次文件解析上下文。"""

    source_hint: str = ""
    zip_password: str = ""
    pdf_password: str = ""
    import_id: int | None = None


def _normalize_source(source: str | Source) -> str:
    """把来源枚举或字符串归一化为字符串值。"""
    if isinstance(source, Enum):
        return str(source.value)
    return str(source).strip().lower()


def register(source: str | Source) -> Callable[[ParserFn], ParserFn]:
    """装饰器：把解析函数注册到 :data:`PARSER_REGISTRY`。"""
    key = _normalize_source(source)

    def decorator(func: ParserFn) -> ParserFn:
        if key in PARSER_REGISTRY:
            LOGGER.warning("来源 %s 的解析器被重复注册，后者覆盖前者", key)
        PARSER_REGISTRY[key] = func
        return func

    return decorator


def _ensure_builtin_loaded() -> None:
    """按需导入内置解析器，触发 @register 注册（避免循环导入）。"""
    if PARSER_REGISTRY:
        return
    from app.parsers import builtin  # noqa: F401  (导入即注册)


def get_parser(source: str | Source) -> ParserFn:
    """按来源取解析器；未注册时抛出 :class:`ParseError`。"""
    _ensure_builtin_loaded()
    key = _normalize_source(source)
    parser = PARSER_REGISTRY.get(key)
    if parser is None:
        raise ParseError(2001, f"不支持的账单来源：{key}")
    return parser


def check_extension(file_name: str) -> str:
    """校验扩展名；不支持时抛出 2001。"""
    suffix = Path(file_name).suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        raise ParseError(2001, f"不支持的文件类型 {suffix or '(无扩展名)'}，允许：{', '.join(sorted(SUPPORTED_EXTENSIONS))}")
    return suffix


# 各来源的判别特征词，命中条数多者胜；同分时靠前的来源优先。
SOURCE_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (Source.CMB.value, ("招商银行", "信用卡对账单", "记账日", "人民币金额", "交易日", "卡号末四位")),
    (Source.BOC.value, ("中国银行", "交易流水明细清单", "借记卡号", "记账日期", "对方账户名", "借方发生数")),
    (Source.WECHAT.value, ("微信支付", "微信账单", "交易单号", "当前状态")),
    (Source.ALIPAY.value, ("支付宝", "商家订单号", "交易创建时间", "资金状态", "交易分类")),
)


def source_text_probe(path: Path, password: str = "") -> str:
    """抽 PDF 首页文本供来源识别；非 PDF 或抽取失败返回空串（不阻断原链路）。

    ``password`` 用于带打开口令的 PDF（如中国银行流水）；口令不对仍返回空串，
    让上层按"没有文本线索"继续走文件名 / hint 判别。
    """
    if path.suffix.lower() != ".pdf":
        return ""
    try:
        import pdfplumber

        with pdfplumber.open(str(path), password=password or "") as pdf:
            if not pdf.pages:
                return ""
            return pdf.pages[0].extract_text() or ""
    except Exception:  # 缺依赖 / 加密 / 损坏，一律降级为"没有文本线索"
        return ""


def detect_source(
    file_name: str,
    head_bytes: bytes,
    source_hint: str | None = None,
    text: str = "",
) -> str:
    """识别账单来源：显式 hint > 文件名 > 文件头特征 > 正文文本。

    Args:
        file_name: 原始文件名（含扩展名）。
        head_bytes: 文件头部字节（用于表头特征匹配）。
        source_hint: 用户/前端指定的来源提示，非空且合法时直接采用。
        text: PDF 首页抽出的文本。PDF 正文是压缩流，原始字节里没有中文，
            所以"招商银行信用卡对账单"这类只能从文本里认出来。

    Returns:
        ``Source`` 枚举值字符串。

    Raises:
        ParseError: 2002 —— 无法识别来源。
    """
    hint = _normalize_source(source_hint) if source_hint else ""
    if hint and hint in {member.value for member in Source}:
        return hint

    name = str(file_name).lower()
    name_rules: tuple[tuple[tuple[str, ...], str], ...] = (
        (("wechat", "微信", "wxpay", "微信支付"), Source.WECHAT.value),
        (("alipay", "支付宝", "蚂蚁", "zfb"), Source.ALIPAY.value),
        (("cmb", "招商", "招行", "cmbcredit", "creditcard"), Source.CMB.value),
        (("boc", "中国银行", "中行", "bank-of-china"), Source.BOC.value),
    )
    for keywords, source in name_rules:
        if any(keyword in name for keyword in keywords):
            return source

    # 按"命中特征词条数"打分取最高，避免招行对账单里出现一条"支付宝-xxx"
    # 的消费摘要就被判成支付宝账单（纯顺序匹配就会踩这个坑）。
    best_source = ""
    best_score = 0
    for probe in (peek_text(head_bytes), text):
        if not probe:
            continue
        for source, markers in SOURCE_MARKERS:
            score = sum(1 for marker in markers if marker in probe)
            if score > best_score:
                best_source, best_score = source, score
    if best_source:
        return best_source

    raise ParseError(
        2002,
        "无法识别账单来源：请重命名文件（含 微信/支付宝/招商/中国银行）或在上传时指定来源",
    )


def _pdf_needs_password(path: Path, password: str = "") -> bool:
    """PDF 是否因「缺少 / 口令错误」而打不开。

    加密 PDF 连正文都抽不出来，来源识别必然失败；此时若只报 2002
    「无法识别来源」，用户会被引向"改文件名"这条死路，而真正该做的是补口令。
    上层同时依赖错误码决定要不要换下一条 ``pdf:*`` 候选重试（只有 2004 才重试）。
    """
    if path.suffix.lower() != ".pdf":
        return False
    try:
        import pdfplumber

        with pdfplumber.open(str(path), password=password or "") as pdf:
            if pdf.pages:
                pdf.pages[0].extract_text()  # 触发实际解密
        return False
    except Exception as exc:  # 缺依赖 / 文件损坏都不能算「需要口令」
        return _is_password_error(exc)


def parse_file(path: Path, ctx: ParseContext | None = None) -> ParseResult:
    """识别来源、校验扩展名并调用对应解析器。"""
    context = ctx or ParseContext()
    file_path = Path(path)
    check_extension(file_path.name)
    raw_head = file_path.read_bytes()[:8192]
    try:
        source = detect_source(
            file_path.name,
            raw_head,
            context.source_hint,
            # 口令正确时加密 PDF 也能抽到正文特征，来源识别不再只依赖文件名
            text=source_text_probe(file_path, context.pdf_password),
        )
    except ParseError as exc:
        # 认不出来时再区分一次失败原因：加密 PDF 报 2004（补口令 / 换候选），
        # 其余仍是 2002（改文件名 / 指定来源）。
        if int(exc.code) == int(ErrorCode.PARSE_FAILED) and _pdf_needs_password(
            file_path, context.pdf_password
        ):
            raise ParseError(
                int(ErrorCode.ENCRYPTED_PASSWORD_REQUIRED),
                "PDF 已加密，需要正确的打开口令（请在密码本中添加 pdf 口令后重试）",
                file_path.name,
            ) from exc
        raise
    parser = get_parser(source)
    result = parser(file_path, context)
    if not result.source:
        result.source = source
    return result


__all__: list[str] = [
    "PARSER_REGISTRY",
    "SUPPORTED_EXTENSIONS",
    "ParseContext",
    "ParseError",
    "ParseResult",
    "ParseWarning",
    "RawRow",
    "register",
    "get_parser",
    "detect_source",
    "check_extension",
    "parse_file",
]
