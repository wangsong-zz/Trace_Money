"""全局数据契约：枚举、错误码、Pydantic v2 模型与统一响应包装。

本文件是枚举与错误码的**唯一来源**；前端 ``frontend/src/api.ts`` 一一对应。
所有 REST 响应统一为 ``{"code": int, "data": T | null, "message": str}``。
"""

from __future__ import annotations

from decimal import Decimal
from enum import Enum, IntEnum
from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field

T = TypeVar("T")


# ---------------------------------------------------------------------------
# 1. 枚举（唯一来源）
# ---------------------------------------------------------------------------
class Source(str, Enum):
    """账单来源渠道（四家：微信 / 支付宝 / 招商银行 / 中国银行 + OCR / 手工）。"""

    WECHAT = "wechat"
    ALIPAY = "alipay"
    CMB = "cmb"
    BOC = "boc"
    OCR = "ocr"
    MANUAL = "manual"


class Direction(str, Enum):
    """收支方向；金额恒正，方向独立表达。"""

    EXPENSE = "expense"
    INCOME = "income"
    NEUTRAL = "neutral"


class Category(str, Enum):
    """分类体系（15 内置 + 退款）。

    顺序即前端下拉与筛选器的展示顺序：先日常消费，再资金往来。
    加油 / 数码 / 生活服务 / 人情往来 是 v2 新增——原来的"其他"把油费、3C 与订阅、
    理发快递、红包转账全混在一起，占比过半，看不出消费结构。
    """

    DINING = "餐饮"
    TRANSPORT = "交通"
    FUEL = "加油"
    SHOPPING = "购物"
    DIGITAL = "数码"
    HOUSING = "居住"
    SERVICE = "生活服务"
    ENTERTAINMENT = "娱乐"
    MEDICAL = "医疗"
    EDUCATION = "教育"
    SOCIAL = "人情往来"
    TRANSFER = "转账"
    REPAYMENT = "还款"
    INCOME = "收入"
    OTHER = "其他"
    REFUND = "退款"


class GroupStatus(str, Enum):
    """重复组状态。"""

    PENDING = "pending"
    MERGED = "merged"
    SPLIT = "split"
    IGNORED = "ignored"
    UNDONE = "undone"


class ImportStatus(str, Enum):
    """导入批次状态。"""

    PENDING = "pending"
    PARSING = "parsing"
    SUCCESS = "success"
    PARTIAL = "partial"
    FAILED = "failed"
    REVOKED = "revoked"


class ImportChannel(str, Enum):
    """导入通道。"""

    FILE = "file"
    MAIL = "mail"
    OCR = "ocr"
    MANUAL = "manual"


class AuditAction(str, Enum):
    """审计动作。"""

    DETECT = "detect"
    MERGE = "merge"
    SPLIT = "split"
    IGNORE = "ignore"
    UNIGNORE = "unignore"
    UNDO = "undo"
    REVOKE_IMPORT = "revoke_import"
    EDIT = "edit"
    DELETE = "delete"


def enum_values(enum_type: type[Enum]) -> list[str]:
    """返回枚举值列表（str 枚举返回其 value）。"""
    return [str(member.value) for member in enum_type]


SOURCE_VALUES: list[str] = enum_values(Source)
DIRECTION_VALUES: list[str] = enum_values(Direction)
CATEGORY_VALUES: list[str] = enum_values(Category)
GROUP_STATUS_VALUES: list[str] = enum_values(GroupStatus)
IMPORT_STATUS_VALUES: list[str] = enum_values(ImportStatus)
IMPORT_CHANNEL_VALUES: list[str] = enum_values(ImportChannel)
AUDIT_ACTION_VALUES: list[str] = enum_values(AuditAction)
DEFAULT_CATEGORY: str = Category.OTHER.value


