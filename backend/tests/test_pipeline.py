"""T03 / T04 流水线自测：去重 G1~G7、C1~C6、Q7、统计口径 D1/D2/D4。

覆盖：
* §3.4.1 七条硬门槛与 §3.4.3 五项 ``w_*`` 打分 / ``same_source_penalty``；
* 分桶 SQL 命中 ``idx_txn_bucket``（EXPLAIN QUERY PLAN）；
* C3/C5：merge 只计 1 笔、undo 恢复 N 笔，且**交易行/原始行逐字段零变化**；
* C6：scan / merge / undo 三时点全表逐字段与初始入库态一致 + grep 断言；
* D1/D2/D4：看板与导出 CSV 口径一致、分类占比合计 1、UTF-8 BOM、0.01 边界；
* T03/T04 全部新增 REST 端点的端到端验证。
"""

from __future__ import annotations

import csv
import io
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from app import config, db
from app.duplicate import (
    BUCKET_SQL_FULL,
    DEFAULT_WEIGHTS,
    AuditService,
    DetectionParams,
    DuplicateDetector,
    DuplicateGroupService,
    MergeService,
)
from app.schemas import ScanRequest, TransactionQuery
from app.services import ExportService, StatsService, TransactionService

DUPLICATE_SOURCE: Path = Path(__file__).resolve().parents[1] / "app" / "duplicate.py"


def _ts(day: int, hour: int = 12) -> int:
    """构造 UTC+8 的 epoch 秒（2025-01-day hour:00:00）。"""
    moment = datetime(2025, 1, day, hour, 0, 0, tzinfo=timezone(timedelta(hours=8)))
    return int(moment.timestamp())


def _date(day: int) -> str:
    """构造 YYYY-MM-DD。"""
    return f"2025-01-{day:02d}"


def _iso(day: int, hour: int = 12) -> str:
    """构造 UTC+8 ISO 字符串。"""
    return f"{_date(day)} {hour:02d}:00:00+08:00"


def _snapshot(repo: Any) -> dict[str, list[dict[str, Any]]]:
    """读取两张业务表的全表逐字段快照（按 id 排序）。"""
    return {
        "transactions": repo.query("SELECT * FROM transactions ORDER BY id ASC"),
        "raw_transactions": repo.query("SELECT * FROM raw_transactions ORDER BY id ASC"),
    }


def _assert_unchanged(repo: Any, baseline: dict[str, list[dict[str, Any]]], stage: str) -> None:
    """C6：逐字段严格相等，任何列（含 duplicate_group_id / updated_at）都不许变。"""
    current = _snapshot(repo)
    assert current == baseline, f"{stage} 时点交易行或原始行发生变化（C6 违规）"
    assert all(
        row["duplicate_group_id"] is None for row in current["transactions"]
    ), f"{stage} 时点 transactions.duplicate_group_id 被写入（应恒为 NULL）"


