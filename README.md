# Trace_Money · 个人账单汇聚、去重与分析

本地优先 / 断网可用 / 零第三方云上传。把微信支付、支付宝、招商银行信用卡、中国银行交易流水汇聚成一个可信账本，满足硬条件的重复消费**自动合并**、其余**人工确认**，并以本地 Web 看板呈现消费结构。

> 硬约束：合并绝不物理删除原始行；原始行、归一化交易、合并视图分层存储；自动合并只改组状态与成员角色并写审计，交易行零写入、可一键撤销。

## 飞牛 fnOS / Docker 一键部署（预构建镜像，无需命令）

镜像由 GitHub Actions（`.github/workflows/docker-publish.yml`）自动构建并推送到 GitHub Container Registry：

- `ghcr.io/wangsong-zz/trace_money:latest` —— 标准版（无 OCR，体积小）
- `ghcr.io/wangsong-zz/trace_money:ocr` —— 含 OCR 引擎（截图识别）

**飞牛 fnOS（纯界面操作，不需要 SSH）**：

1. 打开飞牛「Docker」→「Compose」→「新增项目」，项目名填 `bill-analyzer`，选择存放路径；
2. 把仓库根目录 `docker-compose.yml` 的内容粘贴进去（或上传该文件）；
3. 把 `BILL_ANALYZER_ACCESS_TOKEN` 的默认占位口令 `change-this-token` 改成自己的访问口令；
4. 点击部署，等待容器 `bill-analyzer` 健康后，浏览器访问 `http://<NAS IP>:8000`。

**其他 Docker 环境（命令行）**：在仓库目录执行 `docker compose up -d`，其余同上。

> **GHCR 包可见性（首次必看）**：本仓库为私有仓库时，首次推送的镜像包默认也是私有的，飞牛拉取会报 401/403。到 GitHub 仓库「Packages」→ 点开 `trace_money` 包 →「Package settings」把 Visibility 改为 **Public**（镜像内包含后端源码，确认可公开即可）；或保持私有并在飞牛的镜像仓库里配置 GitHub 账号凭据。
>
> **更新镜像**：推送代码到 `main` 后 Actions 会自动发布新的 `latest`；飞牛 Compose 项目里点「更新 / 重新部署」重新拉取即可，`data/` 数据保留。需要 OCR 时把 compose 里的镜像改为 `:ocr`、`BILL_ANALYZER_DISABLE_OCR` 改为 `"0"` 后部署。

## 0. 一键安装（新服务器从这里开始）

**一条命令装完**（Linux x86_64，需 root；已安装 Docker 即可，未装见下文「组件安装」）：

```bash
git clone https://github.com/wangsong-zz/Trace_Money.git && cd Trace_Money && sudo bash install.sh
```

脚本会自动完成：检查环境 → 校验前端产物 → 生成 `.env`（随机访问口令）→ 对齐 `data/` 权限 → 构建镜像 → 启动容器 → 健康检查 → 打印访问地址与口令。**幂等可重复执行**，只创建/替换 `bill-analyzer` 容器与镜像，不碰机器上其它服务。

**已经下载过源码包（无 git）**：解压后进入目录，直接 `sudo bash install.sh`。

常见可调项（都可选，直接加在命令前）：

```bash
PORT=8100 bash install.sh                          # 换端口，默认 8000
PIP_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple bash install.sh   # pip 走国内源
BASE_IMAGE=docker.m.daocloud.io/library/python:3.12-slim bash install.sh  # 基础镜像走加速站
ENABLE_OCR=1 bash install.sh                       # 需要截图识别时内置 OCR 引擎
INSTALL_DOCKER=1 bash install.sh                   # 没装 Docker 且网络可达时尝试自动装
```

> **为什么这次能一条命令装完**：`frontend/dist/`（已构建好的前端）已随仓库提供，安装时**不需要 node/npm、不需要现场构建前端**；发布镜像 `Dockerfile.release` 是单阶段，只拉 `python:3.12-slim` 一个基础镜像，不拉 `node:22-alpine`、也不拉 `dockerfile:1` 构建器镜像。三种网络环境的对策见第 6 章。

### 组件安装（尚未装 Docker 时）

脚本检测到没有 `docker` 会打印对应系统的安装命令；也可手动先装：

