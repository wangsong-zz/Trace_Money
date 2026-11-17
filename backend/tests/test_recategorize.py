"""分类细化：关键词兜底、批量重算与 v2 迁移。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app import db
from app.parsers.common import CATEGORY_KEYWORDS, guess_category, strip_channel_prefix
from app.schemas import CATEGORY_VALUES
from app.services import CategoryRuleService

FIXTURES_DIR: Path = Path(__file__).resolve().parent / "fixtures"


# ---------------------------------------------------------------------------
# 关键词兜底
# ---------------------------------------------------------------------------
def test_keyword_table_only_returns_known_categories() -> None:
    """词表里的分类必须都是合法枚举，否则写库时会被 API 层拒掉。"""
    for category in CATEGORY_KEYWORDS:
        assert category in CATEGORY_VALUES, category
    assert guess_category("随便一个商户", "随便一个摘要") in CATEGORY_VALUES


def test_strip_channel_prefix_peels_every_layer() -> None:
    """渠道前缀可能叠两层，剥干净才看得见真商户。"""
    assert strip_channel_prefix("消费分期-京东支付-京东商城") == "京东商城"
    assert strip_channel_prefix("拼多多支付-示例数码专营店") == "示例数码专营店"
    assert strip_channel_prefix("财付通-示例科技集团股份有限公司") == "示例科技集团股份有限公司"
    # 纯渠道名剥空时退回原名，不能变成空串
    assert strip_channel_prefix("支付宝-") == "支付宝-"
    assert strip_channel_prefix("") == ""


@pytest.mark.parametrize(
    ("merchant", "title", "expected"),
    [
        # 平台名比品类名长，不剥前缀就会被"拼多多"吞成购物
        ("拼多多支付-示例数码专营店", "拼多多支付-示例数码专营店", "数码"),
        ("支付宝-拼多多平台商户", "支付宝-拼多多平台商户", "购物"),
        # 便利店 / 超市：靠具体门店词，不靠"商场"这种泛词
        ("7-ELEVEn(示例广场)", "7-ELEVEn示例广场店REDEMPTION", "购物"),
        ("青禾优选", "青禾优选（示例店）", "购物"),
        ("支付宝-上海盒马网络科技有限公司", "支付宝-上海盒马网络科技有限公司", "购物"),
        # 油费单独成类，不再埋在交通里
        ("示例石油站级一体化油品", "95号乙醇汽油(VIB）", "加油"),
        ("财付通-示例石化", "财付通-示例石化", "加油"),
        # 高速通行费 / 铁路
        ("示例高速信联科技", "示例高速信联科技", "交通"),
        ("中铁网络", "12306消费", "交通"),
        # 理发、快递
        ("示例美发沙龙", "202500000000000001", "生活服务"),
        ("顺丰速运", "散单运费-顺丰速运", "生活服务"),
        # 最长命中：渔具是购物，不因为含"鱼"掉进餐饮
        ("示例渔具", "经营码交易", "购物"),
        ("凉皮店", "收钱码收款", "餐饮"),
        # 微信转给个人：摘要就是 "/"，归人情往来
        ("发给阿甲 (小甲)", "/", "人情往来"),
        ("发出群红包", "/", "人情往来"),
        ("示例乙", "示例乙", "人情往来"),
        # 认不出来的个人扫码，老实留在其他
        ("某某某", "收钱码收款", "其他"),
    ],
)
def test_guess_category_on_real_merchants(merchant: str, title: str, expected: str) -> None:
    assert guess_category(merchant, title) == expected


# ---------------------------------------------------------------------------
# v2 迁移：解除 category 的库层枚举约束
# ---------------------------------------------------------------------------
def test_rebuild_drops_only_category_check(tmp_path: Path) -> None:
    """只摘 category 的 CHECK：别的字段 CHECK 和 NOT NULL 必须原样保留。"""
    connection = sqlite3.connect(str(tmp_path / "legacy.db"))
    connection.execute(
        "CREATE TABLE transactions ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "direction TEXT NOT NULL CHECK (direction IN ('expense','income','neutral')), "
        "category TEXT NOT NULL DEFAULT '其他' CHECK (category IN ('餐饮','其他'))"
        ")"
    )
    connection.execute("INSERT INTO transactions (direction, category) VALUES ('expense', '餐饮')")
    connection.commit()

    assert db._rebuild_without_category_check(connection, "transactions") is True
    # 数据搬过来了
    assert connection.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 1
    # 新分类能写进去了（旧库会被 CHECK 拒掉）
    connection.execute("INSERT INTO transactions (direction, category) VALUES ('expense', '加油')")
    # 其它 CHECK 仍然生效
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("INSERT INTO transactions (direction, category) VALUES ('bad', '加油')")
    # 再跑一次是幂等的
    assert db._rebuild_without_category_check(connection, "transactions") is False
    connection.close()


def test_fresh_schema_accepts_new_categories(repo) -> None:
    """新库直接建表，写入新分类不该被拦。"""
    for category in ("加油", "数码", "生活服务", "人情往来"):
        assert category in CATEGORY_VALUES
    version = int(repo.conn.execute("PRAGMA user_version").fetchone()[0])
    assert version == db.SCHEMA_VERSION >= 2
    sql = str(
        repo.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='transactions'"
        ).fetchone()[0]
    )
    assert "category IN" not in sql


# ---------------------------------------------------------------------------
# 批量重算
# ---------------------------------------------------------------------------
def test_apply_all_recategorizes_other_and_stays_stable(client, repo) -> None:
    """把全部支出打成"其他"后重算，应恢复出具体分类；重复执行不再变化。"""
    payload = (FIXTURES_DIR / "wechat.csv").read_bytes()
    uploaded = client.post(
        "/api/imports/upload",
        files=[("files", ("wechat.csv", payload, "text/csv"))],
        data={"source_hint": ""},
    )
    assert uploaded.status_code == 200
    assert uploaded.json()["data"]["inserted_rows"] > 0

    repo.execute("UPDATE transactions SET category = '其他'")
    first = CategoryRuleService(repo).apply_all()
    assert first > 0, "真实账单里的商户应能被关键词认出来"

    categories = {
        str(row["category"])
        for row in repo.query("SELECT DISTINCT category FROM transactions WHERE direction = 'expense'")
    }
    assert categories - {"其他"}, "至少要把一部分从其他里分出来"

    # 收入 / 退款 / 中性不受关键词兜底影响
    non_expense = {
        str(row["category"])
        for row in repo.query("SELECT DISTINCT category FROM transactions WHERE direction <> 'expense'")
    }
    assert non_expense <= {"收入", "退款", "其他", "还款", "转账"}

    # 幂等：第二次不该再有变更
    assert CategoryRuleService(repo).apply_all() == 0


def test_apply_all_keeps_existing_category_when_unrecognized(client, repo) -> None:
    """认不出来的商户不要用"其他"覆盖原分类。"""
    payload = (FIXTURES_DIR / "wechat.csv").read_bytes()
    client.post(
        "/api/imports/upload",
        files=[("files", ("wechat.csv", payload, "text/csv"))],
        data={"source_hint": ""},
    )
    target = repo.query_one("SELECT id FROM transactions WHERE direction = 'expense' LIMIT 1")
    assert target is not None
    repo.execute(
        "UPDATE transactions SET merchant = ?, title = ?, category = ?, category_manual = 0 WHERE id = ?",
        ("某某某", "收钱码收款", "购物", int(target["id"])),
    )
    CategoryRuleService(repo).apply_all()
    kept = repo.query_one("SELECT category FROM transactions WHERE id = ?", (int(target["id"]),))
    assert kept is not None and kept["category"] == "购物"


def test_apply_all_restores_income_rows_wrongly_categorized(client, repo) -> None:
    """收入行的分类由方向决定：被规则改成"餐饮"的要纠正回"收入"。"""
    payload = (FIXTURES_DIR / "wechat.csv").read_bytes()
    client.post(
        "/api/imports/upload",
        files=[("files", ("wechat.csv", payload, "text/csv"))],
        data={"source_hint": ""},
    )
    income = repo.query_one("SELECT id FROM transactions WHERE direction = 'income' LIMIT 1")
    assert income is not None
    repo.execute(
        "UPDATE transactions SET category = '餐饮', category_manual = 0 WHERE id = ?",
        (int(income["id"]),),
    )
    CategoryRuleService(repo).apply_all()
    fixed = repo.query_one("SELECT category FROM transactions WHERE id = ?", (int(income["id"]),))
    assert fixed is not None and fixed["category"] == "收入"


def test_category_slices_are_unique_per_category(client) -> None:
    """占比接口按分类聚合：同一分类只能出现一次（曾按 category+direction 分组拆成两条）。"""
    payload = (FIXTURES_DIR / "wechat.csv").read_bytes()
    client.post(
        "/api/imports/upload",
        files=[("files", ("wechat.csv", payload, "text/csv"))],
        data={"source_hint": ""},
    )
    slices = client.get("/api/stats/by-category").json()["data"]
    names = [item["category"] for item in slices]
    assert len(names) == len(set(names)), names
    assert abs(sum(item["ratio"] for item in slices) - 1.0) < 0.01
