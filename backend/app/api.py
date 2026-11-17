"""REST API 路由（T02 + T03 + T04 + T05 段）。

所有 JSON 响应统一为 ``{code, data, message}``；业务异常由 ``main.py`` 的
全局处理器转换（端点内不各写一套）。T05 挂载 mail / ocr / secrets 路由段。

统一筛选参数同时接受 §3.7 的 ``start_date/end_date/min_amount/max_amount/
only_merged`` 与 T01 ``TransactionQuery`` 的 ``date_from/date_to/amount_min/
amount_max/merged_only`` 别名，明细 / 看板 / 导出共用同一构造逻辑。
"""

from __future__ import annotations

import calendar
import json
import logging
import re
import uuid
from decimal import Decimal, InvalidOperation
from datetime import date
from pathlib import Path
from typing import Any, Iterator

from fastapi import APIRouter, Body, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app import access, channels, config
from app.db import Repository
from app.duplicate import (
    AuditService,
    AutoMergeService,
    DuplicateDetector,
    DuplicateGroupService,
    MergeService,
)
from app.schemas import (
    AUDIT_ACTION_VALUES,
    CATEGORY_VALUES,
    DEFAULT_CATEGORY,
    DIRECTION_VALUES,
    ERROR_CODE_LABELS,
    ERROR_CODE_MAP,
    GROUP_STATUS_VALUES,
    IMPORT_CHANNEL_VALUES,
    IMPORT_STATUS_VALUES,
    SOURCE_VALUES,
    BizError,
    AccessConfigIn,
    AccessConfigOut,
    AutoMergeRequest,
    CategoryRuleIn,
    DecideRequest,
    ImportChannel,
    MergeRequest,
    MailConfigIn,
    MailTestConfigIn,
    MailLogOut,
    MailPullResult,
    MailRuleIn,
    MetaEnumsOut,
    OcrCandidatePatch,
    OcrCommitRequest,
    ScanRequest,
    SecretIn,
    SettingsIn,
    TestConnectionResult,
    TransactionPatch,
    TransactionQuery,
    ok,
)
from app.services import (
    CategoryRuleService,
    ExportService,
    ImportContext,
    ImportService,
    SettingsService,
    StatsService,
    TransactionService,
)

LOGGER: logging.Logger = logging.getLogger("bill_analyzer.api")

api_router: APIRouter = APIRouter(prefix="/api")
meta_router: APIRouter = APIRouter(prefix="/meta", tags=["meta"])
imports_router: APIRouter = APIRouter(prefix="/imports", tags=["imports"])
settings_router: APIRouter = APIRouter(prefix="/settings", tags=["settings"])
rules_router: APIRouter = APIRouter(prefix="/category-rules", tags=["category-rules"])
duplicates_router: APIRouter = APIRouter(prefix="/duplicates", tags=["duplicates"])
audits_router: APIRouter = APIRouter(prefix="/audits", tags=["audits"])
transactions_router: APIRouter = APIRouter(prefix="/transactions", tags=["transactions"])
stats_router: APIRouter = APIRouter(prefix="/stats", tags=["stats"])
exports_router: APIRouter = APIRouter(prefix="/exports", tags=["exports"])
mail_router: APIRouter = APIRouter(prefix="/mail", tags=["mail"])
ocr_router: APIRouter = APIRouter(prefix="/ocr", tags=["ocr"])
secrets_router: APIRouter = APIRouter(prefix="/secrets", tags=["secrets"])
access_router: APIRouter = APIRouter(prefix="/access", tags=["access"])

_DATE_PATTERN: re.Pattern[str] = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_OCR_IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif"}
)


class MailTriggerIn(BaseModel):
    """立即拉取请求体（§3.7.6 ``{trigger: manual}``）。"""

    trigger: str = Field(default="manual", max_length=32)


def _envelope(code: int, data: Any, message: str) -> dict[str, Any]:
    """构造 HTTP 200 但携带业务码的统一响应（邮箱 / OCR 降级契约）。"""
    return {"code": int(code), "data": data, "message": str(message)}


def get_repo() -> Iterator[Repository]:
    """每请求一个 Repository，用完即关闭连接。"""
    repo = Repository()
    try:
        yield repo
    finally:
        repo.close()


def _safe_name(file_name: str) -> str:
    """去掉路径部分，只保留文件名，避免目录穿越。"""
    return Path(file_name or "upload.bin").name or "upload.bin"