# ---------------------------------------------------------------------------
# 2. 错误码（与 docs/ARCHITECTURE.md §3.8 一致）
# ---------------------------------------------------------------------------
class ErrorCode(IntEnum):
    """业务错误码。"""

    OK = 0
    INVALID_PARAM = 1001
    UNAUTHORIZED = 1002
    UNSUPPORTED_FILE_TYPE = 2001
    PARSE_FAILED = 2002
    IMPORT_CONFLICT = 2003
    ENCRYPTED_PASSWORD_REQUIRED = 2004
    RESOURCE_NOT_FOUND = 3001
    UNDO_FAILED = 3002
    MAIL_CONNECTION_FAILED = 4001
    MAIL_CONFIG_MISSING = 4002
    MAIL_TIMEOUT = 4003
    OCR_UNAVAILABLE = 5001
    OCR_FAILED = 5002
    INTERNAL_ERROR = 9000


ERROR_CODE_MAP: dict[str, int] = {
    name: int(value) for name, value in ErrorCode.__members__.items()
}

# 自然语言描述，供 /api/meta/enums 与前端错误提示使用
ERROR_CODE_LABELS: dict[str, str] = {
    "0": "成功",
    "1001": "参数错误",
    "1002": "未授权",
    "2001": "文件类型不支持",
    "2002": "文件解析失败 / 导入冲突",
    "2003": "文件哈希重复（幂等跳过）",
    "2004": "加密附件缺少密码",
    "3001": "资源不存在或组状态冲突（不可撤销）",
    "3002": "撤销失败",
    "4001": "邮箱连接失败",
    "4002": "邮箱配置缺失",
    "4003": "邮箱拉取超时",
    "5001": "OCR 引擎不可用",
    "5002": "OCR 超时或处理失败",
    "9000": "服务内部错误",
}


class BizError(Exception):
    """可预期业务异常，由全局异常处理器转换为统一响应。"""

    def __init__(self, code: int, message: str, http_status: int = 400) -> None:
        self.code: int = int(code)
        self.message: str = str(message)
        self.http_status: int = int(http_status)
        super().__init__(self.message)

    @classmethod
    def invalid_param(cls, message: str = "参数校验失败") -> "BizError":
        """1001 参数错误（HTTP 422）。"""
        return cls(ErrorCode.INVALID_PARAM, message, 422)

    @classmethod
    def unauthorized(cls, message: str = "未授权") -> "BizError":
        """1002 未授权（HTTP 401）。"""
        return cls(ErrorCode.UNAUTHORIZED, message, 401)

    @classmethod
    def parse_failed(cls, message: str = "文件解析失败") -> "BizError":
        """2002 文件解析失败。"""
        return cls(ErrorCode.PARSE_FAILED, message, 400)

    @classmethod
    def conflict(cls, message: str = "导入冲突") -> "BizError":
        """2003 幂等冲突。"""
        return cls(ErrorCode.IMPORT_CONFLICT, message, 409)

    @classmethod
    def not_found(cls, message: str = "资源不存在") -> "BizError":
        """3001 资源不存在 / 状态不允许。"""
        return cls(ErrorCode.RESOURCE_NOT_FOUND, message, 404)

    @classmethod
    def ocr_unavailable(cls, message: str = "本地 OCR 引擎不可用") -> "BizError":
        """5001 OCR 不可用。"""
        return cls(ErrorCode.OCR_UNAVAILABLE, message, 503)


class ApiResponse(BaseModel, Generic[T]):
    """统一响应包装。"""

    model_config = ConfigDict(populate_by_name=True)

    code: int = 0
    data: T | None = None
    message: str = "ok"


def jsonable(data: Any) -> Any:
    """把 Pydantic 模型 / 嵌套结构转换为可 JSON 序列化的原生对象。"""
    if isinstance(data, BaseModel):
        return data.model_dump(mode="json")
    if isinstance(data, Enum):
        return data.value
    if isinstance(data, Decimal):
        return str(data)
    if isinstance(data, dict):
        return {str(key): jsonable(value) for key, value in data.items()}
    if isinstance(data, (list, tuple, set)):
        return [jsonable(item) for item in data]
    return data


def ok(data: Any = None, message: str = "ok") -> dict[str, Any]:
    """构造成功响应字典。"""
    return {"code": 0, "data": jsonable(data), "message": message}


def fail(code: int, message: str) -> dict[str, Any]:
    """构造失败响应字典。"""
    return {"code": int(code), "data": None, "message": str(message)}


