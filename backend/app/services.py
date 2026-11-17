"""业务服务层：归一化、幂等、导入事务、分类规则、设置、明细与统计/导出。

T02 落地 Normalizer / IdempotencyGuard / ImportService / CategoryRuleService /
SettingsService；T04 扩展 ``TransactionService`` / ``StatsService`` / ``ExportService``。

**统计口径硬约束**：看板 / 明细 / 导出唯一查询 ``v_effective_transactions``；
求和一律 ``SUM(amount_cent)`` 整数聚合后再转 ``Decimal``，杜绝浮点误差。
``merged`` 组只取代表行、``neutral`` 排除、退款归 ``income/退款``，
全部由视图的「组状态 + 成员关系」NOT EXISTS 子查询保证。
"""

from __future__ import annotations

import csv
import importlib
import importlib.util
import io
import json
import logging
import sqlite3
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Sequence

from app import config
from app.db import Repository
from app.parsers import ParseContext, check_extension, parse_file
from app.parsers.common import ParseError, guess_category, row_to_payload_json, sha256_bytes
from app.schemas import (
    CATEGORY_VALUES,
    DEFAULT_CATEGORY,
    DIRECTION_VALUES,
    SOURCE_VALUES,
    BizError,
    Category,
    CategoryRuleIn,
    CategoryRuleOut,
    CategoryRulePreview,
    CalendarDay,
    CalendarOut,
    CategorySlice,
    Direction,
    ErrorCode,
    ImportBatchResult,
    ImportChannel,
    ImportFileResult,
    ImportOut,
    ImportStatus,
    MerchantTop,
    MonthlyPoint,
    RawRow,
    RawTransactionOut,
    RevokeResult,
    ScanRequest,
    SettingsIn,
    SettingsOut,
    SourceSlice,
    StatsOverview,
    TransactionOut,
    TransactionPatch,
    TransactionQuery,
)

LOGGER: logging.Logger = logging.getLogger("bill_analyzer.services")


def cents_to_yuan(cents: int) -> str:
    """整数分 -> 元字符串（2 位小数）。"""
    return f"{(Decimal(int(cents)) / Decimal(100)).quantize(Decimal('0.01')):.2f}"


def yuan_to_cents(value: str) -> int:
    """元字符串 -> 整数分（ROUND_HALF_UP）。"""
    from decimal import ROUND_HALF_UP

    amount = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return abs(int(amount * 100))


# 「显示来源」：银行流水侧（boc / cmb）的渠道镜像按商户名前缀归到支付宝 / 微信。
#
# 这是**只读计算列**，绝不 UPDATE ``transactions.source``：该列同时是
# ``(source, raw_serial_no)`` 导入幂等键、重复检测「跨来源」证据与同源惩罚的
# 组成部分，改值会导致同一份银行账单重新导入时重复插入、撤销后自动合并判为同源。
# 只要「来源是 boc/cmb + 商户名带渠道前缀」即映射，其余一律保留原来源；
# 原始行 ``raw_transactions`` 始终保真。
#
# 早期版本额外要求「处于重复组」，但重复检测对商户名差异大的渠道镜像会漏判
# （例：银行侧「支付宝-示例丙」↔ 支付宝侧「示例烧烤」，同日同额仅差 5 秒，
# 却因店名不匹配未成组），结果用户仍看到大量「中国银行 / 招商银行」。
# 故改为按商户名前缀判定，与是否形成重复组无关。
SOURCE_DISPLAY_TEMPLATE: str = (
    "CASE WHEN {a}source IN ('boc', 'cmb') "
    "AND ({a}merchant LIKE '支付宝%' OR {a}merchant LIKE '财付通%') "
    "THEN CASE WHEN {a}merchant LIKE '支付宝%' THEN 'alipay' ELSE 'wechat' END "
    "ELSE {a}source END"
)


def source_display_expr(alias: str = "v") -> str:
    """按表别名展开「显示来源」SQL 表达式（明细 / 看板 / 筛选 / 导出共用）。"""
    prefix = f"{alias}." if alias else ""
    return SOURCE_DISPLAY_TEMPLATE.format(a=prefix)


def _filter_clause(
    query: TransactionQuery | None, alias: str = "v"
) -> tuple[str, tuple[Any, ...]]:
    """把统一筛选条件编译成作用于 ``v_effective_transactions`` 的 WHERE 子句。

    明细 / 6 类看板 / 导出共用本函数，保证三者口径完全一致（D1 / D4）。
    参数全部占位符绑定，避免 SQL 注入；枚举合法性由 API 层校验。
    """
    filters = query or TransactionQuery()
    prefix = f"{alias}." if alias else ""
    clauses: list[str] = []
    params: list[Any] = []

    if filters.date_from:
        clauses.append(f"{prefix}occurred_date >= ?")
        params.append(filters.date_from)
    if filters.date_to:
        clauses.append(f"{prefix}occurred_date <= ?")
        params.append(filters.date_to)
    for field, values in (
        ("source", filters.sources),
        ("category", filters.categories),
        ("direction", filters.directions),
    ):
        if values:
            holders = ",".join("?" for _ in values)
            # 渠道筛选按「显示来源」走，保证与明细徽标、看板占比、下钻口径一致；
            # 底层 transactions.source 仍为 boc/cmb，导入幂等不受影响。
            column = source_display_expr(alias) if field == "source" else f"{prefix}{field}"
            clauses.append(f"({column}) IN ({holders})")
            params.extend(str(value) for value in values)
    if filters.amount_min not in (None, ""):
        clauses.append(f"{prefix}amount_cent >= ?")
        params.append(yuan_to_cents(str(filters.amount_min)))
    if filters.amount_max not in (None, ""):
        clauses.append(f"{prefix}amount_cent <= ?")
        params.append(yuan_to_cents(str(filters.amount_max)))
    if filters.keyword.strip():
        needle = f"%{filters.keyword.strip().lower()}%"
        clauses.append(
            f"(lower({prefix}merchant) LIKE ? OR lower({prefix}title) LIKE ? "
            f"OR lower({prefix}note) LIKE ?)"
        )
        params.extend([needle, needle, needle])
    if filters.merged_only:
        # 「已合并标记」由组状态 + 成员关系得出，不回写交易行（主理人裁决）
        clauses.append(
            "EXISTS (SELECT 1 FROM duplicate_group_members fm "
            "JOIN duplicate_groups fg ON fg.id = fm.group_id "
            f"WHERE fm.txn_id = {prefix}id AND fg.status = 'merged')"
        )
    return (f"WHERE {' AND '.join(clauses)}" if clauses else ""), tuple(params)


# 「已合并标记」：LEFT JOIN 成员关系 + 组状态（主理人裁决，不回写交易行）。
# 一条交易可属于多个组，故按 txn_id 聚合取 MIN(group_id)；idx_dgm_txn 保证命中索引。
MERGED_GROUP_JOIN: str = (
    "LEFT JOIN ("
    "  SELECT m.txn_id, MIN(g.id) AS merged_group_id "
    "  FROM duplicate_group_members m "
    "  JOIN duplicate_groups g ON g.id = m.group_id AND g.status = 'merged' "
    "  GROUP BY m.txn_id"
    ") mg ON mg.txn_id = v.id"
)


