"""重复检测、疑似重复组管理、人工合并与审计撤销（T03）。

实现 ``docs/ARCHITECTURE.md`` §3.4 的可执行规格：

* G1~G7 七条硬门槛；``(amount_cent, occurred_date)`` ±window_days 分桶 SQL
  （命中 ``idx_bucket``）；§3.4.3 五项 ``w_*`` 权重 + ``S_amount`` 基线；
  ``same_source_penalty`` 同源惩罚；四类证据链 ``reasons``；
* Union-Find 连通分量聚组、代表行取组内最早 ``occurred_ts``、增量并入
  已有 ``pending`` 组、``duplicate_suppressions`` 抑制反复提示；
* ``MergeService.merge()`` **只写** ``duplicate_groups.status`` /
  ``representative_txn_id`` / ``duplicate_group_members.role``，
  **绝不 UPDATE / DELETE ``transactions`` 或 ``raw_transactions``**；
* ``AuditService`` append-only 前后快照，``undo()`` 按快照逐字段校验
  ``verified``，撤销不改动任何交易行。

检测算法本身不设置任何 ``merged`` 状态，不存在静默删除路径（C6）。成边有两条
路径：常规配对按 §3.4.3 五项权重打分；「银行流水 ↔ 支付宝/微信明细」的渠道镜像
配对因商户名天然不同（银行侧「财付通-微信红包」vs 微信侧「发给阿甲」），改走
硬证据通道（同日 + 同额 + 同方向 + 渠道前缀与来源对应 + 出自不同账单 + 可比时刻
≤2 分钟），不再受文本相似度阈值影响。扫描结束后若 ``auto_merge_same_store`` 开启，
由 :class:`AutoMergeService` 对满足硬条件的组直接合并（镜像对豁免同店检查；同一条
merge 路径、零 transactions 写入、可撤销）。

另设「同源跨账单精确重复」硬证据通道（``cross_statement_duplicate_match``）：
同一笔交易因流水区间重叠/重复导出，在多份同源账单各记一遍。银行侧流水号为空、
同源惩罚使常规打分低于阈值，故按「同日 + 同额 + 同商户摘要逐字相同 + 不同账单
+ 可比时刻 ≤2 分钟」硬条件直接成边并允许自动合并（生产 9/10 月工资漏网即此场景）。
统计口径完全由「组状态 + 成员关系」驱动（``db.py`` 的 NOT EXISTS 视图），
因此去重全流程 **零 transactions 写入**：``duplicate_group_id`` 列保留但恒为 NULL。
"""

from __future__ import annotations

import difflib
import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Iterator, Sequence

from app import config
from app.db import Repository
from app.parsers.common import norm, strip_channel_prefix
from app.schemas import (
    AuditOut,
    BizError,
    DuplicateGroupDetail,
    DuplicateGroupOut,
    DuplicateMemberOut,
    DuplicateReason,
    ErrorCode,
    GroupStatus,
    RawTransactionOut,
    ScanRequest,
    ScanResult,
    TransactionOut,
    UndoResult,
)

LOGGER: logging.Logger = logging.getLogger("bill_analyzer.duplicate")

# §3.4.3 五项权重（含 S_amount 基线）。§7.9 的四项摘要冲突时以本节为准。
DEFAULT_WEIGHTS: dict[str, float] = {
    "w_amount": 0.30,
    "w_time": 0.15,
    "w_text": 0.30,
    "w_cross": 0.20,
    "w_method": 0.05,
}
_LEGACY_WEIGHT_MAP: dict[str, str] = {
    "amount_equal": "w_amount",
    "time_diff_days": "w_time",
    "merchant_title_similarity": "w_text",
    "cross_source": "w_cross",
}

# 全量扫描：id > t_id 保证无向边只生成一次；增量扫描需同时看旧记录，故用 id <> t_id。
BUCKET_SQL_FULL: str = """
SELECT * FROM transactions
WHERE amount_cent = :amount_cent
  AND occurred_date BETWEEN date(:occurred_date, '-' || :w || ' days')
                        AND date(:occurred_date, '+' || :w || ' days')
  AND is_deleted = 0 AND is_revoked = 0 AND direction <> 'neutral'
  AND id > :t_id
"""
BUCKET_SQL_INCREMENTAL: str = """
SELECT * FROM transactions
WHERE amount_cent = :amount_cent
  AND occurred_date BETWEEN date(:occurred_date, '-' || :w || ' days')
                        AND date(:occurred_date, '+' || :w || ' days')
  AND is_deleted = 0 AND is_revoked = 0 AND direction <> 'neutral'
  AND id <> :t_id
"""


def yuan(cents: int) -> str:
    """整数分 -> 元字符串（2 位小数，无浮点误差）。"""
    return f"{(Decimal(int(cents)) / Decimal(100)).quantize(Decimal('0.01')):.2f}"


def _parse_json(text: Any, fallback: Any) -> Any:
    """安全解析数据库中的 JSON 文本列。"""
    try:
        return json.loads(str(text or ""))
    except (json.JSONDecodeError, TypeError, ValueError):
        return fallback


def _json_text(value: Any) -> str:
    """把 Python 对象序列化为数据库文本。"""
    return json.dumps(value, ensure_ascii=False, default=str)


def _parse_reasons(raw: Any) -> list[DuplicateReason]:
    """把组 ``reasons`` JSON 还原为证据链模型列表。"""
    data = _parse_json(raw, [])
    if not isinstance(data, list):
        return []
    result: list[DuplicateReason] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        try:
            score = float(item.get("score", 0) or 0)
        except (TypeError, ValueError):
            score = 0.0
        result.append(DuplicateReason(
            key=str(item.get("key", "")),
            label=str(item.get("label", "")),
            detail=str(item.get("detail", "")),
            score=score,
        ))
    return result


def _payment_tokens(text: Any) -> set[str]:
    """提取支付方式中的卡尾号 / 账户标识，用于 ``S_method`` 交集判定。"""
    raw = unicodedata.normalize("NFKC", str(text or "")).lower()
    tokens: set[str] = set(re.findall(r"\d{4,}", raw))
    for keyword in ("零钱", "余额", "花呗", "网银", "信用卡", "储蓄卡", "账户"):
        if keyword in raw:
            tokens.add(keyword)
    return tokens


# ---------------------------------------------------------------------------
# 自动合并规则：命中即直接置 merged，不进人工队列。
#
# 之所以能自动合并，是因为这类重复的来源结构非常确定：**同一次消费被两个以上
# 渠道各记了一遍**（支付宝明细 + 信用卡账单 + 银行流水）。判据全部是硬条件，
# 不打分、不看相似度阈值，因此不会出现「差不多就合了」的模糊地带：
#
# 1. ``occurred_date`` 完全相同（同一自然日，不是 ±N 天窗口）；
# 2. ``amount_cent`` 严格相等；
# 3. ``direction`` 相同且不是 neutral（neutral 本就不参与检测）；
# 4. 商户名规范化后同店（全等，或短名是长名前缀且长度 ≥6 —— 银行侧常把商户名
#    截断，例如「示例交运集团示例运输」vs「…示例石油分公」）；
# 5. **每个来源最多一条成员**：同一来源出现两笔同金额记录，说明当天确实消费了
#    两次（例如同店买两瓶水），必须留给人工判断；
# 6. **出自两个不同账单**：每条成员的 ``import_id`` 两两不同，即分别来自两份
#    账单文件，而不是同一份账单里被重复解析出来的两条；
# 7. **相差两分钟内**：仅当组内至少有两条带真实交易时刻时才比较，要求
#    ``occurred_ts`` 最大跨度 ≤ 120 秒。信用卡对账单常常只有记账日期（原始
#    单元格形如 ``2026-04-19``），归一化时被补成 ``T00:00:00``；这种零点占位
#    不是真实交易时刻，不能与支付时刻相比，故此时跳过本条件（由第 1 条的
#    「同一自然日」兜底）。两边都有精确时间（如支付宝 vs 中行流水）时，
#    2 分钟窗口能挡掉「同店同额、实为当天两次真实消费」的误合并。
#
# 合并只改组状态与成员角色（与人工合并同一条路径），交易行零写入，可一键撤销。
# 撤销后会在 ``duplicate_suppressions`` 写下抑制对，不会被下一轮扫描又自动合上。
AUTO_MERGE_NOTE: str = "自动合并：同一天、同一家店、相同金额、不同账单、时间相符"
AUTO_MERGE_MIN_STORE_LEN: int = 6
# 精确交易时刻的可比窗口：2026-11-17 由 10 分钟收紧为 2 分钟。
# 生产组 #239 显示：同一银行镜像「财付通-扫二维码付款」(12:06:54) 同额匹配
# 「示例食府」(12:09:25，差 151 秒) 与「甲乙烧酒」(12:06:54)，误连成组。
# 2 分钟窗口可挡掉这类「同额、隔两三分钟、实为两笔真实消费」的误报。
AUTO_MERGE_TIME_WINDOW_SECONDS: int = 120


def store_key(row: dict[str, Any]) -> str:
    """取规范化商户名：优先 ``merchant``，为空回退 ``title``，均剥渠道前缀。"""
    for text in (row.get("merchant"), row.get("title")):
        key = norm(strip_channel_prefix(str(text or "").strip()))
        if key:
            return key
    return ""


def _same_store(left: str, right: str) -> bool:
    """两个规范化商户名是否同一家店（允许一侧被截断的前缀关系）。"""
    if not left or not right:
        return False
    if left == right:
        return True
    shorter, longer = (left, right) if len(left) <= len(right) else (right, left)
    return len(shorter) >= AUTO_MERGE_MIN_STORE_LEN and longer.startswith(shorter)


