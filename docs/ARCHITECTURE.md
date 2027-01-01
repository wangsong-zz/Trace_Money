# Trace_Money 系统架构设计与任务分解

> **文档类型**：系统设计 + 施工图（供工程师直接照此实现） · **版本** v1.0 · **语言** 中文
> **撰写**：高见远（架构师） · **日期** 2026-11-13 · **上游输入**：`docs/PRD.md` v0.1 + 主理人转交的决策
> **下游**：软件工程师（实现）、QA（测试） · **本文不含实现代码，仅定义契约、数据模型、算法规格与施工顺序**

| 项 | 内容 |
| --- | --- |
| 工程命名 | `Trace_Money`（Python 包 `app`，前端包 `trace-money-web`） |
| 部署目标 | J900 x86 低功耗小主机（≤4GB 内存）、Docker Compose 一键 + Python 本地直跑双模式 |
| 数据原则 | 本地优先 / 断网可用 / 零第三方云上传 / 凭据加密且不明文回显 |
| 硬约束 | 合并绝不物理删行；原始行与归一化/合并视图分层存储；自动合并受硬条件约束且只改组状态/成员角色/审计，交易行零写入、可一键撤销 |

---

## 0. 设计输入、决策覆盖与范围界定

### 0.1 主理人决策（覆盖 PRD 的 Q1~Q7，作为本设计的强制输入）

| 编号 | 决策内容 | 落点章节 |
| --- | --- | --- |
| D-Q4 | 统一 `Asia/Shanghai (UTC+8)`、人民币元、2 位小数；**金额恒为正数**，方向独立字段 `direction ∈ {expense, income, neutral}`；`neutral`（还款/转账/信用卡还款）**不计入**总收支与占比分母、**不参与**重复检测；退款归一为 `income` 且 `category=退款`，原始方向保留在 `raw_transactions`；看板必须注明统计口径 | §3.2 / §3.3 / §7.3 |
| D-Q7 | 原始流水号精确匹配优先（导入阶段幂等跳过，**不进审核**）；无流水号用规则打分（金额相等 + 时间窗口默认 ±3 天可配 + 商户/标题相似度 + 跨来源加分）；相似度阈值默认 `0.75` 可配；达阈值才生成「疑似重复组」；满足自动合并硬条件的组直接合并，其余一律人工确认；合并 = 统计取 1 笔 + 全部原始行保留 + 证据链 + 审计 + 一键撤销可回滚；状态机 独立→疑似重复→已合并/已拆分/已忽略→可撤销回独立 | §3.4 / §4.2 |
| D-Q5 | 容器监听 `0.0.0.0:8000`，局域网可访问；提供**可选**简单访问口令（环境变量 `BILL_ANALYZER_ACCESS_TOKEN`，默认关闭）；邮箱授权码等凭据加密或存本地凭据文件，界面不明文回显、不进日志 | §1.4 / §7.11 / §7.12 |
| D-Q1/Q2 | 通用 IMAP4 over SSL（可配 host/port/账号/授权码/文件夹/发件人与主题规则/拉取周期）；`BODY.PEEK` 不改已读态、不删邮件；附件支持 ZIP（含加密，密码本本地保存）、PDF（可选密码）、CSV/XLSX；提供「测试连接 / 立即拉取 / 拉取日志」；定时拉取用**进程内后台调度**（APScheduler），禁止 Celery/Redis | §3.2 表 8~10 / §4.3 / §6.1 |
| D-Q3 | **可插拔 OCR Provider 接口**，默认 RapidOCR(ONNX CPU)，备选 Tesseract chi_sim；模型懒加载、并发限 1、单张超时；OCR 结果只作为「候选交易」进入人工校对表（增删改后确认入账）；依赖缺失/识别失败优雅降级为纯手工录入，不阻塞其他功能；OCR 依赖作为**可选 extra** | §3.6 / §4.4 / §6.2 |
| D-Q6 | 无真实样例；设计中给出三家常见导出表头兼容策略；**工程师必须产出脱敏合成 fixtures**（`backend/tests/fixtures/`）供解析器开发与 QA 验收 | §3.5 / §2.4 / T02 |

### 0.2 范围调整（覆盖 PRD 的 P0/P1/P2 分档）

- **首版必做** = PRD P0 全部 11 条（R-01~R-11）**+** 邮箱自动导入（R-12）**+** 截图 OCR（R-13）**+** 导入中心/历史（R-14）**+** 邮箱与规则配置页（R-15）**+** 分类规则页（R-16）**+** 检测参数可配（R-17）。理由：用户原始需求明确点名「邮箱自动导入」「截图获取账单」，这些通道以「保守、可降级」方式纳入首版。
- **加密附件解密**（R-18 的 ZIP 密码本 / PDF 可选密码）作为**邮箱导入闭环的必备子能力**纳入首版（保守实现：本地加密密码本 + 上传时可选密码；无可用密码时该文件标记失败并允许手工上传已解密文件，不阻塞批次）。
- **本次不做（列为 P2 演进）**：自定义解析器模板（R-19）、预算与同比环比（R-20）、多用户/登录鉴权（R-21）、定时报表推送（R-22）。

### 0.3 与 PRD 的口径差异说明

| PRD 表述 | 本设计采用 | 原因 |
| --- | --- | --- |
| 收支方向「支出 / 收入 / 不计收支」 | `expense / income / neutral` | 主理人 D-Q4 统一英文枚举 |
| 「退款作负数冲抵」待 Q4 | 退款 → `income` + `category=退款`，金额仍为正 | D-Q4 |
| 「疑似重复判定优先级（建议）」 | 已细化为可执行打分公式 + 分桶 + 并查集 | §3.4 |
| 「删除明细」「回滚本次导入」 | 一律**软删除**（`is_deleted` / `is_revoked`），视图过滤 | 满足 1.3「绝不物理删行」且可恢复 |

---

## 1. 实现方案与框架选型

### 1.1 核心技术难点与对策

| # | 难点 | 对策 |
| --- | --- | --- |
| N1 | 三家账单异构：多行说明头、GBK/UTF-8-BOM 混用、不同版本列名、招行 PDF 文本表格、入账日滞后 1~3 天 | **解析器注册表**（source → parser）+ `common.py` 统一「关键列集合定位表头 / 列名别名映射 / 编码探测」；金额 `Decimal`→整数「分」；时间三列冗余（ISO8601 / epoch / date）；优先取「交易日」而非记账日 |
| N2 | 合并不能删任何原始行，但统计只能计 1 笔 | **分层存储**：`raw_transactions`（保真、永不物理删）→ `transactions`（1:1 归一化）→ `duplicate_groups/members`（状态，不改交易行）；统计唯一走 SQL VIEW `v_effective_transactions`（merged 组只取代表行）；撤销靠审计快照回滚 |
| N3 | 重复检测避免 O(n²) 全量比对且误判可控 | **按 `(amount_cent, occurred_date)` 分桶**（复合索引 + 相邻 ±w 日桶）+ 7 条硬门槛 + 加权打分 + **并查集**聚合成组 + 抑制表防反复提示；增量模式只扫新导入批次 |
| N4 | J900 ≤4GB / 空闲内存 ≤500MB，OCR 与 PDF 库偏重 | 不引入 pandas/numpy/SQLAlchemy；OCR 作为可选 extra、模型**懒加载 + 并发 1 + 空闲卸载**；XLSX `read_only` 流式；PDF 库按需 import；uvicorn 单 worker |
| N5 | 邮箱 IMAP 各家差异、加密附件、不能改邮件状态 | 通用 IMAP4_SSL + 可配 host/folder；`BODY.PEEK` + 自维护 `processed_uids` 实现幂等拉取；`zipfile`（传统 ZipCrypto，覆盖微信/支付宝）+ `pyzipper`（AES 兜底）；密码本 Fernet 加密 |
| N6 | 离线、双运行模式、凭据安全、可选鉴权 | 单容器 uvicorn 同时托管 API 与前端静态产物；无前端构建产物时 API 仍完整可用；`Fernet` 本地密钥文件（`data/.secret_key`，不入库不进 Git）+ 日志脱敏 Filter；可选 `X-Access-Token` 中间件仅拦 `/api/*` |
| N7 | 统计口径易漂移（合并/撤销/软删除后各端点各写 SQL） | 强制所有看板、明细、导出共用 `v_effective_transactions`；导出 CSV 与看板同筛选参数、同视图；界面常驻口径文案 |

### 1.2 框架与库选型（**技术栈无偏离，全部确认默认栈**）

| 层 | 选型 | 版本基线 | 是否偏离默认栈 | 理由 |
| --- | --- | --- | --- | --- |
| Web 框架 | FastAPI | 0.115.x | 否 | 轻量、自带 OpenAPI、Pydantic 原生、异步非必需但静态托管方便 |
| ASGI 服务器 | uvicorn | 0.34.x | 否 | 单 worker 即可满足个人单机，内存占用低 |
| 数据校验 | Pydantic v2 | 2.10.x | 否 | 统一请求/响应契约，`ApiResponse[T]` 泛型包装 |
| 数据库 | SQLite（标准库 `sqlite3`，**不引入 ORM**） | 内置 | 否（实现层细化） | 表结构简单、J900 低内存；避免 SQLAlchemy 冷启动与依赖体积；SQL 集中在 `db.py`/`services.py` 便于口径审计；WAL + 数据卷持久化 |
| XLSX | openpyxl（`read_only=True`） | 3.1.x | 否 | 不引入 pandas，流式读取省内存 |
| PDF 文本表格 | pdfplumber | 0.11.x | 否（偏重，需标注） | 招行 PDF 为文本表格，`extract_tables()` 最贴合；**仅在招行 PDF 导入路径按需 import**，不常驻 |
| 凭据加密 | cryptography（Fernet） | 44.x | 否 | 对称加密，wheel 免编译；密钥本地文件，密文入 DB |
| 定时调度 | APScheduler（BackgroundScheduler） | 3.11.x | 否 | 进程内、零外部组件；按主理人要求替代 Celery/Redis |
| IMAP / 邮件 | 标准库 `imaplib` + `email` | 内置 | 否 | 零依赖，`IMAP4_SSL` + `BODY.PEEK` |
| ZIP 解密 | 标准库 `zipfile` + `pyzipper`（AES 兜底）+ `zipcrack` 数字口令恢复 | 0.3.x | 否 | 微信/支付宝常见传统 ZipCrypto；支付宝/微信的 zip 口令只通过 App 内消息推送、邮件里没有，口令全落空时由 `app/zipcrack.py` 在本机穷举 6 位纯数字（12 字节头校验字节 + 64 字节 deflate 试探 + 完整解压复核，三档筛选，实测 20~30s/份），AES 场景仍走 pyzipper 兜底，装不上自动降级 |
| 文本相似度 | 标准库 `difflib.SequenceMatcher` | 内置 | 否 | 零依赖、个人账单量级足够，避免 rapidfuzz/Levenshtein 额外依赖 |
| 哈希 | 标准库 `hashlib`（SHA-256） | 内置 | 否 | 文件级幂等 |
| OCR | **RapidOCR (ONNX CPU)**，备选 Tesseract chi_sim | 1.3.x | 否 | 可插拔 Provider；**可选 extra**，缺失即降级手工录入 |
| 前端 | React 18 + Vite 5 + MUI 5 + Tailwind CSS 3 | — | 否 | 默认栈 |
| 路由 | react-router-dom 6 | 6.28.x | 否 | 5 个页面，轻量 |
| 图表 | **Recharts** | 2.15.x | 否（轻量选择） | 纯 SVG、包体小、React 原生；**不选 ECharts**（重型） |
| 数据访问 | 原生 `fetch` 封装（`api.ts`） | 内置 | 否（不引 axios/react-query/Redux） | 统一拆包 + token 头 + 错误 Toast，降依赖 |
| 日期 | dayjs | 1.11.x | 否 | ~2KB，UTC+8 格式化 |
| 容器 | Docker 多阶段：`node:22-alpine` 构建前端 → `python:3.12-slim` 运行 | — | 否 | 主理人指定形态 |

**实现层细化决策（非技术栈偏离，但需明示理由）**

1. **不引入 ORM / pandas / numpy**：J900 低内存 + 表结构简单 + 保证 `pip install` 在 Python 3.13 上零编译失败；金额用标准库 `decimal` + 整数「分」存储，相似度用 `difflib`。
2. **容器 Python 固定 `3.12-slim`（开发机为 3.13.14）**：部分 OCR / 解析相关 wheel 对 3.13 支持滞后，锁定 3.12 保证镜像可复现；**核心依赖在 3.13 本地亦全部可用**，QA 用 Python 3.13 跑 `pytest`，不受影响。
3. **OCR 依赖与核心依赖物理隔离**（`requirements-ocr.txt`）：`onnxruntime` 在 Python 3.13 上可能无 wheel，隔离后即使装不上也不拖垮主链路 —— 正是主理人 D-Q3 要求的降级前提。
4. **路由集中于 `api.py`、服务集中于 `services.py`、三家解析器集中于 `builtin.py`**：刻意避免过度拆分，控制小主机构建复杂度（详见 §2.0 文件规模统计）。

### 1.3 架构模式与分层

- **后端**：单体分层 + **插件化解析器**
  `main.py`（app 工厂 / 中间件 / 静态托管 / lifespan） → `api.py`（5 组 APIRouter，只做参数校验与响应包装） → 服务层（`services.py` 导入归一化/分类/设置/统计/导出、`duplicate.py` 检测/合并/审计、`channels.py` 邮箱/OCR/调度/密码本） → `db.py`（sqlite3 连接 + 15 表 DDL + VIEW + Repository 薄层） → `parsers/`（注册表 + 三家实现，统一 `ParseResult` 协议）。
- **前端**：SPA + 近似 MVVM —— `pages/*`（View）+ `App.tsx`/`Common.tsx`（组件与布局）+ `api.ts`（ViewModel/数据访问与 TS 类型）；状态用 React hooks/Context，不引全局状态库。
- **整体**：前后端分离开发（Vite dev 代理 `/api`），**部署时合并为单容器**（uvicorn 托管 `dist` 静态产物 + API），无独立前端服务、无外部中间件。

### 1.4 部署形态与双运行模式

```
                    ┌──────────────────────────────────────────────┐
  浏览器(局域网) ──▶ │  单容器 / 单进程  uvicorn 0.0.0.0:8000         │
                    │   ├─ /api/*        FastAPI REST                │
                    │   ├─ /static, /   SPA 静态产物(dist) + fallback │
                    │   ├─ APScheduler  进程内定时邮件拉取            │
                    │   └─ OcrService   懒加载 / 并发1 / 空闲卸载     │
                    │         ↓ 挂载数据卷                            │
                    │   ./data  bill.db | .secret_key | uploads/ |   │
                    │           models/ | logs/ | exports/           │
                    └──────────────────────────────────────────────┘
```

| 模式 | 启动方式 | 前端来源 | 适用 |
| --- | --- | --- | --- |
| A · Docker（优先） | `docker compose up -d`（`./data:/app/data`，`8000:8000`，healthcheck，非 root 用户） | 构建阶段生成 `dist`，由后端 StaticFiles 托管 | J900 生产 |
| B · Python 本地（构建过前端） | `npm run build` 后把 `dist` 放到 `STATIC_DIR`；`python -m uvicorn app.main:app --host 0.0.0.0 --port 8000` | 本地静态托管，与 Docker 完全一致 | 无 Docker 的完整体验 / A2 验收 |
| C · Python 本地 + Vite dev | 终端 A 起 uvicorn（API），终端 B `npm run dev`（`/api` 代理到 8000） | Vite dev server | 开发调试 |
| D · 仅后端（**降级保底**） | 只起 uvicorn，无 `STATIC_DIR` | `/` 返回「前端未构建」提示页，**`/api/*` 完整可用** | QA 跑 pytest / 本机无 Node / 无 Docker 环境 |

> **设计硬保证**：`main.py` 在静态目录不存在时不报错、不阻塞 API；`conftest.py` 用临时 `DATA_DIR` + 独立 SQLite，且默认禁用调度与 OCR —— 确保「无 Docker 也能跑起来」「后端可独立 pytest」两条硬约束成立。

