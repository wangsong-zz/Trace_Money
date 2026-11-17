"""月历看板：按自然日聚合的口径 / 边界 / 筛选 / API 契约回归测试。

需求：以月历形式显示每天消费多少元，点开当天能看到逐笔明细。格子上的金额
必须与当日明细、总览看板**完全同源**：唯一查询 ``v_effective_transactions``，
整数分求和，neutral 与 merged 非代表行排除，且被请求的月份边界严格收紧。

覆盖：
* 单日收支 / 净额 / 笔数、月度汇总、单日峰值、并列日期取较早者；
* 与 ``StatsOverview``（同区间）及 ``TransactionService.list``（同日）金额与笔数一致；
* 大小月 / 闰年 2 月 / 空月 / 月外数据不混入；
* 统一筛选（来源 / 方向 / 日期区间求交）与明细同口径；
* ``GET /api/stats/calendar`` 的响应结构与非法 month 的 1001。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from app import config
from app.db import Repository
from app.schemas import TransactionQuery
from app.services import StatsService, TransactionService

TZ = timezone(timedelta(hours=8))


def seed(repo: Repository) -> dict[str, int]:
    """构造跨月、含收入 / 中性 / 已合并 / 已删除 / 闰日的交易样本。"""
    stamp = config.now_iso()
    tag = uuid.uuid4().hex[:8]
    ids: dict[str, int] = {}
    row_no = 0

    with repo.transaction() as conn:
        cursor = conn.execute(
            "INSERT INTO imports (channel, file_name, file_hash, file_size, status, "
            "total_rows, inserted_rows, created_at) "
            "VALUES ('manual', ?, ?, 0, 'success', 0, 0, ?)",
            (f"cal-{tag}.csv", tag, stamp),
        )
        import_id = int(cursor.lastrowid)

        def add(
            key: str, day: str, amount_cent: int, direction: str = "expense",
            source: str = "alipay", category: str = "其他", deleted: int = 0,
        ) -> int:
            nonlocal row_no
            row_no += 1
            serial = f"CAL-{tag}-{key}"
            moment = datetime.strptime(day, "%Y-%m-%d").replace(hour=12, minute=0, tzinfo=TZ)
            iso = moment.isoformat(timespec="seconds")
            raw = conn.execute(
                "INSERT INTO raw_transactions (import_id, source, source_row_no, raw_serial_no, "
                "occurred_at_raw, original_amount_signed, original_direction, raw_payload, "
                "created_at, is_revoked) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (
                    import_id, source, row_no, serial, day,
                    f"{Decimal(amount_cent) / Decimal(100):.2f}", direction,
                    json.dumps({"calendar_seed": True}), stamp,
                ),
            )
            txn = conn.execute(
                "INSERT INTO transactions (raw_id, import_id, occurred_at, occurred_ts, "
                "occurred_date, amount_cent, direction, merchant, title, source, payment_method, "
                "raw_serial_no, category, category_manual, note, duplicate_group_id, is_deleted, "
                "is_revoked, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, '消费', ?, '', ?, ?, 0, '', NULL, ?, 0, ?, ?)",
                (
                    int(raw.lastrowid), import_id, iso, int(moment.timestamp()), day,
                    amount_cent, direction, f"商户-{key}", source, serial, category,
                    deleted, stamp, stamp,
                ),
            )
            ids[key] = int(txn.lastrowid)
            return ids[key]

        # 10-01：支出 212.00 + 收入 50.00 + 中性 1000.00（不计入）
        add("d01_exp", "2026-10-01", 21200, category="餐饮")
        add("d01_inc", "2026-10-01", 5000, direction="income", source="wechat", category="收入")
        add("d01_neutral", "2026-10-01", 100000, direction="neutral", category="转账")
        # 10-02：两笔支出 10.00 + 20.00
        add("d02_a", "2026-10-02", 1000, category="交通")
        add("d02_b", "2026-10-02", 2000, source="wechat", category="餐饮")
        # 10-03：merged 组两条 40.00，视图只保留代表行
        rep = add("d03_rep", "2026-10-03", 4000, category="购物")
        other = add("d03_other", "2026-10-03", 4000, source="wechat", category="购物")
        group = conn.execute(
            "INSERT INTO duplicate_groups (status, score, reasons, representative_txn_id, "
            "member_count, created_at, updated_at, decided_by) "
            "VALUES ('merged', 0, '[]', ?, 2, ?, ?, 'user')",
            (rep, stamp, stamp),
        )
        group_id = int(group.lastrowid)
        for txn_id in (rep, other):
            conn.execute(
                "INSERT INTO duplicate_group_members (group_id, txn_id, role, score, created_at) "
                "VALUES (?, ?, 'member', 0, ?)", (group_id, txn_id, stamp),
            )
        # 10-05 软删除（不计入）、10-31 小月末尾
        add("d05_deleted", "2026-10-05", 99999, deleted=1)
        add("d31", "2026-10-31", 999, source="cmb", category="购物")
        # 月外：9 月末、11 月初；以及闰年 2028-02-29
        add("sep30", "2026-09-30", 7000)
        add("nov01", "2026-11-01", 3000, source="wechat")
        add("leap", "2028-02-29", 1234, category="购物")
    return ids


def test_calendar_day_aggregation_and_caliber(repo: Repository) -> None:
    """每日格子金额 / 笔数与总览、逐笔明细完全同源。"""
    seed(repo)
    service = StatsService(repo)
    result = service.calendar("2026-10-01", "2026-10-31")

    assert result.month == "2026-10"
    assert result.start_date == "2026-10-01" and result.end_date == "2026-10-31"
    assert [day.date for day in result.days] == [
        "2026-10-01", "2026-10-02", "2026-10-03", "2026-10-31",
    ]
    first, second, third, last = result.days
    assert (first.expense, first.income, first.net) == ("212.00", "50.00", "-162.00")
    assert (first.txn_count, first.expense_count, first.income_count) == (2, 1, 1)
    assert (second.expense, second.income, second.net) == ("30.00", "0.00", "-30.00")
    assert second.txn_count == 2
    # merged 组只取代表行；软删除行也不在视图里
    assert (third.expense, third.txn_count) == ("40.00", 1)
    assert (last.expense, last.txn_count) == ("9.99", 1)
    assert result.total_expense == "291.99"
    assert result.total_income == "50.00"
    assert result.txn_count == 6
    assert result.active_days == 4
    assert (result.peak_date, result.peak_expense) == ("2026-10-01", "212.00")

    overview = service.overview(query=TransactionQuery(
        date_from="2026-10-01", date_to="2026-10-31",
    ))
    assert overview.total_expense == result.total_expense
    assert overview.total_income == result.total_income
    assert overview.txn_count == result.txn_count

    detail = TransactionService(repo)
    for day in result.days:
        listed = detail.list(TransactionQuery(
            date_from=day.date, date_to=day.date, size=50,
        ))
        assert listed["total"] == day.txn_count, day.date
        cents = sum(
            int(Decimal(str(item.amount)) * 100)
            for item in listed["items"] if item.direction == "expense"
        )
        assert f"{Decimal(cents) / Decimal(100):.2f}" == day.expense, day.date


def test_calendar_month_bounds_and_empty(repo: Repository) -> None:
    """大小月 / 闰年 2 月 / 空月 / 相邻月份互不串数据。"""
    seed(repo)
    service = StatsService(repo)

    sep = service.calendar("2026-09-01", "2026-09-30")
    assert [day.date for day in sep.days] == ["2026-09-30"]
    assert sep.total_expense == "70.00"

    nov = service.calendar("2026-11-01", "2026-11-30")
    assert [day.date for day in nov.days] == ["2026-11-01"]
    assert nov.total_expense == "30.00"

    empty = service.calendar("2026-12-01", "2026-12-31")
    assert empty.days == []
    assert (empty.total_expense, empty.total_income, empty.txn_count, empty.active_days) == (
        "0.00", "0.00", 0, 0,
    )
    assert empty.peak_date == ""

    leap = service.calendar("2028-02-01", "2028-02-29")
    assert leap.end_date == "2028-02-29"
    assert [day.date for day in leap.days] == ["2028-02-29"]
    assert leap.total_expense == "12.34"

    short = service.calendar("2027-02-01", "2027-02-28")
    assert short.end_date == "2027-02-28" and short.days == []


def test_calendar_filters_match_transactions(repo: Repository) -> None:
    """来源 / 方向 / 日期区间求交，口径与明细筛选一致。"""
    seed(repo)
    service = StatsService(repo)

    ali = service.calendar(
        "2026-10-01", "2026-10-31", TransactionQuery(sources=["alipay"]),
    )
    assert ali.total_expense == "262.00"       # 212 + 10 + 40
    assert ali.total_income == "0.00"          # 收入来自 wechat
    assert ali.txn_count == 3

    income = service.calendar(
        "2026-10-01", "2026-10-31", TransactionQuery(directions=["income"]),
    )
    assert income.total_income == "50.00"
    assert income.total_expense == "0.00"
    assert income.peak_date == ""

    narrowed = service.calendar(
        "2026-10-01", "2026-10-31", TransactionQuery(date_from="2026-10-15"),
    )
    assert [day.date for day in narrowed.days] == ["2026-10-31"]
    assert narrowed.total_expense == "9.99"

    clipped = service.calendar(
        "2026-10-01", "2026-10-31", TransactionQuery(date_to="2026-10-02"),
    )
    assert [day.date for day in clipped.days] == ["2026-10-01", "2026-10-02"]

    outside = service.calendar(
        "2026-10-01", "2026-10-31",
        TransactionQuery(date_from="2026-09-01", date_to="2026-09-30"),
    )
    assert outside.days == [] and outside.total_expense == "0.00"


def test_calendar_api_contract(repo: Repository, client) -> None:  # type: ignore[no-untyped-def]
    """REST 契约：month 必填、格式与月份合法性、闰年边界、筛选透传。"""
    seed(repo)

    payload = client.get("/api/stats/calendar?month=2026-10").json()
    assert payload["code"] == 0
    data = payload["data"]
    assert data["month"] == "2026-10"
    assert data["start_date"] == "2026-10-01" and data["end_date"] == "2026-10-31"
    assert data["total_expense"] == "291.99"
    assert len(data["days"]) == 4

    filtered = client.get("/api/stats/calendar?month=2026-10&directions=income").json()
    assert filtered["code"] == 0
    assert filtered["data"]["total_income"] == "50.00"
    assert filtered["data"]["total_expense"] == "0.00"

    leap = client.get("/api/stats/calendar?month=2028-02").json()
    assert leap["data"]["end_date"] == "2028-02-29"
    assert leap["data"]["total_expense"] == "12.34"

    for bad in ("2026-13", "2026-1", "2026/10", "abcd", "", "0000-01", "2026-00"):
        response = client.get(f"/api/stats/calendar?month={bad}").json()
        assert response["code"] == 1001, bad
    missing = client.get("/api/stats/calendar").json()
    assert missing["code"] in (1001, 422)