def _precise_timestamp(row: dict[str, Any]) -> int | None:
    """取「带真实交易时刻」的时间戳；仅日期（零点占位）或缺失时返回 ``None``。

    招商银行信用卡对账单只给 ``2026-04-19`` 这样的日期，归一化后
    ``occurred_at`` 被补成 ``T00:00:00``。零点占位不是消费时刻，不能与支付宝
    / 微信的精确支付时刻做差值比较。
    """
    text = str(row.get("occurred_at") or "")
    match = re.search(r"[T ](\d{2}):(\d{2}):(\d{2})", text)
    if match is None:
        return None
    if tuple(int(part) for part in match.groups()) == (0, 0, 0):
        return None
    try:
        stamp = int(row.get("occurred_ts") or 0)
    except (TypeError, ValueError):
        return None
    return stamp if stamp > 0 else None


def _time_window_ok(rows: Sequence[dict[str, Any]]) -> tuple[bool, str]:
    """2 分钟窗口：可比较的精确时刻不足 2 条时跳过（只有日期的账单无从比较）。"""
    stamps = [
        value for value in (_precise_timestamp(row) for row in rows)
        if value is not None
    ]
    if len(stamps) < 2:
        return True, ""
    span = max(stamps) - min(stamps)
    if span > AUTO_MERGE_TIME_WINDOW_SECONDS:
        return False, f"时间相差 {span / 60:.1f} 分钟（超过 2 分钟）"
    return True, ""


# ---------------------------------------------------------------------------
# 渠道镜像：银行流水侧 ↔ 支付宝 / 微信明细侧
#
# 同一次支付常在两个账单里各记一遍：银行流水侧记「财付通-微信红包」
# 「支付宝-示例丙」这类渠道 / 收款人名，支付宝、微信明细侧记真实商户或
# 收款人昵称（「发给阿甲 (小甲)」「示例烧烤」）。两边文本几乎不重合，
# §3.4.3 的 w_text=0.30 会让综合得分稳定低于 0.75 阈值，这类配对因此永远
# 进不了重复组，更不会被自动合并 —— 尽管金额、日期、方向完全相同，
# 精确时刻常常同秒。
#
# 因此单独开一条「硬证据」通道：命中即视为达阈值候选边，不参与文本相似度
# 打分；自动合并时豁免「同店」要求，其余硬条件（同日、同额、同方向、跨来源、
# 每来源一条、出自不同账单、可比时刻相差 ≤2 分钟）一条不放松。
# 另加「严格 1:1」硬约束：同一条银行流水若匹配到 ≥2 条明细（无论商户名是否
# 相同、间隔多久），判定为歧义，所有相关镜像边一律丢弃、不成组
# （详见 prune_ambiguous_mirror_edges）。
CHANNEL_MIRROR_PREFIXES: dict[str, str] = {
    "支付宝": "alipay",
    "财付通": "wechat",
}
CHANNEL_MIRROR_BANK_SOURCES: frozenset[str] = frozenset({"boc", "cmb"})
CHANNEL_MIRROR_NOTE: str = (
    "自动合并：同一天、相同金额、不同账单、时间相符（渠道镜像，商户名不同）"
)

# ---------------------------------------------------------------------------
# 同源跨账单「精确重复」：同一份交易在多份流水里被重复记录
#
# 背景（生产 #22 / 中行 9、10 月工资）：一份银行流水被导出多次（或两份流水时间
# 区间重叠），同一笔交易在多份账单里各出现一次。它们来源相同、日期相同、金额
# 相同、商户/摘要逐字相同，本应合并，却因为两条路都被挡住而漏网：
#   * G6/G7 依赖 raw_serial_no，而中行 / 招行的流水号是空（parsed 为 NULL），
#     幂等键失效；
#   * §3.4.3 打分同源 s_cross=0 且乘 0.85 惩罚 -> 最高 0.638 < 0.75 阈值。
#
# 因此新增硬证据通道：当两条记录 **来源相同 + 金额严格相等 + 同一自然日 +
# 方向相同且非 neutral + 商户与摘要规范化后完全相同 + 出自两个不同账单 +
# 可比时刻相差 ≤2 分钟（无精确时刻则仅用同日兜底）** 时，判定为同一笔交易的
# 重复记账。这是比文本相似度更硬的证据（逐字相同 + 跨账单），不参与打分阈值。
#
# 与「同一来源出现多笔可能是当天两笔真实消费」的区别：那条规则针对商户名相同
# 但时刻不同（如 1 小时买两杯咖啡），本通道额外要求**可比时刻 ≤2 分钟**且
# **出自两份不同账单**，双重条件排除真实的两笔独立消费。
CROSS_STATEMENT_DUP_NOTE: str = (
    "自动合并：同一笔交易在多份流水重复记账（同源、同日、同额、同商户、不同账单）"
)


def _normalized_identity(row: dict[str, Any]) -> tuple[str, str]:
    """返回 (规范化商户, 规范化摘要) 二元组，用于逐字比对两条记录。"""
    return (
        norm(str(row.get("merchant") or "")),
        norm(str(row.get("title") or "")),
    )


def cross_statement_duplicate_match(
    a: dict[str, Any], b: dict[str, Any]
) -> tuple[bool, str]:
    """判定两条记录是否为同源跨账单精确重复；返回 ``(命中, 未命中原因)``。

    硬条件（全部满足才命中）：
    1. 来源相同；
    2. 金额 ``amount_cent`` 严格相等；
    3. ``occurred_date`` 同一自然日；
    4. 方向相同且非 neutral；
    5. 商户与摘要规范化后逐字相同（两边都为空不算）；
    6. 出自两个不同账单（``import_id`` 均非空且不同）；
    7. 可比精确时刻相差 ≤2 分钟；仅日期账单跳过该条，由第 3 条兜底。
    """
    if str(a.get("source") or "") != str(b.get("source") or ""):
        return False, "来源不相同"
    try:
        if int(a["amount_cent"]) != int(b["amount_cent"]):
            return False, "金额不完全相同"
    except (KeyError, TypeError, ValueError):
        return False, "金额缺失"
    if str(a.get("occurred_date") or "") != str(b.get("occurred_date") or ""):
        return False, "不是同一天"
    direction = str(a.get("direction") or "")
    if (not direction or direction == "neutral"
            or direction != str(b.get("direction") or "")):
        return False, "收支方向不一致或含不计收支行"
    left_identity = _normalized_identity(a)
    right_identity = _normalized_identity(b)
    if not left_identity[0] and not left_identity[1]:
        return False, "商户与摘要均为空，无法逐字比对"
    if left_identity != right_identity:
        return False, "商户/摘要不是逐字相同"
    a_bill = str(a.get("import_id") or "")
    b_bill = str(b.get("import_id") or "")
    if not a_bill or not b_bill or a_bill == b_bill:
        return False, "不是来自两个不同账单的流水"
    window_ok, reason = _time_window_ok([a, b])
    if not window_ok:
        return False, reason
    return True, ""


def build_cross_statement_reasons(
    a: dict[str, Any],
    b: dict[str, Any],
    weights: dict[str, float],
) -> list[dict[str, Any]]:
    """跨账单精确重复的证据链（明确标注走硬证据通道，不参与文本相似度打分）。"""
    pair = [int(a["id"]), int(b["id"])]
    merchant, title = _normalized_identity(a)
    return [
        {
            "key": "amount_equal", "label": "金额相同",
            "detail": f"两笔金额均为 {yuan(int(a['amount_cent']))} 元（整数分严格相等）",
            "score": round(weights["w_amount"], 6), "pair": pair,
        },
        {
            "key": "time_diff", "label": "同日同刻",
            "detail": f"{a['occurred_date']} 同一自然日；可比时刻相差 ≤2 分钟或均只有记账日期",
            "score": round(weights["w_time"], 6), "pair": pair,
        },
        {
            "key": "same_identity", "label": "商户摘要逐字相同",
            "detail": f"规范化后商户「{merchant}」、摘要「{title}」完全相同",
            "score": round(weights["w_text"], 6), "pair": pair,
        },
        {
            "key": "same_source", "label": "同源跨账单重复",
            "detail": f"均来自 {a['source']}，但分属 import_id {a.get('import_id')} / "
                      f"{b.get('import_id')} 两份账单",
            "score": round(weights["w_cross"], 6), "pair": pair,
        },
        {
            "key": "total_score", "label": "综合得分",
            "detail": "命中跨账单精确重复硬证据通道（不参与文本相似度打分与同源惩罚）",
            "score": 1.0, "pair": pair,
        },
    ]


def mirror_channel(row: dict[str, Any]) -> str:
    """银行侧渠道镜像行返回对应渠道来源（alipay / wechat），否则返回空串。"""
    if str(row.get("source")) not in CHANNEL_MIRROR_BANK_SOURCES:
        return ""
    merchant = str(row.get("merchant") or "").strip()
    for prefix, channel in CHANNEL_MIRROR_PREFIXES.items():
        if merchant.startswith(prefix):
            return channel
    return ""


def channel_mirror_match(
    a: dict[str, Any], b: dict[str, Any]
) -> tuple[bool, str]:
    """判定两行是否为「同一笔支付的两个账单镜像」；返回 ``(命中, 未命中原因)``。"""
    for bank, detail in ((a, b), (b, a)):
        channel = mirror_channel(bank)
        if not channel:
            continue
        if str(detail.get("source")) != channel:
            return False, "渠道来源与商户前缀不对应"
        if str(bank["occurred_date"]) != str(detail["occurred_date"]):
            return False, "不是同一天"
        if int(bank["amount_cent"]) != int(detail["amount_cent"]):
            return False, "金额不完全相同"
        if (str(bank["direction"]) != str(detail["direction"])
                or str(bank["direction"]) == "neutral"):
            return False, "收支方向不一致或含不计收支行"
        bills = [str(bank.get("import_id") or ""), str(detail.get("import_id") or "")]
        if any(not value for value in bills) or bills[0] == bills[1]:
            return False, "不是来自两个不同账单的流水"
        window_ok, reason = _time_window_ok([bank, detail])
        if not window_ok:
            return False, reason
        return True, ""
    return False, "不是银行渠道镜像与对应渠道明细的配对"