def _seed(repo: Any, specs: list[dict[str, Any]]) -> dict[str, int]:
    """直接落库受控合成交易，返回 key -> txn_id。

    同时写 imports / raw_transactions / transactions，保证外键与部分唯一索引成立。
    """
    stamp = config.now_iso()
    file_hash = uuid.uuid4().hex
    ids: dict[str, int] = {}
    with repo.transaction() as connection:
        import_cursor = connection.execute(
            "INSERT INTO imports (channel, file_name, file_hash, file_size, status, "
            "total_rows, inserted_rows, created_at) "
            "VALUES ('manual', ?, ?, 0, 'success', ?, ?, ?)",
            (f"pipeline-{file_hash[:8]}.csv", file_hash, len(specs), len(specs), stamp),
        )
        import_id = int(import_cursor.lastrowid)
        for index, spec in enumerate(specs, start=1):
            day = int(spec["day"])
            raw_cursor = connection.execute(
                "INSERT INTO raw_transactions (import_id, source, source_row_no, raw_serial_no, "
                "occurred_at_raw, original_amount_signed, original_direction, raw_payload, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    import_id, spec["source"], index, spec.get("serial"),
                    _iso(day), str(Decimal(int(spec["amount_cent"])) / Decimal(100)),
                    spec.get("direction", "expense"), "{}", stamp,
                ),
            )
            raw_id = int(raw_cursor.lastrowid)
            txn_cursor = connection.execute(
                "INSERT INTO transactions (raw_id, import_id, occurred_at, occurred_ts, occurred_date, "
                "amount_cent, direction, merchant, title, source, payment_method, raw_serial_no, "
                "category, category_manual, note, duplicate_group_id, is_deleted, is_revoked, "
                "created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, NULL, 0, 0, ?, ?)",
                (
                    raw_id, import_id, _iso(day), _ts(day), _date(day),
                    int(spec["amount_cent"]), spec.get("direction", "expense"),
                    spec.get("merchant", ""), spec.get("title", ""), spec["source"],
                    spec.get("method", ""), spec.get("serial"),
                    spec.get("category", "其他"), spec.get("note", ""), stamp, stamp,
                ),
            )
            ids[str(spec["key"])] = int(txn_cursor.lastrowid)
    return ids


def _candidate(
    txn_id: int, amount_cent: int, day: int, source: str, merchant: str,
    title: str = "", serial: str | None = None, method: str = "",
    direction: str = "expense",
) -> dict[str, Any]:
    """构造 ``DuplicateDetector._evaluate`` 所需的完整行字典。"""
    return {
        "id": txn_id,
        "amount_cent": amount_cent,
        "occurred_ts": _ts(day),
        "occurred_date": _date(day),
        "direction": direction,
        "is_deleted": 0,
        "is_revoked": 0,
        "raw_serial_no": serial,
        "source": source,
        "merchant": merchant,
        "title": title,
        "payment_method": method,
    }


def _params() -> DetectionParams:
    """固定参数，避免依赖 settings 表状态。"""
    return DetectionParams(
        window_days=3, threshold=0.75, same_source_penalty=0.85,
        weights=dict(DEFAULT_WEIGHTS),
    )


# ---------------------------------------------------------------------------
# 1. §3.4 打分公式与七条硬门槛（单元级）
# ---------------------------------------------------------------------------
def test_scoring_formula_and_gates() -> None:
    """C1 演算 + C2 反例 + Q7 反例 + G3/G5/G6/G7 硬门槛。"""
    detector = DuplicateDetector.__new__(DuplicateDetector)
    params = _params()
    empty: set[tuple[int, int]] = set()
    no_merged: set[int] = set()

    # C1：跨来源、Δ=3 天、文本相似 0.8、共同卡尾号 -> 0.84 >= 0.75
    wechat = _candidate(1, 3800, 1, "wechat", "ABCDE", serial="W-1", method="招行(1234)")
    cmb = _candidate(2, 3800, 4, "cmb", "ABFDE", serial="C-1", method="招行(1234)")
    edge = detector._evaluate(wechat, cmb, params, empty, no_merged)
    assert edge is not None
    assert edge.score == pytest.approx(0.84, abs=1e-6), edge.score
    assert edge.cross_source is True
    keys = {reason["key"] for reason in edge.reasons}
    assert {"amount_equal", "time_diff", "text_similarity", "cross_source"} <= keys

    # C2-1：金额不同 -> G1 淘汰
    assert detector._evaluate(
        wechat, _candidate(3, 3900, 1, "cmb", "ABCDE"), params, empty, no_merged
    ) is None
    # C2-2：时间差 4 天 > w=3 -> G2 淘汰
    assert detector._evaluate(
        wechat, _candidate(4, 3800, 5, "cmb", "ABCDE"), params, empty, no_merged
    ) is None
    # G3：neutral 不参与检测
    assert detector._evaluate(
        wechat, _candidate(5, 3800, 1, "cmb", "ABCDE", direction="income"),
        params, empty, no_merged,
    ) is None
    assert detector._evaluate(
        _candidate(6, 3800, 1, "wechat", "ABCDE", direction="neutral"),
        _candidate(7, 3800, 1, "cmb", "ABCDE", direction="neutral"),
        params, empty, no_merged,
    ) is None
    # G4：已删除 / 已回滚
    deleted = _candidate(8, 3800, 1, "cmb", "ABCDE")
    deleted["is_deleted"] = 1
    assert detector._evaluate(wechat, deleted, params, empty, no_merged) is None
    # G5：抑制对
    assert detector._evaluate(
        wechat, cmb, params, {(1, 2)}, no_merged
    ) is None
    # G5：已合并组成员
    assert detector._evaluate(wechat, cmb, params, empty, {1}) is None
    # G6：同渠道、不同且非空流水号 -> 两笔真实消费（Q7 防误判）
    assert detector._evaluate(
        _candidate(9, 3800, 1, "wechat", "ABCDE", serial="W-A"),
        _candidate(10, 3800, 1, "wechat", "ABCDE", serial="W-B"),
        params, empty, no_merged,
    ) is None
    # G7：相同非空流水号（导入阶段幂等已跳过）
    assert detector._evaluate(
        _candidate(11, 3800, 1, "wechat", "ABCDE", serial="SAME"),
        _candidate(12, 3800, 1, "cmb", "ABCDE", serial="SAME"),
        params, empty, no_merged,
    ) is None
    # Q7 反例：同源、同金额、同日、无流水号 -> 0.75 * 0.85 = 0.6375 < 0.75
    assert detector._evaluate(
        _candidate(13, 3800, 1, "wechat", "ABCDE"),
        _candidate(14, 3800, 1, "wechat", "ABCDE"),
        params, empty, no_merged,
    ) is None


