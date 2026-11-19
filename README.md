# Trace_Money · 个人账单汇聚、去重与分析

本地优先 / 断网可用 / 零第三方云上传。把微信支付、支付宝、招商银行信用卡、中国银行交易流水汇聚成一个可信账本，满足硬条件的重复消费**自动合并**、其余**人工确认**，并以本地 Web 看板呈现消费结构。

> 硬约束：合并绝不物理删除原始行；原始行、归一化交易、合并视图分层存储；自动合并只改组状态与成员角色并写审计，交易行零写入、可一键撤销。

## 1. 四种运行模式

| 模式 | 场景 | 启动命令 | 访问地址 |
| --- | --- | --- | --- |
| **A · Docker Compose（推荐，J900 部署）** | 生产/小主机一键部署 | `cp .env.example .env && docker compose up -d --build` | `http://<主机IP>:8000` |
| **B · Python 本地直跑（已构建前端）** | 无 Docker、单进程托管全部页面 | `cd frontend && npm install && npm run build && cd ..` 然后 `cd backend && python -m uvicorn app.main:app --host 127.0.0.1 --port 8000` | `http://127.0.0.1:8000` |
| **C · 前后端分离开发** | 改前端时热更新 | 终端1：`cd backend && python -m uvicorn app.main:app --reload --port 8000`；终端2：`cd frontend && npm run dev` | `http://127.0.0.1:5173`（Vite 把 `/api` 代理到 `127.0.0.1:8000`） |
| **D · 仅后端 API（不构建前端）** | 本机自测 / CI / 接口联调 | `cd backend && python -m uvicorn app.main:app --port 8000`，随后 `curl http://127.0.0.1:8000/api/health` | 静态目录缺失时 `/` 返回**降级提示页**，`/api/*` 完整可用 |

模式 B/C/D 首次运行请先在 `backend/` 下执行 `python -m pip install -r requirements.txt`（可选 OCR：`python -m pip install -r requirements-ocr.txt`）。

> **模式 A 数据目录权限**：`docker-compose.yml` 会把宿主机 `./data` 挂载到容器 `/app/data`，并以一次性 `data-init` 容器自动把该目录属主改为容器内 `appuser`（UID 10001），无需手动 chown；该容器复用应用镜像 `bill-analyzer:local`，不额外拉取第三方镜像。若跳过 compose、改用 `docker run` 或旧版部署脚本直接启动，需先执行 `mkdir -p data && chown -R 10001:10001 data`，否则应用会因无法写库而反复重启、8000 端口不监听。

## 2. 常用命令

```bash
# 后端语法检查 / 测试（在 backend/ 下）
python -m compileall app
python -m pytest -q
python -c "from app.db import connect, init_schema; c=connect(); init_schema(c); print(c.execute(\"SELECT count(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'\").fetchone()[0]); c.close()"

# 前端（在 frontend/ 下）
npm install            # 首次或依赖变更后；已有 package-lock.json 可用 npm ci
npm run build          # 产出 dist/
npm run typecheck      # tsc --noEmit
npm run dev            # 模式 C
```

`GET /api/health` 返回 `status / version / storage_path / ocr_available / mail_configured / access_required`；`GET /api/meta/enums` 返回全部枚举、错误码与统计口径文案。

## 3. 统计口径（界面常驻提示，看板/明细/导出唯一口径）