def _mirror_detail_store(row: dict[str, Any]) -> str:
    """取渠道镜像「明细侧」商户名用于判重；银行侧的渠道前缀已由 store_key 剥离。

    明细侧（微信/支付宝）的 ``merchant`` 是真实商户（如「示例食府丨示例市」），
    用来判断「同一银行流水是否被配给了多家明显不同的店」。
    """
    return store_key(row)


# 一对多商户歧义：明细商户名两两相似度低于此值即视为「明显不同的店」。
# 0.6 能兼容同一家店的不同写法（「示例食府」vs「示例食府丨示例市」=0.667），
# 同时把「示例食府」vs「甲乙烧酒」(0.0)、「发给阿甲」vs「发给张三」(0.4)
# 判为不同店。
MIRROR_AMBIGUOUS_STORE_SIMILARITY: float = 0.6


def _clearly_distinct_stores(stores: Sequence[str]) -> bool:
    """是否出现了「明显不同的店」：存在一对相似度低于阈值即为 True。"""
    names = [name for name in stores if name]
    if len(names) < 2:
        return False
    for i, left in enumerate(names):
        for right in names[i + 1:]:
            if difflib.SequenceMatcher(None, left, right).ratio() < MIRROR_AMBIGUOUS_STORE_SIMILARITY:
                return True
    return False


def mirror_hard_pair(
    a: dict[str, Any], b: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """渠道镜像「硬配对」：除时间窗口外的全部条件（同渠道、同日、同额、同向、跨账单）。

    与 :func:`channel_mirror_match` 的区别是**不看时间窗口**——专门供一对多商户
    歧义检测使用，确保 2 分钟窗口淘汰掉的那条边仍参与「这家银行配了几家店」的判断。
    命中返回 ``(银行行, 明细行)``，否则 ``None``。
    """
    for bank, detail in ((a, b), (b, a)):
        channel = mirror_channel(bank)
        if not channel:
            continue
        if str(detail.get("source")) != channel:
            return None
        if str(bank.get("occurred_date")) != str(detail.get("occurred_date")):
            return None
        if int(bank.get("amount_cent") or 0) != int(detail.get("amount_cent") or 0):
            return None
        if (str(bank.get("direction")) != str(detail.get("direction"))
                or str(bank.get("direction")) == "neutral"):
            return None
        bills = [str(bank.get("import_id") or ""), str(detail.get("import_id") or "")]
        if any(not value for value in bills) or bills[0] == bills[1]:
            return None
        return bank, detail
    return None


def prune_ambiguous_mirror_edges(
    edges: list[PairScore], row_map: dict[int, dict[str, Any]]
) -> tuple[list[PairScore], list[str]]:
    """严格 1:1 渠道镜像约束：一条银行流水配到 ≥2 条明细即丢弃全部相关镜像边。

    一次银行支付只能对应一条渠道明细，因此「银行 : 明细 = 1 : N（N≥2）」必然是
    歧义配对，无论 N 条明细商户名是否相同、间隔多久。生产教训：

    - #239：一条中行流水配到「示例食府」与「甲乙烧酒」两家不同店；
    - #116/#120/#139：招商/支付宝银行流水只有记账日期（零点占位），同日同额
      各配到两条**同商户**明细（铁路12306 间隔 3 分钟、济南地铁 3.4 小时、
      哈啰出行 24 分钟）——时间窗口因银行侧无精确时刻被跳过，两条镜像边都成立，
      于是把两笔独立消费绑成一个待审核组。

    判定基于**全部候选配对**（:func:`mirror_hard_pair`，不受时间窗口限制）而非
    已成边：即使 2 分钟窗口先淘汰了某条边，仍要认出这家银行配过 ≥2 条明细，
    从而把该银行的所有镜像边一并丢弃——「连真实重复也不提示」。
    用明细交易 id 计数（而非商户名），才能覆盖同商户的一对多。
    只影响渠道镜像边，常规打分边原样保留。
    """
    mirror_edges = [
        edge for edge in edges
        if any(reason.get("key") == "channel_mirror" for reason in edge.reasons)
    ]
    if not mirror_edges:
        return edges, []

    # 只检测出现在镜像边里的银行节点，避免全量两两比较
    bank_ids: set[int] = set()
    for edge in mirror_edges:
        for txn_id in (edge.txn_a, edge.txn_b):
            row = row_map.get(txn_id)
            if row is not None and mirror_channel(row):
                bank_ids.add(txn_id)

    # bank_id -> {明细 txn_id: 商户名}；用 txn_id 计数才能识别同商户的一对多
    ambiguous_banks: dict[int, dict[int, str]] = {}
    for bank_id in bank_ids:
        bank = row_map.get(bank_id)
        if bank is None:
            continue
        details: dict[int, str] = {}
        for other_id, other in row_map.items():
            pair = mirror_hard_pair(bank, other)
            if pair is None:
                continue
            details[other_id] = _mirror_detail_store(pair[1])
        if len(details) >= 2:
            ambiguous_banks[bank_id] = details

    if not ambiguous_banks:
        return edges, []

    drop_pairs: set[tuple[int, int]] = set()
    notes: list[str] = []
    for edge in mirror_edges:
        if edge.txn_a in ambiguous_banks or edge.txn_b in ambiguous_banks:
            drop_pairs.add((edge.txn_a, edge.txn_b))
    for bank_id, details in sorted(ambiguous_banks.items()):
        names = sorted({name for name in details.values() if name})
        notes.append(
            f"银行流水 #{bank_id} 同日同额配到 {len(details)} 条渠道明细"
            f"（{'、'.join(names[:6])}），违反镜像 1:1，渠道镜像边全部丢弃不成组"
        )

    if not drop_pairs:
        return edges, []
    kept = [edge for edge in edges if (edge.txn_a, edge.txn_b) not in drop_pairs]
    return kept, notes


def build_channel_mirror_reasons(
    a: dict[str, Any],
    b: dict[str, Any],
    score: float,
    days_diff: float,
    weights: dict[str, float],
) -> list[dict[str, Any]]:
    """渠道镜像边的证据链（不伪造文本相似度，明确标注走硬证据通道）。"""
    pair = [int(a["id"]), int(b["id"])]
    bank = a if mirror_channel(a) else b
    detail = b if bank is a else a
    return [
        {
            "key": "amount_equal", "label": "金额相同",
            "detail": f"两笔金额均为 {yuan(int(a['amount_cent']))} 元（整数分严格相等）",
            "score": round(weights["w_amount"], 6), "pair": pair,
        },
        {
            "key": "time_diff", "label": f"时间差 {days_diff:.2f} 天",
            "detail": f"{bank['occurred_date']} 同日；可比时刻跨度 ≤2 分钟，或账单只有记账日期",
            "score": round(weights["w_time"], 6), "pair": pair,
        },
        {
            "key": "channel_mirror", "label": "渠道镜像",
            "detail": f"银行流水 {bank['source']}「{bank['merchant']}」 ↔ "
                      f"{detail['source']} 明细「{detail['merchant']}」："
                      "同一次支付在两个账单各记一遍",
            "score": round(weights["w_text"], 6), "pair": pair,
        },
        {
            "key": "cross_source", "label": "跨来源",
            "detail": f"来源渠道 {bank['source']} / {detail['source']}",
            "score": round(weights["w_cross"], 6), "pair": pair,
        },
        {
            "key": "different_bills", "label": "出自不同账单",
            "detail": f"import_id {bank.get('import_id')} / {detail.get('import_id')}",
            "score": round(weights["w_method"], 6), "pair": pair,
        },
        {
            "key": "total_score", "label": "综合得分",
            "detail": "命中渠道镜像硬证据通道（不参与文本相似度打分）",
            "score": score, "pair": pair,
        },
    ]


def evaluate_auto_merge(rows: Sequence[dict[str, Any]]) -> tuple[bool, str]:
    """判定一个 pending 组能否自动合并；返回 ``(可合并, 不可合并的原因)``。"""
    if len(rows) < 2:
        return False, "成员不足 2 条"
    if len({str(row["occurred_date"]) for row in rows}) > 1:
        return False, "不是同一天"
    if len({int(row["amount_cent"]) for row in rows}) > 1:
        return False, "金额不完全相同"
    if len({str(row["direction"]) for row in rows}) > 1:
        return False, "收支方向不一致"
    if any(str(row["direction"]) == "neutral" for row in rows):
        return False, "含不计收支行"
    # 同源缓冲：同一来源出现多笔，通常是当天的两笔真实消费，默认留人工判断。
    # 但「同源跨账单精确重复」（同日同额同商户、出自两份不同账单）例外：这是
    # 同一笔交易被重复记账，金额/商户/时刻三重硬证据足以自动合并。
    sources = [str(row["source"]) for row in rows]
    cross_dup = (
        len(rows) == 2
        and cross_statement_duplicate_match(rows[0], rows[1])[0]
    )
    if len(set(sources)) < len(sources) and not cross_dup:
        return False, "同一来源出现多笔（可能是当天的两笔真实消费）"
    # 渠道镜像对（银行流水 + 对应渠道明细）商户名天然不同，豁免同店检查；
    # 同源跨账单精确重复商户名逐字相同，自然通过下面的同店检查。
    # 组内超过 2 条时不豁免，避免一对多歧义被强行合并。
    mirror = False
    if len(rows) == 2:
        mirror, _ = channel_mirror_match(rows[0], rows[1])
    if not mirror:
        keys = [store_key(row) for row in rows]
        if not all(_same_store(keys[0], key) for key in keys):
            return False, "商户名不是同一家店"
    # 出自两个不同账单：import_id 两两不同；缺失/重复都保守留给人工审核。
    bills = [str(row.get("import_id") or "") for row in rows]
    if any(not value for value in bills) or len(set(bills)) < len(bills):
        return False, "不是来自两个不同账单的流水"
    window_ok, window_reason = _time_window_ok(rows)
    if not window_ok:
        return False, window_reason
    return True, ""


@dataclass(frozen=True)
class DetectionParams:
    """一次扫描生效的检测参数（来自 settings，环境变量优先级最高）。"""

    window_days: int = 3
    threshold: float = 0.75
    same_source_penalty: float = 0.85
    weights: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))

    @classmethod
    def load(cls) -> "DetectionParams":
        """从 ``config.get_settings()`` 读取并兼容旧四键权重。"""
        settings = config.get_settings()
        weights = dict(DEFAULT_WEIGHTS)
        raw_weights = settings.get("weights")
        if isinstance(raw_weights, dict):
            for key, value in raw_weights.items():
                canonical = _LEGACY_WEIGHT_MAP.get(str(key), str(key))
                if canonical not in weights:
                    continue
                try:
                    weights[canonical] = float(value)
                except (TypeError, ValueError):
                    continue
        try:
            window = max(1, int(settings.get("time_window_days", 3)))
        except (TypeError, ValueError):
            window = 3
        try:
            threshold = float(settings.get("similarity_threshold", 0.75))
        except (TypeError, ValueError):
            threshold = 0.75
        try:
            penalty = float(settings.get("same_source_penalty", 0.85))
        except (TypeError, ValueError):
            penalty = 0.85
        return cls(window_days=window, threshold=threshold,
                   same_source_penalty=penalty, weights=weights)


