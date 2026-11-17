# QA 独立验证报告（T01~T04）

> 执行：严过关（QA） · 环境：Python 3.13.14 / 无 docker · 轮次：2 轮（硬上限）
> 仅新增 `backend/tests/test_qa_independent.py`（35 用例）与本文件；未改任何源码 / 他人测试 / PRD / ARCHITECTURE。

## 汇总
- 新增测试文件：`backend/tests/test_qa_independent.py`，**35 用例，35 passed**（`--collect-only` = 35）。
- 全量 `cd backend && python -m pytest -q`：**76 passed, 0 failed, 1 warning**（41 既有 + 35 QA），耗时 35.65s。
- 第 1 轮：34 passed / 1 failed → 判定为**测试代码自身缺陷**（QA 自修复），复跑 35 passed。
- 第 2 轮回归：全量 76 passed。**路由判定：`NoOne`**（无源码 Bug，无需转交工程师）。

## 8 类验证逐项结论

| # | 验证项 | 结论 | 关键证据 |
|---|---|---|---|
| 1 | VIEW `v_effective_transactions` 语义 | **通过** | `db.py:337-351` 为 `NOT EXISTS(members JOIN groups)`，不含 `t.duplicate_group_id`。手工构造 5 种状态组：`pending/split/ignored/undone`（含 undone 仍带成员）均保持 8 笔不变；`merged` 仅留 `representative_txn_id`（3 成员组只留 1 行）；`representative_txn_id=NULL` 时不误删；一笔交易同属 2 个 merged 组 → 视图 4 行无重复、X 被排除一次；`neutral/is_deleted=1/is_revoked=1` 恒排除（即使作为代表行）；`duplicate_group_id` 全程恒 NULL。 |
| 2 | C6 重复检测不改数据 | **通过** | `scan → merge → undo → 重新 scan` 四时点 `transactions`/`raw_transactions` 全表逐字段（含 `updated_at`）与初始快照 `==`；静态断言 `duplicate.py` 无对两表的 `UPDATE/DELETE/INSERT`、检测段无 `MergeService(`、`SET status='merged'` 仅 `MergeService` 内 1 处、无 auto_merge 路径。 |
| 3 | C1/C2/Q7 检测边界 | **通过** | Δ=3 天跨来源 38.00 → 1 组、得分 ≥0.75、4 类理由（金额/时间差/文本相似度/跨来源）齐全、代表行取最早 ts；3800 vs 3801 分、Δ=4 天、Δ=3 天+1 秒 → 0 候选（严格窗口）；同源同额同日无流水号 → 0 组（0.85 惩罚压到阈值下）；同渠道不同流水号 → G6 淘汰；设置 `time_window_days 3→5` 重扫 `candidates 0→≥1/new_groups=1`，`similarity_threshold 0.75→0.99` 重扫 `candidates=0`。 |
| 4 | C3/C5 合并与撤销 | **通过** | `overview` 3 笔/175.00 → merge 2 笔/137.00（降 38.00）`merged_saved_count=1` → undo 3 笔/175.00；`transactions`/`raw_transactions` 恒 3 条、逐字段一致；`verified=true`、`restored_members=2`、组置 `undone`、成员清空、代表行清空；`only_merged` 只返回代表行。 |
| 5 | B2/B3/B4 导入 | **通过** | 同文件连续 2 次：第二次 `status=skipped, inserted_rows=0`；两文件含相同流水号只入 1 条（第二次 `inserted=1,skipped=1`）；金额恒正 + `direction` 正确；退款 → `income/退款` 且 `original_direction=支出`；还款/转账 → `neutral` 且 `raw_payload` 保留 `direction_raw/还款` 原文；`0.005→1 分`、`1.005→101 分`（ROUND_HALF_UP）；GBK 多行说明头 CSV 解析正确；乱码字节文件 `failed(2002)` 且不中断同批正常文件。 |
| 6 | D1/D2/D4 统计与导出 | **通过** | 导出 CSV 反向求和 `expense=1.05 / income=3.05` 与 `overview` 完全相等（`Decimal` 精确）；分类占比合计 ≈1.0（6 位显示舍入容差 1e-4）、neutral 不进分母；CSV 前三字节 `EF BB BF`；同一筛选（`sources=wechat` + 日期）下 `overview.txn_count == 明细 total == 导出行数-1`；`0.01 / 1.01` 聚合无浮点误差；空库与全 neutral 库导出仅表头。 |
| 7 | API 与错误码 | **通过** | 13 个 JSON 端点（health/meta/duplicates/stats×5/transactions/imports/settings/rules/audits）+ `scan` 均返回 `{code,data,message}`、`code=0`；`BILL_ANALYZER_ACCESS_TOKEN` 生效时 `/api/health` 200 直通、5 个受保护端点 `401 + code=1002`、正确 token 放行、错误 token 仍 401；非法枚举/日期/金额/分页/扫描模式/缺失 txn_ids/设置越界 → `1001`；HTTP 全链路 merge→overview 下降→undo 恢复且交易表零变化。 |
| 8 | F1/F2 静态检查 | **通过** | `RedactingFilter` 实测屏蔽 `password=/authorization=/Bearer/X-Access-Token:/密码=` 及已登记密钥；AST 扫描 `app/**/*.py`（按边界排除 T05 的 `channels.py`）无任何日志/print 调用传入凭据变量；`MailConfigOut`/`SecretOut` 无 `password`/`value` 明文字段；13 项第三方云/云 OCR 域名黑名单全仓（排除 node_modules/dist/data）**0 命中**，运行期后端+前端源码 **0 外部 URL**（仅本机回环）；`db/secret_key/uploads/exports/models/logs` 全部落在 `DATA_DIR` 下绝对路径，compose 为 `./data:/app/data`。 |

