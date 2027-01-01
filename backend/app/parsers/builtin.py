"""内置解析器：微信支付 / 支付宝 / 招商银行信用卡 / 中国银行交易流水。

每个解析器都是独立函数，统一产出 :class:`app.schemas.ParseResult`：
* 兼容 CSV（utf-8-sig / GBK）、XLSX（openpyxl read_only）、招行 / 中行 PDF（pdfplumber 按需导入）；
* 兼容多说明头（表头位置自动定位）与常见列名别名；
* 只解析、不写库；逐行失败降级为告警，不影响整份文件。
"""

from __future__ import annotations

import logging
import re
from datetime import date
from pathlib import Path
from typing import Any, Callable, Sequence

from app.parsers import ParseContext, register, source_text_probe
from app.parsers.common import (
    SELF_TRANSFER_MARKER,
    ParseError,
    build_raw_row,
    clean_text,
    find_header_row,
    header_map,
    looks_like_summary,
    read_delimited_rows,
    read_pdf_rows,
    read_xlsx_rows,
    warn,
)
from app.schemas import ParseResult, ParseWarning, RawRow, Source

LOGGER: logging.Logger = logging.getLogger("bill_analyzer.parsers.builtin")


def _load_rows(path: Path, ctx: ParseContext) -> tuple[list[list[str]], dict[str, Any]]:
    """按扩展名读取二维表格，返回 ``(rows, meta)``。"""
    suffix = path.suffix.lower()
    if suffix in (".xlsx", ".xlsm"):
        return read_xlsx_rows(path), {"format": "xlsx", "encoding": "", "sheet": 0}
    if suffix == ".pdf":
        return read_pdf_rows(path, ctx.pdf_password), {"format": "pdf", "encoding": "", "sheet": 0}
    rows, encoding = read_delimited_rows(path)
    return rows, {"format": suffix.lstrip("."), "encoding": encoding, "sheet": 0}


def _parse_table(
    path: Path,
    ctx: ParseContext,
    source: str,
    required: Sequence[str],
    *,
    direction_hint: str = "",
    amount_sign_means_direction: bool = False,
    unsigned_means_income: bool = False,
    bank_statement_symbol: bool = False,
    category_hint: str = "",
    preprocess: Callable[[list[list[str]]], list[list[str]]] | None = None,
) -> ParseResult:
    """通用表格解析骨架：定位表头 -> 逐行归一化 -> 汇总告警。"""
    rows, meta = _load_rows(path, ctx)
    if preprocess is not None and rows:
        rows = preprocess(rows)
    if not rows:
        raise ParseError(2002, "文件为空或未读取到任何数据行")
    try:
        header_index = find_header_row(rows, required)
    except ParseError as exc:
        raise ParseError(2002, f"{exc.reason}（文件：{path.name}）") from exc
    mapping = header_map(rows[header_index])

    parsed: list[RawRow] = []
    warnings: list[ParseWarning] = []
    for offset, row in enumerate(rows[header_index + 1:], start=1):
        row_no = header_index + 1 + offset
        if not any(clean_text(cell) for cell in row):
            continue
        if looks_like_summary(row):
            warnings.append(warn(row_no, "跳过合计 / 说明行", "SUMMARY_ROW"))
            continue
        try:
            parsed.append(
                build_raw_row(
                    source,
                    row_no,
                    mapping,
                    row,
                    direction_hint=direction_hint,
                    category_hint=category_hint,
                    amount_sign_means_direction=amount_sign_means_direction,
                    unsigned_means_income=unsigned_means_income,
                    bank_statement_symbol=bank_statement_symbol,
                    header_row=rows[header_index],
                )
            )
        except (ValueError, ParseError) as exc:
            warnings.append(warn(row_no, f"跳过该行：{exc}", "ROW_SKIPPED"))
            LOGGER.debug("%s 第 %s 行解析失败：%s", path.name, row_no, exc)

    meta.update(
        {
            "source": source,
            "header_row": header_index + 1,
            "header_fields": sorted(mapping.keys()),
            "total_lines": len(rows),
            "data_rows": len(parsed),
            "warning_rows": len(warnings),
            "file_name": path.name,
        }
    )
    return ParseResult(source=source, rows=parsed, warnings=warnings, meta=meta)