# ---------------------------------------------------------------------------
# 3. 解析层契约（parsers 包复用此处定义，避免重复实现）
# ---------------------------------------------------------------------------
class ParseWarning(BaseModel):
    """解析期行级告警。"""

    row_no: int | None = None
    code: str = "WARN"
    message: str = ""


class RawRow(BaseModel):
    """解析器产出的归一化行（尚未落库）。"""

    source_row_no: int = 0
    occurred_at: str = ""
    occurred_ts: int = 0
    occurred_date: str = ""
    amount_cent: int = 0
    direction: str = Direction.EXPENSE.value
    merchant: str = ""
    title: str = ""
    source: str = ""
    payment_method: str = ""
    raw_serial_no: str | None = None
    category: str = DEFAULT_CATEGORY
    note: str = ""
    raw_payload: dict[str, Any] = Field(default_factory=dict)
    original_direction: str = ""
    original_amount_signed: str = ""
    occurred_at_raw: str = ""


class ParseResult(BaseModel):
    """单个文件的解析结果。"""

    source: str = ""
    rows: list[RawRow] = Field(default_factory=list)
    warnings: list[ParseWarning] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# 4. 导入契约
# ---------------------------------------------------------------------------
class ImportFileResult(BaseModel):
    """逐文件导入结果：成功 / 跳过 / 失败 + 原因。"""

    file_name: str = ""
    status: str = "success"
    code: int = 0
    message: str = ""
    import_id: int | None = None
    total_rows: int = 0
    inserted_rows: int = 0
    skipped_rows: int = 0
    failed_rows: int = 0
    failures: list[dict[str, Any]] = Field(default_factory=list)
    duplicate_groups_created: int = 0


class ImportBatchResult(BaseModel):
    """多文件批次汇总。"""

    files: list[ImportFileResult] = Field(default_factory=list)
    total_files: int = 0
    success_files: int = 0
    skipped_files: int = 0
    failed_files: int = 0
    inserted_rows: int = 0
    skipped_rows: int = 0
    failed_rows: int = 0
    duplicate_groups_created: int = 0


class ImportOut(BaseModel):
    """导入历史条目。"""

    id: int = 0
    channel: str = ImportChannel.FILE.value
    source_hint: str | None = None
    file_name: str = ""
    file_hash: str = ""
    file_size: int = 0
    status: str = ImportStatus.SUCCESS.value
    total_rows: int = 0
    inserted_rows: int = 0
    skipped_rows: int = 0
    failed_rows: int = 0
    error_detail: list[dict[str, Any]] = Field(default_factory=list)
    triggered_by: str = "manual"
    started_at: str | None = None
    finished_at: str | None = None
    created_at: str = ""
    is_revoked: int = 0

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "ImportOut":
        """从数据库行构造，解析 error_detail JSON。"""
        import json

        payload = dict(row)
        try:
            detail = json.loads(str(payload.get("error_detail") or "[]"))
            payload["error_detail"] = detail if isinstance(detail, list) else []
        except (json.JSONDecodeError, TypeError):
            payload["error_detail"] = []
        return cls(**payload)


class RevokeResult(BaseModel):
    """回滚导入结果。"""

    import_id: int = 0
    affected_rows: int = 0
    message: str = ""