**可选访问口令**：环境变量 `BILL_ANALYZER_ACCESS_TOKEN` 非空时，中间件拦截 `/api/*`（放行 `/api/health`），要求请求头 `X-Access-Token` 匹配，否则 `401 + code=1002`；静态资源不拦（无敏感数据）。前端首次输入后存 `sessionStorage`，`api.ts` 自动附带。默认（变量为空）**完全直通**。凭据与账单仍只用本机存储；README 明确提示不要在公网暴露 8000。

---

## 2. 完整文件列表（相对 `bill-analyzer/` 根）

### 2.0 文件规模统计

| 类别 | 条目数 | 说明 |
| --- | --- | --- |
| 部署与根目录 | 5 | compose / Dockerfile / ignore / env 示例 / README |
| 后端 | 14 | 其中 `.py` 源码 **12** 个 + 2 个依赖声明 |
| 前端 | 15 | 其中 `.ts/.tsx/.css` 源码 **10** 个 + 5 个配置 |
| 测试 | 5 | 其中 `.py` **4** 个 + 1 个 fixtures 目录 |
| **合计** | **39 个条目** | **运行时/测试源码 26 个（≤30，符合「避免过度拆分」建议）**；配置/部署/文档 13 个；fixtures 目录 1 个 |

> 预估行数仅供排期参考。刻意合并：`api.py` 用 5 个 `APIRouter` 分段、`services.py` 用 section 注释分块、`builtin.py` 内含三家独立解析函数 —— 工程师按 §5 任务分段实现即可。

### 2.1 部署与根目录（5）

| # | 相对路径 | 职责 | 预估行数 |
| --- | --- | --- | --- |
| A1 | `docker-compose.yml` | 单服务定义；`./data:/app/data` 数据卷；`8000:8000`；环境变量透传；healthcheck；`restart: unless-stopped` | 35 |
| A2 | `Dockerfile` | 多阶段：Stage1 `node:22-alpine` → `npm ci && npm run build`；Stage2 `python:3.12-slim` 装核心依赖、复制 `dist` 到 `/app/static`、非 root 用户、`EXPOSE 8000`、CMD uvicorn | 55 |
| A3 | `.dockerignore` | 排除 `node_modules/ .venv/ data/ tests/ __pycache__/ *.db` | 12 |
| A4 | `.env.example` | `BILL_ANALYZER_ACCESS_TOKEN`（默认空=关闭）、`TZ=Asia/Shanghai`、`DATA_DIR`、`STATIC_DIR`、`OCR_PROVIDER`、`MAIL_PULL_INTERVAL_MINUTES` | 25 |
| A5 | `README.md` | Docker 一键部署；Python 本地运行的 B/C/D 三种模式；`pytest` 与 `npm run build` 验证命令；统计口径说明；凭据/密码本/备份步骤；**本机无 docker 时的静态校验与 J900 部署说明** | 140 |

### 2.2 后端（14）

| # | 相对路径 | 职责 | 预估行数 |
| --- | --- | --- | --- |
| B1 | `backend/requirements.txt` | 核心依赖锁版本（必须，Python 3.13 可装） | 18 |
| B2 | `backend/requirements-ocr.txt` | **可选** OCR extra 与备选说明 | 12 |
| B3 | `backend/app/__init__.py` | 包标记、`__version__` | 8 |
| B4 | `backend/app/config.py` | 环境变量/路径常量/时区/默认 settings 与打分权重；`SecretStore`（Fernet）；`AccessGuard` 口令中间件；日志脱敏 `Filter` | 200 |
| B5 | `backend/app/db.py` | sqlite3 连接（WAL / foreign_keys / row_factory）、**15 张表 DDL + 索引 + CHECK + 部分唯一索引**、`v_effective_transactions` VIEW、`PRAGMA user_version` 迁移、轻量 `Repository` 基类 | 310 |
| B6 | `backend/app/schemas.py` | 全部枚举、Pydantic v2 请求/响应模型、`ApiResponse[T]`、错误码常量与 `BizError` 异常 | 350 |
| B7 | `backend/app/parsers/__init__.py` | `PARSER_REGISTRY`、`register()` 装饰器、`detect_source()`、`ParseResult` / `RawRow` 返回协议 | 95 |
| B8 | `backend/app/parsers/common.py` | 编码探测（utf-8-sig / gbk）、说明头定位、列名别名表、金额 `Decimal`→分、时间→UTC+8 三列、方向/退款/还款判定、文本 `norm()` | 250 |
| B9 | `backend/app/parsers/builtin.py` | `parse_wechat()` / `parse_alipay()` / `parse_cmb()` / `parse_boc()` 四个**独立解析函数**（CSV / XLSX / PDF 文本表格）+ 注册；四家常见表头兼容策略 | 620 |
| B10 | `backend/app/services.py` | `Normalizer`、`IdempotencyGuard`、`ImportService`（统一导入管线）、`CategoryRuleService`、`SettingsService`、`StatsService`、`ExportService` | 660 |
| B11 | `backend/app/duplicate.py` | `DuplicateDetector`（分桶 SQL + 7 硬门槛 + 打分公式 + UnionFind + 抑制表）、`DuplicateGroupService`、`MergeService`、`AuditService`（前后快照 / 一键撤销） | 370 |
| B12 | `backend/app/channels.py` | `MailService`（IMAP4_SSL + `BODY.PEEK` + 附件 ZIP/PDF 解密解压 + 规则匹配 + `processed_uids` 幂等 + 日志）、`MailScheduler`（APScheduler）、`OcrProvider` 接口 + `RapidOcrProvider` / `TesseractProvider` + `OcrService`（懒加载/信号量1/超时/降级/空闲卸载）、`SecretBook` 密码本 | 480 |
| B13 | `backend/app/api.py` | 5 组 `APIRouter`（meta / imports / transactions / duplicates / channels），**全部 REST 端点**、统一 `{code,data,message}` 包装、`BizError`→错误码映射 | 550 |
| B14 | `backend/app/main.py` | `create_app()`、中间件注册、SPA `StaticFiles` + 非 `/api` 路径 fallback 到 `index.html`（静态目录缺失时降级提示页）、全局异常处理、lifespan（建表/迁移/启动调度/释放 OCR）、`/api/health` | 180 |

### 2.3 前端（15）

| # | 相对路径 | 职责 | 预估行数 |
| --- | --- | --- | --- |
| C1 | `frontend/package.json` | 依赖与 scripts（`dev/build/preview`）；`postcss` 内联配置（省一个文件） | 38 |
| C2 | `frontend/vite.config.ts` | React 插件、`/api` → `http://127.0.0.1:8000` 代理、`build.outDir=dist` | 30 |
| C3 | `frontend/tailwind.config.js` | **`corePlugins.preflight=false`**（避免覆盖 MUI 基线）、content、主题色 | 26 |
| C4 | `frontend/tsconfig.json` | strict、jsx、paths | 24 |
| C5 | `frontend/index.html` | `lang="zh-CN"` + `#root` | 14 |
| C6 | `frontend/src/main.tsx` | ReactDOM + MUI `ThemeProvider` / `CssBaseline` + `BrowserRouter` | 34 |
| C7 | `frontend/src/App.tsx` | 布局壳（侧栏 5 项导航 + 顶栏时间范围/立即拉取/导出）、路由表、**访问口令门**、**统计口径常驻提示条** | 155 |
| C8 | `frontend/src/api.ts` | `fetch` 封装（统一拆包 `{code,data,message}` + `X-Access-Token` 头 + 错误 Toast）、全部 API 函数、**TS 类型与枚举**（与 `schemas.py` 一一对齐） | 270 |
| C9 | `frontend/src/components/Common.tsx` | `FilterBar` / `DataTable` / `Toast` / `ConfirmDialog` / `EmptyState` / `Skeleton` / `Pagination` + Recharts 图表封装（Trend / Donut / Bar） | 270 |
| C10 | `frontend/src/pages/Dashboard.tsx` | **P1 总览看板**：4 指标卡 + 月度趋势 + 分类占比 + 渠道占比 + Top 商户 + 已合并去重提示 + 点击下钻带筛选 | 195 |
| C11 | `frontend/src/pages/Transactions.tsx` | **P2 交易明细**：筛选/搜索/分页/行内编辑分类备注/删除二次确认/合并标记跳证据链/按筛选导出 | 215 |
| C12 | `frontend/src/pages/Duplicates.tsx` | **P3 重复审核**：组列表（得分降序+待处理角标）+ 组内 2~N 条并排全字段 + 差异高亮 + 4 类判定理由 + 合并/拆分/忽略/稍后 + 合并历史 Tab + 撤销 | 250 |
| C13 | `frontend/src/pages/ImportCenter.tsx` | **P4 导入中心**：手动上传（拖拽多文件/进度/逐文件结果/失败原因下载） / 截图 OCR（校对表增删改→确认入账） / 导入历史（时间线 + 回滚） 三 Tab | 265 |
| C14 | `frontend/src/pages/Settings.tsx` | **P5 配置中心**：邮箱与规则（IMAP 表单 + 测试连接 + 规则 CRUD + 拉取周期 + 立即拉取 + 拉取日志） / 分类规则（关键词映射 + 优先级 + 命中预览） / 检测参数（窗口/阈值/权重滑块） 三子页 + 密码本管理 | 290 |
| C15 | `frontend/src/index.css` | Tailwind 指令 + MUI 基线冲突修复 + 少量全局样式 | 42 |

### 2.4 测试与 fixtures（5）

| # | 相对路径 | 职责 | 预估行数 |
| --- | --- | --- | --- |
| D1 | `backend/tests/conftest.py` | 临时 `DATA_DIR` + 独立 SQLite + `TestClient` + fixtures 路径 + **默认关闭调度与 OCR** 的 fixture | 95 |
| D2 | `backend/tests/fixtures/` | **脱敏合成样例目录**（禁止提交真实账单）：`wechat.csv`、`alipay.csv`、`alipay.xlsx`、`cmb.csv`、`cmb.xlsx`、`cmb.pdf`（文本表格）、`boc_statement.pdf`（多页中行流水）、`boc_statement_encrypted.pdf`（RC4-40/R3 加密，口令 123456）、`wechat_screenshot.png`、`encrypted_bills.zip`、`labels.json`（人工标注基准）、`make_fixtures.py`（生成脚本） | 目录 |
| D3 | `backend/tests/test_parsers.py` | 三家说明头/编码/列名别名/金额 Decimal/方向/退款/还款/PDF 表格/加密 ZIP 断言（对应 B1/B4） | 180 |
| D4 | `backend/tests/test_pipeline.py` | 幂等（B2/B3）、归一化、分桶打分（C1/C2）、并查集成组、合并（C3/C4）、撤销（C5）、无自动删除（C6）、统计口径（D1/D2）、CSV 导出（D4） | 240 |
| D5 | `backend/tests/test_api.py` | 各端点 200 / 错误码、访问口令（F1/F2）、OCR 降级（5001/5002）、邮箱配置脱敏、`/api/health` | 165 |

---

## 3. 数据模型与接口

### 3.1 SQLite 表结构总览

| # | 表名 | 用途 | 关键约束 |
| --- | --- | --- | --- |
| 1 | `imports` | 导入批次 + **文件 SHA-256 哈希**（幂等键）+ 逐文件计数 | `file_hash` 唯一 |
| 2 | `raw_transactions` | **原始行保真层，永不物理删除** | `(import_id, source_row_no)` 唯一 |
| 3 | `transactions` | 归一化层（与 raw 1:1）+ 软删除 + 所属组 | `raw_id` 唯一；`(source, raw_serial_no)` 部分唯一 |
| 4 | `duplicate_groups` | 疑似重复组 + 状态机 + 得分 + 判定理由 + 代表行 | `status` CHECK |
| 5 | `duplicate_group_members` | 组成员与角色 | `(group_id, txn_id)` 唯一 |
| 6 | `duplicate_suppressions` | 拆分/忽略后的配对抑制（**补充表**） | `(txn_a_id, txn_b_id)` 唯一 |
| 7 | `merge_audits` | 审计（**append-only**）+ 前后快照 → 撤销依据 | 只 INSERT，不 UPDATE/DELETE |
| 8 | `mail_config` | IMAP 单行配置（凭据密文） | `id=1` 固定 |
| 9 | `mail_rules` | 发件人 / 主题 / 附件 / 来源规则 | `priority` 排序 |
| 10 | `mail_logs` | 拉取日志 + `processed_uids`（替代改已读态的幂等凭证） | — |
| 11 | `category_rules` | 关键词 → 分类 / 优先级 / 命中数 | — |
| 12 | `settings` | 检测参数、权重、时区、口径文案、OCR/邮件参数 | `key` 主键 |
| 13 | `secrets` | 加密密码本（ZIP/PDF 密码，Fernet 密文） | `name` 唯一 |
| 14 | `ocr_jobs` | OCR 任务状态 / 耗时 / 错误码 / 原始文本 | — |
| 15 | `ocr_candidates` | OCR 候选交易（校对表持久化，可增删改） | `job_id` 索引 |
| V | `v_effective_transactions` | **有效口径 VIEW**（统计/明细/导出唯一数据源） | 见 §3.3 |

> PRD/主理人要求的 11 张表全部覆盖；补充 4 张（抑制表、密码本、OCR 任务、OCR 候选）用于让「不再提示」「加密附件」「校对表刷新不丢」变得可直接实现。

### 3.2 逐表字段定义

**① `imports`**

| 字段 | 类型 | 约束 / 索引 | 说明 |
| --- | --- | --- | --- |
| `id` | INTEGER | PK AUTOINCREMENT | 批次 ID |
| `channel` | TEXT | NOT NULL, CHECK IN (`file`,`mail`,`ocr`,`manual`) | 导入通道 |
| `source_hint` | TEXT | — | 用户指定或自动识别的来源 |
| `file_name` | TEXT | NOT NULL | 原始文件名 |
| `file_hash` | TEXT | NOT NULL, **UNIQUE `uk_imports_file_hash`** | 文件 SHA-256，文件级幂等 |
| `file_size` | INTEGER | — | 字节数 |
| `status` | TEXT | NOT NULL, CHECK IN (`pending`,`parsing`,`success`,`partial`,`failed`,`revoked`), INDEX | 批次状态 |
| `total_rows` / `inserted_rows` / `skipped_rows` / `failed_rows` | INTEGER | NOT NULL DEFAULT 0 | 逐文件计数 |
| `error_detail` | TEXT | JSON 数组 | 逐行失败原因（可下载） |
| `triggered_by` | TEXT | CHECK IN (`manual`,`schedule`,`ocr_commit`) | 触发方式 |
| `started_at` / `finished_at` / `created_at` | TEXT | ISO8601，INDEX(`created_at`) | 时间 |
| `is_revoked` | INTEGER | NOT NULL DEFAULT 0 | 回滚标记（软删除） |

**② `raw_transactions`（永不物理删除）**

| 字段 | 类型 | 约束 / 索引 | 说明 |
| --- | --- | --- | --- |
| `id` | INTEGER | PK AUTOINCREMENT | — |
| `import_id` | INTEGER | NOT NULL, FK→`imports.id`, INDEX | 所属批次 |
| `source_row_no` | INTEGER | NOT NULL, **UNIQUE(`import_id`,`source_row_no`)** | 源文件行号 |
| `file_hash` | TEXT | INDEX | 冗余便于追溯 |
| `raw_serial_no` | TEXT | INDEX `idx_raw_serial` | 原始流水号 |
| `original_direction` | TEXT | — | 原始收支字样（支出/收入/不计收支/退款） |
| `original_amount_signed` | TEXT | — | 原始金额串（含 `+/-`、`¥`） |
| `occurred_at_raw` | TEXT | — | 原始时间串 |
| `raw_payload` | TEXT | NOT NULL, JSON | **原始整行键值完整保真**（证据链） |
| `created_at` | TEXT | ISO8601 | — |
| `is_revoked` | INTEGER | DEFAULT 0 | 回滚标记（仍不物理删） |

**③ `transactions`（归一化，1:1 于 raw）**