@register(Source.WECHAT)
def parse_wechat(path: Path, ctx: ParseContext | None = None) -> ParseResult:
    """解析微信支付账单（CSV / XLSX，多说明头，GBK 常见）。

    关键列：交易时间、交易类型、交易对方、商品、收/支、金额(元)、支付方式、交易单号。
    """
    context = ctx or ParseContext()
    return _parse_table(
        Path(path),
        context,
        Source.WECHAT.value,
        ("occurred_at", "amount"),
    )


@register(Source.ALIPAY)
def parse_alipay(path: Path, ctx: ParseContext | None = None) -> ParseResult:
    """解析支付宝交易明细（CSV / XLSX，多说明头，utf-8-sig 常见）。

    关键列：付款时间（优先于交易创建时间）、金额（元）、收/支、交易对方、
    商品名称、交易号、收/付款方式。
    """
    context = ctx or ParseContext()
    return _parse_table(
        Path(path),
        context,
        Source.ALIPAY.value,
        ("occurred_at", "amount"),
    )


_MMDD: re.Pattern[str] = re.compile(r"^(\d{1,2})/(\d{1,2})$")
_DOC_YEAR: re.Pattern[str] = re.compile(r"(\d{4})\s*年(?:\s*(\d{1,2})\s*月)?")


def _normalize_cmb_pdf_rows(rows: list[list[str]], path: Path) -> list[list[str]]:
    """招行 PDF 的日期只有 ``MM/DD`` 且交易日常常留空，这里补年份并回填。

    年份从文件名（如 ``2026年07月信用卡账单.pdf``）里取，取不到就用当年；
    当月份跨年（1 月账单里出现 12/28）时自动回退一年。
    扣款一样处理：交易日为空就沿用记账日，避免整行因为缺日期被丢掉。
    """
    if path.suffix.lower() != ".pdf" or not rows:
        return rows
    header = [clean_text(cell) for cell in rows[0]]
    if "交易日" not in header:
        return rows
    trans_col = header.index("交易日")
    post_col = header.index("记账日") if "记账日" in header else -1
    matched = _DOC_YEAR.search(path.stem)
    year = int(matched.group(1)) if matched else date.today().year
    anchor_month = int(matched.group(2)) if matched and matched.group(2) else 12

    for row in rows[1:]:
        raw = clean_text(row[trans_col]) if trans_col < len(row) else ""
        if not raw and post_col >= 0 and post_col < len(row):
            raw = clean_text(row[post_col])
        hit = _MMDD.match(raw)
        if not hit:
            continue
        month, day = int(hit.group(1)), int(hit.group(2))
        try:
            guess = date(year, month, day)
        except ValueError:
            continue
        if month > anchor_month + 1:  # 账期在年初、交易发生在上一年年末
            try:
                guess = guess.replace(year=year - 1)
            except ValueError:
                continue
        while len(row) <= trans_col:
            row.append("")
        row[trans_col] = guess.isoformat()
    return rows


@register(Source.CMB)
def parse_cmb(path: Path, ctx: ParseContext | None = None) -> ParseResult:
    """解析招商银行信用卡账单（CSV / XLSX / PDF 文本表格）。

    取「交易日」而非「记账日」；金额正负号辅助判定收支方向；
    还款 / 转账归 neutral，退款归 income/退款。
    """
    context = ctx or ParseContext()
    return _parse_table(
        Path(path),
        context,
        Source.CMB.value,
        ("occurred_at", "amount"),
        amount_sign_means_direction=True,
        preprocess=lambda rows: _normalize_cmb_pdf_rows(rows, Path(path)),
    )


# ---------------------------------------------------------------------------
# 中国银行交易流水（PDF 文本表格；日期与时间分两列、支出带「-」、含 ---- 占位符）
# ---------------------------------------------------------------------------
_BOC_DATE_CELL: str = "记账日期"
_BOC_TIME_CELL: str = "记账时间"
_BOC_TIME_HEADER: str = "交易时间"  # 合并后改写成的表头，命中 occurred_at 别名
_BOC_TITLE_CELL: str = "附言"  # 就是交易摘要 title
_BOC_COUNTERPARTY_CELL: str = "对方账户名"  # 就是 merchant
_BOC_AMOUNT_CELL: str = "金额"  # 用于补齐短行，避免随后的列越界
_BOC_DATE_RE: re.Pattern[str] = re.compile(r"^\d{4}[-/.]\d{1,2}[-/.]\d{1,2}$")
_BOC_TIME_RE: re.Pattern[str] = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")
# 银行流水用 '-----' / '———' 表示"该字段无值"，不是内容
_BOC_PLACEHOLDER_RE: re.Pattern[str] = re.compile(r"^[-‐‑‒–—―─━_=*.\s]+$")
_CJK_RE: re.Pattern[str] = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
# 流水首页的「客户姓名： 示例用户」——持卡人本人，用于识别「本人账户互转」
_BOC_HOLDER_RE: re.Pattern[str] = re.compile(r"客户姓名[:：]\s*([\u4e00-\u9fa5·]{2,6})")
_BOC_SELF_TRANSFER_TITLE: str = SELF_TRANSFER_MARKER


