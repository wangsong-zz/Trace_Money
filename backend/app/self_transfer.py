"""本人（自有）银行账户互转识别与历史数据修复。

背景：中国银行流水里「对方账户名 == 持卡人姓名」的行，语义是钱在自己名下的
银行账户之间搬动。负数（转出）早已按资金搬移归 ``neutral``，但**正数（从自己
另一个账户转入）**在银行符号口径下被一律记成 ``income/收入``，把自家互转抬成
了收入。

* **新导入**：:func:`app.parsers.builtin._normalize_boc_pdf_rows` 在解析阶段给
  这类行的摘要打上「本人账户互转」标记，:func:`app.parsers.common._bank_statement_direction`
  据此把**正负双向**都归 ``neutral/转账``（不计入收入、支出与占比，也不参与重复检测）。
* **历史数据**：早先版本已入库的本人互转仍是 ``direction='income'``。应用启动时
  运行一次 :func:`repair_legacy_self_transfers`：从已带标记的行与 ``uploads`` 目录里
  的中行 PDF 首页推断持卡人姓名，把对应中行收入行改判为 ``neutral/转账``，并写审计。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Iterable, Sequence

from app import config
from app.db import Repository
from app.parsers.builtin import _boc_holder_name, mark_self_transfer_title
from app.parsers.common import REFUND_KEYWORDS, SELF_TRANSFER_MARKER
from app.schemas import Category, Direction

LOGGER: logging.Logger = logging.getLogger("bill_analyzer.self_transfer")

# settings 表一次性修复标记（完成后不再重复扫描 uploads）。
# v2：v1 在「识别不到持卡人姓名」时也会置标，导致之后永远不再重试；升级版本号让
# 老库重跑一次，并在新逻辑里只在真正完成后才落标。
REPAIR_FLAG: str = "self_transfer_repair_v2"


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


def reclassify_self_transfers(repo: Repository, holder_names: Iterable[str]) -> int:
    """把中行「本人账户互转」的收入行改判为 ``neutral/转账``，返回改判条数。

    仅处理：``source='boc'``、``direction='income'``、未删除未撤销、
    ``merchant`` 命中持卡人姓名、非退款、且不在 pending/merged 重复组里
    （避免把合并组的代表行变成中性导致整组从有效视图消失）。幂等。
    """
    names = sorted({str(name).strip() for name in holder_names if str(name).strip()})
    if not names:
        return 0
    placeholders = ",".join("?" for _ in names)
    rows = repo.query(
        "SELECT id, import_id, direction, merchant, title, category FROM transactions "
        f"WHERE source = 'boc' AND direction = ? AND is_deleted = 0 AND is_revoked = 0 "
        f"AND merchant IN ({placeholders})",
        [Direction.INCOME.value, *names],
    )
    candidates: list[dict[str, Any]] = []
    for row in rows:
        blob = f"{row['merchant']} {row['title']}"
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
        candidates.append(row)
    if not candidates:
        return 0

    stamp = config.now_iso()
    updated = 0
    target_category = Category.TRANSFER.value
    with repo.transaction() as connection:
        for row in candidates:
            txn_id = int(row["id"])
            new_title = mark_self_transfer_title(str(row["title"]), str(row["merchant"]))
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
                    "本人账户互转：正数转入改判 neutral/转账（不计收入）",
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
    """启动时执行一次的历史本人互转修复；已完成过返回 0。

    只有两类情况会落 ``REPAIR_FLAG``：
    * 库里已经没有未删除的中行收入行（无需修复）；
    * 成功推断出持卡人姓名并完成改判（含 0 条命中）。

    推断不出持卡人姓名时**不落标**，打 warning 后下次启动重试——例如首次启动时
    uploads 里的中行 PDF 还没上传/读不出姓名，之后补上传即可自动修复。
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
        if not names:
            LOGGER.warning(
                "历史本人账户互转修复：待复查中行收入 %s 笔，但未能从历史标记行或 uploads 的"
                "中行 PDF 推断出持卡人姓名，本次跳过（下次启动重试）",
                pending,
            )
            return 0
        updated = reclassify_self_transfers(repository, names)
        _mark_done(repository)
        LOGGER.info(
            "历史本人账户互转修复：持卡人=%s，待复查 %s 笔，改判 %s 笔中行收入为 neutral/转账",
            "、".join(sorted(names)),
            pending,
            updated,
        )
        return updated
    finally:
        if owns_repo:
            repository.close()