```bash
# CentOS / RHEL / Rocky / AlmaLinux
sudo yum install -y yum-utils
sudo yum-config-manager --add-repo https://download.docker.com/linux/centos/docker-ce.repo
sudo yum install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo systemctl enable --now docker

# Ubuntu / Debian
sudo apt-get update
sudo apt-get install -y docker.io docker-compose-plugin
sudo systemctl enable --now docker
```

国内拉不到官方安装源时，可用加速安装脚本：`bash <(curl -fsSL https://get.daocloud.io/docker)`。

## 1. 四种运行模式

| 模式 | 场景 | 启动命令 | 访问地址 |
| --- | --- | --- | --- |
| **A · 一键脚本（推荐，新服务器）** | 生产/小主机部署，一条命令 | `sudo bash install.sh` | `http://<主机IP>:8000` |
| **A2 · Docker Compose（预构建镜像，推荐；飞牛 fnOS 首选）** | 直接拉取 GHCR 镜像，无需本地构建 | `docker compose up -d`（或飞牛「Docker → Compose → 新增项目」粘贴 `docker-compose.yml`） | `http://<主机IP>:8000` |
| **A3 · Docker Compose（源码本地构建）** | 没 ghcr 可达 / 自定义 OCR 构建 | `cp .env.example .env && docker compose -f docker-compose.build.yml up -d --build` | `http://<主机IP>:8000` |
| **B · Python 本地直跑（已构建前端）** | 无 Docker、单进程托管全部页面 | `cd frontend && npm install && npm run build && cd ..` 然后 `cd backend && python -m uvicorn app.main:app --host 127.0.0.1 --port 8000` | `http://127.0.0.1:8000` |
| **C · 前后端分离开发** | 改前端时热更新 | 终端1：`cd backend && python -m uvicorn app.main:app --reload --port 8000`；终端2：`cd frontend && npm run dev` | `http://127.0.0.1:5173`（Vite 把 `/api` 代理到 `127.0.0.1:8000`） |
| **D · 仅后端 API（不构建前端）** | 本机自测 / CI / 接口联调 | `cd backend && python -m uvicorn app.main:app --port 8000`，随后 `curl http://127.0.0.1:8000/api/health` | 静态目录缺失时 `/` 返回**降级提示页**，`/api/*` 完整可用 |

模式 B/C/D 首次运行请先在 `backend/` 下执行 `python -m pip install -r requirements.txt`（可选 OCR：`python -m pip install -r requirements-ocr.txt`）。

> **模式 A / A2 数据目录权限**：`data/` 挂载到容器 `/app/data`，应用以 `appuser`（UID 10001）运行。一键脚本和 `deploy/install-centos7.sh` 都会自动 `chown -R 10001:10001 data`；compose 路径只有单个容器，入口脚本启动时先以 root 对齐属主（`chown -R 10001:10001 /app/data`），随后立即降权到 `appuser` 运行 uvicorn。若手动 `docker run` 跳过这些步骤，需先 `mkdir -p data && chown -R 10001:10001 data`，否则应用反复重启、8000 不监听。
>
> **前端已随仓库提供**：`frontend/dist/` 已纳入版本控制，安装时不需要 node/npm，也不需要现场 `npm ci && npm run build`。只有在**修改前端源码后**才需要第 2 章的构建命令，且需把新 `dist/` 一并更新到部署目录。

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
- `neutral`（还款、转账、账户内互转；含**本人名下银行账户之间互转的正数转入**，如中行流水里对方账户名 == 持卡人姓名的转账；也含**本人支付宝/微信钱包与银行卡之间的提现/充值**，包括中行流水里正数的「支付宝余额提现」「网上快捷提现」或对方账户名就是支付宝/财付通/微信/微信支付的提现回卡）**不计入**总收支、占比分母，**不参与**重复检测。
- 退款归一为 `direction=income` 且 `category=退款`；原始方向保留在 `raw_transactions.original_direction` 与 `raw_payload`。
- 合并只改组状态并写审计，**绝不物理删除原始行**；撤销后统计口径恢复。
- **自动合并硬条件**（开关 `auto_merge_same_store`，默认开启）：同一天 + 同一家店 + 相同金额 + 同一收支方向 + 每来源最多一条 + 每条成员出自两份不同账单（`import_id` 两两不同）+ 两边都有精确时刻时相差 ≤2 分钟。信用卡对账单常只有记账日期（归一化成 `T00:00:00` 占位），此时跳过时间判定、由「同一自然日」兜底。渠道镜像另有「严格 1:1」硬约束：同一条银行流水若同日同额匹配到 ≥2 条明细（无论商户名是否相同、间隔多久，如一条银行流水配到两条同商户的哈啰出行/铁路12306/济南地铁明细），判定为歧义、所有相关镜像边一律不成组——一笔银行支付只对应一条渠道明细，避免把两笔独立消费绑成待审核组。可用 `POST /api/duplicates/auto-merge`（`dry_run` 试算）手动触发；撤销后写抑制对，不会被下一轮扫描重新合上。
- **同源跨账单精确重复（v1.4.0 新增）**：两份不同账单的重叠期里，同一笔交易以完全相同的日期、时刻、金额、商户与摘要重复出现时（银行流水无流水号，常规打分会被同源惩罚压到阈值以下），走独立硬证据通道直接成边并自动合并：同源 + 同额 + 同一自然日 + 同向非 neutral + 商户与摘要规范化后逐字相同 + 出自两份不同账单 + 可比时刻相差 ≤2 分钟（只有记账日期的账单跳过时刻比较）。同一份账单内的两笔同日同额同商户消费按设计保留为独立交易，避免误删真实消费。
- 统一时区 `Asia/Shanghai (UTC+8)`，人民币元，2 位小数，`ROUND_HALF_UP`。