# ---------------------------------------------------------------------------
# 5. 交易明细契约
# ---------------------------------------------------------------------------
class TransactionOut(BaseModel):
    """统一账单模型对外形态（12 字段，amount 为元字符串 2 位小数）。"""

    id: int = 0
    occurred_at: str = ""
    amount: str = "0.00"
    direction: str = Direction.EXPENSE.value
    merchant: str = ""
    title: str = ""
    source: str = ""
    # 界面展示用来源：银行侧带支付宝/财付通前缀的渠道镜像归到支付宝/微信；空则等同 source。
    # 只读计算列，绝不回写 transactions.source（导入幂等键）。
    source_display: str = ""
    payment_method: str = ""
    raw_serial_no: str | None = None
    category: str = DEFAULT_CATEGORY
    note: str = ""
    raw_ref: int = 0
    duplicate_group_id: int | None = None
    category_manual: int = 0
    is_deleted: int = 0
    is_revoked: int = 0

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "TransactionOut":
        """从数据库行构造：amount_cent -> amount 元字符串。"""
        cents = int(row.get("amount_cent") or 0)
        amount = (Decimal(cents) / Decimal(100)).quantize(Decimal("0.01"))
        return cls(
            id=int(row.get("id") or 0),
            occurred_at=str(row.get("occurred_at") or ""),
            amount=f"{amount:.2f}",
            direction=str(row.get("direction") or Direction.EXPENSE.value),
            merchant=str(row.get("merchant") or ""),
            title=str(row.get("title") or ""),
            source=str(row.get("source") or ""),
            source_display=str(row.get("source_display") or row.get("source") or ""),
            payment_method=str(row.get("payment_method") or ""),
            raw_serial_no=row.get("raw_serial_no"),
            category=str(row.get("category") or DEFAULT_CATEGORY),
            note=str(row.get("note") or ""),
            raw_ref=int(row.get("raw_id") or 0),
            duplicate_group_id=row.get("duplicate_group_id"),
            category_manual=int(row.get("category_manual") or 0),
            is_deleted=int(row.get("is_deleted") or 0),
            is_revoked=int(row.get("is_revoked") or 0),
        )


class RawTransactionOut(BaseModel):
    """原始保真行。"""

    id: int = 0
    import_id: int = 0
    source: str = ""
    source_row_no: int = 0
    raw_serial_no: str | None = None
    occurred_at_raw: str = ""
    original_amount_signed: str = ""
    original_direction: str = ""
    raw_payload: dict[str, Any] = Field(default_factory=dict)
    parse_warning: str = ""
    is_revoked: int = 0


class TransactionPatch(BaseModel):
    """明细行内编辑。"""

    category: str | None = None
    note: str | None = None


class TransactionQuery(BaseModel):
    """明细筛选条件（与 GET /api/transactions 查询参数一致）。"""

    date_from: str | None = None
    date_to: str | None = None
    sources: list[str] = Field(default_factory=list)
    categories: list[str] = Field(default_factory=list)
    directions: list[str] = Field(default_factory=list)
    keyword: str = ""
    amount_min: str | None = None
    amount_max: str | None = None
    merged_only: bool = False
    page: int = 1
    size: int = 50


class PageQuery(BaseModel):
    """通用分页参数。"""

    page: int = Field(default=1, ge=1)
    size: int = Field(default=50, ge=1, le=500)


class PageOut(BaseModel, Generic[T]):
    """分页响应。"""

    items: list[T] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    size: int = 50


# ---------------------------------------------------------------------------
# 6. 重复检测 / 合并审核契约（T03 使用）
# ---------------------------------------------------------------------------
class DuplicateReason(BaseModel):
    """判定理由条目。"""

    key: str = ""
    label: str = ""
    detail: str = ""
    score: float = 0.0


class DuplicateMemberOut(BaseModel):
    """疑似重复组成员。"""

    txn_id: int = 0
    role: str = "member"
    score: float = 0.0
    transaction: TransactionOut | None = None
    raw: RawTransactionOut | None = None


class DuplicateGroupOut(BaseModel):
    """疑似重复组摘要。"""

    id: int = 0
    status: str = GroupStatus.PENDING.value
    score: float = 0.0
    reasons: list[DuplicateReason] = Field(default_factory=list)
    representative_txn_id: int | None = None
    member_count: int = 0
    created_at: str = ""
    updated_at: str = ""
    decided_at: str | None = None


class AuditOut(BaseModel):
    """审计记录。"""

    id: int = 0
    group_id: int = 0
    import_id: int | None = None
    action: str = ""
    actor: str = "user"
    member_ids: list[int] = Field(default_factory=list)
    score: float = 0.0
    before_snapshot: dict[str, Any] = Field(default_factory=dict)
    after_snapshot: dict[str, Any] = Field(default_factory=dict)
    detail: str = ""
    created_at: str = ""


