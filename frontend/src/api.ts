/** 前端 API 客户端：类型与枚举对齐 backend/app/schemas.py（唯一来源）。 */

export const SOURCES = ['wechat', 'alipay', 'cmb', 'boc', 'ocr', 'manual'] as const;
export type Source = (typeof SOURCES)[number];

export const DIRECTIONS = ['expense', 'income', 'neutral'] as const;
export type Direction = (typeof DIRECTIONS)[number];

export const CATEGORIES = [
  '餐饮', '交通', '加油', '购物', '数码', '居住', '生活服务', '娱乐',
  '医疗', '教育', '人情往来', '转账', '还款', '收入', '其他', '退款',
] as const;
export type Category = (typeof CATEGORIES)[number];

export const GROUP_STATUSES = ['pending', 'merged', 'split', 'ignored', 'undone'] as const;
export type GroupStatus = (typeof GROUP_STATUSES)[number];

export const IMPORT_STATUSES = ['pending', 'parsing', 'success', 'partial', 'failed', 'revoked'] as const;
export type ImportStatus = (typeof IMPORT_STATUSES)[number];

export const IMPORT_CHANNELS = ['file', 'mail', 'ocr', 'manual'] as const;
export type ImportChannel = (typeof IMPORT_CHANNELS)[number];

export const AUDIT_ACTIONS = [
  'detect', 'merge', 'split', 'ignore', 'unignore', 'undo',
  'revoke_import', 'edit', 'delete',
] as const;
export type AuditAction = (typeof AUDIT_ACTIONS)[number];

export const DEFAULT_CATEGORY: Category = '其他';

/** 统计口径文案（与后端 config.STAT_CALIBER_TEXT 一致，作为接口不可用时的兜底）。 */
export const STAT_CALIBER_FALLBACK =
  '统计口径：仅统计 v_effective_transactions 视图；merged 组只取代表行，' +
  'neutral（还款/转账）不计入收支与占比、不参与重复检测；退款归 income/退款；' +
  '金额恒为正数并以 direction 表达收支；合并保留全部原始行、绝不物理删除。';

export interface ApiEnvelope<T> {
  code: number;
  data: T | null;
  message: string;
}

export type ToastSeverity = 'success' | 'error' | 'info' | 'warning';
export interface ToastDetail {
  message: string;
  severity: ToastSeverity;
}

export const TOAST_EVENT = 'bill-analyzer:toast';
export const DATA_CHANGED_EVENT = 'bill-analyzer:data-changed';
/** 访问口令失效 / 错误：api.ts 统一广播，AccessGate 监听后收回主界面并内联提示。 */
export const UNAUTHORIZED_EVENT = 'bill-analyzer:unauthorized';
/** 后端 AccessGuard 未授权响应：HTTP 401 + 业务码 1002（与 ERROR_CODES.UNAUTHORIZED 一致）。 */
const UNAUTHORIZED_STATUS = 401;
const UNAUTHORIZED_CODE = 1002;
const ACCESS_TOKEN_KEY = 'bill-analyzer.access-token';

/** 合并 / 撤销 / 编辑 / 删除后广播，让看板与明细联动刷新（D3）。 */
export function emitDataChanged(): void {
  window.dispatchEvent(new CustomEvent(DATA_CHANGED_EVENT));
}

export function emitToast(message: string, severity: ToastSeverity = 'info'): void {
  window.dispatchEvent(new CustomEvent<ToastDetail>(TOAST_EVENT, { detail: { message, severity } }));
}

export function getAccessToken(): string {
  return sessionStorage.getItem(ACCESS_TOKEN_KEY) ?? '';
}

export function setAccessToken(token: string): void {
  if (token) {
    sessionStorage.setItem(ACCESS_TOKEN_KEY, token);
  } else {
    sessionStorage.removeItem(ACCESS_TOKEN_KEY);
  }
}

/**
 * 统一未授权兜底：清除本地口令并广播 UNAUTHORIZED_EVENT，让 AccessGate 立即收回主界面。
 * 命中返回 true，调用方据此跳过全局 Toast（改由登录界面内联呈现，避免误导性提示）。
 */
export function handleUnauthorized(status: number, code?: number): boolean {
  if (status !== UNAUTHORIZED_STATUS && code !== UNAUTHORIZED_CODE) {
    return false;
  }
  setAccessToken('');
  window.dispatchEvent(new Event(UNAUTHORIZED_EVENT));
  return true;
}

/**
 * 供绕过统一 request() 的原生 fetch 分支复用的未授权判定（CSV 导出 / 失败清单下载）。
 * 尽力读取错误信封的业务码；非 JSON 响应时仍按 HTTP 状态码判定。
 */
export async function checkUnauthorizedResponse(response: Response): Promise<boolean> {
  let code: number | undefined;
  try {
    const payload = (await response.clone().json()) as ApiEnvelope<unknown>;
    code = payload.code;
  } catch {
    code = undefined;
  }
  return handleUnauthorized(response.status, code);
}

export class ApiError extends Error {
  public readonly code: number;