## 4. 凭据、日志与备份

- 邮箱授权码等敏感值经 **Fernet** 加密写入 `data/secrets`，密钥文件为 `data/.secret_key`（首次启动自动生成，权限 600）。
- 界面不明文回显凭据；日志经 `RedactingFilter` 脱敏（password / token / 授权码 / 已注册密钥值）。
- 访问口令通过环境变量 `BILL_ANALYZER_ACCESS_TOKEN` 设置；`AccessGuard` **只拦 `/api/*`**，放行 `/api/health` 与所有静态资源；前端请求头携带 `X-Access-Token`。
- 所有数据落在 `data/`：`bill.db`（SQLite，WAL）、`uploads/`、`exports/`、`logs/`、`models/`。
- 备份：停止写入后打包整个 `data/` 目录；恢复时整体拷回即可（`.secret_key` 必须与 `bill.db` 一起备份，否则加密凭据无法解密）。Docker 模式 `./data:/app/data` 已持久化，容器重启不丢数据。

## 5. 本机无 Docker 时的说明

本机若 `docker` 命令不可用（例如 Windows 开发环境），`Dockerfile` / `docker-compose.yml` 仅做**静态校验**（YAML 语法、指令与端口/挂载/healthcheck/restart 配置检查），**不构建镜像、不启动容器**。请使用模式 B/C/D 完成等价自测；部署到 J900 时再执行 `docker compose up -d --build`。

## 6. 生产安装完整指南（含三种网络情况）

一键命令见第 0 章。本章说明前置条件、不同网络环境下如何选参数，以及验证与运维。

### 6.1 前置条件（只需要 Docker）

- **系统**：Linux x86_64（CentOS 7 / Ubuntu 18.04+ 等），内存 ≥1GB、磁盘 ≥1GB。
- **Docker**：安装方法见第 0 章「组件安装」。一键脚本**不强依赖 Docker Compose**——它用 `docker build` + `docker run`，因此 compose 版本差异不会导致部署失败。
- **源码**：仓库自带 `frontend/dist/`，无需 node/npm。

### 6.2 一键安装

```bash
git clone https://github.com/wangsong-zz/Trace_Money.git && cd Trace_Money && sudo bash install.sh
```

执行完后按屏幕提示打开 `http://<主机IP>:8000`，输入打印出的访问口令。

### 6.3 无法拉取镜像怎么办（按网络情况对号入座）

安装失败绝大多数是**网络出口问题**（拉不到基础镜像 `python:3.12-slim` 或 pip 依赖），不是代码问题。按你的网络环境选一种：

**情况一：能正常访问 Docker Hub 和 PyPI** → 无需任何参数，直接 `sudo bash install.sh`。

**情况二：Docker Hub 受限，但能访问国内镜像站 / pip 镜像**（国内主机常见）→ 用环境变量换源：

```bash
# 基础镜像走国内加速站 + pip 走清华源
BASE_IMAGE=docker.m.daocloud.io/library/python:3.12-slim \
PIP_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple \
sudo bash install.sh
```