@dataclass(frozen=True)
class PairScore:
    """一条达阈值的候选边及其证据链。"""

    txn_a: int
    txn_b: int
    score: float
    reasons: list[dict[str, Any]]
    days_diff: float
    similarity: float
    cross_source: bool


class UnionFind:
    """并查集：连通分量即一个疑似重复组（§3.4.4）。"""

    def __init__(self) -> None:
        self._parent: dict[int, int] = {}

    def find(self, item: int) -> int:
        """查找根并做路径压缩。"""
        self._parent.setdefault(item, item)
        root = item
        while self._parent[root] != root:
            root = self._parent[root]
        while self._parent[item] != item:
            parent = self._parent[item]
            self._parent[item] = root
            item = parent
        return root

    def union(self, left: int, right: int) -> None:
        """合并两个集合。"""
        root_left = self.find(left)
        root_right = self.find(right)
        if root_left == root_right:
            return
        if root_left < root_right:
            self._parent[root_right] = root_left
        else:
            self._parent[root_left] = root_right

    def components(self, minimum_size: int = 2) -> list[list[int]]:
        """返回不少于 ``minimum_size`` 个成员的连通分量。"""
        grouped: dict[int, list[int]] = {}
        for item in list(self._parent.keys()):
            grouped.setdefault(self.find(item), []).append(item)
        return [sorted(items) for items in grouped.values() if len(items) >= minimum_size]


class DuplicateDetector:
    """§3.4 检测算法：分桶 -> G1~G7 -> 打分 -> UnionFind -> 组落库。

    ``scan()`` 只读取交易行，不修改任何交易业务字段、不设置 ``merged`` 状态；
    落库产生 pending 组之后，再按 ``auto_merge_same_store`` 设置调用
    :class:`AutoMergeService` 执行自动合并（自动合并同样不碰交易行）。
    """

    def __init__(self, repo: Repository | None = None) -> None:
        self.repo: Repository = repo or Repository()
        self.groups: DuplicateGroupService = DuplicateGroupService(self.repo)

    def scan(self, request: ScanRequest | None = None) -> ScanResult:
        """执行增量或全量扫描。

        Args:
            request: ``scope/mode = incremental|full``；增量模式须带 ``txn_ids``。

        Returns:
            ``ScanResult``：扫描目标数、达阈值边数、新建组数、比较对数。
        """
        req = request or ScanRequest()
        scope = "full" if str(req.scope or "").lower() == "full" else "incremental"
        if str(req.mode or "").lower() == "full":
            scope = "full"
        params = DetectionParams.load()
        suppressions = self._load_suppressions()
        merged_ids = self._merged_member_ids()
        targets = [row for row in self._targets(scope, req.txn_ids)
                   if int(row["id"]) not in merged_ids]

        bucket_sql = BUCKET_SQL_FULL if scope == "full" else BUCKET_SQL_INCREMENTAL
        seen_pairs: set[tuple[int, int]] = set()
        edges: list[PairScore] = []
        scanned_pairs = 0
        row_map: dict[int, dict[str, Any]] = {
            int(row["id"]): row for row in targets
        }

        for target in targets:
            rows = self.repo.query(bucket_sql, {
                "amount_cent": int(target["amount_cent"]),
                "occurred_date": str(target["occurred_date"]),
                "w": params.window_days,
                "t_id": int(target["id"]),
            })
            for candidate in rows:
                left_id = int(target["id"])
                right_id = int(candidate["id"])
                row_map.setdefault(right_id, candidate)
                pair = (min(left_id, right_id), max(left_id, right_id))
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)
                scanned_pairs += 1
                evaluated = self._evaluate(
                    target, candidate, params, suppressions, merged_ids
                )
                if evaluated is not None:
                    edges.append(evaluated)

        # 一对多商户硬约束：同一银行流水连到多家不同商户明细 → 镜像边全部丢弃，
        # 避免 #239 那种「示例食府 + 甲乙烧酒」两家店被并成一组。
        edges, mirror_notes = prune_ambiguous_mirror_edges(edges, row_map)
        for note in mirror_notes:
            LOGGER.info("渠道镜像一对多剪枝：%s", note)

        union_find = UnionFind()
        for edge in edges:
            union_find.union(edge.txn_a, edge.txn_b)
        components = union_find.components()
        new_groups = self.groups.persist(components, edges)
        auto_merged = self._auto_merge()
        return ScanResult(
            scanned=len(targets),
            candidates=len(edges),
            new_groups=new_groups,
            skipped="" if components else "未发现达阈值的候选对",
            scanned_pairs=scanned_pairs,
            auto_merged=auto_merged,
        )

    def _auto_merge(self) -> int:
        """扫描后按「同日 + 同店 + 同额 + 不同账单 + 时间相符」合并（可用设置关闭）。"""
        if not bool(config.get_setting("auto_merge_same_store", True)):
            return 0
        try:
            return AutoMergeService(self.repo).run().merged
        except Exception:  # noqa: BLE001 —— 自动合并失败不能影响检测结果
            LOGGER.exception("自动合并失败，相关组保留为 pending 等待人工审核")
            return 0

    def _targets(self, scope: str, txn_ids: Sequence[int]) -> list[dict[str, Any]]:
        """读取本次扫描的目标交易（只读）。"""
        base = ("SELECT * FROM transactions "
                "WHERE is_deleted = 0 AND is_revoked = 0 AND direction <> 'neutral'")
        if scope == "full":
            return self.repo.query(f"{base} ORDER BY id ASC")
        ids = [int(value) for value in txn_ids if int(value) > 0]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        return self.repo.query(
            f"{base} AND id IN ({placeholders}) ORDER BY id ASC", tuple(ids)
        )

    def _load_suppressions(self) -> set[tuple[int, int]]:
        """从数据库读取抑制对。"""
        rows = self.repo.query("SELECT txn_id_a, txn_id_b FROM duplicate_suppressions")
        return {
            (min(int(row["txn_id_a"]), int(row["txn_id_b"])),
             max(int(row["txn_id_a"]), int(row["txn_id_b"])))
            for row in rows
        }

    def _merged_member_ids(self) -> set[int]:
        """已属于 merged 组的交易，不再参与检测（G5）。"""
        rows = self.repo.query(
            "SELECT DISTINCT m.txn_id FROM duplicate_group_members m "
            "JOIN duplicate_groups g ON g.id = m.group_id WHERE g.status = 'merged'"
        )
        return {int(row["txn_id"]) for row in rows}

    def _evaluate(
        self,
        a: dict[str, Any],
        b: dict[str, Any],
        params: DetectionParams,
        suppressions: set[tuple[int, int]],
        merged_ids: set[int],
    ) -> PairScore | None:
        """对一对候选执行 G1~G7 与打分公式；淘汰返回 None。"""
        id_a, id_b = int(a["id"]), int(b["id"])
        pair = (min(id_a, id_b), max(id_a, id_b))

        # G1 金额严格相等（整数分）
        if int(a["amount_cent"]) != int(b["amount_cent"]):
            return None
        # G2 时间窗口
        delta_ts = abs(int(a["occurred_ts"]) - int(b["occurred_ts"]))
        window_seconds = params.window_days * 86400
        if delta_ts > window_seconds:
            return None
        # G3 方向一致且非 neutral
        if a["direction"] != b["direction"] or a["direction"] == "neutral":
            return None
        # G4 均未删除 / 未回滚
        if int(a["is_deleted"]) or int(b["is_deleted"]):
            return None
        if int(a["is_revoked"]) or int(b["is_revoked"]):
            return None
        # G5 抑制表 / 已合并组
        if pair in suppressions or id_a in merged_ids or id_b in merged_ids:
            return None
        serial_a = str(a["raw_serial_no"] or "").strip()
        serial_b = str(b["raw_serial_no"] or "").strip()
        # G7 相同且非空的流水号：导入阶段幂等已跳过，不进入检测
        if serial_a and serial_b and serial_a == serial_b:
            return None
        # G6 同渠道不同流水号 = 两笔真实消费（Q7 防误判）
        if (a["source"] == b["source"] and serial_a and serial_b
                and serial_a != serial_b):
            return None

        # 渠道镜像硬证据通道：银行流水与支付宝/微信明细的商户名天然不同，
        # 按 §3.4.3 打分必然低于阈值。命中则直接成边，不再看文本相似度。
        # G1~G7（含抑制对、已合并成员、删除/回滚、流水号冲突）已在上面生效。
        mirror_ok, _mirror_reason = channel_mirror_match(a, b)
        if mirror_ok:
            days_diff = delta_ts / 86400.0
            text_a = norm(f"{a['merchant']} {a['title']}")
            text_b = norm(f"{b['merchant']} {b['title']}")
            similarity = difflib.SequenceMatcher(None, text_a, text_b).ratio()
            reasons = build_channel_mirror_reasons(
                a, b, 1.0, days_diff, params.weights
            )
            return PairScore(
                txn_a=pair[0], txn_b=pair[1], score=1.0, reasons=reasons,
                days_diff=days_diff, similarity=similarity, cross_source=True,
            )

        # 同源跨账单精确重复硬证据通道：银行流水被重复导出/区间重叠时，同一笔
        # 交易在多份账单各记一遍。中行/招行无流水号、同源惩罚使常规打分仅
        # 0.638 < 0.75，会整组漏网（生产 9/10 月工资即此场景）。硬条件全部
        # 满足时直接成边，跳过文本相似度打分与同源惩罚。
        cross_ok, _cross_reason = cross_statement_duplicate_match(a, b)
        if cross_ok:
            days_diff = delta_ts / 86400.0
            reasons = build_cross_statement_reasons(a, b, params.weights)
            return PairScore(
                txn_a=pair[0], txn_b=pair[1], score=1.0, reasons=reasons,
                days_diff=days_diff, similarity=1.0, cross_source=False,
            )

        weights = params.weights
        s_amount = 1.0
        s_time = 1.0 - 0.5 * min(1.0, delta_ts / window_seconds) if window_seconds else 0.5
        text_a = norm(f"{a['merchant']} {a['title']}")
        text_b = norm(f"{b['merchant']} {b['title']}")
        s_text = difflib.SequenceMatcher(None, text_a, text_b).ratio()
        s_cross = 1.0 if a["source"] != b["source"] else 0.0
        method_tokens = _payment_tokens(a["payment_method"]) & _payment_tokens(b["payment_method"])
        s_method = 0.5 if method_tokens else 0.0

        score = (
            weights["w_amount"] * s_amount
            + weights["w_time"] * s_time
            + weights["w_text"] * s_text
            + weights["w_cross"] * s_cross
            + weights["w_method"] * s_method
        )
        penalized = a["source"] == b["source"]
        if penalized:
            score *= params.same_source_penalty
        if score < params.threshold:
            return None

        days_diff = delta_ts / 86400.0
        reasons = build_reasons(
            a, b, score, s_amount, s_time, s_text, s_cross, s_method,
            days_diff, weights, method_tokens, penalized, params.same_source_penalty,
        )
        return PairScore(
            txn_a=pair[0], txn_b=pair[1], score=round(score, 6),
            reasons=reasons, days_diff=days_diff,
            similarity=s_text, cross_source=bool(s_cross),
        )