# ---------------------------------------------------------------------------
# meta
# ---------------------------------------------------------------------------
@meta_router.get("/enums")
def get_enums(repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """返回全部枚举、错误码与统计口径文案（前端 api.ts 与之对齐）。"""
    payload = MetaEnumsOut(
        sources=SOURCE_VALUES,
        directions=DIRECTION_VALUES,
        categories=CATEGORY_VALUES,
        group_statuses=GROUP_STATUS_VALUES,
        import_statuses=IMPORT_STATUS_VALUES,
        import_channels=IMPORT_CHANNEL_VALUES,
        audit_actions=AUDIT_ACTION_VALUES,
        default_category=DEFAULT_CATEGORY,
        error_codes=dict(ERROR_CODE_MAP),
        error_labels=dict(ERROR_CODE_LABELS),
        stat_caliber_text=SettingsService(repo).stat_caliber_text(),
    )
    return ok(payload)


# ---------------------------------------------------------------------------
# imports
# ---------------------------------------------------------------------------
@imports_router.post("/upload")
async def upload_files(
    request: Request,
    files: list[UploadFile] = File(...),
    source_hint: str = Form(""),
    channel: str = Form(ImportChannel.FILE.value),
    zip_password: str = Form(""),
    pdf_password: str = Form(""),
    repo: Repository = Depends(get_repo),
) -> dict[str, Any]:
    """多文件上传导入；逐文件返回 成功 / 跳过 / 失败 + 原因。

    文件先落地到 ``data/uploads``，再由 :class:`ImportService` 单事务入库，
    单个文件失败不会中断整批。
    """
    if not files:
        raise BizError.invalid_param("未收到任何上传文件")
    valid_channels = set(IMPORT_CHANNEL_VALUES)
    if channel not in valid_channels:
        raise BizError.invalid_param(f"非法导入通道：{channel}")
    if source_hint and source_hint not in SOURCE_VALUES:
        raise BizError.invalid_param(f"非法来源提示：{source_hint}")

    upload_root = config.uploads_dir()
    paths: list[Path] = []
    try:
        for upload in files:
            original = _safe_name(upload.filename or "upload.bin")
            target = upload_root / f"{uuid.uuid4().hex[:12]}_{original}"
            content = await upload.read()
            target.write_bytes(content)
            paths.append(target)
            if pdf_password or zip_password:
                config.register_secret(pdf_password)
                config.register_secret(zip_password)
    except OSError as exc:
        raise BizError(int(ERROR_CODE_MAP["PARSE_FAILED"]), f"保存上传文件失败：{exc}", 500) from exc

    # T05：加密 ZIP 先解密解压（密码本兜底），只把可解析文件交给统一导入管线；
    # 非 ZIP 文件原样保留，既有上传契约与逐文件返回结构完全不变。
    book = channels.SecretBook(repo)
    zip_passwords = channels.resolve_passwords("zip", zip_password, book)
    pdf_passwords = channels.resolve_passwords("pdf", pdf_password, book)
    crack_reports: dict[str, dict[str, Any]] = {}
    paths = channels.expand_upload_paths(
        paths, zip_passwords, upload_root / f"expanded_{uuid.uuid4().hex[:10]}",
        auto_crack=bool(config.get_setting("zip_auto_crack", True)),
        reports=crack_reports,
    )
    if crack_reports:
        LOGGER.info(
            "上传附件中有 %s 个加密 ZIP 由自动口令恢复解开（%s）",
            len(crack_reports),
            "、".join(f"{name} {info.get('cracked_digits')} 位 / {info.get('cracked_seconds')}s"
                      for name, info in crack_reports.items()),
        )

    context = ImportContext(
        channel=channel,
        source_hint=source_hint,
        triggered_by="manual",
        zip_password=zip_password,
        pdf_password=pdf_passwords[0] if pdf_passwords else "",
    )
    service = ImportService(repo)
    batch = service.run(paths, context)
    LOGGER.info(
        "导入批次完成：%s 个文件，成功 %s / 跳过 %s / 失败 %s",
        batch.total_files, batch.success_files, batch.skipped_files, batch.failed_files,
    )
    return ok(batch)


@imports_router.get("")
def list_imports(
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=500),
    status: str | None = Query(None),
    channel: str | None = Query(None),
    repo: Repository = Depends(get_repo),
) -> dict[str, Any]:
    """分页查询导入历史。"""
    if status and status not in IMPORT_STATUS_VALUES:
        raise BizError.invalid_param(f"非法状态：{status}")
    if channel and channel not in IMPORT_CHANNEL_VALUES:
        raise BizError.invalid_param(f"非法通道：{channel}")
    items, total = ImportService(repo).list_imports(page, size, status, channel)
    return ok({"items": items, "total": total, "page": page, "size": size})


@imports_router.get("/{import_id}")
def get_import(import_id: int, repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """查询单个导入批次详情。"""
    return ok(ImportService(repo).get_import(import_id))


@imports_router.post("/{import_id}/revoke")
def revoke_import(import_id: int, repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """回滚本次导入（软标记，原始行全部保留）。"""
    return ok(ImportService(repo).revoke(import_id))


@imports_router.get("/{import_id}/failures.csv")
def download_failures(import_id: int, repo: Repository = Depends(get_repo)) -> Response:
    """下载该批次的失败 / 跳过明细 CSV（UTF-8 BOM）。"""
    content = ImportService(repo).failures_csv(import_id)
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="import_{import_id}_failures.csv"',
            "Cache-Control": "no-store",
        },
    )