| 字段 | 类型 | 约束 / 索引 | 说明 |
| --- | --- | --- | --- |
| `id` | INTEGER | PK AUTOINCREMENT | — |
| `raw_id` | INTEGER | NOT NULL, **UNIQUE** FK→`raw_transactions.id` | 1:1 |
| `import_id` | INTEGER | NOT NULL, FK, INDEX | — |
| `occurred_at` | TEXT | NOT NULL, ISO8601 带 `+08:00`, INDEX | 展示时间 |
| `occurred_ts` | INTEGER | NOT NULL, epoch 秒, INDEX | 时间窗/时间差计算 |
| `occurred_date` | TEXT | NOT NULL, `YYYY-MM-DD`, **复合索引 `idx_bucket(amount_cent, occurred_date)`** | 分桶 + 月度分组 |
| `amount_cent` | INTEGER | NOT NULL, **CHECK(`amount_cent >= 0`)** | 金额（分），**恒正** |
| `direction` | TEXT | NOT NULL, CHECK IN (`expense`,`income`,`neutral`), INDEX | 方向独立 |
| `merchant` | TEXT | — | 商户 / 对方 |
| `title` | TEXT | — | 商品标题 |
| `source` | TEXT | NOT NULL, INDEX（**库层不写 CHECK**，取值由 `schemas.SOURCE_VALUES` 在应用层校验） | 来源渠道（v3 新增中国银行 `boc`，见 §4.1.3） |
| `payment_method` | TEXT | — | 支付方式（含卡尾号） |
| `raw_serial_no` | TEXT | **部分唯一索引**（见下） | 行级幂等 |
| `category` | TEXT | NOT NULL DEFAULT `其他` | 分类 |
| `category_manual` | INTEGER | DEFAULT 0 | 手工覆盖标记（规则重算时保护） |
| `note` | TEXT | — | 备注 |
| `duplicate_group_id` | INTEGER | FK→`duplicate_groups.id`, INDEX | 当前所属组（可空 = 独立） |
| `is_deleted` / `is_revoked` | INTEGER | DEFAULT 0 | **软删除 / 导入回滚**，视图过滤 |
| `created_at` / `updated_at` | TEXT | ISO8601 | — |

> 行级幂等关键 DDL：`CREATE UNIQUE INDEX uk_txn_serial ON transactions(source, raw_serial_no) WHERE raw_serial_no IS NOT NULL AND raw_serial_no <> '';`（对应验收 B3）。

**④ `duplicate_groups`**

| 字段 | 类型 | 约束 / 索引 | 说明 |
| --- | --- | --- | --- |
| `id` | INTEGER | PK AUTOINCREMENT | 组 ID |
| `status` | TEXT | NOT NULL, CHECK IN (`pending`,`merged`,`split`,`ignored`,`undone`), INDEX | 状态机 |
| `score` | REAL | NOT NULL | 组内**最大边得分**（列表降序） |
| `min_score` | REAL | — | 组内最小边得分（展示） |
| `reasons` | TEXT | JSON 数组 | 每条边的判定理由（金额相同 / 时间差 X 天 / 相似度 X% / 跨来源 / 各分项得分） |
| `representative_txn_id` | INTEGER | — | `merged` 时的代表行 |
| `decided_by` | TEXT | — | `user` / `system`（system 仅 detect） |
| `created_at` / `updated_at` / `decided_at` | TEXT | ISO8601 | — |

**⑤ `duplicate_group_members`**

| 字段 | 类型 | 约束 / 索引 | 说明 |
| --- | --- | --- | --- |
| `id` | INTEGER | PK | — |
| `group_id` | INTEGER | NOT NULL, FK, **UNIQUE(`group_id`,`txn_id`)** | — |
| `txn_id` | INTEGER | NOT NULL, FK→`transactions.id`, INDEX | — |
| `role` | TEXT | CHECK IN (`representative`,`member`) | 代表/成员 |
| `joined_score` | REAL | — | 加入该组时的边得分 |
| `created_at` | TEXT | ISO8601 | — |

**⑥ `duplicate_suppressions`（补充）**

| 字段 | 类型 | 约束 / 索引 | 说明 |
| --- | --- | --- | --- |
| `id` | INTEGER | PK | — |
| `txn_a_id` / `txn_b_id` | INTEGER | NOT NULL, **UNIQUE(`txn_a_id`,`txn_b_id`)**，规范化 `a < b` | 被抑制的配对 |
| `reason` | TEXT | `split` / `ignore` | — |
| `group_id` | INTEGER | — | 来源组 |
| `created_at` | TEXT | ISO8601 | 「取消忽略」时删除该行 → 可重新检测 |

**⑦ `merge_audits`（append-only）**

| 字段 | 类型 | 约束 / 索引 | 说明 |
| --- | --- | --- | --- |
| `id` | INTEGER | PK AUTOINCREMENT | 审计 ID（撤销入口） |
| `group_id` | INTEGER | NOT NULL, INDEX | — |
| `action` | TEXT | NOT NULL, CHECK IN (`detect`,`merge`,`split`,`ignore`,`unignore`,`undo`,`revoke_import`,`edit`,`delete`) | 操作类型 |
| `actor` | TEXT | NOT NULL | `user` / `system` |
| `score` | REAL | — | 规则得分 |
| `reasons` / `member_ids` | TEXT | JSON | 判定理由 / 组内成员 |
| `before_snapshot` / `after_snapshot` | TEXT | JSON | **合并前后组、成员、交易字段完整快照**（C4/C5） |
| `note` | TEXT | — | 用户备注 |
| `created_at` | TEXT | ISO8601, INDEX | 操作时间 |

**⑧ `mail_config`（单行 `id=1`）**

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `id` | INTEGER | PK CHECK(`id=1`) | 固定单行 |
| `host` / `port` / `use_ssl` | TEXT / INTEGER / INTEGER | NOT NULL / DEFAULT 993 / DEFAULT 1 | IMAP over SSL |
| `username` | TEXT | NOT NULL | 邮箱账号 |
| `password_enc` | TEXT | — | **Fernet 密文**；API 只返回 `has_password`，绝不回显 |
| `folder` | TEXT | DEFAULT `INBOX` | 文件夹 |
| `enabled` | INTEGER | DEFAULT 0 | 是否启用定时拉取 |
| `interval_minutes` | INTEGER | DEFAULT 30 | 拉取周期 |
| `sender_whitelist` / `subject_keywords` / `attachment_exts` | TEXT | JSON 数组 | 发件人 / 主题规则 / 附件扩展名 |
| `last_pull_at` / `created_at` / `updated_at` | TEXT | ISO8601 | — |

**⑨ `mail_rules`**

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `id` | INTEGER | PK | — |
| `name` | TEXT | — | 规则名 |
| `rule_type` | TEXT | CHECK IN (`sender`,`subject`,`attachment_ext`,`source_hint`) | 类型 |
| `pattern` | TEXT | NOT NULL | 匹配串 / 关键字 |
| `source_hint` | TEXT | `wechat`/`alipay`/`cmb`/`boc`/`ocr`/`manual` | 命中后来源提示 |
| `priority` / `enabled` | INTEGER | DEFAULT 0 / DEFAULT 1 | 优先级 / 开关 |
| `created_at` | TEXT | ISO8601 | — |

**⑩ `mail_logs`**

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `id` | INTEGER | PK | — |
| `started_at` / `finished_at` | TEXT | ISO8601, INDEX(`started_at`) | — |
| `status` | TEXT | CHECK IN (`success`,`partial`,`failed`) | — |
| `trigger` | TEXT | CHECK IN (`schedule`,`manual`,`test`) | — |
| `fetched_mail_count` / `matched_count` / `downloaded_count` / `imported_count` / `skipped_count` | INTEGER | DEFAULT 0 | 计数 |
| `import_ids` | TEXT | JSON | 本次产生的导入批次 |
| `processed_uids` | TEXT | JSON | **已处理邮件 UID 集合**（`BODY.PEEK` 不改已读态，靠此实现幂等拉取） |
| `error_detail` | TEXT | — | 明确失败原因 |

**⑪ `category_rules`**

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `id` | INTEGER | PK | — |
| `keyword` | TEXT | NOT NULL | 关键词 |
| `category` | TEXT | NOT NULL | 目标分类（枚举内） |
| `match_field` | TEXT | CHECK IN (`merchant`,`title`,`both`) DEFAULT `both` | 匹配字段 |
| `priority` / `enabled` / `hit_count` | INTEGER | DEFAULT 0 / 1 / 0 | 优先级 / 开关 / 命中数 |
| `created_at` / `updated_at` | TEXT | ISO8601 | — |

**⑫ `settings`**

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `key` | TEXT | PK | 配置键 |
| `value` | TEXT | JSON 或标量字符串 | 配置值 |
| `updated_at` | TEXT | ISO8601 | — |

> 默认键：`time_window_days=3`、`similarity_threshold=0.75`、`weights={amount:0.30,time:0.15,text:0.30,cross:0.20,method:0.05}`、`same_source_penalty=0.85`、`timezone=Asia/Shanghai`、`currency=CNY`、`stat_caliber_text`（口径文案）、`ocr_provider=rapidocr`、`ocr_timeout_seconds=10`、`ocr_unload_after_seconds=300`、`mail_pull_interval_minutes=30`（上限 10080 = 7 天）、`zip_auto_crack=true`、`zip_auto_crack_digits=6`。

**⑬ `secrets`（加密密码本）**

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `id` | INTEGER | PK | — |
| `name` | TEXT | NOT NULL **UNIQUE** | 密码条目名（API 只回名称与 `has_value`） |
| `kind` | TEXT | CHECK IN (`zip`,`pdf`) | 用途 |
| `secret_enc` | TEXT | NOT NULL | **Fernet 密文**，绝不回显 |
| `created_at` | TEXT | ISO8601 | — |

**⑭ `ocr_jobs`**

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `id` | INTEGER | PK | — |
| `import_id` | INTEGER | commit 后回填 | 关联导入批次 |
| `image_path` | TEXT | — | `data/uploads/ocr/` 本地路径 |
| `provider` | TEXT | — | 使用的 Provider |
| `status` | TEXT | CHECK IN (`pending`,`running`,`succeeded`,`failed`,`fallback_manual`,`committed`) | — |
| `duration_ms` | INTEGER | — | 耗时 |
| `error_code` | TEXT | — | `5001` 依赖缺失 / `5002` 识别失败或超时 |
| `raw_ocr_text` | TEXT | JSON | 原始文本行（可追溯） |
| `created_at` / `finished_at` | TEXT | ISO8601 | — |

**⑮ `ocr_candidates`**

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `id` | INTEGER | PK | — |
| `job_id` | INTEGER | NOT NULL, FK, INDEX | 所属任务 |
| `occurred_at` / `amount_cent` / `direction` / `merchant` / `title` / `source` / `payment_method` / `raw_serial_no` / `category` / `note` | — | 同统一 12 字段 | **与 `transactions` 同构**，便于直接送入导入管线 |
| `confidence` | REAL | — | OCR 置信度（校对表展示） |
| `row_status` | TEXT | CHECK IN (`pending`,`edited`,`confirmed`,`dropped`) | 校对状态 |
| `created_at` | TEXT | ISO8601 | — |

### 3.3 有效口径视图 `v_effective_transactions`（硬约束）

**所有看板指标、明细列表、CSV 导出必须且只能查询此 VIEW**（§7.10 / 验收 D1/D2/D4）。

```sql
CREATE VIEW v_effective_transactions AS
SELECT t.*
FROM transactions t
LEFT JOIN duplicate_groups g
       ON g.id = t.duplicate_group_id
      AND g.status = 'merged'
WHERE t.is_deleted = 0
  AND t.is_revoked = 0
  AND t.direction <> 'neutral'          -- 还款/转账不计收支、不进占比分母
  AND (g.id IS NULL OR g.representative_txn_id = t.id);
```

| 场景 | 视图行为 | 依据 |
| --- | --- | --- |
| 独立记录 / 组状态 `pending`、`split`、`ignored`、`undone` | `g.id IS NULL` → **全部保留**（未确认前统计不变） | 系统不自动改动口径 |
| 组状态 `merged` | 仅 `representative_txn_id` 那条保留 → **统计只计 1 笔** | C3 |
| `direction='neutral'` | 排除 | D-Q4 |
| `is_deleted=1` / `is_revoked=1` | 排除（软删除，原始行仍在表中） | 1.3 核心约束 |
| 撤销合并 | 组置 `undone` → LEFT JOIN 不再命中 → 成员全部回到视图 → **统计恢复 N 笔** | C5 |

> 证据链：审核页展示原始行时**直接查 `raw_transactions` / `transactions` 全表**（不过视图），保证「合并后原始条数不变、可逐条查看」。

### 3.4 重复检测算法规格（可执行）

#### 3.4.1 七条硬门槛（任一不满足即淘汰，不打分、不成边）

| 编号 | 条件 |
| --- | --- |
| G1 | `a.amount_cent == b.amount_cent`（金额严格相等，整数「分」比较） |
| G2 | `abs(a.occurred_ts - b.occurred_ts) <= time_window_days * 86400`（默认 3 天，可配） |
| G3 | `a.direction == b.direction` 且 `a.direction != 'neutral'`（neutral 不参与检测） |
| G4 | 两笔均 `is_deleted=0 AND is_revoked=0` |
| G5 | 两笔不属于同一 `status='merged'` 组；且规范化 `(min(id),max(id))` **不在** `duplicate_suppressions` |
| G6 | `NOT (a.source == b.source AND a.raw_serial_no 非空 AND b.raw_serial_no 非空 AND 二者不等)` —— 同渠道不同流水号 = 两笔真实消费（Q7 防误判） |
| G7 | `raw_serial_no` 相同且非空 → 导入阶段幂等已跳过，**不进入检测/审核**（D-Q7） |

#### 3.4.2 分桶（避免 O(n²)）

- 依赖复合索引 `idx_bucket(amount_cent, occurred_date)`。
- 对每条目标交易 `t` 只查同金额、相邻 ±w 日桶：

```sql
SELECT * FROM transactions
WHERE amount_cent = :amount_cent
  AND occurred_date BETWEEN date(:occurred_date, '-' || :w || ' days')
                        AND date(:occurred_date, '+' || :w || ' days')
  AND is_deleted = 0 AND is_revoked = 0 AND direction <> 'neutral'
  AND id > :t_id;          -- 保证无向边只生成一次
```

- **增量模式**（默认，导入后触发）：仅对本次 `imports.inserted_rows` 对应的新 `txn_id` 集合逐条查桶。
- **全量模式**（参数变更后由用户手动触发）：按 `id` 升序遍历全表逐条查桶，仍是 `O(n·k)`。
- **复杂度**：n 条记录、桶内平均 k 条（个人账单通常 k<5）→ `O(n·k)`；1 万条时约 5 万次比较，相比 `O(n²)` 的 5000 万次降低 3 个数量级。

#### 3.4.3 打分公式（权重存 `settings`，可配）

| 分项 | 计算 | 默认权重 |
| --- | --- | --- |
| `S_amount` | `1.0`（G1 已保证相等，作为基线） | `w_amount = 0.30` |
| `S_time` | `1 - 0.5 * min(1, abs(Δts) / (w * 86400))` → Δ=0 时 1.0，Δ=窗口边界时 0.5 | `w_time = 0.15` |
| `S_text` | `difflib.SequenceMatcher(None, norm(a.merchant+' '+a.title), norm(b.merchant+' '+b.title)).ratio()`；`norm()` = 全角转半角 + 去空白标点 + 去「支付/付款/商户/有限公司/消费/交易」等噪声词 + 小写 | `w_text = 0.30` |
| `S_cross` | `1.0 if a.source != b.source else 0.0` | `w_cross = 0.20` |
| `S_method` | `0.5 if 支付方式有共同卡尾号/账户标识 else 0.0` | `w_method = 0.05` |

```
score = w_amount*S_amount + w_time*S_time + w_text*S_text + w_cross*S_cross + w_method*S_method
if a.source == b.source:  score *= same_source_penalty        # 默认 0.85，抑制同源误判
成边条件: score >= similarity_threshold                        # 默认 0.75
```