def test_bucket_query_hits_composite_index(repo) -> None:
    """分桶 SQL 经 EXPLAIN QUERY PLAN 命中 idx_txn_bucket。"""
    _seed(repo, [
        {"key": "a", "source": "wechat", "day": 1, "amount_cent": 3800,
         "merchant": "ABCDE", "serial": "W-1"},
    ])
    plan = repo.query(
        "EXPLAIN QUERY PLAN " + BUCKET_SQL_FULL,
        {"amount_cent": 3800, "occurred_date": _date(1), "w": 3, "t_id": 0},
    )
    description = " ".join(str(value) for row in plan for value in row.values())
    assert "idx_txn_bucket" in description, description
    assert "bucket" in description.lower()


# ---------------------------------------------------------------------------
# 2. C1 / C2 / C6：检测成组但零交易行写入
# ---------------------------------------------------------------------------
def test_detection_creates_pending_group_without_touching_rows(repo) -> None:
    """C1 成组 + C2 不成组 + 检测阶段只读 transactions。"""
    ids = _seed(repo, [
        {"key": "pair_a", "source": "wechat", "day": 1, "amount_cent": 3800,
         "merchant": "ABCDE", "serial": "W-1", "method": "招行(1234)"},
        {"key": "pair_b", "source": "cmb", "day": 4, "amount_cent": 3800,
         "merchant": "ABFDE", "serial": "C-1", "method": "招行(1234)"},
        {"key": "diff_amount", "source": "alipay", "day": 1, "amount_cent": 3900,
         "merchant": "ABCDE", "serial": "A-1"},
        {"key": "diff_time", "source": "wechat", "day": 6, "amount_cent": 3800,
         "merchant": "ZZZZZ", "serial": "W-2"},
        {"key": "q7_a", "source": "wechat", "day": 10, "amount_cent": 3800,
         "merchant": "ABCDE", "serial": "W-A"},
        {"key": "q7_b", "source": "wechat", "day": 10, "amount_cent": 3800,
         "merchant": "ABCDE", "serial": "W-B"},
        {"key": "neutral", "source": "wechat", "day": 1, "amount_cent": 3800,
         "merchant": "ABCDE", "serial": "W-N", "direction": "neutral"},
    ])
    baseline = _snapshot(repo)
    view_before = int(repo.scalar("SELECT COUNT(*) FROM v_effective_transactions"))
    assert view_before == 6  # neutral 被视图排除

    result = DuplicateDetector(repo).scan(ScanRequest(scope="full"))
    _assert_unchanged(repo, baseline, "scan 后")
    assert result.scanned == 6  # neutral 行不参与检测（_targets 已排除）
    assert result.scanned_pairs >= 1
    assert result.new_groups == 1
    assert int(repo.scalar("SELECT COUNT(*) FROM v_effective_transactions")) == view_before

    groups = repo.query("SELECT * FROM duplicate_groups ORDER BY id")
    assert len(groups) == 1
    assert groups[0]["status"] == "pending"
    member_ids = {
        int(row["txn_id"]) for row in repo.query(
            "SELECT txn_id FROM duplicate_group_members WHERE group_id = ?",
            (int(groups[0]["id"]),),
        )
    }
    assert member_ids == {ids["pair_a"], ids["pair_b"]}
    assert int(groups[0]["representative_txn_id"]) == ids["pair_a"]  # 最早 occurred_ts

    reasons = json.loads(str(groups[0]["reasons"]))
    assert {"amount_equal", "time_diff", "text_similarity", "cross_source"} <= {
        str(item.get("key", "")) for item in reasons
    }
    # C6：pending 组不改变统计口径，且没有任何自动合并 / 自动删除路径
    assert int(repo.scalar("SELECT COUNT(*) FROM duplicate_groups WHERE status = 'merged'")) == 0
    assert int(repo.scalar("SELECT COUNT(*) FROM transactions")) == len(baseline["transactions"])
    assert int(repo.scalar("SELECT COUNT(*) FROM raw_transactions")) == len(baseline["raw_transactions"])