def mark_self_transfer_title(title: str, holder_name: str = "") -> str:
    """给「本人账户互转」行的摘要打标记（保留原始附言，不丢证据链）。

    * 附言为空 / 只有持卡人姓名 / 已是标记 -> 直接写 ``本人账户互转``；
    * 已有其他附言（如「转账」「支付宝余额提现」）-> 追加 ``（本人账户互转）``；
    * 已带标记的不重复追加（幂等，历史数据修复可反复调用）。
    """
    original = str(title or "").strip()
    if original in ("", holder_name, _BOC_SELF_TRANSFER_TITLE):
        return _BOC_SELF_TRANSFER_TITLE
    if _BOC_SELF_TRANSFER_TITLE in original:
        return original
    return f"{original}（{_BOC_SELF_TRANSFER_TITLE}）"


def _boc_holder_name(path: Path, password: str = "") -> str:
    """从流水首页抽持卡人姓名（``客户姓名： 示例用户``）；抽不到返回空串。

    抽不到时**不启用**「对方账户名 == 持卡人」这条规则——宁可漏判也不能靠猜：
    把别人的名字误当成自己，会把真实的人情往来支出算成资金搬移。
    """
    text = source_text_probe(Path(path), password)
    if not text:
        return ""
    match = _BOC_HOLDER_RE.search(text)
    return match.group(1).strip() if match is not None else ""


def _boc_cell_text(value: Any) -> str:
    """把单元格合并成一行：PDF 折行切开的中文直接拼回，占位符归一化为空串。

    真实流水里 ``财付通-示例科技集团股`` + ``份有限公司`` 是同一格的两行文本，
    合并时中文之间不能插空格，否则商户名会被写坏。
    """
    parts = [part.strip() for part in str(value or "").splitlines() if part.strip()]
    merged = ""
    for part in parts:
        if not merged:
            merged = part
        elif _CJK_RE.match(merged[-1]) and _CJK_RE.match(part[0]):
            merged += part
        else:
            merged = f"{merged} {part}"
    return "" if _BOC_PLACEHOLDER_RE.match(merged) else merged