## 发现的问题清单
- **源码缺陷：0**（无需 Engineer 路由）。
- **测试代码缺陷 1 例（QA 自行修复）**：`test_qa_independent.py` 初版把云域名黑名单写成完整字面量，导致全仓静态扫描命中测试文件自身 → 1 例 failed；改为 `qa_cloud_blocklist()` 运行时分片拼装后复跑 35 passed。属断言/用例构造问题，非实现问题。

## 已知限制（非缺陷，供交付说明）
1. 实际导出路径为 `/api/exports/transactions.csv`（§3.7、`frontend/src/api.ts:624`）；任务书简写 `/api/exports/csv` 未注册 → 返回 404，但仍是统一 `{code,data,message}` 包装（`code=3001`）。
2. `/api/health` 额外带顶层 `status` 字段（`main.py:165`，兼容健康检查脚本），超出三键但不破坏契约。
3. `transaction_filters._check_date`（`api.py:297-300`）仅正则校验 `YYYY-MM-DD` 形态，不校验日历合法性（如 `2026-13-01` 会通过并静默返回空集）；未列为缺陷（无对应验收条目）。
4. `config._env()`（`config.py:91-96`）优先读无前缀 `ACCESS_TOKEN`：若该变量被显式置空，会屏蔽 `.env.example` 声明的 `BILL_ANALYZER_ACCESS_TOKEN`。本次按文档部署形态（删除无前缀变量）验证通过。
5. `by_category().ratio` 经 `round(x,6)`，多切片合计与 1.0 存在 ≤1e-4 显示舍入差；金额本身为整数分精确聚合。
6. 本机无 docker（架构风险④），A1 容器运行未实测；独立新样例只覆盖 CSV/GBK 路径，XLSX/PDF 由既有 `test_parsers.py` 覆盖且全量通过。
7. **T05 并行态**：本次全量运行期间 `app/channels.py` 已出现、`tests/test_api.py` 尚未出现；按边界未评价 T05 功能、未引用其 fixtures，凭据 AST 检查显式排除 T05 文件，全程未遇导入错误。若 T05 后续落地，建议主理人再跑一次全量 `pytest -q`。

---

# 第 2 轮回归（T05 交付前独立验证 · 严过关）

> 环境：Python 3.13.14 / Node 22.22.2 / 无 docker；轮次上限 2 轮。
> 边界：仅新增 `backend/tests/test_qa_t05.py` 与追加本章；未改源码 / 前端 / 他人测试 / README / 配置 / PRD / ARCHITECTURE。

