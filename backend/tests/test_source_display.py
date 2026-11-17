"""「显示来源」回归测试。

需求：银行侧（boc / cmb）商户名带「支付宝」「财付通」前缀的渠道镜像，
在界面来源处归到支付宝 / 微信，忽略中国银行与招商银行；
**底层 transactions.source 必须保持不变**（它是 ``(source, raw_serial_no)``
导入幂等键与重复检测跨来源证据的组成部分）。
映射按商户名前缀判定，**不要求已进入重复组**：重复检测对商户名差异大的
渠道镜像会漏判，若绑定重复组会让用户仍看到大量「中国银行 / 招商银行」。

覆盖：
* 重复组内 / 组外 + 带「支付宝-」前缀 → 显示 alipay；「财付通-」前缀 → wechat；
* 无渠道前缀、非银行来源 → 显示原来源；
* 明细列表 / 单条详情 / 看板来源占比 / 渠道筛选 / CSV 导出 五处口径一致；
* 底层 transactions.source 与 raw_transactions.source 全程零改动；
* 计算列只读，不改变合并组状态与交易金额。
"""

from __future__ import annotations

import csv
import io
import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from app import config
from app.db import Repository
from app.schemas import TransactionOut, TransactionQuery
from app.services import (
    ExportService,
    StatsService,
    TransactionService,
    source_display_expr,
)

BASE = datetime(2026, 6, 1, 9, 30, 0, tzinfo=timezone(timedelta(hours=8)))
ISO = BASE.isoformat(timespec="seconds")
TS = int(BASE.timestamp())
DATE = BASE.strftime("%Y-%m-%d")


def seed(repo: Repository) -> dict[str, int]:
    """构造两组「渠道明细 + 银行侧镜像」重复组，外加三条独立记录。"""
    stamp = config.now_iso()
    tag = uuid.uuid4().hex[:8]
    ids: dict[str, int] = {}
    imports: dict[str, int] = {}
    row_no = 0

    with repo.transaction() as conn:
        def import_for(source: str) -> int:
            if source not in imports:
                cursor = conn.execute(
                    "INSERT INTO imports (channel, file_name, file_hash, file_size, status, "
                    "total_rows, inserted_rows, created_at) "
                    "VALUES ('manual', ?, ?, 0, 'success', 0, 0, ?)",
                    (f"sd-{source}-{tag}.csv", f"{tag}-{source}", stamp),
                )
                imports[source] = int(cursor.lastrowid)
            return imports[source]

        def add(
            key: str, source: str, merchant: str, amount_cent: int,
            category: str = "其他",
        ) -> int:
            nonlocal row_no
            row_no += 1
            serial = f"SD-{tag}-{key}"
            import_id = import_for(source)
            raw = conn.execute(
                "INSERT INTO raw_transactions (import_id, source, source_row_no, raw_serial_no, "
                "occurred_at_raw, original_amount_signed, original_direction, raw_payload, "
                "created_at, is_revoked) VALUES (?, ?, ?, ?, ?, ?, 'expense', ?, ?, 0)",
                (
                    import_id, source, row_no, serial, DATE,
                    f"{Decimal(amount_cent) / Decimal(100):.2f}",
                    json.dumps({"source_display_seed": True}), stamp,
                ),
            )
            txn = conn.execute(
                "INSERT INTO transactions (raw_id, import_id, occurred_at, occurred_ts, "
                "occurred_date, amount_cent, direction, merchant, title, source, payment_method, "
                "raw_serial_no, category, category_manual, note, duplicate_group_id, is_deleted, "
                "is_revoked, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'expense', ?, '消费', ?, '', ?, ?, 0, '', NULL, 0, 0, ?, ?)",
                (
                    int(raw.lastrowid), import_id, ISO, TS, DATE, amount_cent,
                    merchant, source, serial, category, stamp, stamp,
                ),
            )
            ids[key] = int(txn.lastrowid)
            return ids[key]

        # 组 1：支付宝明细 + 招行侧「支付宝-」镜像（代表行为银行侧）
        add("ali_origin", "alipay", "示例美发沙龙", 2500)
        add("ali_bank", "cmb", "支付宝-示例美发沙龙", 2500)
        # 组 2：微信明细 + 招行侧「财付通-」镜像
        add("wx_origin", "wechat", "示例科技集团股份有限公司", 6000)
        add("wx_bank", "cmb", "财付通-示例科技集团股份有限公司", 6000)
        # 组 3：中行侧「支付宝-」镜像（split 组，仍算「处于重复账单」）
        add("boc_origin", "alipay", "巷口便利店", 1200)
        add("boc_bank", "boc", "支付宝-巷口便利店", 1200)
        # 独立记录：不在重复组但带前缀（模拟重复检测漏判的渠道镜像）/
        # 无前缀 / 非银行来源
        add("solo_prefixed", "cmb", "支付宝-独立小店", 3000)
        add("solo_plain", "boc", "普通商户", 1000)
        add("solo_alipay", "alipay", "独立线上店", 1000)

        groups = [
            ("merged", [ids["ali_origin"], ids["ali_bank"]], ids["ali_bank"]),
            ("merged", [ids["wx_origin"], ids["wx_bank"]], ids["wx_bank"]),
            ("split", [ids["boc_origin"], ids["boc_bank"]], None),
        ]
        for status, member_ids, representative in groups:
            cursor = conn.execute(
                "INSERT INTO duplicate_groups (status, score, reasons, representative_txn_id, "
                "member_count, created_at, updated_at, decided_by) "
                "VALUES (?, 0, '[]', ?, ?, ?, ?, 'user')",
                (status, representative, len(member_ids), stamp, stamp),
            )
            group_id = int(cursor.lastrowid)
            for txn_id in member_ids:
                conn.execute(
                    "INSERT INTO duplicate_group_members (group_id, txn_id, role, score, created_at) "
                    "VALUES (?, ?, ?, 0, ?)",
                    (
                        group_id, txn_id,
                        "representative" if txn_id == representative else "member", stamp,
                    ),
                )
    return ids