class DuplicateGroupDetail(DuplicateGroupOut):
    """疑似重复组详情（含并排成员与审计）。"""

    members: list[DuplicateMemberOut] = Field(default_factory=list)
    audits: list[AuditOut] = Field(default_factory=list)


class ScanRequest(BaseModel):
    """重复检测扫描请求。``mode`` 为 §3.7.4 的 REST 参数别名。"""

    scope: str = "incremental"
    mode: str = ""
    txn_ids: list[int] = Field(default_factory=list)


class ScanResult(BaseModel):
    """重复检测结果。"""

    scanned: int = 0
    candidates: int = 0
    new_groups: int = 0
    skipped: str = ""
    scanned_pairs: int = 0
    auto_merged: int = 0


class MergeRequest(BaseModel):
    """确认合并请求。"""

    representative_txn_id: int | None = None
    confirm: bool = False
    note: str = ""


class DecideRequest(BaseModel):
    """拆分 / 忽略请求。"""

    action: str = "split"
    permanent: bool = False
    note: str = ""


class AutoMergeRequest(BaseModel):
    """自动合并请求：``group_ids`` 为空表示全部 pending 组；``dry_run`` 只判定不落库。"""

    group_ids: list[int] | None = None
    dry_run: bool = False


class UndoResult(BaseModel):
    """撤销结果（``verified`` 为按快照逐字段校验结论）。"""

    group_id: int = 0
    restored_members: int = 0
    status: str = GroupStatus.UNDONE.value
    verified: bool = False
    audit_id: int = 0


# ---------------------------------------------------------------------------
# 7. 统计 / 导出契约（T04 使用）
# ---------------------------------------------------------------------------
class StatsOverview(BaseModel):
    """看板指标卡。"""

    total_income: str = "0.00"
    total_expense: str = "0.00"
    net_amount: str = "0.00"
    txn_count: int = 0
    merged_saved_count: int = 0
    stat_caliber_text: str = ""


class MonthlyPoint(BaseModel):
    """月度趋势点。"""

    month: str = ""
    income: str = "0.00"
    expense: str = "0.00"
    net: str = "0.00"


class CategorySlice(BaseModel):
    """分类占比切片。"""

    category: str = ""
    amount: str = "0.00"
    count: int = 0
    ratio: float = 0.0
    direction: str = Direction.EXPENSE.value


class SourceSlice(BaseModel):
    """来源渠道占比切片。"""

    source: str = ""
    amount: str = "0.00"
    count: int = 0
    ratio: float = 0.0


class MerchantTop(BaseModel):
    """Top 商户。"""

    merchant: str = ""
    amount: str = "0.00"
    count: int = 0


class CalendarDay(BaseModel):
    """月历中的单日聚合（金额单位：元，均为 2 位小数字符串）。

    ``net`` 为收入减支出，可为负数；``txn_count`` 只计有效收支笔数，
    与 ``StatsOverview.txn_count`` 口径一致（neutral 已由视图排除）。
    """

    date: str = ""
    expense: str = "0.00"
    income: str = "0.00"
    net: str = "0.00"
    txn_count: int = 0
    expense_count: int = 0
    income_count: int = 0


class CalendarOut(BaseModel):
    """月历看板：整月边界 + 有交易的日期聚合 + 月度汇总。

    ``days`` **只含有交易的日子**，前端按自然日补齐空白格；
    ``start_date`` / ``end_date`` 是所请求月份的真实首尾日（含闰年 2 月 29 日）。
    """

    month: str = ""
    start_date: str = ""
    end_date: str = ""
    days: list[CalendarDay] = Field(default_factory=list)
    total_expense: str = "0.00"
    total_income: str = "0.00"
    txn_count: int = 0
    active_days: int = 0
    peak_date: str = ""
    peak_expense: str = "0.00"


# ---------------------------------------------------------------------------
# 8. 邮箱 / OCR 契约（T05 使用）
# ---------------------------------------------------------------------------
class MailConfigOut(BaseModel):
    """邮箱配置（密文不明文回显）。"""

    id: int = 1
    enabled: bool = False
    host: str = ""
    port: int = 993
    username: str = ""
    secret_configured: bool = False
    folder: str = "INBOX"
    use_ssl: bool = True
    mark_as_read: bool = False
    interval_minutes: int = 30
    last_pull_at: str | None = None