每条边写入 `reasons`：`金额相同 / 时间差 X 天 / 文本相似度 X% / 是否跨来源 / 支付方式交集 / 各分项得分`（前端差异高亮与「判定理由」的数据源）。

**样例演算（对应验收）**

| 场景 | 演算 | 结果 |
| --- | --- | --- |
| **C1** 微信 38.00（D0）+ 招行 38.00（D+3），商户文本相似 0.60，共同招行卡尾号 | `0.30 + 0.15×0.5 + 0.30×0.60 + 0.20×1.0 + 0.05×0.5 = 0.780` | `≥0.75` → **成组** ✓ |
| **C2-1** 金额 38.00 vs 39.00 | G1 淘汰 | 不成组 ✓ |
| **C2-2** 时间差 4 天（w=3） | G2 淘汰 | 不成组 ✓ |
| **Q7 反例** 同渠道同金额同日两笔、流水号不同 | G6 直接淘汰 | 不成组 ✓ |
| **Q7 反例** 同上但均无流水号 | 同源满分 `0.30+0.15+0.30+0+0=0.75`，乘 `0.85` → `0.6375` | `<0.75` → 不成组 ✓ |

#### 3.4.4 组聚合（并查集 Union-Find）与状态机

1. 所有达阈值的边 → `union(a.id, b.id)`；**每个连通分量 = 一个疑似重复组**。
2. `group.score = max(边得分)`（列表降序）、`group.min_score = min(边得分)`、`group.reasons = 全部边理由 JSON 数组`（证据链）。
3. **代表行默认取 `occurred_ts` 最小者**（真实消费发生时间），用户合并时可显式指定 `representative_txn_id`。
4. **增量并入**：若新交易与某个 `pending` 组成员连边 → 并入该组（更新成员/理由/得分），不新建组；若目标组已 `merged` → 不并入，新交易单独成组等待人工。
5. **状态机**：`(独立)` → `pending` → `merged | split | ignored`；`split` / `ignore` 同时写 `duplicate_suppressions`；`unignore` 删除抑制行并回 `pending`；`undo` 组置 `undone` + 解除成员关联 + 清代表行 → 成员回到独立、可再次检测。
6. **只读保证（C6）**：检测阶段**只读 `transactions`**，只写 `duplicate_groups` / `duplicate_group_members` / `duplicate_suppressions` / `merge_audits(action=detect)`；**绝不 UPDATE / DELETE 任何交易行**；自动合并统一走 `AutoMergeService` 单一入口且同样只写控制面表，代码中不存在静默删除路径（可用 grep 断言）。

### 3.5 解析器注册表与四家表头兼容策略

**注册表协议**（`parsers/__init__.py`）

| 元素 | 定义 |
| --- | --- |
| `PARSER_REGISTRY` | `dict[str, ParserFn]`，键为 `Source` 枚举值 |
| `register(source)` | 装饰器，新增来源只需新增一个解析函数 + 一句注册 |
| `ParserFn` | `Callable[[Path, ParseContext], ParseResult]`，`ParseContext` 含 `source_hint` / `zip_password` / `pdf_password` / `import_id` |
| `detect_source(filename, head_bytes)` | 优先按文件名关键字 + 表头特征字符识别；失败回退 `source_hint`；仍失败报 `2002` |
| `source_text_probe(path, password="")` | 抽 PDF 首页文本供来源识别；带打开口令的 PDF 传入口令后也能拿到正文特征，抽不到返回空串 |
| `ParseResult` | `{source, rows: list[RawRow], warnings: list[str], meta: {header_row, encoding, sheet, total_lines}}` |
| `RawRow` | 统一 12 字段 dict + `raw_payload`（原始整行 JSON）+ `source_row_no` + `original_direction` + `original_amount_signed` |
| 异常 | 解析失败抛 `ParseError(code=2002, reason)`，逐文件记录、不中断批次 |

**四家常见导出表头兼容策略**（`parsers/common.py` 提供通用能力，`builtin.py` 实现四家函数）

| 来源 | 常见形态与表头 | 兼容策略 |
| --- | --- | --- |
| **微信支付** | CSV（UTF-8-BOM 或 GBK），**前 ~16 行为说明头**（「微信支付账单明细」「导出时间」「微信号」…），真表头含 `交易时间 / 交易类型 / 交易对方 / 商品 / 收/支 / 金额(元) / 支付方式 / 当前状态 / 交易单号 / 商户单号 / 备注` | 逐行扫描定位**同时含「交易时间」与「金额」**的行作为 `header_row`，跳过之前所有说明行；编码按 `utf-8-sig → gbk → utf-8` 依次尝试；`金额(元)` 去 `¥` 与千分位后转 `Decimal`；`收/支` → `expense/income/neutral`；交易类型含「退款」→ `direction=income` + `category=退款`，**原始方向写入 `original_direction`**；`交易单号` 作 `raw_serial_no` |
| **支付宝** | CSV / XLSX，**多行说明头**（「支付宝交易明细」「账号」「起始日期」…），列名版本差异大：`交易号 / 商家订单号 / 交易创建时间 / 付款时间 / 最近修改时间 / 交易来源地 / 类型 / 交易对方 / 商品名称 / 金额（元） / 收/付款方式 / 交易状态 / 资金状态` | **列名别名映射表**（多版本列名 → 统一字段），按「关键列集合」而非固定列序定位表头；XLSX 用 `openpyxl(read_only=True)` 逐行找表头；金额取「金额（元）/金额」；方向由「收/支」或「资金状态」判定；`转账 / 还款 / 余额宝 / 花呗还款` 等 → `neutral`；`交易号` 作 `raw_serial_no` |
| **招行信用卡** | CSV / XLSX / **PDF 文本表格**；常见列 `交易日期 / 记账日期 / 交易摘要 / 交易金额 / 卡号末四位 / 交易币种` 或 `交易日 / 记账日 / 摘要 / 金额 / 余额` | 别名映射（`交易日\|交易日期\|日期`、`交易摘要\|摘要\|商户名称`、`人民币金额\|金额\|交易金额`）；**优先取「交易日」为 `occurred_at`，记账日仅存 `raw_payload`**（缓解入账滞后 1~3 天，保证落在 ±3 天窗口内）；金额带 `-`/`+` 或「借/贷」标识方向；摘要含 `还款 / 自动还款 / 转账` → `neutral`；PDF 用 `pdfplumber.extract_tables()` 按列位置映射，可选 `password`；对无边框/扫描件提取失败给出明确原因并引导改走 CSV/XLSX 或截图 OCR 通道 |
| **中国银行** | **PDF 文本表格（常带打开口令）**，每页 15 行且**每页重复表头**；列固定为 `记账日期 / 记账时间 / 币别 / 金额 / 余额 / 交易名称 / 渠道 / 网点名称 / 附言 / 对方账户名 / 对方卡号/账号 / 对方开户行` | `_normalize_boc_pdf_rows()` 预处理：**「记账日期 + 记账时间」合成完整时间**（表头改名 `交易时间` 以命中 `occurred_at` 别名，否则时间恒为 00:00:00）；`-------------------` / `----------` 占位符归一化为空串；单元格内换行合并（中文之间不插空格）；**重复表头行与页首「借方发生数/贷方发生数/行数」汇总行清空**（不删除，保留源行号，也不产生 ROW_SKIPPED 噪音）。金额口径 `-` = 支出、**无符号 = 收入**（`unsigned_means_income=True`）；方向判定额外开 `bank_statement_symbol=True`，优先级为 **金额符号 > 渠道词**：正数默认 `income`（工资 / 奖金 / 他人转入，哪怕交易类型写着「跨行转账」；例外：带 `本人账户互转` 标记的行，以及**支付账户提现回卡**——对方账户名剥前缀后恰好是钱包渠道本身（`WALLET_CHANNEL_MERCHANTS`：支付宝 / 财付通 / 微信 / 微信支付）或摘要/交易名称含「提现」，如「支付宝余额提现」「网上快捷提现」，由 `is_wallet_withdrawal()` 判定，均 `neutral/转账`）；负数且语义为还款 / 提现 / 充值 / 转账 / 互转（`BANK_MOVEMENT_KEYWORDS`，钱在自己名下搬位置）保持 `neutral`；**负数且 `对方账户名` 剥掉渠道前缀后恰好是支付渠道本身**（`PAYMENT_CHANNEL_MERCHANTS`：支付宝 / 财付通 / 微信 / 微信支付 / 云闪付 / 银联）→ 从卡里充值到支付账户，同样 `neutral/转账`（必须整串相等，`财付通-扫二维码付款`、`支付宝-示例丁` 仍是消费）；其余负数 → `expense`；退款始终 `income/退款`。两类资金搬移在解析阶段就识别：`parse_boc` 用 `_boc_holder_name()` 从首页 `客户姓名：` 抽持卡人姓名，预处理把**`对方账户名 == 持卡人姓名`** 的**正负双向**行都标记 `本人账户互转`（保留原始附言；抽不到姓名则整条规则不启用，不能猜；只按人名字数判断会把真实人情往来吞成 neutral），`classify_direction` 对带标记的行（无论正负）一律归 `neutral/转账`——正数是从自己另一个银行账户转入，不是收入（旧版本只标记负数行、把正数转入算成 income，历史数据由启动时 `self_transfer.repair_legacy_self_transfers()` 改判并写审计：从带标记行与 `uploads` 中行 PDF 推断持卡人姓名，推断成功（或库里已无中行收入行）才落一次性标记 `self_transfer_repair_v3`，推断不出则跳过并下次启动重试；支付账户提现回卡不依赖持卡人姓名，同样会被历史修复改判）。该口径落在 `classify_direction(..., amount_raw=..., bank_statement_symbol=True)` 里，由 `build_raw_row` 复用——**两个入口结论必须一致**，否则外部脚本直接调 `classify_direction` 抽查时会得到旧的 neutral 分布。**不能只按关键词判方向**——真实流水的工资挂在「跨行转账」下，会被整体误判为 neutral（实测 19 笔、约 8.1 万元收入被吞）；`交易名称` → 交易类型、`附言` → 摘要 `title`、`对方账户名` → `merchant`；无流水号列，`raw_serial_no=None`，幂等只靠文件 SHA-256 |
| **加密 PDF / ZIP 的口令** | 中行 PDF 为 `PDF Standard /V 1 /R 3 /Length 40` | `read_pdf_rows()` 把「口令错误 / 需要口令」与「解析失败」分开：捕获 pdfminer `PDFPasswordIncorrect`（pdfplumber 会包一层 `PdfminerException`，沿异常链识别）→ **2004**「PDF 已加密，需要正确的打开口令」，其余 → 2002。口令候选来自密码本全部 `pdf:*` 条目（**逐条尝试**，不是只取第一条）：`MailService.pull()` 用第一条口令导入，报 2004 的文件换下一条候选重试；附件**全部**导入失败时**不写幂等标记**，下一轮自动重试 |

**统一输出**：四家函数均返回同一 `ParseResult`；`Normalizer` 把 `RawRow` 映射为 `transactions` 的 12 字段，写 `amount_cent`（整数分）、`occurred_at/occurred_ts/occurred_date` 三列，并把原始整行写入 `raw_transactions.raw_payload`（证据链）。

**脱敏合成 fixtures（D2，工程师必须产出）**：`make_fixtures.py` 生成上述四家全部形态（含 GBK 编码的微信 CSV、多说明头支付宝 XLSX、招行 PDF 文本表格、**多页中行流水 PDF 及其 RC4-40/R3 加密件**、加密 ZIP、截图 PNG）+ `labels.json` 人工标注基准（用于 B1「解析成功率 ≥95%」计算）。**禁止提交真实账单**。

### 3.6 Pydantic 模型与枚举（`schemas.py`）

| 类别 | 模型 |
| --- | --- |
| 统一响应 | `ApiResponse[T]` = `{code:int, data:T, message:str}`；`BizError(code, message, http_status)` |
| 枚举 | `Source(wechat/alipay/cmb/boc/ocr/manual)`、`Direction(expense/income/neutral)`、`Category(餐饮/交通/购物/居住/娱乐/医疗/教育/转账/还款/收入/其他/退款)`、`GroupStatus(pending/merged/split/ignored/undone)`、`ImportStatus(pending/parsing/success/partial/failed/revoked)`、`ImportChannel(file/mail/ocr/manual)`、`AuditAction(detect/merge/split/ignore/unignore/undo/revoke_import/edit/delete)` |
| 解析层 | `RawRow`、`ParseResult`、`ParseWarning` |
| 导入 | `ImportFileResult`、`ImportBatchResult`、`ImportOut`、`RevokeResult` |
| 明细 | `TransactionOut`（`amount` 为元字符串 2 位小数）、`TransactionPatch`、`TransactionQuery`、`RawTransactionOut` |
| 重复 | `DuplicateReason`、`DuplicateMemberOut`、`DuplicateGroupOut`、`DuplicateGroupDetail`、`ScanRequest`、`ScanResult`、`MergeRequest`、`DecideRequest`、`AuditOut`、`UndoResult` |
| 统计 | `StatsOverview`、`MonthlyPoint`、`CategorySlice`、`SourceSlice`、`MerchantTop` |
| 邮箱 | `MailConfigOut`（**无明文密码**，仅 `has_password` + 掩码）、`MailConfigIn`、`MailRuleIn/Out`、`MailLogOut`、`MailPullResult`、`TestConnectionResult` |
| OCR | `OcrProviderOut`、`OcrJobOut`、`OcrCandidateOut`、`OcrCandidatePatch`、`OcrCommitRequest` |
| 配置 | `SettingsOut/In`、`CategoryRuleIn/Out`、`CategoryRulePreview`、`SecretOut/In`、`MetaEnumsOut` |

### 3.7 REST API 清单

**统一约定**：前缀 `/api`；响应 `{code, data, message}`，`code=0` 成功；分页 `?page=1&size=20` → `data={items,total,page,size}`；筛选参数跨端点同名：`start_date, end_date, sources, categories, directions, min_amount, max_amount, keyword, only_merged`。

#### 3.7.1 元信息 / 健康

| 方法 | 路径 | 入参 | 出参 `data` | 主要错误码 |
| --- | --- | --- | --- | --- |
| GET | `/api/health` | — | `{status, version, storage_path, ocr_available, mail_configured, access_required}` | — |
| GET | `/api/meta/enums` | — | 全部枚举 + `stat_caliber_text`（统计口径文案） | — |

#### 3.7.2 导入与历史

| 方法 | 路径 | 入参 | 出参 `data` | 主要错误码 |
| --- | --- | --- | --- | --- |
| POST | `/api/imports/upload` | multipart `files[]`, `source_hint?`, `zip_password?`, `pdf_password?` | `ImportBatchResult`（逐文件 `成功/跳过/失败` + `import_id` + 计数） | `1001, 2001, 2002, 2003, 2004` |
| GET | `/api/imports` | `page,size,channel,status` | 导入历史分页 | `1001` |
| GET | `/api/imports/{id}` | — | 批次明细（含逐行失败原因） | `3001`(不存在) |
| POST | `/api/imports/{id}/revoke` | — | `{affected_rows}` 软删除回滚 | `3001`（已合并禁止回滚） |
| GET | `/api/imports/{id}/failures.csv` | — | 失败原因 CSV（UTF-8 BOM） | `3001` |

#### 3.7.3 交易明细 / 统计 / 导出（**全部走 `v_effective_transactions`**）

| 方法 | 路径 | 入参 | 出参 `data` | 主要错误码 |
| --- | --- | --- | --- | --- |
| GET | `/api/transactions` | 统一筛选 + `page,size,sort` | 明细分页 | `1001` |
| PATCH | `/api/transactions/{id}` | `{category?, note?}` | `TransactionOut`（置 `category_manual=1`） | `1001, 3001` |
| DELETE | `/api/transactions/{id}` | — | `{id}` 软删除 | `3001` |
| GET | `/api/transactions/{id}/raw` | — | `RawTransactionOut`（全字段 + `raw_payload`） | `3001` |
| GET | `/api/stats/overview` | 统一筛选 | `{total_income, total_expense, net, count, merged_saved_count, caliber_text}` | `1001` |
| GET | `/api/stats/monthly` | 统一筛选 | `MonthlyPoint[]` | `1001` |
| GET | `/api/stats/by-category` | 统一筛选 | `CategorySlice[]`（合计 100%，不含 neutral） | `1001` |
| GET | `/api/stats/by-source` | 统一筛选 | `SourceSlice[]` | `1001` |
| GET | `/api/stats/top-merchants` | 统一筛选 + `limit` | `MerchantTop[]` | `1001` |
| GET | `/api/exports/transactions.csv` | **同明细筛选** | CSV（UTF-8 BOM，列与口径同看板） | `1001` |