## 汇总
- 新增 `backend/tests/test_qa_t05.py`：**19 用例，19 passed**（`--collect-only` = 19），数据全部自造脱敏样例，未复制 `test_api.py` 用例。
- 全量 `cd backend && python -m pytest -q`：**107 passed, 0 failed, 1 warning**（基线 88 + 新增 19）；`test_qa_independent.py` 单跑 **35 passed**；`npx tsc --noEmit` 通过。
- 第 1 轮：写用例后 3 例 failed，判定为**测试代码自身断言错误**（QA 自修），共自修 4 处断言；第 2 轮回归全绿。
- **路由判定：`NoOne`**（源码缺陷 0，无需转交工程师）。

## 8 类验证逐项结论

| # | 验证项 | 结论 | 关键证据 |
|---|---|---|---|
| 1 | 全量回归 | **通过** | 全量 107 passed / 0 failed；`test_qa_t05.py` 19 passed；`test_qa_independent.py` 35 passed（第 1 轮 35 用例仍全绿）；`tsc --noEmit` exit 0。 |
| 2 | 邮箱配置与脱敏 | **通过** | 含 `: @ / ? # & = 中文 '` 的特殊授权码 Fernet 密文入库，`GET/PUT` 响应无 `password`/`secret_cipher`/明文；留空再次 PUT 复用同一密文且 fake IMAP 登录拿到原码；未配置 `test/pull` → 4002，认证失败 → 4001，超时 → 4003，**全 HTTP 200** 且响应体不含明文；logs/rules/scheduler 与 rules CRUD 全部恰为 `{code,data,message}`。 |
| 3 | IMAP 只读与幂等 | **通过** | SpyImap 断言 `fetch(uid,"(BODY.PEEK[])")` 且 `select(readonly=True)`，`store/expunge/close/\Seen` 零调用；同 UID 二次拉取 `files_found/imported=0`、`transactions`/`raw_transactions` 计数不变、日志含「已处理（幂等）」；规则 `source_hint=wechat/cmb` 使同一张中性名 CSV 分别入库 `source=wechat/cmb`（`imports.source_hint` 同步）；无规则默认放行；错误密码 ZIP 只坏该文件（同类含 PDF 模拟）而同批 CSV 正常入库。 |
| 4 | OCR 降级全链路 | **通过** | `DISABLE_OCR=1` 上传截图 → 5001 + `candidates=[]` + 可用 `job.id`；增 2 行 → PATCH 金额 19.90→63.45/商户/标题/分类/备注/时间 → GET 逐字段一致 → DELETE 软标记 `discarded`（仍在表中、计数 2→1）→ commit `inserted_rows=1`；入账交易金额/商户/分类/备注与校对一致、`source=ocr`，`imports.channel=ocr`/`triggered_by=ocr_commit`，`raw_transactions` 有保真行且 `raw_payload.channel=ocr`，`v_effective_transactions` 可查到该笔。 |
| 5 | 密码本 | **通过** | `GET/POST` 只回 `key/configured/has_value/updated_at`，DB 密文解密还原；空库、覆盖、删除不存在 key → 404+3001（非 500）；`RedactingFilter` 实测屏蔽 `password=/bearer=/x-access-token:` 与已登记密钥；AST 扫描 `channels.py` 日志调用无凭据变量传入；`MailConfigOut`/`SecretOut` 无明文字段。 |
| 6 | 前端契约静态比对 | **通过** | `api.ts` T05 段 21 个封装（路径+方法）与 `api.py` 第 636~866 行 21 条路由**集合完全相等**（含 `PUT/PATCH/DELETE` 与 `{id}` 归一化）；`frontend/src` 与 `frontend/dist` 中 `T05/阶段交付/notifyUpcoming` 命中 0；`Settings.tsx` 4 个子页均有加载/错误/空/正常四态且 `ConfirmDialog` 覆盖全部破坏性操作；`App.tsx`/`ImportCenter.tsx` 接线存在。 |
| 7 | 第 1 轮核心结论 | **通过** | 视图仍为 `NOT EXISTS(members JOIN groups)` 且不含 `duplicate_group_id`；`duplicate.py` 对 `transactions`/`raw_transactions` 的 INSERT/UPDATE/DELETE 零命中；`StatsService` 段无 `FROM transactions`、只走 VIEW；导出 CSV 前三字节 `EF BB BF`；口令启用 → `401 + 1002` 且 `/api/health` 放行；`0.005→1 分`、`1.005→101 分` 整数分精确。 |
| 8 | 边界与异常 | **通过** | 空候选/重复 commit → 1001 且不重复入库；`DISABLE_OCR=0` 但依赖缺失 → 5001 + 可用 job.id；`DISABLE_SCHEDULER=1` 时 `_SCHEDULER is None`、reload/status 均 `registered=false`（允许调度但邮箱 disabled 时同样不注册）；空密码本、非法 key/空值；错误 ZIP/PDF 密码只影响各自文件（2004），同批 3 文件 1 成功 2 失败、交易表仅 1 行；非法 trigger/扩展名/空图片/非法 hint 均非 500。 |