  constructor(code: number, message: string) {
    super(message);
    this.name = 'ApiError';
    this.code = code;
  }
}

/** 统一注入 X-Access-Token 与 JSON Content-Type（FormData 由浏览器自动带 boundary）。 */
function authHeaders(init: RequestInit = {}): Headers {
  const headers = new Headers(init.headers);
  const token = getAccessToken();
  if (token) {
    headers.set('X-Access-Token', token);
  }
  if (init.body && !(init.body instanceof FormData) && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }
  return headers;
}

/** 单请求级行为开关：仅 saveAccessConfig 使用，用于抑制该请求的全局 401 广播。 */
export interface RequestOptions {
  suppressUnauthorized?: boolean;
}

async function request<T>(
  path: string,
  init: RequestInit = {},
  options: RequestOptions = {},
): Promise<T> {
  const headers = authHeaders(init);
  const suppressUnauthorized = options.suppressUnauthorized === true;

  let response: Response;
  try {
    response = await fetch(`/api${path}`, { ...init, headers });
  } catch (error) {
    const message = `无法连接本地服务：${String(error)}`;
    emitToast(message, 'error');
    throw new ApiError(-1, message);
  }

  let payload: ApiEnvelope<T>;
  try {
    payload = (await response.json()) as ApiEnvelope<T>;
  } catch {
    const message = `响应解析失败（HTTP ${response.status}）`;
    // suppressUnauthorized 是唯一例外：不改门禁状态，由调用方复核 header。
    if (!suppressUnauthorized && !handleUnauthorized(response.status)) {
      emitToast(message, 'error');
    }
    throw new ApiError(response.status, message);
  }

  if (!response.ok || payload.code !== 0) {
    const message = payload.message || `请求失败（HTTP ${response.status}）`;
    // 401 / 1002 由 AccessGate 内联呈现，不弹误导性的全局 Toast
    if (!suppressUnauthorized && !handleUnauthorized(response.status, payload.code)) {
      emitToast(message, 'error');
    }
    throw new ApiError(payload.code || response.status, message);
  }
  return payload.data as T;
}

// ---------------------------------------------------------------------------
// 数据类型（T02 已落地接口）
// ---------------------------------------------------------------------------
export interface HealthData {
  status: string;
  version: string;
  storage_path: string;
  ocr_available: boolean;
  mail_configured: boolean;
  access_required: boolean;
  schema_version: number;
  frontend_available: boolean;
  timezone: string;
}

export interface MetaEnums {
  sources: string[];
  directions: string[];
  categories: string[];
  group_statuses: string[];
  import_statuses: string[];
  import_channels: string[];
  audit_actions: string[];
  default_category: string;
  error_codes: Record<string, number>;
  error_labels: Record<string, string>;
  stat_caliber_text: string;
}

export interface SettingsData {
  time_window_days: number;
  similarity_threshold: number;
  weights: Record<string, number>;
  same_source_penalty: number;
  timezone: string;
  currency: string;
  stat_caliber_text: string;
  ocr_provider: string;
  ocr_timeout_seconds: number;
  ocr_unload_after_seconds: number;
  mail_pull_interval_minutes: number;
  zip_auto_crack: boolean;
}

export type SettingsPatch = Partial<Omit<SettingsData, 'stat_caliber_text'>> & {
  stat_caliber_text?: string;
};

export interface FailureItem {
  file_name?: string;
  row_no?: number | string;
  code?: string;
  message?: string;
}

export interface ImportOut {
  id: number;
  channel: ImportChannel;
  source_hint: string | null;
  file_name: string;
  file_hash: string;
  file_size: number;
  status: ImportStatus;
  total_rows: number;
  inserted_rows: number;
  skipped_rows: number;
  failed_rows: number;
  error_detail: FailureItem[];
  triggered_by: string;
  started_at: string | null;
  finished_at: string | null;
  created_at: string;
  is_revoked: number;
}

export interface PageData<T> {
  items: T[];
  total: number;
  page: number;
  size: number;
}

export interface ImportFileResult {
  file_name: string;
  status: 'success' | 'skipped' | 'failed';
  code: number;
  message: string;
  import_id: number | null;
  total_rows: number;
  inserted_rows: number;
  skipped_rows: number;
  failed_rows: number;
  failures: FailureItem[];
  duplicate_groups_created: number;
}

export interface ImportBatchResult {
  files: ImportFileResult[];
  total_files: number;
  success_files: number;
  skipped_files: number;
  failed_files: number;
  inserted_rows: number;
  skipped_rows: number;
  failed_rows: number;
  duplicate_groups_created: number;
}

export interface RevokeResult {
  import_id: number;
  affected_rows: number;
  message: string;
}

export interface CategoryRule {
  id: number;
  keyword: string;
  category: Category;
  priority: number;
  enabled: boolean;
  source: string;
  hit_count: number;
  created_at: string;
  updated_at: string;
}

export interface CategoryRuleInput {
  keyword: string;
  category: Category;
  priority: number;
  enabled: boolean;
}