#### 3.7.4 重复审核与审计

| 方法 | 路径 | 入参 | 出参 `data` | 主要错误码 |
| --- | --- | --- | --- | --- |
| GET | `/api/duplicates` | `status,page,size,sort=-score` | 组列表（含待处理角标数） | `1001` |
| GET | `/api/duplicates/{id}` | — | `DuplicateGroupDetail`（并排全字段 + 差异高亮 + 4 类理由 + 证据链） | `3001` |
| POST | `/api/duplicates/scan` | `{mode: incremental\|full}` | `ScanResult{new_groups, scanned_pairs}` | `1001` |
| POST | `/api/duplicates/{id}/merge` | `{representative_txn_id?, note?}` | `DuplicateGroupOut` + `audit_id` | `3001` |
| POST | `/api/duplicates/{id}/split` | `{note?}` | 同上 | `3001` |
| POST | `/api/duplicates/{id}/ignore` | `{permanent?, note?}` | 同上 | `3001` |
| POST | `/api/duplicates/{id}/unignore` | — | 同上（回 `pending`） | `3001` |
| GET | `/api/audits` | `group_id?,page,size` | 审计分页（合并历史 Tab） | `1001` |
| GET | `/api/audits/{id}` | — | `before_snapshot` / `after_snapshot` 详情 | `3001` |
| POST | `/api/audits/{id}/undo` | — | `UndoResult{restored_members, verified}` **一键撤销** | `3002` |

#### 3.7.5 截图 OCR

| 方法 | 路径 | 入参 | 出参 `data` | 主要错误码 |
| --- | --- | --- | --- | --- |
| POST | `/api/ocr/jobs` | multipart `image`, `source_hint?` | `OcrJobOut` + `candidates[]`（同步，超时 10s） | `5001, 5002` |
| GET | `/api/ocr/jobs/{id}` | — | 任务状态 + 候选 | `3001` |
| POST | `/api/ocr/jobs/{id}/candidates` | 候选字段 | **手工新增候选**（降级录入） | `1001` |
| PATCH | `/api/ocr/candidates/{id}` | 候选字段 | 编辑候选 | `1001, 3001` |
| DELETE | `/api/ocr/candidates/{id}` | — | 丢弃候选（置 `dropped`） | `3001` |
| POST | `/api/ocr/jobs/{id}/commit` | `{confirmed_ids[]}` | `{import_id, inserted_rows}` 复用统一导入管线 | `1001, 3001` |
| GET | `/api/ocr/providers` | — | 可用 Provider + 当前状态 / 是否已加载 | — |

#### 3.7.6 邮箱 IMAP

| 方法 | 路径 | 入参 | 出参 `data` | 主要错误码 |
| --- | --- | --- | --- | --- |
| GET | `/api/mail/config` | — | `MailConfigOut`（**脱敏**：`has_password` + 掩码） | — |
| PUT | `/api/mail/config` | `MailConfigIn` | `MailConfigOut`（加密存储） | `1001, 4002` |
| POST | `/api/mail/test` | — | `TestConnectionResult{ok, reason}` | `4001, 4002, 4003` |
| POST | `/api/mail/pull` | `{trigger: manual}` | `MailPullResult{log, import_ids}` | `4001, 4002, 4003` |
| GET | `/api/mail/logs` | `page,size` | `MailLogOut[]` | `1001` |
| GET | `/api/mail/rules` | — | `MailRuleOut[]` | — |
| POST | `/api/mail/rules` | `MailRuleIn` | `MailRuleOut` | `1001` |
| PATCH | `/api/mail/rules/{id}` | `MailRuleIn` | `MailRuleOut` | `1001, 3001` |
| DELETE | `/api/mail/rules/{id}` | — | `{id}` | `3001` |
| POST | `/api/mail/scheduler/reload` | — | `{interval_minutes, enabled}` 应用周期变更 | `4002` |

#### 3.7.7 配置中心

| 方法 | 路径 | 入参 | 出参 `data` | 主要错误码 |
| --- | --- | --- | --- | --- |
| GET | `/api/settings` | — | `SettingsOut`（窗口/阈值/权重/时区/口径文案） | — |
| PUT | `/api/settings` | `SettingsIn` | `SettingsOut`（**变更后提示可全量重扫，不自动重扫**） | `1001` |
| GET | `/api/category-rules` | — | 规则列表（含 `hit_count`） | — |
| POST | `/api/category-rules` | `CategoryRuleIn` | `CategoryRuleOut` | `1001` |
| PATCH | `/api/category-rules/{id}` | `CategoryRuleIn` | `CategoryRuleOut` | `1001, 3001` |
| DELETE | `/api/category-rules/{id}` | — | `{id}` | `3001` |
| POST | `/api/category-rules/preview` | `{keyword, match_field}` | `{hit_count, samples[]}` | `1001` |
| POST | `/api/category-rules/apply` | — | `{updated_rows}` 批量重算（**跳过 `category_manual=1`**） | — |
| GET | `/api/secrets` | — | 密码本列表（**仅名称 + `has_value`**） | — |
| POST | `/api/secrets` | `SecretIn{name, kind, secret}` | `SecretOut`（密文存储） | `1001` |
| DELETE | `/api/secrets/{id}` | — | `{id}` | `3001` |

### 3.8 错误码表

| code | 含义 | HTTP | 出现场景 |
| --- | --- | --- | --- |
| `0` | 成功 | 200 | — |
| `1001` | 参数校验失败 | 422 | Pydantic 校验 / 筛选参数非法 |
| `1002` | 未授权（口令缺失或错误） | 401 | `BILL_ANALYZER_ACCESS_TOKEN` 启用时 |
| `2001` | 文件类型不支持 | 400 | 非 csv/xlsx/pdf/zip/图片 |
| `2002` | 文件解析失败（含原因） | 400 | 表头未识别 / PDF 提取失败 / 编码异常 |
| `2003` | 文件哈希重复（幂等跳过） | 200 | 同文件二次上传，`inserted=0` |
| `2004` | 加密附件缺密码 / 密码错误 | 400 | 密码本无匹配 |
| `3001` | 资源不存在或状态不允许该操作 | 404/409 | 组状态不符 / 已合并禁止回滚 / ID 不存在 |
| `3002` | 撤销失败（快照缺失） | 409 | `before_snapshot` 不可用 |
| `4001` | 邮箱连接失败 | 502 | 认证失败 / 网络不可达 / 端口错误 |
| `4002` | 邮箱配置缺失 | 400 | host/账号/授权码未配置 |
| `4003` | 邮箱拉取超时 | 504 | IMAP 操作超时 |
| `5001` | OCR 依赖缺失（**降级为手工录入**） | 200 | extra 未安装 / import 失败 |
| `5002` | OCR 识别失败 / 超时（**降级**） | 200 | 单张 >10s / 无文本 |
| `9000` | 内部错误 | 500 | 兜底（日志含堆栈，不含凭据） |

> `5001/5002` 使用 **HTTP 200 + 业务码** 而非 5xx：保证前端可正常拿到空候选并切换到手工录入表格，**不阻塞其他功能**（D-Q3）。

### 3.9 Mermaid 类图（数据模型 + 服务类 + 关系）

```mermaid
classDiagram
direction TB

class ImportBatch {
  +int id
  +str channel
  +str file_hash
  +str status
  +int inserted_rows
  +int skipped_rows
  +str error_detail
}
class RawTransaction {
  +int id
  +int import_id
  +int source_row_no
  +str raw_serial_no
  +str original_direction
  +str original_amount_signed
  +str raw_payload
}
class Transaction {
  +int id
  +int raw_id
  +str occurred_at
  +int occurred_ts
  +str occurred_date
  +int amount_cent
  +str direction
  +str merchant
  +str title
  +str source
  +str payment_method
  +str category
  +str note
  +int duplicate_group_id
  +int is_deleted
  +int is_revoked
}
class DuplicateGroup {
  +int id
  +str status
  +float score
  +str reasons
  +int representative_txn_id
}
class DuplicateGroupMember {
  +int id
  +int group_id
  +int txn_id
  +str role
  +float joined_score
}
class DuplicateSuppression {
  +int id
  +int txn_a_id
  +int txn_b_id
  +str reason
}
class MergeAudit {
  +int id
  +int group_id
  +str action
  +str before_snapshot
  +str after_snapshot
  +datetime created_at
}
class MailConfig {
  +int id
  +str host
  +int port
  +str username
  +str password_enc
  +str folder
  +int interval_minutes
}
class MailRule {
  +int id
  +str rule_type
  +str pattern
  +str source_hint
  +int priority
}
class MailLog {
  +int id
  +str status
  +str trigger
  +str processed_uids
  +str error_detail
}
class CategoryRule {
  +int id
  +str keyword
  +str category
  +int priority
  +int hit_count
}
class Setting {
  +str key
  +str value
}
class Secret {
  +int id
  +str name
  +str kind
  +str secret_enc
}
class OcrJob {
  +int id
  +str image_path
  +str status
  +str error_code
}
class OcrCandidate {
  +int id
  +int job_id
  +int amount_cent
  +str direction
  +str row_status
}
class EffectiveView {
  <<VIEW>>
  +v_effective_transactions
  +filters()
}

class ParserRegistry {
  <<registry>>
  +register(source)
  +detect_source(filename, head)
  +get(source) ParserFn
}
class BuiltinParsers {
  +parse_wechat(path, ctx) ParseResult
  +parse_alipay(path, ctx) ParseResult
  +parse_cmb(path, ctx) ParseResult
}
class ParserCommon {
  +probe_encoding(path) str
  +locate_header(rows) int
  +to_cents(text) int
  +to_time_triplet(text) dict
  +resolve_direction(text) str
  +norm(text) str
}
class Normalizer {
  +normalize(RawRow) Transaction
}
class IdempotencyGuard {
  +check_file(hash) bool
  +check_serial(source, serial) bool
}
class ImportService {
  +run(paths, ctx) ImportBatchResult
  +revoke(import_id) int
}
class CategoryRuleService {
  +apply_all() int
  +preview(rule) dict
}
class SettingsService {
  +get() SettingsOut
  +update(SettingsIn) SettingsOut
}
class StatsService {
  +overview(q) StatsOverview
  +monthly(q) list
  +by_category(q) list
  +by_source(q) list
  +top_merchants(q) list
}
class ExportService {
  +csv(q) bytes
}
class DuplicateDetector {
  +scan(mode, txn_ids) ScanResult
  -bucket_query(t) list
  -score(a, b) float
  -union_find(edges) groups
}
class DuplicateGroupService {
  +list(q) list
  +detail(id) DuplicateGroupDetail
}
class MergeService {
  +merge(id, rep) audit_id
  +split(id) audit_id
  +ignore(id) audit_id
  +unignore(id) audit_id
}
class AuditService {
  +append(action, snapshots) int
  +undo(audit_id) UndoResult
}
class MailService {
  +test_connection() result
  +pull(trigger) MailPullResult
  -fetch_attachments(uid) list
  -decrypt(path, secrets) Path
}
class MailScheduler {
  +start()
  +reload(interval)
  +stop()
}
class OcrProvider {
  <<interface>>
  +name() str
  +available() bool
  +recognize(image) list
  +unload()
}
class RapidOcrProvider {
  +recognize(image) list
}
class TesseractProvider {
  +recognize(image) list
}
class OcrService {
  +create_job(image) OcrJobOut
  +commit(job_id, ids) dict
  +providers() list
  -lazy_load()
  -semaphore_1
}
class SecretStore {
  +encrypt(plain) str
  +decrypt(cipher) str
}
class SecretBook {
  +all_names() list
  +try_passwords(path, kind) list
}
class AccessGuard {
  <<middleware>>
  +check(request) bool
}
class ApiRouter {
  <<routers>>
  +imports_router
  +transactions_router
  +duplicates_router
  +channels_router
  +meta_router
}
class AppFactory {
  +create_app() FastAPI
  +lifespan()
  +mount_static()
}
class Repository {
  +execute(sql, params)
  +query(sql, params) list
  +transaction()
}
class Database {
  +connect()
  +init_schema()
  +migrate(version)
}

ImportBatch "1" --> "*" RawTransaction : 产生
RawTransaction "1" --> "1" Transaction : 归一化(1对1)
Transaction "*" --> "0..1" DuplicateGroup : 所属组
DuplicateGroup "1" --> "*" DuplicateGroupMember : 成员
DuplicateGroupMember "*" --> "1" Transaction : 指向
DuplicateGroup "1" --> "*" MergeAudit : 审计(append-only)
DuplicateGroup "1" --> "*" DuplicateSuppression : 拆分或忽略后抑制
MailConfig "1" --> "*" MailRule : 规则
MailConfig "1" --> "*" MailLog : 拉取日志
OcrJob "1" --> "*" OcrCandidate : 候选
Transaction ..> EffectiveView : 被视图过滤
DuplicateGroup ..> EffectiveView : merged仅代表行
EffectiveView ..> StatsService : 唯一数据源
EffectiveView ..> ExportService : 唯一数据源

ParserRegistry o-- BuiltinParsers : 注册三家
BuiltinParsers ..> ParserCommon : 复用工具
BuiltinParsers ..> ParseResultLike : 输出(协议)
ImportService ..> ParserRegistry : 调用
ImportService ..> Normalizer : 调用
ImportService ..> IdempotencyGuard : 调用
ImportService ..> ImportBatch : 写入
ImportService ..> RawTransaction : 写入
ImportService ..> Transaction : 写入
ImportService ..> DuplicateDetector : 入库后触发增量检测
CategoryRuleService ..> CategoryRule : 读写
SettingsService ..> Setting : 读写
StatsService ..> EffectiveView : 查询
ExportService ..> EffectiveView : 查询
DuplicateDetector ..> Transaction : 分桶只读
DuplicateDetector ..> DuplicateGroup : 生成
DuplicateDetector ..> DuplicateGroupMember : 生成
DuplicateDetector ..> DuplicateSuppression : 读写
DuplicateGroupService ..> DuplicateGroup : 查询
MergeService ..> DuplicateGroup : 改状态
MergeService ..> AuditService : 追加快照
AuditService ..> MergeAudit : 只INSERT
AuditService ..> DuplicateGroup : undo回滚
MailScheduler ..> MailService : 周期触发
MailService ..> MailConfig : 读(解密后)
MailService ..> MailRule : 匹配
MailService ..> MailLog : 写
MailService ..> SecretBook : 取密码
MailService ..> ImportService : 复用统一导入管线
OcrProvider <|.. RapidOcrProvider : 实现
OcrProvider <|.. TesseractProvider : 实现(备选)
OcrService ..> OcrProvider : 可插拔
OcrService ..> OcrJob : 写
OcrService ..> OcrCandidate : 写
OcrService ..> ImportService : commit复用管线
SecretStore ..> MailConfig : 加解密凭据
SecretStore ..> Secret : 加解密密码本
SecretBook ..> SecretStore : 调用
AccessGuard ..> ApiRouter : 拦截/api
ApiRouter ..> ImportService : 调用
ApiRouter ..> StatsService : 调用
ApiRouter ..> DuplicateGroupService : 调用
ApiRouter ..> MergeService : 调用
ApiRouter ..> MailService : 调用
ApiRouter ..> OcrService : 调用
ApiRouter ..> SettingsService : 调用
ApiRouter ..> SecretBook : 调用
AppFactory ..> ApiRouter : 注册
AppFactory ..> MailScheduler : lifespan启动
AppFactory ..> OcrService : lifespan释放
ApiRouter ..> Repository : 使用
Repository ..> Database : 使用
Database ..> EffectiveView : 创建VIEW
```