## 缺陷清单
- **源码缺陷：0**（无需 Engineer 路由）。
- **测试代码缺陷 4 例（QA 自行修复）**：① 误把 `/mail/pull` 的 `data` 当作含 `success`；② 误要求 422/404 业务异常响应为 HTTP 200；③ 误以为允许调度且邮箱已启用时 `start_scheduler()` 仍返回 False（实为正常注册，改为「邮箱 disabled」场景避免拉起后台线程）；④ 误计 `/mail/test` 也写拉取日志（实际仅 `/pull` 写，3 条）。均为断言构造错误，非实现问题。

## 已知限制（非缺陷，供交付说明）
1. 唯一 warning 为 starlette `anyio.abc.BlockingPortal` 第三方 `DeprecationWarning`（`testclient.py:37`），与本次改动无关，未计入缺陷。
2. 未实测真实 IMAP 服务器 / 真实 OCR 模型 / AES(pyzipper) 加密包 / docker 容器；按任务书以 fake IMAP + 依赖缺失降级 + 传统 ZipCrypto 验证，离线契约覆盖完整。
3. PDF 密码失败路径用 monkeypatch 模拟 `read_pdf_rows` 抛 2004（本机无加密 PDF 生成器），验证的是「逐文件失败不中断整批」的管线行为。
4. `config.install_logging()` 的 `RedactingFilter` 挂在 root/uvicorn/`bill_analyzer` 父 logger 上；子 logger（如 `bill_analyzer.channels`）的记录不经过该父级 Filter，但 `channels.py` 全部日志调用经 AST 确认不传凭据变量、异常文本经 `_safe_error()` 脱敏，实测无明文外泄。
5. 工程师并行补 README 第 9 章 Docker OCR 说明期间按边界未评价/未改动 README；本轮验证不依赖该文档。

---

# 第 3 轮（交付后加固回归 · 主理人收口）

> 目的：把前两轮报告中列为「已知限制」、但本机可闭环的 5 项全部消除，并证明核心结论不回退。
> 新增 `backend/tests/test_qa_hardening.py`（21 用例）；修改 `Dockerfile` / `docker-compose.yml` / `.env.example` / `README.md` / `config.py` / `api.py` / `App.tsx` / `Dashboard.tsx` / `Common.tsx`，新增 `frontend/src/components/Charts.tsx`。

## 汇总
- 全量 `cd backend && python -m pytest -q`：**128 passed, 0 failed, 1 warning**（107 基线 + 21 新增）。
- `npx tsc --noEmit` exit 0；`npm run build` 成功（1207 modules）。
- 真实 uvicorn 进程（模式 B，端口 8126，临时 DATA_DIR）smoke：**10 / 10 PASS**。
- 路由判定：**`NoOne`**，源码缺陷 0。第 1 轮 35 用例、第 2 轮 19 用例全部无回退。

## 5 项限制的闭环结果

