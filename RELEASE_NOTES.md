## v1.3.0 — PDF 加密附件 6 位数字口令自动恢复

### 新增

- **PDF 口令自动恢复**：中行每份流水的打开口令独立随机（常见 6 位数字），逐份去 App 查询很麻烦。当邮箱导入或手动上传的 PDF 所有密码本候选都返回 `2004`（需要口令）时，服务会自动在独立子进程里多核爆破 `000000–999999`；命中后把口令写进密码本、直接完成入库，拉取日志记 `pdf_crack_success`。破不出来则保持原来的 `retry_pending`，不写错幂等标记，下一轮仍可重试。
- 新增后端模块 `backend/app/pdfcrack.py` 与配套单元测试 `backend/tests/test_pdfcrack.py`。

### 改进

- 新增设置 `pdf_auto_crack`（默认 `true`）与 `pdf_crack_max_seconds`（默认 300 秒，范围 30–1800），可通过设置接口或 `BILL_ANALYZER_PDF_AUTO_CRACK` / `BILL_ANALYZER_PDF_CRACK_MAX_SECONDS` 环境变量调整。
- 版本号 `1.2.0` → `1.3.0`；README 第 10 章与 `.env.example` 补充自动破解的适用范围与配置说明。

### 适用范围与性能

- 支持 Standard V1/R3、RC4-40、6 位数字口令的 PDF（中行交易流水即此类）。其它加密版本或非 6 位数字口令会快速跳过，仍需人工填入密码本。
- J900（Celeron J1900 四核）全量 100 万候选实测约 **153 秒**。

### 验证与升级

- 全量测试：**293 passed / 1 skipped**；生产部署后健康检查正常，端到端爆破验证通过。
- 升级：覆盖代码后重启容器即可，已有数据无需迁移。J900 回退点：`/opt/bill-analyzer/backups/20261120-pdfcrack/`（`orig_*.py` 为改动前版本）。