- 所有统计与导出只读取视图 **`v_effective_transactions`**：`is_deleted=0`、`is_revoked=0`、`direction != 'neutral'`。
- `merged` 组只取 `representative_txn_id` 代表行（其余成员仍完整保存在 `transactions` 与 `raw_transactions` 中，可逐条追溯）。
- 金额恒为正数（DB `amount_cent` 整数分；API `amount` 为元字符串 2 位小数），收支方向由独立字段 `direction ∈ {expense, income, neutral}` 表达。
- `neutral`（还款、转账、账户内互转）**不计入**总收支、占比分母，**不参与**重复检测。
- 退款归一为 `direction=income` 且 `category=退款`；原始方向保留在 `raw_transactions.original_direction` 与 `raw_payload`。
- 合并只改组状态并写审计，**绝不物理删除原始行**；撤销后统计口径恢复。
- **自动合并硬条件**（开关 `auto_merge_same_store`，默认开启）：同一天 + 同一家店 + 相同金额 + 同一收支方向 + 每来源最多一条 + 每条成员出自两份不同账单（`import_id` 两两不同）+ 两边都有精确时刻时相差 ≤2 分钟。信用卡对账单常只有记账日期（归一化成 `T00:00:00` 占位），此时跳过时间判定、由「同一自然日」兜底。渠道镜像另有「严格 1:1」硬约束：同一条银行流水若同日同额匹配到 ≥2 条明细（无论商户名是否相同、间隔多久，如一条银行流水配到两条同商户的哈啰出行/铁路12306/济南地铁明细），判定为歧义、所有相关镜像边一律不成组——一笔银行支付只对应一条渠道明细，避免把两笔独立消费绑成待审核组。可用 `POST /api/duplicates/auto-merge`（`dry_run` 试算）手动触发；撤销后写抑制对，不会被下一轮扫描重新合上。
- 统一时区 `Asia/Shanghai (UTC+8)`，人民币元，2 位小数，`ROUND_HALF_UP`。

## 4. 凭据、日志与备份

- 邮箱授权码等敏感值经 **Fernet** 加密写入 `data/secrets`，密钥文件为 `data/.secret_key`（首次启动自动生成，权限 600）。
- 界面不明文回显凭据；日志经 `RedactingFilter` 脱敏（password / token / 授权码 / 已注册密钥值）。
- 访问口令通过环境变量 `BILL_ANALYZER_ACCESS_TOKEN` 设置；`AccessGuard` **只拦 `/api/*`**，放行 `/api/health` 与所有静态资源；前端请求头携带 `X-Access-Token`。
- 所有数据落在 `data/`：`bill.db`（SQLite，WAL）、`uploads/`、`exports/`、`logs/`、`models/`。
- 备份：停止写入后打包整个 `data/` 目录；恢复时整体拷回即可（`.secret_key` 必须与 `bill.db` 一起备份，否则加密凭据无法解密）。Docker 模式 `./data:/app/data` 已持久化，容器重启不丢数据。

## 5. 本机无 Docker 时的说明

本机若 `docker` 命令不可用（例如 Windows 开发环境），`Dockerfile` / `docker-compose.yml` 仅做**静态校验**（YAML 语法、指令与端口/挂载/healthcheck/restart 配置检查），**不构建镜像、不启动容器**。请使用模式 B/C/D 完成等价自测；部署到 J900 时再执行 `docker compose up -d --build`。

## 6. J900 部署步骤

1. 将整个项目目录拷到 J900（x86，≤4GB 内存），确认已安装 Docker 与 Docker Compose 插件。
2. `cp .env.example .env`；如需局域网访问，设置 `BILL_ANALYZER_ACCESS_TOKEN` 为一个随机长口令。
   > `data/` 属主由 `data-init` 容器在启动时自动对齐（UID 10001）。若手动改过目录属主导致启动失败，执行 `chown -R 10001:10001 data/` 后 `docker compose up -d` 即可恢复。
3. `docker compose up -d --build`；首次构建会安装前端依赖并产出 `dist/`。
   > 提示：镜像默认**不含 OCR 引擎**，截图会走手工录入降级（设计内的保守策略，功能不残缺）；如需截图识别，请按第 9 章「在 J900（Docker）上持久启用 OCR」启用。
4. `curl http://127.0.0.1:8000/api/health` 应返回 200；浏览器打开 `http://<J900-IP>:8000`。
5. `docker compose logs -f` 观察启动日志；`docker compose restart` 后数据仍在（卷 `./data`）。
6. 断网验证：断开外网后刷新页面，看板、明细、导入、导出功能不应发起任何第三方域名请求。

