"""QA 独立验证（T01~T04）：全新视角、自行构造数据与断言。

与实现者自测 ``test_pipeline.py`` / ``test_parsers.py`` 完全解耦：
* 独立的时间基线（2026-03-01 UTC+8）、独立商户/流水号、独立数据集；
* 不复用其任何 fixture 名（统一 ``qa_*`` 前缀）与断言辅助函数；
* 覆盖视图语义、C6 零写入、检测边界、合并撤销、导入归一化、
  统计导出一致性、API/错误码、F1/F2 静态安全；
* 边界优先：空库、全 neutral、0 金额、超长商户名、GBK 乱码、
  窗口 ±1 秒、空组、撤销不存在的组。

只允许创建本文件；不修改任何源码 / 他人测试 / 文档。
"""

from __future__ import annotations

import ast
import csv
import io
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator

import pytest

from app import config
from app.db import Repository, init_database
from app.duplicate import (
    AuditService,
    DuplicateDetector,
    DuplicateGroupService,
    MergeService,
)
from app.schemas import (
    BizError,
    MailConfigOut,
    ScanRequest,
    SecretOut,
    SettingsIn,
    TransactionQuery,
)
from app.services import (
    ExportService,
    ImportService,
    SettingsService,
    StatsService,
    TransactionService,
)

QA_ROOT: Path = Path(__file__).resolve().parents[2]
APP_DIR: Path = QA_ROOT / "backend" / "app"
FRONTEND_SRC: Path = QA_ROOT / "frontend" / "src"
DUPLICATE_SOURCE: Path = APP_DIR / "duplicate.py"

# 自造时间基线（与实现者自测的 2025-01 完全不同）
BASE: datetime = datetime(2026, 3, 1, 12, 0, 0, tzinfo=timezone(timedelta(hours=8)))

QA_CLEAR_ENV_KEYS: tuple[str, ...] = (
    "BILL_ANALYZER_TIME_WINDOW_DAYS", "BILL_ANALYZER_SIMILARITY_THRESHOLD",
    "BILL_ANALYZER_SAME_SOURCE_PENALTY", "TIME_WINDOW_DAYS",
    "SIMILARITY_THRESHOLD", "TZ", "BILL_ANALYZER_TZ",
)


def qa_ts(day: int = 0, seconds: int = 0) -> int:
    """基线 + day 天 + seconds 秒的 epoch。"""
    return int((BASE + timedelta(days=day, seconds=seconds)).timestamp())


def qa_iso(day: int = 0, seconds: int = 0) -> str:
    """基线 + 偏移的 UTC+8 ISO 字符串。"""
    return (BASE + timedelta(days=day, seconds=seconds)).isoformat(timespec="seconds")


def qa_date(day: int = 0) -> str:
    """基线 + 偏移的 YYYY-MM-DD。"""
    return (BASE + timedelta(days=day)).strftime("%Y-%m-%d")