def test_split_ignore_unignore_state_machine(repo) -> None:
    """split / ignore 写抑制对，unignore 删除抑制并回 pending。"""
    _seed(repo, [
        {"key": "a", "source": "wechat", "day": 1, "amount_cent": 3800,
         "merchant": "ABCDE", "serial": "W-1", "method": "招行(1234)"},
        {"key": "b", "source": "cmb", "day": 4, "amount_cent": 3800,
         "merchant": "ABFDE", "serial": "C-1", "method": "招行(1234)"},
        {"key": "c", "source": "wechat", "day": 1, "amount_cent": 5500,
         "merchant": "QQQQQ", "serial": "W-3", "method": "招行(1234)"},
        {"key": "d", "source": "cmb", "day": 4, "amount_cent": 5500,
         "merchant": "QQQQF", "serial": "C-3", "method": "招行(1234)"},
    ])
    DuplicateDetector(repo).scan(ScanRequest(scope="full"))
    rows = repo.query("SELECT id FROM duplicate_groups ORDER BY score DESC, id ASC")
    assert len(rows) == 2
    first_id, second_id = int(rows[0]["id"]), int(rows[1]["id"])
    service = DuplicateGroupService(repo)

    split = service.decide(first_id, "split", note="两笔真实消费")
    assert split.status == "split"
    ignored = service.decide(second_id, "ignore", permanent=True, note="稍后再看")
    assert ignored.status == "ignored"
    assert int(repo.scalar("SELECT COUNT(*) FROM duplicate_suppressions")) == 2
    # 抑制后再全量扫描不再产生新组
    assert DuplicateDetector(repo).scan(ScanRequest(scope="full")).new_groups == 0

    restored = service.decide(second_id, "unignore")
    assert restored.status == "pending"
    assert int(repo.scalar("SELECT COUNT(*) FROM duplicate_suppressions")) == 1

    from app.schemas import BizError

    with pytest.raises(BizError) as error:
        service.decide(first_id, "unignore")
    assert error.value.code == 3001


