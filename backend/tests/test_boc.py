"""中国银行（boc）交易流水：来源识别、多页 PDF 解析、加密口令与邮箱拉取幂等。

覆盖的回归点（对应「邮箱账单文件夹里的中行流水没被拉取入库」）：

1. `Source.BOC` 枚举 + 文件名 / 正文 / hint 三路来源识别；
2. 多页 PDF：每页重复的表头与页首汇总行不会被当成交易行（不产生 ROW_SKIPPED 噪音）；
3. 日期与时间分两列 -> `occurred_at` 是完整 `YYYY-MM-DD HH:MM:SS`；
4. 金额 `-` 支出 / 无符号收入；`----` 占位符与单元格内换行被归一化；
5. 加密 PDF：口令缺失 / 错误报 2004（换密码本候选重试），不是 2002；
6. 邮箱拉取：多条 `pdf:*` 候选都能生效；附件全部失败时**不写幂等标记**（下一轮会重试）。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest

from app import channels, config, db
from app.channels import MailMessage, MailService, SecretBook, infer_source_hint
from app.parsers import ParseContext, detect_source, parse_file, source_text_probe
from app.parsers.builtin import _normalize_boc_pdf_rows
from app.parsers.common import ParseError, read_pdf_rows
from app.schemas import SOURCE_VALUES, ErrorCode, MailConfigIn, SecretIn, Source

FIXTURES_DIR: Path = Path(__file__).resolve().parent / "fixtures"
BOC_PDF: Path = FIXTURES_DIR / "boc_statement.pdf"
BOC_ENCRYPTED_PDF: Path = FIXTURES_DIR / "boc_statement_encrypted.pdf"
BOC_PASSWORD: str = "123456"
# 真实邮件里的附件名是一串随机码，不含任何来源关键字
OPAQUE_NAME: str = "KA021e4760576b9726b0001.pdf"
# 真实流水样本**不入库**：设置 BILL_BOC_SAMPLE=<pdf 路径>（可选 BILL_BOC_SAMPLE_PASSWORD）
# 才会跑「真实样本方向总量」这条哨兵用例，否则 skip。
BOC_SAMPLE_ENV: str = "BILL_BOC_SAMPLE"
BOC_SAMPLE_PASSWORD_ENV: str = "BILL_BOC_SAMPLE_PASSWORD"


def _labels() -> dict[str, Any]:
    """读取人工标注基准里的中行部分。"""
    payload = json.loads((FIXTURES_DIR / "labels.json").read_text(encoding="utf-8"))
    return payload["files"]["boc_statement.pdf"]


# ---------------------------------------------------------------------------
# 1. 来源枚举与识别
# ---------------------------------------------------------------------------
def test_source_enum_contains_boc() -> None:
    """Source 新增 boc，且进入元数据下发的取值列表。"""
    assert Source.BOC.value == "boc"
    assert "boc" in SOURCE_VALUES


def test_detect_source_prefers_name_then_text_then_hint() -> None:
    """文件名 / 正文特征 / 显式 hint 三路都能识别中国银行。"""
    assert detect_source("boc_statement.pdf", b"") == "boc"
    assert detect_source("中国银行交易流水明细.pdf", b"") == "boc"
    assert detect_source("中行-2026.pdf", b"") == "boc"
    assert detect_source(OPAQUE_NAME, b"", text=source_text_probe(BOC_PDF)) == "boc"
    assert detect_source(OPAQUE_NAME, b"", source_hint="boc") == "boc"


def test_detect_source_unrecognized_mentions_boc() -> None:
    """识别失败时的 2002 文案提示四家来源（含中国银行）。"""
    with pytest.raises(ParseError) as error:
        detect_source(OPAQUE_NAME, b"")
    assert error.value.code == int(ErrorCode.PARSE_FAILED)
    assert "中国银行" in error.value.reason


def test_infer_source_hint_from_sender_and_subject() -> None:
    """邮箱线索推断：中行发件人 / 主题能定位来源，认不出时返回空串。"""
    assert infer_source_hint("中国银行 <ibank@bank-of-china.com>", "中国银行交易流水") == "boc"
    assert infer_source_hint("noreply@bank-of-china.com", "账单") == "boc"
    assert infer_source_hint("service@mail.alipay.com", "支付宝账单") == "alipay"
    assert infer_source_hint("bills@unknown.invalid", "月度账单", ["a.csv"]) == ""


# ---------------------------------------------------------------------------
# 2. 多页 PDF 解析
# ---------------------------------------------------------------------------
def test_parse_boc_pdf_matches_fixture_labels() -> None:
    """14 行全部按标注解析：方向、金额、商户/摘要、完整时间都对。"""
    result = parse_file(BOC_PDF)
    assert result.source == "boc"
    expected = _labels()["rows"]
    assert len(result.rows) == len(expected)
    for index, (row, exp) in enumerate(zip(result.rows, expected)):
        context = f"第 {index + 1} 行"
        assert row.occurred_date == exp["occurred_date"], context
        assert row.amount_cent == exp["amount_cent"], context
        assert row.direction == exp["direction"], context
        assert row.merchant == exp["merchant"], context
        assert row.title == exp["title"], context
        assert row.source == "boc", context
        assert row.raw_serial_no is None, "中行流水没有流水号列，必须为 None"


def test_boc_rows_keep_full_datetime_and_no_noise() -> None:
    """日期与时间分列必须合成为完整时间；重复表头/汇总行不产生告警。"""
    result = parse_file(BOC_PDF)
    assert result.warnings == [], [w.model_dump() for w in result.warnings]
    assert result.meta["data_rows"] == 14
    # 2 页 × (1 表头 + 数据行)，重复表头被清空但仍占位，源行号对齐 PDF
    assert result.meta["total_lines"] == 16
    assert result.rows[0].occurred_at == "2026-11-13T19:02:30+08:00"
    assert all(len(row.occurred_at) >= 19 for row in result.rows)
    assert not any("00:00:00" in row.occurred_at for row in result.rows)
    assert result.rows[0].occurred_ts > 0
    assert result.rows[-1].occurred_date == "2026-09-08"


def test_boc_directions_and_placeholders() -> None:
    """`-` 支出、无符号收入；`----` 占位符不进入 merchant / title。"""
    result = parse_file(BOC_PDF)
    signs = [(row.direction, row.amount_cent) for row in result.rows]
    assert ("expense", 160) in signs
    assert ("income", 674816) in signs
    assert all(row.amount_cent >= 0 for row in result.rows), "金额恒正，方向单独表达"
    for row in result.rows:
        assert "---" not in row.merchant and "---" not in row.title
        assert "\n" not in row.merchant and "\n" not in row.title
    # 有符号支出的原始金额保留在证据链里
    assert result.rows[0].original_amount_signed == "-1.60"
    assert result.rows[0].original_direction == ""


def test_boc_wrapped_cell_is_merged() -> None:
    """PDF 折行切开的中文商户名要拼回一行（中文之间不插空格）。"""
    result = parse_file(BOC_PDF)
    wrapped = result.rows[1]
    assert wrapped.merchant == "财付通-示例科技股份有限公司"
    assert wrapped.title == "财付通-示例科技股份有限公司"


def test_boc_symbol_beats_channel_words() -> None:
    """方向优先级：金额符号 > 渠道词（跨行转账），但负数资金搬移保持 neutral。

    真实流水里工资 / 奖金挂在交易类型「跨行转账」下，若按关键词判 neutral，
    看板的收入会几乎为零（实测 19 笔、约 8.1 万元收入被吞）。
    """
    rows = {row.occurred_date: row for row in parse_file(BOC_PDF).rows}
    # 工资：正数 + 渠道词「跨行转账」-> income/收入
    salary = rows["2026-09-10"]
    assert (salary.direction, salary.category) == ("income", "收入")
    assert salary.title == "工资"
    # 信用卡还款：负数 + 资金搬移语义 -> 仍是 neutral/还款
    repayment = rows["2026-09-09"]
    assert (repayment.direction, repayment.category) == ("neutral", "还款")
    # 支付宝余额提现回卡：摘要含「提现」的正数 -> 支付账户提现，neutral/转账（不是收入）
    withdrawal = rows["2026-09-08"]
    assert (withdrawal.direction, withdrawal.category) == ("neutral", "转账")
    assert withdrawal.title == "支付宝余额提现"
    # 退款优先级最高：income/退款
    refund = rows["2026-09-17"]
    assert (refund.direction, refund.category) == ("income", "退款")
    # 普通消费负数仍是支出
    assert rows["2026-11-13"].direction == "expense"


def test_boc_self_transfer_and_channel_recharge_are_neutral() -> None:
    """本人账户互转 / 充值到支付宝微信，都算资金搬移（neutral/转账）。

    这两类在真实流水里长得像消费：交易类型是「无卡支付」「网上快捷支付」，
    附言被 `----` 占位符吃掉，关键词一个也命不中，会被算成消费支出
    （实测 17 笔、49,977.59 元，虚增总支出并与招行/支付宝账单重复统计）。
    """
    result = parse_file(BOC_PDF)
    rows = {row.occurred_date: row for row in result.rows}

    # 本人账户互转：对方账户名 == 首页「客户姓名」-> 摘要被改写，命中转账白名单
    self_transfer = rows["2026-10-21"]
    assert (self_transfer.direction, self_transfer.category) == ("neutral", "转账")
    assert self_transfer.title == "本人账户互转"
    assert self_transfer.merchant == "示例用户"
    # 对方账户名就是支付渠道本身 -> 从卡里充值到支付账户
    recharge = rows["2026-10-24"]
    assert (recharge.direction, recharge.category) == ("neutral", "转账")

    # 反向断言：带渠道前缀的真实消费必须仍是支出
    assert rows["2026-09-15"].direction == "expense"      # 支付宝-示例地铁
    assert rows["2026-09-16"].direction == "expense"      # 代收服务商
    assert rows["2026-11-13"].direction == "expense"      # 支付宝-用户A


def test_boc_holder_name_extraction_and_scoped_rewrite() -> None:
    """持卡人姓名从首页文本抽；抽不到就不启用；正负双向都标记；别人姓名不改。"""
    from app.parsers.builtin import _boc_holder_name, _normalize_boc_pdf_rows

    assert _boc_holder_name(BOC_PDF) == "示例用户"
    assert _boc_holder_name(BOC_ENCRYPTED_PDF, BOC_PASSWORD) == "示例用户"
    # 口令不对 / 换了个文件 -> 抽不到姓名，规则整体不启用（不能猜）
    assert _boc_holder_name(BOC_ENCRYPTED_PDF, "000000") == ""

    header = ["记账日期", "记账时间", "币别", "金额", "余额", "交易名称",
              "渠道", "网点名称", "附言", "对方账户名", "对方卡号/账号", "对方开户行"]
    rows = [
        list(header),
        # 负数 + 对方是自己 -> 摘要标记为「本人账户互转」
        ["2026-10-21", "08:00:00", "人民币", "-4,000.00", "1,000.00", "无卡支付",
         "线上", "", "", "示例用户", "6214", ""],
        # 正数 + 对方是自己 -> 同样标记（保留原始附言），方向改判为 neutral/转账
        ["2026-10-20", "08:00:00", "人民币", "1,340.56", "5,000.00", "网上快捷提现",
         "线上", "", "支付宝余额提现", "示例用户", "6214", ""],
        # 负数 + 对方是**别人** -> 人情往来是真实支出，不能改
        ["2026-10-19", "08:00:00", "人民币", "-1.60", "4,998.40", "无卡支付",
         "线上", "", "", "示例丁", "6214", ""],
    ]
    on = _normalize_boc_pdf_rows(rows, BOC_PDF, "示例用户")
    assert on[1][8] == "本人账户互转"
    assert on[2][8] == "支付宝余额提现（本人账户互转）", "正数行也要标记，同时保留原始附言"
    assert on[3][8] == "", "别人的姓名不触发改写（第 3 行附言本来就是空占位符）"
    # 不传持卡人姓名 -> 一行都不改
    off = _normalize_boc_pdf_rows(rows, BOC_PDF)
    assert off[1][8] == "" and off[2][8] == "支付宝余额提现" and off[3][8] == ""


def test_boc_inbound_self_transfer_is_neutral_not_income() -> None:
    """本人账户正数转入（如 +1348 王朦/转账）不是收入：应归 neutral/转账。"""
    from app.parsers.builtin import _normalize_boc_pdf_rows
    from app.parsers.common import build_raw_row, classify_direction, header_map

    header = ["记账日期", "记账时间", "币别", "金额", "余额", "交易名称",
              "渠道", "网点名称", "附言", "对方账户名", "对方卡号/账号", "对方开户行"]
    rows = [
        list(header),
        # 模拟从自己另一银行账户转入：正数 + 对方 == 持卡人 + 附言「转账」
        ["2026-12-18", "21:07:00", "人民币", "1,348.00", "6,000.00", "无卡支付",
         "线上", "", "转账", "示例用户", "6214", ""],
    ]
    normalized_rows = _normalize_boc_pdf_rows(rows, BOC_PDF, "示例用户")
    assert normalized_rows[1][8] == "转账（本人账户互转）"
    mapping = header_map(normalized_rows[0])
    raw = build_raw_row(
        "boc", 2, mapping, normalized_rows[1],
        amount_sign_means_direction=True, unsigned_means_income=True,
        bank_statement_symbol=True, header_row=normalized_rows[0],
    )
    assert (raw.direction, raw.category) == ("neutral", "转账")
    assert raw.amount_cent == 134800
    assert raw.title == "转账（本人账户互转）"

    # 直接调 classify_direction 也同一口径；无标记的正数转账仍按收入（不误伤工资）
    assert classify_direction(
        "", "无卡支付", "转账（本人账户互转）", "示例用户",
        amount_raw="1348.00", bank_statement_symbol=True,
    )[:2] == ("neutral", "转账")
    assert classify_direction(
        "", "跨行转账", "转账", "示例丁",
        amount_raw="1348.00", bank_statement_symbol=True,
    )[:2] == ("income", "收入")


def test_repair_legacy_boc_self_transfer_income(repo) -> None:
    """历史收入行修复：旧版本把本人互转正数行记成 income，启动修复应改判 neutral。"""
    import shutil

    from app.self_transfer import repair_legacy_self_transfers

    uploads = config.uploads_dir()
    shutil.copy(BOC_PDF, uploads / "boc_statement.pdf")  # 首页持卡人 = 示例用户

    def insert_txn(connection, import_id: int, row_no: int, direction: str,
                   merchant: str, title: str, category: str) -> int:
        raw_id = connection.execute(
            "INSERT INTO raw_transactions (import_id, source, source_row_no, created_at) "
            "VALUES (?, 'boc', ?, 'x')",
            (import_id, row_no),
        ).lastrowid
        return connection.execute(
            "INSERT INTO transactions (raw_id, import_id, occurred_at, occurred_ts, "
            "occurred_date, amount_cent, direction, merchant, title, source, category, "
            "created_at, updated_at) "
            "VALUES (?, ?, '2026-12-18T21:07:00+08:00', 1766063220, '2026-12-18', 134800, "
            "?, ?, ?, 'boc', ?, 'x', 'x')",
            (raw_id, import_id, direction, merchant, title, category),
        ).lastrowid

    with repo.transaction() as connection:
        import_id = connection.execute(
            "INSERT INTO imports (channel, file_name, file_hash, status, created_at) "
            "VALUES ('file', 'boc_statement.pdf', 'hash-boc-repair', 'success', 'x')"
        ).lastrowid
        legacy = insert_txn(connection, import_id, 1, "income", "示例用户", "转账", "收入")
        refund = insert_txn(connection, import_id, 2, "income", "示例用户", "退款", "退款")
        other = insert_txn(connection, import_id, 3, "income", "示例丁", "转账", "收入")
        expense = insert_txn(connection, import_id, 4, "expense", "示例用户", "转账", "其他")

    assert repair_legacy_self_transfers(repo) == 1
    fixed = repo.query_one("SELECT direction, category, title FROM transactions WHERE id = ?", (legacy,))
    assert fixed == {"direction": "neutral", "category": "转账", "title": "转账（本人账户互转）"}
    for txn_id in (refund, other, expense):
        row = repo.query_one("SELECT direction FROM transactions WHERE id = ?", (txn_id,))
        assert row["direction"] in ("income", "expense")
    assert repo.scalar("SELECT COUNT(*) FROM merge_audits WHERE actor = 'system'") == 1
    # 幂等：第二次启动不再重复修复
    assert repair_legacy_self_transfers(repo) == 0


def test_repair_legacy_wallet_withdrawal_income(repo) -> None:
    """历史修复：支付宝/微信钱包提现回卡的旧 income 行改判 neutral/转账（保留摘要）。"""
    import shutil

    from app.self_transfer import repair_legacy_self_transfers

    uploads = config.uploads_dir()
    shutil.copy(BOC_PDF, uploads / "boc_statement.pdf")

    def insert_txn(connection, import_id: int, row_no: int, merchant: str,
                   title: str, type_text: str, payload: dict | None = None) -> int:
        raw_id = connection.execute(
            "INSERT INTO raw_transactions (import_id, source, source_row_no, raw_payload, created_at) "
            "VALUES (?, 'boc', ?, ?, 'x')",
            (
                import_id,
                row_no,
                json.dumps(payload or {"fields": {"type": type_text}}, ensure_ascii=False),
            ),
        ).lastrowid
        return connection.execute(
            "INSERT INTO transactions (raw_id, import_id, occurred_at, occurred_ts, "
            "occurred_date, amount_cent, direction, merchant, title, source, category, "
            "created_at, updated_at) "
            "VALUES (?, ?, '2026-09-08T18:00:00+08:00', 1788861600, '2026-09-08', 134056, "
            "'income', ?, ?, 'boc', '收入', 'x', 'x')",
            (raw_id, import_id, merchant, title),
        ).lastrowid

    with repo.transaction() as connection:
        import_id = connection.execute(
            "INSERT INTO imports (channel, file_name, file_hash, status, created_at) "
            "VALUES ('file', 'boc_statement.pdf', 'hash-boc-wallet', 'success', 'x')"
        ).lastrowid
        # ① 摘要带「提现」、对方是他名（不是持卡人姓名）：支付宝余额提现回卡
        by_title = insert_txn(connection, import_id, 1, "示例本人", "支付宝余额提现", "网上快捷提现")
        # ② 对方账户名就是钱包渠道本身：从支付宝转回银行卡
        by_channel = insert_txn(connection, import_id, 2, "支付宝", "支付宝", "网上快捷支付")
        # ③ 对照：工资仍是收入
        salary = insert_txn(connection, import_id, 3, "示例公司", "工资", "跨行转账")

    assert repair_legacy_self_transfers(repo) == 2
    for txn_id, title in ((by_title, "支付宝余额提现"), (by_channel, "支付宝")):
        fixed = repo.query_one(
            "SELECT direction, category, title FROM transactions WHERE id = ?", (txn_id,)
        )
        assert fixed == {"direction": "neutral", "category": "转账", "title": title}
    kept = repo.query_one("SELECT direction FROM transactions WHERE id = ?", (salary,))
    assert kept["direction"] == "income"
    details = [
        row["detail"]
        for row in repo.query("SELECT detail FROM merge_audits WHERE actor = 'system'")
    ]
    assert all("支付账户提现回卡" in detail for detail in details)
    # 已落标，二次启动不再重复修复
    assert repair_legacy_self_transfers(repo) == 0


def test_repair_wallet_withdrawal_without_holder_name(repo, tmp_path: Path) -> None:
    """推断不出持卡人姓名时，支付账户提现回卡仍能修；修完下一次启动再落标。"""
    from app.self_transfer import REPAIR_FLAG, repair_legacy_self_transfers

    uploads = tmp_path / "empty_uploads"
    uploads.mkdir()
    with repo.transaction() as connection:
        import_id = connection.execute(
            "INSERT INTO imports (channel, file_name, file_hash, status, created_at) "
            "VALUES ('file', 'boc.pdf', 'hash-boc-wallet-noname', 'success', 'x')"
        ).lastrowid
        raw_id = connection.execute(
            "INSERT INTO raw_transactions (import_id, source, source_row_no, raw_payload, created_at) "
            "VALUES (?, 'boc', 1, ?, 'x')",
            (import_id, json.dumps({"fields": {"type": "网上快捷提现"}}, ensure_ascii=False)),
        ).lastrowid
        txn_id = connection.execute(
            "INSERT INTO transactions (raw_id, import_id, occurred_at, occurred_ts, "
            "occurred_date, amount_cent, direction, merchant, title, source, category, "
            "created_at, updated_at) "
            "VALUES (?, ?, '2026-09-08T18:00:00+08:00', 1788861600, '2026-09-08', 134056, "
            "'income', '示例本人', '支付宝余额提现', 'boc', '收入', 'x', 'x')",
            (raw_id, import_id),
        ).lastrowid

    assert repair_legacy_self_transfers(repo, uploads_root=uploads) == 1
    fixed = repo.query_one(
        "SELECT direction, category FROM transactions WHERE id = ?", (txn_id,)
    )
    assert fixed == {"direction": "neutral", "category": "转账"}
    # 持卡人姓名未推断出来：不落标（下次启动重试本人银行互转）
    assert not bool(config.get_setting(REPAIR_FLAG, False))
    # 已无待复查的中行收入行：下一次启动直接落标
    assert repair_legacy_self_transfers(repo, uploads_root=uploads) == 0
    assert bool(config.get_setting(REPAIR_FLAG, False))


def test_repair_retries_when_holder_name_unknown(repo, tmp_path: Path) -> None:
    """识别不到持卡人姓名时不落一次性标记，补上 PDF 后下次启动仍能修复。"""
    import shutil

    from app.self_transfer import REPAIR_FLAG, repair_legacy_self_transfers

    uploads = tmp_path / "uploads"
    uploads.mkdir()
    with repo.transaction() as connection:
        import_id = connection.execute(
            "INSERT INTO imports (channel, file_name, file_hash, status, created_at) "
            "VALUES ('file', 'boc.pdf', 'hash-boc-retry', 'success', 'x')"
        ).lastrowid
        raw_id = connection.execute(
            "INSERT INTO raw_transactions (import_id, source, source_row_no, created_at) "
            "VALUES (?, 'boc', 1, 'x')",
            (import_id,),
        ).lastrowid
        txn_id = connection.execute(
            "INSERT INTO transactions (raw_id, import_id, occurred_at, occurred_ts, "
            "occurred_date, amount_cent, direction, merchant, title, source, category, "
            "created_at, updated_at) "
            "VALUES (?, ?, '2026-12-18T21:07:00+08:00', 1766063220, '2026-12-18', 134800, "
            "'income', '示例用户', '转账', 'boc', '收入', 'x', 'x')",
            (raw_id, import_id),
        ).lastrowid

    assert repair_legacy_self_transfers(repo, uploads_root=uploads) == 0
    assert not bool(config.get_setting(REPAIR_FLAG, False))

    shutil.copy(BOC_PDF, uploads / "boc_statement.pdf")
    assert repair_legacy_self_transfers(repo, uploads_root=uploads) == 1
    fixed = repo.query_one(
        "SELECT direction, category, title FROM transactions WHERE id = ?", (txn_id,)
    )
    assert fixed == {"direction": "neutral", "category": "转账", "title": "转账（本人账户互转）"}
    assert bool(config.get_setting(REPAIR_FLAG, False))


def test_repair_marks_done_without_boc_income(repo, tmp_path: Path) -> None:
    """库里没有中行收入行时无需扫 uploads，直接落标避免每次启动重复扫描。"""
    from app.self_transfer import REPAIR_FLAG, repair_legacy_self_transfers

    assert repair_legacy_self_transfers(repo, uploads_root=tmp_path / "none") == 0
    assert bool(config.get_setting(REPAIR_FLAG, False))


def test_boc_classify_direction_matches_parser_entry() -> None:
    """`classify_direction` 与 `build_raw_row` 必须同一口径（外部脚本常直接调前者）。

    早期版本把银行流水口径只写在 `build_raw_row` 里，单独调 `classify_direction`
    得到的仍是「跨行转账 -> neutral」，用脚本抽查就会误判成「修复没生效」。
    """
    from app.parsers.common import classify_direction

    # 正数 + 渠道词「跨行转账」：银行流水口径下是收入
    assert classify_direction(
        "", "跨行转账", "工资", "某公司", amount_raw="6,748.17", bank_statement_symbol=True
    )[:2] == ("income", "收入")
    # 同一行若不开银行流水口径，仍是 neutral（转账语义），说明该参数确实起作用
    assert classify_direction("", "跨行转账", "工资", "某公司", amount_raw="6,748.17")[0] == "neutral"
    # 负数 + 还款语义：保持 neutral/还款
    assert classify_direction(
        "", "跨行转账", "（特约）掌上生活还款", "", amount_raw="-1,790.64", bank_statement_symbol=True
    )[:2] == ("neutral", "还款")
    # 退款优先级最高，符号不改变结论
    assert classify_direction(
        "", "跨行转账", "支付宝-消费退款", "", amount_raw="58.00", bank_statement_symbol=True
    )[:2] == ("income", "退款")
    # 未给金额时不该崩，退化为纯关键词口径
    assert classify_direction("", "跨行转账", "工资", "", bank_statement_symbol=True)[0] in ("neutral", "income")
    # 对方账户名就是支付渠道本身 -> 充值到支付账户，neutral/转账
    for channel in ("支付宝", "财付通", "微信", "微信支付", "云闪付", "银联"):
        assert classify_direction(
            "", "网上快捷支付", channel, channel,
            amount_raw="-1,988.29", bank_statement_symbol=True,
        )[:2] == ("neutral", "转账"), channel
    # 渠道前缀 + 真实商户仍是支出（整串相等才判充值，不能按「包含」）
    assert classify_direction(
        "", "网上快捷支付", "支付宝-示例丁", "支付宝-示例丁",
        amount_raw="-1.60", bank_statement_symbol=True,
    )[0] == "expense"
    assert classify_direction(
        "", "网上快捷支付", "财付通-扫二维码付款", "财付通-扫二维码付款",
        amount_raw="-28.00", bank_statement_symbol=True,
    )[0] == "expense"
    # 转给朋友的本人姓名（非持卡人）不能因为「像个人名」就判中性
    assert classify_direction(
        "", "无卡支付", "示例丁", "示例丁", amount_raw="-500.00", bank_statement_symbol=True
    )[0] == "expense"
    # 正数行 + 支付账户提现回卡：支付宝 / 微信钱包 ↔ 本人银行卡互转，不是收入 -> neutral/转账
    assert classify_direction(
        "", "网上快捷提现", "支付宝", "支付宝", amount_raw="1,340.56", bank_statement_symbol=True
    )[:2] == ("neutral", "转账")
    assert classify_direction(
        "", "网上快捷提现", "支付宝余额提现", "示例本人",
        amount_raw="1,340.56", bank_statement_symbol=True,
    )[:2] == ("neutral", "转账")
    for channel in ("支付宝", "财付通", "微信", "微信支付"):
        assert classify_direction(
            "", "网上快捷支付", channel, channel,
            amount_raw="520.00", bank_statement_symbol=True,
        )[:2] == ("neutral", "转账"), channel
    # 对照：正数真实收入不受影响（工资 / 结息 / 带渠道前缀的真实商户）
    assert classify_direction(
        "", "跨行转账", "工资", "某公司", amount_raw="6,748.17", bank_statement_symbol=True
    )[:2] == ("income", "收入")
    assert classify_direction(
        "", "结息", "利息", "中国银行", amount_raw="2.50", bank_statement_symbol=True
    )[:2] == ("income", "收入")
    assert classify_direction(
        "", "网上快捷支付", "支付宝-示例地铁", "支付宝-示例地铁",
        amount_raw="58.00", bank_statement_symbol=True,
    )[0] == "income"
    # 唯一例外：带「本人账户互转」标记的正数行 -> neutral/转账（不是收入）
    assert classify_direction(
        "", "无卡支付", "转账（本人账户互转）", "示例用户",
        amount_raw="1348.00", bank_statement_symbol=True,
    )[:2] == ("neutral", "转账")


def test_boc_normalizer_clears_repeated_header_and_summary_rows() -> None:
    """预处理单元测试：重复表头、页首汇总行被清空，占位符归一化为空串。"""
    header = ["记账日期", "记账时间", "币别", "金额", "余额", "附言", "对方账户名"]
    rows = [
        ["中国银行交易流水明细清单", "", "", "", "", "", ""],  # 页首说明
        list(header),
        ["2026-11-13", "19:02:30", "人民币", "-1.60", "1,557.67", "----------", "支付宝-张三"],
        ["借方发生数： 7,266.52", "", "", "", "", "", ""],  # 汇总行
        list(header),  # 第二页重复表头
        ["2026-11-09", "9:05", "人民币", "6,748.16", "7,150.74", "财付通-示例\n科技", "示例"],
    ]
    normalized = _normalize_boc_pdf_rows(rows, BOC_PDF)
    assert normalized[1][0] == "交易时间" and normalized[1][1] == "记账时间"
    assert normalized[2][0] == "2026-11-13 19:02:30"
    assert normalized[2][5] == "", "占位符必须归一化为空串"
    assert normalized[3] == [""] * 7, "汇总行被清空"
    assert normalized[4] == [""] * 7, "重复表头被清空"
    assert normalized[5][0] == "2026-11-09 09:05:00", "缺秒的时间要补齐"
    assert normalized[5][5] == "财付通-示例科技", "单元格内换行合并成一行"


# ---------------------------------------------------------------------------
# 3. 加密 PDF：2004 口径
# ---------------------------------------------------------------------------
def test_encrypted_pdf_requires_password_code_2004() -> None:
    """加密 PDF 缺口令 / 口令错误都报 2004，而不是笼统的 2002。"""
    assert source_text_probe(BOC_ENCRYPTED_PDF) == "", "加密 PDF 抽不出正文线索"
    for password in ("", "000000"):
        with pytest.raises(ParseError) as error:
            read_pdf_rows(BOC_ENCRYPTED_PDF, password)
        assert error.value.code == int(ErrorCode.ENCRYPTED_PASSWORD_REQUIRED) == 2004
        assert "口令" in error.value.reason
    assert len(read_pdf_rows(BOC_ENCRYPTED_PDF, BOC_PASSWORD)) > 0


def test_parse_encrypted_pdf_with_password() -> None:
    """带上正确口令后，加密件与明文件解析结果一致。"""
    plain = parse_file(BOC_PDF)
    encrypted = parse_file(BOC_ENCRYPTED_PDF, ParseContext(pdf_password=BOC_PASSWORD))
    assert encrypted.source == "boc"
    assert [(row.occurred_at, row.amount_cent, row.direction) for row in encrypted.rows] == [
        (row.occurred_at, row.amount_cent, row.direction) for row in plain.rows
    ]


def test_parse_encrypted_pdf_without_password_raises_2004() -> None:
    """只给来源 hint、不给口令：错误必须精确到"需要口令"。"""
    with pytest.raises(ParseError) as error:
        parse_file(BOC_ENCRYPTED_PDF, ParseContext(source_hint="boc"))
    assert error.value.code == int(ErrorCode.ENCRYPTED_PASSWORD_REQUIRED)


# ---------------------------------------------------------------------------
# 4. 邮箱拉取：多候选口令 + 失败不写幂等标记
# ---------------------------------------------------------------------------
def _mail_config() -> MailConfigIn:
    """一套合法的邮箱配置（拉取前必须 complete）。"""
    return MailConfigIn(
        enabled=True,
        host="imap.qa.invalid",
        port=993,
        username="qa@qa.invalid",
        password="qa-mail-secret",
        folder="INBOX",
        use_ssl=True,
        mark_as_read=False,
        interval_minutes=30,
    )


def _boc_mail(uid: str = "90001") -> MailMessage:
    """中国银行流水邮件（附件名不含来源关键字，且带打开口令）。"""
    return MailMessage(
        uid=uid,
        sender="中国银行 <ibank@bank-of-china.com>",
        subject="中国银行交易流水",
        attachments=[(OPAQUE_NAME, BOC_ENCRYPTED_PDF.read_bytes())],
    )


def _pull(
    repo: Any, monkeypatch: pytest.MonkeyPatch, messages: list[MailMessage]
) -> channels.PullOutcome:
    """注入固定邮件列表后执行一次拉取。"""
    service = MailService(repo)
    service.save_config(_mail_config())
    monkeypatch.setattr(MailService, "_fetch_all", lambda self, cfg: list(messages))
    return service.pull()


def _processed_uids() -> list[str]:
    """读取已处理 UID 集合。"""
    with db.connect() as connection:
        row = connection.execute(
            "SELECT value FROM settings WHERE key = ?",
            (MailService._uids_key("INBOX"),),
        ).fetchone()
    return json.loads(str(row[0])) if row is not None else []


def _pull_detail() -> list[dict[str, Any]]:
    """读取最近一次拉取日志的 detail。"""
    with db.connect() as connection:
        row = connection.execute(
            "SELECT detail FROM mail_logs ORDER BY id DESC LIMIT 1"
        ).fetchone()
    return json.loads(str(row[0])) if row is not None else []


def test_pull_tries_every_pdf_password_candidate(repo, monkeypatch) -> None:
    """密码本里有多条 pdf 候选时逐条重试：第一条错、第二条对，仍能入库。"""
    book = SecretBook(repo)
    book.put(SecretIn(key="pdf:aaa_wrong", value="000000"))
    book.put(SecretIn(key="pdf:zzz_bank", value=BOC_PASSWORD))

    outcome = _pull(repo, monkeypatch, [_boc_mail()])
    assert outcome.code == 0
    assert outcome.result.files_imported == 1
    assert outcome.result.files_found == 1
    with db.connect() as connection:
        sources = [row[0] for row in connection.execute("SELECT DISTINCT source FROM transactions")]
        rows = int(connection.execute("SELECT COUNT(*) FROM transactions").fetchone()[0])
    assert sources == ["boc"], "附件名不含关键字，靠发件人/主题推断来源后必须落到 boc"
    assert rows == 14
    assert "90001" in _processed_uids()
    detail = _pull_detail()
    assert detail[-1]["pdf_passwords_used"] == 2
    matched = [entry for entry in detail if entry.get("uid") == "90001" and entry.get("status") == "matched"]
    assert len(matched) == 1, "同一条 matched 明细不允许重复 append"


def test_pull_keeps_uid_unprocessed_when_password_missing(repo, monkeypatch) -> None:
    """口令全错：本次不入库、不写幂等标记；补上口令后下一轮自动成功。"""
    # 这条用例专门验证「口令缺失时的重试语义」，关掉自动恢复避免它把口令破出来。
    with db.connect() as connection:
        config.save_settings({"pdf_auto_crack": False}, connection)
    book = SecretBook(repo)
    book.put(SecretIn(key="pdf:only_wrong", value="000000"))

    first = _pull(repo, monkeypatch, [_boc_mail()])
    assert first.code == 0
    assert first.result.files_imported == 0
    assert "90001" not in _processed_uids(), "导入失败不能记为已处理，否则永远不再重试"
    assert any(entry.get("status") == "retry_pending" for entry in _pull_detail())
    with db.connect() as connection:
        status, detail_text = connection.execute(
            "SELECT status, error_detail FROM imports ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert status == "failed"
    assert str(ErrorCode.ENCRYPTED_PASSWORD_REQUIRED) in str(detail_text)

    book.put(SecretIn(key="pdf:fixed", value=BOC_PASSWORD))
    second = _pull(repo, monkeypatch, [_boc_mail()])
    assert second.result.files_imported == 1
    assert "90001" in _processed_uids()
    with db.connect() as connection:
        assert int(connection.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]) == 14


def test_pull_auto_cracks_boc_pdf_when_candidates_exhausted(repo, monkeypatch) -> None:
    """中行 PDF 口令候选全错时自动恢复、保存口令并成功入库。"""
    seen: list[int] = []

    def fake_crack(path: Path, max_seconds: int) -> str:
        seen.append(max_seconds)
        return BOC_PASSWORD

    monkeypatch.setattr(channels, "_crack_pdf_password", fake_crack)
    book = SecretBook(repo)
    book.put(SecretIn(key="pdf:only_wrong", value="000000"))

    outcome = _pull(repo, monkeypatch, [_boc_mail()])
    assert outcome.code == 0
    assert outcome.result.files_imported == 1
    assert seen and seen[0] > 0
    assert any(entry.get("status") == "pdf_crack_success" for entry in _pull_detail())
    assert any(
        item.key.startswith("pdf:中行流水-auto-") for item in SecretBook(repo).list_items()
    )
    assert "90001" in _processed_uids()


def test_pull_skips_uid_already_processed(repo, monkeypatch) -> None:
    """成功入库后第二轮按 UID 幂等跳过，不会重复写交易行。"""
    SecretBook(repo).put(SecretIn(key="pdf:bank", value=BOC_PASSWORD))
    assert _pull(repo, monkeypatch, [_boc_mail()]).result.files_imported == 1
    second = _pull(repo, monkeypatch, [_boc_mail()])
    assert second.result.files_found == 0
    assert second.result.files_imported == 0
    with db.connect() as connection:
        assert int(connection.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]) == 14


def test_pull_imports_pdf_even_when_same_mail_has_blocked_zip(repo, monkeypatch) -> None:
    """同封邮件既有能解析的 PDF 又有解不开的 ZIP：ZIP 记已处理，PDF 必须照常入库。"""
    SecretBook(repo).put(SecretIn(key="pdf:bank", value=BOC_PASSWORD))
    blocked_zip = (FIXTURES_DIR / "encrypted_bills.zip").read_bytes()
    message = MailMessage(
        uid="90002",
        sender="中国银行 <ibank@bank-of-china.com>",
        subject="中国银行交易流水",
        attachments=[
            (OPAQUE_NAME, BOC_ENCRYPTED_PDF.read_bytes()),
            ("locked_bills.zip", blocked_zip),
        ],
    )
    outcome = _pull(repo, monkeypatch, [message])
    assert outcome.result.files_found == 2
    assert outcome.result.files_imported == 1
    with db.connect() as connection:
        assert int(
            connection.execute(
                "SELECT COUNT(*) FROM transactions WHERE source = 'boc'"
            ).fetchone()[0]
        ) == 14
    assert "90002" in _processed_uids(), "zip_blocked 的既有语义：仍记为已处理"
    statuses = {entry.get("status") for entry in _pull_detail()}
    assert "password_required" in statuses


# ---------------------------------------------------------------------------
# 5. 老库迁移：v2 的 source 约束必须放行 boc（且此后不再需要迁库）
# ---------------------------------------------------------------------------
_LEGACY_SOURCE_CHECK: str = "CHECK (source IN ('wechat','alipay','cmb','ocr','manual'))"


def _legacy_v2_ddl() -> str:
    """把当前 DDL 还原成 v2 形态：三张表的 source 列重新带上旧的枚举 CHECK。"""
    pattern = re.compile(r"(source\s+TEXT\s+NOT NULL(?: DEFAULT 'ocr')?)\s*,", re.IGNORECASE)
    legacy, count = pattern.subn(
        lambda match: f"{match.group(1)} {_LEGACY_SOURCE_CHECK},", db.DDL
    )
    assert count == 3, f"应只命中 raw_transactions / transactions / ocr_candidates，实际 {count}"
    return legacy


def test_schema_v2_migrates_to_v3_and_accepts_boc(tmp_path: Path) -> None:
    """用 v2 的 DDL 造老库，迁移到 v3 后 `source='boc'` 可插、数据与视图不丢。"""
    old_ddl = _legacy_v2_ddl()
    assert old_ddl.count(_LEGACY_SOURCE_CHECK) == 3
    db_file = tmp_path / "legacy.db"
    connection = db.connect(db_file)
    try:
        connection.executescript(old_ddl)
        connection.execute("PRAGMA user_version = 2")
        connection.execute(
            "INSERT INTO imports (channel, file_name, file_hash, status, created_at) "
            "VALUES ('file', 'old.csv', 'hash-old', 'success', '2026-01-01T00:00:00+08:00')"
        )
        connection.execute(
            "INSERT INTO raw_transactions (import_id, source, source_row_no, created_at) "
            "VALUES (1, 'cmb', 1, '2026-01-01T00:00:00+08:00')"
        )
        connection.execute(
            "INSERT INTO transactions (raw_id, import_id, occurred_at, occurred_ts, occurred_date, "
            "amount_cent, direction, source, created_at, updated_at) "
            "VALUES (1, 1, '2026-01-01T10:00:00+08:00', 1767232800, '2026-01-01', 100, 'expense', "
            "'cmb', 'x', 'x')"
        )
        connection.execute(
            "INSERT INTO ocr_jobs (file_name, created_at) VALUES ('j.png', 'x')"
        )
        connection.execute(
            "INSERT INTO ocr_candidates (job_id, row_no, created_at) VALUES (1, 1, 'x')"
        )
        with pytest.raises(Exception):
            connection.execute(
                "INSERT INTO raw_transactions (import_id, source, source_row_no, created_at) "
                "VALUES (1, 'boc', 2, 'x')"
            )

        assert db.migrate(connection) == db.SCHEMA_VERSION == 3

        connection.execute(
            "INSERT INTO raw_transactions (import_id, source, source_row_no, created_at) "
            "VALUES (1, 'boc', 2, 'x')"
        )
        connection.execute(
            "INSERT INTO transactions (raw_id, import_id, occurred_at, occurred_ts, occurred_date, "
            "amount_cent, direction, source, created_at, updated_at) "
            "VALUES (2, 1, '2026-01-02T10:00:00+08:00', 1767300000, '2026-01-02', 200, 'expense', "
            "'boc', 'x', 'x')"
        )
        connection.execute(
            "INSERT INTO ocr_candidates (job_id, row_no, source, created_at) VALUES (1, 2, 'boc', 'x')"
        )
        assert int(connection.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]) == 2
        assert int(connection.execute("SELECT COUNT(*) FROM raw_transactions").fetchone()[0]) == 2
        assert int(
            connection.execute("SELECT COUNT(*) FROM v_effective_transactions").fetchone()[0]
        ) == 2
        # 约束下放到应用层：三张表都不再写 CHECK (source IN ...)，
        # 以后加工行 / 建行（如 'icbc'）只需改 schemas.SOURCE_VALUES，不必再迁库。
        for table in ("transactions", "raw_transactions", "ocr_candidates"):
            ddl = str(
                connection.execute(
                    "SELECT sql FROM sqlite_master WHERE name = ?", (table,)
                ).fetchone()[0]
            )
            assert "check (source" not in ddl.lower(), f"{table} 仍残留 source CHECK"
        connection.execute(
            "INSERT INTO raw_transactions (import_id, source, source_row_no, created_at) "
            "VALUES (1, 'icbc', 3, 'x')"
        )
        # ocr_candidates.source 的 DEFAULT 'ocr' 必须原样保留
        default_row = connection.execute(
            "INSERT INTO ocr_candidates (job_id, row_no, created_at) VALUES (1, 3, 'x')"
        )
        assert (
            connection.execute(
                "SELECT source FROM ocr_candidates WHERE id = ?", (int(default_row.lastrowid),)
            ).fetchone()[0]
            == "ocr"
        )
        # 迁移幂等：再跑一次不重建、不丢数据
        assert db.migrate(connection) == 3
        assert int(connection.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]) == 2
    finally:
        connection.close()
    assert (tmp_path / "legacy.db.v3.bak").is_file(), "迁移前必须留一份热备"


# ---------------------------------------------------------------------------
# 6. 附件名完全无关键字（真实邮件形态）：加密 PDF 仍要报 2004，不能退化成 2002
# ---------------------------------------------------------------------------
def test_opaque_name_encrypted_pdf_still_reports_2004(tmp_path: Path) -> None:
    """附件名是随机码、又没传来源 hint 时，错误码必须仍是「需要口令」（2004）。

    这是用户主诉的真实形态：`KA021e...pdf` 里没有一个来源关键字，加密后连正文
    也抽不到。若这里退化成 2002「无法识别来源」，用户会被引向"改文件名"这条
    死路，而且邮箱链路只对 2004 换下一条 ``pdf:*`` 候选重试，2002 会让
    正确口令永远用不上。
    """
    opaque = tmp_path / "KA021e4760576b9726b0001.pdf"
    opaque.write_bytes(BOC_ENCRYPTED_PDF.read_bytes())

    for context in (None, ParseContext(pdf_password="000000")):
        with pytest.raises(ParseError) as error:
            parse_file(opaque, context)
        assert error.value.code == int(ErrorCode.ENCRYPTED_PASSWORD_REQUIRED), (
            context,
            error.value.reason,
        )

    result = parse_file(opaque, ParseContext(pdf_password=BOC_PASSWORD))
    assert result.source == "boc"
    assert len(result.rows) == len(_labels()["rows"])


def test_plain_unrecognized_pdf_keeps_2002(tmp_path: Path) -> None:
    """反向保护：明文（或损坏）的无特征 PDF 不能被误判成「需要口令」。"""
    plain = tmp_path / "KA021e4760576b9726b0001.pdf"
    plain.write_bytes(
        b"%PDF-1.4\n"
        b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
        b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
        b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]"
        b"/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>endobj\n"
        b"4 0 obj<</Length 44>>stream\n"
        b"BT /F1 12 Tf 20 100 Td (Hello World Docs) Tj ET\n"
        b"endstream endobj\n"
        b"5 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj\n"
        b"trailer<</Root 1 0 R>>\n%%EOF\n"
    )
    with pytest.raises(ParseError) as error:
        parse_file(plain)
    assert error.value.code == int(ErrorCode.PARSE_FAILED)



def test_pull_retries_password_when_sender_gives_no_hint(repo, monkeypatch) -> None:
    """发件人 / 主题 / 附件名都认不出来时，多候选口令仍必须靠 2004 逐个换到成功。

    回归点：导入管线曾经内联复刻过一遍来源识别（detect_source + get_parser），
    绕过了 `parse_file`。于是"加密 PDF 报 2004"只在直接调 parse_file 时成立，
    真实拉取链路拿到的是 2002，`_import_with_passwords` 只对 2004 换候选，
    结果就是密码本里明明有正确口令却永远用不上。
    """
    book = SecretBook(repo)
    book.put(SecretIn(key="pdf:aaa_wrong", value="111111"))
    book.put(SecretIn(key="pdf:zzz_bank", value=BOC_PASSWORD))
    # 转发 / 陌生发件人：hint 推断不出任何来源
    assert infer_source_hint("bills@unknown.invalid", "月度账单", [OPAQUE_NAME]) == ""

    message = MailMessage(
        uid="90100",
        sender="bills@unknown.invalid",
        subject="月度账单",
        attachments=[(OPAQUE_NAME, BOC_ENCRYPTED_PDF.read_bytes())],
    )
    outcome = _pull(repo, monkeypatch, [message])
    assert outcome.result.files_imported == 1, [e for e in _pull_detail()]
    with db.connect() as connection:
        assert int(connection.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]) == len(
            _labels()["rows"]
        )
        assert [
            row[0] for row in connection.execute("SELECT DISTINCT source FROM transactions")
        ] == ["boc"]
    assert "90100" in _processed_uids()
    used = [entry for entry in _pull_detail() if "pdf_passwords_used" in entry]
    assert used and used[0]["pdf_passwords_used"] == 2


# ---------------------------------------------------------------------------
# 7. 真实样本哨兵：方向总量漂移必须能被测试抓到
# ---------------------------------------------------------------------------
@pytest.mark.skipif(
    not os.environ.get(BOC_SAMPLE_ENV),
    reason=f"真实流水样本不入库；设置 {BOC_SAMPLE_ENV}=<pdf 路径> 后才会跑",
)
def test_real_boc_sample_direction_totals() -> None:
    """真实流水样本的方向分布与三个合计必须稳定（夹具覆盖不到的口径漂移）。

    夹具只有 14 行、且是我自己造的形态；真实流水里「工资挂在跨行转账下」
    「本人账户互转」「充值到支付宝」这些坑只有全量样本才暴露得出来。
    **任何一次方向口径改动都必须让本用例与 `deploy-out/verify_boc_direction.py`
    同步更新**，否则说明漂移未经确认。
    """
    sample = Path(os.environ[BOC_SAMPLE_ENV])
    if not sample.exists():
        pytest.skip(f"样本不存在：{sample}")
    result = parse_file(
        sample,
        ParseContext(source_hint="boc", pdf_password=os.environ.get(BOC_SAMPLE_PASSWORD_ENV, "")),
    )
    assert result.source == "boc"
    assert result.warnings == [], [w.model_dump() for w in result.warnings]

    counts: dict[str, int] = {"income": 0, "expense": 0, "neutral": 0}
    sums: dict[str, int] = {"income": 0, "expense": 0, "neutral": 0}
    for row in result.rows:
        counts[row.direction] = counts.get(row.direction, 0) + 1
        sums[row.direction] = sums.get(row.direction, 0) + row.amount_cent

    # 25/109/45 为 1951f12「本人账户互转正数转入改判 neutral」后的真实分布；
    # 支付账户提现回卡规则不改变该样本（样本里的支付宝/财付通行均为负数）。
    assert counts == {"income": 25, "expense": 109, "neutral": 45}, counts
    assert sums["income"] == 8903559, sums
    assert sums["expense"] == 1765161, sums
    assert sums["neutral"] == 8050052, sums
    assert sum(sums.values()) == 18718772, sums

    # 本人账户互转 / 充值到渠道：金额最大的几笔必须是 neutral/转账
    money_movement = {
        (row.occurred_date, row.amount_cent)
        for row in result.rows
        if (row.direction, row.category) == ("neutral", "转账")
    }
    for expected in (
        ("2026-02-21", 1000000),
        ("2026-01-22", 500000),
        ("2026-10-21", 400000),
        ("2026-07-17", 380000),
        ("2025-11-27", 198829),
        ("2025-11-21", 6000),
    ):
        assert expected in money_movement, f"{expected} 应归 neutral/转账"

    # 真实消费不能被顺手吞进 neutral
    still_expense = {
        (row.occurred_date, row.amount_cent) for row in result.rows if row.direction == "expense"
    }
    for expected in (("2026-11-13", 160), ("2026-10-20", 121447)):
        assert expected in still_expense, f"{expected} 必须仍是 expense"


def test_boc_person_name_is_not_a_neutral_trigger() -> None:
    """反向断言（方向级）：「对方是 2~4 字人名」本身绝不能判中性。

    转给朋友（示例丁这类具体人名）如果是**消费**语义，必须留在 ``expense``；
    只有 ①负数 + 对方 == 持卡人本人，或 ②对方整串等于支付渠道，才允许 ``neutral``。
    上一层的 ``test_boc_holder_name_extraction_and_scoped_rewrite`` 只断言了
    "别人的姓名不触发**改写**"，如果将来有人加一条"人名 -> 中性"的规则，那里
    依然会绿，所以这里从 ``classify_direction`` 直接锁方向。

    例外（口径已定稿）：交易类型本身是「转账 / 跨行转账」时命中既有的
    ``BANK_MOVEMENT_KEYWORDS`` → ``neutral/转账``，这条与微信/支付宝账单里
    "转账不计收支"的全局口径一致。触发词是**类型**而不是人名，见下方单独断言。
    """
    from app.parsers.common import classify_direction

    for type_text, title, merchant in (
        ("无卡支付", "", "示例丁"),
        ("网上快捷支付", "", "示例丁"),
        ("网上快捷支付", "消费", "示例丁"),
    ):
        direction, category, _ = classify_direction(
            "", type_text, title, merchant,
            amount_raw="-1.60", bank_statement_symbol=True,
        )
        assert direction == "expense", (type_text, title, merchant, direction, category)

    # 「跨行转账」是类型词命中白名单，本身不是人名触发：同一个人名换成「无卡支付」就是 expense
    direction, category, _ = classify_direction(
        "", "跨行转账", "", "示例丁",
        amount_raw="-1.60", bank_statement_symbol=True,
    )
    assert (direction, category) == ("neutral", "转账")

    # 对照：对方整串就是支付渠道 -> 允许中性（证明上面的断言不是"恒 expense"）
    direction, category, _ = classify_direction(
        "", "网上快捷支付", "支付宝", "支付宝",
        amount_raw="-15.30", bank_statement_symbol=True,
    )
    assert (direction, category) == ("neutral", "转账")