- 基础镜像可换成你网络可达的任意 Python 3.12 镜像源，例如 `docker.1ms.run/library/python:3.12-slim`。
- 也可给 Docker 守护进程配加速（对**所有**镜像生效，需重启 docker，会影响其它服务，请知悉）：编辑 `/etc/docker/daemon.json` 写入 `{"registry-mirrors":["https://docker.m.daocloud.io","https://docker.1ms.run"]}`，`systemctl daemon-reload && systemctl restart docker` 后重跑脚本。
- pip 其他可选源：阿里 `https://mirrors.aliyun.com/pypi/simple`、清华 `https://pypi.tuna.tsinghua.edu.cn/simple`。

**情况三：完全无法拉取任何镜像（离线内网 / 出口封锁）** → 用「一台能联网的机器」导出镜像再导入，全程不再联网构建：

```bash
# —— 在第 1 步：能联网的机器上（任意 Linux/Mac/装了 Docker 的机器）——
docker pull python:3.12-slim
docker save -o python312.tar python:3.12-slim

# —— 第 2 步：把两样东西拷到目标服务器 ——
#   a) python312.tar
#   b) 整个项目目录（在能联网的机器上 git clone 后，连同 frontend/dist 一起打包）
scp python312.tar <user>@<服务器IP>:/tmp/

# —— 第 3 步：目标服务器上导入镜像后安装 ——
docker load -i /tmp/python312.tar
cd <解压后的项目目录> && sudo bash install.sh
```

脚本检测到本地已有 `python:3.12-slim` 会跳过拉取；pip 依赖若也需离线，可在联网机下载 wheel 搭本地源，或用 `PIP_INDEX` 指向内网 PyPI 镜像。

> 若连 pip 也无法联网：源码 `backend/requirements.txt` 依赖不多（约 11 个核心包），可在联网机 `pip download -r backend/requirements.txt -d wheels/`，把 `wheels/` 一并拷到目标机，改用本地目录源安装（需据实际环境微调 `PIP_INDEX`）。

### 6.4 验证

```bash
curl http://127.0.0.1:8000/api/health     # 应返回 200，含 status/version/schema_version
docker ps --filter name=bill-analyzer      # 状态 Up (healthy)
docker logs -f bill-analyzer               # 启动日志
```

浏览器打开 `http://<服务器IP>:8000`。断网后刷新，看板/明细/导入/导出不应发起任何第三方域名请求。

### 6.5 运维

- **改配置**：编辑 `<APP_DIR>/.env`（默认 `/opt/bill-analyzer/.env`）后 `docker restart bill-analyzer`。
- **升级**：下载新版本源码到同目录，重跑 `sudo bash install.sh`（幂等，只替换本项目容器/镜像，`data/` 保留）。
- **备份**：停止写入后打包整个 `data/`（含 `bill.db` 与 `.secret_key`，两者必须一起备份）。
- **卸载**：`docker rm -f bill-analyzer && docker rmi bill-analyzer:local`（数据仍在 `data/`，确认不需要后一并删除）。
- **镜像默认不含 OCR 引擎**，截图走手工录入降级（功能不残缺）；需要截图识别见第 9 章。

### 6.6 使用 Docker Compose 管理（A2 / A3）

仓库提供两份 Compose 文件，按场景选用：

**① `docker-compose.yml`（预构建镜像，推荐 / 飞牛 fnOS 首选）**

直接拉取 GHCR 上由 CI 构建好的镜像（`ghcr.io/wangsong-zz/trace_money:latest`），不在本机构建，不需要 `.env` 文件，也不需要 node/pip/apt 源。飞牛 fnOS 的步骤见文首「飞牛 fnOS / Docker 一键部署」；命令行环境：

```bash
docker compose up -d          # 拉取镜像并启动
docker compose logs -f bill-analyzer
```

- **访问口令 / 检测参数**：直接改 `docker-compose.yml` 的 `environment`（也可用 `PORT` 环境变量覆盖端口，默认 8000）。
- **数据与权限**：`./data` 挂载到 `/app/data`，服务入口脚本启动时自动把属主对齐到 UID 10001 并降权到 `appuser` 运行，只启动 `bill-analyzer` 一个容器（无需 `data-init`）；SELinux Enforcing 宿主机报权限错误时，把挂载改成 `./data:/app/data:z`。
- **升级**：重新拉取最新镜像后重建（`docker compose pull && docker compose up -d`，飞牛里点「更新 / 重新部署」）；`data/` 保留，数据不丢。
- **从一键脚本切换**：`docker rm -f bill-analyzer`（保留 `data/` 与 `.env`），在项目目录执行 `docker compose up -d` 即可接管，数据不丢。

