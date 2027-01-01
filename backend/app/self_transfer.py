"""本人（自有）账户互转识别与历史数据修复。

背景一：中国银行流水里「对方账户名 == 持卡人姓名」的行，语义是钱在自己名下的
银行账户之间搬动。负数（转出）早已按资金搬移归 ``neutral``，但**正数（从自己
另一个账户转入）**在银行符号口径下被一律记成 ``income/收入``，把自家互转抬成
了收入。

背景二：**支付账户提现回卡**——从本人支付宝 / 微信钱包提现到银行卡，中行流水
里是正数、对方账户名可能是钱包渠道本身（``支付宝`` / ``财付通``）或带「提现」
的摘要（「支付宝余额提现」「网上快捷提现」），旧口径同样算成了收入。

* **新导入**：:func:`app.parsers.builtin._normalize_boc_pdf_rows` 在解析阶段给
  银行账户互转的摘要打上「本人账户互转」标记；:func:`app.parsers.common._bank_statement_direction`
  对带标记的行以及支付账户提现行（:func:`app.parsers.common.is_wallet_withdrawal`）
  无论正负都归 ``neutral/转账``（不计入收入、支出与占比，也不参与重复检测）。
* **历史数据**：早先版本已入库的上述两类行仍是 ``direction='income'``。应用启动时
  运行一次 :func:`repair_legacy_self_transfers`：从已带标记的行与 ``uploads`` 目录里
  的中行 PDF 首页推断持卡人姓名，把对应中行收入行改判为 ``neutral/转账``，并写审计。
  支付账户提现回卡不依赖持卡人姓名，即使 PDF 读不出也能修。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Iterable, Sequence

from app import config
from app.db import Repository
from app.parsers.builtin import _boc_holder_name, mark_self_transfer_title
from app.parsers.common import (
    REFUND_KEYWORDS,
    SELF_TRANSFER_MARKER,
    is_wallet_withdrawal,
)
from app.schemas import Category, Direction

LOGGER: logging.Logger = logging.getLogger("bill_analyzer.self_transfer")

# settings 表一次性修复标记（完成后不再重复扫描 uploads）。
# * v1 在「识别不到持卡人姓名」时也会置标，导致之后永远不再重试；
# * v2 修复了置标条件，但还不会处理「支付账户提现回卡」的正数收入行；
# * v3 增加支付账户提现回卡的历史改判，老库需要再跑一次。
REPAIR_FLAG: str = "self_transfer_repair_v3"


def _holder_names_from_transactions(repo: Repository) -> set[str]:
    """从已带「本人账户互转」标记的中行行反推持卡人姓名（标记行的对方账户名）。"""
    rows = repo.query(
        "SELECT DISTINCT merchant FROM transactions "
        "WHERE source = 'boc' AND title LIKE ? AND merchant <> ''",
        (f"%{SELF_TRANSFER_MARKER}%",),
    )
    return {str(row["merchant"]).strip() for row in rows if str(row["merchant"]).strip()}


def _pdf_passwords(repo: Repository) -> list[str]:
    """取密码本里的 PDF 候选口令（用于打开加密的中行流水 PDF）。"""
    try:
        from app.channels import SecretBook, resolve_passwords

        book = SecretBook(repo)
        return [str(value) for value in resolve_passwords("pdf", "", book) if str(value)]
    except Exception as exc:  # 密码本不可用不阻断修复
        LOGGER.debug("读取 PDF 候选口令失败（忽略）：%s", exc)
        return []


def _holder_names_from_uploads(
    root: Path, pdf_passwords: Sequence[str] = ()
) -> set[str]:
    """扫描 uploads 下的 PDF，读出中行流水首页的「客户姓名」。"""
    names: set[str] = set()
    if not root.is_dir():
        return names
    for pdf in sorted(root.rglob("*.pdf")):
        try:
            found = _boc_holder_name(pdf)
            if not found:
                for password in pdf_passwords:
                    found = _boc_holder_name(pdf, password)
                    if found:
                        break
            if found:
                names.add(found.strip())
        except Exception as exc:  # 单个 PDF 损坏 / 缺依赖不影响其它文件
            LOGGER.debug("读取 PDF 持卡人姓名失败 %s：%s", pdf, exc)
    return names


def _raw_type_text(raw_payload: Any) -> str:
    """从 ``raw_transactions.raw_payload`` 取交易类型/名称（老数据的载荷可能为空）。"""
    try:
        payload = json.loads(str(raw_payload or "{}"))
    except (TypeError, ValueError):
        return ""
    if not isinstance(payload, dict):
        return ""
    fields = payload.get("fields")
    if isinstance(fields, dict) and fields.get("type"):
        return str(fields["type"])
    columns = payload.get("columns")
    if isinstance(columns, dict):
        return str(columns.get("交易名称") or "")
    return ""


def reclassify_self_transfers(repo: Repository, holder_names: Iterable[str]) -> int:
    """把中行历史收入行里的「本人名下资金搬移」改判为 ``neutral/转账``，返回改判条数。

    两类命中（均限 ``source='boc'``、``direction='income'``、未删除未撤销、非退款、
    且不在 pending/merged 重复组里——避免把合并组的代表行变成中性导致整组从有效
    视图消失）：

    1. **本人银行账户互转**：``merchant`` 命中持卡人姓名，摘要追加「本人账户互转」标记；
    2. **支付账户提现回卡**：:func:`is_wallet_withdrawal` 命中（对方是支付宝 / 财付通 /
       微信等钱包渠道本身，或摘要 / 交易名称带「提现」）——本人支付宝 / 微信钱包
       提现到本人银行卡，摘要保持原样。

    ``holder_names`` 允许为空：推断不出持卡人时第 2 类仍能照常修复。幂等。
    """
    names = {str(name).strip() for name in holder_names if str(name).strip()}
    rows = repo.query(
        "SELECT t.id, t.import_id, t.direction, t.merchant, t.title, t.category, "
        "r.raw_payload AS raw_payload "
        "FROM transactions t LEFT JOIN raw_transactions r ON r.id = t.raw_id "
        "WHERE t.source = 'boc' AND t.direction = ? AND t.is_deleted = 0 AND t.is_revoked = 0",
        (Direction.INCOME.value,),
    )
    candidates: list[tuple[Any, str]] = []
    for row in rows:
        merchant = str(row["merchant"] or "")
        title = str(row["title"] or "")
        type_text = _raw_type_text(row["raw_payload"])
        if merchant in names:
            kind = "self"
        elif is_wallet_withdrawal(merchant, type_text, title):
            kind = "withdrawal"
        else:
            continue
        blob = f"{merchant} {title} {type_text}"
        if str(row["category"]) == Category.REFUND.value:
            continue
        if any(keyword in blob for keyword in REFUND_KEYWORDS):
            continue
        in_group = repo.scalar(
            "SELECT 1 FROM duplicate_group_members m JOIN duplicate_groups g ON g.id = m.group_id "
            "WHERE m.txn_id = ? AND g.status IN ('pending', 'merged') LIMIT 1",
            (int(row["id"]),),
            default=0,
        )
        if in_group:
            continue
        candidates.append((row, kind))
    if not candidates:
        return 0

    stamp = config.now_iso()
    updated = 0
    target_category = Category.TRANSFER.value
    with repo.transaction() as connection:
        for row, kind in candidates:
            txn_id = int(row["id"])
            if kind == "self":
                new_title = mark_self_transfer_title(str(row["title"]), str(row["merchant"]))
                detail = "本人账户互转：正数转入改判 neutral/转账（不计收入）"
            else:
                new_title = str(row["title"])
                detail = "支付账户提现回卡：收入改判 neutral/转账（不计收入）"
            before = {
                "direction": str(row["direction"]),
                "category": str(row["category"]),
                "title": str(row["title"]),
                "merchant": str(row["merchant"]),
            }
            after = {
                "direction": Direction.NEUTRAL.value,
                "category": target_category,
                "title": new_title,
                "merchant": str(row["merchant"]),
            }
            connection.execute(
                "UPDATE transactions SET direction = ?, category = ?, title = ?, updated_at = ? "
                "WHERE id = ?",
                (Direction.NEUTRAL.value, target_category, new_title, stamp, txn_id),
            )
            connection.execute(
                "INSERT INTO merge_audits (group_id, import_id, action, actor, member_ids, score, "
                "before_snapshot, after_snapshot, detail, created_at) "
                "VALUES (0, ?, 'edit', 'system', ?, 0, ?, ?, ?, ?)",
                (
                    row["import_id"],
                    json.dumps([txn_id], ensure_ascii=False),
                    json.dumps(before, ensure_ascii=False, default=str),
                    json.dumps(after, ensure_ascii=False, default=str),
                    detail,
                    stamp,
                ),
            )
            updated += 1
    return updated


def _mark_done(repository: Repository) -> None:
    """落一次性修复标记（调用方保证修复确实已完成或无需修复）。"""
    with repository.transaction() as connection:
        config.save_settings({REPAIR_FLAG: True}, connection)


def repair_legacy_self_transfers(
    repo: Repository | None = None, *, uploads_root: Path | None = None
) -> int:
    """启动时执行一次的历史本人互转 / 支付账户提现修复；已完成过返回 0。

    只有两类情况会落 ``REPAIR_FLAG``：
    * 库里已经没有未删除的中行收入行（无需修复）；
    * 成功推断出持卡人姓名并完成改判（含 0 条命中）。

    推断不出持卡人姓名时**不落标**，打 warning 后下次启动重试——例如首次启动时
    uploads 里的中行 PDF 还没上传/读不出姓名，之后补上传即可自动修复。
    「支付账户提现回卡」不依赖持卡人姓名，此时仍会照常改判。
    """
    owns_repo = repo is None
    repository = repo or Repository()
    try:
        if bool(config.get_setting(REPAIR_FLAG, False)):
            LOGGER.info("历史本人账户互转修复：已完成过（%s），跳过", REPAIR_FLAG)
            return 0
        pending = int(
            repository.scalar(
                "SELECT COUNT(*) FROM transactions "
                "WHERE source = 'boc' AND direction = ? AND is_deleted = 0 AND is_revoked = 0",
                (Direction.INCOME.value,),
                default=0,
            )
            or 0
        )
        if pending == 0:
            LOGGER.info("历史本人账户互转修复：库中已无待复查的中行收入行，无需修复")
            _mark_done(repository)
            return 0
        names = _holder_names_from_transactions(repository)
        root = Path(uploads_root) if uploads_root is not None else config.uploads_dir()
        names |= _holder_names_from_uploads(root, _pdf_passwords(repository))
        updated = reclassify_self_transfers(repository, names)
        if not names:
            LOGGER.warning(
                "历史本人账户互转修复：待复查中行收入 %s 笔，未能从历史标记行或 uploads 的"
                "中行 PDF 推断出持卡人姓名；本次已改判 %s 笔（支付账户提现回卡），"
                "本人银行互转待下次启动重试",
                pending,
                updated,
            )
            return updated
        _mark_done(repository)
        LOGGER.info(
            "历史本人账户互转修复：持卡人=%s，待复查 %s 笔，改判 %s 笔中行收入为 neutral/转账"
            "（本人互转 + 支付账户提现回卡）",
            "、".join(sorted(names)),
            pending,
            updated,
        )
        return updated
    finally:
        if owns_repo:
            repository.close()