def build_reasons(
    a: dict[str, Any],
    b: dict[str, Any],
    score: float,
    s_amount: float,
    s_time: float,
    s_text: float,
    s_cross: float,
    s_method: float,
    days_diff: float,
    weights: dict[str, float],
    method_tokens: set[str],
    penalized: bool,
    penalty: float,
) -> list[dict[str, Any]]:
    """构造四类判定理由 + 支付方式交集 + 各分项得分（证据链）。"""
    pair = [int(a["id"]), int(b["id"])]
    detail_method = ",".join(sorted(method_tokens)) if method_tokens else "无共同卡尾号/账户"
    reasons: list[dict[str, Any]] = [
        {
            "key": "amount_equal", "label": "金额相同",
            "detail": f"两笔金额均为 {yuan(int(a['amount_cent']))} 元（整数分严格相等）",
            "score": round(weights["w_amount"] * s_amount, 6), "pair": pair,
        },
        {
            "key": "time_diff", "label": f"时间差 {days_diff:.2f} 天",
            "detail": f"{a['occurred_date']} vs {b['occurred_date']}，窗口内时间差 {days_diff:.2f} 天",
            "score": round(weights["w_time"] * s_time, 6), "pair": pair,
        },
        {
            "key": "text_similarity", "label": f"文本相似度 {s_text * 100:.0f}%",
            "detail": f"商户/标题规范化后相似度 {s_text * 100:.1f}%",
            "score": round(weights["w_text"] * s_text, 6), "pair": pair,
        },
        {
            "key": "cross_source", "label": "跨来源" if s_cross else "同源",
            "detail": f"来源渠道 {a['source']} / {b['source']}",
            "score": round(weights["w_cross"] * s_cross, 6), "pair": pair,
        },
        {
            "key": "payment_method", "label": "支付方式交集",
            "detail": detail_method,
            "score": round(weights["w_method"] * s_method, 6), "pair": pair,
        },
    ]
    if penalized:
        reasons.append({
            "key": "same_source_penalty", "label": "同源惩罚",
            "detail": f"同来源乘以 {penalty} 抑制系数",
            "score": 0.0, "pair": pair,
        })
    reasons.append({
        "key": "total_score", "label": "综合得分",
        "detail": f"加权得分 {score:.4f}（阈值 0.75）",
        "score": round(score, 6), "pair": pair,
    })
    return reasons


def _group_out(row: dict[str, Any]) -> DuplicateGroupOut:
    """数据库行 -> 组摘要模型。"""
    return DuplicateGroupOut(
        id=int(row["id"]),
        status=str(row["status"]),
        score=float(row["score"] or 0),
        reasons=_parse_reasons(row["reasons"]),
        representative_txn_id=row["representative_txn_id"],
        member_count=int(row["member_count"] or 0),
        created_at=str(row["created_at"] or ""),
        updated_at=str(row["updated_at"] or ""),
        decided_at=row["decided_at"],
    )


def _audit_out(row: dict[str, Any]) -> AuditOut:
    """数据库行 -> 审计模型。"""
    member_ids = _parse_json(row["member_ids"], [])
    if not isinstance(member_ids, list):
        member_ids = []
    before = _parse_json(row["before_snapshot"], {})
    after = _parse_json(row["after_snapshot"], {})
    return AuditOut(
        id=int(row["id"]),
        group_id=int(row["group_id"] or 0),
        import_id=row["import_id"],
        action=str(row["action"]),
        actor=str(row["actor"] or "user"),
        member_ids=[int(item) for item in member_ids],
        score=float(row["score"] or 0),
        before_snapshot=before if isinstance(before, dict) else {},
        after_snapshot=after if isinstance(after, dict) else {},
        detail=str(row["detail"] or ""),
        created_at=str(row["created_at"] or ""),
    )