def _normalize_boc_pdf_rows(
    rows: list[list[str]], path: Path, holder_name: str = ""
) -> list[list[str]]:
    """中国银行流水 PDF 预处理（保留行号，只把非交易行清空）。

    做五件事：

    1. 合并「记账日期 + 记账时间」为完整时间，写回日期列，并把表头改名为
       ``交易时间``（这样 ``occurred_at`` 别名能命中，时间不再是 00:00:00）；
    2. 单元格内的换行合并成一行、``-------------------`` 等占位符清空；
    3. 每页都会重复出现的**表头行**清空——否则会被当成数据行产生一堆 ROW_SKIPPED；
    4. 每页顶部的「借方发生数 / 贷方发生数 / 行数」等说明行（首列不是日期）清空；
    5. ``holder_name`` 非空时，给 ``对方账户名 == 持卡人姓名`` 的行摘要打上
       ``本人账户互转`` 标记（原有附言保留）：负数行若不标记会被当成消费支出
       （交易类型是「无卡支付」、附言被占位符吃掉，靠关键词命不中）；**正数行**
       若不标记会被银行符号口径一律算成收入，把钱从自己另一个账户转入误计为收入。
       抽不到持卡人姓名时整条规则不启用（不能按「像人名」去猜）。

    清空（而不是删除）是为了让 ``source_row_no`` 仍然对应 PDF 里的原始行号。
    """
    if path.suffix.lower() != ".pdf" or not rows:
        return rows
    cleaned = [[_boc_cell_text(cell) for cell in row] for row in rows]
    header_index = -1
    for index, row in enumerate(cleaned):
        if _BOC_DATE_CELL in row and _BOC_TIME_CELL in row:
            header_index = index
            break
    if header_index < 0:
        return cleaned  # 不是中行流水形态，交给通用流程给出明确错误
    header = list(cleaned[header_index])
    date_col = header.index(_BOC_DATE_CELL)
    time_col = header.index(_BOC_TIME_CELL)
    header[date_col] = _BOC_TIME_HEADER
    counterparty_col = header.index(_BOC_COUNTERPARTY_CELL) if _BOC_COUNTERPARTY_CELL in header else -1
    title_col = header.index(_BOC_TITLE_CELL) if _BOC_TITLE_CELL in header else -1
    amount_col = header.index(_BOC_AMOUNT_CELL) if _BOC_AMOUNT_CELL in header else -1

    normalized: list[list[str]] = [
        [""] * len(row) for row in cleaned[:header_index]
    ] + [header]
    for row in cleaned[header_index + 1:]:
        if _BOC_DATE_CELL in row and _BOC_TIME_CELL in row:
            normalized.append([""] * len(row))  # 下一页重复的表头
            continue
        date_text = row[date_col] if date_col < len(row) else ""
        if not _BOC_DATE_RE.match(date_text):
            normalized.append([""] * len(row))  # 页首说明 / 汇总行
            continue
        time_text = row[time_col] if time_col < len(row) else ""
        moment = _BOC_TIME_RE.match(time_text)
        stamp = date_text
        if moment is not None:
            seconds = moment.group(3) or "00"
            stamp = f"{date_text} {int(moment.group(1)):02d}:{moment.group(2)}:{seconds}"
        row = list(row)
        while len(row) <= max(date_col, time_col, counterparty_col, title_col, amount_col):
            row.append("")
        row[date_col] = stamp
        if holder_name and counterparty_col >= 0 and title_col >= 0:
            # 正负双向都标记：本人账户互转不是收入也不是消费。正数行（从自己另一个
            # 银行账户转入）以前被符号口径一律判 income，会把资金搬移算成收入；
            # 负数行（转去自己的账户）若不标记则会被当成消费支出。
            if row[counterparty_col].strip() == holder_name:
                row[title_col] = mark_self_transfer_title(row[title_col], holder_name)
        normalized.append(row)
    return normalized


@register(Source.BOC)
def parse_boc(path: Path, ctx: ParseContext | None = None) -> ParseResult:
    """解析中国银行交易流水（PDF 文本表格；PDF 可带打开口令）。

    关键列：记账日期 + 记账时间（合成完整时间）、金额（``-`` 支出 / 无符号收入）、
    交易名称（作为交易类型）、附言（作为摘要 title）、对方账户名（作为商户）。

    方向口径（``bank_statement_symbol=True``）：**符号优先于渠道词**——
    「跨行转账」只是渠道，工资 / 奖金挂在其下也是真实收入；负数且语义为
    还款 / 提现 / 充值 / 转账时才保持 ``neutral``。解析阶段还识别资金搬移：
    ``对方账户名 == 持卡人姓名``（本人账户互转）无论正负都打 ``本人账户互转``
    标记并归 ``neutral/转账``——正数是从自己另一个账户转入，不是收入；
    ``对方账户名 == 支付渠道``（负数充值到支付宝 / 财付通）归 ``neutral/转账``；
    正数的**支付账户提现回卡**（「支付宝余额提现」「网上快捷提现」等摘要含「提现」，
    或对方账户名就是支付宝 / 财付通 / 微信 / 微信支付）同样归 ``neutral/转账``。

    没有交易流水号列，故 ``raw_serial_no`` 为 None，幂等只依赖文件 SHA-256。
    """
    context = ctx or ParseContext()
    file_path = Path(path)
    holder_name = _boc_holder_name(file_path, context.pdf_password)
    return _parse_table(
        file_path,
        context,
        Source.BOC.value,
        ("occurred_at", "amount"),
        amount_sign_means_direction=True,
        unsigned_means_income=True,
        bank_statement_symbol=True,
        preprocess=lambda rows: _normalize_boc_pdf_rows(rows, file_path, holder_name),
    )


__all__ = [
    "parse_wechat",
    "parse_alipay",
    "parse_cmb",
    "parse_boc",
    "_parse_table",
    "_normalize_boc_pdf_rows",
    "_boc_holder_name",
]