## 7. 目录结构

```
backend/app/         FastAPI 应用（config / db / schemas / parsers / services / duplicate / channels / api / main）
backend/app/duplicate.py   重复检测评分与成组（时间窗口 / 相似度 / 5 项权重）
backend/app/channels.py    邮箱 IMAP / Fernet 密码本 / 调度 / OCR Provider 与候选校对
backend/tests/       pytest 用例与脱敏合成 fixtures（禁止真实账单）
backend/tests/fixtures/  cmb.pdf / wechat_screenshot.png / encrypted_bills.zip / labels.json
frontend/src/        React + Vite + MUI + Tailwind 页面
frontend/src/pages/Settings.tsx  配置中心（邮箱与规则 / 分类规则 / 检测参数 / 密码本）
frontend/src/components/Common.tsx  共享四态 / 二次确认 / 分页 / 差异高亮
frontend/src/components/Charts.tsx  图表封装（Recharts，仅随「总览看板」路由按需加载）
backend/tests/test_qa_hardening.py  交付后加固回归（日期 / 环境变量 / 日志脱敏 / 构建产物）
data/                运行时数据（不入库版本控制）
docs/                PRD.md / ARCHITECTURE.md / QA_REPORT.md（只读）
```

## 8. 邮箱自动导入配置

在「配置中心 → 邮箱与规则」中填写 IMAP 参数并保存，随后可「测试连接」「立即拉取」，拉取日志与调度状态同页可见。

**开启 IMAP 并生成授权码**（授权码 ≠ 登录密码，且只存本机 Fernet 密文）：

| 邮箱 | IMAP 主机 / 端口 | 获取授权码 |
| --- | --- | --- |
| QQ 邮箱 | `imap.qq.com` / 993 SSL | 设置 → 账户 → 开启「IMAP/SMTP 服务」，用短信验证后生成 16 位授权码 |
| 163 / 126 | `imap.163.com` / 993 SSL | 设置 → POP3/SMTP/IMAP → 开启 IMAP，新增「授权密码」 |
| 企业邮（腾讯企业邮 / Exchange） | 以服务商给出的 `imap.exmail.qq.com` 等为准 | 管理后台开启 IMAP；部分企业邮使用「客户端专用密码」或需管理员放行，若只支持 OAuth2 则无法用授权码直连 |

配置页字段含义：

- `enabled`：是否启用自动拉取；未启用时定时作业不注册（`POST /api/mail/scheduler/reload` 返回 4002 说明原因）。
- `host` / `port` / `use_ssl`：IMAP 服务器与端口，默认端口 993、SSL 开启。
- `username`：完整邮箱地址。
- **授权码**：`PUT /api/mail/config` 写入，`GET /api/mail/config` 只回 `secret_configured`（界面显示「已配置（不回显）」）；留空表示沿用已保存的密文，保存后输入框立即清空。
- `folder`：监听文件夹，默认 `INBOX`。
- `mark_as_read`：默认关闭，保持邮件未读。
- `interval_minutes`：拉取周期，**默认 30 分钟**；也可由 `mail_pull_interval_minutes` / `BILL_ANALYZER_MAIL_PULL_INTERVAL_MINUTES` 覆盖。

**邮件筛选规则**（`GET/POST /api/mail/rules`、`PATCH/DELETE /api/mail/rules/{id}`）：`name`、发件人匹配串 `sender_pattern`、主题匹配串 `subject_pattern`、`source_hint`（`wechat|alipay|cmb|boc|ocr|manual`，决定附件按哪家解析器导入；留空时按发件人 / 主题 / 附件名自动推断）、`priority`（小的先匹配）、`enabled`。两者至少填一个，支持子串 / 通配符、大小写不敏感。示例：

| 账单邮件 | 发件人匹配 | 主题匹配 | 来源提示 |
| --- | --- | --- | --- |
| 微信支付账单 | `wechat` | `微信支付账单` | `wechat` |
| 支付宝账单 | `alipay` | `支付宝账单` | `alipay` |
| 招行信用卡对账单 | `cmb` | `信用卡对账单` | `cmb` |