class AuditService:
    """``merge_audits`` append-only 读写与一键撤销（§7.8）。"""

    def __init__(self, repo: Repository | None = None) -> None:
        self.repo: Repository = repo or Repository()

    def append(
        self,
        connection: Any,
        group_id: int,
        action: str,
        member_ids: Sequence[int],
        score: float,
        before: dict[str, Any],
        after: dict[str, Any],
        detail: str = "",
        import_id: int | None = None,
    ) -> int:
        """追加一条审计记录（调用方负责事务）。"""
        cursor = connection.execute(
            "INSERT INTO merge_audits (group_id, import_id, action, actor, member_ids, score, "
            "before_snapshot, after_snapshot, detail, created_at) "
            "VALUES (?, ?, ?, 'user', ?, ?, ?, ?, ?, ?)",
            (int(group_id), import_id, str(action), _json_text(list(member_ids)),
             float(score), _json_text(before), _json_text(after), str(detail),
             config.now_iso()),
        )
        return int(cursor.lastrowid)

    def list_audits(
        self, group_id: int | None = None, page: int = 1, size: int = 50
    ) -> tuple[list[AuditOut], int]:
        """分页查询审计记录（合并历史 Tab）。"""
        where = "WHERE group_id = ?" if group_id is not None else ""
        params: tuple[Any, ...] = (int(group_id),) if group_id is not None else ()
        total = int(self.repo.scalar(
            f"SELECT COUNT(*) FROM merge_audits {where}", params
        ))
        rows = self.repo.query(
            f"SELECT * FROM merge_audits {where} ORDER BY id DESC LIMIT ? OFFSET ?",
            (*params, int(size), (int(page) - 1) * int(size)),
        )
        return [_audit_out(row) for row in rows], total

    def get_audit(self, audit_id: int) -> AuditOut:
        """查询单条审计记录。"""
        row = self.repo.query_one("SELECT * FROM merge_audits WHERE id = ?", (audit_id,))
        if row is None:
            raise BizError.not_found(f"审计记录 {audit_id} 不存在")
        return _audit_out(row)

    def undo(self, audit_id: int) -> UndoResult:
        """一键撤销合并：置 ``undone`` + 解除成员关联 + 按快照逐字段校验。

        全程不 UPDATE / DELETE ``transactions`` 与 ``raw_transactions``，
        因此撤销后交易行与合并前逐字段完全一致。
        """
        audit = self.get_audit(audit_id)
        before = audit.before_snapshot
        if not before or "transactions" not in before:
            raise BizError(
                int(ErrorCode.UNDO_FAILED),
                f"审计 {audit_id} 缺少 before_snapshot，无法撤销", 409,
            )
        group_row = self.repo.query_one(
            "SELECT * FROM duplicate_groups WHERE id = ?", (audit.group_id,)
        )
        if group_row is None:
            raise BizError(int(ErrorCode.UNDO_FAILED), f"组 {audit.group_id} 不存在", 409)
        if str(group_row["status"]) != GroupStatus.MERGED.value:
            raise BizError(
                int(ErrorCode.UNDO_FAILED),
                f"组 {audit.group_id} 当前状态为 {group_row['status']}，仅 merged 可撤销", 409,
            )

        member_rows = self.repo.query(
            "SELECT * FROM duplicate_group_members WHERE group_id = ? ORDER BY id",
            (audit.group_id,),
        )
        member_ids = [int(row["txn_id"]) for row in member_rows]
        if not member_ids:
            member_ids = [int(item) for item in audit.member_ids]
        stamp = config.now_iso()
        before_state = {
            "group": dict(group_row),
            "members": [dict(row) for row in member_rows],
        }
        suppressions_removed = 0
        suppressions_written = 0
        was_auto = str(group_row["decided_by"] or "") == "auto"

        with self.repo.transaction() as connection:
            connection.execute(
                "UPDATE duplicate_groups SET status = 'undone', representative_txn_id = NULL, "
                "updated_at = ?, decided_at = ? WHERE id = ?",
                (stamp, stamp, audit.group_id),
            )
            connection.execute(
                "DELETE FROM duplicate_group_members WHERE group_id = ?",
                (audit.group_id,),
            )
            for index, left in enumerate(member_ids):
                for right in member_ids[index + 1:]:
                    cursor = connection.execute(
                        "DELETE FROM duplicate_suppressions WHERE txn_id_a = ? AND txn_id_b = ?",
                        (min(left, right), max(left, right)),
                    )
                    suppressions_removed += int(cursor.rowcount)
            if was_auto:
                # 撤销的是自动合并：写抑制对，避免下一轮扫描又把这一组自动合上
                # （用户的撤销意图必须持久，否则撤销等于无效）。
                suppressions_written = DuplicateGroupService._write_suppressions(
                    connection, member_ids, "undo", stamp
                )
            after_state = {
                "group": {"status": GroupStatus.UNDONE.value,
                          "representative_txn_id": None,
                          "member_count": 0, "updated_at": stamp},
                "members": [],
                "suppressions_removed": suppressions_removed,
                "suppressions_written": suppressions_written,
            }
            self.append(
                connection, audit.group_id, "undo", member_ids, audit.score,
                before_state, after_state,
                f"撤销合并（来源审计 {audit_id}），恢复 {len(member_ids)} 条独立记录",
            )

        verified = self._verify_snapshot(before)
        if not verified:
            LOGGER.error("撤销校验失败：组 %s 的交易行与合并前快照不一致", audit.group_id)
        return UndoResult(
            group_id=audit.group_id,
            restored_members=len(member_ids),
            status=GroupStatus.UNDONE.value,
            verified=verified,
            audit_id=audit_id,
        )

    def _verify_snapshot(self, before: dict[str, Any]) -> bool:
        """逐字段比对交易行与原始行是否与合并前快照一致。"""
        for snapshot in before.get("transactions", []):
            txn_id = int(snapshot["id"])
            current = self.repo.query_one(
                "SELECT * FROM transactions WHERE id = ?", (txn_id,)
            )
            if current is None:
                return False
            for key, value in snapshot.items():
                if key not in current or current[key] != value:
                    return False
        for snapshot in before.get("raw_transactions", []):
            raw_id = int(snapshot["id"])
            current = self.repo.query_one(
                "SELECT * FROM raw_transactions WHERE id = ?", (raw_id,)
            )
            if current is None:
                return False
            for key, value in snapshot.items():
                if key not in current or current[key] != value:
                    return False
        return True


