"""SQLite 数据访问层：15 张表 DDL、索引、约束、有效交易视图与迁移框架。

设计约束：
* ``WAL`` + ``foreign_keys=ON`` + ``sqlite3.Row``；
* 金额以整数分 ``amount_cent`` 存储，时间以 ``occurred_ts``（epoch 秒）与
  ``occurred_date``（YYYY-MM-DD）双列存储，便于范围扫描；
* 合并只改组状态与成员关系，**绝不物理删除原始行、绝不写交易行**；
* 所有看板 / 明细 / 导出唯一走 :data:`v_effective_transactions` 视图，
  口径由 ``duplicate_groups.status + duplicate_group_members`` 驱动（NOT EXISTS）。
"""

from __future__ import annotations

import logging
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence

from app import config

LOGGER: logging.Logger = logging.getLogger("bill_analyzer.db")

SCHEMA_VERSION: int = 3

TABLE_NAMES: tuple[str, ...] = (
    "imports",
    "raw_transactions",
    "transactions",
    "duplicate_groups",
    "duplicate_group_members",
    "duplicate_suppressions",
    "merge_audits",
    "mail_config",
    "mail_rules",
    "mail_logs",
    "category_rules",
    "settings",
    "secrets",
    "ocr_jobs",
    "ocr_candidates",
)

VIEW_NAMES: tuple[str, ...] = ("v_effective_transactions",)

_DIRECTION_VALUES: str = "'expense','income','neutral'"
# 来源取值**不再写进 DDL 的 CHECK**：和 category 一样是会持续扩充的业务枚举
# （v3 新增中国银行 boc，v4 可能加工行 / 建行）。校验统一由 schemas.SOURCE_VALUES
# 在 API 层做；库层只留 NOT NULL + DEFAULT，新增来源不必再重建表。
# 本常量仅作为"历史取值清单"的单一来源保留（迁移说明与夹具/测试构造旧库时引用）。
_SOURCE_VALUES: str = "'wechat','alipay','cmb','boc','ocr','manual'"
_IMPORT_STATUS_VALUES: str = "'pending','parsing','success','partial','failed','revoked'"
_IMPORT_CHANNEL_VALUES: str = "'file','mail','ocr','manual'"
_GROUP_STATUS_VALUES: str = "'pending','merged','split','ignored','undone'"
# 分类取值不再写进 DDL 的 CHECK：SQLite 改 CHECK 必须重建表，而分类是会持续扩充的
# 业务枚举（v2 就新增了加油/数码/生活服务/人情往来）。校验统一由 schemas.CATEGORY_VALUES
# 在 API 层做，库层只留 NOT NULL + DEFAULT。
_AUDIT_ACTION_VALUES: str = (
    "'detect','merge','split','ignore','unignore','undo','revoke_import','edit','delete'"
)