# ---------------------------------------------------------------------------
# 3. C3 / C4 / C5 / C6：merge -> undo 全链路，三时点逐字段零变化
# ---------------------------------------------------------------------------
def test_merge_undo_keeps_all_rows_field_by_field(repo) -> None:
    """合并只计 1 笔、撤销恢复 N 笔；四个时点全表逐字段完全一致。"""
    ids = _seed(repo, [
        {"key": "a", "source": "wechat", "day": 1, "amount_cent": 3800,
         "merchant": "ABCDE", "serial": "W-1", "method": "招行(1234)"},
        {"key": "b", "source": "cmb", "day": 4, "amount_cent": 3800,
         "merchant": "ABFDE", "serial": "C-1", "method": "招行(1234)"},
        {"key": "c", "source": "alipay", "day": 2, "amount_cent": 9900,
         "merchant": "ZZZZZ", "serial": "A-1"},
    ])
    baseline = _snapshot(repo)
    view_initial = int(repo.scalar("SELECT COUNT(*) FROM v_effective_transactions"))
    assert view_initial == 3

    scan = DuplicateDetector(repo).scan(ScanRequest(scope="full"))
    assert scan.new_groups == 1
    _assert_unchanged(repo, baseline, "scan 后")
    assert int(repo.scalar("SELECT COUNT(*) FROM v_effective_transactions")) == 3

    group_id = int(repo.scalar("SELECT id FROM duplicate_groups LIMIT 1"))
    group, audit_id = MergeService(repo).merge(group_id, note="C3 人工确认")
    assert group.status == "merged"
    assert group.representative_txn_id == ids["a"]
    _assert_unchanged(repo, baseline, "merge 后")
    # C3：组内只保留代表行
    assert int(repo.scalar("SELECT COUNT(*) FROM v_effective_transactions")) == 2
    effective_ids = {
        int(row["id"]) for row in repo.query("SELECT id FROM v_effective_transactions")
    }
    assert ids["a"] in effective_ids and ids["b"] not in effective_ids
    assert int(repo.scalar("SELECT COUNT(*) FROM transactions")) == 3
    assert int(repo.scalar("SELECT COUNT(*) FROM raw_transactions")) == 3

    # C4：审计含时间 / 类型 / 成员 / 得分 / 前后快照
    audit = AuditService(repo).get_audit(audit_id)
    assert audit.action == "merge"
    assert audit.created_at
    assert sorted(audit.member_ids) == sorted([ids["a"], ids["b"]])
    assert audit.score > 0
    assert len(audit.before_snapshot["transactions"]) == 2
    assert len(audit.after_snapshot["transactions"]) == 2
    assert len(audit.before_snapshot["raw_transactions"]) == 2
    assert audit.after_snapshot["representative_txn_id"] == ids["a"]

    # C5：撤销恢复 N 笔、verified=true、逐字段一致
    undo = AuditService(repo).undo(audit_id)
    assert undo.verified is True
    assert undo.restored_members == 2
    assert undo.status == "undone"
    _assert_unchanged(repo, baseline, "undo 后")
    assert int(repo.scalar("SELECT COUNT(*) FROM v_effective_transactions")) == view_initial
    assert int(repo.scalar("SELECT COUNT(*) FROM duplicate_group_members")) == 0
    assert int(repo.scalar(
        "SELECT COUNT(*) FROM duplicate_groups WHERE id = ? AND status = 'undone'", (group_id,)
    )) == 1
    assert repo.scalar("SELECT representative_txn_id FROM duplicate_groups WHERE id = ?",
                       (group_id,)) is None
    # 撤销后成员回到独立，可再次检测（不自动合并）
    assert DuplicateDetector(repo).scan(ScanRequest(scope="full")).new_groups == 1
    _assert_unchanged(repo, baseline, "撤销后重扫")