# ---------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------
@settings_router.get("")
def get_settings(repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """读取当前生效设置（环境变量 > settings 表 > 默认）。"""
    return ok(SettingsService(repo).get())


@settings_router.put("")
def update_settings(payload: SettingsIn, repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """更新设置并返回合并后的生效值。"""
    return ok(SettingsService(repo).update(payload))


# ---------------------------------------------------------------------------
# category rules
# ---------------------------------------------------------------------------
@rules_router.get("")
def list_rules(repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """列出全部分类规则。"""
    return ok(CategoryRuleService(repo).list_rules())


@rules_router.post("")
def create_rule(payload: CategoryRuleIn, repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """新增分类规则。"""
    return ok(CategoryRuleService(repo).create(payload))


@rules_router.post("/preview")
def preview_rule(
    keyword: str = Query(..., min_length=1),
    category: str = Query(DEFAULT_CATEGORY),
    limit: int = Query(5, ge=1, le=50),
    repo: Repository = Depends(get_repo),
) -> dict[str, Any]:
    """预览关键词规则命中条数与样本。"""
    return ok(CategoryRuleService(repo).preview(keyword, category, limit))


@rules_router.post("/apply")
def apply_rules(repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """把启用规则应用到未手工覆盖的交易。"""
    updated = CategoryRuleService(repo).apply_all()
    return ok({"updated_rows": updated})


@rules_router.patch("/{rule_id}")
def update_rule(
    rule_id: int, payload: CategoryRuleIn, repo: Repository = Depends(get_repo)
) -> dict[str, Any]:
    """更新分类规则。"""
    return ok(CategoryRuleService(repo).update(rule_id, payload))


@rules_router.delete("/{rule_id}")
def delete_rule(rule_id: int, repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """删除分类规则。"""
    deleted = CategoryRuleService(repo).delete(rule_id)
    if deleted == 0:
        raise BizError.not_found(f"分类规则 {rule_id} 不存在")
    return ok({"deleted": deleted})


# ---------------------------------------------------------------------------
# 统一筛选依赖（明细 / 6 类看板 / 导出共用，保证口径完全一致）
# ---------------------------------------------------------------------------
def _csv_values(raw: str | None) -> list[str]:
    """解析逗号分隔的枚举列表查询参数。"""
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def _first(primary: str | None, alias: str | None) -> str | None:
    """取第一个非空值（架构参数名优先）。"""
    return primary if primary not in (None, "") else alias


def _check_date(value: str | None, name: str) -> None:
    """日期格式与日历合法性校验，非法抛 1001。

    仅匹配 ``YYYY-MM-DD`` 形态还不够：``2026-13-01`` / ``2026-02-30`` 会静默
    返回空结果，容易让使用者误以为账本无数据，故用 ``date.fromisoformat``
    再做一次真实日历校验。
    """
    if not value:
        return
    if not _DATE_PATTERN.match(value):
        raise BizError.invalid_param(f"{name} 必须是 YYYY-MM-DD：{value}")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise BizError.invalid_param(f"{name} 不是有效日历日期：{value}") from exc


_CALENDAR_MONTH_PATTERN = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def _check_calendar_month(value: str | None) -> tuple[str, str]:
    """校验 ``YYYY-MM`` 并返回真实的首尾日期（自动处理大小月与闰年 2 月）。"""
    if not value or not _CALENDAR_MONTH_PATTERN.fullmatch(value):
        raise BizError.invalid_param(f"month 必须是 YYYY-MM：{value}")
    year, number = int(value[:4]), int(value[5:7])
    if year < 1:
        raise BizError.invalid_param(f"month 年份非法：{value}")
    last_day = calendar.monthrange(year, number)[1]
    return f"{value}-01", f"{value}-{last_day:02d}"


def _check_amount(value: str | None, name: str) -> None:
    """金额格式校验，非法抛 1001。"""
    if value in (None, ""):
        return
    try:
        Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise BizError.invalid_param(f"{name} 不是合法金额：{value}") from exc


def transaction_filters(
    start_date: str | None = Query(None),
    end_date: str | None = Query(None),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    sources: str | None = Query(None),
    categories: str | None = Query(None),
    directions: str | None = Query(None),
    min_amount: str | None = Query(None),
    max_amount: str | None = Query(None),
    amount_min: str | None = Query(None),
    amount_max: str | None = Query(None),
    keyword: str = Query(""),
    only_merged: bool = Query(False),
    merged_only: bool = Query(False),
) -> TransactionQuery:
    """把 REST 查询参数编译成 :class:`TransactionQuery` 并做枚举 / 格式校验。"""
    begin = _first(start_date, date_from)
    finish = _first(end_date, date_to)
    _check_date(begin, "start_date")
    _check_date(finish, "end_date")
    low = _first(min_amount, amount_min)
    high = _first(max_amount, amount_max)
    _check_amount(low, "min_amount")
    _check_amount(high, "max_amount")

    source_list = _csv_values(sources)
    category_list = _csv_values(categories)
    direction_list = _csv_values(directions)
    for field, values, allowed in (
        ("sources", source_list, SOURCE_VALUES),
        ("categories", category_list, CATEGORY_VALUES),
        ("directions", direction_list, DIRECTION_VALUES),
    ):
        illegal = [value for value in values if value not in allowed]
        if illegal:
            raise BizError.invalid_param(f"{field} 含非法枚举值：{','.join(illegal)}")
    if begin and finish and begin > finish:
        raise BizError.invalid_param("start_date 不能晚于 end_date")

    return TransactionQuery(
        date_from=begin,
        date_to=finish,
        sources=source_list,
        categories=category_list,
        directions=direction_list,
        keyword=keyword,
        amount_min=low,
        amount_max=high,
        merged_only=bool(only_merged or merged_only),
    )


def _group_payload(group: Any, audit_id: int = 0) -> dict[str, Any]:
    """组摘要 + audit_id 的扁平响应（§3.7.4）。"""
    payload = group.model_dump(mode="json") if hasattr(group, "model_dump") else dict(group)
    payload["audit_id"] = int(audit_id)
    return payload


# ---------------------------------------------------------------------------
# duplicates（T03）：检测 / 审核 / 合并 / 拆分 / 忽略
# ---------------------------------------------------------------------------
@duplicates_router.get("")
def list_duplicate_groups(
    status: str | None = Query(None),
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=500),
    repo: Repository = Depends(get_repo),
) -> dict[str, Any]:
    """组列表（得分降序）+ 待处理角标数。"""
    if status and status not in GROUP_STATUS_VALUES:
        raise BizError.invalid_param(f"非法组状态：{status}")
    groups, total, pending = DuplicateGroupService(repo).list_groups(status, page, size)
    return ok({
        "items": groups, "total": total, "page": page, "size": size,
        "pending_count": pending,
    })


@duplicates_router.post("/scan")
def scan_duplicates(
    payload: ScanRequest, repo: Repository = Depends(get_repo)
) -> dict[str, Any]:
    """手动触发重复检测；``mode/scope = incremental|full``。

    扫描只生成 pending 组；若 ``auto_merge_same_store`` 开启，扫描结束后会把
    满足「同一天 + 相同金额 + 出自不同账单 + 时间相符」的组自动合并
    （``auto_merged`` 为合并组数）。商户名须同店，**银行流水与支付宝/微信明细
    构成的「渠道镜像」对商户名天然不同，按硬证据通道成边并豁免同店检查**。
    """
    scope = str(payload.scope or "incremental").lower()
    if str(payload.mode or "").lower() == "full":
        scope = "full"
    if scope not in ("incremental", "full"):
        raise BizError.invalid_param(f"非法扫描模式：{scope}")
    if scope == "incremental" and not payload.txn_ids:
        raise BizError.invalid_param("增量扫描必须提供 txn_ids")
    result = DuplicateDetector(repo).scan(ScanRequest(
        scope=scope, mode=scope, txn_ids=list(payload.txn_ids),
    ))
    return ok(result)


@duplicates_router.post("/auto-merge")
def auto_merge_duplicates(
    payload: AutoMergeRequest | None = None, repo: Repository = Depends(get_repo)
) -> dict[str, Any]:
    """把满足全部硬条件的待审核组直接合并。

    判据全部为硬条件：同一自然日、金额严格相等、每个来源最多一条成员、每条成员
    出自不同账单文件（``import_id`` 两两不同）、可比交易时刻相差 ≤2 分钟；商户名
    规范化后须同店（允许一侧被截断的前缀），**渠道镜像对豁免同店**。只有日期没有
    时刻的账单（例如信用卡对账单）不参与时间比较，由「同一自然日」兜底。
    合并只改组状态与成员角色，交易行零写入，可在审计里一键撤销
    （撤销后不会被再次自动合并）。
    """
    request = payload or AutoMergeRequest()
    result = AutoMergeService(repo).run(
        group_ids=request.group_ids, dry_run=request.dry_run
    )
    return ok({
        "scanned_groups": result.scanned_groups,
        "eligible": result.eligible,
        "merged": result.merged,
        "skipped": result.skipped,
        "dry_run": result.dry_run,
        "items": [
            {
                "group_id": item.group_id,
                "merged": item.merged,
                "reason": item.reason,
                "member_count": item.member_count,
                "amount_cent": item.amount_cent,
                "store": item.store,
                "sources": item.sources,
            }
            for item in result.items
        ],
    })


@duplicates_router.get("/{group_id}")
def get_duplicate_group(group_id: int, repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """组详情：并排全字段 + 判定理由 + 审计证据链。"""
    return ok(DuplicateGroupService(repo).get_detail(group_id))


@duplicates_router.post("/{group_id}/merge")
def merge_duplicate_group(
    group_id: int, payload: MergeRequest, repo: Repository = Depends(get_repo)
) -> dict[str, Any]:
    """人工确认合并：只改组状态 / 代表行 / 成员角色，零交易行写入。"""
    group, audit_id = MergeService(repo).merge(
        group_id, payload.representative_txn_id, payload.note
    )
    return ok(_group_payload(group, audit_id))


def _decide(group_id: int, action: str, payload: DecideRequest | None,
            repo: Repository) -> dict[str, Any]:
    """split / ignore / unignore 共用状态机。"""
    body = payload or DecideRequest()
    group = DuplicateGroupService(repo).decide(
        group_id, action, bool(body.permanent), str(body.note or "")
    )
    return ok(_group_payload(group))


@duplicates_router.post("/{group_id}/split")
def split_duplicate_group(
    group_id: int, payload: DecideRequest | None = None,
    repo: Repository = Depends(get_repo),
) -> dict[str, Any]:
    """判定为两笔真实消费（写抑制对，防反复提示）。"""
    return _decide(group_id, "split", payload, repo)


@duplicates_router.post("/{group_id}/ignore")
def ignore_duplicate_group(
    group_id: int, payload: DecideRequest | None = None,
    repo: Repository = Depends(get_repo),
) -> dict[str, Any]:
    """暂不处理（写抑制对）。"""
    return _decide(group_id, "ignore", payload, repo)


@duplicates_router.post("/{group_id}/unignore")
def unignore_duplicate_group(
    group_id: int, repo: Repository = Depends(get_repo)
) -> dict[str, Any]:
    """取消忽略：删除抑制对并回到 pending。"""
    return _decide(group_id, "unignore", None, repo)


# ---------------------------------------------------------------------------
# audits（T03）：合并历史 / 快照 / 一键撤销
# ---------------------------------------------------------------------------
@audits_router.get("")
def list_audits(
    group_id: int | None = Query(None),
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=500),
    repo: Repository = Depends(get_repo),
) -> dict[str, Any]:
    """审计分页（合并历史 Tab）。"""
    items, total = AuditService(repo).list_audits(group_id, page, size)
    return ok({"items": items, "total": total, "page": page, "size": size})


@audits_router.get("/{audit_id}")
def get_audit(audit_id: int, repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """审计详情（before_snapshot / after_snapshot）。"""
    return ok(AuditService(repo).get_audit(audit_id))


@audits_router.post("/{audit_id}/undo")
def undo_audit(audit_id: int, repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """一键撤销合并：组置 undone + 解除成员关联 + 逐字段 verified 校验。"""
    return ok(AuditService(repo).undo(audit_id))


# ---------------------------------------------------------------------------
# transactions（T04）：明细分页 / 行内编辑 / 软删除 / 原始行
# ---------------------------------------------------------------------------
@transactions_router.get("")
def list_transactions(
    filters: TransactionQuery = Depends(transaction_filters),
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=500),
    sort: str = Query(""),
    repo: Repository = Depends(get_repo),
) -> dict[str, Any]:
    """明细分页（统一筛选，唯一走 v_effective_transactions）。"""
    filters.page = page
    filters.size = size
    return ok(TransactionService(repo).list(filters, sort))


@transactions_router.get("/{txn_id}/raw")
def get_transaction_raw(txn_id: int, repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """查看原始保真行（证据链）。"""
    return ok(TransactionService(repo).raw(txn_id))


@transactions_router.patch("/{txn_id}")
def patch_transaction(
    txn_id: int, payload: TransactionPatch,
    repo: Repository = Depends(get_repo),
) -> dict[str, Any]:
    """行内编辑分类 / 备注；改分类置 category_manual=1。"""
    return ok(TransactionService(repo).patch(txn_id, payload))


@transactions_router.delete("/{txn_id}")
def delete_transaction(txn_id: int, repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """软删除（原始行全部保留）。"""
    return ok(TransactionService(repo).delete(txn_id))


# ---------------------------------------------------------------------------
# stats（T04）：6 类看板数据（全部只查 VIEW）
# ---------------------------------------------------------------------------
@stats_router.get("/overview")
def stats_overview(
    filters: TransactionQuery = Depends(transaction_filters),
    repo: Repository = Depends(get_repo),
) -> dict[str, Any]:
    """4 指标卡 + 已合并去重笔数 + 常驻口径文案。"""
    return ok(StatsService(repo).overview(query=filters))


@stats_router.get("/monthly")
def stats_monthly(
    filters: TransactionQuery = Depends(transaction_filters),
    repo: Repository = Depends(get_repo),
) -> dict[str, Any]:
    """月度收支趋势。"""
    return ok(StatsService(repo).monthly(filters))


@stats_router.get("/by-category")
def stats_by_category(
    filters: TransactionQuery = Depends(transaction_filters),
    repo: Repository = Depends(get_repo),
) -> dict[str, Any]:
    """分类占比（不含 neutral，ratio 合计 1.0）。"""
    return ok(StatsService(repo).by_category(filters))


@stats_router.get("/by-source")
def stats_by_source(
    filters: TransactionQuery = Depends(transaction_filters),
    repo: Repository = Depends(get_repo),
) -> dict[str, Any]:
    """来源渠道占比。"""
    return ok(StatsService(repo).by_source(filters))


@stats_router.get("/top-merchants")
def stats_top_merchants(
    filters: TransactionQuery = Depends(transaction_filters),
    limit: int = Query(10, ge=1, le=50),
    repo: Repository = Depends(get_repo),
) -> dict[str, Any]:
    """Top 商户。"""
    return ok(StatsService(repo).top_merchants(filters, limit))


@stats_router.get("/calendar")
def stats_calendar(
    month: str = Query(..., description="月份 YYYY-MM，例如 2026-11"),
    filters: TransactionQuery = Depends(transaction_filters),
    repo: Repository = Depends(get_repo),
) -> dict[str, Any]:
    """月历看板：按自然日聚合收支。

    与 overview / 明细 / 导出共用 ``transaction_filters`` 与
    ``v_effective_transactions``，日期范围强制收紧到 ``month`` 的真实首尾日，
    所以格子里当天的金额与点开后的逐笔明细必然对得上。
    """
    start, end = _check_calendar_month(month)
    return ok(StatsService(repo).calendar(start, end, filters))


# ---------------------------------------------------------------------------
# exports（T04）：与当前筛选完全一致的 UTF-8 BOM CSV
# ---------------------------------------------------------------------------
@exports_router.get("/transactions.csv")
def export_transactions_csv(
    filters: TransactionQuery = Depends(transaction_filters),
    repo: Repository = Depends(get_repo),
) -> Response:
    """导出 CSV（同明细筛选，UTF-8 BOM，Excel 中文不乱码）。"""
    content = ExportService(repo).build_csv(filters)
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="transactions.csv"',
            "Cache-Control": "no-store",
        },
    )


# ---------------------------------------------------------------------------
# access（增量）：访问口令状态 / 修改（天然受 guard 保护，不开任何白名单）
# ---------------------------------------------------------------------------
@access_router.get("/config")
def get_access_config(request: Request) -> dict[str, Any]:
    """读取访问口令状态：只回 4 个字段，绝不含 hash / salt / 明文。"""
    store: access.AccessCredentialStore = request.app.state.access_store
    return ok(AccessConfigOut(**store.status()))


@access_router.put("/config")
def put_access_config(payload: AccessConfigIn, request: Request) -> dict[str, Any]:
    """首次设置 / 修改访问口令；成功响应仍以旧口令放行。

    Header 由 guard 校验，body 的 ``current_token`` 由 store 再做一次常量时间
    校验，二者都要过。成功后**原地**换装同一 guard 的校验器并同步
    ``app.state.access_required``：不重启、不重建 middleware、不放宽门禁条件。
    端点内不打印任何请求体 / 请求头 / 响应体。
    """
    store: access.AccessCredentialStore = request.app.state.access_store
    guard: config.AccessGuard = request.app.state.access_guard
    status = store.set(
        payload.current_token, payload.new_token, payload.confirm_new_token
    )
    guard.replace_verifier(store.verifier())
    request.app.state.access_required = guard.required
    config.register_secret(payload.new_token)
    return ok(AccessConfigOut(**status))


# ---------------------------------------------------------------------------
# mail（T05）：配置 / 规则 / 测试连接 / 立即拉取 / 日志 / 调度
# ---------------------------------------------------------------------------
@mail_router.get("/config")
def get_mail_config(repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """读取邮箱配置（授权码只回 ``secret_configured``，绝不明文回显）。"""
    return ok(channels.MailService(repo).get_config())


@mail_router.put("/config")
def put_mail_config(
    payload: MailConfigIn, repo: Repository = Depends(get_repo)
) -> dict[str, Any]:
    """写入邮箱配置；密码为空时沿用既有密文（账号变更时必须重填授权码）。"""
    return ok(channels.MailService(repo).save_config(payload))


@mail_router.delete("/config")
def delete_mail_config(repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """清空连接凭据；保留 ``mail_rules`` / ``mail_logs``，绝不动任何账单表。"""
    try:
        return ok(channels.MailService(repo).clear_config())
    except BizError:
        raise
    except Exception as exc:
        raise BizError(
            int(ERROR_CODE_MAP["INTERNAL_ERROR"]),
            "清空邮箱配置失败，请查看服务端日志",
            500,
        ) from exc


@mail_router.post("/test")
def test_mail_connection(
    payload: MailTestConfigIn | None = Body(None),
    repo: Repository = Depends(get_repo),
) -> dict[str, Any]:
    """测试 IMAP 连通性：HTTP 200 + ``code`` 明确 4001 / 4002 / 4003 原因。

    带 body 时用**当前表单值**构造仅驻留内存的临时配置试连（含选中的文件夹），
    不落库、不写 ``mail_config``、不记日志、不触发调度；不带 body 时保持原有
    「读取已保存配置」行为，老前端 / 老测试零回归。
    """
    override: dict[str, Any] | None = (
        payload.model_dump(mode="json") if payload is not None else None
    )
    outcome = channels.MailService(repo).test_connection(override)
    result: TestConnectionResult = outcome.result
    return _envelope(outcome.code, result.model_dump(mode="json"), result.message)


@mail_router.get("/folders")
def list_mail_folders(repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """列出可选文件夹：名称已从修改版 UTF-7 还原，可直接写进配置。"""
    code, folders, message = channels.MailService(repo).list_folders()
    return _envelope(code, folders, message)


@mail_router.post("/pull")
def pull_mail(
    payload: MailTriggerIn | None = Body(None),
    repo: Repository = Depends(get_repo),
) -> dict[str, Any]:
    """立即拉取：只读 FETCH + UID 幂等 + 附件复用统一导入管线。"""
    trigger = str(payload.trigger if payload else "manual") or "manual"
    if trigger not in ("manual", "schedule"):
        raise BizError.invalid_param(f"非法拉取触发方式：{trigger}")
    outcome = channels.MailService(repo).pull(trigger)
    result: MailPullResult = outcome.result
    data = result.model_dump(mode="json")
    log = repo.query_one("SELECT detail FROM mail_logs WHERE id = ?", (result.mail_log_id,))
    import_ids: list[int] = []
    if log is not None:
        try:
            for entry in json.loads(str(log["detail"] or "[]")):
                if isinstance(entry, dict) and isinstance(entry.get("import_ids"), list):
                    import_ids = [int(value) for value in entry["import_ids"]]
        except (json.JSONDecodeError, TypeError, ValueError):
            import_ids = []
    data["import_ids"] = import_ids
    return _envelope(outcome.code, data, result.message)


@mail_router.get("/logs")
def list_mail_logs(
    page: int = Query(1, ge=1),
    size: int = Query(50, ge=1, le=500),
    repo: Repository = Depends(get_repo),
) -> dict[str, Any]:
    """分页查询拉取日志。"""
    items: list[MailLogOut]
    items, total = channels.MailService(repo).list_logs(page, size)
    return ok({
        "items": [item.model_dump(mode="json") for item in items],
        "total": total, "page": page, "size": size,
    })


@mail_router.get("/rules")
def list_mail_rules(repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """列出邮件筛选规则。"""
    return ok(channels.MailService(repo).list_rules())


@mail_router.post("/rules")
def create_mail_rule(
    payload: MailRuleIn, repo: Repository = Depends(get_repo)
) -> dict[str, Any]:
    """新增邮件筛选规则。"""
    return ok(channels.MailService(repo).create_rule(payload))


@mail_router.patch("/rules/{rule_id}")
def update_mail_rule(
    rule_id: int, payload: MailRuleIn, repo: Repository = Depends(get_repo)
) -> dict[str, Any]:
    """更新邮件筛选规则。"""
    return ok(channels.MailService(repo).update_rule(rule_id, payload))


@mail_router.delete("/rules/{rule_id}")
def delete_mail_rule(rule_id: int, repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """删除邮件筛选规则。"""
    if not channels.MailService(repo).delete_rule(rule_id):
        raise BizError.not_found(f"邮件规则 {rule_id} 不存在")
    return ok({"id": rule_id})


@mail_router.post("/scheduler/reload")
def reload_mail_scheduler(repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """应用拉取周期 / 启用状态变更（enabled=false 时不注册作业）。"""
    config_row = channels.MailService(repo).get_config()
    state = channels.reload_scheduler()
    if not config_row.enabled or not config_row.secret_configured:
        return _envelope(
            int(ERROR_CODE_MAP["MAIL_CONFIG_MISSING"]),
            state,
            "邮箱未启用或授权码未配置，定时作业未注册",
        )
    return ok(state)


@mail_router.get("/scheduler")
def get_mail_scheduler(repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """查询进程内调度状态。"""
    del repo  # 状态为进程级，不依赖请求连接
    return ok(channels.scheduler_status())


# ---------------------------------------------------------------------------
# ocr（T05）：引擎状态 / 上传识别 / 候选校对 / 确认入账
# ---------------------------------------------------------------------------
@ocr_router.get("/providers")
def get_ocr_providers(repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """返回可用 Provider 与加载状态（不触发模型加载）。"""
    return ok(channels.OcrService(repo).providers())


@ocr_router.post("/jobs")
async def create_ocr_job(
    image: UploadFile = File(...),
    source_hint: str = Form(""),
    repo: Repository = Depends(get_repo),
) -> dict[str, Any]:
    """上传截图并同步识别；引擎缺失 / 超时返回 HTTP 200 + 5001/5002 + 空候选。"""
    name = _safe_name(image.filename or "capture.png")
    suffix = Path(name).suffix.lower()
    if suffix not in _OCR_IMAGE_EXTENSIONS:
        raise BizError.invalid_param(f"不支持的图片类型 {suffix or '(无扩展名)'}")
    if source_hint and source_hint not in SOURCE_VALUES:
        raise BizError.invalid_param(f"非法来源提示：{source_hint}")
    content = await image.read()
    if not content:
        raise BizError.invalid_param("图片内容为空")
    if len(content) > channels.MAX_OCR_IMAGE_BYTES:
        raise BizError.invalid_param("图片超过 15MB 上限")
    return await channels.OcrService(repo).create_job(name, content, source_hint)


@ocr_router.get("/jobs/{job_id}")
def get_ocr_job(job_id: int, repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """查询 OCR 任务状态与全部候选行。"""
    return ok(channels.OcrService(repo).get_job(job_id))


@ocr_router.post("/jobs/{job_id}/candidates")
def add_ocr_candidate(
    job_id: int,
    payload: OcrCandidatePatch | None = Body(None),
    repo: Repository = Depends(get_repo),
) -> dict[str, Any]:
    """手工新增候选行（OCR 降级时的纯手工录入入口）。"""
    patch = payload or OcrCandidatePatch()
    return ok(channels.OcrService(repo).add_candidate(job_id, patch))


@ocr_router.patch("/candidates/{candidate_id}")
def patch_ocr_candidate(
    candidate_id: int,
    payload: OcrCandidatePatch,
    repo: Repository = Depends(get_repo),
) -> dict[str, Any]:
    """编辑候选行字段。"""
    return ok(channels.OcrService(repo).patch_candidate(candidate_id, payload))


@ocr_router.delete("/candidates/{candidate_id}")
def delete_ocr_candidate(
    candidate_id: int, repo: Repository = Depends(get_repo)
) -> dict[str, Any]:
    """丢弃候选行（软标记 discarded，不物理删除）。"""
    return ok({"id": channels.OcrService(repo).delete_candidate(candidate_id)})


@ocr_router.post("/jobs/{job_id}/commit")
def commit_ocr_job(
    job_id: int,
    payload: OcrCommitRequest | None = Body(None),
    repo: Repository = Depends(get_repo),
) -> dict[str, Any]:
    """确认入账：候选 CSV + ``source=ocr`` 解析器复用统一导入管线。"""
    request = payload or OcrCommitRequest()
    return ok(channels.OcrService(repo).commit(job_id, request))


# ---------------------------------------------------------------------------
# secrets（T05）：密码本（只回名称 + has_value / configured）
# ---------------------------------------------------------------------------
def _secret_payload(item: Any) -> dict[str, Any]:
    """凭据输出字典：``configured`` 与 ``has_value`` 同义，绝不含明文。"""
    data = item.model_dump(mode="json") if hasattr(item, "model_dump") else dict(item)
    data["has_value"] = bool(data.get("configured"))
    return data


@secrets_router.get("")
def list_secrets(repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """列出凭据名称与是否已配置。"""
    return ok([_secret_payload(item) for item in channels.SecretBook(repo).list_items()])


@secrets_router.post("")
def put_secret(payload: SecretIn, repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """新增 / 覆盖一条凭据（Fernet 密文入库）。"""
    return ok(_secret_payload(channels.SecretBook(repo).put(payload)))


@secrets_router.delete("/{key}")
def delete_secret(key: str, repo: Repository = Depends(get_repo)) -> dict[str, Any]:
    """删除一条凭据。"""
    if not channels.SecretBook(repo).delete(key):
        raise BizError.not_found(f"凭据 {key} 不存在")
    return ok({"key": key})


api_router.include_router(meta_router)
api_router.include_router(imports_router)
api_router.include_router(settings_router)
api_router.include_router(access_router)
api_router.include_router(rules_router)
api_router.include_router(duplicates_router)
api_router.include_router(audits_router)
api_router.include_router(transactions_router)
api_router.include_router(stats_router)
api_router.include_router(exports_router)
api_router.include_router(mail_router)
api_router.include_router(ocr_router)
api_router.include_router(secrets_router)

__all__ = ["api_router", "get_repo", "transaction_filters"]