DDL: str = f"""
-- ---------------------------------------------------------------------------
-- 1. 导入批次
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS imports (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    channel         TEXT    NOT NULL CHECK (channel IN ({_IMPORT_CHANNEL_VALUES})),
    source_hint     TEXT,
    file_name       TEXT    NOT NULL,
    file_hash       TEXT    NOT NULL,
    file_size       INTEGER NOT NULL DEFAULT 0,
    status          TEXT    NOT NULL DEFAULT 'pending' CHECK (status IN ({_IMPORT_STATUS_VALUES})),
    total_rows      INTEGER NOT NULL DEFAULT 0,
    inserted_rows   INTEGER NOT NULL DEFAULT 0,
    skipped_rows    INTEGER NOT NULL DEFAULT 0,
    failed_rows     INTEGER NOT NULL DEFAULT 0,
    error_detail    TEXT    NOT NULL DEFAULT '[]',
    triggered_by    TEXT    NOT NULL DEFAULT 'manual'
                            CHECK (triggered_by IN ('manual','schedule','ocr_commit')),
    started_at      TEXT,
    finished_at     TEXT,
    created_at      TEXT    NOT NULL,
    is_revoked      INTEGER NOT NULL DEFAULT 0,
    attempt         INTEGER NOT NULL DEFAULT 0
);

-- ---------------------------------------------------------------------------
-- 2. 原始行（保真，永不物理删除）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS raw_transactions (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    import_id              INTEGER NOT NULL REFERENCES imports(id),
    source                 TEXT    NOT NULL,
    source_row_no          INTEGER NOT NULL,
    file_hash              TEXT    NOT NULL DEFAULT '',
    raw_serial_no          TEXT,
    occurred_at_raw        TEXT    NOT NULL DEFAULT '',
    original_amount_signed TEXT    NOT NULL DEFAULT '',
    original_direction     TEXT    NOT NULL DEFAULT '',
    raw_payload            TEXT    NOT NULL DEFAULT '{{}}',
    parse_warning          TEXT    NOT NULL DEFAULT '',
    created_at             TEXT    NOT NULL,
    is_revoked             INTEGER NOT NULL DEFAULT 0,
    attempt                INTEGER NOT NULL DEFAULT 0
);

-- ---------------------------------------------------------------------------
-- 3. 归一化交易（统一账单模型落库形态）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS transactions (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    raw_id              INTEGER NOT NULL REFERENCES raw_transactions(id),
    import_id           INTEGER NOT NULL REFERENCES imports(id),
    occurred_at         TEXT    NOT NULL,
    occurred_ts         INTEGER NOT NULL,
    occurred_date       TEXT    NOT NULL,
    amount_cent         INTEGER NOT NULL CHECK (amount_cent >= 0),
    direction           TEXT    NOT NULL CHECK (direction IN ({_DIRECTION_VALUES})),
    merchant            TEXT    NOT NULL DEFAULT '',
    title               TEXT    NOT NULL DEFAULT '',
    source              TEXT    NOT NULL,
    payment_method      TEXT    NOT NULL DEFAULT '',
    raw_serial_no       TEXT,
    category            TEXT    NOT NULL DEFAULT '其他',
    category_manual     INTEGER NOT NULL DEFAULT 0,
    note                TEXT    NOT NULL DEFAULT '',
    duplicate_group_id  INTEGER REFERENCES duplicate_groups(id),
    is_deleted          INTEGER NOT NULL DEFAULT 0,
    is_revoked          INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT    NOT NULL,
    updated_at          TEXT    NOT NULL
);

-- ---------------------------------------------------------------------------
-- 4. 重复检测与人工审核
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS duplicate_groups (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    status                TEXT    NOT NULL DEFAULT 'pending' CHECK (status IN ({_GROUP_STATUS_VALUES})),
    score                 REAL    NOT NULL DEFAULT 0,
    reasons               TEXT    NOT NULL DEFAULT '[]',
    representative_txn_id INTEGER,
    member_count          INTEGER NOT NULL DEFAULT 0,
    created_at            TEXT    NOT NULL,
    updated_at            TEXT    NOT NULL,
    decided_at            TEXT,
    decided_by            TEXT    NOT NULL DEFAULT 'user'
);

CREATE TABLE IF NOT EXISTS duplicate_group_members (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id    INTEGER NOT NULL REFERENCES duplicate_groups(id),
    txn_id      INTEGER NOT NULL REFERENCES transactions(id),
    role        TEXT    NOT NULL DEFAULT 'member' CHECK (role IN ('representative','member')),
    score       REAL    NOT NULL DEFAULT 0,
    created_at  TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS duplicate_suppressions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    txn_id_a    INTEGER NOT NULL REFERENCES transactions(id),
    txn_id_b    INTEGER NOT NULL REFERENCES transactions(id),
    reason      TEXT    NOT NULL DEFAULT '',
    created_at  TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS merge_audits (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id      INTEGER NOT NULL DEFAULT 0,
    import_id     INTEGER,
    action        TEXT    NOT NULL CHECK (action IN ({_AUDIT_ACTION_VALUES})),
    actor         TEXT    NOT NULL DEFAULT 'user',
    member_ids    TEXT    NOT NULL DEFAULT '[]',
    score         REAL    NOT NULL DEFAULT 0,
    before_snapshot TEXT  NOT NULL DEFAULT '{{}}',
    after_snapshot  TEXT  NOT NULL DEFAULT '{{}}',
    detail        TEXT    NOT NULL DEFAULT '',
    created_at    TEXT    NOT NULL
);

-- ---------------------------------------------------------------------------
-- 5. 邮箱自动导入（T05 使用）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS mail_config (
    id                  INTEGER PRIMARY KEY CHECK (id = 1),
    enabled             INTEGER NOT NULL DEFAULT 0,
    host                TEXT    NOT NULL DEFAULT '',
    port                INTEGER NOT NULL DEFAULT 993,
    username            TEXT    NOT NULL DEFAULT '',
    secret_cipher       TEXT    NOT NULL DEFAULT '',
    folder              TEXT    NOT NULL DEFAULT 'INBOX',
    use_ssl             INTEGER NOT NULL DEFAULT 1,
    mark_as_read        INTEGER NOT NULL DEFAULT 0,
    interval_minutes    INTEGER NOT NULL DEFAULT 30,
    last_pull_at        TEXT,
    created_at          TEXT    NOT NULL,
    updated_at          TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS mail_rules (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT    NOT NULL DEFAULT '',
    sender_pattern  TEXT    NOT NULL DEFAULT '',
    subject_pattern TEXT    NOT NULL DEFAULT '',
    source_hint     TEXT,
    enabled         INTEGER NOT NULL DEFAULT 1,
    priority        INTEGER NOT NULL DEFAULT 100,
    created_at      TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS mail_logs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at      TEXT    NOT NULL,
    finished_at     TEXT,
    status          TEXT    NOT NULL DEFAULT 'running' CHECK (status IN ('running','success','partial','failed')),
    mails_scanned   INTEGER NOT NULL DEFAULT 0,
    files_found     INTEGER NOT NULL DEFAULT 0,
    files_imported  INTEGER NOT NULL DEFAULT 0,
    message         TEXT    NOT NULL DEFAULT '',
    detail          TEXT    NOT NULL DEFAULT '[]'
);

-- ---------------------------------------------------------------------------
-- 6. 分类规则 / 系统设置 / 加密凭据
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS category_rules (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    keyword     TEXT    NOT NULL,
    category    TEXT    NOT NULL,
    priority    INTEGER NOT NULL DEFAULT 100,
    enabled     INTEGER NOT NULL DEFAULT 1,
    source      TEXT    NOT NULL DEFAULT 'user',
    hit_count   INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL DEFAULT '',
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS secrets (
    key         TEXT PRIMARY KEY,
    cipher      TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- 7. 本地 OCR（T05 使用）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ocr_jobs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    file_name       TEXT    NOT NULL,
    file_path       TEXT    NOT NULL DEFAULT '',
    provider        TEXT    NOT NULL DEFAULT 'rapidocr',
    status          TEXT    NOT NULL DEFAULT 'pending'
                            CHECK (status IN ('pending','running','success','failed','timeout')),
    candidate_count INTEGER NOT NULL DEFAULT 0,
    message         TEXT    NOT NULL DEFAULT '',
    created_at      TEXT    NOT NULL,
    finished_at     TEXT
);

CREATE TABLE IF NOT EXISTS ocr_candidates (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id          INTEGER NOT NULL REFERENCES ocr_jobs(id),
    row_no          INTEGER NOT NULL,
    occurred_at     TEXT    NOT NULL DEFAULT '',
    amount_cent     INTEGER NOT NULL DEFAULT 0 CHECK (amount_cent >= 0),
    direction       TEXT    NOT NULL DEFAULT 'expense' CHECK (direction IN ({_DIRECTION_VALUES})),
    merchant        TEXT    NOT NULL DEFAULT '',
    title           TEXT    NOT NULL DEFAULT '',
    source          TEXT    NOT NULL DEFAULT 'ocr',
    payment_method  TEXT    NOT NULL DEFAULT '',
    raw_serial_no   TEXT,
    category        TEXT    NOT NULL DEFAULT '其他',
    note            TEXT    NOT NULL DEFAULT '',
    raw_text        TEXT    NOT NULL DEFAULT '',
    confidence      REAL    NOT NULL DEFAULT 0,
    row_status      TEXT    NOT NULL DEFAULT 'pending'
                            CHECK (row_status IN ('pending','edited','committed','discarded')),
    committed_txn_id INTEGER,
    created_at      TEXT    NOT NULL
);

-- ---------------------------------------------------------------------------
-- 索引（含幂等所需的部分唯一索引）
-- ---------------------------------------------------------------------------
CREATE UNIQUE INDEX IF NOT EXISTS uk_imports_file_hash ON imports(file_hash);
CREATE INDEX IF NOT EXISTS idx_imports_status   ON imports(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_imports_channel  ON imports(channel, created_at DESC);

CREATE UNIQUE INDEX IF NOT EXISTS uk_raw_import_row ON raw_transactions(import_id, attempt, source_row_no);
CREATE INDEX IF NOT EXISTS idx_raw_import_id  ON raw_transactions(import_id);
CREATE INDEX IF NOT EXISTS idx_raw_file_hash  ON raw_transactions(file_hash);
CREATE INDEX IF NOT EXISTS idx_raw_serial     ON raw_transactions(raw_serial_no);

-- 部分唯一索引：同一来源 + 原始流水号只能入库一条；已删除/已回滚的行不再占用流水号
CREATE UNIQUE INDEX IF NOT EXISTS uk_txn_serial ON transactions(source, raw_serial_no)
    WHERE raw_serial_no IS NOT NULL AND raw_serial_no <> '' AND is_deleted = 0 AND is_revoked = 0;
CREATE UNIQUE INDEX IF NOT EXISTS uk_txn_raw_id ON transactions(raw_id);
CREATE INDEX IF NOT EXISTS idx_txn_import_id   ON transactions(import_id);
CREATE INDEX IF NOT EXISTS idx_txn_occurred_ts ON transactions(occurred_ts);
CREATE INDEX IF NOT EXISTS idx_txn_occurred_at ON transactions(occurred_at);
CREATE INDEX IF NOT EXISTS idx_txn_date        ON transactions(occurred_date);
CREATE INDEX IF NOT EXISTS idx_txn_direction   ON transactions(direction);
CREATE INDEX IF NOT EXISTS idx_txn_source      ON transactions(source);
CREATE INDEX IF NOT EXISTS idx_txn_category    ON transactions(category);
CREATE INDEX IF NOT EXISTS idx_txn_group       ON transactions(duplicate_group_id);
CREATE INDEX IF NOT EXISTS idx_txn_bucket      ON transactions(amount_cent, occurred_date);

CREATE INDEX IF NOT EXISTS idx_dg_status       ON duplicate_groups(status, score DESC);
CREATE UNIQUE INDEX IF NOT EXISTS uk_dgm_group_txn ON duplicate_group_members(group_id, txn_id);
CREATE INDEX IF NOT EXISTS idx_dgm_txn         ON duplicate_group_members(txn_id);
CREATE UNIQUE INDEX IF NOT EXISTS uk_ds_pair   ON duplicate_suppressions(txn_id_a, txn_id_b);
CREATE INDEX IF NOT EXISTS idx_ma_group        ON merge_audits(group_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_ma_action       ON merge_audits(action, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_ml_started      ON mail_logs(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_cr_priority     ON category_rules(enabled, priority, id);
CREATE INDEX IF NOT EXISTS idx_oj_status       ON ocr_jobs(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_oc_job          ON ocr_candidates(job_id, row_no);
CREATE INDEX IF NOT EXISTS idx_oc_status       ON ocr_candidates(row_status);

-- ---------------------------------------------------------------------------
-- 唯一统计口径视图（看板 / 明细 / 导出唯一数据源）
--
-- 主理人裁决：统计口径完全由「组状态 + 成员关系」驱动，不依赖
-- transactions.duplicate_group_id（该列保留但恒为 NULL、去重全流程零写入）。
-- 检测阶段只写 pending 组 -> NOT EXISTS 不成立 -> 统计零影响；
-- merge 只把组置 merged 并指定代表行 -> 非代表行被排除 -> 只计 1 笔；
-- undo 置 undone 并解除成员关联 -> NOT EXISTS 失效 -> 统计自动恢复 N 笔。
--
-- 必须先 DROP 再 CREATE：CREATE VIEW IF NOT EXISTS 不会更新已有视图定义。
-- 视图重建零成本、不丢数据，init_db() 每次执行都会重建，无需新增迁移版本。
-- ---------------------------------------------------------------------------
DROP VIEW IF EXISTS v_effective_transactions;
CREATE VIEW v_effective_transactions AS
SELECT t.*
FROM transactions t
WHERE t.is_deleted = 0
  AND t.is_revoked = 0
  AND t.direction <> 'neutral'
  AND NOT EXISTS (
    SELECT 1
    FROM duplicate_group_members m
    JOIN duplicate_groups g ON g.id = m.group_id
    WHERE m.txn_id = t.id
      AND g.status = 'merged'
      AND g.representative_txn_id IS NOT NULL
      AND t.id <> g.representative_txn_id
  );
"""


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    """建立数据库连接并应用 WAL / 外键 / 行工厂等 PRAGMA。

    Args:
        path: 数据库文件路径；为空时使用 :func:`app.config.db_path`。

    Returns:
        已配置好的 ``sqlite3.Connection``（autocommit 模式，写事务由
        :meth:`Repository.transaction` 显式管理）。
    """
    db_file = Path(path) if path is not None else config.db_path()
    config.ensure_dir(db_file.parent)
    # FastAPI 同步路由在线程池执行、依赖在事件循环线程创建，故允许跨线程复用连接；
    # 每个 Repository 独占连接且写操作由显式事务串行化，不会并发交错。
    connection = sqlite3.connect(
        str(db_file), timeout=30, isolation_level=None, check_same_thread=False
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA synchronous = NORMAL")
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    return connection


def _migration_v1(connection: sqlite3.Connection) -> None:
    """版本 1：建立全部表、索引与视图（全部 IF NOT EXISTS，可重复执行）。"""
    connection.executescript(DDL)


_CATEGORY_TABLES: tuple[str, ...] = ("transactions", "category_rules", "ocr_candidates")


def _strip_category_check(sql: str) -> str:
    """移除 ``CHECK (category IN (...))`` 子句。"""
    return re.sub(
        r"\s*CHECK\s*\(\s*category\s+IN\s*\([^)]*\)\s*\)", "", sql, flags=re.IGNORECASE
    )


def _rebuild_table(connection: sqlite3.Connection, table: str, cleaned_sql: str, suffix: str) -> None:
    """按新 DDL 重建单表：建临时表 -> 搬数据 -> 删旧表 -> 改名。

    SQLite 不支持 ALTER 约束，只能重建；表定义从 ``sqlite_master`` 读出来改，
    避免手抄列定义导致迁移后列不一致。
    """
    columns = [str(item[1]) for item in connection.execute(f"PRAGMA table_info({table})")]
    quoted = ", ".join(f'"{name}"' for name in columns)
    temp = f"{table}__{suffix}"
    create_sql = re.sub(
        r"^CREATE\s+TABLE\s+(IF\s+NOT\s+EXISTS\s+)?[\"\'`\[]?%s[\"\'`\]]?" % re.escape(table),
        f'CREATE TABLE "{temp}"',
        cleaned_sql,
        count=1,
        flags=re.IGNORECASE,
    )
    connection.execute(create_sql)
    connection.execute(f'INSERT INTO "{temp}" ({quoted}) SELECT {quoted} FROM "{table}"')
    connection.execute(f'DROP TABLE "{table}"')
    connection.execute(f'ALTER TABLE "{temp}" RENAME TO "{table}"')


def _read_table_ddl(connection: sqlite3.Connection, table: str) -> str:
    """从 ``sqlite_master`` 读取建表 SQL；表不存在返回空串。"""
    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    if row is None or not row[0]:
        return ""
    return str(row[0])


def _rebuild_without_category_check(connection: sqlite3.Connection, table: str) -> bool:
    """重建单表并去掉 category 的枚举约束；已无约束时直接跳过。"""
    original = _read_table_ddl(connection, table)
    if not original:
        return False
    cleaned = _strip_category_check(original)
    if cleaned.strip() == original.strip():
        return False
    _rebuild_table(connection, table, cleaned, "v2")
    LOGGER.info("重建表 %s：解除 category 枚举约束", table)
    return True


def _migration_v2(connection: sqlite3.Connection) -> None:
    """版本 2：分类体系扩容，解除 category 的库层枚举约束。

    新版分类（加油 / 数码 / 生活服务 / 人情往来）在旧库里会被 CHECK 拒绝，
    而 SQLite 改 CHECK 必须重建表；同时把约束彻底下放到应用层，
    以后再扩分类就不用再动 schema。
    """
    connection.execute("PRAGMA foreign_keys = OFF")
    try:
        connection.execute("BEGIN")
        # 视图引用 transactions，重建期间先摘掉，迁移完由 DDL 重新创建
        connection.execute("DROP VIEW IF EXISTS v_effective_transactions")
        for table in _CATEGORY_TABLES:
            _rebuild_without_category_check(connection, table)
        connection.execute("COMMIT")
    except Exception:
        connection.execute("ROLLBACK")
        raise
    finally:
        connection.execute("PRAGMA foreign_keys = ON")
    # 重建索引与视图（DDL 全部 IF NOT EXISTS / DROP VIEW + CREATE）
    connection.executescript(DDL)


_SOURCE_TABLES: tuple[str, ...] = ("raw_transactions", "transactions", "ocr_candidates")


def _strip_source_check(sql: str) -> str:
    """移除 ``CHECK (source IN (...))`` 子句（与 category 同一套做法）。"""
    return re.sub(
        r"\s*CHECK\s*\(\s*source\s+IN\s*\([^)]*\)\s*\)", "", sql, flags=re.IGNORECASE
    )


def _rebuild_without_source_check(connection: sqlite3.Connection, table: str) -> bool:
    """重建单表并去掉 source 的枚举约束；已无约束时直接跳过。

    ``ocr_candidates.source`` 有 ``DEFAULT 'ocr'``，列定义从 ``sqlite_master``
    读出来改，默认值与其他 CHECK / NOT NULL 原样保留（不手抄列清单）。
    """
    original = _read_table_ddl(connection, table)
    if not original:
        return False
    cleaned = _strip_source_check(original)
    if cleaned.strip() == original.strip():
        return False
    _rebuild_table(connection, table, cleaned, "v3")
    LOGGER.info("重建表 %s：解除 source 枚举约束（约束下放到应用层）", table)
    return True


def _backup_before_migration(connection: sqlite3.Connection, version: int) -> Path | None:
    """迁移前用 ``Connection.backup()`` 热备一份到库文件同目录。

    重建表是不可回退的 DDL，先留一份 ``<db>.v<N>.bak``；
    备份失败只告警、不阻断迁移（内存库 / 只读目录等情况无法备份）。
    """
    try:
        database_file = str(connection.execute("PRAGMA database_list").fetchone()[2] or "")
    except (sqlite3.Error, IndexError, TypeError):
        return None
    if not database_file or database_file == ":memory:":
        return None
    source = Path(database_file)
    target = source.with_name(f"{source.name}.v{version}.bak")
    try:
        with sqlite3.connect(str(target)) as backup_connection:
            connection.backup(backup_connection)
    except (sqlite3.Error, OSError) as exc:
        LOGGER.warning("迁移热备失败（继续迁移）：%s", exc)
        return None
    LOGGER.info("迁移前热备完成：%s", target)
    return target


def _migration_v3(connection: sqlite3.Connection) -> None:
    """版本 3：来源枚举新增中国银行（``boc``），解除 source 的库层枚举约束。

    新增来源时旧库的 ``CHECK (source IN ('wechat',...,'manual'))`` 会直接拒绝
    ``source='boc'`` 的插入。与 v2 对 category 的处理完全一致：SQLite 改 CHECK
    只能重建表，所以读 ``sqlite_master`` 的建表 SQL → **删掉 source 这一条 CHECK**
    → 搬数据改名，把校验彻底下放到 ``schemas.SOURCE_VALUES``（API 层）。
    以后再加工行 / 建行等来源，不必再动 schema。
    """
    _backup_before_migration(connection, 3)
    connection.execute("PRAGMA foreign_keys = OFF")
    try:
        connection.execute("BEGIN")
        # 视图引用 transactions，重建期间先摘掉，迁移完由 DDL 重新创建
        connection.execute("DROP VIEW IF EXISTS v_effective_transactions")
        for table in _SOURCE_TABLES:
            _rebuild_without_source_check(connection, table)
        connection.execute("COMMIT")
    except Exception:
        connection.execute("ROLLBACK")
        raise
    finally:
        connection.execute("PRAGMA foreign_keys = ON")
    # 重建索引与视图（DDL 全部 IF NOT EXISTS / DROP VIEW + CREATE）
    connection.executescript(DDL)


_MIGRATIONS: dict[int, Any] = {1: _migration_v1, 2: _migration_v2, 3: _migration_v3}


def init_schema(connection: sqlite3.Connection | None = None) -> None:
    """创建全部数据库对象（幂等），并把 ``PRAGMA user_version`` 设为当前版本。"""
    owned = connection is None
    conn = connection or connect()
    try:
        conn.executescript(DDL)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    finally:
        if owned:
            conn.close()


def migrate(connection: sqlite3.Connection | None = None) -> int:
    """按 ``PRAGMA user_version`` 执行增量迁移；同版本时自愈式补齐缺失对象。

    Returns:
        应用后的 schema 版本号。
    """
    owned = connection is None
    conn = connection or connect()
    try:
        current = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if current < SCHEMA_VERSION:
            for version in range(current + 1, SCHEMA_VERSION + 1):
                step = _MIGRATIONS.get(version)
                if step is None:
                    LOGGER.warning("缺少版本 %s 的迁移步骤，跳过", version)
                    continue
                LOGGER.info("应用数据库迁移 v%s", version)
                step(conn)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        elif current > SCHEMA_VERSION:
            LOGGER.warning(
                "数据库版本 %s 高于程序版本 %s，仅执行幂等补齐，不降级",
                current, SCHEMA_VERSION,
            )
            conn.executescript(DDL)
        else:
            # 同版本：补齐可能被手工删除的对象，保证 /api/health 与统计视图可用
            conn.executescript(DDL)
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        if owned:
            conn.close()


def init_database() -> None:
    """应用启动时调用：建库建表 + 迁移。"""
    migrate()


def table_names(connection: sqlite3.Connection) -> list[str]:
    """返回用户表名列表（排除 sqlite_ 内部表）。"""
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [str(row[0]) for row in rows]


def view_names(connection: sqlite3.Connection) -> list[str]:
    """返回视图名列表。"""
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'view' ORDER BY name"
    ).fetchall()
    return [str(row[0]) for row in rows]