class MailConfigIn(BaseModel):
    """邮箱配置写入。"""

    enabled: bool = False
    host: str = ""
    port: int = 993
    username: str = ""
    password: str = ""
    folder: str = "INBOX"
    use_ssl: bool = True
    mark_as_read: bool = False
    interval_minutes: int = 30


class MailRuleIn(BaseModel):
    """邮件筛选规则写入。"""

    name: str = ""
    sender_pattern: str = ""
    subject_pattern: str = ""
    source_hint: str | None = None
    enabled: bool = True
    priority: int = 100


class MailRuleOut(MailRuleIn):
    """邮件筛选规则输出。"""

    id: int = 0
    created_at: str = ""


class MailLogOut(BaseModel):
    """拉取日志。"""

    id: int = 0
    started_at: str = ""
    finished_at: str | None = None
    status: str = "running"
    mails_scanned: int = 0
    files_found: int = 0
    files_imported: int = 0
    message: str = ""
    detail: list[dict[str, Any]] = Field(default_factory=list)


class MailPullResult(BaseModel):
    """立即拉取结果。"""

    mail_log_id: int = 0
    files_found: int = 0
    files_imported: int = 0
    message: str = ""


class TestConnectionResult(BaseModel):
    """测试连接结果。"""

    success: bool = False
    message: str = ""


class OcrProviderOut(BaseModel):
    """OCR 引擎信息。"""

    available: bool = False
    providers: list[str] = Field(default_factory=list)
    timeout_seconds: int = 10


class OcrJobOut(BaseModel):
    """OCR 任务状态。"""

    id: int = 0
    file_name: str = ""
    provider: str = "rapidocr"
    status: str = "pending"
    candidate_count: int = 0
    message: str = ""
    created_at: str = ""
    finished_at: str | None = None


class OcrCandidateOut(BaseModel):
    """OCR 候选行。"""

    id: int = 0
    job_id: int = 0
    row_no: int = 0
    occurred_at: str = ""
    amount: str = "0.00"
    direction: str = Direction.EXPENSE.value
    merchant: str = ""
    title: str = ""
    category: str = DEFAULT_CATEGORY
    note: str = ""
    confidence: float = 0.0
    row_status: str = "pending"


class OcrCandidatePatch(BaseModel):
    """OCR 候选行校对。"""

    occurred_at: str | None = None
    amount: str | None = None
    direction: str | None = None
    merchant: str | None = None
    title: str | None = None
    category: str | None = None
    note: str | None = None
    row_status: str | None = None


class OcrCommitRequest(BaseModel):
    """OCR 候选校对后确认入账。"""

    candidate_ids: list[int] = Field(default_factory=list)
    discard_others: bool = True


# ---------------------------------------------------------------------------
# 9. 配置 / 分类规则 / 元数据契约（T02 落地）
# ---------------------------------------------------------------------------
class SettingsOut(BaseModel):
    """系统设置输出。"""

    time_window_days: int = 3
    similarity_threshold: float = 0.75
    weights: dict[str, float] = Field(default_factory=lambda: {
        "w_amount": 0.30,
        "w_time": 0.15,
        "w_text": 0.30,
        "w_cross": 0.20,
        "w_method": 0.05,
    })
    same_source_penalty: float = 0.85
    timezone: str = "Asia/Shanghai"
    currency: str = "CNY"
    stat_caliber_text: str = ""
    ocr_provider: str = "rapidocr"
    ocr_timeout_seconds: int = 10
    ocr_unload_after_seconds: int = 300
    mail_pull_interval_minutes: int = 30
    zip_auto_crack: bool = True
    pdf_auto_crack: bool = True
    pdf_crack_max_seconds: int = 300
    auto_merge_same_store: bool = True

    @classmethod
    def from_mapping(cls, values: dict[str, Any]) -> "SettingsOut":
        """从 get_settings() 结果构造，忽略未知键。"""
        allowed = set(cls.model_fields.keys())
        return cls(**{key: value for key, value in values.items() if key in allowed})