未配置任何规则时，全部附件走自动识别；命中规则的邮件附件复用统一导入管线（`channel=mail`）。

**安全性 / 幂等**：`IMAP4_SSL` + `SELECT ... readonly` + `FETCH (BODY.PEEK[])`，**不设置 `\Seen`、不删信、不改已读**；已处理邮件 UID 集合写在 `settings` 表，同一封邮件只处理一次（幂等跳过），重复上传同一附件仍由文件哈希与原始流水号兜底。拉取失败会写 `mail_logs` 并返回 4001 / 4002 / 4003 明确原因，绝不影响主服务；定时作业由进程内 APScheduler 承担，不需要 Celery / Redis。

## 9. 截图 OCR 与降级

- OCR 是**可选**能力，核心镜像默认不装：`python -m pip install -r backend/requirements-ocr.txt`（`rapidocr-onnxruntime` / `onnxruntime` / `pytesseract` / `Pillow` / `pyzipper`）。未安装时全部功能照常可用。
- 引擎切换：配置中心「检测参数 → OCR 引擎」写 `ocr_provider`（`rapidocr` 默认 / `tesseract`），对应环境变量 `BILL_ANALYZER_OCR_PROVIDER`（配置项名为 `OCR_PROVIDER`，注意需带 `BILL_ANALYZER_` 前缀才生效），也可用 `BILL_ANALYZER_DISABLE_OCR=0|1` 开关后台能力（`GET /api/ocr/providers` 可查当前引擎、是否可用、超时、并发与卸载时间）。
- 本机未装依赖 / 引擎被禁用 / 单张超时 / 未识别到文本时，`POST /api/ocr/jobs` 返回 **HTTP 200 + `code=5001`（引擎不可用）或 `5002`（超时/识别失败）+ 空候选**，同时仍返回可用的 `job.id`。导入中心「截图 OCR」Tab 会**直接切换为手工录入表格**：逐条填写时间、金额、方向、商户、标题、分类后，用 `POST /api/ocr/jobs/{id}/candidates` 增行、`PATCH /api/ocr/candidates/{id}` 改行、`DELETE`（软标记 `discarded`）删行，最后 `POST /api/ocr/jobs/{id}/commit` 一样入账，不阻塞任何导入。
- 资源约束：**模型懒加载**（只在首次识别时加载）、**并发 1**（进程内信号量）、**单张 10s 超时**（`ocr_timeout_seconds`）、**空闲 300s 卸载**（`ocr_unload_after_seconds`），生命周期关闭时释放引擎缓存。
- **OCR 只产候选，绝不自动入账**：候选表必须人工逐条校对（可编辑 / 增 / 丢弃）后点「确认入账」；入账时生成 `source=ocr` 候选 CSV 复用与三家解析器完全相同的归一化 / 幂等 / 事务写入管线，入账只新增交易、不物理删除任何原始行（重复判定在检测环节统一处理）。候选来源按契约固定为 `ocr`，截图所属账单渠道通过上传时的 `source_hint`（来源提示）标注。

### 在 J900（Docker）上持久启用 OCR

**开箱现况**：`Dockerfile` 的构建参数 `ENABLE_OCR` 默认 `0`，镜像只安装 `backend/requirements.txt` 核心依赖，不含 `rapidocr-onnxruntime` / `onnxruntime` / `pytesseract` / `tesseract-ocr`；`docker-compose.yml` 的 `BILL_ANALYZER_DISABLE_OCR` 默认 `1`（1 = 关闭）。因此 J900 默认「无 OCR 引擎」，截图自动降级为手工录入——这是设计内的保守策略，功能并不残缺，手工录入同样能确认入账。