def by_id(items: list[TransactionOut], txn_id: int) -> TransactionOut:
    return next(item for item in items if item.id == txn_id)


def test_list_returns_display_source_without_touching_stored_source(repo: Repository) -> None:
    ids = seed(repo)
    service = TransactionService(repo)
    items = service.list(TransactionQuery(size=100))["items"]

    # 代表行（银行侧）显示渠道来源，底层 source 仍是 cmb / boc
    for key, expected in (("ali_bank", "alipay"), ("wx_bank", "wechat"), ("boc_bank", "alipay")):
        item = by_id(items, ids[key])
        assert item.source_display == expected, key
        assert item.source in ("cmb", "boc"), key

    # 独立记录：带前缀的银行侧仍归到支付宝，其余保持原来源
    for key, display, stored in (
        ("solo_prefixed", "alipay", "cmb"),
        ("solo_plain", "boc", "boc"),
        ("solo_alipay", "alipay", "alipay"),
    ):
        item = by_id(items, ids[key])
        assert item.source_display == display, key
        assert item.source == stored, key

    # 底层表零改动
    stored = {row["id"]: row["source"] for row in repo.query("SELECT id, source FROM transactions")}
    assert stored[ids["ali_bank"]] == "cmb"
    assert stored[ids["wx_bank"]] == "cmb"
    assert stored[ids["boc_bank"]] == "boc"
    assert repo.query(
        "SELECT source FROM raw_transactions WHERE id = "
        "(SELECT raw_id FROM transactions WHERE id = ?)", (ids["ali_bank"],)
    )[0]["source"] == "cmb"


def test_get_and_fallback_path_both_expose_display_source(repo: Repository) -> None:
    ids = seed(repo)
    service = TransactionService(repo)
    assert service.get(ids["ali_bank"]).source_display == "alipay"
    assert service.get(ids["ali_bank"]).source == "cmb"
    assert service.get(ids["solo_prefixed"]).source_display == "alipay"

    # 软删除行不在视图内，get() 回退到 transactions 表；别名 t 的表达式仍可用
    with repo.transaction() as conn:
        conn.execute("UPDATE transactions SET is_deleted = 1 WHERE id = ?", (ids["solo_plain"],))
    assert service.get(ids["solo_plain"]).source_display == "boc"


def test_by_source_aggregates_on_display_source(repo: Repository) -> None:
    seed(repo)
    slices = {row.source: row for row in StatsService(repo).by_source()}
    # 带前缀的银行侧镜像（含未成组的独立行）全部归到渠道，cmb 切片清空
    assert slices.get("cmb") is None or slices["cmb"].count == 0
    assert slices["boc"].count == 1          # 仅无前缀的「普通商户」
    assert slices["alipay"].count == 5
    assert slices["wechat"].count == 1
    # 金额只是重新归组，总和不变
    # 视图内共 7 行：两个 merged 组各保留 1 条代表行、split 组 2 条、独立 3 条
    assert sum(row.count for row in slices.values()) == 7


def test_channel_filter_uses_display_source(repo: Repository) -> None:
    ids = seed(repo)
    service = TransactionService(repo)

    ali = service.list(TransactionQuery(sources=["alipay"], size=100))["items"]
    ali_ids = {item.id for item in ali}
    assert ids["ali_bank"] in ali_ids       # 底层 cmb，但显示 alipay
    assert ids["solo_alipay"] in ali_ids
    assert ids["solo_prefixed"] in ali_ids  # 未成组，但带前缀 → 同样归到 alipay

    cmb = service.list(TransactionQuery(sources=["cmb"], size=100))["items"]
    assert not cmb                          # 没有任何行再显示 cmb
    boc = service.list(TransactionQuery(sources=["boc"], size=100))["items"]
    boc_ids = {item.id for item in boc}
    assert ids["solo_plain"] in boc_ids
    assert ids["boc_bank"] not in boc_ids   # 已归到支付宝


def test_csv_export_uses_display_source(repo: Repository) -> None:
    seed(repo)
    raw = ExportService(repo).build_csv().decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(raw)))
    header, body = rows[0], rows[1:]
    source_col = header.index("来源渠道")
    for merchant, expected in (
        ("支付宝-示例美发沙龙", "alipay"),
        ("财付通-示例科技集团股份有限公司", "wechat"),
        ("支付宝-独立小店", "alipay"),
    ):
        line = next(row for row in body if row[3] == merchant)
        assert line[source_col] == expected, merchant


def test_display_expr_is_alias_safe_and_read_only(repo: Repository) -> None:
    ids = seed(repo)
    expr_default = source_display_expr()
    expr_other = source_display_expr("t")
    assert expr_default.startswith("CASE WHEN v.source")
    assert expr_other.startswith("CASE WHEN t.source")
    # 表达式可在回退表 transactions 上直接执行，且不产生任何写操作
    rows = repo.query(
        f"SELECT t.id, {expr_other} AS shown FROM transactions t WHERE t.id = ?",
        (ids["ali_bank"],),
    )
    assert rows[0]["shown"] == "alipay"
    # 组合并状态 / 交易金额均未被改动
    assert repo.query("SELECT COUNT(*) n FROM duplicate_groups")[0]["n"] == 3
    assert repo.query("SELECT SUM(amount_cent) s FROM transactions")[0]["s"] == sum(
        [2500, 2500, 6000, 6000, 1200, 1200, 3000, 1000, 1000]
    )