@dataclass(frozen=True)
class ImportContext:
    """一次导入批次的上下文。"""

    channel: str = ImportChannel.FILE.value
    source_hint: str = ""
    triggered_by: str = "manual"
    zip_password: str = ""
    pdf_password: str = ""


class Normalizer:
    """把解析器产出的 :class:`RawRow` 归一化为数据库行。

    分类优先级：手工覆盖 > 关键词规则 > 解析器兜底分类；
    退款固定 ``income/退款``，neutral 不参与统计口径（由视图负责）。
    """

    def __init__(self, category_resolver: Callable[[str, str, str], str | None] | None = None) -> None:
        self.category_resolver: Callable[[str, str, str], str | None] | None = category_resolver

    def normalize(self, row: RawRow, source: str) -> dict[str, Any]:
        """返回 ``transactions`` 表可插入的列字典（不含 id / raw_id / import_id）。"""
        direction = row.direction if row.direction in DIRECTION_VALUES else Direction.EXPENSE.value
        category = row.category if row.category in CATEGORY_VALUES else DEFAULT_CATEGORY
        resolved_source = source if source in SOURCE_VALUES else "manual"

        is_refund = bool(row.raw_payload.get("is_refund")) or category == Category.REFUND.value
        if is_refund:
            direction = Direction.INCOME.value
            category = Category.REFUND.value
        elif self.category_resolver is not None and direction == Direction.EXPENSE.value:
            suggestion = self.category_resolver(row.merchant, row.title, row.note)
            if suggestion in CATEGORY_VALUES:
                category = suggestion

        amount_cent = max(0, int(row.amount_cent))
        return {
            "occurred_at": str(row.occurred_at),
            "occurred_ts": int(row.occurred_ts),
            "occurred_date": str(row.occurred_date),
            "amount_cent": amount_cent,
            "direction": direction,
            "merchant": str(row.merchant or ""),
            "title": str(row.title or ""),
            "source": resolved_source,
            "payment_method": str(row.payment_method or ""),
            "raw_serial_no": (str(row.raw_serial_no).strip() or None) if row.raw_serial_no else None,
            "category": category,
            "category_manual": 0,
            "note": str(row.note or ""),
            "duplicate_group_id": None,
            "is_deleted": 0,
            "is_revoked": 0,
        }

    @staticmethod
    def raw_columns(row: RawRow, import_id: int, file_hash: str, attempt: int = 0) -> dict[str, Any]:
        """返回 ``raw_transactions`` 表可插入的列字典（原始行保真）。

        ``attempt`` 区分同一批次行的重试写入，避免回滚后重传时
        ``(import_id, attempt, source_row_no)`` 唯一索引冲突，同时保证历史原始行永不删除。
        """
        return {
            "import_id": int(import_id),
            "attempt": int(attempt),
            "source": str(row.source),
            "source_row_no": int(row.source_row_no),
            "file_hash": str(file_hash),
            "raw_serial_no": row.raw_serial_no,
            "occurred_at_raw": str(row.occurred_at_raw),
            "original_amount_signed": str(row.original_amount_signed),
            "original_direction": str(row.original_direction),
            "raw_payload": row_to_payload_json(row),
            "parse_warning": "",
            "created_at": config.now_iso(),
            "is_revoked": 0,
        }


class IdempotencyGuard:
    """导入幂等校验：文件 SHA-256 + ``(source, raw_serial_no)`` 部分唯一。"""

    def __init__(self, repo: Repository) -> None:
        self.repo: Repository = repo

    def check_file(self, connection: sqlite3.Connection, file_hash: str) -> dict[str, Any] | None:
        """返回同哈希的既有导入批次；不存在返回 None。"""
        row = connection.execute(
            "SELECT id, status, file_name FROM imports WHERE file_hash = ? ORDER BY id DESC LIMIT 1",
            (file_hash,),
        ).fetchone()
        return dict(row) if row is not None else None

    def check_serial(
        self, connection: sqlite3.Connection, source: str, serial: str
    ) -> int | None:
        """返回已占用该流水号的有效交易 id；无冲突返回 None。"""
        if not serial:
            return None
        row = connection.execute(
            "SELECT id FROM transactions "
            "WHERE source = ? AND raw_serial_no = ? AND is_deleted = 0 AND is_revoked = 0 LIMIT 1",
            (source, serial),
        ).fetchone()
        return int(row[0]) if row is not None else None