> 图中 `ParseResultLike` 表示 §3.5 定义的 `ParseResult` / `RawRow` 协议（非独立类）。

---

## 4. 程序调用流程（Mermaid 时序图）

### 4.1 文件上传 → 解析 → 归一化 → 幂等 → 入库 → 触发检测

```mermaid
sequenceDiagram
autonumber
actor U as 用户浏览器
participant FE as 导入中心页面
participant A as api.ts
participant R as 导入路由
participant IS as ImportService
participant PR as ParserRegistry
participant BP as 三家解析函数
participant NM as Normalizer
participant IG as IdempotencyGuard
participant DB as SQLite
participant DD as DuplicateDetector

U->>FE: 拖拽选择多个账单文件
FE->>A: upload(files, source_hint, zip_password, pdf_password)
A->>R: POST /api/imports/upload (multipart)
R->>IS: run(paths, ctx) 逐文件处理

loop 每个文件
    IS->>IG: check_file(sha256(file_bytes))
    alt 文件哈希已存在
        IG-->>IS: 已存在
        IS->>DB: 记 skipped_rows, 结果=跳过(2003)
        Note over IS,DB: 新增入库 0 条，明确提示「已跳过 N 条」
    else 新文件
        IS->>PR: detect_source(filename, head_bytes)
        PR-->>IS: source (wechat/alipay/cmb)
        IS->>BP: parse_xxx(path, ctx)
        BP-->>IS: ParseResult{rows, warnings, meta}
        loop 每条 RawRow
            IS->>NM: normalize(RawRow)
            NM-->>IS: 12字段 + amount_cent + 时间三列 + 退款/neutral
            IS->>IG: check_serial(source, raw_serial_no)
            alt 流水号已存在
                IG-->>IS: 冲突 → 计入 skipped_rows
            else 新记录
                IS->>DB: 事务内写 raw_transactions(原始行保真) + transactions(归一化)
            end
        end
        IS->>DB: 写 imports(file_hash, status, 计数, error_detail)
        Note over IS,DB: 解析失败逐文件记录 reason(2002)，不中断批次
    end
end

IS-->>R: ImportBatchResult(逐文件 成功/跳过/失败)
R-->>A: {code:0, data:...}
A-->>FE: 拆包 + Toast
FE-->>U: 展示进度与逐文件结果，失败原因可下载

IS->>DD: scan(mode=incremental, new_txn_ids)
DD-->>IS: {new_groups}
IS-->>FE: 重复审核角标 +N（异步不阻塞上传响应）
```

### 4.1.1 分类体系与自动归类

分类是**可扩充的业务枚举**，取值由 `schemas.Category` 定义、API 层校验；数据库不再写
`CHECK (category IN (...))`（见 §4.1.2 的 v2 迁移）。

| 组 | 取值 |
|---|---|
| 日常消费 | 餐饮、交通、加油、购物、数码、居住、生活服务、娱乐、医疗、教育 |
| 资金往来 | 人情往来、转账、还款 |
| 方向决定 | 收入、退款（由 `direction` + 退款标记直接给出，不参与关键词判定） |
| 兜底 | 其他 |

`parsers/common.py: guess_category()` 三轮判定，逐轮放宽：

1. **剥渠道前缀 + 最长命中**：先去掉 `财付通-`/`支付宝-`/`消费分期-` 等前缀（多层递归剥），
   再在「商户 + 摘要」里找关键词，**命中最长者为胜**。最长优先解决两类误判：
   `拼多多支付-示例数码专营店` 归数码而不是被"拼多多"拖进购物；
   `示例渔具`（渔具）归购物而不是被"鱼"拖进餐饮。
2. **平台名兜底**：`拼多多平台商户`、`淘宝闪购` 这类摘要里没有品类词的，用完整商户名再匹配一次。
3. **转账特征兜底**：微信转给个人时摘要就是 `/`、商户名是 2~4 个汉字人名，归"人情往来"。

用户常去商户（如园区食堂、烘焙店、区域销售公司等）不写进代码，走 `category_rules` 规则表（`priority` 小的先命中），
可在「配置中心 → 分类规则」增删，并点「批量重算」回填历史。

**批量重算（`POST /api/category-rules/apply`）的口径**：只处理 `direction='expense'` 且
`category_manual=0` 的行；关键词兜底返回"其他"时**不覆盖**原分类（认不出来就保持原样），
收入行若被历史规则误改（如某笔 20 元退款被规则改成"餐饮"）会纠正回"收入"。

**分类占比**（`/api/stats/by-category`）只统计支出，按 `category` 单键聚合：
收入 / 退款不参与分母，切片金额合计等于看板顶部"总支出"，环形图中心不再出现
"合计支出 4.9 万 vs 总支出 4.3 万"这种对不上的情况。

### 4.1.2 分类扩容的库迁移（v2）

SQLite 改 `CHECK` 必须重建表，因此 `_migration_v2` 的做法是：

1. `PRAGMA foreign_keys = OFF`，开事务，先 `DROP VIEW v_effective_transactions`（视图引用该表）；
2. 对 `transactions` / `category_rules` / `ocr_candidates` 分别：从 `sqlite_master` 读出建表 SQL
   → 正则删掉 `CHECK (category IN (...))`（**只删这一条**，其他 CHECK 与 NOT NULL 原样保留）
   → 建临时表 → 搬数据 → 删旧表 → 改名；
3. 提交后 `executescript(DDL)` 重建索引与视图。

表定义从库里读出来改，不手抄列清单，避免迁移后列不一致。迁移前务必用
`sqlite3.Connection.backup()` 热备一份（本次生产库 1183 行、2.5 MB，迁移后行数与视图一致）。

### 4.1.3 来源枚举扩容的库迁移（v3，`SCHEMA_VERSION = 3`）

`transactions` / `raw_transactions` / `ocr_candidates` 三张表的 `source` 原本都带
`CHECK (source IN ('wechat','alipay','cmb','ocr','manual'))`。新增中国银行后，
老库会直接拒绝 `source='boc'` 的插入（`CHECK constraint failed`）。

**做法与 v2 对 category 的处置完全一致：不是"重建一个含 boc 的新 CHECK"，而是把
source 的库层枚举约束彻底删掉，校验下放到 `schemas.SOURCE_VALUES`（API 层）。**
理由是来源和分类一样会持续扩充（工行 / 建行 / 更多银行），写死 CHECK 意味着每加一家
都要再迁移一次；而应用层的枚举校验本就是唯一权威（`Normalizer` 还会把非法 source
降级为 `manual`）。因此 DDL 里三处 `source` 列只留 `NOT NULL`（`ocr_candidates`
保留 `DEFAULT 'ocr'`），`_SOURCE_VALUES` 常量仅作为历史取值清单保留。

`_migration_v3` 的步骤（复用 v2 抽出的 `_rebuild_table()`）：

1. 先 `Connection.backup()` 热备到 `<db>.v3.bak`（失败只告警，不阻断迁移）；
2. `PRAGMA foreign_keys = OFF`，开事务，先 `DROP VIEW v_effective_transactions`；
3. 三张表分别：读 `sqlite_master` 建表 SQL → `_strip_source_check()` 正则**只删
   `CHECK (source IN (...))`**（列定义、`DEFAULT 'ocr'`、其它 CHECK、索引、外键原样保留）
   → 建临时表 `<table>__v3` → 搬数据 → 删旧表 → 改名；已无该 CHECK 时跳过（迁移幂等）；
4. 提交后 `executescript(DDL)` 重建索引与视图。

`_migration_v3` 之后 `PRAGMA user_version = 3`；老库升级后 `source='boc'` 可直接插入，
`v_effective_transactions` 行数与迁移前一致，`ocr_candidates.source` 的 `DEFAULT 'ocr'`
保持不变；此后新增来源（工行 / 建行）**不再需要迁库**（`tests/test_boc.py` 已逐项断言，
含"插入一个未来才会有的 source 值也能成功"）。

### 4.2 疑似重复检测打分 → 审核 → 合并 → 撤销

```mermaid
sequenceDiagram
autonumber
actor U as 用户浏览器
participant FE as 重复审核页
participant R as 审核路由
participant DD as DuplicateDetector
participant DB as SQLite
participant MS as MergeService
participant AU as AuditService
participant VW as 有效口径VIEW

U->>FE: 打开审核页 / 点击「全量重扫」
FE->>R: GET /api/duplicates 或 POST /api/duplicates/scan
R->>DD: scan(mode, txn_ids)

loop 每条目标交易 t
    DD->>DB: 分桶查询 amount_cent 相等 且 occurred_date 在 ±w 日
    DB-->>DD: 候选集 k 条(id > t_id)
    loop 每个候选对 (a,b)
        DD->>DD: 硬门槛 G1~G7 过滤
        DD->>DD: score = 加权公式 + 同源惩罚
        alt score >= 阈值(0.75)
            DD->>DD: 记录边 + reasons(金额/时间差/相似度/跨来源/分项)
        else
            DD->>DD: 丢弃
        end
    end
end
DD->>DD: UnionFind 连通分量 → 疑似重复组
DD->>DB: upsert duplicate_groups / members / suppressions + audits(detect)
Note over DD,DB: 只读 transactions，绝不 UPDATE/DELETE 交易行(C6)
DD-->>R: ScanResult{new_groups}
R-->>FE: 组列表(按 score 降序 + 待处理角标)

U->>FE: 打开某组详情
FE->>R: GET /api/duplicates/{id}
R->>DB: 查 transactions 全表(不过视图) + raw_payload
DB-->>FE: 2~N 条并排全字段 + 差异高亮 + 4类判定理由 + 证据链

U->>FE: 【确认合并】(弹框写明「只计1笔/原始行全保留/可撤销」)
FE->>R: POST /api/duplicates/{id}/merge {representative_txn_id}
R->>MS: merge(id, rep)
MS->>DB: 校验 status=pending
MS->>DB: 读取 before_snapshot(组/成员/交易字段)
MS->>DB: 事务: 组 status=merged + representative_txn_id + 成员 role
MS->>AU: append(action=merge, before, after, score, reasons)
AU->>DB: INSERT merge_audits(append-only)
DB-->>VW: 视图自动生效 merged组仅代表行
VW-->>FE: 看板与明细该笔只计 1 次(C3)，原始条数不变
MS-->>FE: {audit_id} + Toast

U->>FE: 合并历史 Tab 点【撤销】
FE->>R: POST /api/audits/{audit_id}/undo
R->>AU: undo(audit_id)
AU->>DB: 读 before_snapshot
AU->>DB: 事务: 组 status=undone + 清代表行 + 解除成员关联
AU->>DB: INSERT merge_audits(action=undo)
DB-->>VW: 视图恢复组内 N 笔(C5)
AU->>AU: 逐字段比对合并前快照, verified=true
AU-->>FE: UndoResult{restored_members, verified}
FE-->>U: 列表与看板同步回滚，Toast
```

### 4.3 邮箱定时拉取

**节奏语义（两条，缺一不可）**：

1. **进程启动即查一次**——`reload_scheduler(bootstrap=True)` 把首次执行排在启动后 3 分钟
   （`BOOTSTRAP_PULL_DELAY_MINUTES`），而不是"启动后干等一个周期"。否则周期设成 2 天时，
   每次重启机器都要再等 2 天才知道有没有新账单。
2. **之后按 `interval_minutes` 周期执行**——上限 10080 分钟（7 天）；保存配置时若已排定一次
   更早的执行（开机首拉还没跑），`reschedule_job` 之后会把那个更早的时间改回去，
   避免"顺手把周期从 30 分钟改成 2 天"就把待跑的首次检查推到两天后。

> 幂等由两层保证：`mail.processed_uids::<folder>` 只跳过已处理的 UID，`imports` 表的 SHA-256
> 再兜住"同一份文件换个邮件重发"的情况。所以每 2 天扫一次不会重复记账，只会补新账单。

```mermaid
sequenceDiagram
autonumber
participant SCH as APScheduler
participant MS as MailService
participant SS as SecretStore
participant IMAP as 邮箱IMAP4_SSL
participant SB as 密码本
participant PR as ParserRegistry
participant IS as ImportService
participant DB as SQLite
actor U as 用户浏览器

alt 定时触发(每 N 分钟)
    SCH->>MS: pull(trigger=schedule)
else 手动「立即拉取」
    U->>MS: POST /api/mail/pull (trigger=manual)
else 测试连接
    U->>MS: POST /api/mail/test
    MS->>IMAP: login + select(readonly)
    IMAP-->>U: 明确成功 / 失败原因(4001,4002,4003)
end

MS->>DB: 读 mail_config(单行)
MS->>SS: decrypt(password_enc)
SS-->>MS: 授权码(仅内存, 不写日志)
MS->>IMAP: IMAP4_SSL(host,port) + login + SELECT folder(readonly)
MS->>IMAP: SEARCH 按 sender_whitelist / subject_keywords / 未处理UID
IMAP-->>MS: 命中 UID 列表
MS->>DB: 读 mail_logs.processed_uids 过滤已处理

loop 每个新 UID
    MS->>IMAP: FETCH (BODY.PEEK[]) 不设 \\Seen、不删邮件
    IMAP-->>MS: MIME 附件(bytes)
    MS->>MS: 按 attachment_exts 过滤(csv/xlsx/pdf/zip)
    alt ZIP(含加密)
        MS->>SB: try_passwords(path, kind=zip)
        SB-->>MS: 若干候选密码(内存)
        MS->>MS: zipfile 传统ZipCrypto / pyzipper AES 兜底 解压
    else PDF(可选密码)
        MS->>SB: 取 pdf 密码(或上传时传入)
    end
    MS->>PR: detect_source + parse_xxx(临时文件)
    PR-->>MS: ParseResult
    MS->>IS: 复用统一导入管线(幂等: 文件哈希 + 流水号)
    IS-->>MS: import_id + inserted/skipped
end

MS->>DB: 写 mail_logs(fetched/matched/downloaded/imported/skipped, processed_uids, import_ids, error_detail)
MS-->>U: MailPullResult 或 拉取日志条目
Note over MS,IMAP: 连接失败/超时写日志并 Toast，不影响主服务与其他通道
```

### 4.3.1 开机自启与容器自愈

三层保障，缺一层就有"重启后忘了起"或"容器被删了没人管"的窟窿：

| 层 | 机制 | 覆盖场景 |
|---|---|---|
| 1 | `systemctl enable docker` | 主机重启后 Docker 守护进程自己起来 |
| 2 | 容器 `--restart unless-stopped` | 进程崩溃 / OOM / `docker stop` 之外的重启 |
| 3 | `bill-analyzer.service`（oneshot，enabled） | 容器被 `docker rm` 删掉——restart 策略管不到"容器不存在" |

第 3 层执行 `deploy/bill-analyzer-ensure.sh`：在跑就直接退出，存在但停了就 `docker start`，
不存在就按固定参数（8000 端口、`/opt/bill-analyzer/data` 挂载、`/etc/bill-analyzer.env`）重建。
运行期参数（`TZ`、`BILL_ANALYZER_ACCESS_TOKEN`、`DISABLE_OCR` 等）收在 env 文件里，
权限 600，避免 token 散落在命令行历史中。

```bash
# 一次性安装（CentOS 7 / systemd）
install -m 755 deploy/bill-analyzer-ensure.sh /usr/local/bin/bill-analyzer-ensure.sh
install -m 644 deploy/bill-analyzer.service /etc/systemd/system/bill-analyzer.service
systemctl daemon-reload && systemctl enable --now bill-analyzer.service
```

验证方式（幂等，可反复跑）：`docker stop bill-analyzer` 或 `docker rm -f bill-analyzer` 之后
执行 `systemctl restart bill-analyzer.service`，容器应被拉起且 `/api/health` 返回 200。

### 4.4 截图 OCR → 校对 → 入账