export interface CategoryRulePreview {
  keyword: string;
  category: string;
  matched_count: number;
  samples: Array<{ id: number; merchant: string; title: string; category: string; amount: string }>;
}

export interface UploadOptions {
  sourceHint?: Source | '';
  zipPassword?: string;
  pdfPassword?: string;
}

// ---------------------------------------------------------------------------
// API
// ---------------------------------------------------------------------------
export function getHealth(): Promise<HealthData> {
  return request<HealthData>('/health');
}

export function getEnums(): Promise<MetaEnums> {
  return request<MetaEnums>('/meta/enums');
}

export function getSettings(): Promise<SettingsData> {
  return request<SettingsData>('/settings');
}

export function updateSettings(patch: SettingsPatch): Promise<SettingsData> {
  return request<SettingsData>('/settings', { method: 'PUT', body: JSON.stringify(patch) });
}

export function listImports(page = 1, size = 50): Promise<PageData<ImportOut>> {
  return request<PageData<ImportOut>>(`/imports?page=${page}&size=${size}`);
}

export function getImport(importId: number): Promise<ImportOut> {
  return request<ImportOut>(`/imports/${importId}`);
}

export function revokeImport(importId: number): Promise<RevokeResult> {
  return request<RevokeResult>(`/imports/${importId}/revoke`, { method: 'POST' });
}

export function failuresCsvUrl(importId: number): string {
  return `/api/imports/${importId}/failures.csv`;
}

export function listCategoryRules(): Promise<CategoryRule[]> {
  return request<CategoryRule[]>('/category-rules');
}