class CategoryRuleService:
    """关键词 -> 分类规则管理（命中优先级：priority 升序、id 升序）。"""

    def __init__(self, repo: Repository) -> None:
        self.repo: Repository = repo

    def list_rules(self) -> list[CategoryRuleOut]:
        """列出全部规则。"""
        rows = self.repo.query(
            "SELECT * FROM category_rules ORDER BY priority ASC, id ASC"
        )
        return [self._to_out(row) for row in rows]

    @staticmethod
    def _to_out(row: dict[str, Any]) -> CategoryRuleOut:
        """数据库行 -> 输出模型。"""
        return CategoryRuleOut(
            id=int(row["id"]),
            keyword=str(row["keyword"]),
            category=str(row["category"]),
            priority=int(row["priority"]),
            enabled=bool(row["enabled"]),
            source=str(row["source"]),
            hit_count=int(row["hit_count"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def resolve(self, merchant: str, title: str, note: str = "") -> str | None:
        """按优先级返回首个命中规则的分类。"""
        blob = f"{merchant} {title} {note}".lower()
        rows = self.repo.query(
            "SELECT keyword, category FROM category_rules "
            "WHERE enabled = 1 ORDER BY priority ASC, id ASC"
        )
        for row in rows:
            keyword = str(row["keyword"]).strip().lower()
            if keyword and keyword in blob:
                return str(row["category"])
        return None

    def create(self, payload: CategoryRuleIn) -> CategoryRuleOut:
        """新增规则。"""
        self._validate_category(payload.category)
        stamp = config.now_iso()
        with self.repo.transaction() as connection:
            cursor = connection.execute(
                "INSERT INTO category_rules (keyword, category, priority, enabled, source, hit_count, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'user', 0, ?, ?)",
                (payload.keyword.strip(), payload.category, int(payload.priority),
                 1 if payload.enabled else 0, stamp, stamp),
            )
            rule_id = int(cursor.lastrowid)
        row = self.repo.query_one("SELECT * FROM category_rules WHERE id = ?", (rule_id,))
        assert row is not None
        return self._to_out(row)

    def update(self, rule_id: int, payload: CategoryRuleIn) -> CategoryRuleOut:
        """更新规则；不存在抛 3001。"""
        self._validate_category(payload.category)
        existing = self.repo.query_one("SELECT id FROM category_rules WHERE id = ?", (rule_id,))
        if existing is None:
            raise BizError.not_found(f"分类规则 {rule_id} 不存在")
        with self.repo.transaction() as connection:
            connection.execute(
                "UPDATE category_rules SET keyword = ?, category = ?, priority = ?, enabled = ?, updated_at = ? WHERE id = ?",
                (payload.keyword.strip(), payload.category, int(payload.priority),
                 1 if payload.enabled else 0, config.now_iso(), rule_id),
            )
        row = self.repo.query_one("SELECT * FROM category_rules WHERE id = ?", (rule_id,))
        assert row is not None
        return self._to_out(row)

    def delete(self, rule_id: int) -> int:
        """删除规则，返回受影响行数。"""
        with self.repo.transaction() as connection:
            cursor = connection.execute("DELETE FROM category_rules WHERE id = ?", (rule_id,))
            return int(cursor.rowcount)

    def preview(self, keyword: str, category: str, limit: int = 5) -> CategoryRulePreview:
        """预览规则命中条数与样本（只看有效交易视图）。"""
        self._validate_category(category)
        needle = f"%{keyword.strip().lower()}%"
        total = int(self.repo.scalar(
            "SELECT COUNT(*) FROM v_effective_transactions "
            "WHERE lower(merchant) LIKE ? OR lower(title) LIKE ? OR lower(note) LIKE ?",
            (needle, needle, needle),
        ))
        rows = self.repo.query(
            "SELECT id, merchant, title, category, amount_cent FROM v_effective_transactions "
            "WHERE lower(merchant) LIKE ? OR lower(title) LIKE ? OR lower(note) LIKE ? "
            "ORDER BY occurred_ts DESC LIMIT ?",
            (needle, needle, needle, int(limit)),
        )
        samples = [
            {
                "id": int(row["id"]),
                "merchant": str(row["merchant"]),
                "title": str(row["title"]),
                "category": str(row["category"]),
                "amount": cents_to_yuan(int(row["amount_cent"])),
            }
            for row in rows
        ]
        return CategoryRulePreview(
            keyword=keyword.strip(), category=category,
            matched_count=total, samples=samples,
        )

    def apply_all(self) -> int:
        """按「规则表 > 关键词兜底」重算未手工覆盖的交易分类，返回更新行数。

        只对支出行走关键词兜底：收入 / 退款 / 中性的分类由方向直接决定（收入、退款），
        规则表里也不会给出更准的答案。兜底返回"其他"时不覆盖已有分类——
        识别不出来就保持原样，避免把原本归对的类别打回"其他"。
        """
        rules = self.repo.query(
            "SELECT keyword, category FROM category_rules WHERE enabled = 1 ORDER BY priority ASC, id ASC"
        )
        rows = self.repo.query(
            "SELECT id, merchant, title, note, category, direction FROM transactions "
            "WHERE category_manual = 0 AND is_deleted = 0 AND is_revoked = 0"
        )
        updated = 0
        with self.repo.transaction() as connection:
            for row in rows:
                direction = str(row["direction"])
                current = str(row["category"])
                target = ""
                if direction == Direction.EXPENSE.value:
                    blob = f"{row['merchant']} {row['title']} {row['note']}".lower()
                    for rule in rules:
                        keyword = str(rule["keyword"]).strip().lower()
                        if keyword and keyword in blob:
                            target = str(rule["category"])
                            connection.execute(
                                "UPDATE category_rules SET hit_count = hit_count + 1 WHERE keyword = ? AND category = ?",
                                (str(rule["keyword"]), str(rule["category"])),
                            )
                            break
                    if not target:
                        guessed = guess_category(str(row["merchant"]), str(row["title"]))
                        # "其他"说明没认出来，保持原分类，别把归对的打回笼统
                        if guessed != Category.OTHER.value:
                            target = guessed
                elif direction == Direction.INCOME.value and current not in (
                    Category.INCOME.value,
                    Category.REFUND.value,
                ):
                    # 早期规则会把收入行也改掉（如"示例餐饮"20 元退款被算成餐饮），这里纠正回来
                    target = Category.INCOME.value
                if not target or target not in CATEGORY_VALUES:
                    continue
                if str(row["category"]) == target:
                    continue
                connection.execute(
                    "UPDATE transactions SET category = ?, updated_at = ? WHERE id = ?",
                    (target, config.now_iso(), int(row["id"])),
                )
                updated += 1
        return updated

    @staticmethod
    def _validate_category(category: str) -> None:
        """校验分类合法性。"""
        if category not in CATEGORY_VALUES:
            raise BizError.invalid_param(f"非法分类：{category}")


class SettingsService:
    """系统设置读写（环境变量 > settings 表 > 默认）。"""

    def __init__(self, repo: Repository) -> None:
        self.repo: Repository = repo

    def get(self) -> SettingsOut:
        """返回合并后的设置。"""
        return SettingsOut.from_mapping(config.get_settings())

    def stat_caliber_text(self) -> str:
        """返回界面常驻的统计口径文案。"""
        return str(config.get_settings().get("stat_caliber_text", config.STAT_CALIBER_TEXT))

    def update(self, payload: SettingsIn) -> SettingsOut:
        """写入 settings 表（仅提交非 None 字段）。"""
        values: dict[str, Any] = {
            key: value for key, value in payload.model_dump().items() if value is not None
        }
        if "weights" in values:
            weights = values["weights"]
            if not isinstance(weights, dict) or not weights:
                raise BizError.invalid_param("weights 必须是非空对象")
            values["weights"] = {str(k): float(v) for k, v in weights.items()}
        if values:
            with self.repo.transaction() as connection:
                config.save_settings(values, connection)
                interval = values.get("mail_pull_interval_minutes")
                if interval is not None:
                    # 通用设置和邮箱配置页展示的是同一个周期，两处都写，
                    # 否则「这边改 2 天、那边还显示 1 天」。
                    connection.execute(
                        "UPDATE mail_config SET interval_minutes = ?, updated_at = ? WHERE id = 1",
                        (int(interval), config.now_iso()),
                    )
        if "mail_pull_interval_minutes" in values:
            # 周期变了要立刻重排定时作业，不然要等下次重启才生效。
            try:
                from app import channels

                channels.reload_scheduler()
            except Exception as exc:
                LOGGER.warning("周期变更后重载调度失败（沿用旧周期）：%s", exc)
        return self.get()


class ImportService:
    """导入管线：解析 -> 归一化 -> 幂等校验 -> 单事务写三张表。

    逐文件失败不中断批次；成功后调用重复检测扫描钩子（T03 接入前安全跳过）。
    """

    def __init__(self, repo: Repository | None = None) -> None:
        self.repo: Repository = repo or Repository()
        self.idempotency: IdempotencyGuard = IdempotencyGuard(self.repo)
        self.category_rules: CategoryRuleService = CategoryRuleService(self.repo)
        self.normalizer: Normalizer = Normalizer(self.category_rules.resolve)

    def run(
        self, paths: Sequence[Path | str], ctx: ImportContext | None = None
    ) -> ImportBatchResult:
        """执行一批文件导入，返回逐文件与汇总结果。"""
        context = ctx or ImportContext()
        results: list[ImportFileResult] = []
        for raw_path in paths:
            try:
                results.append(self._import_one(Path(raw_path), context))
            except Exception as exc:  # 单文件兜底，绝不中断批次
                LOGGER.exception("文件 %s 导入出现未预期异常", raw_path)
                results.append(ImportFileResult(
                    file_name=Path(raw_path).name,
                    status="failed",
                    code=int(ErrorCode.PARSE_FAILED),
                    message=f"未预期异常：{exc}",
                ))
        batch = ImportBatchResult(
            files=results,
            total_files=len(results),
            success_files=sum(1 for r in results if r.status == "success"),
            skipped_files=sum(1 for r in results if r.status == "skipped"),
            failed_files=sum(1 for r in results if r.status == "failed"),
            inserted_rows=sum(r.inserted_rows for r in results),
            skipped_rows=sum(r.skipped_rows for r in results),
            failed_rows=sum(r.failed_rows for r in results),
            duplicate_groups_created=sum(r.duplicate_groups_created for r in results),
        )
        return batch

    def _import_one(self, path: Path, ctx: ImportContext) -> ImportFileResult:
        """单文件导入主流程。"""
        file_name = path.name
        try:
            raw_bytes = path.read_bytes()
        except OSError as exc:
            return ImportFileResult(
                file_name=file_name, status="failed",
                code=int(ErrorCode.PARSE_FAILED), message=f"读取文件失败：{exc}",
            )
        file_hash = sha256_bytes(raw_bytes)

        existing = self.idempotency.check_file(self.repo.conn, file_hash)
        if existing and str(existing["status"]) not in (
            ImportStatus.FAILED.value, ImportStatus.REVOKED.value,
        ):
            return ImportFileResult(
                file_name=file_name, status="skipped",
                code=int(ErrorCode.IMPORT_CONFLICT),
                message="文件 SHA-256 已存在（幂等跳过），未新增任何记录",
                import_id=int(existing["id"]),
                skipped_rows=0,
            )
        reuse_id: int | None = int(existing["id"]) if existing else None

        try:
            check_extension(file_name)
            if file_name.lower().endswith(".zip"):
                # ZIP 必须在管线外解密解压（上传端点 / 邮箱附件）；若仍走到这里，
                # 说明密码缺失或错误，统一按 §3.8 的 2004 反馈，避免误报 2002。
                raise ParseError(
                    int(ErrorCode.ENCRYPTED_PASSWORD_REQUIRED),
                    "加密 ZIP 未解密：密码错误、缺少密码或压缩包格式不受支持",
                )
            # 来源识别 + 解析统一走 parsers.parse_file：这里曾内联复刻过一遍
            # detect_source/get_parser，导致「加密 PDF 报 2004」的修正只对直接调用
            # parse_file 的场景生效，而真实的邮箱拉取 / 上传都走本方法，拿到的是
            # 2002「无法识别来源」——既不换下一条 pdf:* 候选，也不会自动重试。
            parsed = parse_file(
                path,
                ParseContext(
                    source_hint=ctx.source_hint,
                    zip_password=ctx.zip_password,
                    pdf_password=ctx.pdf_password,
                ),
            )
            source = parsed.source
        except ParseError as exc:
            return self._record_failure(
                file_name, file_hash, len(raw_bytes), ctx, reuse_id,
                exc.code, exc.reason,
            )
        except Exception as exc:
            LOGGER.exception("解析文件 %s 失败", file_name)
            return self._record_failure(
                file_name, file_hash, len(raw_bytes), ctx, reuse_id,
                int(ErrorCode.PARSE_FAILED), f"解析器异常：{exc}",
            )

        row_failures: list[dict[str, Any]] = [
            {"row_no": w.row_no, "code": w.code, "message": w.message, "file_name": file_name}
            for w in parsed.warnings if w.code == "ROW_SKIPPED"
        ]
        total_rows = len(parsed.rows) + len(row_failures)

        try:
            import_id, inserted, skipped, skipped_detail, txn_ids, status = self._write_batch(
                path, ctx, file_name, file_hash, len(raw_bytes),
                source, parsed.rows, reuse_id, row_failures,
            )
        except (sqlite3.Error, ValueError, BizError) as exc:
            LOGGER.exception("写入文件 %s 失败", file_name)
            return self._record_failure(
                file_name, file_hash, len(raw_bytes), ctx, reuse_id,
                int(ErrorCode.PARSE_FAILED), f"入库失败：{exc}",
            )

        all_detail = row_failures + skipped_detail
        groups_created = self._trigger_duplicate_scan(import_id, txn_ids)
        return self._success_result(
            file_name, import_id, total_rows, inserted, skipped,
            len(row_failures), all_detail, status, groups_created,
        )

    @staticmethod
    def _success_result(
        file_name: str,
        import_id: int,
        total_rows: int,
        inserted: int,
        skipped: int,
        failed: int,
        detail: list[dict[str, Any]],
        status: str,
        duplicate_groups_created: int = 0,
    ) -> ImportFileResult:
        """构造成功 / 部分成功结果。"""
        is_success = status in (ImportStatus.SUCCESS.value, ImportStatus.PARTIAL.value)
        return ImportFileResult(
            file_name=file_name,
            status="success" if is_success else "failed",
            code=0 if is_success else int(ErrorCode.PARSE_FAILED),
            message=(
                f"成功入库 {inserted} 条，跳过 {skipped} 条，行级失败 {failed} 条"
                if is_success else "入库事务失败"
            ),
            import_id=import_id,
            total_rows=total_rows,
            inserted_rows=inserted,
            skipped_rows=skipped,
            failed_rows=failed,
            failures=detail,
            duplicate_groups_created=duplicate_groups_created,
        )

    def _write_batch(
        self,
        path: Path,
        ctx: ImportContext,
        file_name: str,
        file_hash: str,
        file_size: int,
        source: str,
        rows: list[RawRow],
        reuse_id: int | None,
        row_failures: list[dict[str, Any]],
    ) -> tuple[int, int, int, list[dict[str, Any]], list[int], str]:
        """单事务写入 imports / raw_transactions / transactions。"""
        stamp = config.now_iso()
        inserted = 0
        skipped = 0
        skipped_detail: list[dict[str, Any]] = []
        txn_ids: list[int] = []
        seen_serials: set[str] = set()

        with self.repo.transaction() as connection:
            if reuse_id is not None:
                previous_attempt = int(connection.execute(
                    "SELECT attempt FROM imports WHERE id = ?", (reuse_id,)
                ).fetchone()[0])
                attempt = previous_attempt + 1
                connection.execute(
                    "UPDATE imports SET status = 'parsing', channel = ?, source_hint = ?, file_name = ?, "
                    "file_size = ?, total_rows = 0, inserted_rows = 0, skipped_rows = 0, failed_rows = 0, "
                    "error_detail = '[]', started_at = ?, finished_at = NULL, is_revoked = 0, "
                    "attempt = ? WHERE id = ?",
                    (ctx.channel, ctx.source_hint or None, file_name, file_size, stamp, attempt, reuse_id),
                )
                import_id = reuse_id
            else:
                attempt = 0
                cursor = connection.execute(
                    "INSERT INTO imports (channel, source_hint, file_name, file_hash, file_size, status, "
                    "total_rows, inserted_rows, skipped_rows, failed_rows, error_detail, triggered_by, "
                    "started_at, finished_at, created_at, is_revoked) "
                    "VALUES (?, ?, ?, ?, ?, 'parsing', 0, 0, 0, 0, '[]', ?, ?, NULL, ?, 0)",
                    (ctx.channel, ctx.source_hint or None, file_name, file_hash, file_size,
                     ctx.triggered_by, stamp, stamp),
                )
                import_id = int(cursor.lastrowid)

            for row in rows:
                serial = (str(row.raw_serial_no).strip() if row.raw_serial_no else "")
                if serial:
                    key = f"{source}:{serial}"
                    conflict = self.idempotency.check_serial(connection, source, serial)
                    if key in seen_serials or conflict is not None:
                        skipped += 1
                        skipped_detail.append({
                            "row_no": row.source_row_no,
                            "code": "SERIAL_DUPLICATE",
                            "message": f"原始流水号 {serial} 已存在，幂等跳过",
                            "file_name": file_name,
                        })
                        continue
                    seen_serials.add(key)

                raw_columns = Normalizer.raw_columns(row, import_id, file_hash, attempt)
                raw_cursor = connection.execute(
                    "INSERT INTO raw_transactions (import_id, attempt, source, source_row_no, file_hash, "
                    "raw_serial_no, occurred_at_raw, original_amount_signed, original_direction, raw_payload, "
                    "parse_warning, created_at, is_revoked) "
                    "VALUES (:import_id, :attempt, :source, :source_row_no, :file_hash, "
                    ":raw_serial_no, :occurred_at_raw, :original_amount_signed, :original_direction, "
                    ":raw_payload, :parse_warning, :created_at, :is_revoked)",
                    raw_columns,
                )
                raw_id = int(raw_cursor.lastrowid)

                txn_columns = self.normalizer.normalize(row, source)
                txn_cursor = connection.execute(
                    "INSERT INTO transactions (raw_id, import_id, occurred_at, occurred_ts, occurred_date, "
                    "amount_cent, direction, merchant, title, source, payment_method, raw_serial_no, "
                    "category, category_manual, note, duplicate_group_id, is_deleted, is_revoked, "
                    "created_at, updated_at) "
                    "VALUES (:raw_id, :import_id, :occurred_at, :occurred_ts, :occurred_date, "
                    ":amount_cent, :direction, :merchant, :title, :source, :payment_method, "
                    ":raw_serial_no, :category, :category_manual, :note, :duplicate_group_id, "
                    ":is_deleted, :is_revoked, :created_at, :updated_at)",
                    {**txn_columns, "raw_id": raw_id, "import_id": import_id,
                     "created_at": stamp, "updated_at": stamp},
                )
                txn_ids.append(int(txn_cursor.lastrowid))
                inserted += 1

            status = ImportStatus.SUCCESS.value
            if skipped_detail or row_failures:
                status = ImportStatus.PARTIAL.value
            detail_json = json.dumps(row_failures + skipped_detail, ensure_ascii=False)
            connection.execute(
                "UPDATE imports SET status = ?, total_rows = ?, inserted_rows = ?, skipped_rows = ?, "
                "failed_rows = ?, error_detail = ?, finished_at = ? WHERE id = ?",
                (status, len(rows) + len(row_failures), inserted, skipped,
                 len(row_failures), detail_json, config.now_iso(), import_id),
            )
        return import_id, inserted, skipped, skipped_detail, txn_ids, status

    def _record_failure(
        self,
        file_name: str,
        file_hash: str,
        file_size: int,
        ctx: ImportContext,
        reuse_id: int | None,
        code: int,
        reason: str,
    ) -> ImportFileResult:
        """记录失败批次（失败文件可原样重传：复用同一哈希行）。"""
        stamp = config.now_iso()
        detail = json.dumps([{"file_name": file_name, "code": str(code), "message": reason}],
                            ensure_ascii=False)
        import_id = reuse_id
        try:
            with self.repo.transaction() as connection:
                if import_id is None:
                    cursor = connection.execute(
                        "INSERT INTO imports (channel, source_hint, file_name, file_hash, file_size, status, "
                        "total_rows, inserted_rows, skipped_rows, failed_rows, error_detail, triggered_by, "
                        "started_at, finished_at, created_at, is_revoked) "
                        "VALUES (?, ?, ?, ?, ?, 'failed', 0, 0, 0, 0, ?, ?, ?, ?, ?, 0)",
                        (ctx.channel, ctx.source_hint or None, file_name, file_hash, file_size,
                         detail, ctx.triggered_by, stamp, stamp, stamp),
                    )
                    import_id = int(cursor.lastrowid)
                else:
                    connection.execute(
                        "UPDATE imports SET status = 'failed', file_name = ?, file_size = ?, "
                        "error_detail = ?, started_at = ?, finished_at = ?, is_revoked = 0 WHERE id = ?",
                        (file_name, file_size, detail, stamp, stamp, import_id),
                    )
        except sqlite3.Error as exc:  # 历史记录写入失败不影响本次结果反馈
            LOGGER.warning("记录失败导入历史时出错：%s", exc)
        return ImportFileResult(
            file_name=file_name, status="failed", code=int(code), message=reason,
            import_id=import_id, total_rows=0, failed_rows=0,
            failures=[{"file_name": file_name, "code": str(code), "message": reason}],
        )

    def _trigger_duplicate_scan(self, import_id: int, txn_ids: list[int]) -> int:
        """成功后触发重复检测扫描；T03 模块尚未接入时安全跳过（不产生任何数据变更）。"""
        if not txn_ids:
            return 0
        for module_name in ("app.duplicate", "app.detector"):
            if importlib.util.find_spec(module_name) is None:
                continue
            module = importlib.import_module(module_name)
            detector_cls = getattr(module, "DuplicateDetector", None)
            if detector_cls is None:
                continue
            detector = detector_cls(self.repo)
            scan_result = detector.scan(ScanRequest(scope="incremental", txn_ids=txn_ids))
            return int(getattr(scan_result, "new_groups", 0) or 0)
        LOGGER.debug("重复检测模块未接入（T03），导入批次 %s 跳过扫描", import_id)
        return 0

    def list_imports(
        self, page: int = 1, size: int = 50, status: str | None = None,
        channel: str | None = None,
    ) -> tuple[list[ImportOut], int]:
        """分页查询导入历史。"""
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if channel:
            clauses.append("channel = ?")
            params.append(channel)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        total = int(self.repo.scalar(f"SELECT COUNT(*) FROM imports {where}", tuple(params)))
        rows = self.repo.query(
            f"SELECT * FROM imports {where} ORDER BY id DESC LIMIT ? OFFSET ?",
            (*params, int(size), (int(page) - 1) * int(size)),
        )
        return [ImportOut.from_row(row) for row in rows], total

    def get_import(self, import_id: int) -> ImportOut:
        """查询单个导入批次。"""
        row = self.repo.query_one("SELECT * FROM imports WHERE id = ?", (import_id,))
        if row is None:
            raise BizError.not_found(f"导入批次 {import_id} 不存在")
        return ImportOut.from_row(row)

    def failures_csv(self, import_id: int) -> bytes:
        """导出该批次的失败 / 跳过明细（UTF-8 BOM）。"""
        item = self.get_import(import_id)
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["文件名", "行号", "代码", "原因"])
        for entry in item.error_detail:
            writer.writerow([
                entry.get("file_name", ""), entry.get("row_no", ""),
                entry.get("code", ""), entry.get("message", ""),
            ])
        return b"\xef\xbb\xbf" + buffer.getvalue().encode("utf-8")

    def revoke(self, import_id: int) -> RevokeResult:
        """回滚本次导入（软标记，绝不物理删除原始行）。

        若批次内存在已合并组的成员，拒绝回滚（需先撤销合并），抛 3001。
        """
        row = self.repo.query_one("SELECT id, status, is_revoked FROM imports WHERE id = ?", (import_id,))
        if row is None:
            raise BizError.not_found(f"导入批次 {import_id} 不存在")
        if int(row["is_revoked"]) == 1:
            return RevokeResult(import_id=import_id, affected_rows=0, message="该批次已回滚，无需重复操作")

        # 组状态 + 成员关系判定（transactions.duplicate_group_id 恒为 NULL，不可用）
        merged = int(self.repo.scalar(
            "SELECT COUNT(*) FROM transactions t "
            "JOIN duplicate_group_members m ON m.txn_id = t.id "
            "JOIN duplicate_groups g ON g.id = m.group_id "
            "WHERE t.import_id = ? AND t.is_revoked = 0 AND g.status = 'merged'",
            (import_id,),
        ))
        if merged > 0:
            raise BizError(
                int(ErrorCode.UNDO_FAILED),
                f"该批次有 {merged} 条记录属于已合并组，请先撤销合并后再回滚导入",
                409,
            )

        stamp = config.now_iso()
        before = json.dumps(dict(row), ensure_ascii=False, default=str)
        with self.repo.transaction() as connection:
            cursor = connection.execute(
                "UPDATE transactions SET is_revoked = 1, updated_at = ? "
                "WHERE import_id = ? AND is_revoked = 0",
                (stamp, import_id),
            )
            affected = int(cursor.rowcount)
            connection.execute(
                "UPDATE raw_transactions SET is_revoked = 1 WHERE import_id = ? AND is_revoked = 0",
                (import_id,),
            )
            connection.execute(
                "UPDATE imports SET is_revoked = 1, status = 'revoked', finished_at = ? WHERE id = ?",
                (stamp, import_id),
            )
            connection.execute(
                "INSERT INTO merge_audits (group_id, import_id, action, actor, member_ids, score, "
                "before_snapshot, after_snapshot, detail, created_at) "
                "VALUES (0, ?, 'revoke_import', 'user', '[]', 0, ?, ?, ?, ?)",
                (import_id, before, json.dumps({"is_revoked": 1, "affected_rows": affected}),
                 f"回滚导入 {import_id}，影响 {affected} 条交易", stamp),
            )
        return RevokeResult(
            import_id=import_id, affected_rows=affected,
            message=f"已回滚 {affected} 条交易；原始行全部保留",
        )


class TransactionService:
    """交易明细（T04）：列表 / 行内编辑 / 软删除 / 原始行证据链。

    列表与计数**唯一查询** ``v_effective_transactions``；「已合并标记」由
    ``duplicate_group_members JOIN duplicate_groups`` 的标量子查询计算，
    不回写 ``transactions.duplicate_group_id``（该列全程恒为 NULL）。
    """

    SORT_MAP: dict[str, str] = {
        "": "v.occurred_ts DESC, v.id DESC",
        "-occurred_ts": "v.occurred_ts DESC, v.id DESC",
        "occurred_ts": "v.occurred_ts ASC, v.id ASC",
        "-amount": "v.amount_cent DESC, v.id DESC",
        "amount": "v.amount_cent ASC, v.id ASC",
    }

    def __init__(self, repo: Repository | None = None) -> None:
        self.repo: Repository = repo or Repository()

    @staticmethod
    def _to_out(row: dict[str, Any]) -> TransactionOut:
        """把带 ``merged_group_id`` 的视图行转换为统一账单模型。"""
        payload = dict(row)
        payload["duplicate_group_id"] = payload.pop("merged_group_id", None)
        return TransactionOut.from_row(payload)

    def list(self, query: TransactionQuery | None = None, sort: str = "") -> dict[str, Any]:
        """明细分页：统一筛选 + 排序 + ``page/size/total``。"""
        filters = query or TransactionQuery()
        if sort not in self.SORT_MAP:
            raise BizError.invalid_param(f"非法排序字段：{sort}")
        where, params = _filter_clause(filters)
        total = int(self.repo.scalar(
            f"SELECT COUNT(*) FROM v_effective_transactions v {where}", params
        ))
        rows = self.repo.query(
            f"SELECT v.*, mg.merged_group_id, {source_display_expr()} AS source_display "
            f"FROM v_effective_transactions v {MERGED_GROUP_JOIN} {where} "
            f"ORDER BY {self.SORT_MAP[sort]} LIMIT ? OFFSET ?",
            (*params, int(filters.size), (int(filters.page) - 1) * int(filters.size)),
        )
        return {
            "items": [self._to_out(row) for row in rows],
            "total": total,
            "page": int(filters.page),
            "size": int(filters.size),
        }

    def get(self, txn_id: int) -> TransactionOut:
        """查询单条明细；视图未命中时回退交易表（如 neutral / 已软删除行）。"""
        row = self.repo.query_one(
            f"SELECT v.*, {source_display_expr()} AS source_display "
            "FROM v_effective_transactions v WHERE v.id = ?", (int(txn_id),)
        )
        if row is None:
            row = self.repo.query_one(
                f"SELECT t.*, {source_display_expr('t')} AS source_display "
                "FROM transactions t WHERE t.id = ?", (int(txn_id),)
            )
        if row is None:
            raise BizError.not_found(f"交易 {txn_id} 不存在")
        return TransactionOut.from_row(row)

    def raw(self, txn_id: int) -> RawTransactionOut:
        """返回该交易对应的原始保真行（全字段 + raw_payload）。"""
        txn = self.repo.query_one(
            "SELECT raw_id FROM transactions WHERE id = ?", (int(txn_id),)
        )
        if txn is None:
            raise BizError.not_found(f"交易 {txn_id} 不存在")
        row = self.repo.query_one(
            "SELECT * FROM raw_transactions WHERE id = ?", (int(txn["raw_id"]),)
        )
        if row is None:
            raise BizError.not_found(f"交易 {txn_id} 的原始行不存在")
        try:
            payload = json.loads(str(row["raw_payload"] or "{}"))
        except (json.JSONDecodeError, TypeError, ValueError):
            payload = {}
        return RawTransactionOut(
            id=int(row["id"]),
            import_id=int(row["import_id"]),
            source=str(row["source"]),
            source_row_no=int(row["source_row_no"]),
            raw_serial_no=row["raw_serial_no"],
            occurred_at_raw=str(row["occurred_at_raw"]),
            original_amount_signed=str(row["original_amount_signed"]),
            original_direction=str(row["original_direction"]),
            raw_payload=payload if isinstance(payload, dict) else {},
            parse_warning=str(row["parse_warning"]),
            is_revoked=int(row["is_revoked"]),
        )

    def _append_audit(
        self, connection: Any, txn_id: int, action: str,
        before: dict[str, Any], after: dict[str, Any], detail: str,
    ) -> None:
        """审计 append-only：编辑 / 软删除也留证据链。"""
        connection.execute(
            "INSERT INTO merge_audits (group_id, import_id, action, actor, member_ids, score, "
            "before_snapshot, after_snapshot, detail, created_at) "
            "VALUES (0, NULL, ?, 'user', ?, 0, ?, ?, ?, ?)",
            (action, json.dumps([int(txn_id)], ensure_ascii=False),
             json.dumps(before, ensure_ascii=False, default=str),
             json.dumps(after, ensure_ascii=False, default=str),
             detail, config.now_iso()),
        )

    def patch(self, txn_id: int, payload: TransactionPatch) -> TransactionOut:
        """行内编辑分类 / 备注；改分类时置 ``category_manual=1``。"""
        if payload.category is not None and payload.category not in CATEGORY_VALUES:
            raise BizError.invalid_param(f"非法分类：{payload.category}")
        before_row = self.repo.query_one(
            "SELECT * FROM transactions WHERE id = ?", (int(txn_id),)
        )
        if before_row is None:
            raise BizError.not_found(f"交易 {txn_id} 不存在")
        before = dict(before_row)
        category = str(before["category"])
        category_manual = int(before["category_manual"])
        if payload.category is not None:
            category = payload.category
            category_manual = 1
        note = str(before["note"]) if payload.note is None else payload.note
        stamp = config.now_iso()
        with self.repo.transaction() as connection:
            connection.execute(
                "UPDATE transactions SET category = ?, category_manual = ?, note = ?, "
                "updated_at = ? WHERE id = ?",
                (category, category_manual, note, stamp, int(txn_id)),
            )
            self._append_audit(
                connection, txn_id, "edit", before,
                {"category": category, "category_manual": category_manual, "note": note},
                f"行内编辑交易 {txn_id}",
            )
        return self.get(txn_id)

    def delete(self, txn_id: int) -> dict[str, int]:
        """软删除（``is_deleted=1``），原始行全部保留。"""
        before_row = self.repo.query_one(
            "SELECT * FROM transactions WHERE id = ?", (int(txn_id),)
        )
        if before_row is None:
            raise BizError.not_found(f"交易 {txn_id} 不存在")
        stamp = config.now_iso()
        with self.repo.transaction() as connection:
            connection.execute(
                "UPDATE transactions SET is_deleted = 1, updated_at = ? WHERE id = ?",
                (stamp, int(txn_id)),
            )
            self._append_audit(
                connection, txn_id, "delete", dict(before_row),
                {"is_deleted": 1}, f"软删除交易 {txn_id}（原始行保留）",
            )
        return {"id": int(txn_id)}


class StatsService:
    """6 类看板数据（T04）：**只查询** ``v_effective_transactions``。

    求和一律 ``SUM(amount_cent)`` 整数聚合后转 ``Decimal``；``neutral`` 已由
    视图排除，``merged`` 组非代表行已由 NOT EXISTS 排除。
    """

    def __init__(self, repo: Repository | None = None) -> None:
        self.repo: Repository = repo or Repository()
        self.settings: SettingsService = SettingsService(self.repo)

    @staticmethod
    def _range_clause(date_from: str | None, date_to: str | None) -> tuple[str, tuple[Any, ...]]:
        """兼容旧调用：构造时间范围 WHERE 子句。"""
        return _filter_clause(TransactionQuery(date_from=date_from, date_to=date_to))

    def merged_saved_count(self) -> int:
        """「已合并去重 N 笔」：merged 组内非代表行的条数（组状态元数据，非统计求和）。"""
        return int(self.repo.scalar(
            "SELECT COALESCE(SUM(cnt - 1), 0) FROM ("
            "  SELECT g.id, COUNT(m.txn_id) AS cnt FROM duplicate_groups g"
            "  JOIN duplicate_group_members m ON m.group_id = g.id"
            "  WHERE g.status = 'merged' AND g.representative_txn_id IS NOT NULL"
            "  GROUP BY g.id"
            ")"
        ))

    def overview(
        self, date_from: str | None = None, date_to: str | None = None,
        query: TransactionQuery | None = None,
    ) -> StatsOverview:
        """总收入 / 总支出 / 净额 / 笔数 / 已合并去重笔数 + 常驻口径文案。"""
        filters = query or TransactionQuery(date_from=date_from, date_to=date_to)
        where, params = _filter_clause(filters)
        rows = self.repo.query(
            "SELECT v.direction, COALESCE(SUM(v.amount_cent), 0) AS total, COUNT(*) AS cnt "
            f"FROM v_effective_transactions v {where} GROUP BY v.direction",
            params,
        )
        income = sum(int(row["total"]) for row in rows if row["direction"] == Direction.INCOME.value)
        expense = sum(int(row["total"]) for row in rows if row["direction"] == Direction.EXPENSE.value)
        count = sum(int(row["cnt"]) for row in rows)
        return StatsOverview(
            total_income=cents_to_yuan(income),
            total_expense=cents_to_yuan(expense),
            net_amount=cents_to_yuan(income - expense),
            txn_count=count,
            merged_saved_count=self.merged_saved_count(),
            stat_caliber_text=self.settings.stat_caliber_text(),
        )

    def monthly(self, query: TransactionQuery | None = None) -> list[MonthlyPoint]:
        """月度收支趋势（柱线图数据）。"""
        where, params = _filter_clause(query)
        rows = self.repo.query(
            "SELECT substr(v.occurred_date, 1, 7) AS month, "
            "COALESCE(SUM(CASE WHEN v.direction = 'income' THEN v.amount_cent ELSE 0 END), 0) AS income_cent, "
            "COALESCE(SUM(CASE WHEN v.direction = 'expense' THEN v.amount_cent ELSE 0 END), 0) AS expense_cent "
            f"FROM v_effective_transactions v {where} GROUP BY month ORDER BY month ASC",
            params,
        )
        return [
            MonthlyPoint(
                month=str(row["month"]),
                income=cents_to_yuan(int(row["income_cent"])),
                expense=cents_to_yuan(int(row["expense_cent"])),
                net=cents_to_yuan(int(row["income_cent"]) - int(row["expense_cent"])),
            )
            for row in rows
        ]

    def calendar(
        self, month_start: str, month_end: str,
        query: TransactionQuery | None = None,
    ) -> CalendarOut:
        """月历看板：按自然日聚合收支（唯一查询 ``v_effective_transactions``）。

        月份范围与统一筛选的日期区间**求交**：调用方筛的是更窄区间就按窄的走，
        筛的是别的月份则结果自然为空，绝不把月外数据算进当月合计。求和全程
        整数分，转元只发生在最后一步；``neutral`` / merged 非代表行由视图排除。
        """
        filters = query or TransactionQuery()
        begin = max(filters.date_from or month_start, month_start)
        finish = min(filters.date_to or month_end, month_end)
        result = CalendarOut(month=month_start[:7], start_date=month_start, end_date=month_end)
        if begin > finish:
            return result

        scoped = filters.model_copy(update={"date_from": begin, "date_to": finish})
        where, params = _filter_clause(scoped)
        rows = self.repo.query(
            "SELECT v.occurred_date AS day, "
            "COALESCE(SUM(CASE WHEN v.direction = 'income' THEN v.amount_cent ELSE 0 END), 0) AS income_cent, "
            "COALESCE(SUM(CASE WHEN v.direction = 'expense' THEN v.amount_cent ELSE 0 END), 0) AS expense_cent, "
            "COUNT(*) AS cnt, "
            "COALESCE(SUM(CASE WHEN v.direction = 'expense' THEN 1 ELSE 0 END), 0) AS expense_cnt, "
            "COALESCE(SUM(CASE WHEN v.direction = 'income' THEN 1 ELSE 0 END), 0) AS income_cnt "
            f"FROM v_effective_transactions v {where} "
            "GROUP BY v.occurred_date ORDER BY v.occurred_date ASC",
            params,
        )

        income_sum = 0
        expense_sum = 0
        count_sum = 0
        peak_cent = 0
        for row in rows:
            day = str(row["day"])
            income_cent = int(row["income_cent"])
            expense_cent = int(row["expense_cent"])
            result.days.append(CalendarDay(
                date=day,
                income=cents_to_yuan(income_cent),
                expense=cents_to_yuan(expense_cent),
                net=cents_to_yuan(income_cent - expense_cent),
                txn_count=int(row["cnt"]),
                expense_count=int(row["expense_cnt"]),
                income_count=int(row["income_cnt"]),
            ))
            income_sum += income_cent
            expense_sum += expense_cent
            count_sum += int(row["cnt"])
            # 并列时保留日期较早的一天（rows 已按日期升序）
            if expense_cent > peak_cent:
                peak_cent, result.peak_date = expense_cent, day

        result.total_income = cents_to_yuan(income_sum)
        result.total_expense = cents_to_yuan(expense_sum)
        result.txn_count = count_sum
        result.active_days = len(result.days)
        result.peak_expense = cents_to_yuan(peak_cent)
        return result

    def by_category(self, query: TransactionQuery | None = None) -> list[CategorySlice]:
        """分类占比（环形图）：只统计支出，全部切片 ratio 合计 1.0。

        收入 / 退款不参与：它们由方向决定，混进"合计支出"里会让环形图中心
        与顶部"总支出"卡片对不上，也稀释了真实的消费结构。
        """
        where, params = _filter_clause(query)
        clause = f"{where} AND v.direction = 'expense'" if where else "WHERE v.direction = 'expense'"
        rows = self.repo.query(
            "SELECT v.category, MAX(v.direction) AS direction, "
            "COALESCE(SUM(v.amount_cent), 0) AS total, COUNT(*) AS cnt "
            f"FROM v_effective_transactions v {clause} "
            "GROUP BY v.category ORDER BY total DESC",
            params,
        )
        grand_total = sum(int(row["total"]) for row in rows)
        return [
            CategorySlice(
                category=str(row["category"]),
                amount=cents_to_yuan(int(row["total"])),
                count=int(row["cnt"]),
                ratio=round(int(row["total"]) / grand_total, 6) if grand_total else 0.0,
                direction=str(row["direction"]),
            )
            for row in rows
        ]

    def by_source(self, query: TransactionQuery | None = None) -> list[SourceSlice]:
        """来源渠道占比（按「显示来源」聚合，与明细徽标 / 下钻筛选同口径）。"""
        where, params = _filter_clause(query)
        expr = source_display_expr()
        rows = self.repo.query(
            f"SELECT {expr} AS source, COALESCE(SUM(v.amount_cent), 0) AS total, COUNT(*) AS cnt "
            f"FROM v_effective_transactions v {where} "
            f"GROUP BY {expr} ORDER BY total DESC",
            params,
        )
        grand_total = sum(int(row["total"]) for row in rows)
        return [
            SourceSlice(
                source=str(row["source"]),
                amount=cents_to_yuan(int(row["total"])),
                count=int(row["cnt"]),
                ratio=round(int(row["total"]) / grand_total, 6) if grand_total else 0.0,
            )
            for row in rows
        ]

    def top_merchants(
        self, query: TransactionQuery | None = None, limit: int = 10
    ) -> list[MerchantTop]:
        """Top 商户（金额为整数分聚合后降序）。"""
        where, params = _filter_clause(query)
        rows = self.repo.query(
            "SELECT CASE WHEN TRIM(v.merchant) IN ('', '/') THEN NULLIF(TRIM(v.title), '/') "
            "ELSE v.merchant END AS merchant, "
            "COALESCE(SUM(v.amount_cent), 0) AS total, COUNT(*) AS cnt "
            f"FROM v_effective_transactions v {where} "
            "GROUP BY COALESCE(merchant, '（未标注商户）') "
            "ORDER BY total DESC, merchant ASC LIMIT ?",
            (*params, max(1, min(50, int(limit)))),
        )
        return [
            MerchantTop(
                merchant=str(row["merchant"] or "（未标注商户）"),
                amount=cents_to_yuan(int(row["total"])),
                count=int(row["cnt"]),
            )
            for row in rows
        ]


class ExportService:
    """CSV 导出（T04）：与明细 / 看板共用同一筛选与 VIEW，UTF-8 BOM。"""

    CSV_HEADERS: tuple[str, ...] = (
        "交易时间", "金额", "收支方向", "商户", "标题", "来源渠道", "支付方式",
        "原始流水号", "分类", "备注", "原始行ID", "合并组ID",
    )

    def __init__(self, repo: Repository | None = None) -> None:
        self.repo: Repository = repo or Repository()

    def build_csv(self, query: TransactionQuery | None = None) -> bytes:
        """按当前筛选条件导出（行数 / 字段 / 口径与看板完全一致）。"""
        where, params = _filter_clause(query)
        rows = self.repo.query(
            f"SELECT v.*, mg.merged_group_id, {source_display_expr()} AS source_display "
            f"FROM v_effective_transactions v {MERGED_GROUP_JOIN} {where} "
            "ORDER BY v.occurred_ts DESC, v.id DESC",
            params,
        )
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(list(self.CSV_HEADERS))
        for row in rows:
            payload = dict(row)
            merged_group_id = payload.pop("merged_group_id", None)
            item = TransactionOut.from_row(payload)
            writer.writerow([
                item.occurred_at, item.amount, item.direction, item.merchant, item.title,
                item.source_display or item.source, item.payment_method,
                item.raw_serial_no or "", item.category,
                item.note, item.raw_ref, merged_group_id if merged_group_id is not None else "",
            ])
        return b"\xef\xbb\xbf" + buffer.getvalue().encode("utf-8")


__all__ = [
    "Normalizer", "IdempotencyGuard", "ImportService", "ImportContext",
    "CategoryRuleService", "SettingsService", "TransactionService",
    "StatsService", "ExportService",
    "cents_to_yuan", "yuan_to_cents", "_filter_clause", "source_display_expr",
]