class SettingsIn(BaseModel):
    """系统设置写入（仅提交需要修改的字段）。"""

    time_window_days: int | None = Field(default=None, ge=0, le=90)
    similarity_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    weights: dict[str, float] | None = None
    same_source_penalty: float | None = Field(default=None, ge=0.0, le=1.0)
    timezone: str | None = None
    currency: str | None = None
    stat_caliber_text: str | None = None
    ocr_provider: str | None = None
    ocr_timeout_seconds: int | None = Field(default=None, ge=1, le=300)
    ocr_unload_after_seconds: int | None = Field(default=None, ge=0, le=3600)
    mail_pull_interval_minutes: int | None = Field(default=None, ge=1, le=10080)
    zip_auto_crack: bool | None = None
    pdf_auto_crack: bool | None = None
    pdf_crack_max_seconds: int | None = Field(default=None, ge=30, le=1800)
    auto_merge_same_store: bool | None = None


class CategoryRuleIn(BaseModel):
    """分类规则写入。"""

    keyword: str = Field(default="", min_length=1)
    category: str = DEFAULT_CATEGORY
    priority: int = 100
    enabled: bool = True


class CategoryRuleOut(CategoryRuleIn):
    """分类规则输出。"""

    id: int = 0
    source: str = "user"
    hit_count: int = 0
    created_at: str = ""
    updated_at: str = ""


class CategoryRulePreview(BaseModel):
    """分类规则命中预览。"""

    keyword: str = ""
    category: str = DEFAULT_CATEGORY
    matched_count: int = 0
    samples: list[dict[str, Any]] = Field(default_factory=list)


class SecretIn(BaseModel):
    """凭据写入。"""

    key: str = Field(default="", min_length=1)
    value: str = ""


class SecretOut(BaseModel):
    """凭据输出（不明文回显）。"""

    key: str = ""
    configured: bool = False
    updated_at: str = ""


class MetaEnumsOut(BaseModel):
    """元数据枚举输出。"""

    sources: list[str] = Field(default_factory=list)
    directions: list[str] = Field(default_factory=list)
    categories: list[str] = Field(default_factory=list)
    group_statuses: list[str] = Field(default_factory=list)
    import_statuses: list[str] = Field(default_factory=list)
    import_channels: list[str] = Field(default_factory=list)
    audit_actions: list[str] = Field(default_factory=list)
    default_category: str = DEFAULT_CATEGORY
    error_codes: dict[str, int] = Field(default_factory=dict)
    error_labels: dict[str, str] = Field(default_factory=dict)
    stat_caliber_text: str = ""


class HealthOut(BaseModel):
    """健康检查输出。"""

    status: str = "ok"
    version: str = "1.0.0"
    storage_path: str = ""
    ocr_available: bool = False
    mail_configured: bool = False
    access_required: bool = False
    schema_version: int = 1
    frontend_available: bool = False
    timezone: str = "Asia/Shanghai"


# ---------------------------------------------------------------------------
# 10. 账户与安全契约（增量：访问口令状态 / 修改请求 / 临时试连）
# ---------------------------------------------------------------------------
class AccessConfigOut(BaseModel):
    """访问口令状态；绝不含 hash / salt / 明文，``locked`` 恒为 False。"""

    enabled: bool = False
    source: Literal["none", "seed_from_env", "ui", "maintenance"] = "none"
    locked: bool = False
    updated_at: str | None = None


class AccessConfigIn(BaseModel):
    """修改口令请求体。``enabled=true`` 时 ``current_token`` 必填；首次设置时忽略。"""

    current_token: str | None = None
    new_token: str = Field(default="", max_length=256)
    confirm_new_token: str = Field(default="", max_length=256)


class MailTestConfigIn(BaseModel):
    """测试连接临时配置：仅本次请求内存使用。

    不落库、不记日志、不写 ``mail_config``、不触发 ``reload_scheduler``；
    ``password`` 为空串表示沿用已保存密文的解密值。
    """

    host: str = ""
    port: int = 993
    username: str = ""
    password: str = ""
    folder: str = "INBOX"
    use_ssl: bool = True