```mermaid
sequenceDiagram
autonumber
actor U as 用户浏览器
participant FE as 导入中心 OCR Tab
participant R as OCR路由
participant OS as OcrService
participant OP as OcrProvider
participant DB as SQLite
participant IS as ImportService
participant DD as DuplicateDetector

U->>FE: 上传账单截图(PNG/JPG)
FE->>R: POST /api/ocr/jobs (multipart image)
R->>OS: create_job(image)
OS->>DB: INSERT ocr_jobs(status=running)

alt Provider 可用
    OS->>OS: 获取信号量(并发限1)
    OS->>OP: lazy_load() 首次懒加载模型
    OS->>OP: recognize(image) 单张超时 10s
    OP-->>OS: 文本行 + 坐标
    OS->>OS: 结构化 → 12字段候选 + confidence
    OS->>DB: INSERT ocr_candidates(row_status=pending)
    OS->>DB: ocr_jobs(status=succeeded, duration_ms)
    OS-->>FE: {job, candidates[]} 进入人工校对表
else 依赖缺失 / 超时 / 识别失败
    OS->>DB: ocr_jobs(status=fallback_manual, error_code=5001/5002)
    OS-->>FE: HTTP200 + code=5001/5002 + 空候选
    Note over FE: 优雅降级为纯手工录入表格，不阻塞其他功能
end

U->>FE: 校对表 增 / 删 / 改
FE->>R: POST/PATCH/DELETE /api/ocr/candidates...
R->>DB: 更新 row_status(pending/edited/dropped)

U->>FE: 【确认入账 X 条】
FE->>R: POST /api/ocr/jobs/{id}/commit {confirmed_ids}
R->>IS: 复用统一导入管线(channel=ocr, 幂等)
IS->>DB: 写 imports + raw_transactions + transactions
IS-->>FE: {import_id, inserted_rows}
IS->>DD: scan(incremental, new_txn_ids)
OS->>DB: ocr_jobs(status=committed, import_id 回填)
Note over OS: 空闲超过 ocr_unload_after_seconds 自动 unload 模型(A4)
FE-->>U: Toast + 刷新看板与审核角标
```

---

## 5. 有序任务列表（工程师施工图）

### 5.0 任务总览

| 任务 | 名称 | 优先级 | 依赖 | 涉及文件数 | 核心交付 |
| --- | --- | --- | --- | --- | --- |
| **T01** | 项目基础设施与可运行骨架 | P0 | 无 | 19 | 全部配置 + 入口 + 15 表/VIEW + 统一契约 + 双运行模式可跑通 |
| **T02** | 解析层与导入归一化管线 | P0 | T01 | 9 | 三家解析器 + 幂等 + 导入中心手动上传 |
| **T03** | 重复检测、审核、合并与撤销 | P0 | T02 | 6 | 打分/分桶/并查集 + 审核页 + 审计撤销 |
| **T04** | 看板、明细、统计口径与导出 | P0 | T02, T03 | 7 | VIEW 口径 + 6 类看板 + 明细 + CSV |
| **T05** | 进阶通道（邮箱 + OCR + 配置中心）与集成收尾 | P0 | T01, T02 | 8 | IMAP/OCR/密码本/调度 + 配置中心 + 全链路验收 |

> 任务数控制在 **5 个**（硬上限）；每个任务 ≥3 个相关文件；T01 为「项目基础设施」，全部配置文件、入口文件、依赖声明集中于此；T03/T04 与 T05 尽量只依赖 T01/T02，避免过长线性链。

---

### T01 · 项目基础设施与可运行骨架（P0，依赖：无）

**目标**：让「后端 API 可独立启动 + 前端可构建 + 数据库可建表 + Docker 定义可静态校验」的骨架先跑通，并冻结所有跨文件契约（枚举、响应格式、错误码、表结构、VIEW）。

**涉及文件（19）**
`docker-compose.yml`、`Dockerfile`、`.dockerignore`、`.env.example`、`README.md`、`backend/requirements.txt`、`backend/requirements-ocr.txt`、`backend/app/__init__.py`、`backend/app/config.py`、`backend/app/db.py`、`backend/app/schemas.py`、`backend/app/main.py`、`frontend/package.json`、`frontend/vite.config.ts`、`frontend/tailwind.config.js`、`frontend/tsconfig.json`、`frontend/index.html`、`frontend/src/main.tsx`、`frontend/src/App.tsx`、`frontend/src/index.css`

> 注：`frontend/src/api.ts`、`Common.tsx`、5 个页面在 T01 由 `App.tsx` 以占位空页引用即可（占位组件内联于 `App.tsx`），正式文件在 T02~T05 落地。

**实现要点**
1. `db.py`：15 张表 DDL + 全部索引 + CHECK + 部分唯一索引 `uk_txn_serial` + `CREATE VIEW v_effective_transactions` + `PRAGMA user_version` 迁移框架；WAL、`foreign_keys=ON`、`row_factory=sqlite3.Row`。
2. `schemas.py`：所有枚举、`ApiResponse[T]`、错误码常量、`BizError`（作为后续所有任务的契约基准，**T01 后不得随意改字段名**）。
3. `config.py`：`get_settings()` 优先级 环境变量 > `settings` 表 > 内置默认；`SecretStore`（Fernet，密钥文件 `data/.secret_key` 首次自动生成、`0600`）；`AccessGuard`；日志脱敏 Filter。
4. `main.py`：`create_app()` + lifespan（建表/迁移/启动调度占位/释放 OCR 占位）+ `StaticFiles` + 非 `/api` fallback `index.html` + **静态目录缺失时降级提示页（API 仍完整）** + 全局异常→`{code,data,message}` + `/api/health`。
5. 前端：`tailwind.config.js` 必须 `corePlugins.preflight=false`；`App.tsx` 完成侧栏 5 项导航 + 顶栏 + 口令门 + **统计口径常驻提示条** + 路由表（占位页）。
6. Docker：多阶段构建，Stage2 用 `python:3.12-slim`、非 root、`./data:/app/data`、`EXPOSE 8000`、healthcheck。
7. `README.md` 写明 4 种运行模式（§1.4 A/B/C/D）、`pytest` 与 `npm run build` 命令、**本机无 docker 时仅做静态校验**的说明、统计口径与备份步骤。

**验收点**
- `pip install -r backend/requirements.txt` 在 **Python 3.13.14** 上零编译失败；`python -m pytest` 可收集（此时允许 0 用例）。
- `python -m uvicorn app.main:app --host 0.0.0.0 --port 8000` 启动成功；`GET /api/health` 返回 200 且含 `ocr_available=false` / `access_required=false`；**不构建前端时 `/api/*` 全部可用**（模式 D）。
- sqlite3 断言 15 张表 + 全部索引 + `v_effective_transactions` 视图创建成功；`data/bill.db` 落盘且进程重启后数据不丢。
- `BILL_ANALYZER_ACCESS_TOKEN` 设置后 `/api/health` 直通、`/api/meta/enums` 返回 `401 + 1002`；未设置时全部直通。
- `npm ci && npm run build` 在 Node 22.22.2 产出 `dist/`；`npm run dev` 的 `/api` 代理指向 8000。
- `docker-compose.yml` / `Dockerfile` 通过 YAML/语法静态校验（本机 docker 不可用，不做镜像构建）；`docker compose config` 若不可用则用 YAML 解析替代。
- 断网状态下上述全部通过；运行期无任何第三方域名请求。

---

### T02 · 解析层与导入归一化管线（P0，依赖：T01）

**目标**：三家常见导出格式可解析、统一 12 字段归一化、文件/流水号双重幂等、逐文件结果反馈；产出脱敏合成 fixtures。

**涉及文件（9）**
`backend/app/parsers/__init__.py`、`backend/app/parsers/common.py`、`backend/app/parsers/builtin.py`、`backend/app/services.py`（`Normalizer` / `IdempotencyGuard` / `ImportService` / `CategoryRuleService` / `SettingsService` 段）、`backend/app/api.py`（imports + settings + category-rules + meta 路由段）、`backend/tests/fixtures/`、`backend/tests/conftest.py`、`backend/tests/test_parsers.py`、`frontend/src/pages/ImportCenter.tsx`（手动上传 Tab 先落地）`frontend/src/api.ts`（导入/设置相关 API 与 TS 类型）

**实现要点**
1. 注册表 + `detect_source` + `ParseResult`/`RawRow` 协议；三家**独立解析函数**集中在 `builtin.py`，新增来源只需加函数 + 注册。
2. `common.py`：编码探测、说明头定位、列名别名表、`Decimal`→整数分、时间三列（UTC+8）、方向/退款/还款判定、`norm()`。
3. `IdempotencyGuard`：文件 SHA-256（`imports.file_hash` 唯一）+ `(source, raw_serial_no)` 部分唯一；冲突计入 `skipped_rows`，**不进审核**。
4. `ImportService`：单事务内写 `raw_transactions`（`raw_payload` 完整保真）+ `transactions` + `imports`；解析失败逐文件记录 `error_detail`，**不中断批次**；入库成功后触发 `DuplicateDetector.scan(incremental)`（T03 未实现时先留接口占位）。
5. 退款 → `income` + `category=退款`，原始方向写 `original_direction`；`neutral` 不参与后续检测与统计。
6. fixtures：按 §3.5 生成三家全部形态 + `labels.json` 人工标注基准 + `make_fixtures.py`。

**验收点**
- **B1**：`wechat.csv`(GBK 多说明头)、`alipay.csv`/`alipay.xlsx`、`cmb.csv`/`cmb.xlsx`/`cmb.pdf`(文本表格) 各 1 份，解析成功率 ≥95%（以 `labels.json` 为基准），12 个统一字段均有值或明确空值标记。
- **B2**：同一文件连续上传 2 次，第 2 次 `inserted_rows=0` 且界面提示「已跳过 N 条」。
- **B3**：两个不同文件含相同 `raw_serial_no` 的记录，最终只入库 1 条。
- **B4**：金额恒正、`direction` 正确、退款归一为 `income/退款`、还款/转账为 `neutral`，`raw_payload` 保留原始方向。
- 加密 ZIP（密码本）解析通过；PDF 可选密码通过；失败文件可单独重传、失败原因可下载。
- 新增一个模拟来源只需「加 1 个解析函数 + 1 句 `register`」，无需改动 `ImportService`。

---

### T03 · 重复检测、审核、合并与撤销（P0，依赖：T02）

**目标**：实现 §3.4 完整算法规格，产出疑似重复组，人工审核后可合并/拆分/忽略，审计可一键撤销，绝不自动删改交易行。

**涉及文件（6）**
`backend/app/duplicate.py`、`backend/app/api.py`（duplicates + audits 路由段）、`backend/tests/test_pipeline.py`（去重/合并/撤销部分）、`frontend/src/pages/Duplicates.tsx`、`frontend/src/components/Common.tsx`（差异高亮、二次确认框）、`frontend/src/api.ts`（审核/审计 API）

**实现要点**
1. 严格实现 G1~G7 硬门槛、分桶 SQL、`score` 加权公式 + 同源惩罚、`reasons` 证据链、UnionFind 组聚合、代表行默认取最早 `occurred_ts`。
2. 增量并入已有 `pending` 组；`split`/`ignore` 写 `duplicate_suppressions`；`unignore` 删除抑制；`undo` 置 `undone` + 解除成员关联。
3. `MergeService` 写 `before_snapshot`/`after_snapshot` → `merge_audits`（append-only）；撤销按快照恢复并做逐字段 `verified` 校验。
4. 前端：组列表按得分降序 + 待处理角标；详情 2~N 条并排全字段 + 差异高亮 + 4 类判定理由；合并前确认框明确写「统计口径将只计 1 笔，原始行全部保留、可撤销」；合并历史 Tab + 撤销。

**验收点**
- **C1**：构造「微信绑定招行信用卡付款、3 天后信用卡入账」样例对，生成疑似组并展示金额相同 / 时间差 X 天 / 相似度 X% / 跨来源四类理由。
- **C2**：金额不同或时间差超窗口的反例不进疑似组。
- **C3**：确认合并后看板与明细该笔只计 1 次；证据链中原始行仍可逐条查看、**原始条数不变**。
- **C4**：审计含操作时间、类型、组内成员、规则得分、合并前后快照。
- **C5**：撤销后组内记录恢复独立、统计恢复 N 笔、逐字段与合并前完全一致（`verified=true`）。
- **C6**：代码中**不存在**自动删除原始行 / 静默合并路径（可用 grep 断言）；受控自动合并只走 `AutoMergeService`；检测阶段只读 `transactions`。
- **Q7**：同渠道同金额同日、流水号不同的两笔被 G6 抑制；无流水号同源对被 `0.85` 惩罚压到阈值下。
- 分桶查询命中 `idx_bucket(amount_cent, occurred_date)`（`EXPLAIN QUERY PLAN` 可验）；1 万条数据全量重扫在 J900 参考耗时 < 5s；阈值/窗口/权重经 `PUT /api/settings` 修改后手动全量重扫生效。

---

### T04 · 看板、明细、统计口径与导出（P0，依赖：T02、T03）

**目标**：所有统计、明细、导出唯一走 `v_effective_transactions`，实现 6 类看板视图与明细交互。

**涉及文件（7）**
`backend/app/services.py`（`StatsService` / `ExportService` 段）、`backend/app/api.py`（transactions / stats / exports 路由段）、`backend/tests/test_pipeline.py`（统计口径/导出部分）、`frontend/src/pages/Dashboard.tsx`、`frontend/src/pages/Transactions.tsx`、`frontend/src/components/Common.tsx`（Recharts 图表封装 + 表格/筛选/分页）、`frontend/src/api.ts`（统计/明细 API）

**实现要点**
1. `StatsService` 与 `ExportService` **只允许查询 VIEW**，禁止直接查 `transactions` 拼统计；求和用 `SUM(amount_cent)` 整数聚合后转 `Decimal`。
2. 看板 6 类：总收入 / 总支出 / 净额 / 笔数 4 指标卡 + 月度收支趋势（柱线）+ 分类占比（环形）+ 来源渠道占比 + Top 商户 + 「已合并去重 N 笔」提示条；点击占比扇区/条形下钻至明细并带筛选条件。
3. 明细：统一筛选栏（时间/渠道/分类/方向/金额区间/关键词/仅看已合并）、搜索、分页、行内编辑分类备注（置 `category_manual=1`）、删除二次确认（软删除）、合并标记跳证据链。
4. 界面**常驻**统计口径文案，来自 `GET /api/settings.stat_caliber_text`。

**验收点**
- **D1**：指标卡数值与同一筛选条件下明细求和一致（用导出 CSV 反向核对）。
- **D2**：分类占比合计 100%，只统计支出；收入 / 退款 / `neutral` 不计入占比分母，界面明确注明口径。
- **D3**：筛选 / 搜索 / 分页 / 编辑分类备注 / 删除均生效；编辑后看板联动刷新。
- **D4**：导出 CSV 行数与字段同当前筛选结果一致、**UTF-8 BOM**、Excel 打开中文不乱码。
- 汇总金额无浮点误差（用 0.01 级边界用例断言）；按当前筛选导出与看板口径完全一致。

---

### T05 · 进阶通道（邮箱 + OCR + 配置中心）与集成收尾（P0，依赖：T01、T02）

**目标**：把用户原始需求明确点名的「邮箱自动导入」「截图获取账单」以保守可降级方式闭环，完成配置中心，并做全链路集成与验收。

**涉及文件（8）**
`backend/app/channels.py`、`backend/app/api.py`（mail / ocr / secrets 路由段）、`backend/app/main.py`（lifespan 挂载 `MailScheduler` 与 OCR 释放）、`backend/tests/test_api.py`、`frontend/src/pages/ImportCenter.tsx`（补齐 OCR Tab 与导入历史 Tab）、`frontend/src/pages/Settings.tsx`、`frontend/src/App.tsx`（顶栏「立即拉取」接入 + 口令门联调）、`README.md`（补全运行/验证说明）

