"""T02 自测：解析器归一化、15 表/视图、导入幂等、REST 契约与统计口径。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app import config, db
from app.parsers import ParseContext, check_extension, detect_source, get_parser, parse_file
from app.parsers.common import (
    ParseError,
    alias_to_field,
    decode_bytes,
    find_header_row,
    probe_encoding,
    read_delimited_rows,
    to_cents,
    to_time_triplet,
)
from app.schemas import CATEGORY_VALUES, SOURCE_VALUES
from app.services import ExportService, ImportContext, ImportService, StatsService

FIXTURES_DIR: Path = Path(__file__).resolve().parent / "fixtures"


def load_labels() -> dict[str, Any]:
    """读取人工标注基准。"""
    return json.loads((FIXTURES_DIR / "labels.json").read_text(encoding="utf-8"))


def assert_rows_match(parsed_rows: list[Any], expected: list[dict[str, Any]], source: str) -> None:
    """逐字段比对解析结果与人工标注基准。"""
    assert len(parsed_rows) == len(expected), f"{source} 解析行数不符"
    for index, (row, exp) in enumerate(zip(parsed_rows, expected)):
        context = f"{source} 第 {index + 1} 行"
        assert row.occurred_date == exp["occurred_date"], context
        assert row.amount_cent == exp["amount_cent"], context
        assert row.direction == exp["direction"], context
        assert row.category == exp["category"], context
        assert row.merchant == exp["merchant"], context
        assert row.title == exp["title"], context
        assert row.raw_serial_no == exp["raw_serial_no"], context
        assert row.payment_method == exp["payment_method"], context
        assert row.original_direction == exp["original_direction"], context
        assert row.source == source, context
        assert row.amount_cent >= 0, context
        assert row.occurred_at.endswith("+08:00"), context


# ---------------------------------------------------------------------------
# 1. 数据库骨架
# ---------------------------------------------------------------------------
def test_schema_15_tables_view_and_migration(client) -> None:
    """15 张表 + v_effective_transactions 视图 + user_version=1。"""
    with db.connect() as connection:
        tables = db.table_names(connection)
        views = db.view_names(connection)
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    assert len(tables) == 15, tables
    assert set(tables) == set(db.TABLE_NAMES)
    assert "v_effective_transactions" in views
    assert version == db.SCHEMA_VERSION >= 2


def test_health_and_meta_enums(client) -> None:
    """不构建前端时 /api/health=200，/api/meta/enums 正常。"""
    health = client.get("/api/health")
    assert health.status_code == 200
    body = health.json()
    assert body["code"] == 0
    assert body["data"]["status"] == "ok"
    assert body["data"]["frontend_available"] is False
    assert body["data"]["access_required"] is False

    enums = client.get("/api/meta/enums")
    assert enums.status_code == 200
    data = enums.json()["data"]
    assert data["sources"] == SOURCE_VALUES
    assert data["categories"] == CATEGORY_VALUES
    assert "退款" in data["categories"]
    assert data["error_codes"]["PARSE_FAILED"] == 2002
    assert "v_effective_transactions" in data["stat_caliber_text"]


def test_degraded_page_when_static_missing(client) -> None:
    """静态目录缺失时首页返回降级提示页，/api 不受影响。"""
    page = client.get("/")
    assert page.status_code == 200
    assert "前端静态资源尚未构建" in page.text
    missing = client.get("/api/not-exist")
    assert missing.status_code == 404
    assert missing.json()["code"] == 3001


# ---------------------------------------------------------------------------
# 2. 公共工具
# ---------------------------------------------------------------------------
def test_probe_encoding_gbk() -> None:
    """微信 CSV 为 GBK，多说明头可定位。"""
    raw = (FIXTURES_DIR / "wechat.csv").read_bytes()
    assert probe_encoding(raw) == "gbk"
    text, encoding = decode_bytes(raw)
    assert encoding == "gbk"
    assert "微信支付账单明细" in text
    rows, _ = read_delimited_rows(FIXTURES_DIR / "wechat.csv")
    assert find_header_row(rows, ("occurred_at", "amount")) >= 10
    assert alias_to_field("金额(元)") == "amount"
    assert alias_to_field("交易对方") == "merchant"
    assert alias_to_field("收/支") == "direction"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("38.00", 3800),
        ("¥12.3", 1230),
        ("-38.00", 3800),
        ("+1,234.56", 123456),
        ("0.005", 1),
        ("88元", 8800),
    ],
)
def test_to_cents(raw: str, expected: int) -> None:
    """金额恒正、ROUND_HALF_UP、整数分。"""
    assert to_cents(raw) == expected


def test_to_time_triplet_utc8() -> None:
    """时间三列统一 UTC+8。"""
    triplet = to_time_triplet("2025-12-01 08:30:00")
    assert triplet["occurred_date"] == "2025-12-01"
    assert str(triplet["occurred_at"]).endswith("+08:00")
    assert isinstance(triplet["occurred_ts"], int)
    assert triplet["occurred_ts"] > 0


@pytest.mark.parametrize(
    ("name", "head", "expected"),
    [
        ("wechat.csv", b"", "wechat"),
        ("支付宝交易明细.csv", b"", "alipay"),
        ("cmb_2025.xlsx", b"", "cmb"),
        ("unknown.csv", "招商银行信用卡对账单".encode("utf-8"), "cmb"),
        ("unknown.csv", "交易单号".encode("utf-8"), "wechat"),
    ],
)
def test_detect_source(name: str, head: bytes, expected: str) -> None:
    """文件名 + 文件头特征识别来源。"""
    assert detect_source(name, head) == expected


def test_detect_source_unknown_raises() -> None:
    """无法识别来源时抛 2002。"""
    with pytest.raises(ParseError) as exc:
        detect_source("random.csv", b"hello world")
    assert exc.value.code == 2002


def test_check_extension_rejects_unsupported() -> None:
    """不支持的扩展名抛 2001。"""
    with pytest.raises(ParseError) as exc:
        check_extension("bill.docx")
    assert exc.value.code == 2001
    assert check_extension("bill.CSV") == ".csv"


# ---------------------------------------------------------------------------
# 3. 三家解析器（含 XLSX）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("file_name", "source"),
    [
        ("wechat.csv", "wechat"),
        ("alipay.csv", "alipay"),
        ("alipay.xlsx", "alipay"),
        ("cmb.csv", "cmb"),
        ("cmb.xlsx", "cmb"),
    ],
)
def test_parser_matches_labels(file_name: str, source: str) -> None:
    """五份样例逐字段与人工标注一致（B1/B4）。"""
    expected = load_labels()["files"][file_name]["rows"]
    parsed = parse_file(FIXTURES_DIR / file_name, ParseContext())
    assert parsed.source == source
    assert_rows_match(parsed.rows, expected, source)
    assert parsed.meta["header_row"] > 1  # 多说明头


def test_refund_and_neutral_rules() -> None:
    """退款归 income/退款；还款/转账归 neutral 并排除出统计。"""
    parsed = parse_file(FIXTURES_DIR / "wechat.csv", ParseContext())
    by_serial = {row.raw_serial_no: row for row in parsed.rows}
    assert by_serial["WX202512080008"].direction == "income"
    assert by_serial["WX202512080008"].category == "退款"
    assert by_serial["WX202512080008"].original_direction == "支出"
    assert by_serial["WX202512050005"].direction == "neutral"
    assert by_serial["WX202512050005"].category == "还款"
    assert by_serial["WX202512040004"].direction == "neutral"
    assert get_parser("wechat") is not None


def test_alipay_prefers_payment_time() -> None:
    """付款时间优先于交易创建时间。"""
    parsed = parse_file(FIXTURES_DIR / "alipay.csv", ParseContext())
    first = next(row for row in parsed.rows if row.raw_serial_no == "ALI202512010001")
    assert first.occurred_at.startswith("2025-12-01T09:01:00")
    assert first.occurred_at_raw == "2025-12-01 09:01:00"
    assert "交易创建时间" in first.raw_payload["columns"]
    assert first.raw_payload["columns"]["付款时间"] == "2025-12-01 09:01:00"


# ---------------------------------------------------------------------------
# 4. 导入管线与幂等
# ---------------------------------------------------------------------------
def test_import_file_hash_idempotency(repo) -> None:
    """B2：同一文件上传 2 次，第 2 次新增 0 条。"""
    service = ImportService(repo)
    path = FIXTURES_DIR / "wechat.csv"
    first = service.run([path])
    assert first.files[0].status == "success"
    assert first.files[0].inserted_rows == 8
    second = service.run([path])
    assert second.files[0].status == "skipped"
    assert second.files[0].inserted_rows == 0
    assert repo.scalar("SELECT COUNT(*) FROM transactions") == 8
    assert repo.scalar("SELECT COUNT(*) FROM raw_transactions") == 8


def test_import_serial_conflict_across_files(repo, tmp_path: Path) -> None:
    """B3：不同文件含相同原始流水号，最终只入库 1 条。"""
    original = (FIXTURES_DIR / "wechat.csv").read_bytes()
    modified = ("微信支付账单明细（第二次导出，脱敏合成数据）\n").encode("gbk") + original
    second_path = tmp_path / "wechat2.csv"
    second_path.write_bytes(modified)

    batch = ImportService(repo).run([FIXTURES_DIR / "wechat.csv", second_path])
    assert batch.files[0].inserted_rows == 8
    assert batch.files[1].inserted_rows == 0
    assert batch.files[1].skipped_rows == 8
    assert repo.scalar("SELECT COUNT(*) FROM transactions") == 8


def test_import_per_file_failure_does_not_break_batch(repo, tmp_path: Path) -> None:
    """逐文件失败不中断批次。"""
    broken = tmp_path / "wechat_broken.csv"
    broken.write_text("随机文件头\n没有表头的一行\n", encoding="utf-8")
    batch = ImportService(repo).run([broken, FIXTURES_DIR / "alipay.csv"])
    assert batch.total_files == 2
    assert batch.files[0].status == "failed"
    assert batch.files[0].code in (2001, 2002)
    assert batch.files[1].status == "success"
    assert batch.inserted_rows == 8


def test_upload_endpoint(client) -> None:
    """多文件上传返回逐文件 成功/跳过/失败 + 原因。"""
    payload = (FIXTURES_DIR / "wechat.csv").read_bytes()
    response = client.post(
        "/api/imports/upload",
        files=[("files", ("wechat.csv", payload, "text/csv"))],
    )
    assert response.status_code == 200
    batch = response.json()["data"]
    assert batch["total_files"] == 1
    assert batch["inserted_rows"] == 8
    file_result = batch["files"][0]
    assert file_result["status"] == "success"
    assert set(["file_name", "status", "code", "message", "inserted_rows", "failures"]) <= set(file_result.keys())

    history = client.get("/api/imports?page=1&size=20").json()["data"]
    assert history["total"] == 1
    assert history["items"][0]["inserted_rows"] == 8

    failures = client.get(f"/api/imports/{file_result['import_id']}/failures.csv")
    assert failures.status_code == 200
    assert failures.content.startswith(b"\xef\xbb\xbf")


def test_revoke_import_keeps_raw_rows(repo) -> None:
    """回滚为软标记：原始行保留，统计口径归零。"""
    service = ImportService(repo)
    batch = service.run([FIXTURES_DIR / "wechat.csv"], ImportContext())
    import_id = int(batch.files[0].import_id or 0)
    assert repo.scalar("SELECT COUNT(*) FROM v_effective_transactions") == 5  # 排除 3 条 neutral
    outcome = service.revoke(import_id)
    assert outcome.affected_rows == 8
    assert repo.scalar("SELECT COUNT(*) FROM raw_transactions") == 8
    assert repo.scalar("SELECT COUNT(*) FROM v_effective_transactions") == 0
    assert repo.scalar("SELECT COUNT(*) FROM merge_audits WHERE action = 'revoke_import'") == 1


# ---------------------------------------------------------------------------
# 5. 统计口径、导出与配置接口
# ---------------------------------------------------------------------------
def test_stats_and_export_use_effective_view(repo) -> None:
    """看板指标与导出 CSV 唯一走视图，金额与明细一致。"""
    ImportService(repo).run([FIXTURES_DIR / "wechat.csv"])
    overview = StatsService(repo).overview()
    assert overview.txn_count == 5
    assert overview.total_expense == "1279.06"
    assert overview.total_income == "37.00"
    assert overview.net_amount == "-1242.06"
    assert "v_effective_transactions" in overview.stat_caliber_text

    csv_bytes = ExportService(repo).build_csv()
    assert csv_bytes.startswith(b"\xef\xbb\xbf")
    lines = csv_bytes.decode("utf-8-sig").strip().splitlines()
    assert lines[0].startswith("交易时间,金额,收支方向")
    assert len(lines) == 6  # 表头 + 5 条有效交易


def test_settings_and_category_rules_api(client, repo) -> None:
    """设置、分类规则 CRUD / 预览 / 应用接口统一包装。"""
    settings = client.put("/api/settings", json={"time_window_days": 5})
    assert settings.status_code == 200
    assert settings.json()["data"]["time_window_days"] == 5
    assert config.get_setting("time_window_days") == 5

    created = client.post("/api/category-rules", json={
        "keyword": "示例超市", "category": "居住", "priority": 10, "enabled": True,
    })
    assert created.json()["code"] == 0
    rule_id = created.json()["data"]["id"]
    assert client.get("/api/category-rules").json()["data"][0]["id"] == rule_id

    ImportService(repo).run([FIXTURES_DIR / "wechat.csv"])
    patched = client.patch(f"/api/category-rules/{rule_id}", json={
        "keyword": "示例超市", "category": "医疗", "priority": 10, "enabled": True,
    })
    assert patched.json()["code"] == 0
    applied = client.post("/api/category-rules/apply").json()["data"]
    assert applied["updated_rows"] >= 1
    preview = client.post("/api/category-rules/preview?keyword=%E7%A4%BA%E4%BE%8B&category=%E5%B1%85%E4%BD%8F")
    assert preview.json()["code"] == 0
    assert preview.json()["data"]["matched_count"] >= 1
    assert client.delete(f"/api/category-rules/{rule_id}").json()["data"]["deleted"] == 1


# ---------------------------------------------------------------------------
# 招行 PDF：来源靠正文识别 + 日期只有 MM/DD 且交易日留空
# ---------------------------------------------------------------------------
def test_source_detected_from_pdf_text_not_just_filename() -> None:
    """文件名无关键词的招行 PDF，靠首页文本判定；正文里出现"支付宝-xxx"也不能翻车。"""
    text = (
        "招商银行信用卡对账单（个人消费卡账户 2026年07月）\n"
        "交易日 记账日 交易摘要 人民币金额 卡号末四位\n"
        "06/20 06/21 支付宝-某商户 30.00 1206\n"
    )
    assert detect_source("2026年07月信用卡账单.pdf", b"%PDF-1.7", text=text) == "cmb"
    with pytest.raises(ParseError):
        detect_source("2026年07月信用卡账单.pdf", b"%PDF-1.7", text="")


def test_cmb_pdf_rows_get_year_and_backfilled_trade_date() -> None:
    """交易日为空的行走记账日；MM/DD 补上账单年份，跨年自动回退一年。"""
    from app.parsers.builtin import _normalize_cmb_pdf_rows

    rows = [
        ["交易日", "记账日", "交易摘要", "人民币金额"],
        ["", "06/23", "掌上生活跨行还款", "-3,807.01"],
        ["05/11", "07/12", "消费分期-京东支付", "308.25"],
    ]
    out = _normalize_cmb_pdf_rows(rows, Path("2026年07月信用卡账单.pdf"))
    assert out[1][0] == "2026-06-23"
    assert out[2][0] == "2026-05-11"

    cross_year = [
        ["交易日", "记账日", "交易摘要", "人民币金额"],
        ["12/28", "01/03", "年末消费", "99.00"],
    ]
    rolled = _normalize_cmb_pdf_rows(cross_year, Path("2026年01月信用卡账单.pdf"))
    assert rolled[1][0] == "2025-12-28"


def test_installment_purchase_is_expense_but_repayment_is_neutral() -> None:
    """消费分期是消费，不能因为"分期"两字被算成还款中性。"""
    from app.parsers.common import classify_direction

    direction, _, _ = classify_direction("", "", "消费分期-京东支付-京东商城 本金 第3/12期", "京东商城")
    assert direction == "expense"
    neutral, category, _ = classify_direction("", "", "花呗分期还款", "花呗")
    assert neutral == "neutral" and category == "还款"