class Repository:
    """轻量数据访问封装，统一连接、查询与显式事务。"""

    def __init__(self, connection: sqlite3.Connection | None = None) -> None:
        self.conn: sqlite3.Connection = connection or connect()
        self._owns_connection: bool = connection is None

    def execute(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> sqlite3.Cursor:
        """执行单条 SQL 并返回 cursor。"""
        return self.conn.execute(sql, params)

    def query(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> list[dict[str, Any]]:
        """执行查询并返回字典列表。"""
        cursor = self.conn.execute(sql, params)
        return [dict(row) for row in cursor.fetchall()]

    def query_one(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> dict[str, Any] | None:
        """执行查询并返回首行字典；无结果返回 None。"""
        row = self.conn.execute(sql, params).fetchone()
        return dict(row) if row is not None else None

    def scalar(self, sql: str, params: Sequence[Any] | dict[str, Any] = (), default: Any = 0) -> Any:
        """执行查询并返回首行首列；无结果返回 default。"""
        row = self.conn.execute(sql, params).fetchone()
        return row[0] if row is not None else default

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """显式事务上下文：BEGIN IMMEDIATE / COMMIT / 异常 ROLLBACK。"""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    def close(self) -> None:
        """关闭自行创建的连接。"""
        if self._owns_connection:
            self.conn.close()