def test_grep_asserts_no_automatic_write_paths() -> None:
    """C6：duplicate.py 源码中不存在任何交易行写入 / 自动合并 / 静默删除路径。"""
    source = DUPLICATE_SOURCE.read_text(encoding="utf-8")
    forbidden = (
        r"UPDATE\s+transactions",
        r"DELETE\s+FROM\s+transactions",
        r"INSERT\s+INTO\s+transactions",
        r"UPDATE\s+raw_transactions",
        r"DELETE\s+FROM\s+raw_transactions",
        r"duplicate_group_id\s*=",
    )
    for pattern in forbidden:
        assert re.search(pattern, source, re.IGNORECASE) is None, (
            f"检测到禁止的写入路径：{pattern}"
        )
    # 检测阶段（DuplicateDetector / DuplicateGroupService）绝不写 merged；
    # 唯一的 merged 写入必须位于 MergeService 的人工确认路径，其余只是 SELECT 过滤条件。
    detector_body = source[source.index("class DuplicateDetector"):source.index("def build_reasons")]
    group_body = source[source.index("class DuplicateGroupService"):source.index("class MergeService")]
    assert "SET status = 'merged'" not in detector_body
    assert "SET status = 'merged'" not in group_body
    merge_body = source[source.index("class MergeService"):]
    assert merge_body.count("SET status = 'merged'") == 1
    assert "NOT EXISTS" in (Path(__file__).resolve().parents[1] / "app" / "db.py").read_text(
        encoding="utf-8"
    )


def test_view_rebuilt_on_every_migrate(repo) -> None:
    """DROP + CREATE 视图每次 migrate 都重建，迁移测试仍通过。"""
    definition = repo.scalar(
        "SELECT sql FROM sqlite_master WHERE name = 'v_effective_transactions'"
    )
    assert str(definition).startswith("CREATE VIEW v_effective_transactions AS")
    assert "NOT EXISTS" in str(definition)
    assert "duplicate_group_members" in str(definition)
    assert db.migrate(repo.conn) == db.SCHEMA_VERSION
    assert "NOT EXISTS" in str(repo.scalar(
        "SELECT sql FROM sqlite_master WHERE name = 'v_effective_transactions'"
    ))


# ---------------------------------------------------------------------------
# 4. D1 / D2 / D4：统计口径、0.01 边界、CSV BOM 与筛选一致性
# ---------------------------------------------------------------------------
def _caliber_seed() -> list[dict[str, Any]]:
    """含 0.01 边界、neutral、退款的合成数据。"""
    return [
        {"key": "e1", "source": "wechat", "day": 1, "amount_cent": 100,
         "merchant": "商户甲", "category": "餐饮", "serial": "S-1"},
        {"key": "e2", "source": "alipay", "day": 2, "amount_cent": 1,
         "merchant": "商户乙", "category": "交通", "serial": "S-2"},
        {"key": "i1", "source": "cmb", "day": 3, "amount_cent": 250,
         "merchant": "单位", "category": "收入", "direction": "income", "serial": "S-3"},
        {"key": "r1", "source": "wechat", "day": 4, "amount_cent": 55,
         "merchant": "商户甲", "category": "退款", "direction": "income", "serial": "S-4"},
        {"key": "n1", "source": "wechat", "day": 5, "amount_cent": 999,
         "merchant": "转账", "category": "转账", "direction": "neutral", "serial": "S-5"},
        {"key": "e3", "source": "cmb", "day": 6, "amount_cent": 345,
         "merchant": "商户丙", "category": "购物", "serial": "S-6"},
    ]