def qa_csv_time(day: int = 0, seconds: int = 0) -> str:
    """解析器可识别的朴素时间串（无时区后缀）。"""
    return (BASE + timedelta(days=day, seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# 独立夹具（不复用 repo / client 名称）
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def qa_deterministic_env(isolated_environment: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """依赖 conftest 的临时目录隔离，并清除外部 settings 覆盖保证参数确定。"""
    for key in QA_CLEAR_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    yield isolated_environment


@pytest.fixture()
def qa_repo(qa_deterministic_env: Path) -> Iterator[Repository]:
    """已建表的独立 Repository。"""
    init_database()
    repository = Repository()
    try:
        yield repository
    finally:
        repository.close()


@pytest.fixture()
def qa_client(qa_deterministic_env: Path) -> Iterator[Any]:
    """延迟导入 app.main（避开 T05 并行改文件的收集期中间态）。"""
    from fastapi.testclient import TestClient
    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


# ---------------------------------------------------------------------------
# 独立数据构造
# ---------------------------------------------------------------------------
def qa_seed(repo: Repository, specs: list[dict[str, Any]]) -> dict[str, int]:
    """直接落库受控合成交易（imports / raw_transactions / transactions）。

    不经过解析器与导入管线，便于精确控制 occurred_ts、is_deleted、
    is_revoked、duplicate_group_id（恒 NULL）等字段。
    """
    stamp = config.now_iso()
    file_hash = uuid.uuid4().hex
    ids: dict[str, int] = {}
    with repo.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO imports (channel, file_name, file_hash, file_size, status, "
            "total_rows, inserted_rows, created_at) "
            "VALUES ('manual', ?, ?, 0, 'success', ?, ?, ?)",
            (f"qa-{file_hash[:8]}.csv", file_hash, len(specs), len(specs), stamp),
        )
        import_id = int(cur.lastrowid)
        for index, spec in enumerate(specs, start=1):
            day = int(spec.get("day", 0))
            seconds = int(spec.get("seconds", 0))
            source = str(spec.get("source", "wechat"))
            direction = str(spec.get("direction", "expense"))
            serial = spec.get("serial") or f"QA-{source}-{index}-{file_hash[:6]}"
            raw_cur = conn.execute(
                "INSERT INTO raw_transactions (import_id, source, source_row_no, raw_serial_no, "
                "occurred_at_raw, original_amount_signed, original_direction, raw_payload, "
                "created_at, is_revoked) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (
                    import_id, source, index, serial, qa_iso(day, seconds),
                    f"{Decimal(int(spec.get('amount_cent', 3800))) / Decimal(100):.2f}",
                    direction,
                    json.dumps({"qa_seed": True, "original_direction": direction}, ensure_ascii=False),
                    stamp,
                ),
            )
            raw_id = int(raw_cur.lastrowid)
            txn_cur = conn.execute(
                "INSERT INTO transactions (raw_id, import_id, occurred_at, occurred_ts, "
                "occurred_date, amount_cent, direction, merchant, title, source, payment_method, "
                "raw_serial_no, category, category_manual, note, duplicate_group_id, is_deleted, "
                "is_revoked, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, NULL, ?, ?, ?, ?)",
                (
                    raw_id, import_id, qa_iso(day, seconds), qa_ts(day, seconds), qa_date(day),
                    int(spec.get("amount_cent", 3800)), direction,
                    str(spec.get("merchant", "QA商户")), str(spec.get("title", "QA消费")),
                    source, str(spec.get("method", "")), serial,
                    str(spec.get("category", "其他")), str(spec.get("note", "")),
                    int(spec.get("is_deleted", 0)), int(spec.get("is_revoked", 0)),
                    stamp, stamp,
                ),
            )
            ids[str(spec["key"])] = int(txn_cur.lastrowid)
    return ids


def qa_snapshot(repo: Repository) -> dict[str, list[dict[str, Any]]]:
    """两张业务表全表逐字段快照（含 updated_at / duplicate_group_id）。"""
    return {
        "transactions": repo.query("SELECT * FROM transactions ORDER BY id ASC"),
        "raw_transactions": repo.query("SELECT * FROM raw_transactions ORDER BY id ASC"),
    }


def qa_effective_ids(repo: Repository) -> set[int]:
    """有效口径视图当前包含的 txn id 集合。"""
    return {int(row["id"]) for row in repo.query("SELECT id FROM v_effective_transactions")}


def qa_insert_group(
    repo: Repository, status: str, member_ids: list[int], representative: int | None,
    score: float = 0.9,
) -> int:
    """手工构造任意状态的重复组（可模拟 undone 组仍带成员等边界）。"""
    stamp = config.now_iso()
    with repo.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO duplicate_groups (status, score, reasons, representative_txn_id, "
            "member_count, created_at, updated_at, decided_by) "
            "VALUES (?, ?, '[]', ?, ?, ?, ?, 'user')",
            (status, score, representative, len(member_ids), stamp, stamp),
        )
        group_id = int(cur.lastrowid)
        for txn_id in member_ids:
            role = "representative" if txn_id == representative else "member"
            conn.execute(
                "INSERT INTO duplicate_group_members (group_id, txn_id, role, score, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (group_id, txn_id, role, score, stamp),
            )
    return group_id


QA_CSV_HEADER: list[str] = [
    "交易时间", "交易类型", "交易对方", "商品", "收/支", "金额(元)",
    "支付方式", "当前状态", "交易单号", "商户单号", "备注",
]


def qa_write_wechat_csv(
    path: Path, rows: list[list[str]], encoding: str = "gbk",
    preamble: list[list[str]] | None = None,
) -> None:
    """生成带多行中文说明头的微信 CSV（默认 GBK，QA 自造）。"""
    header_lines = preamble or [
        ["微信支付账单明细（QA 独立合成数据，脱敏）"],
        ["账号：qa@example.invalid"],
        ["导出时间：2026-03-10 10:00:00"],
        ["说明：金额恒正，方向以收/支列表达"],
        ["------------------------"],
    ]
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerows(header_lines)
    writer.writerow(QA_CSV_HEADER)
    writer.writerows(rows)
    path.write_bytes(buffer.getvalue().encode(encoding))


# ---------------------------------------------------------------------------
# 1. VIEW v_effective_transactions 语义（本轮最重要）
# ---------------------------------------------------------------------------
class TestEffectiveViewSemantics:
    """统计口径完全由「组状态 + 成员关系」NOT EXISTS 驱动。"""

    def test_view_sql_uses_members_not_txn_group_column(self, qa_repo: Repository) -> None:
        definition = str(qa_repo.scalar(
            "SELECT sql FROM sqlite_master WHERE name = 'v_effective_transactions'"
        ))
        assert "NOT EXISTS" in definition
        assert "duplicate_group_members" in definition
        assert "duplicate_groups" in definition
        # 口径不得依赖 transactions.duplicate_group_id（该列恒 NULL）
        assert "t.duplicate_group_id" not in definition
        assert "direction <> 'neutral'" in definition or "direction != 'neutral'" in definition

    def test_non_merged_statuses_never_change_statistics(self, qa_repo: Repository) -> None:
        ids = qa_seed(qa_repo, [
            {"key": f"s{i}", "amount_cent": 1000 + i * 7, "day": i,
             "serial": f"QA-STATUS-{i}"} for i in range(1, 9)
        ])
        all_ids = set(ids.values())
        assert qa_effective_ids(qa_repo) == all_ids  # 初始 8 笔全部有效

        pairs = [(1, 2), (3, 4), (5, 6), (7, 8)]
        for status, (i, j) in zip(("pending", "split", "ignored", "undone"), pairs):
            qa_insert_group(qa_repo, status, [ids[f"s{i}"], ids[f"s{j}"]], ids[f"s{i}"])

        # pending / split / ignored / undone 均不排除任何成员（undone 仍保留成员关系的极端态）
        assert qa_effective_ids(qa_repo) == all_ids
        assert int(qa_repo.scalar("SELECT COUNT(*) FROM v_effective_transactions")) == 8

        # 仅把其中一组置 merged -> 只排除该组非代表行
        gid = int(qa_repo.scalar(
            "SELECT id FROM duplicate_groups WHERE status = 'pending' LIMIT 1"
        ))
        with qa_repo.transaction() as conn:
            conn.execute(
                "UPDATE duplicate_groups SET status = 'merged', representative_txn_id = ? WHERE id = ?",
                (ids["s1"], gid),
            )
        expected = all_ids - {ids["s2"]}
        assert qa_effective_ids(qa_repo) == expected
        assert int(qa_repo.scalar("SELECT COUNT(*) FROM v_effective_transactions")) == 7

    def test_merged_keeps_only_representative_and_null_rep_is_noop(self, qa_repo: Repository) -> None:
        ids = qa_seed(qa_repo, [
            {"key": "a", "amount_cent": 4200, "day": 0, "serial": "QA-MR-A"},
            {"key": "b", "amount_cent": 4200, "day": 1, "serial": "QA-MR-B"},
            {"key": "c", "amount_cent": 4200, "day": 2, "serial": "QA-MR-C"},
        ])
        gid = qa_insert_group(qa_repo, "merged", [ids["a"], ids["b"], ids["c"]], ids["a"])
        assert qa_effective_ids(qa_repo) == {ids["a"]}

        # representative_txn_id IS NULL 是视图的护栏：NULL 时不得误删任何行
        with qa_repo.transaction() as conn:
            conn.execute(
                "UPDATE duplicate_groups SET representative_txn_id = NULL WHERE id = ?", (gid,)
            )
        assert qa_effective_ids(qa_repo) == {ids["a"], ids["b"], ids["c"]}

        # 显式指定成员 b 为代表 -> 只保留 b
        with qa_repo.transaction() as conn:
            conn.execute(
                "UPDATE duplicate_groups SET representative_txn_id = ? WHERE id = ?",
                (ids["b"], gid),
            )
        assert qa_effective_ids(qa_repo) == {ids["b"]}

    def test_transaction_in_multiple_groups_is_not_double_counted(self, qa_repo: Repository) -> None:
        ids = qa_seed(qa_repo, [
            {"key": "x", "amount_cent": 8800, "day": 0, "serial": "QA-MG-X"},
            {"key": "y", "amount_cent": 7700, "day": 1, "serial": "QA-MG-Y"},
            {"key": "z", "amount_cent": 6600, "day": 2, "serial": "QA-MG-Z"},
            {"key": "w", "amount_cent": 5500, "day": 3, "serial": "QA-MG-W"},
        ])
        # X 同时属于 A(代表=X) 与 B(代表=Z)：应被 B 排除一次，且视图不产生重复行
        qa_insert_group(qa_repo, "merged", [ids["x"], ids["y"]], ids["x"])
        qa_insert_group(qa_repo, "merged", [ids["x"], ids["z"]], ids["z"])

        rows = qa_repo.query("SELECT id FROM v_effective_transactions")
        assert len(rows) == len({int(row["id"]) for row in rows})  # 无重复计数
        assert qa_effective_ids(qa_repo) == {ids["z"], ids["w"]}

        # A 置 undone（成员关系仍在）-> Y 回归，X 仍被 B 排除
        with qa_repo.transaction() as conn:
            conn.execute(
                "UPDATE duplicate_groups SET status = 'undone' "
                "WHERE status = 'merged' AND representative_txn_id = ?", (ids["x"],)
            )
        assert qa_effective_ids(qa_repo) == {ids["y"], ids["z"], ids["w"]}

    def test_neutral_deleted_revoked_always_excluded(self, qa_repo: Repository) -> None:
        ids = qa_seed(qa_repo, [
            {"key": "ok", "amount_cent": 1234, "day": 0, "serial": "QA-EX-OK"},
            {"key": "neutral", "amount_cent": 9999, "day": 0, "direction": "neutral",
             "serial": "QA-EX-N"},
            {"key": "deleted", "amount_cent": 8888, "day": 0, "is_deleted": 1,
             "serial": "QA-EX-D"},
            {"key": "revoked", "amount_cent": 7777, "day": 0, "is_revoked": 1,
             "serial": "QA-EX-R"},
        ])
        # 即使把三者塞进 merged 组、且指定 neutral 行为代表，也必须全部排除
        qa_insert_group(
            qa_repo, "merged",
            [ids["neutral"], ids["deleted"], ids["revoked"]], ids["neutral"],
        )
        assert qa_effective_ids(qa_repo) == {ids["ok"]}
        assert int(qa_repo.scalar("SELECT COUNT(*) FROM transactions")) == 4  # 原始行仍在表中

    def test_zero_amount_long_merchant_and_empty_db(self, qa_repo: Repository) -> None:
        # 空库边界
        assert qa_effective_ids(qa_repo) == set()
        overview = StatsService(qa_repo).overview()
        assert (overview.txn_count, overview.total_income, overview.total_expense) == (0, "0.00", "0.00")
        assert ExportService(qa_repo).build_csv().startswith(b"\xef\xbb\xbf")

        long_merchant = "QA超长商户名" * 100  # 600 字符
        ids = qa_seed(qa_repo, [
            {"key": "zero", "amount_cent": 0, "day": 0, "merchant": long_merchant,
             "serial": "QA-EDGE-ZERO"},
            {"key": "normal", "amount_cent": 1, "day": 1, "serial": "QA-EDGE-ONE"},
        ])
        assert qa_effective_ids(qa_repo) == {ids["zero"], ids["normal"]}
        csv_text = ExportService(qa_repo).build_csv().decode("utf-8-sig")
        reader = list(csv.reader(io.StringIO(csv_text)))
        assert len(reader) == 3
        assert any(row[1] == "0.00" and row[3] == long_merchant for row in reader[1:])
        assert StatsService(qa_repo).overview().total_expense == "0.01"


# ---------------------------------------------------------------------------
# 2. C6「重复检测不改数据」
# ---------------------------------------------------------------------------
class TestNoDataMutationC6:
    """scan / merge / undo / 重新 scan 四时点全表逐字段零变化。"""

    def test_four_stage_full_table_snapshot_identical(self, qa_repo: Repository) -> None:
        ids = qa_seed(qa_repo, [
            {"key": "wx", "source": "wechat", "amount_cent": 3800, "day": 0,
             "merchant": "QA咖啡店", "title": "拿铁", "serial": "QA-C6-W",
             "method": "招商银行(1234)"},
            {"key": "cmb", "source": "cmb", "amount_cent": 3800, "day": 3,
             "merchant": "QA咖啡店", "title": "拿铁", "serial": "QA-C6-C",
             "method": "招商银行(1234)"},
            {"key": "solo", "source": "alipay", "amount_cent": 9900, "day": 1,
             "merchant": "QA书店", "serial": "QA-C6-S"},
        ])
        baseline = qa_snapshot(qa_repo)

        first = DuplicateDetector(qa_repo).scan(ScanRequest(scope="full"))
        assert first.new_groups == 1
        assert qa_snapshot(qa_repo) == baseline, "scan 后交易行/原始行被改动"

        group_id = int(qa_repo.scalar("SELECT id FROM duplicate_groups LIMIT 1"))
        _, audit_id = MergeService(qa_repo).merge(group_id, note="QA-C6")
        assert qa_snapshot(qa_repo) == baseline, "merge 后交易行/原始行被改动"

        assert AuditService(qa_repo).undo(audit_id).verified is True
        assert qa_snapshot(qa_repo) == baseline, "undo 后交易行/原始行被改动"

        DuplicateDetector(qa_repo).scan(ScanRequest(scope="full"))
        assert qa_snapshot(qa_repo) == baseline, "重新 scan 后交易行/原始行被改动"

        # duplicate_group_id 全程恒为 NULL
        assert all(
            row["duplicate_group_id"] is None for row in baseline["transactions"]
        )
        assert int(qa_repo.scalar(
            "SELECT COUNT(*) FROM transactions WHERE duplicate_group_id IS NOT NULL"
        )) == 0
        assert {ids["wx"], ids["cmb"]} <= qa_effective_ids(qa_repo)

    def test_source_has_no_transaction_writes_or_auto_merge_path(self) -> None:
        source = DUPLICATE_SOURCE.read_text(encoding="utf-8")
        forbidden = re.compile(
            r"\b(?:UPDATE|INSERT\s+INTO|DELETE\s+FROM|REPLACE\s+INTO)\s+(?:raw_)?transactions\b",
            re.IGNORECASE,
        )
        assert forbidden.search(source) is None, "duplicate.py 存在对交易表/原始表的写语句"

        detector_region = source[source.index("class DuplicateDetector"):source.index("def build_reasons")]
        assert "SET status = 'merged'" not in detector_region
        # 检测阶段不得直接调 MergeService；自动合并统一走 AutoMergeService 单入口
        assert not re.search(
            r"(?<!Auto)MergeService\s*\(", detector_region
        ), "检测阶段直接调用合并服务"
        assert "def silent_delete" not in source, "不得存在静默删除路径"
        assert source.count("class AutoMergeService") == 1, "自动合并只能有一个入口"

        merge_region = source[source.index("class MergeService"):]
        assert merge_region.count("SET status = 'merged'") == 1, "merged 只能由人工合并写入一次"
        # 仅 duplicate_groups / duplicate_group_members / suppressions / audits 被写
        assert "INSERT INTO transactions" not in source
        assert "INSERT INTO raw_transactions" not in source

    def test_undo_rejects_missing_group_and_non_merge_audit(self, qa_repo: Repository) -> None:
        # 撤销不存在的审计 -> 3001
        with pytest.raises(BizError) as missing:
            AuditService(qa_repo).undo(987654)
        assert missing.value.code == 3001

        qa_seed(qa_repo, [
            {"key": "a", "amount_cent": 3800, "day": 0, "merchant": "QA咖啡店",
             "serial": "QA-U-A", "method": "招商银行(1234)"},
            {"key": "b", "source": "cmb", "amount_cent": 3800, "day": 3,
             "merchant": "QA咖啡店", "serial": "QA-U-B", "method": "招商银行(1234)"},
        ])
        DuplicateDetector(qa_repo).scan(ScanRequest(scope="full"))
        detect_audit = int(qa_repo.scalar(
            "SELECT id FROM merge_audits WHERE action = 'detect' ORDER BY id DESC LIMIT 1"
        ))
        with pytest.raises(BizError) as not_mergeable:
            AuditService(qa_repo).undo(detect_audit)
        assert not_mergeable.value.code == 3002  # 快照缺失 / 组非 merged


# ---------------------------------------------------------------------------
# 3. C1/C2/Q7 检测边界
# ---------------------------------------------------------------------------
class TestDuplicateDetectionBoundaries:
    """金额/窗口/同源惩罚/四类理由/设置重扫生效。"""

    def _pair(self, qa_repo: Repository, day_b: int, seconds_b: int = 0,
              amount_b: int = 3800, source_b: str = "cmb") -> dict[str, int]:
        return qa_seed(qa_repo, [
            {"key": "a", "source": "wechat", "amount_cent": 3800, "day": 0,
             "merchant": "QA咖啡店", "title": "拿铁", "serial": "QA-B-A",
             "method": "招商银行(1234)"},
            {"key": "b", "source": source_b, "amount_cent": amount_b,
             "day": day_b, "seconds": seconds_b, "merchant": "QA咖啡店",
             "title": "拿铁", "serial": "QA-B-B", "method": "招商银行(1234)"},
        ])

    def test_c1_three_day_cross_source_group_with_four_reasons(self, qa_repo: Repository) -> None:
        ids = self._pair(qa_repo, day_b=3)
        result = DuplicateDetector(qa_repo).scan(ScanRequest(scope="full"))
        assert result.new_groups == 1
        assert result.candidates >= 1

        group = qa_repo.query_one("SELECT * FROM duplicate_groups")
        assert group is not None and group["status"] == "pending"
        assert float(group["score"]) >= 0.75
        assert int(group["representative_txn_id"]) == ids["a"]  # 最早 occurred_ts
        reasons = json.loads(str(group["reasons"]))
        keys = {str(item.get("key", "")) for item in reasons}
        assert {"amount_equal", "time_diff", "text_similarity", "cross_source"} <= keys
        assert any(item.get("key") == "cross_source" and item.get("label") == "跨来源"
                   for item in reasons)
        assert any("3.00" in str(item.get("label", "")) for item in reasons)
        members = {int(row["txn_id"]) for row in qa_repo.query(
            "SELECT txn_id FROM duplicate_group_members"
        )}
        assert members == {ids["a"], ids["b"]}
        assert qa_effective_ids(qa_repo) == {ids["a"], ids["b"]}  # pending 不改口径

    def test_amount_diff_one_cent_is_rejected(self, qa_repo: Repository) -> None:
        self._pair(qa_repo, day_b=0, amount_b=3801)
        result = DuplicateDetector(qa_repo).scan(ScanRequest(scope="full"))
        assert result.candidates == 0 and result.new_groups == 0

    def test_window_boundary_3_days_in_4_days_and_plus_one_second_out(self, qa_repo: Repository) -> None:
        # 恰好 3 天（259200 秒）：窗口内，成组
        self._pair(qa_repo, day_b=3)
        assert DuplicateDetector(qa_repo).scan(ScanRequest(scope="full")).new_groups == 1

    def test_window_4_days_and_3_days_plus_one_second_rejected(self, qa_repo: Repository) -> None:
        # 4 天：G2 淘汰
        self._pair(qa_repo, day_b=4)
        assert DuplicateDetector(qa_repo).scan(ScanRequest(scope="full")).new_groups == 0

    def test_window_plus_one_second_rejected(self, qa_repo: Repository) -> None:
        # 3 天 + 1 秒：严格 > 窗口，淘汰
        self._pair(qa_repo, day_b=3, seconds_b=1)
        result = DuplicateDetector(qa_repo).scan(ScanRequest(scope="full"))
        assert result.candidates == 0 and result.new_groups == 0

    def test_same_source_same_day_suppressed_by_g6_and_penalty(self, qa_repo: Repository) -> None:
        # 同源、同金额、同日、均无流水号 -> 0.75*0.85=0.6375 < 0.75，不成组
        qa_seed(qa_repo, [
            {"key": "a", "source": "wechat", "amount_cent": 3800, "day": 0,
             "merchant": "QA咖啡店", "title": "拿铁", "serial": None},
            {"key": "b", "source": "wechat", "amount_cent": 3800, "day": 0,
             "merchant": "QA咖啡店", "title": "拿铁", "serial": None},
        ])
        assert DuplicateDetector(qa_repo).scan(ScanRequest(scope="full")).new_groups == 0

    def test_same_source_different_serials_g6_rejected(self, qa_repo: Repository) -> None:
        qa_seed(qa_repo, [
            {"key": "a", "source": "wechat", "amount_cent": 3800, "day": 0,
             "merchant": "QA咖啡店", "serial": "QA-G6-A"},
            {"key": "b", "source": "wechat", "amount_cent": 3800, "day": 0,
             "merchant": "QA咖啡店", "serial": "QA-G6-B"},
        ])
        assert DuplicateDetector(qa_repo).scan(ScanRequest(scope="full")).new_groups == 0

    def test_settings_window_and_threshold_take_effect_on_rescan(self, qa_repo: Repository) -> None:
        # Δ=4 天，默认窗口 3 天 -> 不成组
        self._pair(qa_repo, day_b=4)
        assert DuplicateDetector(qa_repo).scan(ScanRequest(scope="full")).candidates == 0

        SettingsService(qa_repo).update(SettingsIn(time_window_days=5))
        widened = DuplicateDetector(qa_repo).scan(ScanRequest(scope="full"))
        assert widened.candidates >= 1 and widened.new_groups == 1
        assert int(qa_repo.scalar("SELECT COUNT(*) FROM duplicate_groups")) == 1

        # 阈值抬高到 0.99 -> 同一对不再达阈值，候选边归零，且不新增组
        SettingsService(qa_repo).update(SettingsIn(similarity_threshold=0.99))
        raised = DuplicateDetector(qa_repo).scan(ScanRequest(scope="full"))
        assert raised.candidates == 0 and raised.new_groups == 0
        assert int(qa_repo.scalar("SELECT COUNT(*) FROM duplicate_groups")) == 1


# ---------------------------------------------------------------------------
# 4. C3/C5 合并与撤销
# ---------------------------------------------------------------------------
class TestMergeUndo:
    """merge 后统计下降、undo 后逐字段恢复。"""

    def test_merge_drops_stats_and_undo_restores_everything(self, qa_repo: Repository) -> None:
        ids = qa_seed(qa_repo, [
            {"key": "a", "source": "wechat", "amount_cent": 3800, "day": 0,
             "merchant": "QA咖啡店", "title": "拿铁", "serial": "QA-MU-A",
             "method": "招商银行(1234)"},
            {"key": "b", "source": "cmb", "amount_cent": 3800, "day": 3,
             "merchant": "QA咖啡店", "title": "拿铁", "serial": "QA-MU-B",
             "method": "招商银行(1234)"},
            {"key": "c", "source": "alipay", "amount_cent": 9900, "day": 1,
             "merchant": "QA书店", "serial": "QA-MU-C"},
        ])
        baseline = qa_snapshot(qa_repo)
        stats = StatsService(qa_repo)
        before = stats.overview()
        assert (before.txn_count, before.total_expense, before.merged_saved_count) == (3, "175.00", 0)

        DuplicateDetector(qa_repo).scan(ScanRequest(scope="full"))
        group_id = int(qa_repo.scalar("SELECT id FROM duplicate_groups LIMIT 1"))
        group, audit_id = MergeService(qa_repo).merge(group_id, note="QA 合并")
        assert group.status == "merged" and group.representative_txn_id == ids["a"]

        after = stats.overview()
        assert (after.txn_count, after.total_expense, after.merged_saved_count) == (2, "137.00", 1)
        assert Decimal(before.total_expense) - Decimal(after.total_expense) == Decimal("38.00")
        assert qa_effective_ids(qa_repo) == {ids["a"], ids["c"]}
        assert int(qa_repo.scalar("SELECT COUNT(*) FROM transactions")) == 3
        assert int(qa_repo.scalar("SELECT COUNT(*) FROM raw_transactions")) == 3
        assert qa_snapshot(qa_repo) == baseline

        # only_merged 筛选只返回代表行（标记由成员关系派生，DB 列仍 NULL）
        merged_only = TransactionService(qa_repo).list(TransactionQuery(merged_only=True))
        assert merged_only["total"] == 1 and merged_only["items"][0].id == ids["a"]

        undo = AuditService(qa_repo).undo(audit_id)
        assert undo.verified is True and undo.restored_members == 2 and undo.status == "undone"
        restored = stats.overview()
        assert (restored.txn_count, restored.total_expense, restored.merged_saved_count) == (3, "175.00", 0)
        assert qa_effective_ids(qa_repo) == {ids["a"], ids["b"], ids["c"]}
        assert qa_snapshot(qa_repo) == baseline
        assert int(qa_repo.scalar("SELECT COUNT(*) FROM duplicate_group_members")) == 0
        assert qa_repo.scalar(
            "SELECT representative_txn_id FROM duplicate_groups WHERE id = ?", (group_id,)
        ) is None

    def test_merge_empty_group_rejected(self, qa_repo: Repository) -> None:
        ids = qa_seed(qa_repo, [{"key": "only", "amount_cent": 100, "day": 0,
                                "serial": "QA-EMPTY-G"}])
        gid = qa_insert_group(qa_repo, "pending", [ids["only"]], ids["only"])
        with pytest.raises(BizError) as err:
            MergeService(qa_repo).merge(gid)
        assert err.value.code == 3001
        assert qa_effective_ids(qa_repo) == {ids["only"]}

    def test_all_neutral_database_has_zero_effective_rows(self, qa_repo: Repository) -> None:
        qa_seed(qa_repo, [
            {"key": f"n{i}", "amount_cent": 100 + i, "day": i, "direction": "neutral",
             "serial": f"QA-NEU-{i}"} for i in range(3)
        ])
        assert int(qa_repo.scalar("SELECT COUNT(*) FROM transactions")) == 3
        assert qa_effective_ids(qa_repo) == set()
        overview = StatsService(qa_repo).overview()
        assert overview.txn_count == 0 and overview.total_expense == "0.00"
        assert StatsService(qa_repo).by_category() == []
        assert len(list(csv.reader(io.StringIO(
            ExportService(qa_repo).build_csv().decode("utf-8-sig")
        )))) == 1  # 仅表头


# ---------------------------------------------------------------------------
# 5. B2/B3/B4 导入
# ---------------------------------------------------------------------------
class TestImportNormalization:
    """文件哈希幂等、流水号幂等、方向/退款/还款、GBK 说明头。"""

    @staticmethod
    def _rows(prefix: str, count: int) -> list[list[str]]:
        return [
            [qa_csv_time(day=i), "商户消费", f"QA店铺{i}", "日用品", "支出",
             f"{i + 1}.00", "零钱", "支付成功", f"{prefix}-{i:03d}", f"M{i}", ""]
            for i in range(count)
        ]

    def test_same_file_twice_second_inserted_zero(self, qa_repo: Repository, tmp_path: Path) -> None:
        path = tmp_path / "qa_微信账单_幂等.csv"
        qa_write_wechat_csv(path, self._rows("QA-IDEM", 4))
        service = ImportService(qa_repo)
        first = service.run([path])
        assert first.files[0].status == "success" and first.files[0].inserted_rows == 4
        second = service.run([path])
        assert second.files[0].status == "skipped" and second.files[0].inserted_rows == 0
        assert int(qa_repo.scalar("SELECT COUNT(*) FROM transactions")) == 4
        assert int(qa_repo.scalar("SELECT COUNT(*) FROM raw_transactions")) == 4
        assert int(qa_repo.scalar(
            "SELECT COUNT(*) FROM transactions WHERE duplicate_group_id IS NOT NULL"
        )) == 0

    def test_two_files_same_serial_inserts_only_one(self, qa_repo: Repository, tmp_path: Path) -> None:
        first = tmp_path / "qa_微信账单_A.csv"
        second = tmp_path / "qa_微信账单_B.csv"
        qa_write_wechat_csv(first, self._rows("QA-SAME", 2))
        qa_write_wechat_csv(second, [
            [qa_csv_time(day=7), "商户消费", "QA另一店", "图书", "支出", "9.00",
             "零钱", "支付成功", "QA-SAME-000", "MX", ""],  # 与 A 相同流水号
            [qa_csv_time(day=8), "商户消费", "QA另一店", "图书", "支出", "11.00",
             "零钱", "支付成功", "QA-UNIQUE-001", "MY", ""],
        ])
        batch = ImportService(qa_repo).run([first, second])
        assert batch.files[0].inserted_rows == 2
        assert batch.files[1].inserted_rows == 1 and batch.files[1].skipped_rows == 1
        assert int(qa_repo.scalar("SELECT COUNT(*) FROM transactions")) == 3
        assert int(qa_repo.scalar(
            "SELECT COUNT(*) FROM transactions WHERE raw_serial_no = 'QA-SAME-000'"
        )) == 1

    def test_direction_amount_refund_neutral_and_raw_payload(self, qa_repo: Repository,
                                                            tmp_path: Path) -> None:
        path = tmp_path / "qa_微信账单_方向.csv"
        qa_write_wechat_csv(path, [
            [qa_csv_time(day=0), "商户消费", "QA咖啡店", "拿铁", "支出", "-38.00",
             "零钱", "支付成功", "QA-DIR-EXP", "M1", ""],
            [qa_csv_time(day=1), "收入", "QA公司", "工资", "收入", "8000.00",
             "零钱", "已存入", "QA-DIR-INC", "M2", ""],
            [qa_csv_time(day=2), "退款", "QA电商", "退货退款", "支出", "25.00",
             "零钱", "退款成功", "QA-DIR-REF", "M3", ""],
            [qa_csv_time(day=3), "信用卡还款", "QA银行", "还款", "不计收支", "500.00",
             "零钱", "还款成功", "QA-DIR-REP", "M4", ""],
            [qa_csv_time(day=4), "转账", "QA好友", "转账", "不计收支", "80.00",
             "零钱", "转账成功", "QA-DIR-TRF", "M5", ""],
        ])
        batch = ImportService(qa_repo).run([path])
        assert batch.files[0].inserted_rows == 5

        by_serial = {
            str(row["raw_serial_no"]): row
            for row in qa_repo.query("SELECT * FROM transactions")
        }
        assert all(int(row["amount_cent"]) >= 0 for row in by_serial.values())
        assert by_serial["QA-DIR-EXP"]["direction"] == "expense"
        assert int(by_serial["QA-DIR-EXP"]["amount_cent"]) == 3800  # 金额恒正
        assert by_serial["QA-DIR-INC"]["direction"] == "income"
        assert by_serial["QA-DIR-REF"]["direction"] == "income"
        assert by_serial["QA-DIR-REF"]["category"] == "退款"
        assert by_serial["QA-DIR-REP"]["direction"] == "neutral"
        assert by_serial["QA-DIR-TRF"]["direction"] == "neutral"

        raw_rows = {
            str(row["raw_serial_no"]): row
            for row in qa_repo.query("SELECT * FROM raw_transactions")
        }
        refund_payload = json.loads(str(raw_rows["QA-DIR-REF"]["raw_payload"]))
        assert refund_payload["fields"]["direction_raw"] == "支出"
        assert refund_payload["is_refund"] is True
        assert raw_rows["QA-DIR-REF"]["original_direction"] == "支出"
        assert raw_rows["QA-DIR-REP"]["original_direction"] == "不计收支"
        assert "还款" in str(raw_rows["QA-DIR-REP"]["raw_payload"])
        assert qa_effective_ids(qa_repo) == {
            int(by_serial[s]["id"]) for s in ("QA-DIR-EXP", "QA-DIR-INC", "QA-DIR-REF")
        }

    def test_gbk_preamble_parses_and_garbled_bytes_fail_gracefully(
        self, qa_repo: Repository, tmp_path: Path
    ) -> None:
        good = tmp_path / "qa_微信账单_GBK.csv"
        qa_write_wechat_csv(good, self._rows("QA-GBK", 2), encoding="gbk")
        parsed = ImportService(qa_repo).run([good])
        assert parsed.files[0].status == "success" and parsed.files[0].inserted_rows == 2
        merchants = {str(row["merchant"]) for row in qa_repo.query("SELECT merchant FROM transactions")}
        assert "QA店铺0" in merchants  # GBK 中文说明头 + 数据均正确解码

        garbled = tmp_path / "qa_微信账单_乱码.csv"
        garbled.write_bytes(b"\xff\xfe\x00\x80\x81not-a-valid-bill\xff")
        valid = tmp_path / "qa_微信账单_正常.csv"
        qa_write_wechat_csv(valid, self._rows("QA-OK", 1))
        batch = ImportService(qa_repo).run([garbled, valid])
        assert batch.files[0].status == "failed"
        assert batch.files[0].code in (2001, 2002)
        assert batch.files[1].status == "success"  # 单文件失败不中断批次
        assert int(qa_repo.scalar("SELECT COUNT(*) FROM transactions")) == 3

    def test_fractional_cents_round_half_up(self, qa_repo: Repository, tmp_path: Path) -> None:
        path = tmp_path / "qa_微信账单_分厘.csv"
        qa_write_wechat_csv(path, [
            [qa_csv_time(day=0), "商户消费", "QA小店", "A", "支出", "0.01",
             "零钱", "支付成功", "QA-CENT-1", "M1", ""],
            [qa_csv_time(day=1), "商户消费", "QA小店", "B", "支出", "0.005",
             "零钱", "支付成功", "QA-CENT-2", "M2", ""],
            [qa_csv_time(day=2), "商户消费", "QA小店", "C", "支出", "1.005",
             "零钱", "支付成功", "QA-CENT-3", "M3", ""],
            [qa_csv_time(day=3), "商户消费", "QA小店", "D", "支出", "0.03",
             "零钱", "支付成功", "QA-CENT-4", "M4", ""],
        ])
        ImportService(qa_repo).run([path])
        cents = sorted(int(row["amount_cent"]) for row in qa_repo.query(
            "SELECT amount_cent FROM transactions"
        ))
        assert cents == [1, 1, 3, 101]  # ROUND_HALF_UP，整数分，无浮点
        assert StatsService(qa_repo).overview().total_expense == "1.06"


# ---------------------------------------------------------------------------
# 6. D1/D2/D4 统计与导出
# ---------------------------------------------------------------------------
class TestStatsAndExport:
    """看板 = 明细 = 导出 CSV 反向求和；占比 100%；BOM；整数分聚合。"""

    def test_overview_matches_csv_reverse_sum_under_same_filter(self, qa_repo: Repository) -> None:
        qa_seed(qa_repo, [
            {"key": "e1", "amount_cent": 1, "day": 0, "category": "餐饮",
             "serial": "QA-STAT-1", "source": "wechat"},
            {"key": "e2", "amount_cent": 3, "day": 1, "category": "交通",
             "serial": "QA-STAT-2", "source": "alipay"},
            {"key": "e3", "amount_cent": 101, "day": 2, "category": "购物",
             "serial": "QA-STAT-3", "source": "cmb"},
            {"key": "i1", "amount_cent": 250, "day": 3, "direction": "income",
             "category": "收入", "serial": "QA-STAT-4", "source": "wechat"},
            {"key": "r1", "amount_cent": 55, "day": 4, "direction": "income",
             "category": "退款", "serial": "QA-STAT-5", "source": "wechat"},
            {"key": "n1", "amount_cent": 9999, "day": 5, "direction": "neutral",
             "category": "转账", "serial": "QA-STAT-6", "source": "wechat"},
        ])
        stats = StatsService(qa_repo)
        overview = stats.overview()
        assert (overview.txn_count, overview.total_expense, overview.total_income,
                overview.net_amount) == (5, "1.05", "3.05", "2.00")

        exported = ExportService(qa_repo).build_csv()
        assert exported[:3] == b"\xef\xbb\xbf"
        reader = list(csv.reader(io.StringIO(exported.decode("utf-8-sig"))))
        assert len(reader) == 6  # 表头 + 5 行有效
        assert reader[0][0] == "交易时间" and reader[0][1] == "金额"
        income_sum = sum(Decimal(row[1]) for row in reader[1:] if row[2] == "income")
        expense_sum = sum(Decimal(row[1]) for row in reader[1:] if row[2] == "expense")
        assert income_sum == Decimal(overview.total_income)
        assert expense_sum == Decimal(overview.total_expense)
        assert all(row[2] != "neutral" for row in reader[1:])
        assert any(row[1] == "0.01" for row in reader[1:])
        assert any(row[1] == "1.01" for row in reader[1:])  # 1.005 四舍五入后无浮点误差

        # D2：分类占比合计 100%（6 位小数显示舍入，容差 1e-4），neutral 不进分母
        slices = stats.by_category()
        assert abs(sum(item.ratio for item in slices) - 1.0) <= 1e-4
        # 只统计支出：合计 == 总支出（收入 3.05 不再混进分母）
        assert sum(Decimal(item.amount) for item in slices) == expense_sum == Decimal("1.05")
        assert all(item.direction != "neutral" for item in slices)
        assert abs(sum(item.ratio for item in stats.by_source()) - 1.0) <= 1e-4

        # D1/D4：同一筛选下 看板 / 明细 / 导出 行数完全一致
        query = TransactionQuery(sources=["wechat"], date_from="2026-03-01", date_to="2026-03-10")
        listed = TransactionService(qa_repo).list(query)
        filtered_csv = list(csv.reader(io.StringIO(
            ExportService(qa_repo).build_csv(query).decode("utf-8-sig")
        )))
        assert listed["total"] == stats.overview(query=query).txn_count == len(filtered_csv) - 1
        assert filtered_csv[0][1] == "金额"
        assert all(row[5] == "wechat" for row in filtered_csv[1:])

    def test_export_reflects_merged_group_and_bom(self, qa_repo: Repository) -> None:
        ids = qa_seed(qa_repo, [
            {"key": "a", "amount_cent": 2000, "day": 0, "merchant": "QA咖啡店",
             "serial": "QA-EX-A", "method": "招商银行(1234)"},
            {"key": "b", "source": "cmb", "amount_cent": 2000, "day": 2,
             "merchant": "QA咖啡店", "serial": "QA-EX-B", "method": "招商银行(1234)"},
        ])
        DuplicateDetector(qa_repo).scan(ScanRequest(scope="full"))
        gid = int(qa_repo.scalar("SELECT id FROM duplicate_groups LIMIT 1"))
        MergeService(qa_repo).merge(gid)
        exported = ExportService(qa_repo).build_csv()
        assert exported[:3] == b"\xef\xbb\xbf"
        rows = list(csv.reader(io.StringIO(exported.decode("utf-8-sig"))))
        assert len(rows) == 2
        assert rows[1][10] != ""  # 原始行ID 存在
        assert ids["b"] not in qa_effective_ids(qa_repo)

    def test_empty_export_is_bom_header_only(self, qa_repo: Repository) -> None:
        content = ExportService(qa_repo).build_csv()
        assert content[:3] == b"\xef\xbb\xbf"
        rows = list(csv.reader(io.StringIO(content.decode("utf-8-sig"))))
        assert len(rows) == 1 and rows[0][0] == "交易时间"
        assert StatsService(qa_repo).overview().txn_count == 0
        assert StatsService(qa_repo).by_category() == []


# ---------------------------------------------------------------------------
# 7. API 与错误码
# ---------------------------------------------------------------------------
class TestApiContractAndErrorCodes:
    """统一 {code,data,message}、口令守卫、1001 非法参数。"""

    def test_all_json_endpoints_share_envelope(self, qa_client: Any, qa_repo: Repository) -> None:
        qa_seed(qa_repo, [{"key": "solo", "amount_cent": 1234, "day": 0,
                           "serial": "QA-API-S"}])
        get_paths = (
            "/api/health", "/api/meta/enums", "/api/duplicates",
            "/api/stats/overview", "/api/stats/monthly", "/api/stats/by-category",
            "/api/stats/by-source", "/api/stats/top-merchants", "/api/transactions",
            "/api/imports", "/api/settings", "/api/category-rules", "/api/audits",
        )
        for path in get_paths:
            response = qa_client.get(path)
            assert response.status_code == 200, (path, response.status_code)
            body = response.json()
            assert {"code", "data", "message"} <= set(body.keys()), path
            assert body["code"] == 0 and isinstance(body["message"], str), path

        scan = qa_client.post("/api/duplicates/scan", json={"mode": "full"})
        assert scan.status_code == 200 and scan.json()["code"] == 0
        assert {"code", "data", "message"} <= set(scan.json().keys())

        exported = qa_client.get("/api/exports/transactions.csv")
        assert exported.status_code == 200 and exported.content[:3] == b"\xef\xbb\xbf"
        # 未知 /api 路径也返回统一包装（非裸 404 文本）
        missing = qa_client.get("/api/qa-not-exist")
        assert {"code", "data", "message"} <= set(missing.json().keys())
        assert missing.json()["code"] == 3001

    def test_access_token_health_open_protected_401_1002(self, qa_deterministic_env: Path,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
        # .env.example / 设计文档声明的变量：BILL_ANALYZER_ACCESS_TOKEN
        monkeypatch.delenv("ACCESS_TOKEN", raising=False)
        monkeypatch.setenv("BILL_ANALYZER_ACCESS_TOKEN", "qa-secret-9527")
        from fastapi.testclient import TestClient
        from app.main import create_app

        with TestClient(create_app()) as guarded:
            health = guarded.get("/api/health")
            assert health.status_code == 200 and health.json()["code"] == 0
            assert health.json()["data"]["access_required"] is True
            for path in ("/api/meta/enums", "/api/duplicates", "/api/stats/overview",
                         "/api/transactions", "/api/exports/transactions.csv"):
                denied = guarded.get(path)
                assert denied.status_code == 401, (path, denied.status_code)
                assert denied.json()["code"] == 1002, path
            allowed = guarded.get(
                "/api/stats/overview", headers={"X-Access-Token": "qa-secret-9527"}
            )
            assert allowed.status_code == 200 and allowed.json()["code"] == 0
            wrong = guarded.get(
                "/api/stats/overview", headers={"X-Access-Token": "wrong-token"}
            )
            assert wrong.status_code == 401 and wrong.json()["code"] == 1002

    def test_invalid_params_return_1001(self, qa_client: Any) -> None:
        bad_gets = (
            "/api/transactions?sources=not_a_source",
            "/api/transactions?start_date=not-a-date",
            "/api/transactions?start_date=2026-03-10&end_date=2026-03-01",
            "/api/stats/overview?min_amount=abc",
            "/api/transactions?page=0",
            "/api/duplicates?status=bogus",
        )
        for path in bad_gets:
            body = qa_client.get(path).json()
            assert body["code"] == 1001, (path, body)

        assert qa_client.post("/api/duplicates/scan", json={"scope": "bogus"}).json()["code"] == 1001
        assert qa_client.post("/api/duplicates/scan", json={"scope": "incremental"}).json()["code"] == 1001
        assert qa_client.put("/api/settings", json={"time_window_days": 999}).json()["code"] == 1001
        assert qa_client.post("/api/audits/999999/undo").json()["code"] == 3001

    def test_api_merge_undo_round_trip(self, qa_client: Any, qa_repo: Repository) -> None:
        qa_seed(qa_repo, [
            {"key": "a", "source": "wechat", "amount_cent": 3800, "day": 0,
             "merchant": "QA咖啡店", "serial": "QA-API-A", "method": "招商银行(1234)"},
            {"key": "b", "source": "cmb", "amount_cent": 3800, "day": 3,
             "merchant": "QA咖啡店", "serial": "QA-API-B", "method": "招商银行(1234)"},
        ])
        baseline = qa_snapshot(qa_repo)
        scan = qa_client.post("/api/duplicates/scan", json={"mode": "full"}).json()["data"]
        assert scan["new_groups"] == 1
        assert qa_snapshot(qa_repo) == baseline

        groups = qa_client.get("/api/duplicates").json()["data"]
        assert groups["total"] == 1 and groups["pending_count"] == 1
        gid = int(groups["items"][0]["id"])
        before = qa_client.get("/api/stats/overview").json()["data"]
        assert before["txn_count"] == 2

        merged = qa_client.post(f"/api/duplicates/{gid}/merge", json={"note": "QA"}).json()["data"]
        assert merged["status"] == "merged" and merged["audit_id"] > 0
        assert qa_snapshot(qa_repo) == baseline
        after = qa_client.get("/api/stats/overview").json()["data"]
        assert after["txn_count"] == 1 and after["merged_saved_count"] == 1

        undo = qa_client.post(f"/api/audits/{merged['audit_id']}/undo").json()["data"]
        assert undo["verified"] is True and undo["restored_members"] == 2
        assert qa_snapshot(qa_repo) == baseline
        assert qa_client.get("/api/stats/overview").json()["data"]["txn_count"] == 2


# ---------------------------------------------------------------------------
# 8. F1/F2 静态与功能安全边界
# ---------------------------------------------------------------------------
# 黑名单在运行时拼装：避免测试文件自身含有完整域名字符串而被全仓扫描命中（自指误报）。
def qa_cloud_blocklist() -> tuple[str, ...]:
    """返回第三方云 / 云 OCR 端点域名黑名单（分片拼接）。"""
    fragments = (
        ("api.openai", ".com"), ("oss-", "cn-"), ("aliyuncs", ".com"),
        ("myqcloud", ".com"), ("tencentcloudapi", ".com"), ("amazonaws", ".com"),
        ("googleapis", ".com"), ("azurewebsites", ".net"),
        ("blob.core.windows", ".net"), ("openai.azure", ".com"),
        ("s3.amazonaws", ".com"), ("cloudflare", ".com"), ("ocr.qq", ".com"),
    )
    return tuple("".join(parts) for parts in fragments)
_SKIP_PARTS: frozenset[str] = frozenset(
    {"node_modules", "dist", ".git", "data", "__pycache__", ".pytest_cache", ".venv"}
)
_TEXT_SUFFIXES: frozenset[str] = frozenset(
    {".py", ".ts", ".tsx", ".js", ".jsx", ".json", ".yml", ".yaml",
     ".md", ".txt", ".html", ".css", ".toml", ".cfg", ".ini"}
)
_T05_FILES: frozenset[str] = frozenset({"channels.py", "ocr.py", "mail_service.py"})


class TestSecurityStaticF1F2:
    """凭据不明文进日志、无第三方云上传域名、数据与导出落本地。"""

    def test_log_redaction_filter_masks_credentials(self) -> None:
        cases = (
            "password=hunter2",
            "authorization=abcdef1234567890",
            "Bearer abcdef1234567890",
            "X-Access-Token: qa-secret-value-123",
            "密码=abc12345",
        )
        redactor = config.RedactingFilter()
        for message in cases:
            record = logging.LogRecord("qa", logging.INFO, __file__, 1, message, (), None)
            assert redactor.filter(record) is True
            assert "***REDACTED***" in record.getMessage(), message
            for secret in ("hunter2", "abcdef1234567890", "qa-secret-value-123", "abc12345"):
                assert secret not in record.getMessage(), (message, secret)
        # 登记的运行期敏感值也会被整体替换（覆盖 appkey 等非 key=value 形态）
        config.register_secret("qa-appkey-value-778899")
        record = logging.LogRecord(
            "qa", logging.INFO, __file__, 1, "appkey qa-appkey-value-778899 已加载", (), None
        )
        redactor.filter(record)
        assert "qa-appkey-value-778899" not in record.getMessage()

    def test_no_credential_variable_reaches_log_calls(self) -> None:
        sensitive = {
            "password", "passwd", "pwd", "secret", "secret_cipher", "authorization",
            "appkey", "api_key", "access_token", "zip_password", "pdf_password", "cipher",
        }
        log_methods = {"debug", "info", "warning", "warn", "error", "exception",
                       "critical", "log", "print"}
        offenders: list[str] = []
        for path in sorted(APP_DIR.rglob("*.py")):
            if path.name in _T05_FILES:  # T05 并行开发中，按边界不对其下结论
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(text, filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else (
                    func.id if isinstance(func, ast.Name) else ""
                )
                if name not in log_methods:
                    continue
                for arg in list(node.args) + [kw.value for kw in node.keywords]:
                    for sub in ast.walk(arg):
                        if isinstance(sub, ast.Name) and sub.id.lower() in sensitive:
                            offenders.append(f"{path.name}:{node.lineno}:{sub.id}")
        assert not offenders, f"日志调用出现明文凭据变量：{offenders}"

        # 响应模型不得回显明文凭据字段
        assert "password" not in MailConfigOut.model_fields
        assert "value" not in SecretOut.model_fields
        assert "configured" in SecretOut.model_fields

    def test_no_cloud_domains_and_all_paths_are_local(self, qa_deterministic_env: Path) -> None:
        hits: list[str] = []
        for path in QA_ROOT.rglob("*"):
            if not path.is_file() or any(part in _SKIP_PARTS for part in path.parts):
                continue
            if path.suffix.lower() not in _TEXT_SUFFIXES and path.name not in (
                "Dockerfile", "docker-compose.yml", ".env.example", ".dockerignore"
            ):
                continue
            lowered = path.read_text(encoding="utf-8", errors="ignore").lower()
            for domain in qa_cloud_blocklist():
                if domain in lowered:
                    hits.append(f"{path.relative_to(QA_ROOT)}:{domain}")
        assert not hits, f"发现第三方云域名：{hits}"

        # 运行期源码（后端 + 前端 src）只允许本地地址，杜绝对外请求
        runtime_urls: list[str] = []
        for folder in (APP_DIR, FRONTEND_SRC):
            for path in folder.rglob("*"):
                if not path.is_file() or path.suffix.lower() not in (
                    ".py", ".ts", ".tsx", ".js", ".jsx"
                ):
                    continue
                for url in re.findall(
                    r"https?://[^\s\"'`<>)\]]+",
                    path.read_text(encoding="utf-8", errors="ignore"),
                ):
                    host = re.sub(r"^https?://", "", url).split("/")[0].split(":")[0]
                    if host not in ("127.0.0.1", "localhost", "0.0.0.0"):
                        runtime_urls.append(f"{path.name}:{url}")
        assert not runtime_urls, f"运行期源码出现外部地址：{runtime_urls}"

        data = config.data_dir()
        for local_path in (
            config.db_path(), config.secret_key_path(), config.uploads_dir(),
            config.exports_dir(), config.models_dir(), config.logs_dir(),
        ):
            assert local_path.is_absolute()
            assert local_path == data or data in local_path.parents
        compose = (QA_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        assert "./data:/app/data" in compose  # 数据卷落本地
        assert "s3://" not in compose and "oss://" not in compose