export function createCategoryRule(payload: CategoryRuleInput): Promise<CategoryRule> {
  return request<CategoryRule>('/category-rules', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export function updateCategoryRule(id: number, payload: CategoryRuleInput): Promise<CategoryRule> {
  return request<CategoryRule>(`/category-rules/${id}`, {
    method: 'PATCH',
    body: JSON.stringify(payload),
  });
}

export function deleteCategoryRule(id: number): Promise<{ deleted: number }> {
  return request<{ deleted: number }>(`/category-rules/${id}`, { method: 'DELETE' });
}

export function previewCategoryRule(keyword: string, category: Category): Promise<CategoryRulePreview> {
  const query = `keyword=${encodeURIComponent(keyword)}&category=${encodeURIComponent(category)}`;
  return request<CategoryRulePreview>(`/category-rules/preview?${query}`, { method: 'POST' });
}

export function applyCategoryRules(): Promise<{ updated_rows: number }> {
  return request<{ updated_rows: number }>('/category-rules/apply', { method: 'POST' });
}

/** XHR 上传以获得真实进度；返回逐文件结果。 */
export function uploadFiles(
  files: File[],
  options: UploadOptions,
  onProgress?: (percent: number) => void,
): Promise<ImportBatchResult> {
  return new Promise<ImportBatchResult>((resolve, reject) => {
    if (files.length === 0) {
      reject(new ApiError(1001, '请先选择至少一个文件'));
      return;
    }
    const xhr = new XMLHttpRequest();
    xhr.open('POST', '/api/imports/upload');
    const token = getAccessToken();
    if (token) {
      xhr.setRequestHeader('X-Access-Token', token);
    }
    xhr.upload.onprogress = (event: ProgressEvent) => {
      if (event.lengthComputable && onProgress) {
        onProgress(Math.round((event.loaded / event.total) * 100));
      }
    };
    xhr.onload = () => {
      let body: ApiEnvelope<ImportBatchResult>;
      try {
        body = JSON.parse(xhr.responseText) as ApiEnvelope<ImportBatchResult>;
      } catch {
        const message = `上传响应解析失败（HTTP ${xhr.status}）`;
        if (!handleUnauthorized(xhr.status)) {
          emitToast(message, 'error');
        }
        reject(new ApiError(xhr.status, message));
        return;
      }
      if (xhr.status >= 200 && xhr.status < 300 && body.code === 0 && body.data) {
        emitToast(
          `导入完成：成功 ${body.data.success_files} / 跳过 ${body.data.skipped_files} / 失败 ${body.data.failed_files}`,
          'success',
        );
        resolve(body.data);
      } else {
        const message = body.message || `上传失败（HTTP ${xhr.status}）`;
        if (!handleUnauthorized(xhr.status, body.code)) {
          emitToast(message, 'error');
        }
        reject(new ApiError(body.code || xhr.status, message));
      }
    };
    xhr.onerror = () => {
      const message = '网络异常，上传未完成';
      emitToast(message, 'error');
      reject(new ApiError(-1, message));
    };
    const form = new FormData();
    files.forEach((file) => form.append('files', file, file.name));
    form.append('source_hint', options.sourceHint ?? '');
    form.append('channel', 'file');
    form.append('zip_password', options.zipPassword ?? '');
    form.append('pdf_password', options.pdfPassword ?? '');
    xhr.send(form);
  });
}

// ---------------------------------------------------------------------------
// T03 / T04 数据类型（与 backend/app/schemas.py 一一对齐）
// ---------------------------------------------------------------------------
export interface TransactionOut {
  id: number;
  occurred_at: string;
  amount: string;
  direction: Direction;
  merchant: string;
  title: string;
  source: Source;
  /** 界面展示用来源：银行侧带支付宝/财付通前缀的渠道镜像归到支付宝/微信；空则等同 source。 */
  source_display: string;
  payment_method: string;
  raw_serial_no: string | null;
  category: Category;
  note: string;
  raw_ref: number;
  /** 由 duplicate_group_members JOIN duplicate_groups 计算得出，数据库列恒为 NULL。 */
  duplicate_group_id: number | null;
  category_manual: number;
  is_deleted: number;
  is_revoked: number;
}

export interface RawTransactionOut {
  id: number;
  import_id: number;
  source: Source;
  source_row_no: number;
  raw_serial_no: string | null;
  occurred_at_raw: string;
  original_amount_signed: string;
  original_direction: string;
  raw_payload: Record<string, unknown>;
  parse_warning: string;
  is_revoked: number;
}

export interface TransactionFilters {
  start_date?: string;
  end_date?: string;
  sources?: string[];
  categories?: string[];
  directions?: string[];
  min_amount?: string;
  max_amount?: string;
  keyword?: string;
  only_merged?: boolean;
}

export interface DuplicateReason {
  key: string;
  label: string;
  detail: string;
  score: number;
}

export interface DuplicateMemberOut {
  txn_id: number;
  role: string;
  score: number;
  transaction: TransactionOut | null;
  raw: RawTransactionOut | null;
}

export interface DuplicateGroupOut {
  id: number;
  status: GroupStatus;
  score: number;
  reasons: DuplicateReason[];
  representative_txn_id: number | null;
  member_count: number;
  created_at: string;
  updated_at: string;
  decided_at: string | null;
}

export interface DuplicateGroupDetail extends DuplicateGroupOut {
  members: DuplicateMemberOut[];
  audits: AuditOut[];
}

export interface AuditOut {
  id: number;
  group_id: number;
  import_id: number | null;
  action: AuditAction;
  actor: string;
  member_ids: number[];
  score: number;
  before_snapshot: Record<string, unknown>;
  after_snapshot: Record<string, unknown>;
  detail: string;
  created_at: string;
}

export interface ScanResult {
  scanned: number;
  candidates: number;
  new_groups: number;
  skipped: string;
  scanned_pairs: number;
}

export interface GroupDecisionResult extends DuplicateGroupOut {
  audit_id: number;
}

export interface UndoResult {
  group_id: number;
  restored_members: number;
  status: GroupStatus;
  verified: boolean;
  audit_id: number;
}

export interface DuplicateGroupPage extends PageData<DuplicateGroupOut> {
  pending_count: number;
}

export interface StatsOverview {
  total_income: string;
  total_expense: string;
  net_amount: string;
  txn_count: number;
  merged_saved_count: number;
  stat_caliber_text: string;
}

export interface MonthlyPoint {
  month: string;
  income: string;
  expense: string;
  net: string;
}

export interface CategorySlice {
  category: string;
  amount: string;
  count: number;
  ratio: number;
  direction: Direction;
}

export interface SourceSlice {
  source: string;
  amount: string;
  count: number;
  ratio: number;
}

export interface MerchantTop {
  merchant: string;
  amount: string;
  count: number;
}

/** 月历看板：单日聚合与整月汇总（金额均为元字符串，口径同 v_effective_transactions）。 */
export interface CalendarDay {
  date: string;
  expense: string;
  income: string;
  net: string;
  txn_count: number;
  expense_count: number;
  income_count: number;
}

export interface CalendarData {
  month: string;
  start_date: string;
  end_date: string;
  /** 只含有交易的日期，前端按自然日补齐空白格。 */
  days: CalendarDay[];
  total_expense: string;
  total_income: string;
  txn_count: number;
  active_days: number;
  peak_date: string;
  peak_expense: string;
}

/** 把统一筛选对象编译成 REST 查询串（明细 / 看板 / 导出共用）。 */
export function filterQuery(filters: TransactionFilters = {}): string {
  const params = new URLSearchParams();
  if (filters.start_date) params.set('start_date', filters.start_date);
  if (filters.end_date) params.set('end_date', filters.end_date);
  if (filters.sources?.length) params.set('sources', filters.sources.join(','));
  if (filters.categories?.length) params.set('categories', filters.categories.join(','));
  if (filters.directions?.length) params.set('directions', filters.directions.join(','));
  if (filters.min_amount) params.set('min_amount', filters.min_amount);
  if (filters.max_amount) params.set('max_amount', filters.max_amount);
  if (filters.keyword) params.set('keyword', filters.keyword);
  if (filters.only_merged) params.set('only_merged', 'true');
  return params.toString();
}

function withQuery(path: string, filters?: TransactionFilters): string {
  const query = filterQuery(filters);
  return query ? `${path}?${query}` : path;
}

// ---------------------------------------------------------------------------
// T04：明细 / 统计 / 导出
// ---------------------------------------------------------------------------
export function listTransactions(
  filters: TransactionFilters = {},
  page = 1,
  size = 20,
  sort = '',
): Promise<PageData<TransactionOut>> {
  const query = filterQuery(filters);
  const suffix = `page=${page}&size=${size}&sort=${encodeURIComponent(sort)}`;
  return request<PageData<TransactionOut>>(`/transactions?${query ? `${query}&` : ''}${suffix}`);
}

export function patchTransaction(
  id: number,
  patch: { category?: Category; note?: string },
): Promise<TransactionOut> {
  return request<TransactionOut>(`/transactions/${id}`, {
    method: 'PATCH',
    body: JSON.stringify(patch),
  });
}

export function deleteTransaction(id: number): Promise<{ id: number }> {
  return request<{ id: number }>(`/transactions/${id}`, { method: 'DELETE' });
}

export function getTransactionRaw(id: number): Promise<RawTransactionOut> {
  return request<RawTransactionOut>(`/transactions/${id}/raw`);
}

export function getStatsOverview(filters: TransactionFilters = {}): Promise<StatsOverview> {
  return request<StatsOverview>(withQuery('/stats/overview', filters));
}

export function getMonthly(filters: TransactionFilters = {}): Promise<MonthlyPoint[]> {
  return request<MonthlyPoint[]>(withQuery('/stats/monthly', filters));
}

export function getByCategory(filters: TransactionFilters = {}): Promise<CategorySlice[]> {
  return request<CategorySlice[]>(withQuery('/stats/by-category', filters));
}

export function getBySource(filters: TransactionFilters = {}): Promise<SourceSlice[]> {
  return request<SourceSlice[]>(withQuery('/stats/by-source', filters));
}

export function getTopMerchants(filters: TransactionFilters = {}, limit = 8): Promise<MerchantTop[]> {
  const query = filterQuery(filters);
  return request<MerchantTop[]>(`/stats/top-merchants?${query ? `${query}&` : ''}limit=${limit}`);
}

/** 月历看板：某个月的逐日收支聚合；month 格式 YYYY-MM。 */
export function getCalendar(month: string, filters: TransactionFilters = {}): Promise<CalendarData> {
  const query = filterQuery(filters);
  return request<CalendarData>(
    `/stats/calendar?month=${encodeURIComponent(month)}${query ? `&${query}` : ''}`,
  );
}

/** 带 X-Access-Token 下载 CSV（保留当前筛选，UTF-8 BOM 由后端写入）。 */
export async function downloadTransactionsCsv(filters: TransactionFilters = {}): Promise<void> {
  const token = getAccessToken();
  const headers: HeadersInit = token ? { 'X-Access-Token': token } : {};
  const response = await fetch(`/api${withQuery('/exports/transactions.csv', filters)}`, { headers });
  if (!response.ok) {
    const message = `导出失败（HTTP ${response.status}）`;
    if (!(await checkUnauthorizedResponse(response))) {
      emitToast(message, 'error');
    }
    throw new ApiError(response.status, message);
  }
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = `transactions_${new Date().toISOString().slice(0, 10)}.csv`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
  emitToast('已按当前筛选导出 CSV（UTF-8 BOM）', 'success');
}

// ---------------------------------------------------------------------------
// T03：重复审核 / 审计
// ---------------------------------------------------------------------------
export function listDuplicateGroups(
  status: GroupStatus | '' = '',
  page = 1,
  size = 50,
): Promise<DuplicateGroupPage> {
  const query = new URLSearchParams({ page: String(page), size: String(size) });
  if (status) query.set('status', status);
  return request<DuplicateGroupPage>(`/duplicates?${query.toString()}`);
}

export function getDuplicateGroup(id: number): Promise<DuplicateGroupDetail> {
  return request<DuplicateGroupDetail>(`/duplicates/${id}`);
}

export function scanDuplicates(mode: 'incremental' | 'full', txnIds: number[] = []): Promise<ScanResult> {
  return request<ScanResult>('/duplicates/scan', {
    method: 'POST',
    body: JSON.stringify({ mode, scope: mode, txn_ids: txnIds }),
  });
}

export function mergeDuplicateGroup(
  id: number,
  representativeTxnId?: number | null,
  note = '',
): Promise<GroupDecisionResult> {
  return request<GroupDecisionResult>(`/duplicates/${id}/merge`, {
    method: 'POST',
    body: JSON.stringify({ representative_txn_id: representativeTxnId ?? null, confirm: true, note }),
  });
}

export function splitDuplicateGroup(id: number, note = ''): Promise<GroupDecisionResult> {
  return request<GroupDecisionResult>(`/duplicates/${id}/split`, {
    method: 'POST',
    body: JSON.stringify({ action: 'split', permanent: false, note }),
  });
}

export function ignoreDuplicateGroup(id: number, permanent = false, note = ''): Promise<GroupDecisionResult> {
  return request<GroupDecisionResult>(`/duplicates/${id}/ignore`, {
    method: 'POST',
    body: JSON.stringify({ action: 'ignore', permanent, note }),
  });
}

export function unignoreDuplicateGroup(id: number): Promise<GroupDecisionResult> {
  return request<GroupDecisionResult>(`/duplicates/${id}/unignore`, { method: 'POST' });
}

export function listAudits(groupId?: number, page = 1, size = 50): Promise<PageData<AuditOut>> {
  const query = new URLSearchParams({ page: String(page), size: String(size) });
  if (groupId) query.set('group_id', String(groupId));
  return request<PageData<AuditOut>>(`/audits?${query.toString()}`);
}

export function getAudit(id: number): Promise<AuditOut> {
  return request<AuditOut>(`/audits/${id}`);
}

export function undoAudit(id: number): Promise<UndoResult> {
  return request<UndoResult>(`/audits/${id}/undo`, { method: 'POST' });
}

// ---------------------------------------------------------------------------
// 邮箱 / OCR / 密码本 —— 严格对齐 backend/app/api.py 与 schemas.py
// ---------------------------------------------------------------------------

/** §3.8 业务错误码（与 /api/meta/enums 的 error_codes 一致，供 UI 判定降级）。 */
export const ERROR_CODES = {
  OK: 0,
  INVALID_PARAM: 1001,
  UNAUTHORIZED: 1002,
  UNSUPPORTED_FILE_TYPE: 2001,
  PARSE_FAILED: 2002,
  IMPORT_CONFLICT: 2003,
  ENCRYPTED_PASSWORD_REQUIRED: 2004,
  RESOURCE_NOT_FOUND: 3001,
  UNDO_FAILED: 3002,
  MAIL_CONNECTION_FAILED: 4001,
  MAIL_CONFIG_MISSING: 4002,
  MAIL_TIMEOUT: 4003,
  OCR_UNAVAILABLE: 5001,
  OCR_FAILED: 5002,
  INTERNAL_ERROR: 9000,
} as const;

/** OCR 引擎不可用 / 识别失败：HTTP 200 + 非 0 code + 空候选，前端须降级为手工录入。 */
export const OCR_DEGRADED_CODES: readonly number[] = [
  ERROR_CODES.OCR_UNAVAILABLE,
  ERROR_CODES.OCR_FAILED,
];

export function isOcrDegraded(code: number): boolean {
  return OCR_DEGRADED_CODES.includes(code);
}

/**
 * 返回完整 ``{code,data,message}`` 信封，不因业务码非 0 抛异常。
 *
 * ``/api/mail/test``、``/api/mail/pull``、``/api/mail/scheduler/reload``、
 * ``/api/ocr/jobs`` 在降级时以 HTTP 200 + 400x/500x 返回可展示的 data（含 job.id），
 * 若沿用 ``request()`` 会丢弃 data 并中断手工录入路径。
 * 网络失败 / HTTP 非 2xx / 响应解析失败仍沿用统一错误 Toast 并抛 ApiError。
 */
async function requestEnvelope<T>(path: string, init: RequestInit = {}): Promise<ApiEnvelope<T>> {
  const headers = authHeaders(init);
  let response: Response;
  try {
    response = await fetch(`/api${path}`, { ...init, headers });
  } catch (error) {
    const message = `无法连接本地服务：${String(error)}`;
    emitToast(message, 'error');
    throw new ApiError(-1, message);
  }

  let payload: ApiEnvelope<T>;
  try {
    payload = (await response.json()) as ApiEnvelope<T>;
  } catch {
    const message = `响应解析失败（HTTP ${response.status}）`;
    if (!handleUnauthorized(response.status)) {
      emitToast(message, 'error');
    }
    throw new ApiError(response.status, message);
  }
  // 401 / 1002 一律交给门禁内联提示，不保留误导性全局 Toast
  if (handleUnauthorized(response.status, payload.code)) {
    const message = payload.message || `请求失败（HTTP ${response.status}）`;
    throw new ApiError(payload.code || response.status, message);
  }
  if (!response.ok) {
    const message = payload.message || `请求失败（HTTP ${response.status}）`;
    emitToast(message, 'error');
    throw new ApiError(payload.code || response.status, message);
  }
  return payload;
}

// ---- access ---------------------------------------------------------------
/** 访问口令状态（后端 AccessConfigOut）；locked 恒 false，不含任何凭据材料。 */
export interface AccessConfigOut {
  enabled: boolean;
  source: 'none' | 'seed_from_env' | 'ui' | 'maintenance';
  locked: boolean;
  updated_at: string | null;
}

/** 修改口令请求体；enabled=false 首次设置时忽略 current_token。 */
export interface AccessConfigIn {
  current_token: string | null;
  new_token: string;
  confirm_new_token: string;
}

/** 测试连接临时配置；password 留空 = 沿用已保存密文的解密值。 */
export interface MailTestConfigIn {
  host: string;
  port: number;
  username: string;
  password: string;
  folder: string;
  use_ssl: boolean;
}

export function getAccessConfig(): Promise<AccessConfigOut> {
  return request<AccessConfigOut>('/access/config');
}

/**
 * 唯一使用 suppressUnauthorized 的请求：抑制本请求的全局 401 广播，
 * 由调用方用 getEnums() 复核 header 区分「body 当前口令填错」与「会话真失效」。
 */
export function saveAccessConfig(payload: AccessConfigIn): Promise<AccessConfigOut> {
  return request<AccessConfigOut>(
    '/access/config',
    { method: 'PUT', body: JSON.stringify(payload) },
    { suppressUnauthorized: true },
  );
}

/** 换票复核：写入新口令后由 getEnums() 触发一次服务端校验。 */
export async function applyAccessToken(token: string): Promise<boolean> {
  setAccessToken(token);
  try {
    await getEnums();
    return true;
  } catch {
    return false;
  }
}

// ---- mail -----------------------------------------------------------------
/** 邮箱配置输出：只有 secret_configured 标记，绝不含授权码明文。 */
export interface MailConfigOut {
  id: number;
  enabled: boolean;
  host: string;
  port: number;
  username: string;
  secret_configured: boolean;
  folder: string;
  use_ssl: boolean;
  mark_as_read: boolean;
  interval_minutes: number;
  last_pull_at: string | null;
}

/** 邮箱配置写入；password 留空表示沿用已保存的密文。 */
export interface MailConfigInput {
  enabled: boolean;
  host: string;
  port: number;
  username: string;
  password: string;
  folder: string;
  use_ssl: boolean;
  mark_as_read: boolean;
  interval_minutes: number;
}

export interface MailRule {
  id: number;
  name: string;
  sender_pattern: string;
  subject_pattern: string;
  source_hint: string | null;
  enabled: boolean;
  priority: number;
  created_at: string;
}

export interface MailRuleInput {
  name: string;
  sender_pattern: string;
  subject_pattern: string;
  source_hint: string | null;
  enabled: boolean;
  priority: number;
}

export interface MailLog {
  id: number;
  started_at: string;
  finished_at: string | null;
  status: string;
  mails_scanned: number;
  files_found: number;
  files_imported: number;
  message: string;
  detail: Array<Record<string, unknown>>;
}

export interface MailPullResult {
  mail_log_id: number;
  files_found: number;
  files_imported: number;
  message: string;
  import_ids: number[];
}

export interface TestConnectionResult {
  success: boolean;
  message: string;
}

/** /api/mail/scheduler/reload 返回体（未启用时 code=4002）。 */
export interface MailSchedulerState {
  interval_minutes: number;
  enabled: boolean;
  registered: boolean;
  reason: string;
}

/** /api/mail/scheduler 返回体（进程内状态）。 */
export interface MailSchedulerStatus {
  enabled: boolean;
  registered: boolean;
  interval_minutes: number;
  scheduler_allowed: boolean;
  apscheduler_available: boolean;
  /** 下次自动执行时间（ISO），未注册时为空串。 */
  next_run_at?: string;
}

export function getMailConfig(): Promise<MailConfigOut> {
  return request<MailConfigOut>('/mail/config');
}

export function saveMailConfig(payload: MailConfigInput): Promise<MailConfigOut> {
  return request<MailConfigOut>('/mail/config', {
    method: 'PUT',
    body: JSON.stringify(payload),
  });
}

/** 带 payload 时用当前表单值试连（不落库）；不带 body 时保持既有行为。 */
export function testMailConnection(
  payload?: MailTestConfigIn,
): Promise<ApiEnvelope<TestConnectionResult>> {
  return requestEnvelope<TestConnectionResult>('/mail/test', {
    method: 'POST',
    ...(payload ? { body: JSON.stringify(payload) } : {}),
  });
}

/** 清空连接凭据；保留邮件规则 / 拉取日志，绝不动账单数据。 */
export function clearMailConfig(): Promise<MailConfigOut> {
  return request<MailConfigOut>('/mail/config', { method: 'DELETE' });
}

/** 邮箱文件夹（服务端已把修改版 UTF-7 还原成中文，可直接写回配置）。 */
export interface MailFolder {
  name: string;
  selectable: boolean;
  current: boolean;
}

export function listMailFolders(): Promise<ApiEnvelope<MailFolder[]>> {
  return requestEnvelope<MailFolder[]>('/mail/folders');
}

export function pullMail(
  trigger: 'manual' | 'schedule' = 'manual',
): Promise<ApiEnvelope<MailPullResult>> {
  return requestEnvelope<MailPullResult>('/mail/pull', {
    method: 'POST',
    body: JSON.stringify({ trigger }),
  });
}

export function listMailLogs(page = 1, size = 50): Promise<PageData<MailLog>> {
  return request<PageData<MailLog>>(`/mail/logs?page=${page}&size=${size}`);
}

export function listMailRules(): Promise<MailRule[]> {
  return request<MailRule[]>('/mail/rules');
}

export function createMailRule(payload: MailRuleInput): Promise<MailRule> {
  return request<MailRule>('/mail/rules', { method: 'POST', body: JSON.stringify(payload) });
}

export function updateMailRule(ruleId: number, payload: MailRuleInput): Promise<MailRule> {
  return request<MailRule>(`/mail/rules/${ruleId}`, {
    method: 'PATCH',
    body: JSON.stringify(payload),
  });
}

export function deleteMailRule(ruleId: number): Promise<{ id: number }> {
  return request<{ id: number }>(`/mail/rules/${ruleId}`, { method: 'DELETE' });
}

export function reloadMailScheduler(): Promise<ApiEnvelope<MailSchedulerState>> {
  return requestEnvelope<MailSchedulerState>('/mail/scheduler/reload', { method: 'POST' });
}

export function getMailScheduler(): Promise<MailSchedulerStatus> {
  return request<MailSchedulerStatus>('/mail/scheduler');
}

// ---- ocr ------------------------------------------------------------------
export interface OcrProviderInfo {
  available: boolean;
  providers: string[];
  timeout_seconds: number;
  enabled: boolean;
  current_provider: string;
  loaded: boolean;
  unload_after_seconds: number;
  concurrency_limit: number;
}

export interface OcrJob {
  id: number;
  file_name: string;
  provider: string;
  status: string;
  candidate_count: number;
  message: string;
  created_at: string;
  finished_at: string | null;
}

export interface OcrCandidate {
  id: number;
  job_id: number;
  row_no: number;
  occurred_at: string;
  amount: string;
  direction: Direction;
  merchant: string;
  title: string;
  category: Category;
  note: string;
  confidence: number;
  row_status: string;
}

/** 候选行校对字段；后端 OcrCandidatePatch 全部可选，未提交的字段保持原值。 */
export interface OcrCandidatePatch {
  occurred_at?: string;
  amount?: string;
  direction?: Direction;
  merchant?: string;
  title?: string;
  category?: Category;
  note?: string;
  row_status?: 'pending' | 'edited' | 'discarded';
}

/** POST /api/ocr/jobs 与 GET /api/ocr/jobs/{id} 的 data 结构。 */
export interface OcrJobResult {
  job: OcrJob;
  candidates: OcrCandidate[];
}

export interface OcrCommitRequest {
  candidate_ids: number[];
  discard_others: boolean;
}

export interface OcrCommitResult {
  import_id: number;
  inserted_rows: number;
  skipped_rows: number;
  committed_candidates: number;
  message: string;
}

export function getOcrProviders(): Promise<OcrProviderInfo> {
  return request<OcrProviderInfo>('/ocr/providers');
}

/** 上传截图并同步识别；降级时信封 code=5001/5002，data.job.id 仍可用于手工录入。 */
export function createOcrJob(
  image: File,
  sourceHint: Source | '' = '',
): Promise<ApiEnvelope<OcrJobResult>> {
  const form = new FormData();
  form.append('image', image, image.name);
  form.append('source_hint', sourceHint);
  return requestEnvelope<OcrJobResult>('/ocr/jobs', { method: 'POST', body: form });
}

export function getOcrJob(jobId: number): Promise<OcrJobResult> {
  return request<OcrJobResult>(`/ocr/jobs/${jobId}`);
}

export function addOcrCandidate(
  jobId: number,
  patch: OcrCandidatePatch = {},
): Promise<OcrCandidate> {
  return request<OcrCandidate>(`/ocr/jobs/${jobId}/candidates`, {
    method: 'POST',
    body: JSON.stringify(patch),
  });
}

export function patchOcrCandidate(
  candidateId: number,
  patch: OcrCandidatePatch,
): Promise<OcrCandidate> {
  return request<OcrCandidate>(`/ocr/candidates/${candidateId}`, {
    method: 'PATCH',
    body: JSON.stringify(patch),
  });
}

/** 软标记 discarded，不物理删除。 */
export function deleteOcrCandidate(candidateId: number): Promise<{ id: number }> {
  return request<{ id: number }>(`/ocr/candidates/${candidateId}`, { method: 'DELETE' });
}

export function commitOcrJob(
  jobId: number,
  payload: OcrCommitRequest,
): Promise<OcrCommitResult> {
  return request<OcrCommitResult>(`/ocr/jobs/${jobId}/commit`, {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

// ---- secrets ---------------------------------------------------------------
/** 只回 key / configured / has_value / updated_at，绝不含明文。 */
export interface SecretItem {
  key: string;
  configured: boolean;
  has_value: boolean;
  updated_at: string;
}

export interface SecretInput {
  key: string;
  value: string;
}

export function listSecrets(): Promise<SecretItem[]> {
  return request<SecretItem[]>('/secrets');
}

export function putSecret(payload: SecretInput): Promise<SecretItem> {
  return request<SecretItem>('/secrets', { method: 'POST', body: JSON.stringify(payload) });
}

export function deleteSecret(key: string): Promise<{ key: string }> {
  return request<{ key: string }>(`/secrets/${encodeURIComponent(key)}`, { method: 'DELETE' });
}