class DuplicateGroupService:
    """疑似重复组落库、列表、详情与 split/ignore/unignore 决策。"""

    def __init__(self, repo: Repository | None = None) -> None:
        self.repo: Repository = repo or Repository()
        self.audits: AuditService = AuditService(self.repo)

    def persist(
        self, components: Sequence[Sequence[int]], edges: Sequence[PairScore]
    ) -> int:
        """把连通分量落库为 pending 组；返回新建组数。

        仅写 ``duplicate_groups`` / ``duplicate_group_members`` / ``merge_audits``；
        **零 transactions 写入**（统计口径由组状态 + 成员关系驱动，见模块说明）。
        """
        if not components:
            return 0
        all_ids = sorted({int(txn_id) for component in components for txn_id in component})
        placeholders = ",".join("?" for _ in all_ids)
        txn_rows = self.repo.query(
            f"SELECT * FROM transactions WHERE id IN ({placeholders})", tuple(all_ids)
        )
        txn_map = {int(row["id"]): row for row in txn_rows}
        stamp = config.now_iso()
        new_groups = 0

        with self.repo.transaction() as connection:
            for component in components:
                ids = sorted({int(value) for value in component})
                comp_edges = [
                    edge for edge in edges
                    if edge.txn_a in ids and edge.txn_b in ids
                ]
                max_score = max((edge.score for edge in comp_edges), default=0.0)
                reasons: list[dict[str, Any]] = [
                    reason for edge in comp_edges for reason in edge.reasons
                ]

                existing = connection.execute(
                    "SELECT g.* FROM duplicate_groups g "
                    "JOIN duplicate_group_members m ON m.group_id = g.id "
                    "WHERE g.status = 'pending' AND m.txn_id IN (" + ",".join("?" for _ in ids) + ") "
                    "ORDER BY g.id ASC LIMIT 1",
                    tuple(ids),
                ).fetchone()

                if existing is not None:
                    group_id = int(existing["id"])
                    old_members = [
                        int(row[0]) for row in connection.execute(
                            "SELECT txn_id FROM duplicate_group_members WHERE group_id = ?",
                            (group_id,),
                        ).fetchall()
                    ]
                    merged_ids = sorted(set(old_members) | set(ids))
                    old_reasons = _parse_json(existing["reasons"], [])
                    if not isinstance(old_reasons, list):
                        old_reasons = []
                    combined = old_reasons + reasons
                    representative = self._representative(merged_ids, txn_map, connection)
                    connection.execute(
                        "UPDATE duplicate_groups SET score = ?, reasons = ?, "
                        "representative_txn_id = ?, member_count = ?, updated_at = ? WHERE id = ?",
                        (max(float(existing["score"] or 0), max_score),
                         _json_text(combined), representative, len(merged_ids),
                         stamp, group_id),
                    )
                    self._upsert_members(connection, group_id, merged_ids,
                                         representative, comp_edges, stamp)
                    before = {"group": dict(existing), "member_count": len(old_members)}
                    after = {"group_id": group_id, "member_count": len(merged_ids),
                             "score": max_score, "incremental_merged": True}
                    self.audits.append(
                        connection, group_id, "detect", merged_ids, max_score,
                        before, after, "增量并入已有 pending 组",
                    )
                else:
                    representative = self._representative(ids, txn_map, connection)
                    cursor = connection.execute(
                        "INSERT INTO duplicate_groups (status, score, reasons, "
                        "representative_txn_id, member_count, created_at, updated_at, decided_by) "
                        "VALUES ('pending', ?, ?, ?, ?, ?, ?, 'user')",
                        (max_score, _json_text(reasons), representative,
                         len(ids), stamp, stamp),
                    )
                    group_id = int(cursor.lastrowid)
                    self._upsert_members(connection, group_id, ids,
                                         representative, comp_edges, stamp)
                    self.audits.append(
                        connection, group_id, "detect", ids, max_score,
                        {}, {"group_id": group_id, "status": "pending",
                             "score": max_score, "member_count": len(ids),
                             "representative_txn_id": representative},
                        f"检测生成疑似重复组（{len(comp_edges)} 条边）",
                    )
                    new_groups += 1
        return new_groups

    @staticmethod
    def _representative(
        ids: Sequence[int], txn_map: dict[int, dict[str, Any]], connection: Any
    ) -> int | None:
        """代表行：组内最早 ``occurred_ts`` 且非 neutral（§3.4.4）。"""
        candidates: list[dict[str, Any]] = []
        for txn_id in ids:
            row = txn_map.get(txn_id)
            if row is None:
                row = connection.execute(
                    "SELECT * FROM transactions WHERE id = ?", (txn_id,)
                ).fetchone()
                if row is not None:
                    row = dict(row)
            if row is not None and str(row["direction"]) != "neutral":
                candidates.append(dict(row))
        if not candidates:
            return min(ids) if ids else None
        return int(min(candidates, key=lambda item: (int(item["occurred_ts"]),
                                                     int(item["id"])))["id"])

    @staticmethod
    def _upsert_members(
        connection: Any,
        group_id: int,
        ids: Sequence[int],
        representative: int | None,
        edges: Sequence[PairScore],
        stamp: str,
    ) -> None:
        """写入 / 更新组成员（``uk_dgm_group_txn`` 防重复）。"""
        edge_score: dict[int, float] = {}
        for edge in edges:
            for txn_id in (edge.txn_a, edge.txn_b):
                edge_score[txn_id] = max(edge_score.get(txn_id, 0.0), edge.score)
        for txn_id in ids:
            role = "representative" if representative == txn_id else "member"
            connection.execute(
                "INSERT OR IGNORE INTO duplicate_group_members "
                "(group_id, txn_id, role, score, created_at) VALUES (?, ?, ?, ?, ?)",
                (group_id, txn_id, role, edge_score.get(txn_id, 0.0), stamp),
            )
            connection.execute(
                "UPDATE duplicate_group_members SET role = ?, score = ? "
                "WHERE group_id = ? AND txn_id = ?",
                (role, edge_score.get(txn_id, 0.0), group_id, txn_id),
            )

    def list_groups(
        self, status: str | None = None, page: int = 1, size: int = 50
    ) -> tuple[list[DuplicateGroupOut], int, int]:
        """组列表（得分降序）与待处理角标数。"""
        where = "WHERE status = ?" if status else ""
        params: tuple[Any, ...] = (status,) if status else ()
        total = int(self.repo.scalar(
            f"SELECT COUNT(*) FROM duplicate_groups {where}", params
        ))
        rows = self.repo.query(
            f"SELECT * FROM duplicate_groups {where} ORDER BY score DESC, id DESC "
            f"LIMIT ? OFFSET ?",
            (*params, int(size), (int(page) - 1) * int(size)),
        )
        pending_count = int(self.repo.scalar(
            "SELECT COUNT(*) FROM duplicate_groups WHERE status = 'pending'"
        ))
        return [_group_out(row) for row in rows], total, pending_count

    def get_group(self, group_id: int) -> dict[str, Any]:
        """读取组行；不存在抛 3001。"""
        row = self.repo.query_one(
            "SELECT * FROM duplicate_groups WHERE id = ?", (group_id,)
        )
        if row is None:
            raise BizError.not_found(f"疑似重复组 {group_id} 不存在")
        return dict(row)

    def get_detail(self, group_id: int) -> DuplicateGroupDetail:
        """组详情：并排全字段（直接查 transactions / raw_transactions，不过视图）+ 审计。"""
        group = self.get_group(group_id)
        detail = DuplicateGroupDetail(**_group_out(group).model_dump())
        member_rows = self.repo.query(
            "SELECT * FROM duplicate_group_members WHERE group_id = ? ORDER BY id ASC",
            (group_id,),
        )
        members: list[DuplicateMemberOut] = []
        for member in member_rows:
            txn_row = self.repo.query_one(
                "SELECT * FROM transactions WHERE id = ?", (int(member["txn_id"]),)
            )
            transaction = TransactionOut.from_row(txn_row) if txn_row is not None else None
            raw_payload: dict[str, Any] = {}
            raw_out: RawTransactionOut | None = None
            if txn_row is not None:
                raw_row = self.repo.query_one(
                    "SELECT * FROM raw_transactions WHERE id = ?",
                    (int(txn_row["raw_id"]),),
                )
                if raw_row is not None:
                    raw_payload = _parse_json(raw_row["raw_payload"], {})
                    if not isinstance(raw_payload, dict):
                        raw_payload = {}
                    raw_out = RawTransactionOut(
                        id=int(raw_row["id"]),
                        import_id=int(raw_row["import_id"]),
                        source=str(raw_row["source"]),
                        source_row_no=int(raw_row["source_row_no"]),
                        raw_serial_no=raw_row["raw_serial_no"],
                        occurred_at_raw=str(raw_row["occurred_at_raw"]),
                        original_amount_signed=str(raw_row["original_amount_signed"]),
                        original_direction=str(raw_row["original_direction"]),
                        raw_payload=raw_payload,
                        parse_warning=str(raw_row["parse_warning"]),
                        is_revoked=int(raw_row["is_revoked"]),
                    )
            members.append(DuplicateMemberOut(
                txn_id=int(member["txn_id"]),
                role=str(member["role"]),
                score=float(member["score"] or 0),
                transaction=transaction,
                raw=raw_out,
            ))
        audits, _ = self.audits.list_audits(group_id=group_id, page=1, size=100)
        detail.members = members
        detail.audits = audits
        detail.member_count = len(members) or int(group["member_count"] or 0)
        return detail

    def decide(
        self, group_id: int, action: str, permanent: bool = False, note: str = ""
    ) -> DuplicateGroupOut:
        """split / ignore / unignore 状态机 + 抑制表 + 审计。"""
        if action not in ("split", "ignore", "unignore"):
            raise BizError.invalid_param(f"非法决策动作：{action}")
        group = self.get_group(group_id)
        current = str(group["status"])
        if action in ("split", "ignore") and current != GroupStatus.PENDING.value:
            raise BizError.not_found(
                f"组 {group_id} 状态为 {current}，仅 pending 可执行 {action}"
            )
        if action == "unignore" and current != GroupStatus.IGNORED.value:
            raise BizError.not_found(
                f"组 {group_id} 状态为 {current}，仅 ignored 可取消忽略"
            )

        member_ids = [
            int(row["txn_id"]) for row in self.repo.query(
                "SELECT txn_id FROM duplicate_group_members WHERE group_id = ? ORDER BY id",
                (group_id,),
            )
        ]
        before = {"group": group, "member_ids": member_ids}
        stamp = config.now_iso()
        new_status = {
            "split": GroupStatus.SPLIT.value,
            "ignore": GroupStatus.IGNORED.value,
            "unignore": GroupStatus.PENDING.value,
        }[action]
        with self.repo.transaction() as connection:
            connection.execute(
                "UPDATE duplicate_groups SET status = ?, updated_at = ?, decided_at = ? "
                "WHERE id = ?",
                (new_status, stamp, stamp if action != "unignore" else None, group_id),
            )
            if action == "unignore":
                self._remove_suppressions(connection, member_ids)
            else:
                # split / ignore 均写抑制对，防止同一组反复提示（§3.4.4）
                self._write_suppressions(connection, member_ids, action, stamp)
            after = {"group": {"status": new_status}, "member_ids": member_ids,
                     "permanent": permanent, "note": note}
            self.audits.append(
                connection, group_id, action, member_ids,
                float(group["score"] or 0), before, after,
                f"{action} 决策（{note or '无备注'}）",
            )
        updated = self.get_group(group_id)
        return _group_out(updated)

    @staticmethod
    def _write_suppressions(
        connection: Any, member_ids: Sequence[int], reason: str, stamp: str
    ) -> int:
        """写入抑制对，防止反复提示（Q7 / §3.4.4）。"""
        ordered = sorted(set(int(value) for value in member_ids))
        written = 0
        for index, left in enumerate(ordered):
            for right in ordered[index + 1:]:
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO duplicate_suppressions "
                    "(txn_id_a, txn_id_b, reason, created_at) VALUES (?, ?, ?, ?)",
                    (left, right, reason, stamp),
                )
                written += int(cursor.rowcount)
        return written

    @staticmethod
    def _remove_suppressions(connection: Any, member_ids: Sequence[int]) -> int:
        """删除组内抑制对（unignore / undo）。"""
        ordered = sorted(set(int(value) for value in member_ids))
        removed = 0
        for index, left in enumerate(ordered):
            for right in ordered[index + 1:]:
                cursor = connection.execute(
                    "DELETE FROM duplicate_suppressions WHERE txn_id_a = ? AND txn_id_b = ?",
                    (left, right),
                )
                removed += int(cursor.rowcount)
        return removed


class MergeService:
    """人工确认合并（C3/C4）：只改组状态与成员角色，绝不碰交易行。"""

    def __init__(self, repo: Repository | None = None) -> None:
        self.repo: Repository = repo or Repository()
        self.groups: DuplicateGroupService = DuplicateGroupService(self.repo)
        self.audits: AuditService = AuditService(self.repo)

    def _snapshot(self, group_id: int, group: dict[str, Any]) -> dict[str, Any]:
        """构造含全字段交易行与原始行的前后快照（C4 / C5）。"""
        member_rows = [
            dict(row) for row in self.repo.query(
                "SELECT * FROM duplicate_group_members WHERE group_id = ? ORDER BY id",
                (group_id,),
            )
        ]
        member_ids = [int(row["txn_id"]) for row in member_rows]
        transactions: list[dict[str, Any]] = []
        raw_transactions: list[dict[str, Any]] = []
        for txn_id in member_ids:
            row = self.repo.query_one(
                "SELECT * FROM transactions WHERE id = ?", (txn_id,)
            )
            if row is None:
                continue
            transactions.append(dict(row))
            raw = self.repo.query_one(
                "SELECT * FROM raw_transactions WHERE id = ?", (int(row["raw_id"]),)
            )
            if raw is not None:
                raw_transactions.append(dict(raw))
        return {
            "captured_at": config.now_iso(),
            "group": group,
            "members": member_rows,
            "member_ids": member_ids,
            "transactions": transactions,
            "raw_transactions": raw_transactions,
        }

    def merge(
        self, group_id: int, representative_txn_id: int | None = None,
        note: str = "", decided_by: str = "user",
    ) -> tuple[DuplicateGroupOut, int]:
        """确认合并，返回 ``(组摘要, audit_id)``。

        ``decided_by`` 取 ``user`` / ``auto``：自动合并走的是同一条路径，只是
        决策者与审计文案不同，撤销、快照校验、快照恢复全部共用。

        事务内只执行：
        ``UPDATE duplicate_groups SET status='merged', representative_txn_id``、
        ``UPDATE duplicate_group_members SET role``、``INSERT merge_audits``。
        **没有任何 transactions / raw_transactions 写操作**（C6）。
        """
        group = self.groups.get_group(group_id)
        if str(group["status"]) != GroupStatus.PENDING.value:
            raise BizError.not_found(
                f"组 {group_id} 状态为 {group['status']}，仅 pending 可合并"
            )
        before = self._snapshot(group_id, group)
        member_ids = [int(value) for value in before["member_ids"]]
        if len(member_ids) < 2:
            raise BizError.not_found(f"组 {group_id} 成员不足 2 条，无法合并")

        txn_map = {int(row["id"]): row for row in before["transactions"]}
        if representative_txn_id is not None:
            if int(representative_txn_id) not in member_ids:
                raise BizError.invalid_param(
                    f"代表行 {representative_txn_id} 不属于组 {group_id}"
                )
            representative = int(representative_txn_id)
        else:
            representative = DuplicateGroupService._representative(
                member_ids, txn_map, self.repo.conn
            )

        stamp = config.now_iso()
        audit_id = 0
        with self.repo.transaction() as connection:
            connection.execute(
                "UPDATE duplicate_groups SET status = 'merged', "
                "representative_txn_id = ?, decided_at = ?, decided_by = ?, "
                "updated_at = ? WHERE id = ?",
                (representative, stamp, decided_by, stamp, group_id),
            )
            connection.execute(
                "UPDATE duplicate_group_members SET role = CASE "
                "WHEN txn_id = ? THEN 'representative' ELSE 'member' END "
                "WHERE group_id = ?",
                (representative, group_id),
            )
            after_group = dict(self.repo.query_one(
                "SELECT * FROM duplicate_groups WHERE id = ?", (group_id,)
            ) or {})
            after = {
                "captured_at": stamp,
                "group": after_group,
                "member_ids": member_ids,
                "representative_txn_id": representative,
                "transactions": before["transactions"],
                "raw_transactions": before["raw_transactions"],
                "note": note,
            }
            audit_id = self.audits.append(
                connection, group_id, "merge", member_ids,
                float(group["score"] or 0), before, after,
                f"{'自动' if decided_by == 'auto' else '人工'}合并，"
                f"代表行 {representative}（{note or '无备注'}）",
            )
        return _group_out(self.groups.get_group(group_id)), audit_id