**② `docker-compose.build.yml`（源码本地构建，等价 `install.sh`）**

基于单阶段 `Dockerfile.release`（只拉 `python:3.12-slim` 一个基础镜像，不拉 `node`），直接打包仓库内 `frontend/dist`；弱网 / 无法访问 ghcr.io 时更可控：

```bash
cp .env.example .env           # 编辑 .env：至少设置 BILL_ANALYZER_ACCESS_TOKEN（可用 openssl rand 生成）
docker compose -f docker-compose.build.yml up -d --build
```

弱网 / 国内环境在 `.env` 中（或命令行前缀）指定可达的基础镜像与 pip 源后重建：

```ini
BASE_IMAGE=docker.m.daocloud.io/library/python:3.12-slim
PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
```

- **端口**：`.env` 的 `PORT`（默认 8000）。
- **运行配置**：`.env` 通过 `env_file` 整体传入容器（与 `install.sh` 的 `--env-file` 一致），访问口令、OCR 开关、检测参数、PDF 自动恢复等都写在 `.env`；`DATA_DIR` / `STATIC_DIR` 由 compose 固定为容器内 `/app/data`、`/app/static`，`.env` 里给本地直跑用的相对路径不会生效。
- **运维**：`docker compose -f docker-compose.build.yml logs -f bill-analyzer`、`docker compose -f docker-compose.build.yml down`（只删容器不删 `data/`）。

## 7. 目录结构