**实现要点**
1. `MailService`：IMAP4_SSL、可配 host/port/folder、`BODY.PEEK` + `processed_uids` 幂等、规则匹配、附件 ZIP/PDF 解密解压、复用 `ImportService` 统一管线、写 `mail_logs`；`test_connection` 返回明确成功/失败原因。
2. `MailScheduler`：APScheduler `BackgroundScheduler` 进程内，默认 30 分钟，`enabled=false` 时不注册；`reload` 应用周期变更；**禁止 Celery/Redis**。
3. `OcrProvider` 接口 + `RapidOcrProvider` 默认 + `TesseractProvider` 备选；`OcrService` 懒加载、`asyncio.Semaphore(1)`、单张 10s 超时、失败 `5001/5002` 降级为空候选 + 手工录入、空闲 `ocr_unload_after_seconds` 卸载模型；`commit` 复用统一导入管线（`channel=ocr`）。
4. 配置中心三子页：邮箱与规则、分类规则（关键词/优先级/命中预览/批量重算保护手工覆盖）、检测参数（窗口/阈值/权重滑块）；密码本只回名称与 `has_value`。
5. 集成收尾：顶栏「立即拉取」「导出 CSV」接通；5 个页面四态（加载/空/错误/正常）与破坏性操作二次确认统一走 `Common.tsx`。

**验收点**
- **E1**：配置 IMAP 后「测试连接」返回成功或明确失败原因；「立即拉取」下载附件并入库、拉取日志可查；`BODY.PEEK` 不改邮件已读态、不删邮件、不重复导入同一封邮件。
- **E2**：上传 1 张微信/支付宝截图，OCR 输出 ≥1 条候选并进入校对表；人工修改后入账字段与修改一致；OCR 失败时可手工录入入账。
- **F1/F2**：邮箱授权码与密码本 Fernet 加密存储、界面不明文回显、日志不打印凭据；数据库/导出/模型均落本地路径；运行期无第三方云上传。
- **A3/A4**：断网全部 P0 功能可用；空闲内存 ≤500MB；OCR 模型仅调用时加载、不常驻；并发限 1、单张 ≤10s。
- **A1/A2**：`docker compose up -d` 定义完整可交付 J900（本机仅静态校验）；Python 本地运行 B/D 模式 P0 功能一致。
- **集成**：`python -m pytest` 全绿、`npm run build` 成功；`GET /api/health` 正确反映 `ocr_available` / `mail_configured` / `access_required`；README 覆盖 4 种运行模式与 QA 命令。
- P2 项（自定义模板/预算同比/多用户/报表推送）**不实现**，仅在 README「后续演进」列出。

### 5.6 任务依赖图

```mermaid
graph TD
    T01["T01 项目基础设施与可运行骨架<br/>配置+入口+15表/VIEW+契约+双运行模式"]
    T02["T02 解析层与导入归一化管线<br/>三家解析器+幂等+fixtures+手动上传"]
    T03["T03 重复检测/审核/合并/撤销<br/>打分+分桶+并查集+审计"]
    T04["T04 看板/明细/统计口径/导出<br/>VIEW口径+6类视图+CSV"]
    T05["T05 邮箱+OCR+配置中心+集成收尾<br/>IMAP/可插拔OCR/调度/密码本"]

    T01 --> T02
    T01 --> T05
    T02 --> T03
    T02 --> T04
    T02 --> T05
    T03 --> T04

    style T01 fill:#e3f2fd,stroke:#1565c0
    style T03 fill:#fff3e0,stroke:#e65100
    style T05 fill:#e8f5e9,stroke:#2e7d32
```

---

## 6. 依赖包列表

### 6.1 后端核心 `backend/requirements.txt`（**必须**，Python 3.13 可装）

| 包 | 版本 | 用途 | 可选性 | J900 体量提示 |
| --- | --- | --- | --- | --- |
| `fastapi` | 0.115.x | Web 框架 / OpenAPI | 必需 | 轻 |
| `uvicorn[standard]` | 0.34.x | ASGI 服务器（单 worker） | 必需 | 轻 |
| `pydantic` | 2.10.x | 请求/响应模型 | 必需 | 轻 |
| `python-multipart` | 0.0.20.x | 文件上传 | 必需 | 轻 |
| `openpyxl` | 3.1.x | XLSX `read_only` 流式读取 | 必需 | 轻 |
| `pdfplumber` | 0.11.x | 招行 PDF 文本表格（含 `pdfminer.six`） | 必需 | **偏重**：仅在招行 PDF 导入路径按需 import，不常驻 |
| `cryptography` | 44.x | Fernet 凭据/密码本加密 | 必需 | 中（Rust wheel，免编译、运行时内存小） |
| `APScheduler` | 3.11.x | 进程内定时邮件拉取 | 必需 | 轻（~200KB，替代 Celery/Redis） |
| `pyzipper` | 0.3.x | AES 加密 ZIP 兜底 | 必需（可降级） | 轻；装不上时标准库 `zipfile` 仍可解传统 ZipCrypto（覆盖微信/支付宝常见场景） |

**标准库零依赖能力**：`sqlite3`（DB）、`csv`、`zipfile`、`hashlib`（SHA-256）、`decimal`（金额）、`difflib`（相似度）、`imaplib`/`email`（IMAP）、`logging`、`datetime`+`zoneinfo`（UTC+8）。

**刻意不引入**：SQLAlchemy、pandas、numpy、rapidfuzz、Celery、Redis、requests-云端 SDK —— 理由见 §1.2 与 §6.4。

### 6.2 后端可选 OCR extra `backend/requirements-ocr.txt`（**可选，装不上不影响主链路**）

| 包 | 版本 | 用途 | 说明 |
| --- | --- | --- | --- |
| `rapidocr-onnxruntime` | 1.3.x | **默认 Provider**（ONNX CPU，含中文模型） | 首次调用懒加载 |
| `onnxruntime` | 1.20.x | RapidOCR 运行时（CPU 版） | **J900 上最重**（~15MB + 峰值内存 200~300MB），故懒加载 + 空闲卸载 |
| `pillow` | 11.x | 截图预处理 | 轻 |
| `pytesseract` | 0.3.x | **备选 Provider**（不默认安装） | 需系统级 `tesseract-ocr` + `chi_sim traineddata`，容器内默认不装 |

> **降级契约**：`import` 失败 / 模型缺失 / 超时 → `GET /api/health.ocr_available=false`，`POST /api/ocr/jobs` 返回 **HTTP 200 + `code=5001/5002` + 空候选**，前端切到纯手工录入表格。**OCR extra 与核心依赖物理隔离**，正是 Python 3.13 上可能无 `onnxruntime` wheel 时的保底。

### 6.3 前端 `frontend/package.json`（Node 22.22.2 构建）

| 包 | 版本 | 用途 | 说明 |
| --- | --- | --- | --- |
| `react` / `react-dom` | 18.3.x | UI 框架 | 必需 |
| `react-router-dom` | 6.28.x | 5 页面路由 | 必需 |
| `@mui/material` / `@emotion/react` / `@emotion/styled` | 5.16.x / 11.13.x | 组件库 | 必需 |
| `@mui/icons-material` | 5.16.x | 图标 | **可选**（关注体积时可改内联少量 SVG） |
| `recharts` | 2.15.x | **唯一图表库**（柱线/环形/条形） | 必需；**不选 ECharts** |
| `dayjs` | 1.11.x | UTC+8 日期格式化 | 必需（~2KB） |
| `tailwindcss` / `postcss` / `autoprefixer` | 3.4.x / 8.4.x / 10.4.x | 布局样式（`preflight=false`） | 必需 |
| `vite` / `@vitejs/plugin-react` / `typescript` / `@types/react` / `@types/react-dom` | 5.4.x / 4.3.x / 5.7.x | 构建与类型 | 开发依赖 |

**刻意不引入**：axios（用原生 fetch）、react-query / SWR、Redux / Zustand、ECharts、moment、Ant Design —— 降低小主机浏览器负担与包体。全部依赖打包进 `dist`，**前端 CDN 依赖为 0**（离线硬约束）。

### 6.4 J900 轻量化取舍说明

| 措施 | 效果 |
| --- | --- |
| 不引入 ORM / pandas / numpy | 冷启动更快、常驻内存更低、`pip install` 零编译 |
| OCR 可选 extra + 懒加载 + 并发 1 + 空闲卸载 | 满足 A4「空闲内存 ≤500MB、OCR 模型不常驻」 |
| XLSX `read_only=True`、PDF 库按需 import、导入逐文件处理 | 峰值内存受控，不全量载入 |
| uvicorn 单 worker、APScheduler 进程内 | 无多进程/无 Redis，≤4GB 内存充裕 |
| SQLite WAL + 数据卷 `./data` | 重启不丢数据、备份只需拷贝目录 |
| 容器固定 `python:3.12-slim` | wheel 兼容可复现；核心依赖在 3.13 本地同样可用（QA 用 3.13） |

---

## 7. 共享知识 / 跨文件约定（工程师必读）

| # | 约定 |
| --- | --- |
| **7.1** | **统一账单模型（12 字段）**：`id, occurred_at, amount, direction, merchant, title, source, payment_method, raw_serial_no, category, note, raw_ref(→raw_id), duplicate_group_id`。DB 内部用 `amount_cent`（整数分），对外 API `amount` 为**元字符串 2 位小数**。 |
| **7.2** | **枚举（唯一来源 `schemas.py`，前端 `api.ts` 一一对齐）**：`Source = wechat / alipay / cmb / boc / ocr / manual`；`Direction = expense / income / neutral`；`Category = 餐饮 交通 购物 居住 娱乐 医疗 教育 转账 还款 收入 其他 退款`（11 内置 + 退款）；`GroupStatus = pending / merged / split / ignored / undone`；`ImportStatus = pending / parsing / success / partial / failed / revoked`；`ImportChannel = file / mail / ocr / manual`；`AuditAction = detect / merge / split / ignore / unignore / undo / revoke_import / edit / delete`。 |
| **7.3** | **统计口径（D-Q4，界面必须常驻注明）**：看板 / 明细 / 导出**唯一查询** `v_effective_transactions`；`merged` 组只取代表行（组内最早 `occurred_ts`）；`neutral` 不计入总收支与占比分母；退款 = `income` + `category=退款`；界面常驻口径文案取自 `GET /api/settings` 的 `stat_caliber_text`；**禁止**直接查 `transactions` 拼统计。 |
| **7.4** | **时间与金额**：`occurred_at` 存 Asia/Shanghai（UTC+8）ISO8601 字符串 `YYYY-MM-DD HH:MM:SS`，另存 `occurred_ts`（epoch 秒）与 `occurred_date`（`YYYY-MM-DD`）供分桶；金额 DB 用 `amount_cent` 整数分，`Decimal` 量化 `ROUND_HALF_UP` 到 2 位；对外 API `amount` 为**元字符串 2 位小数**；汇总一律 `SUM(amount_cent)` 整数聚合后再转 `Decimal`，杜绝浮点误差。 |
| **7.5** | **解析器协议**：`parsers/__init__.py` 提供 `PARSER_REGISTRY`、`@register(source)` 装饰器、`detect_source(filename, sample)`；每个 parser 签名 `(path, raw_bytes, secret_book) -> ParseResult(source: str, rows: list[RawRow], errors: list[str])`；`RawRow` 含 12 个统一字段 + `original_direction` + `raw_payload`；`common.py` 负责编码探测 / 说明头定位 / 列名别名 / `norm()`；新增来源只需「加 1 个解析函数 + 1 句 register」，**不得改 `ImportService`**。（完整 `ParseContext` / `ParseResult.meta` 规格见 §3.5） |
| **7.6** | **API 契约**：前缀 `/api`；统一响应 `{code:int, data, message:str}`，`code=0` 成功；错误码 `1001` 参数错误、`1002` 未授权、`2001` 解析失败、`2002` 导入冲突、`3001` 组状态冲突、`5001` OCR 不可用、`5002` OCR 超时 / 失败；`BizError` 统一由 `api.py` 映射，**禁止在端点里各写一套**；分页统一 `page/page_size/total`。（完整码表与 HTTP 映射见 §3.8，端点与分页参数见 §3.7） |
| **7.7** | **配置与安全**：`get_settings()` 优先级 **环境变量 > `settings` 表 > 内置默认**；`SecretStore` 用 Fernet，密钥文件 `data/.secret_key`（0600、不入库、不进 Git）；邮箱授权码与密码本**密文入库**、界面只回名称与 `has_value`；日志脱敏 `Filter` 过滤 `password/token/authorization/secret/appkey` 等；`AccessGuard` 只拦 `/api/*` 且放行 `/api/health`，静态资源不拦。 |
| **7.8** | **合并与撤销**：代表行默认取组内最早 `occurred_ts` 且非 `neutral`；`merge` 只改 `duplicate_groups.status` 与 `duplicate_group_members`，**绝不改 `transactions` / `raw_transactions`、绝不物理删行**；`merge_audits` append-only 存 `before_snapshot` / `after_snapshot`；`undo` 置 `undone` 并解除成员关联，按快照逐字段 `verified` 校验。 |
| **7.9** | **检测参数默认值**：`window_days=3`、`similarity_threshold=0.75`；金额相等为**硬门槛**；权重 时间差 0.25 / 商户标题 `difflib` 相似度 0.35 / 跨来源 0.25 / 支付方式一致 0.15；同源且无流水号对乘 `0.85` 惩罚；分桶键 `(amount_cent, occurred_date)` 取相邻 ±w 日桶，命中 `idx_bucket`；G1~G7 硬门槛见 §3.4；UnionFind 组聚合；`duplicate_suppressions` 防反复提示；检测阶段**只读 `transactions`**。（§3.4.3 给出含 `S_amount` 基线的 5 项 `w_*` 常量表与验收演算，实现以该表为准） |
| **7.10** | **前后端对齐**：`frontend/src/api.ts` 的 `Source` / `Direction` / `Category` / `GroupStatus` / `ImportStatus` 枚举与 `schemas.py` 一一对齐；`api.ts` 统一拆包 `{code,data,message}`、自动附加 `X-Access-Token`、错误 Toast；5 个页面统一四态（加载 / 空 / 错误 / 正常）；删除 / 合并 / 回滚 / 撤销一律走 `ConfirmDialog` 二次确认；`tailwind.config.js` 必须 `corePlugins.preflight=false`。 |

---

## 8. 待明确事项与风险

| 风险 | 默认值 | 缓解措施 |
| --- | --- | --- |
| ① **OCR 精度与 J900 无 GPU** | `ocr_provider=rapidocr`、单张 ≤10s、并发 1、懒加载 + 空闲卸载 | RapidOCR ONNX CPU；依赖缺失 / 超时降级为纯手工录入（`5001/5002` 走 HTTP 200 + 空候选），OCR extra 与核心依赖物理隔离，模型不常驻 |
| ② **招行 PDF 文本表格兼容** | 默认按文本型 PDF 处理 | `pdfplumber.extract_tables` + `common.py` 列名别名兜底；提取失败引导用户改导 CSV / XLSX，不阻塞其他导入通道 |
| ③ **加密 ZIP / PDF 密码本** | 默认不存明文、不上传 | Fernet 本地加密、密钥 `data/.secret_key` 本地自管；密码本密文入库，界面只回名称与 `has_value` |
| ④ **本机无 docker 命令导致无法构建验证** | 本地不做镜像构建 | 只做 YAML / Dockerfile 静态校验；A1 容器运行需在 J900 上由用户实测，README 注明该限制 |
| ⑤ **各家 IMAP 行为差异** | host / port / folder 可配、拉取间隔 30 分钟 | `BODY.PEEK` + `processed_uids` 幂等，不改已读、不删信；连接 / 超时分别落 `4001` / `4003` |
| ⑥ **相似度阈值误判率** | `similarity_threshold=0.75`、`same_source_penalty=0.85` | 7 条硬门槛 G1~G7 + `duplicate_suppressions` 抑制表 + 满足硬条件自动合并 / 其余人工确认；自动合并同样受 C6 只读约束，检测阶段只读交易行 |
| ⑦ **真实账单样例缺失** | 使用脱敏合成样例 | `backend/tests/fixtures/` 合成 fixtures + `labels.json`；用户实测后按 §2.4 补充真实脱敏样例再回归解析器 |
| ⑧ **金额 / 时区口径** | UTC+8（Asia/Shanghai）、人民币元、2 位小数 | `amount_cent` 整数分 + `SUM(amount_cent)` 整数聚合、`ROUND_HALF_UP`；`neutral` 排除；界面常驻口径文案取自 `stat_caliber_text` |

（文档结束 · v1.0 · 下一步移交工程师按 T01~T05 施工）