def test_stats_and_export_share_single_caliber(repo) -> None:
    """D1/D2/D4：整数分 SUM、分类占比合计 1、CSV BOM、0.01 边界、筛选联动。"""
    _seed(repo, _caliber_seed())
    stats = StatsService(repo)
    overview = stats.overview()
    assert overview.txn_count == 5  # neutral 排除
    assert overview.total_income == "3.05"   # 2.50 + 0.55
    assert overview.total_expense == "4.46"  # 1.00 + 0.01 + 3.45
    assert overview.net_amount == "-1.41"
    assert "v_effective_transactions" in overview.stat_caliber_text
    assert stats.merged_saved_count() == 0

    csv_bytes = ExportService(repo).build_csv()
    assert csv_bytes.startswith(b"\xef\xbb\xbf")
    reader = list(csv.reader(io.StringIO(csv_bytes.decode("utf-8-sig"))))
    assert len(reader) == 6  # 表头 + 5 条有效交易
    assert reader[0][0] == "交易时间"
    income_sum = Decimal("0")
    expense_sum = Decimal("0")
    for row in reader[1:]:
        amount = Decimal(row[1])
        if row[2] == "income":
            income_sum += amount
        else:
            expense_sum += amount
    # D1：指标卡数值与同一筛选条件下明细求和一致
    assert income_sum == Decimal(overview.total_income)
    assert expense_sum == Decimal(overview.total_expense)
    assert any(row[1] == "0.01" for row in reader[1:])  # 0.01 边界无浮点误差
    assert all(row[2] != "neutral" for row in reader[1:])

    # D2：分类占比合计 100%，只统计支出（收入 / 退款不进分母）
    slices = stats.by_category()
    assert abs(sum(item.ratio for item in slices) - 1.0) < 1e-6
    assert all(item.direction != "neutral" for item in slices)
    assert abs(sum(Decimal(item.amount) for item in slices) - expense_sum) < Decimal("0.001")

    monthly = stats.monthly()
    assert len(monthly) == 1 and monthly[0].month == "2025-01"
    assert monthly[0].income == "3.05" and monthly[0].expense == "4.46"
    assert monthly[0].net == "-1.41"
    sources = stats.by_source()
    assert abs(sum(item.ratio for item in sources) - 1.0) < 1e-6
    assert len(sources) == 3
    assert stats.top_merchants(limit=3)[0].merchant

    # 统一筛选：明细 / 看板 / 导出三者行数完全一致
    by_source = TransactionQuery(sources=["wechat"])
    assert TransactionService(repo).list(by_source)["total"] == 2
    assert stats.overview(query=by_source).txn_count == 2
    filtered_csv = ExportService(repo).build_csv(by_source).decode("utf-8-sig")
    assert len(list(csv.reader(io.StringIO(filtered_csv)))) == 3

    amount_range = TransactionQuery(amount_min="1.00", amount_max="2.50")
    assert TransactionService(repo).list(amount_range)["total"] == 2
    assert len(list(csv.reader(io.StringIO(
        ExportService(repo).build_csv(amount_range).decode("utf-8-sig")
    )))) == 3

    keyword = TransactionQuery(keyword="商户甲")
    assert TransactionService(repo).list(keyword)["total"] == 2


