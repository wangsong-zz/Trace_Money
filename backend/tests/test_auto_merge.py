"""自动合并（同一天 + 同一家店 + 相同金额）回归测试。

覆盖：
* 硬规则命中即合并、组状态 / decided_by / 审计文案；
* 六条「不许自动合并」的边界：跨天、同源多笔、商户不同、金额不同、
  方向不同、含 neutral；
* 商户名被截断（银行侧常见）仍视为同一家店；
* 设置开关关闭后回到人工队列；
* 撤销自动合并会写抑制对，且再来一轮扫描不会被合回去；
* 合并全程零 transactions / raw_transactions 写入。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator

import pytest

from app import config
from app.db import Repository, init_database
from app.duplicate import (
    AUTO_MERGE_NOTE,
    CHANNEL_MIRROR_NOTE,
    AuditService,
    AutoMergeService,
    DuplicateDetector,
    MergeService,
    channel_mirror_match,
    evaluate_auto_merge,
    store_key,
)
from app.schemas import ScanRequest, SettingsIn
from app.services import SettingsService

BASE: datetime = datetime(2026, 6, 1, 9, 30, 0, tzinfo=timezone(timedelta(hours=8)))
CLEAR_ENV: tuple[str, ...] = (
    "BILL_ANALYZER_AUTO_MERGE_SAME_STORE",
    "BILL_ANALYZER_TIME_WINDOW_DAYS",
    "BILL_ANALYZER_SIMILARITY_THRESHOLD",
    "BILL_ANALYZER_SAME_SOURCE_PENALTY",
    "TIME_WINDOW_DAYS",
)


def _ts(day: int = 0, seconds: int = 0) -> int:
    return int((BASE + timedelta(days=day, seconds=seconds)).timestamp())


def _iso(day: int = 0, seconds: int = 0) -> str:
    return (BASE + timedelta(days=day, seconds=seconds)).isoformat(timespec="seconds")


def _date(day: int = 0) -> str:
    return (BASE + timedelta(days=day)).strftime("%Y-%m-%d")


def _midnight_ts(day: int = 0) -> int:
    """只有记账日期的账单被归一化后落在当天零点。"""
    return int((BASE + timedelta(days=day)).replace(
        hour=0, minute=0, second=0, microsecond=0
    ).timestamp())


def _midnight_iso(day: int = 0) -> str:
    return f"{_date(day)}T00:00:00+08:00"


_BILL_IDS: dict[str, int] = {"alipay": 1, "wechat": 2, "cmb": 3, "boc": 4}


@pytest.fixture(autouse=True)
def clean_env(isolated_environment: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    for key in CLEAR_ENV:
        monkeypatch.delenv(key, raising=False)
    yield isolated_environment


@pytest.fixture()
def am_repo(clean_env: Path) -> Iterator[Repository]:
    init_database()
    repository = Repository()
    try:
        yield repository
    finally:
        repository.close()


def seed(repo: Repository, specs: list[dict[str, Any]]) -> dict[str, int]:
    """直接落库受控交易（绕过解析器），便于精确控制日期 / 商户 / 来源 / 账单。

    ``bill`` 相同的行共用一次导入（同一个 ``import_id``），默认按来源分组，
    用来模拟「两条流水出自两个不同账单」；``seconds`` 控制同日内的时刻差；
    ``date_only=True`` 把时刻写成零点占位（模拟只有记账日期的信用卡对账单）。
    """
    stamp = config.now_iso()
    file_hash = uuid.uuid4().hex
    ids: dict[str, int] = {}
    imports: dict[str, int] = {}
    with repo.transaction() as conn:
        def import_for(bill: str) -> int:
            if bill not in imports:
                cursor = conn.execute(
                    "INSERT INTO imports (channel, file_name, file_hash, file_size, status, "
                    "total_rows, inserted_rows, created_at) "
                    "VALUES ('manual', ?, ?, 0, 'success', ?, ?, ?)",
                    (f"am-{bill}-{file_hash[:8]}.csv", f"{file_hash}-{bill}",
                     len(specs), len(specs), stamp),
                )
                imports[bill] = int(cursor.lastrowid)
            return imports[bill]

        for index, spec in enumerate(specs, start=1):
            day = int(spec.get("day", 0))
            seconds = int(spec.get("seconds", 0))
            source = str(spec.get("source", "alipay"))
            direction = str(spec.get("direction", "expense"))
            serial = spec.get("serial") or f"AM-{source}-{index}-{file_hash[:6]}"
            import_id = import_for(str(spec.get("bill", source)))
            date_only = bool(spec.get("date_only", False))
            occurred_at = (
                _midnight_iso(day) if date_only
                else str(spec.get("at") or _iso(day, seconds))
            )
            occurred_ts = (
                _midnight_ts(day) if date_only
                else int(spec.get("ts", _ts(day, seconds)))
            )
            raw_cursor = conn.execute(
                "INSERT INTO raw_transactions (import_id, source, source_row_no, raw_serial_no, "
                "occurred_at_raw, original_amount_signed, original_direction, raw_payload, "
                "created_at, is_revoked) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (
                    import_id, source, index, serial,
                    _date(day) if date_only else _iso(day, seconds),
                    f"{Decimal(int(spec.get('amount_cent', 1200))) / Decimal(100):.2f}",
                    direction,
                    json.dumps({"auto_merge_seed": True}, ensure_ascii=False),
                    stamp,
                ),
            )
            txn_cursor = conn.execute(
                "INSERT INTO transactions (raw_id, import_id, occurred_at, occurred_ts, "
                "occurred_date, amount_cent, direction, merchant, title, source, payment_method, "
                "raw_serial_no, category, category_manual, note, duplicate_group_id, is_deleted, "
                "is_revoked, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, NULL, ?, ?, ?, ?)",
                (
                    int(raw_cursor.lastrowid), import_id, occurred_at, occurred_ts, _date(day),
                    int(spec.get("amount_cent", 1200)), direction,
                    str(spec.get("merchant", "巷口便利店")), str(spec.get("title", "扫码付款")),
                    source, str(spec.get("method", "")), serial,
                    str(spec.get("category", "其他")), str(spec.get("note", "")),
                    int(spec.get("is_deleted", 0)), int(spec.get("is_revoked", 0)),
                    stamp, stamp,
                ),
            )
            ids[str(spec["key"])] = int(txn_cursor.lastrowid)
    return ids


def _snapshot(repo: Repository) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    return (
        repo.query("SELECT * FROM transactions ORDER BY id ASC"),
        repo.query("SELECT * FROM raw_transactions ORDER BY id ASC"),
    )


def _group_status(repo: Repository, txn_id: int) -> tuple[str, str]:
    """返回该交易所在组的 (status, decided_by)。"""
    row = repo.query_one(
        "SELECT g.status, g.decided_by FROM duplicate_groups g "
        "JOIN duplicate_group_members m ON m.group_id = g.id WHERE m.txn_id = ? "
        "ORDER BY g.id DESC LIMIT 1",
        (txn_id,),
    )
    return (str(row["status"]), str(row["decided_by"])) if row else ("", "")


def _effective(repo: Repository) -> set[int]:
    return {int(row["id"]) for row in repo.query("SELECT id FROM v_effective_transactions")}


# ---------------------------------------------------------------------------
# 规则单元：六条不许自动合并的边界
# ---------------------------------------------------------------------------
def _row(**overrides: Any) -> dict[str, Any]:
    base = {
        "occurred_date": "2026-06-01", "amount_cent": 1200, "direction": "expense",
        "source": "alipay", "merchant": "巷口便利店", "title": "扫码付款",
        "occurred_at": _iso(0), "occurred_ts": _ts(0),
    }
    base.update(overrides)
    base.setdefault("import_id", _BILL_IDS.get(str(base["source"]), 9))
    return base


def _no_time(row: dict[str, Any]) -> dict[str, Any]:
    """把一行改成「只有记账日期」的账单（零点占位，无真实交易时刻）。"""
    result = dict(row)
    result["occurred_at"] = _midnight_iso(0)
    result["occurred_ts"] = _midnight_ts(0)
    return result


def test_store_key_strips_channel_prefix() -> None:
    assert store_key(_row(merchant="支付宝-巷口便利店")) == store_key(_row(merchant="巷口便利店"))
    assert store_key(_row(merchant="", title="财付通-巷口便利店")) == store_key(
        _row(merchant="巷口便利店")
    )
    # 纯符号（银行占位符）不算商户名
    assert store_key(_row(merchant="/", title="/")) == ""


@pytest.mark.parametrize(
    ("left", "right", "reason"),
    [
        (_row(), _row(occurred_date="2026-06-02"), "不是同一天"),
        (_row(), _row(amount_cent=1300), "金额不完全相同"),
        (_row(), _row(direction="income"), "收支方向不一致"),
        (_row(direction="neutral"), _row(direction="neutral", source="cmb"), "含不计收支行"),
        (_row(), _row(source="alipay"), "同一来源出现多笔"),
        (_row(), _row(source="cmb", merchant="巷尾水果店"), "商户名不是同一家店"),
        (_row(merchant="", title=""), _row(source="cmb", merchant="", title=""),
         "商户名不是同一家店"),
    ],
)
def test_evaluate_rejects_non_matching_pairs(
    left: dict[str, Any], right: dict[str, Any], reason: str
) -> None:
    ok, why = evaluate_auto_merge([left, right])
    assert ok is False
    assert why.startswith(reason), why


def test_evaluate_accepts_same_day_store_amount() -> None:
    ok, why = evaluate_auto_merge([
        _row(source="alipay", merchant="巷口便利店"),
        _row(source="cmb", merchant="支付宝-巷口便利店"),
    ])
    assert (ok, why) == (True, "")


def test_truncated_store_name_counts_as_same_store() -> None:
    """银行侧常把商户名截断，短名是长名前缀且 ≥6 字时视为同一家店。"""
    ok, _ = evaluate_auto_merge([
        _row(source="wechat", merchant="示例交运集团示例运输有限公司示例石油分公司"),
        _row(source="cmb", merchant="财付通-示例交运集团示例运输"),
    ])
    assert ok is True
    # 过短的前缀不算（防止「便」这种单字把两家店合起来）
    ok_short, why_short = evaluate_auto_merge([
        _row(source="wechat", merchant="巷口便利店"),
        _row(source="cmb", merchant="巷口"),
    ])
    assert ok_short is False and why_short == "商户名不是同一家店"


# ---------------------------------------------------------------------------
# 规则单元：出自两个不同账单 + 相差两分钟内
# ---------------------------------------------------------------------------
def test_two_bills_within_2_minutes_merges() -> None:
    pair = [
        _row(source="alipay", import_id=1, occurred_at=_iso(0), occurred_ts=_ts(0)),
        _row(source="cmb", import_id=2, merchant="支付宝-巷口便利店",
             occurred_at=_iso(0, 90), occurred_ts=_ts(0, 90)),
    ]
    assert evaluate_auto_merge(pair) == (True, "")


@pytest.mark.parametrize(("seconds", "should_merge"), [(119, True), (120, True), (121, False)])
def test_time_window_boundary(seconds: int, should_merge: bool) -> None:
    pair = [
        _row(source="alipay", import_id=1, occurred_at=_iso(0), occurred_ts=_ts(0)),
        _row(source="cmb", import_id=2, merchant="支付宝-巷口便利店",
             occurred_at=_iso(0, seconds), occurred_ts=_ts(0, seconds)),
    ]
    ok, why = evaluate_auto_merge(pair)
    assert ok is should_merge
    if not should_merge:
        assert why.startswith("时间相差")


def test_same_bill_is_rejected() -> None:
    pair = [
        _row(source="alipay", import_id=7),
        _row(source="cmb", import_id=7, merchant="支付宝-巷口便利店"),
    ]
    assert evaluate_auto_merge(pair) == (False, "不是来自两个不同账单的流水")


def test_missing_bill_is_rejected() -> None:
    pair = [
        _row(source="alipay", import_id=None),
        _row(source="cmb", import_id=2, merchant="支付宝-巷口便利店"),
    ]
    assert evaluate_auto_merge(pair) == (False, "不是来自两个不同账单的流水")


def test_date_only_bill_skips_time_window() -> None:
    """信用卡账单只有记账日期：不与支付时刻比 2 分钟，仍自动合并（生产 68 组场景）。"""
    pair = [
        _row(source="alipay", import_id=1, occurred_at=_iso(0), occurred_ts=_ts(0)),
        _no_time(_row(source="cmb", import_id=2, merchant="支付宝-巷口便利店")),
    ]
    assert evaluate_auto_merge(pair) == (True, "")


def test_both_date_only_bills_still_merge() -> None:
    pair = [
        _no_time(_row(source="alipay", import_id=1)),
        _no_time(_row(source="cmb", import_id=2, merchant="支付宝-巷口便利店")),
    ]
    assert evaluate_auto_merge(pair) == (True, "")


def test_three_precise_members_outside_window_rejected() -> None:
    """三成员里只要有可比时刻超出 2 分钟，整组留人工审核。"""
    rows = [
        _row(source="alipay", import_id=1, occurred_at=_iso(0), occurred_ts=_ts(0)),
        _row(source="cmb", import_id=2, merchant="支付宝-巷口便利店",
             occurred_at=_iso(0, 60), occurred_ts=_ts(0, 60)),
        _row(source="boc", import_id=3, merchant="财付通-巷口便利店",
             occurred_at=_iso(0, 1200), occurred_ts=_ts(0, 1200)),
    ]
    ok, why = evaluate_auto_merge(rows)
    assert ok is False and why.startswith("时间相差")


# ---------------------------------------------------------------------------
# 扫描链路：新规则在真实库上的表现
# ---------------------------------------------------------------------------
def test_scan_merges_precise_time_pair_within_window(am_repo: Repository) -> None:
    ids = seed(am_repo, [
        {"key": "a", "source": "alipay", "amount_cent": 1250, "merchant": "巷口便利店"},
        {"key": "b", "source": "cmb", "amount_cent": 1250, "seconds": 90,
         "merchant": "支付宝-巷口便利店"},
    ])
    result = DuplicateDetector(am_repo).scan(ScanRequest(scope="full"))
    assert result.auto_merged == 1
    assert _group_status(am_repo, ids["a"]) == ("merged", "auto")


def test_scan_keeps_precise_time_pair_outside_window_pending(am_repo: Repository) -> None:
    """两边都有精确时间但相隔 >2 分钟：当天两次真实消费，必须留人工。"""
    ids = seed(am_repo, [
        {"key": "a", "source": "alipay", "amount_cent": 1250, "merchant": "巷口便利店"},
        {"key": "b", "source": "cmb", "amount_cent": 1250, "seconds": 601,
         "merchant": "支付宝-巷口便利店"},
    ])
    result = DuplicateDetector(am_repo).scan(ScanRequest(scope="full"))
    assert result.new_groups == 1
    assert result.auto_merged == 0
    assert _group_status(am_repo, ids["a"]) == ("pending", "user")
    outcome = AutoMergeService(am_repo).run(dry_run=True)
    assert outcome.eligible == 0
    assert outcome.items[0].reason.startswith("时间相差")


def test_scan_merges_date_only_bill(am_repo: Repository) -> None:
    """一边精确时刻、一边只有记账日期（招行 306 笔全是这种），仍自动合并。"""
    ids = seed(am_repo, [
        {"key": "a", "source": "alipay", "amount_cent": 1250, "merchant": "巷口便利店"},
        {"key": "b", "source": "cmb", "amount_cent": 1250, "date_only": True,
         "merchant": "支付宝-巷口便利店"},
    ])
    result = DuplicateDetector(am_repo).scan(ScanRequest(scope="full"))
    assert result.auto_merged == 1
    assert _group_status(am_repo, ids["a"]) == ("merged", "auto")


def test_scan_keeps_same_bill_pair_pending(am_repo: Repository) -> None:
    """两条流水出自同一份账单文件：即便同日同店同额也不自动合并。"""
    ids = seed(am_repo, [
        {"key": "a", "source": "alipay", "amount_cent": 1250,
         "merchant": "巷口便利店", "bill": "same"},
        {"key": "b", "source": "cmb", "amount_cent": 1250,
         "merchant": "支付宝-巷口便利店", "bill": "same"},
    ])
    result = DuplicateDetector(am_repo).scan(ScanRequest(scope="full"))
    assert result.new_groups == 1
    assert result.auto_merged == 0
    assert _group_status(am_repo, ids["a"]) == ("pending", "user")
    outcome = AutoMergeService(am_repo).run(dry_run=True)
    assert outcome.items[0].reason == "不是来自两个不同账单的流水"


# ---------------------------------------------------------------------------
# 扫描链路：命中即合并
# ---------------------------------------------------------------------------
def test_scan_auto_merges_same_day_store_amount(am_repo: Repository) -> None:
    ids = seed(am_repo, [
        {"key": "alipay", "source": "alipay", "amount_cent": 1250,
         "merchant": "巷口便利店", "method": "招商银行信用卡(1206)"},
        {"key": "cmb", "source": "cmb", "amount_cent": 1250,
         "merchant": "支付宝-巷口便利店", "method": "1206"},
    ])
    before_txn, before_raw = _snapshot(am_repo)

    result = DuplicateDetector(am_repo).scan(ScanRequest(scope="full"))

    assert result.new_groups == 1
    assert result.auto_merged == 1
    status, decided_by = _group_status(am_repo, ids["alipay"])
    assert status == "merged" and decided_by == "auto"
    # 只保留一条进统计（代表行），另一条被视图排除
    assert len(_effective(am_repo)) == 1
    # 交易行 / 原始行零写入
    assert _snapshot(am_repo) == (before_txn, before_raw)
    group = am_repo.query_one("SELECT * FROM duplicate_groups")
    assert str(group["decided_by"]) == "auto"
    audit = am_repo.query_one(
        "SELECT * FROM merge_audits WHERE action = 'merge' ORDER BY id DESC LIMIT 1"
    )
    assert AUTO_MERGE_NOTE in str(audit["detail"])


def test_different_day_stays_pending(am_repo: Repository) -> None:
    ids = seed(am_repo, [
        {"key": "a", "source": "alipay", "amount_cent": 1250, "merchant": "巷口便利店"},
        {"key": "b", "source": "cmb", "amount_cent": 1250, "day": 1,
         "merchant": "支付宝-巷口便利店"},
    ])
    result = DuplicateDetector(am_repo).scan(ScanRequest(scope="full"))
    assert result.new_groups == 1
    assert result.auto_merged == 0
    assert _group_status(am_repo, ids["a"]) == ("pending", "user")


def test_same_source_twice_stays_pending(am_repo: Repository) -> None:
    """同一天同一家店买了两次同样金额：每条来源各 2 笔，必须留人工判断。"""
    ids = seed(am_repo, [
        {"key": "w1", "source": "wechat", "amount_cent": 1200, "merchant": "巷口便利店"},
        {"key": "w2", "source": "wechat", "amount_cent": 1200, "seconds": 3600,
         "merchant": "巷口便利店"},
        {"key": "c1", "source": "cmb", "amount_cent": 1200, "merchant": "财付通-巷口便利店"},
        {"key": "c2", "source": "cmb", "amount_cent": 1200, "seconds": 3600,
         "merchant": "财付通-巷口便利店"},
    ])
    result = DuplicateDetector(am_repo).scan(ScanRequest(scope="full"))
    assert result.auto_merged == 0
    assert _group_status(am_repo, ids["w1"]) == ("pending", "user")
    assert len(_effective(am_repo)) == 4


def test_three_sources_one_record_each_is_merged(am_repo: Repository) -> None:
    """同一笔消费被三个渠道各记一遍：每源一条 -> 合并成一条。"""
    ids = seed(am_repo, [
        {"key": "w", "source": "wechat", "amount_cent": 2360, "merchant": "巷口便利店"},
        {"key": "a", "source": "alipay", "amount_cent": 2360, "merchant": "巷口便利店"},
        {"key": "c", "source": "cmb", "amount_cent": 2360, "merchant": "财付通-巷口便利店"},
    ])
    result = DuplicateDetector(am_repo).scan(ScanRequest(scope="full"))
    assert result.auto_merged == 1
    assert len(_effective(am_repo)) == 1
    assert _group_status(am_repo, ids["c"]) == ("merged", "auto")


def test_setting_off_keeps_everything_pending(am_repo: Repository) -> None:
    ids = seed(am_repo, [
        {"key": "a", "source": "alipay", "amount_cent": 1250, "merchant": "巷口便利店"},
        {"key": "b", "source": "cmb", "amount_cent": 1250, "merchant": "支付宝-巷口便利店"},
    ])
    SettingsService(am_repo).update(SettingsIn(auto_merge_same_store=False))
    result = DuplicateDetector(am_repo).scan(ScanRequest(scope="full"))
    assert result.new_groups == 1
    assert result.auto_merged == 0
    assert _group_status(am_repo, ids["a"]) == ("pending", "user")


def test_service_dry_run_does_not_touch_groups(am_repo: Repository) -> None:
    seed(am_repo, [
        {"key": "a", "source": "alipay", "amount_cent": 1250, "merchant": "巷口便利店"},
        {"key": "b", "source": "cmb", "amount_cent": 1250, "merchant": "支付宝-巷口便利店"},
    ])
    DuplicateDetector(am_repo).scan(ScanRequest(scope="full"))  # 已自动合并
    # 再造一组跨天的 pending，用 dry_run 试算
    seed(am_repo, [
        {"key": "c", "source": "alipay", "amount_cent": 880, "merchant": "西街面馆"},
        {"key": "d", "source": "cmb", "amount_cent": 880, "day": 1, "merchant": "支付宝-西街面馆"},
    ])
    DuplicateDetector(am_repo).scan(ScanRequest(scope="full"))
    pending_before = int(am_repo.scalar(
        "SELECT COUNT(*) FROM duplicate_groups WHERE status = 'pending'"
    ))
    outcome = AutoMergeService(am_repo).run(dry_run=True)
    assert outcome.dry_run is True
    assert outcome.merged == 0
    assert outcome.eligible == 0  # 跨天那组不符合规则
    assert int(am_repo.scalar(
        "SELECT COUNT(*) FROM duplicate_groups WHERE status = 'pending'"
    )) == pending_before


# ---------------------------------------------------------------------------
# 撤销：用户说不合就不该再被合回去
# ---------------------------------------------------------------------------
def test_undo_auto_merge_keeps_undone_after_rescan(am_repo: Repository) -> None:
    ids = seed(am_repo, [
        {"key": "a", "source": "alipay", "amount_cent": 1250, "merchant": "巷口便利店"},
        {"key": "b", "source": "cmb", "amount_cent": 1250, "merchant": "支付宝-巷口便利店"},
    ])
    DuplicateDetector(am_repo).scan(ScanRequest(scope="full"))
    audit = am_repo.query_one(
        "SELECT * FROM merge_audits WHERE action = 'merge' ORDER BY id DESC LIMIT 1"
    )
    undone = AuditService(am_repo).undo(int(audit["id"]))
    assert undone.verified is True
    assert undone.status == "undone"
    assert len(_effective(am_repo)) == 2, "撤销后两条应重新进入统计"
    assert int(am_repo.scalar("SELECT COUNT(*) FROM duplicate_suppressions")) >= 1

    # 再扫一轮：抑制对生效，不会被自动合并回去
    result = DuplicateDetector(am_repo).scan(ScanRequest(scope="full"))
    assert result.auto_merged == 0
    assert len(_effective(am_repo)) == 2
    assert _group_status(am_repo, ids["a"])[0] != "merged"


def test_manual_merge_undo_does_not_write_suppressions(am_repo: Repository) -> None:
    """人工合并的撤销保持既有语义：只恢复成员，不写抑制对。"""
    ids = seed(am_repo, [
        {"key": "a", "source": "alipay", "amount_cent": 1250, "day": 0, "merchant": "巷口便利店"},
        {"key": "b", "source": "cmb", "amount_cent": 1250, "day": 1,
         "merchant": "支付宝-巷口便利店"},
    ])
    DuplicateDetector(am_repo).scan(ScanRequest(scope="full"))
    group = am_repo.query_one("SELECT * FROM duplicate_groups WHERE status = 'pending'")
    _, audit_id = MergeService(am_repo).merge(int(group["id"]), note="人工")
    before = int(am_repo.scalar("SELECT COUNT(*) FROM duplicate_suppressions"))
    AuditService(am_repo).undo(audit_id)
    after = int(am_repo.scalar("SELECT COUNT(*) FROM duplicate_suppressions"))
    assert after == before == 0
    assert len(_effective(am_repo)) == 2


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
def test_auto_merge_api(client: Any, am_repo: Repository) -> None:
    seed(am_repo, [
        {"key": "a", "source": "alipay", "amount_cent": 1250, "day": 0, "merchant": "巷口便利店"},
        {"key": "b", "source": "cmb", "amount_cent": 1250, "day": 1,
         "merchant": "支付宝-巷口便利店"},
    ])
    # 先关掉自动合并，让 /scan 只生成 pending 组
    SettingsService(am_repo).update(SettingsIn(auto_merge_same_store=False))
    client.post("/api/duplicates/scan", json={"scope": "full"})

    dry = client.post("/api/duplicates/auto-merge", json={"dry_run": True}).json()["data"]
    assert dry["dry_run"] is True
    assert dry["eligible"] == 0  # 跨天，不符合规则
    assert dry["merged"] == 0

    real = client.post("/api/duplicates/auto-merge", json={}).json()["data"]
    assert real["scanned_groups"] == 1
    assert real["merged"] == 0
    assert real["items"][0]["reason"] == "不是同一天"


def test_auto_merge_api_merges_same_day(client: Any, am_repo: Repository) -> None:
    seed(am_repo, [
        {"key": "a", "source": "alipay", "amount_cent": 1250, "merchant": "巷口便利店"},
        {"key": "b", "source": "cmb", "amount_cent": 1250, "merchant": "支付宝-巷口便利店"},
    ])
    SettingsService(am_repo).update(SettingsIn(auto_merge_same_store=False))
    client.post("/api/duplicates/scan", json={"scope": "full"})
    assert int(am_repo.scalar(
        "SELECT COUNT(*) FROM duplicate_groups WHERE status = 'pending'"
    )) == 1

    payload = client.post("/api/duplicates/auto-merge", json={}).json()["data"]
    assert payload["merged"] == 1
    assert payload["eligible"] == 1
    assert payload["items"][0]["merged"] is True
    assert int(am_repo.scalar(
        "SELECT COUNT(*) FROM duplicate_groups WHERE status = 'merged' AND decided_by = 'auto'"
    )) == 1
    pending = client.get("/api/duplicates?status=pending").json()["data"]
    assert pending["pending_count"] == 0


# ---------------------------------------------------------------------------
# 渠道镜像：银行流水 ↔ 支付宝 / 微信明细（商户名不同，但确为同一笔支付）
# 回归场景：截图里「财付通-微信红包」与「发给阿甲 (小甲)」同日同额同秒，
# 旧逻辑因文本相似度低被打分淘汰，永远进不了重复组。
# ---------------------------------------------------------------------------
def _mirror_rows(
    bank_overrides: dict[str, Any] | None = None,
    detail_overrides: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    bank = _row(id=1, source="boc", merchant="财付通-微信红包",
                title="财付通-微信红包", amount_cent=12000)
    detail = _row(id=2, source="wechat", merchant="发给阿甲 (小甲)",
                  title="微信红包", amount_cent=12000)
    bank.update(bank_overrides or {})
    detail.update(detail_overrides or {})
    for row in (bank, detail):
        row.setdefault("is_deleted", 0)
        row.setdefault("is_revoked", 0)
        row.setdefault("raw_serial_no", "")
        row.setdefault("payment_method", "")
    return bank, detail


def test_channel_mirror_match_hit_and_hard_boundaries() -> None:
    import difflib
    from app.parsers.common import norm

    bank, detail = _mirror_rows()
    ok, reason = channel_mirror_match(bank, detail)
    assert ok, reason
    # 证明旧打分路径确实会淘汰：两边文本几乎不重合
    similarity = difflib.SequenceMatcher(
        None,
        norm(f"{bank['merchant']} {bank['title']}"),
        norm(f"{detail['merchant']} {detail['title']}"),
    ).ratio()
    assert similarity < 0.4

    # 渠道前缀与来源不对应：支付宝前缀不能配微信明细
    b_mismatch, d_mismatch = _mirror_rows({"merchant": "支付宝-示例丙"})
    assert not channel_mirror_match(b_mismatch, d_mismatch)[0]
    # 同一份账单里解析出的两条，不算「两个不同账单」
    b_same, d_same = _mirror_rows(detail_overrides={"import_id": 4})
    assert not channel_mirror_match(b_same, d_same)[0]
    # 两边都有精确时刻：90 秒合并、150 秒拒绝
    b90, d90 = _mirror_rows(detail_overrides={
        "occurred_at": _iso(0, 90), "occurred_ts": _ts(0, 90)})
    assert channel_mirror_match(b90, d90)[0]
    b150, d150 = _mirror_rows(detail_overrides={
        "occurred_at": _iso(0, 150), "occurred_ts": _ts(0, 150)})
    assert not channel_mirror_match(b150, d150)[0]
    # 一边只有记账日期：跳过时间比较，由「同一自然日」兜底
    b_date, d_date = _mirror_rows({
        "occurred_at": _midnight_iso(0), "occurred_ts": _midnight_ts(0)})
    assert channel_mirror_match(b_date, d_date)[0]
    # 非银行侧 / neutral / 跨天 / 两边都是普通商户，一律不命中
    b_plain, d_plain = _mirror_rows({"source": "wechat"})
    assert not channel_mirror_match(b_plain, d_plain)[0]
    b_neutral, d_neutral = _mirror_rows({"direction": "neutral"},
                                        {"direction": "neutral"})
    assert not channel_mirror_match(b_neutral, d_neutral)[0]
    b_day, d_day = _mirror_rows(detail_overrides={"occurred_date": "2026-06-02"})
    assert not channel_mirror_match(b_day, d_day)[0]
    b_ord, d_ord = _mirror_rows({"merchant": "巷口便利店"},
                                {"merchant": "巷口便利店"})
    assert not channel_mirror_match(b_ord, d_ord)[0]


def test_channel_mirror_bypasses_similarity_scoring(am_repo: Repository) -> None:
    from app.duplicate import DetectionParams

    bank, detail = _mirror_rows()
    edge = DuplicateDetector(am_repo)._evaluate(
        bank, detail, DetectionParams.load(), set(), set()
    )
    assert edge is not None
    assert edge.score == 1.0
    assert edge.cross_source is True
    assert any(reason["key"] == "channel_mirror" for reason in edge.reasons)


def test_channel_mirror_scan_auto_merges_with_zero_txn_writes(
    am_repo: Repository,
) -> None:
    ids = seed(am_repo, [
        {"key": "bank", "source": "boc", "amount_cent": 12000,
         "merchant": "财付通-微信红包"},
        {"key": "wx", "source": "wechat", "amount_cent": 12000,
         "merchant": "发给阿甲 (小甲)"},
    ])
    before_txn, before_raw = _snapshot(am_repo)
    result = DuplicateDetector(am_repo).scan(
        ScanRequest(scope="incremental", txn_ids=[ids["bank"]])
    )
    assert result.new_groups == 1
    assert result.auto_merged == 1
    assert _group_status(am_repo, ids["bank"]) == ("merged", "auto")
    assert len(_effective(am_repo)) == 1
    assert _snapshot(am_repo) == (before_txn, before_raw)
    audit = am_repo.query_one(
        "SELECT * FROM merge_audits WHERE action = 'merge' ORDER BY id DESC LIMIT 1"
    )
    assert CHANNEL_MIRROR_NOTE in str(audit["detail"])


def test_channel_mirror_ambiguous_three_member_group_no_group(
    am_repo: Repository,
) -> None:
    """一条银行镜像同日同额匹配到两条同商户微信明细时，严格 1:1 约束下不成组。

    2026-11-17 起改为严格 1:1：银行一笔只能对应一条明细，配到 ≥2 条即歧义，
    无论商户名是否相同。本用例两条「发给阿甲」明细商户名相同，旧行为是成 pending
    组、现行为是零边零组。
    """
    ids = seed(am_repo, [
        {"key": "bank", "source": "boc", "amount_cent": 12000,
         "merchant": "财付通-微信红包"},
        {"key": "wx1", "source": "wechat", "amount_cent": 12000,
         "merchant": "发给阿甲 (小甲)"},
        {"key": "wx2", "source": "wechat", "amount_cent": 12000,
         "merchant": "发给阿甲 (小甲)"},
    ])
    result = DuplicateDetector(am_repo).scan(ScanRequest(scope="full"))
    assert result.candidates == 0
    assert result.new_groups == 0
    assert result.auto_merged == 0
    for key in ("bank", "wx1", "wx2"):
        assert am_repo.scalar(
            "SELECT COUNT(*) FROM duplicate_group_members WHERE txn_id = ?",
            (ids[key],),
        ) == 0
    assert len(_effective(am_repo)) == 3


@pytest.mark.parametrize(
    ("gap_seconds", "case"),
    [
        (3 * 60, "g116 铁路12306 间隔3分钟"),
        (24 * 60, "g139 哈啰出行 间隔24分钟"),
        (3 * 3600 + 24 * 60, "g120 济南地铁 间隔3.4小时"),
    ],
)
def test_mirror_bank_date_only_one_to_many_same_store_no_group(
    am_repo: Repository, gap_seconds: int, case: str,
) -> None:
    """复刻生产 #116/#120/#139：银行只有记账日期，同额配到两条同商户明细。

    银行侧无精确时刻 → 时间窗口按设计跳过 → 两条镜像边都成立。严格 1:1 约束
    必须识别「一条银行配两条明细」的 1:N 歧义，把两条镜像边全剪掉、不成组。
    """
    ids = seed(am_repo, [
        {"key": "bank", "source": "cmb", "amount_cent": 250,
         "merchant": "支付宝-上海哈啰普惠科技有限公司",
         "date_only": True, "bill": "cmb-10"},
        {"key": "d1", "source": "alipay", "amount_cent": 250,
         "merchant": "哈啰出行", "seconds": 0, "bill": "ali-2"},
        {"key": "d2", "source": "alipay", "amount_cent": 250,
         "merchant": "哈啰出行", "seconds": gap_seconds, "bill": "ali-2"},
    ])
    result = DuplicateDetector(am_repo).scan(ScanRequest(scope="full"))
    assert result.candidates == 0, case
    assert result.new_groups == 0, case
    assert result.auto_merged == 0, case
    for key in ("bank", "d1", "d2"):
        assert am_repo.scalar(
            "SELECT COUNT(*) FROM duplicate_group_members WHERE txn_id = ?",
            (ids[key],),
        ) == 0, case
    assert len(_effective(am_repo)) == 3, case


def test_mirror_one_bank_two_different_stores_no_group_g239(am_repo: Repository) -> None:
    """复刻生产组 #239：一条中行镜像同额配两家不同店，镜像边全部丢弃不成组。

    #1450「财付通-扫二维码付款」12:06:54 同时匹配
    #170「示例食府」12:09:25 与 #171「甲乙烧酒」12:06:54。
    两家店明显不同，判定为一对多歧义，三条交易都不应出现在任何重复组里。
    """
    ids = seed(am_repo, [
        {"key": "bank", "source": "boc", "amount_cent": 1500,
         "merchant": "财付通-扫二维码付款", "bill": "boc-16"},
        {"key": "wx_food", "source": "wechat", "amount_cent": 1500,
         "merchant": "示例食府丨示例市", "seconds": 151, "bill": "wx-1"},
        {"key": "wx_liquor", "source": "wechat", "amount_cent": 1500,
         "merchant": "甲乙烧酒", "seconds": 0, "bill": "wx-1"},
    ])
    result = DuplicateDetector(am_repo).scan(ScanRequest(scope="full"))
    # 2 分钟窗口先淘汰 151 秒那条；一对多商户约束再淘汰同时刻那条 → 零边零组
    assert result.candidates == 0
    assert result.new_groups == 0
    assert result.auto_merged == 0
    for key in ("bank", "wx_food", "wx_liquor"):
        assert am_repo.scalar(
            "SELECT COUNT(*) FROM duplicate_group_members WHERE txn_id = ?",
            (ids[key],),
        ) == 0
    assert len(_effective(am_repo)) == 3


def test_mirror_one_bank_two_different_stores_same_second_no_group(
    am_repo: Repository,
) -> None:
    """即便两家不同店都与银行同时刻，一对多商户约束也让它们不成组。"""
    ids = seed(am_repo, [
        {"key": "bank", "source": "boc", "amount_cent": 1500,
         "merchant": "财付通-扫二维码付款", "bill": "boc-16"},
        {"key": "wx_a", "source": "wechat", "amount_cent": 1500,
         "merchant": "示例食府", "seconds": 0, "bill": "wx-1"},
        {"key": "wx_b", "source": "wechat", "amount_cent": 1500,
         "merchant": "甲乙烧酒", "seconds": 0, "bill": "wx-2"},
    ])
    result = DuplicateDetector(am_repo).scan(ScanRequest(scope="full"))
    assert result.candidates == 0
    assert result.new_groups == 0
    assert len(_effective(am_repo)) == 3


def test_prune_ambiguous_mirror_edges_preserves_normal_scoring(
    am_repo: Repository,
) -> None:
    """一对多剪枝只作用于渠道镜像边，常规打分边（同店跨渠道）不受影响。"""
    from app.duplicate import PairScore, prune_ambiguous_mirror_edges

    a = _row(id=1, source="alipay", merchant="巷口便利店")
    b = _row(id=2, source="cmb", merchant="巷口便利店")
    normal = PairScore(txn_a=1, txn_b=2, score=0.9, reasons=[],
                       days_diff=0.0, similarity=1.0, cross_source=True)
    kept, notes = prune_ambiguous_mirror_edges(
        [normal], {1: a, 2: b}
    )
    assert kept == [normal]
    assert notes == []


def test_clearly_distinct_stores_only_flags_genuinely_different_shops() -> None:
    """同一家店的不同写法（带城市后缀）不算歧义；明显两家店才算。"""
    from app.duplicate import _clearly_distinct_stores

    assert _clearly_distinct_stores(["示例食府", "示例食府丨示例市"]) is False
    assert _clearly_distinct_stores(["发给阿甲小甲", "发给阿甲小甲"]) is False
    assert _clearly_distinct_stores(["示例食府", "甲乙烧酒"]) is True
    assert _clearly_distinct_stores(["发给阿甲小甲", "发给张三"]) is True


def test_channel_mirror_respects_suppression_pairs(am_repo: Repository) -> None:
    """用户撤销/拆分写下的抑制对，镜像硬通道也不得绕过。"""
    ids = seed(am_repo, [
        {"key": "bank", "source": "boc", "amount_cent": 12000,
         "merchant": "财付通-微信红包"},
        {"key": "wx", "source": "wechat", "amount_cent": 12000,
         "merchant": "发给阿甲 (小甲)"},
    ])
    with am_repo.transaction() as connection:
        connection.execute(
            "INSERT INTO duplicate_suppressions (txn_id_a, txn_id_b, reason, created_at) "
            "VALUES (?, ?, 'split', ?)",
            (min(ids["bank"], ids["wx"]), max(ids["bank"], ids["wx"]),
             config.now_iso()),
        )
    result = DuplicateDetector(am_repo).scan(ScanRequest(scope="full"))
    assert result.candidates == 0
    assert result.auto_merged == 0
    assert len(_effective(am_repo)) == 2


def test_undo_channel_mirror_keeps_undone_after_rescan(
    am_repo: Repository,
) -> None:
    ids = seed(am_repo, [
        {"key": "bank", "source": "boc", "amount_cent": 12000,
         "merchant": "财付通-微信红包"},
        {"key": "wx", "source": "wechat", "amount_cent": 12000,
         "merchant": "发给阿甲 (小甲)"},
    ])
    DuplicateDetector(am_repo).scan(ScanRequest(scope="full"))
    audit = am_repo.query_one(
        "SELECT * FROM merge_audits WHERE action = 'merge' ORDER BY id DESC LIMIT 1"
    )
    undone = AuditService(am_repo).undo(int(audit["id"]))
    assert undone.verified is True
    assert len(_effective(am_repo)) == 2
    assert int(am_repo.scalar(
        "SELECT COUNT(*) FROM duplicate_suppressions"
    )) >= 1
    again = DuplicateDetector(am_repo).scan(ScanRequest(scope="full"))
    assert again.auto_merged == 0
    assert len(_effective(am_repo)) == 2