@dataclass(frozen=True)
class AutoMergeItem:
    """一个 pending 组的自动合并判定结果。"""

    group_id: int
    merged: bool
    reason: str
    member_count: int
    amount_cent: int
    store: str
    sources: str


@dataclass(frozen=True)
class AutoMergeResult:
    """一次自动合并批处理的结果。"""

    scanned_groups: int = 0
    eligible: int = 0
    merged: int = 0
    skipped: int = 0
    dry_run: bool = False
    items: list[AutoMergeItem] = field(default_factory=list)


class AutoMergeService:
    """把满足全部硬条件的 pending 组直接合并。

    条件：同一天 + 相同金额 + 同方向 + 每来源一条 + 出自不同账单 +
    可比时刻相差 ≤2 分钟（仅日期账单跳过该条）；商户名须同店，**渠道镜像对
    （银行流水 + 对应渠道明细，商户名天然不同）豁免同店检查**。走的是
    :meth:`MergeService.merge` 同一条路径（改状态 + 角色 + 审计），交易行零写入；
    撤销与人工合并完全一致，撤销后不会被再次自动合上。
    """

    def __init__(self, repo: Repository | None = None) -> None:
        self.repo: Repository = repo or Repository()
        self.merges: MergeService = MergeService(self.repo)

    def run(
        self, group_ids: Sequence[int] | None = None, dry_run: bool = False
    ) -> AutoMergeResult:
        """扫描 pending 组并按规则自动合并；``dry_run`` 只判定不落库。"""
        items: list[AutoMergeItem] = []
        eligible = 0
        merged = 0
        suppressions = self._suppressed_pairs()
        for group_id, rows, stale_ids in self._candidates(group_ids):
            ok, reason = evaluate_auto_merge(rows)
            # 抑制对是用户撤销/拆分时写下的「不要再自动合上」意愿。检测层已
            # 按对过滤，但连通分量可能把被抑制的两条间接并进同一组，故此处
            # 再按组复核一次，宁可留人工审核也不越过用户决策。
            if ok and self._has_suppressed_pair(rows, suppressions):
                ok = False
                reason = "组内存在撤销时写下的抑制对，保留人工审核"
            sources = "/".join(sorted({str(row["source"]) for row in rows}))
            # 同店配对沿用原审计文案；只有「商户名不同但属渠道镜像」的新场景
            # 才换成镜像文案，避免改动既有合并的审计语义。
            note = AUTO_MERGE_NOTE
            if len(rows) == 2 and channel_mirror_match(rows[0], rows[1])[0]:
                mirror_keys = [store_key(row) for row in rows]
                if not _same_store(mirror_keys[0], mirror_keys[1]):
                    note = CHANNEL_MIRROR_NOTE
            elif len(rows) == 2 and cross_statement_duplicate_match(rows[0], rows[1])[0]:
                note = CROSS_STATEMENT_DUP_NOTE
            final_reason = reason
            if ok:
                eligible += 1
                if dry_run:
                    final_reason = "满足自动合并条件（试算未执行）"
                else:
                    try:
                        # 组里若残留已撤销 / 已删除的行（历史脏组），先把它们剔出成员表，
                        # 否则 _representative 可能选中一条不进统计的行，导致合并后少一条。
                        self._prune_members(group_id, stale_ids)
                        self.merges.merge(
                            group_id, note=note, decided_by="auto"
                        )
                    except BizError as exc:
                        ok = False
                        final_reason = f"合并失败：{exc.message}"
                    else:
                        merged += 1
                        final_reason = note
            items.append(AutoMergeItem(
                group_id=group_id,
                merged=ok,
                reason=final_reason,
                member_count=len(rows),
                amount_cent=int(rows[0]["amount_cent"]) if rows else 0,
                store=store_key(rows[0]) if rows else "",
                sources=sources,
            ))
        return AutoMergeResult(
            scanned_groups=len(items),
            eligible=eligible,
            merged=merged,
            skipped=len(items) - eligible,
            dry_run=dry_run,
            items=items,
        )

    def _candidates(
        self, group_ids: Sequence[int] | None
    ) -> Iterator[tuple[int, list[dict[str, Any]], list[int]]]:
        """逐个产出 ``(组 id, 有效成员交易行, 需剔除的脏成员 id)``。

        已删除 / 已回滚的成员不参与判定（否则整组会被永久跳过），合并前统一剔除。
        """
        sql = "SELECT id FROM duplicate_groups WHERE status = 'pending'"
        params: tuple[Any, ...] = ()
        if group_ids:
            ids = [int(value) for value in group_ids if int(value) > 0]
            if not ids:
                return
            sql += " AND id IN (" + ",".join("?" for _ in ids) + ")"
            params = tuple(ids)
        for row in self.repo.query(f"{sql} ORDER BY id ASC", params):
            group_id = int(row["id"])
            member_rows = self.repo.query(
                "SELECT txn_id FROM duplicate_group_members WHERE group_id = ? ORDER BY id",
                (group_id,),
            )
            txn_ids = [int(member["txn_id"]) for member in member_rows]
            if not txn_ids:
                continue
            placeholders = ",".join("?" for _ in txn_ids)
            txns = [
                dict(txn) for txn in self.repo.query(
                    f"SELECT * FROM transactions WHERE id IN ({placeholders})",
                    tuple(txn_ids),
                )
            ]
            stale = [
                int(txn["id"]) for txn in txns
                if int(txn["is_deleted"]) or int(txn["is_revoked"])
            ]
            valid = [txn for txn in txns if int(txn["id"]) not in set(stale)]
            if len(valid) < 2:
                continue
            yield group_id, valid, stale

    def _suppressed_pairs(self) -> set[tuple[int, int]]:
        """读取撤销 / 拆分时写下的抑制对。"""
        return {
            (min(int(row["txn_id_a"]), int(row["txn_id_b"])),
             max(int(row["txn_id_a"]), int(row["txn_id_b"])))
            for row in self.repo.query(
                "SELECT txn_id_a, txn_id_b FROM duplicate_suppressions"
            )
        }

    @staticmethod
    def _has_suppressed_pair(
        rows: Sequence[dict[str, Any]], suppressions: set[tuple[int, int]]
    ) -> bool:
        ids = sorted(int(row["id"]) for row in rows)
        return any(
            (ids[i], ids[j]) in suppressions
            for i in range(len(ids)) for j in range(i + 1, len(ids))
        )

    def _prune_members(self, group_id: int, txn_ids: Sequence[int]) -> None:
        """把已删除 / 已回滚的行从组成员里剔除，并同步 ``member_count``。"""
        if not txn_ids:
            return
        placeholders = ",".join("?" for _ in txn_ids)
        stamp = config.now_iso()
        with self.repo.transaction() as connection:
            connection.execute(
                f"DELETE FROM duplicate_group_members WHERE group_id = ? "
                f"AND txn_id IN ({placeholders})",
                (group_id, *txn_ids),
            )
            remaining = int(connection.execute(
                "SELECT COUNT(*) FROM duplicate_group_members WHERE group_id = ?",
                (group_id,),
            ).fetchone()[0])
            connection.execute(
                "UPDATE duplicate_groups SET member_count = ?, updated_at = ? WHERE id = ?",
                (remaining, stamp, group_id),
            )


__all__ = [
    "DEFAULT_WEIGHTS", "BUCKET_SQL_FULL", "BUCKET_SQL_INCREMENTAL",
    "DetectionParams", "PairScore", "UnionFind", "DuplicateDetector",
    "DuplicateGroupService", "MergeService", "AuditService",
    "AutoMergeService", "AutoMergeResult", "AutoMergeItem",
    "evaluate_auto_merge", "store_key", "AUTO_MERGE_NOTE",
    "AUTO_MERGE_MIN_STORE_LEN", "AUTO_MERGE_TIME_WINDOW_SECONDS",
    "build_reasons", "yuan",
    "channel_mirror_match", "mirror_channel", "build_channel_mirror_reasons",
    "prune_ambiguous_mirror_edges",
    "CHANNEL_MIRROR_NOTE", "CHANNEL_MIRROR_PREFIXES",
    "cross_statement_duplicate_match", "build_cross_statement_reasons",
    "_normalized_identity", "CROSS_STATEMENT_DUP_NOTE",
]