# ---------------------------------------------------------------------------
# 5. T03 / T04 REST 端点端到端
# ---------------------------------------------------------------------------
def test_duplicates_audits_stats_transactions_api(client, repo) -> None:
    """审核/审计/明细/统计/导出全端点验证（含 merge 后统计变化与 undo 恢复）。"""
    ids = _seed(repo, [
        {"key": "a", "source": "wechat", "day": 1, "amount_cent": 3800,
         "merchant": "ABCDE", "serial": "W-1", "method": "招行(1234)"},
        {"key": "b", "source": "cmb", "day": 4, "amount_cent": 3800,
         "merchant": "ABFDE", "serial": "C-1", "method": "招行(1234)"},
        {"key": "c", "source": "alipay", "day": 2, "amount_cent": 9900,
         "merchant": "ZZZZZ", "serial": "A-1"},
    ])
    baseline = _snapshot(repo)

    scan = client.post("/api/duplicates/scan", json={"mode": "full"})
    assert scan.status_code == 200 and scan.json()["code"] == 0
    assert scan.json()["data"]["new_groups"] == 1
    _assert_unchanged(repo, baseline, "API scan 后")

    groups = client.get("/api/duplicates").json()["data"]
    assert groups["total"] == 1 and groups["pending_count"] == 1
    group_id = int(groups["items"][0]["id"])
    detail = client.get(f"/api/duplicates/{group_id}").json()["data"]
    assert detail["member_count"] == 2
    assert len(detail["members"]) == 2
    assert all(member["transaction"] is not None for member in detail["members"])
    assert {member["transaction"]["duplicate_group_id"] for member in detail["members"]} == {None}
    assert len(detail["reasons"]) >= 4
    assert len(detail["audits"]) >= 1

    before_overview = client.get("/api/stats/overview").json()["data"]
    assert before_overview["txn_count"] == 3

    merged = client.post(f"/api/duplicates/{group_id}/merge", json={"note": "C3 验证"})
    assert merged.status_code == 200 and merged.json()["data"]["status"] == "merged"
    audit_id = int(merged.json()["data"]["audit_id"])
    assert audit_id > 0
    _assert_unchanged(repo, baseline, "API merge 后")

    after_overview = client.get("/api/stats/overview").json()["data"]
    assert after_overview["txn_count"] == 2
    assert after_overview["merged_saved_count"] == 1

    merged_txns = client.get("/api/transactions?only_merged=true").json()["data"]
    assert merged_txns["total"] == 1
    assert merged_txns["items"][0]["id"] == ids["a"]
    assert merged_txns["items"][0]["duplicate_group_id"] == group_id

    audits = client.get("/api/audits").json()["data"]
    assert audits["total"] >= 2
    audit_detail = client.get(f"/api/audits/{audit_id}").json()["data"]
    assert "transactions" in audit_detail["before_snapshot"]
    assert "raw_transactions" in audit_detail["after_snapshot"]

    undo = client.post(f"/api/audits/{audit_id}/undo")
    assert undo.status_code == 200
    assert undo.json()["data"]["verified"] is True
    assert undo.json()["data"]["restored_members"] == 2
    _assert_unchanged(repo, baseline, "API undo 后")
    assert client.get("/api/stats/overview").json()["data"]["txn_count"] == 3

    # 明细筛选 / 分页 / 排序
    page = client.get("/api/transactions?page=1&size=2&sort=-amount").json()["data"]
    assert page["total"] == 3 and len(page["items"]) == 2
    assert page["items"][0]["amount"] == "99.00"
    filtered = client.get("/api/transactions?sources=wechat,cmb&directions=expense").json()["data"]
    assert filtered["total"] == 2
    assert client.get("/api/transactions?sources=bogus").status_code == 422
    assert client.get("/api/transactions?sources=bogus").json()["code"] == 1001

    # 行内编辑 / 原始行 / 软删除
    patched = client.patch(
        f"/api/transactions/{ids['c']}", json={"category": "餐饮", "note": "已校对"}
    ).json()["data"]
    assert patched["category"] == "餐饮" and patched["category_manual"] == 1
    raw = client.get(f"/api/transactions/{ids['c']}/raw").json()["data"]
    assert raw["source"] == "alipay" and isinstance(raw["raw_payload"], dict)
    deleted = client.delete(f"/api/transactions/{ids['c']}")
    assert deleted.status_code == 200 and deleted.json()["data"]["id"] == ids["c"]
    assert client.get("/api/stats/overview").json()["data"]["txn_count"] == 2
    assert int(repo.scalar("SELECT COUNT(*) FROM raw_transactions")) == 3

    # 6 类看板 + 导出 CSV BOM
    for path in (
        "/api/stats/overview", "/api/stats/monthly", "/api/stats/by-category",
        "/api/stats/by-source", "/api/stats/top-merchants?limit=5",
    ):
        response = client.get(path)
        assert response.status_code == 200 and response.json()["code"] == 0, path
    exported = client.get("/api/exports/transactions.csv?sources=wechat,cmb")
    assert exported.status_code == 200
    assert exported.content.startswith(b"\xef\xbb\xbf")
    assert len(list(csv.reader(io.StringIO(exported.content.decode("utf-8-sig"))))) == 3

    # 状态冲突 / 资源不存在错误码
    assert client.get("/api/duplicates?status=bogus").json()["code"] == 1001
    assert client.get("/api/duplicates/999999").json()["code"] == 3001
    assert client.post("/api/audits/999999/undo").json()["code"] == 3001