**为什么不能只在容器里 pip install**：`docker compose exec bill-analyzer pip install -r /app/requirements-ocr.txt` 只写入运行中容器的可写层，**容器重建 / 镜像更新 / 重新 `up -d --build` 后立即丢失**，不能作为持久方案。

**启用方式：只改 `.env` 两个变量，无需手改 Dockerfile**：

```ini
# .env
BILL_ANALYZER_ENABLE_OCR=1      # 构建期：把 OCR 依赖固化进镜像
BILL_ANALYZER_DISABLE_OCR=0     # 运行期：允许加载 OCR 引擎
```

```bash
docker compose up -d --build    # 必须带 --build，构建参数才会生效
```

`docker-compose.yml` 把 `ENABLE_OCR` 作为 `build.args` 传给 `Dockerfile`：`ENABLE_OCR=1` 时额外安装 `backend/requirements-ocr.txt`，以及 `tesseract-ocr` / `tesseract-ocr-chi-sim`（中文语言包）与 `libgl1` / `libglib2.0-0` 运行时库；`ENABLE_OCR=0` 时这些层完全跳过，镜像保持轻量。**改回 `0` 并重建即可卸载**，不需要编辑任何构建文件。Python 本地直跑（模式 B/C/D）不走该开关，直接 `pip install -r backend/requirements-ocr.txt` 并设 `BILL_ANALYZER_DISABLE_OCR=0` 即可。

**启用后自检**：`GET /api/ocr/providers` 的 `available` 应为 `true`（`providers` 列出可用引擎），`GET /api/health` 的 `ocr_available` 应为 `true`。若仍为 `false`，依次排查：① `BILL_ANALYZER_ENABLE_OCR=1` 且执行了 `up -d --build`（`docker compose exec bill-analyzer python -c "import importlib.util; print(importlib.util.find_spec('rapidocr_onnxruntime'))"` 验证依赖是否真的进镜像）；② `BILL_ANALYZER_DISABLE_OCR` 是否为 `0`（compose 默认值是 `1`，`.env` 必须显式覆盖）；③ `OCR_PROVIDER` / `BILL_ANALYZER_OCR_PROVIDER` 是否为 `rapidocr` 或 `tesseract`。

**资源提醒**：`onnxruntime` 与本地模型会显著增加镜像体积与常驻/峰值内存，J900（x86，≤4GB 内存）建议按需启用、不必默认全开。运行时已有节流：模型懒加载、并发 1、单张 10s 超时、空闲 300s 卸载。不启用 OCR 时截图仍可手工录入并正常入账，其余看板 / 明细 / 导入 / 导出功能完全不受影响。

## 10. 加密附件与密码本

- 微信支付 / 支付宝导出的账单常为**加密 ZIP**，招商银行信用卡对账单与中国银行交易流水常为**加密 PDF**（中行流水为带打开口令的文本表格，口令值按银行 App 提示填入密码本的 `pdf:*` 条目，多条候选会依次尝试）。导入中心「手动上传」提供「加密 ZIP 密码」「PDF 密码」临时输入；未填写时后端会用密码本中的候选密码依次尝试解密。
- 邮箱自动拉取附件同样支持：ZIP 用 `pyzipper` 解密解压后逐文件交给统一导入管线，PDF 密码透传到解析器；解密失败只影响该文件并在导入结果里给出原因，不中断整批。
- 「配置中心 → 密码本」（`GET/POST /api/secrets`、`DELETE /api/secrets/{key}`）：值以 **Fernet** 对称加密写入 `data/secrets`，界面与接口只返回 `key` / `configured` / `has_value` / `updated_at`，**绝不明文回显**；保存后输入框立即清空。新增同名 key 覆盖旧密文，删除走二次确认。
- **备份要求**：主密钥文件 `data/.secret_key`（首次启动自动生成，权限 600）必须与 `data/bill.db` 一起备份，否则加密凭据无法解密；日志文件经 `RedactingFilter` 脱敏（password / token / 授权码 / 已注册密钥值）。整体备份 / 恢复只需停止写入后打包、拷回整个 `data/` 目录。
