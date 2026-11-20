"""同源跨账单精确重复（同一笔交易在多份流水重复记账）回归测试。

覆盖生产场景：中行 9/10 月工资在多份流水区间重叠时各记一遍，因流水号为空 +
同源惩罚（打分仅 0.638 < 0.75）而漏网。本通道用硬证据（同日 + 同额 + 同商户
摘要逐字相同 + 不同账单 + 可比时刻 ≤2 分钟）直接成边并自动合并。

同时验证不会误伤「同源同时刻两笔真实消费」：
* 同一账单内两笔（不是两个账单）→ 不合并；
* 两份账单但商户/摘要不同 → 不合并；
* 两份账单但时刻相差 >2 分钟 → 不合并。
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterator

import pytest

from app import config
from app.db import Repository, init_database
from app.duplicate import (
    CROSS_STATEMENT_DUP_NOTE,
    DetectionParams,
    DuplicateDetector,
    cross_statement_duplicate_match,
)
from app.schemas import ScanRequest

BASE_TS = 1792402807  # 2026-10-19 工资的交易时刻
BASE_DATE = "2026-10-19"
BOC_SALARY_MERCHANT = "深圳普菲特信息科技股份有限公司"
BOC_SALARY_TITLE = "工资"


@pytest.fixture(autouse=True)
def clean_env(isolated_environment: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    for key in (
        "BILL_ANALYZER_AUTO_MERGE_SAME_STORE",
        "BILL_ANALYZER_TIME_WINDOW_DAYS",
        "BILL_ANALYZER_SIMILARITY_THRESHOLD",
        "BILL_ANALYZER_SAME_SOURCE_PENALTY",
        "TIME_WINDOW_DAYS",
    ):
        monkeypatch.delenv(key, raising=False)
    yield isolated_environment


@pytest.fixture()
def cross_repo(clean_env: Path) -> Iterator[Repository]:
    init_database()
    repository = Repository()
    try:
        yield repository
    finally:
        repository.close()


def _row(
    *,
    txn_id: int,
    bill: str,
    source: str = "boc",
    direction: str = "income",
    amount_cent: int = 674817,
    day: str = BASE_DATE,
    ts: int = BASE_TS,
    merchant: str = BOC_SALARY_MERCHANT,
    title: str = BOC_SALARY_TITLE,
    serial: str = "",
) -> dict[str, object]:
    return {
        "id": txn_id,
        "source": source,
        "direction": direction,
        "amount_cent": amount_cent,
        "occurred_date": day,
        "occurred_ts": ts,
        "occurred_at": "2026-10-19T15:00:07+08:00",
        "merchant": merchant,
        "title": title,
        "raw_serial_no": serial,
        "import_id": bill,
        "payment_method": "",
        "is_deleted": 0,
        "is_revoked": 0,
    }


def test_cross_statement_match_hit_and_hard_boundaries() -> None:
    a = _row(txn_id=1375, bill="16")
    b = _row(txn_id=1724, bill="22")
    ok, reason = cross_statement_duplicate_match(a, b)
    assert ok, reason

    # 同一份账单里的两条 → 不当作跨账单重复（可能是同日两笔真实交易）
    same_bill = _row(txn_id=2, bill="16")
    assert not cross_statement_duplicate_match(a, same_bill)[0]
    # 商户/摘要不同 → 不命中
    different = _row(txn_id=3, bill="22", title="奖金")
    assert not cross_statement_duplicate_match(a, different)[0]
    # 时刻相差 >2 分钟 → 不命中
    later = _row(txn_id=4, bill="22", ts=BASE_TS + 121)
    assert not cross_statement_duplicate_match(a, later)[0]
    # 跨天 / 跨来源 / 跨金额 / neutral → 不命中
    for other in (
        _row(txn_id=5, bill="22", day="2026-10-20"),
        _row(txn_id=6, bill="22", source="cmb"),
        _row(txn_id=7, bill="22", amount_cent=674816),
        _row(txn_id=8, bill="22", direction="neutral"),
    ):
        assert not cross_statement_duplicate_match(a, other)[0]
    # 两边都无商户无摘要 → 无法逐字比对，不命中
    empty = _row(txn_id=9, bill="22", merchant="", title="")
    assert not cross_statement_duplicate_match(a, empty)[0]


def test_cross_statement_bypasses_similarity_scoring() -> None:
    """常规打分会低于阈值，本通道直接成边 score=1.0。"""
    a = _row(txn_id=1375, bill="16")
    b = _row(txn_id=1724, bill="22")
    edge = DuplicateDetector(cross_repo)._evaluate(
        a, b, DetectionParams.load(), set(), set()
    )
    assert edge is not None
    assert edge.score == 1.0
    assert edge.cross_source is False
    assert any(reason["key"] == "same_identity" for reason in edge.reasons)


def test_scan_auto_merges_boc_salary_across_statements(cross_repo: Repository) -> None:
    """生产场景：import 16 与 import 22 的 9/10 月工资自动合并、统计只计一笔。"""
    stamp = config.now_iso()
    file_hash = "cross-stmt"
    with cross_repo.transaction() as conn:
        imports: dict[str, int] = {}
        for bill in ("16", "22"):
            cur = conn.execute(
                "INSERT INTO imports (channel, file_name, file_hash, file_size, status, "
                "total_rows, inserted_rows, created_at) "
                "VALUES ('mail', ?, ?, 0, 'success', 2, 2, ?)",
                (f"boc-{bill}.pdf", f"{file_hash}-{bill}", stamp),
            )
            imports[bill] = int(cur.lastrowid)
        for idx, bill in enumerate(("16", "22")):
            cur_raw = conn.execute(
                "INSERT INTO raw_transactions (import_id, source, source_row_no, raw_serial_no, "
                "occurred_at_raw, original_amount_signed, original_direction, raw_payload, "
                "created_at, is_revoked) VALUES (?, 'boc', ?, '', ?, '6748.17', 'income', '{}', ?, 0)",
                (imports[bill], idx + 1, "2026-10-19T15:00:07+08:00", stamp),
            )
            conn.execute(
                "INSERT INTO transactions (raw_id, import_id, occurred_at, occurred_ts, "
                "occurred_date, amount_cent, direction, merchant, title, source, payment_method, "
                "raw_serial_no, category, category_manual, note, duplicate_group_id, is_deleted, "
                "is_revoked, created_at, updated_at) "
                "VALUES (?, ?, '2026-10-19T15:00:07+08:00', ?, ?, 674817, 'income', ?, ?, "
                "'boc', '', '', '工资', 0, '', NULL, 0, 0, ?, ?)",
                (int(cur_raw.lastrowid), imports[bill], BASE_TS, BASE_DATE,
                 BOC_SALARY_MERCHANT, BOC_SALARY_TITLE, stamp, stamp),
            )

    before_txn = cross_repo.query("SELECT * FROM transactions ORDER BY id")
    before_raw = cross_repo.query("SELECT * FROM raw_transactions ORDER BY id")

    result = DuplicateDetector(cross_repo).scan(ScanRequest(scope="full"))
    assert result.new_groups >= 1
    assert result.auto_merged >= 1

    effective = cross_repo.query(
        "SELECT * FROM v_effective_transactions WHERE merchant = ?",
        (BOC_SALARY_MERCHANT,),
    )
    assert len(effective) == 1

    group = cross_repo.query_one("SELECT * FROM duplicate_groups WHERE status='merged' ORDER BY id DESC LIMIT 1")
    assert group is not None
    assert float(group["score"]) == 1.0
    assert CROSS_STATEMENT_DUP_NOTE in str(
        cross_repo.query_one(
            "SELECT detail FROM merge_audits WHERE group_id=? AND action='merge'",
            (int(group["id"]),),
        )["detail"]
    )

    # 零交易行写入
    assert cross_repo.query("SELECT * FROM transactions ORDER BY id") == before_txn
    assert cross_repo.query("SELECT * FROM raw_transactions ORDER BY id") == before_raw


def test_same_bill_duplicate_not_merged(cross_repo: Repository) -> None:
    """同一份账单里两笔同日同额同商户（无精确时刻差）不应自动合并。"""
    stamp = config.now_iso()
    with cross_repo.transaction() as conn:
        cur_imp = conn.execute(
            "INSERT INTO imports (channel, file_name, file_hash, file_size, status, "
            "total_rows, inserted_rows, created_at) "
            "VALUES ('mail', 'cmb.pdf', 'same-bill', 0, 'success', 2, 2, ?)",
            (stamp,),
        )
        import_id = int(cur_imp.lastrowid)
        for i in (1, 2):
            cur_raw = conn.execute(
                "INSERT INTO raw_transactions (import_id, source, source_row_no, raw_serial_no, "
                "occurred_at_raw, original_amount_signed, original_direction, raw_payload, "
                "created_at, is_revoked) VALUES (?, 'cmb', ?, '', '2026-05-31', '2.00', "
                "'expense', '{}', ?, 0)",
                (import_id, i, stamp),
            )
            conn.execute(
                "INSERT INTO transactions (raw_id, import_id, occurred_at, occurred_ts, "
                "occurred_date, amount_cent, direction, merchant, title, source, payment_method, "
                "raw_serial_no, category, category_manual, note, duplicate_group_id, is_deleted, "
                "is_revoked, created_at, updated_at) "
                "VALUES (?, ?, '2026-05-31T00:00:00+08:00', 1780156800, '2026-05-31', 200, "
                "'expense', '财付通-美团', '财付通-美团', 'cmb', '', '', '餐饮', 0, '', NULL, 0, 0, ?, ?)",
                (int(cur_raw.lastrowid), import_id, stamp, stamp),
            )

    result = DuplicateDetector(cross_repo).scan(ScanRequest(scope="full"))
    assert result.auto_merged == 0
    assert len(cross_repo.query("SELECT * FROM v_effective_transactions")) == 2