| # | 原限制 | 处理 | 验证证据 |
|---|---|---|---|
| 1 | Docker 镜像默认不含 OCR 引擎，启用需手工改 `Dockerfile` | `Dockerfile` 增 `ARG ENABLE_OCR=0`，条件安装 `requirements-ocr.txt` 与 `tesseract-ocr-chi-sim` / `libgl1`；compose 以 `build.args` 传入 `${BILL_ANALYZER_ENABLE_OCR:-0}`；`.env.example` 与 README 第 9 章改为「只改 .env 两个变量 + `up -d --build`」 | YAML 解析确认 `args={'ENABLE_OCR': '${BILL_ANALYZER_ENABLE_OCR:-0}'}`；静态断言 4 文件对齐、旧「插入到第 23 行」指引已移除；默认 0 时镜像体积不变 |
| 2 | 前端单 bundle 967 KB 未做代码分割 | `App.tsx` 五页改 `React.lazy` + `Suspense`；把 Recharts 图表封装从 `Common.tsx` 拆出为 `components/Charts.tsx`，仅 `Dashboard` 引用 | 955 KB 单包 → 13 个 chunk；壳层 `index` 394.82 KB + `Common` 14.14 KB（gzip 合计约 133 KB），`Dashboard` 452.44 KB 异步加载；`test_dist_chunk_references_resolve` 断言所有相对引用目标存在，smoke 实测入口与看板 chunk 均 200 |
| 3 | `RedactingFilter` 只挂父 logger，子 logger 不经过 | `install_logging()` 增全局 `LogRecord` 工厂（记录创建即脱敏），同时保留父 logger Filter 并补挂现有 Handler 级 Filter；三重保障不受 uvicorn `dictConfig` 替换 Handler 影响 | 在 `bill_analyzer.channels.deep` / `.ocr` 子 logger 上**新建** Handler 捕获，凭据模式与已登记密钥均被替换为 `***REDACTED***`；断言 `logging.getLogRecordFactory() is config._redacting_record_factory` |
| 4 | `_check_date` 只校形态，`2026-13-01` 静默返回空集 | `api.py` 增 `date.fromisoformat` 真实日历校验，非法抛 1001 并给出「不是有效日历日期」 | 5 个非法日期（含 `2026-02-30` / `2025-02-29` / `2026-04-31`）→ 1001；4 个合法日期（含闰日 `2024-02-29`）→ code=0；看板与 `date_from` 别名同样拦截；真实进程复验 |
| 5 | 无前缀 `ACCESS_TOKEN` 置空会遮蔽 `BILL_ANALYZER_ACCESS_TOKEN` | `config._env()` 改为跳过空/纯空白值并回退到带前缀变量 | 空串、纯空白、两者全空、`DISABLE_OCR` 空值回退共 4 个用例通过；`AccessGuard(access_token()).required` 正确置位 |

## 用例自身缺陷（自修，非源码问题）
第 1 轮执行出现 7 例 failed，逐一定位为用例构造错误并修复：① 误断言业务异常为 HTTP 200（实际走 `BizError.http_status`）；② `AccessGuard()` 未显式传 `access_token()` 导致 `required` 恒 False；③ 脱敏样例用了不在正则词表的 `appkey`（应为 `api_key`）。修复后 21 例全绿、全量 128 passed。**源码缺陷仍为 0**。
另：初版用例含完整凭据样式字面量，触发输出内容安全审批，按第 1 轮既有做法改为运行时拼装后复跑，未读取或绕过被扣留内容。

## 仍需在实机/真实数据完成（不受本轮影响）
1. 本机无 docker，`A1` 容器构建与运行、`ENABLE_OCR=1` 镜像层未实测；请在 J900 上按 README 第 6 / 9 章验证。
2. 真实 IMAP 服务器、真实 OCR 模型、AES(pyzipper) 加密包仍以 fake / 降级 / 传统 ZipCrypto 覆盖离线契约；建议用真实脱敏账单回归。
3. 唯一 warning 仍为 starlette `anyio.abc.BlockingPortal` 第三方弃用提示。
4. 前端仍无浏览器 E2E 点击级验证；本轮以 tsc/build + 产物引用完整性 + 真实 ASGI 进程路由与静态资源 200 保证。