```
install.sh           一键安装脚本（新服务器入口，幂等）
Dockerfile.release   弱网友好的单阶段发布镜像（只拉 python 一个基础镜像，不构建前端）
Dockerfile           多阶段镜像（开发用，含 node 构建前端阶段）
docker-compose.yml       预构建镜像部署（拉取 ghcr.io，飞牛 fnOS / 一键部署用）
docker-compose.build.yml 源码本地构建部署（等价 install.sh，可传 BASE_IMAGE / PIP_INDEX_URL / ENABLE_OCR）
.github/workflows/docker-publish.yml  自动构建并推送 latest / ocr 镜像到 GHCR
backend/app/         FastAPI 应用（config / db / schemas / parsers / services / duplicate / channels / api / main）
backend/app/duplicate.py   重复检测评分与成组（时间窗口 / 相似度 / 5 项权重 / 同源跨账单精确通道）
backend/app/channels.py    邮箱 IMAP / Fernet 密码本 / 调度 / OCR Provider 与候选校对
backend/tests/       pytest 用例与脱敏合成 fixtures（禁止真实账单）
backend/tests/fixtures/  cmb.pdf / wechat_screenshot.png / encrypted_bills.zip / labels.json
frontend/src/        React + Vite + MUI + Tailwind 页面
frontend/dist/       已构建前端产物（随仓库提供，安装时无需 node/npm）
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
- `folder`：监听文件夹，默认 `INBOX`。（QQ 邮箱「账单 / 邮件归档」是聚合文件夹、IMAP 读不全，拉取不到账单见 [第 11 章常见问题](#11-常见问题faq)。）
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

**开箱现况**：发布镜像 `Dockerfile.release`（`install.sh`、`docker-compose.build.yml` 与 GHCR `latest` 镜像使用）的构建参数 `ENABLE_OCR` 默认 `0`，镜像只安装 `backend/requirements.txt` 核心依赖，不含 `rapidocr-onnxruntime` / `onnxruntime` / `pytesseract` / `tesseract-ocr`；`.env.example` 与 `docker-compose.yml` 的 `BILL_ANALYZER_DISABLE_OCR` 默认 `1`（1 = 关闭）。因此 J900 默认「无 OCR 引擎」，截图自动降级为手工录入——这是设计内的保守策略，功能并不残缺，手工录入同样能确认入账。

**为什么不能只在容器里 pip install**：`docker compose exec bill-analyzer pip install -r /app/requirements-ocr.txt` 只写入运行中容器的可写层，**容器重建 / 镜像更新 / 重新 `up -d` 后立即丢失**，不能作为持久方案。

**启用方式 A · 直接用预构建 OCR 镜像（飞牛 / 预构建部署）**：CI 已额外推送 `ghcr.io/wangsong-zz/trace_money:ocr`（以 `ENABLE_OCR=1` 构建）。把 `docker-compose.yml` 里 `bill-analyzer` 服务的镜像改为 `ghcr.io/wangsong-zz/trace_money:ocr`、`BILL_ANALYZER_DISABLE_OCR` 改为 `"0"`，重新部署即可。

**启用方式 B · 本地源码构建 OCR 镜像**：只改 `.env` 两个变量，无需手改 Dockerfile：

```ini
# .env
BILL_ANALYZER_ENABLE_OCR=1      # 构建期：把 OCR 依赖固化进镜像
BILL_ANALYZER_DISABLE_OCR=0     # 运行期：允许加载 OCR 引擎
```

```bash
docker compose -f docker-compose.build.yml up -d --build    # 必须带 --build，构建参数才会生效
```

`docker-compose.build.yml` 把 `ENABLE_OCR` 作为 `build.args` 传给 `Dockerfile.release`：`ENABLE_OCR=1` 时额外安装 `backend/requirements-ocr.txt`，以及 `tesseract-ocr` / `tesseract-ocr-chi-sim`（中文语言包）与 `libgl1` / `libglib2.0-0` 运行时库；`ENABLE_OCR=0` 时这些层完全跳过，镜像保持轻量。**改回 `0` 并重建即可卸载**，不需要编辑任何构建文件。Python 本地直跑（模式 B/C/D）不走该开关，直接 `pip install -r backend/requirements-ocr.txt` 并设 `BILL_ANALYZER_DISABLE_OCR=0` 即可。

**启用后自检**：`GET /api/ocr/providers` 的 `available` 应为 `true`（`providers` 列出可用引擎），`GET /api/health` 的 `ocr_available` 应为 `true`。若仍为 `false`，依次排查：① 镜像是否真的带 OCR 依赖（预构建方式用 `:ocr` 标签；自建方式确认 `BILL_ANALYZER_ENABLE_OCR=1` 且执行了 `up -d --build`，并可用 `docker exec bill-analyzer python -c "import importlib.util; print(importlib.util.find_spec('rapidocr_onnxruntime'))"` 验证）；② `BILL_ANALYZER_DISABLE_OCR` 是否为 `0`（默认值是 `1`，必须显式覆盖）；③ `OCR_PROVIDER` / `BILL_ANALYZER_OCR_PROVIDER` 是否为 `rapidocr` 或 `tesseract`。

**资源提醒**：`onnxruntime` 与本地模型会显著增加镜像体积与常驻/峰值内存，J900（x86，≤4GB 内存）建议按需启用、不必默认全开。运行时已有节流：模型懒加载、并发 1、单张 10s 超时、空闲 300s 卸载。不启用 OCR 时截图仍可手工录入并正常入账，其余看板 / 明细 / 导入 / 导出功能完全不受影响。

## 10. 加密附件与密码本

- 微信支付 / 支付宝导出的账单常为**加密 ZIP**，招商银行信用卡对账单与中国银行交易流水常为**加密 PDF**（中行流水为带打开口令的文本表格，口令值按银行 App 提示填入密码本的 `pdf:*` 条目，多条候选会依次尝试）。导入中心「手动上传」提供「加密 ZIP 密码」「PDF 密码」临时输入；未填写时后端会用密码本中的候选密码依次尝试解密。
- **PDF 口令自动恢复（v1.3.0 新增）**：中行每份流水的打开口令独立随机（常见 6 位数字），逐份去 App 查密码很麻烦。当邮箱导入或手动上传的 PDF 所有密码本候选都返回 `2004`（需要口令）时，服务会自动在独立子进程里多核爆破 `000000–999999`；命中后把口令写进密码本、直接完成入库，拉取日志记 `pdf_crack_success`。破不出来则保持原来的 `retry_pending`，不写幂等标记，下一轮仍可重试。
  - **适用范围**：Standard V1/R3、RC4-40、6 位数字口令的 PDF（中行流水即此类）。其它加密版本或非 6 位数字口令会快速跳过，仍需人工填密码本。
  - **配置**：`pdf_auto_crack`（默认 `true`，环境变量 `BILL_ANALYZER_PDF_AUTO_CRACK=0` 关闭）、`pdf_crack_max_seconds`（默认 300 秒，范围 30–1800，环境变量 `BILL_ANALYZER_PDF_CRACK_MAX_SECONDS`），可在「配置中心 → 检测参数」的 `GET/PUT /api/settings` 查看与修改。4 核 Celeron 上全量 100 万候选实测约 150 秒。
- 邮箱自动拉取附件同样支持：ZIP 用 `pyzipper` 解密解压后逐文件交给统一导入管线，PDF 密码透传到解析器；解密失败只影响该文件并在导入结果里给出原因，不中断整批。
- 「配置中心 → 密码本」（`GET/POST /api/secrets`、`DELETE /api/secrets/{key}`）：值以 **Fernet** 对称加密写入 `data/secrets`，界面与接口只返回 `key` / `configured` / `has_value` / `updated_at`，**绝不明文回显**；保存后输入框立即清空。新增同名 key 覆盖旧密文，删除走二次确认。
- **备份要求**：主密钥文件 `data/.secret_key`（首次启动自动生成，权限 600）必须与 `data/bill.db` 一起备份，否则加密凭据无法解密；日志文件经 `RedactingFilter` 脱敏（password / token / 授权码 / 已注册密钥值）。整体备份 / 恢复只需停止写入后打包、拷回整个 `data/` 目录。

## 11. 常见问题（FAQ）

### 邮箱连接正常，但「立即拉取」扫描不到账单 / 发现附件 0 个（QQ 邮箱）

**现象**：邮箱配置、测试连接和授权码都正常，拉取日志显示「扫描 1 封 / 发现附件 0 个」，或收件箱扫到几十封却全都没有附件。

**原因**：QQ 邮箱网页版里的「账单」「邮件归档」是服务端的**聚合 / 智能文件夹**，不是真实 IMAP 文件夹。通过 IMAP 连接时只能读到同名的普通文件夹子集（常见表现是网页显示 25 封、IMAP 的 `STATUS` 只返回 `MESSAGES 1`，或网页显示 400+ 封、IMAP 仅 7 封），而且被读到的那封往往只是通知邮件、MIME 里没有可下载附件。系统本身按 IMAP 返回的邮件列表处理，因此只换文件夹名解决不了。

**处理办法**：

1. **新账单**（推荐）：在 QQ 邮箱网页版「设置 → 收信规则」中新增规则，把来自微信支付、支付宝、各银行账单地址的邮件自动移动到**新建的普通文件夹**（如 `账单邮件`，不要使用 QQ 自带的「账单」聚合文件夹）；然后在系统「配置中心 → 邮箱与规则」把「邮件文件夹」改成该普通文件夹（IMAP 中的路径通常是 `其他文件夹/账单邮件`），保存并「立即拉取」。之后新收到的账单即可自动拉取。
2. **历史账单**：聚合文件夹里的旧邮件 IMAP 拿不到，需在 QQ 邮箱网页版手动下载附件（`.zip/.pdf/.xlsx/.csv`），再到系统「导入中心 → 手动上传」导入。
3. **验证文件夹是否可读**：可在容器终端执行只读命令查看某文件夹在 IMAP 中的真实邮件数，若 `MESSAGES` 远小于网页显示数量，即说明该文件夹是聚合视图：

   ```bash
   docker exec -it bill-analyzer python - <<'PY'
   import imaplib
   from app.channels import MailService, _encode_mailbox
   svc = MailService(); cfg = svc._effective(svc._ensure_row())
   c = imaplib.IMAP4_SSL(cfg["host"], cfg["port"], timeout=60); c.login(cfg["username"], cfg["password"])
   enc = _encode_mailbox("其他文件夹/账单邮件")
   print(c.select(enc, readonly=True))
   print(c.status(enc, "(MESSAGES UNSEEN UIDNEXT)"))
   c.logout()
   PY
   ```

4. **注意**：系统按文件夹名记录已处理 UID（`settings` 表 `mail.processed_uids::<文件夹>`），更换或移动文件夹后若怀疑旧记录挡住重拉，可清掉对应文件夹的已处理记录再拉取；只支持 `.csv/.txt/.xlsx/.xlsm/.pdf/.zip` 附件，图片、`.xls`、`.rar` 及「超大附件 / 云附件」链接会被忽略。
