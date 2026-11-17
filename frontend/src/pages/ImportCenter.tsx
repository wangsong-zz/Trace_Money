import { useCallback, useEffect, useRef, useState, type ChangeEvent, type DragEvent } from 'react';
import { useNavigate } from 'react-router-dom';
import Alert from '@mui/material/Alert';
import Box from '@mui/material/Box';
import Button from '@mui/material/Button';
import Chip from '@mui/material/Chip';
import Dialog from '@mui/material/Dialog';
import DialogActions from '@mui/material/DialogActions';
import DialogContent from '@mui/material/DialogContent';
import DialogContentText from '@mui/material/DialogContentText';
import DialogTitle from '@mui/material/DialogTitle';
import LinearProgress from '@mui/material/LinearProgress';
import MenuItem from '@mui/material/MenuItem';
import Paper from '@mui/material/Paper';
import Tab from '@mui/material/Tab';
import Table from '@mui/material/Table';
import TableBody from '@mui/material/TableBody';
import TableCell from '@mui/material/TableCell';
import TableContainer from '@mui/material/TableContainer';
import TableHead from '@mui/material/TableHead';
import TableRow from '@mui/material/TableRow';
import Tabs from '@mui/material/Tabs';
import TextField from '@mui/material/TextField';
import Typography from '@mui/material/Typography';
import DownloadIcon from '@mui/icons-material/Download';
import LockOutlinedIcon from '@mui/icons-material/LockOutlined';
import RefreshIcon from '@mui/icons-material/Refresh';
import UploadFileIcon from '@mui/icons-material/UploadFile';
import {
  CATEGORIES,
  DEFAULT_CATEGORY,
  SOURCES,
  addOcrCandidate,
  checkUnauthorizedResponse,
  commitOcrJob,
  createOcrJob,
  deleteOcrCandidate,
  emitDataChanged,
  emitToast,
  failuresCsvUrl,
  getAccessToken,
  getOcrJob,
  getOcrProviders,
  isOcrDegraded,
  listImports,
  patchOcrCandidate,
  revokeImport,
  uploadFiles,
  type Category,
  type Direction,
  type FailureItem,
  type ImportBatchResult,
  type ImportFileResult,
  type ImportOut,
  type OcrCandidate,
  type OcrCandidatePatch,
  type OcrCommitResult,
  type OcrJob,
  type OcrProviderInfo,
  type Source,
} from '../api';
import { ConfirmDialog } from '../components/Common';
import { PageHeader, SectionCard } from '../components/UI';

const ALLOWED_EXTENSIONS = ['.csv', '.txt', '.xlsx', '.xlsm', '.pdf', '.zip'];
const SOURCE_LABELS: Record<string, string> = {
  wechat: '微信支付',
  alipay: '支付宝',
  cmb: '招商银行信用卡',
  boc: '中国银行',
  ocr: '截图 OCR',
  manual: '手工录入',
};
const STATUS_LABELS: Record<string, string> = {
  success: '成功',
  skipped: '跳过',
  failed: '失败',
  partial: '部分成功',
  parsing: '解析中',
  pending: '等待中',
  revoked: '已回滚',
};

function hasAllowedExtension(name: string): boolean {
  const lower = name.toLowerCase();
  return ALLOWED_EXTENSIONS.some((extension) => lower.endsWith(extension));
}

function statusColor(status: string): 'success' | 'warning' | 'error' | 'default' {
  if (status === 'success') return 'success';
  if (status === 'failed') return 'error';
  if (status === 'skipped' || status === 'partial') return 'warning';
  return 'default';
}

function reasonText(failures: FailureItem[]): string {
  if (!failures.length) return '—';
  return failures
    .slice(0, 3)
    .map((item) => `${item.row_no ?? '-'}：${item.message ?? item.code ?? ''}`)
    .join('；');
}

const OCR_EXTENSIONS = ['.png', '.jpg', '.jpeg', '.bmp', '.webp', '.gif'];
const OCR_DIRECTIONS: Array<{ value: Direction; label: string }> = [
  { value: 'expense', label: '支出' },
  { value: 'income', label: '收入' },
  { value: 'neutral', label: '不计入（转账/还款）' },
];

function ocrErrorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function hasOcrExtension(name: string): boolean {
  const lower = name.toLowerCase();
  return OCR_EXTENSIONS.some((extension) => lower.endsWith(extension));
}

/** 无截图时创建一张 1×1 空白 PNG，用于取得 job.id 走纯手工录入（后端 jobs 端点要求 image）。 */
function blankOcrImage(): File {
  const canvas = document.createElement('canvas');
  canvas.width = 1;
  canvas.height = 1;
  const context = canvas.getContext('2d');
  if (context) {
    context.fillStyle = '#ffffff';
    context.fillRect(0, 0, 1, 1);
  }
  const dataUrl = canvas.toDataURL('image/png');
  const base64 = dataUrl.split(',')[1] ?? '';
  const binary = atob(base64);
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) {
    bytes[index] = binary.charCodeAt(index);
  }
  return new File([bytes], 'manual-entry.png', { type: 'image/png' });
}

function defaultOcrDraft(): OcrCandidatePatch {
  const now = new Date();
  const pad = (value: number): string => String(value).padStart(2, '0');
  const stamp = `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())} `
    + `${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}`;
  return {
    occurred_at: stamp,
    amount: '0.00',
    direction: 'expense',
    merchant: '',
    title: '',
    category: DEFAULT_CATEGORY,
    note: '',
  };
}

function candidatePatch(row: OcrCandidate): OcrCandidatePatch {
  return {
    occurred_at: row.occurred_at,
    amount: row.amount,
    direction: row.direction,
    merchant: row.merchant,
    title: row.title,
    category: row.category,
    note: row.note,
  };
}

function activeCandidates(rows: OcrCandidate[]): OcrCandidate[] {
  return rows.filter((row) => row.row_status === 'pending' || row.row_status === 'edited');
}

interface OcrNotice {
  severity: 'success' | 'info' | 'warning' | 'error';
  text: string;
}

/** 截图 OCR 子页：上传 → 识别/降级 → 候选校对（增删改）→ 人工确认入账。 */
function OcrPanel() {
  const [providers, setProviders] = useState<OcrProviderInfo | null>(null);
  const [engineLoading, setEngineLoading] = useState(true);
  const [engineError, setEngineError] = useState('');
  const [image, setImage] = useState<File | null>(null);
  const [sourceHint, setSourceHint] = useState<Source | ''>('');
  const [uploading, setUploading] = useState(false);
  const [job, setJob] = useState<OcrJob | null>(null);
  const [rows, setRows] = useState<OcrCandidate[]>([]);
  const [dirtyIds, setDirtyIds] = useState<number[]>([]);
  const [notice, setNotice] = useState<OcrNotice | null>(null);
  const [manualMode, setManualMode] = useState(false);
  const [draft, setDraft] = useState<OcrCandidatePatch>(defaultOcrDraft());
  const [adding, setAdding] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<OcrCandidate | null>(null);
  const [commitOpen, setCommitOpen] = useState(false);
  const [committing, setCommitting] = useState(false);
  const [commitResult, setCommitResult] = useState<OcrCommitResult | null>(null);
  const [tableError, setTableError] = useState('');
  const fileRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    let active = true;
    getOcrProviders()
      .then((info) => {
        if (active) {
          setProviders(info);
          setEngineLoading(false);
        }
      })
      .catch((error: unknown) => {
        if (active) {
          setEngineError(`OCR 引擎状态读取失败：${ocrErrorText(error)}`);
          setEngineLoading(false);
        }
      });
    return () => { active = false; };
  }, []);

  const startJob = async (file: File, hint: Source | '') => {
    setUploading(true);
    setNotice(null);
    setCommitResult(null);
    setTableError('');
    try {
      const envelope = await createOcrJob(file, hint);
      const data = envelope.data;
      if (!data || !data.job) {
        const text = `OCR 任务创建失败（错误码 ${envelope.code}）：${envelope.message}`;
        setNotice({ severity: 'error', text });
        emitToast(text, 'error');
        return;
      }
      setJob(data.job);
      setRows(activeCandidates(data.candidates));
      setDirtyIds([]);
      if (envelope.code === 0) {
        setManualMode(false);
        setNotice({
          severity: 'success',
          text: `识别完成（引擎 ${data.job.provider}）：${data.job.message || `候选 ${data.candidates.length} 条`}。请逐条校对后再确认入账。`,
        });
      } else if (isOcrDegraded(envelope.code)) {
        setManualMode(true);
        setNotice({
          severity: 'warning',
          text: `OCR 不可用（错误码 ${envelope.code}）：${envelope.message}。已自动切换为手工录入，逐条录入后同样可以确认入账。`,
        });
      } else {
        setManualMode(true);
        setNotice({
          severity: 'warning',
          text: `OCR 返回业务码 ${envelope.code}：${envelope.message}。可继续用下方表格手工录入。`,
        });
      }
    } catch (error) {
      const text = `截图上传失败：${ocrErrorText(error)}；仍可点击「仅手工录入」创建任务。`;
      setNotice({ severity: 'error', text });
      setTableError(text);
    } finally {
      setUploading(false);
    }
  };

  const doAddRow = async () => {
    if (!job) return;
    setAdding(true);
    try {
      const created = await addOcrCandidate(job.id, draft);
      setRows((previous) => [...previous, created]);
      setDraft(defaultOcrDraft());
      emitToast(`已加入候选行 ${created.id}，请核对后确认入账`, 'success');
    } catch (error) {
      emitToast(`新增候选失败：${ocrErrorText(error)}`, 'error');
    } finally {
      setAdding(false);
    }
  };

  const updateRow = (id: number, patch: Partial<OcrCandidate>) => {
    setRows((previous) => previous.map((row) => (row.id === id ? { ...row, ...patch } : row)));
    setDirtyIds((previous) => (previous.includes(id) ? previous : [...previous, id]));
  };

  const saveRow = async (row: OcrCandidate) => {
    try {
      const updated = await patchOcrCandidate(row.id, candidatePatch(row));
      setRows((previous) => previous.map((item) => (item.id === updated.id ? updated : item)));
      setDirtyIds((previous) => previous.filter((id) => id !== updated.id));
      emitToast(`候选行 ${row.id} 已保存`, 'success');
    } catch (error) {
      emitToast(`保存失败：${ocrErrorText(error)}`, 'error');
    }
  };

  const doDeleteRow = async () => {
    const target = deleteTarget;
    setDeleteTarget(null);
    if (!target) return;
    try {
      await deleteOcrCandidate(target.id);
      setRows((previous) => previous.filter((row) => row.id !== target.id));
      setDirtyIds((previous) => previous.filter((id) => id !== target.id));
      emitToast(`候选行 ${target.id} 已丢弃（软标记，不物理删除）`, 'success');
    } catch (error) {
      emitToast(`丢弃失败：${ocrErrorText(error)}`, 'error');
    }
  };

  const refreshJob = async () => {
    if (!job) return;
    try {
      const data = await getOcrJob(job.id);
      setJob(data.job);
      setRows(activeCandidates(data.candidates));
      setDirtyIds([]);
      setTableError('');
    } catch (error) {
      setTableError(`任务刷新失败：${ocrErrorText(error)}`);
    }
  };

  const doCommit = async () => {
    setCommitOpen(false);
    if (!job) return;
    setCommitting(true);
    setTableError('');
    try {
      // 先落盘所有未保存的行内编辑，避免校对结果在入账时丢失。
      for (const row of rows.filter((item) => dirtyIds.includes(item.id))) {
        await patchOcrCandidate(row.id, candidatePatch(row));
      }
      setDirtyIds([]);
      const selected = rows.filter((row) => row.row_status !== 'discarded');
      if (selected.length === 0) {
        emitToast('没有可入账的候选行，请先新增或校对候选', 'warning');
        return;
      }
      const result = await commitOcrJob(job.id, {
        candidate_ids: selected.map((row) => row.id),
        discard_others: false,
      });
      setCommitResult(result);
      emitToast(
        `确认入账成功：${result.committed_candidates} 条候选，新增 ${result.inserted_rows} 条交易`,
        'success',
      );
      emitDataChanged();
      const refreshed = await getOcrJob(job.id);
      setJob(refreshed.job);
      setRows(activeCandidates(refreshed.candidates));
    } catch (error) {
      const text = `入账失败：${ocrErrorText(error)}`;
      setTableError(text);
      emitToast(text, 'error');
    } finally {
      setCommitting(false);
    }
  };

  const sourceCaption = sourceHint ? `提示：${SOURCE_LABELS[sourceHint] ?? sourceHint}` : '来源提示：自动识别';

  return (
    <Box>
      <Alert severity="info" className="mb-3">
        上传 PNG/JPG 截图 → 本地 OCR 识别为候选 → <strong>必须人工逐条校对</strong> → 确认入账（source=ocr，复用统一导入管线与幂等）。
        OCR 只产候选，绝不自动入账；本机未安装可选引擎时返回 5001/5002 并<strong>自动降级为手工录入</strong>，不阻塞导入。
      </Alert>

      <Box className="mb-3 flex flex-wrap items-center gap-2">
        <input
          ref={fileRef}
          type="file"
          hidden
          accept={OCR_EXTENSIONS.join(',')}
          onChange={(event) => {
            const picked = event.target.files?.[0] ?? null;
            if (picked && !hasOcrExtension(picked.name)) {
              emitToast(`已忽略不支持的图片：${picked.name}`, 'warning');
            } else {
              setImage(picked);
            }
            event.target.value = '';
          }}
        />
        <Button variant="outlined" size="small" startIcon={<UploadFileIcon />} onClick={() => fileRef.current?.click()}>
          选择截图
        </Button>
        <Typography variant="body2" color="text.secondary" className="min-w-[160px]">
          {image ? `${image.name}（${(image.size / 1024).toFixed(1)} KB）` : '尚未选择 PNG/JPG 截图'}
        </Typography>
        <TextField
          select size="small" label="来源提示（可选）" value={sourceHint}
          onChange={(event) => setSourceHint(event.target.value as Source | '')}
          sx={{ minWidth: 190 }}
        >
          <MenuItem value="">自动识别</MenuItem>
          {SOURCES.map((source) => (
            <MenuItem key={source} value={source}>{SOURCE_LABELS[source] ?? source}</MenuItem>
          ))}
        </TextField>
        <Button
          variant="contained" size="small" disabled={uploading || !image}
          onClick={() => { if (image) void startJob(image, sourceHint); }}
        >
          {uploading ? '识别中…' : '上传并识别'}
        </Button>
        <Button
          variant="outlined" size="small" disabled={uploading}
          onClick={() => void startJob(blankOcrImage(), sourceHint)}
        >
          {uploading ? '处理中…' : '仅手工录入（无需截图）'}
        </Button>
      </Box>

      {engineLoading && <LinearProgress sx={{ mb: 2 }} />}
      {engineError && <Alert severity="warning" className="mb-2">{engineError}</Alert>}
      {providers && (
        <Box className="mb-2 flex flex-wrap items-center gap-1">
          <Chip size="small" variant="outlined" color={providers.available ? 'success' : 'warning'} label={providers.available ? 'OCR 引擎可用' : 'OCR 引擎不可用（将降级手工录入）'} />
          <Chip size="small" variant="outlined" label={`当前引擎：${providers.current_provider}`} />
          <Chip size="small" variant="outlined" label={`可用 Provider：${providers.providers.length ? providers.providers.join(' / ') : '无'}`} />
          <Chip size="small" variant="outlined" label={`单张超时：${providers.timeout_seconds}s`} />
          <Chip size="small" variant="outlined" label={`并发：${providers.concurrency_limit}`} />
          <Chip size="small" variant="outlined" label={`空闲卸载：${providers.unload_after_seconds}s`} />
          <Chip size="small" variant="outlined" label={providers.enabled ? '后台能力：开启' : '后台能力：关闭（DISABLE_OCR）'} />
        </Box>
      )}
      {providers && !providers.available && (
        <Alert severity="warning" className="mb-2">
          本机未安装可选 OCR 依赖（rapidocr-onnxruntime / pytesseract）或后台能力被禁用。
          可直接点击「仅手工录入（无需截图）」或上传截图后由系统自动降级，逐条录入并确认入账。
        </Alert>
      )}
      {notice && <Alert severity={notice.severity} className="mb-2">{notice.text}</Alert>}
      {commitResult && (
        <Alert severity="success" className="mb-2">
          入账完成：候选 {commitResult.committed_candidates} 条，新增 {commitResult.inserted_rows} 条，
          幂等跳过 {commitResult.skipped_rows} 条，导入批次 {commitResult.import_id}。{commitResult.message}
        </Alert>
      )}

      {job && (
        <Paper className="p-3" variant="outlined">
          <Box className="mb-2 flex flex-wrap items-center gap-1">
            <Typography variant="subtitle2" className="mr-2">OCR 任务 #{job.id}</Typography>
            <Chip size="small" variant="outlined" label={`状态：${job.status}`} color={job.status === 'success' ? 'success' : job.status === 'failed' ? 'warning' : 'default'} />
            <Chip size="small" variant="outlined" label={`引擎：${job.provider}`} />
            <Chip size="small" variant="outlined" label={`有效候选：${job.candidate_count}`} />
            <Typography variant="caption" color="text.secondary">{job.message || '—'}</Typography>
          </Box>

          <Alert severity={manualMode ? 'warning' : 'info'} className="mb-3" sx={{ fontSize: 12 }}>
            {manualMode
              ? '当前为手工录入模式：逐条填写下方「手工新增候选行」并确认入账，OCR 不可用不会阻塞导入。'
              : '候选行可逐字段编辑，点击「保存」落盘；「确认入账」前会自动保存所有未落盘的编辑。'}
            {' '}来源列按后端契约固定为 ocr（截图导入通道），上方「来源提示」仅标注截图所属账单渠道（{sourceCaption}），不改写逐行来源枚举。
          </Alert>

          <Box className="mb-3 grid grid-cols-1 gap-2 md:grid-cols-4">
            <TextField
              size="small" label="时间" value={draft.occurred_at ?? ''}
              onChange={(event) => setDraft({ ...draft, occurred_at: event.target.value })}
              placeholder="YYYY-MM-DD HH:MM:SS"
            />
            <TextField
              size="small" label="金额（元）" value={draft.amount ?? ''}
              onChange={(event) => setDraft({ ...draft, amount: event.target.value })}
            />
            <TextField
              select size="small" label="方向" value={draft.direction ?? 'expense'}
              onChange={(event) => setDraft({ ...draft, direction: event.target.value as Direction })}
            >
              {OCR_DIRECTIONS.map((option) => <MenuItem key={option.value} value={option.value}>{option.label}</MenuItem>)}
            </TextField>
            <TextField
              select size="small" label="分类" value={draft.category ?? DEFAULT_CATEGORY}
              onChange={(event) => setDraft({ ...draft, category: event.target.value as Category })}
            >
              {CATEGORIES.map((category) => <MenuItem key={category} value={category}>{category}</MenuItem>)}
            </TextField>
            <TextField
              size="small" label="商户" value={draft.merchant ?? ''}
              onChange={(event) => setDraft({ ...draft, merchant: event.target.value })}
            />
            <TextField
              size="small" label="标题" value={draft.title ?? ''}
              onChange={(event) => setDraft({ ...draft, title: event.target.value })}
            />
            <TextField
              size="small" label="备注" value={draft.note ?? ''}
              onChange={(event) => setDraft({ ...draft, note: event.target.value })}
            />
            <Box className="flex items-center gap-1">
              <Button variant="outlined" size="small" disabled={adding} onClick={() => void doAddRow()}>
                {adding ? '加入中…' : '加入候选'}
              </Button>
              <Button size="small" startIcon={<RefreshIcon />} onClick={() => void refreshJob()}>刷新</Button>
            </Box>
          </Box>

          <Box className="mb-2 flex flex-wrap items-center gap-2">
            <Button
              variant="contained" size="small" color="primary" disabled={committing || rows.length === 0}
              onClick={() => setCommitOpen(true)}
            >
              {committing ? '入账中…' : `确认入账（${rows.length} 条候选）`}
            </Button>
            {dirtyIds.length > 0 && (
              <Typography variant="caption" color="warning.main">有 {dirtyIds.length} 行编辑尚未保存，入账时将自动落盘</Typography>
            )}
          </Box>

          {tableError && (
            <Alert severity="error" className="mb-2" action={<Button color="inherit" size="small" onClick={() => void refreshJob()}>重试</Button>}>
              {tableError}
            </Alert>
          )}
          {uploading && <LinearProgress className="mb-2" />}
          {!tableError && rows.length === 0 && !uploading ? (
            <Alert severity="info">
              暂无候选行。{manualMode ? '请在上方「手工新增候选行」逐条录入。' : '可点击「加入候选」补充，或重新上传截图。'}
            </Alert>
          ) : !tableError ? (
            <TableContainer component={Paper} variant="outlined">
              <Table size="small">
                <TableHead>
                  <TableRow>
                    <TableCell>时间</TableCell>
                    <TableCell>金额</TableCell>
                    <TableCell>方向</TableCell>
                    <TableCell>商户</TableCell>
                    <TableCell>标题</TableCell>
                    <TableCell>来源</TableCell>
                    <TableCell>分类</TableCell>
                    <TableCell>备注</TableCell>
                    <TableCell>状态</TableCell>
                    <TableCell>操作</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {rows.map((row) => (
                    <TableRow key={row.id}>
                      <TableCell>
                        <TextField size="small" variant="standard" value={row.occurred_at} sx={{ minWidth: 160 }}
                          onChange={(event) => updateRow(row.id, { occurred_at: event.target.value })} />
                      </TableCell>
                      <TableCell>
                        <TextField size="small" variant="standard" value={row.amount} sx={{ width: 92 }}
                          onChange={(event) => updateRow(row.id, { amount: event.target.value })} />
                      </TableCell>
                      <TableCell>
                        <TextField select size="small" variant="standard" value={row.direction} sx={{ minWidth: 130 }}
                          onChange={(event) => updateRow(row.id, { direction: event.target.value as Direction })}>
                          {OCR_DIRECTIONS.map((option) => <MenuItem key={option.value} value={option.value}>{option.label}</MenuItem>)}
                        </TextField>
                      </TableCell>
                      <TableCell>
                        <TextField size="small" variant="standard" value={row.merchant} sx={{ minWidth: 110 }}
                          onChange={(event) => updateRow(row.id, { merchant: event.target.value })} />
                      </TableCell>
                      <TableCell>
                        <TextField size="small" variant="standard" value={row.title} sx={{ minWidth: 110 }}
                          onChange={(event) => updateRow(row.id, { title: event.target.value })} />
                      </TableCell>
                      <TableCell>
                        <Chip size="small" variant="outlined" label="ocr" />
                        <Typography variant="caption" color="text.secondary" display="block">{sourceCaption}</Typography>
                      </TableCell>
                      <TableCell>
                        <TextField select size="small" variant="standard" value={row.category} sx={{ minWidth: 92 }}
                          onChange={(event) => updateRow(row.id, { category: event.target.value as Category })}>
                          {CATEGORIES.map((category) => <MenuItem key={category} value={category}>{category}</MenuItem>)}
                        </TextField>
                      </TableCell>
                      <TableCell>
                        <TextField size="small" variant="standard" value={row.note} sx={{ minWidth: 90 }}
                          onChange={(event) => updateRow(row.id, { note: event.target.value })} />
                      </TableCell>
                      <TableCell>
                        <Chip size="small" variant="outlined"
                          label={dirtyIds.includes(row.id) ? '未保存' : row.row_status}
                          color={dirtyIds.includes(row.id) ? 'warning' : 'default'} />
                      </TableCell>
                      <TableCell>
                        <Box className="flex gap-1">
                          <Button size="small" onClick={() => void saveRow(row)}>保存</Button>
                          <Button size="small" color="error" onClick={() => setDeleteTarget(row)}>丢弃</Button>
                        </Box>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </TableContainer>
          ) : null}
        </Paper>
      )}

      <ConfirmDialog
        open={deleteTarget !== null}
        title="确认丢弃该候选行？"
        description={`候选行 ${deleteTarget?.id ?? ''} 将被标记为 discarded（软标记、不物理删除），不会进入本次入账。`}
        danger confirmLabel="丢弃"
        onConfirm={() => void doDeleteRow()}
        onCancel={() => setDeleteTarget(null)}
      />
      <ConfirmDialog
        open={commitOpen}
        title="确认将候选交易入账？"
        description="将按当前候选行生成 CSV 并复用统一导入管线（source=ocr，幂等跳过重复流水号）。入账只新增交易、不删除任何原始行；重复判定在检测环节统一处理，入账后可在「导入历史」回滚。"
        confirmLabel="确认入账"
        onConfirm={() => void doCommit()}
        onCancel={() => setCommitOpen(false)}
      />
    </Box>
  );
}

export default function ImportCenter() {
  const navigate = useNavigate();
  const [tab, setTab] = useState(0);
  const [files, setFiles] = useState<File[]>([]);
  const [sourceHint, setSourceHint] = useState<Source | ''>('');
  const [zipPassword, setZipPassword] = useState('');
  const [pdfPassword, setPdfPassword] = useState('');
  const [uploading, setUploading] = useState(false);
  const [progress, setProgress] = useState(0);
  const [result, setResult] = useState<ImportBatchResult | null>(null);
  const [history, setHistory] = useState<ImportOut[]>([]);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyError, setHistoryError] = useState('');
  const [confirmId, setConfirmId] = useState<number | null>(null);
  const [dragActive, setDragActive] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  const loadHistory = useCallback(async () => {
    setHistoryLoading(true);
    setHistoryError('');
    try {
      const page = await listImports(1, 50);
      setHistory(page.items);
    } catch (error) {
      setHistoryError(`导入历史加载失败：${error instanceof Error ? error.message : String(error)}`);
    } finally {
      setHistoryLoading(false);
    }
  }, []);

  useEffect(() => {
    if (tab === 2) {
      void loadHistory();
    }
  }, [tab, loadHistory]);

  const appendFiles = (incoming: File[]) => {
    const accepted: File[] = [];
    incoming.forEach((file) => {
      if (hasAllowedExtension(file.name)) {
        accepted.push(file);
      } else {
        emitToast(`已忽略不支持的文件：${file.name}`, 'warning');
      }
    });
    if (!accepted.length) return;
    setFiles((previous) => {
      const known = new Set(previous.map((item) => `${item.name}:${item.size}`));
      const merged = [...previous];
      accepted.forEach((file) => {
        if (!known.has(`${file.name}:${file.size}`)) {
          merged.push(file);
        }
      });
      return merged;
    });
  };

  const handleDrop = (event: DragEvent<HTMLDivElement>) => {
    event.preventDefault();
    setDragActive(false);
    appendFiles(Array.from(event.dataTransfer.files));
  };

  const handleDragOver = (event: DragEvent<HTMLDivElement>) => {
    event.preventDefault();
    setDragActive(true);
  };

  const handleInputChange = (event: ChangeEvent<HTMLInputElement>) => {
    appendFiles(Array.from(event.target.files ?? []));
    event.target.value = '';
  };

  const doUpload = async () => {
    if (!files.length) {
      emitToast('请先选择或拖入账单文件', 'warning');
      return;
    }
    setUploading(true);
    setProgress(0);
    setResult(null);
    try {
      const batch = await uploadFiles(
        files,
        { sourceHint, zipPassword, pdfPassword },
        setProgress,
      );
      setResult(batch);
      setProgress(100);
      if (tab === 2) {
        void loadHistory();
      }
    } catch {
      // uploadFiles 内部已通过 Toast 反馈
      setProgress(0);
    } finally {
      setUploading(false);
    }
  };

  const doRevoke = async () => {
    if (confirmId === null) return;
    const target = confirmId;
    setConfirmId(null);
    try {
      const outcome = await revokeImport(target);
      emitToast(outcome.message || `已回滚导入 ${target}`, 'success');
      await loadHistory();
    } catch {
      // 已由 request() 统一 Toast
    }
  };

  const downloadFailures = async (importId: number) => {
    try {
      const token = getAccessToken();
      const response = await fetch(failuresCsvUrl(importId), {
        headers: token ? { 'X-Access-Token': token } : undefined,
      });
      if (!response.ok) {
        // 原生 fetch 分支同样走统一未授权兜底，避免导出时 401 仍停在主界面
        if (!(await checkUnauthorizedResponse(response))) {
          emitToast(`下载失败原因清单失败（HTTP ${response.status}）`, 'error');
        }
        return;
      }
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = `import_${importId}_failures.csv`;
      link.click();
      URL.revokeObjectURL(url);
    } catch {
      emitToast('下载失败原因清单时发生网络异常', 'error');
    }
  };

  const renderFileResult = (item: ImportFileResult, index: number) => (
    <TableRow key={`${item.file_name}-${index}`}>
      <TableCell>{item.file_name}</TableCell>
      <TableCell>
        <Chip size="small" label={STATUS_LABELS[item.status] ?? item.status} color={statusColor(item.status)} />
      </TableCell>
      <TableCell align="right">{item.total_rows}</TableCell>
      <TableCell align="right">{item.inserted_rows}</TableCell>
      <TableCell align="right">{item.skipped_rows}</TableCell>
      <TableCell align="right">{item.failed_rows}</TableCell>
      <TableCell>
        <Typography variant="body2" color={item.status === 'failed' ? 'error' : 'text.secondary'}>
          {item.message || reasonText(item.failures)}
        </Typography>
      </TableCell>
      <TableCell>
        {item.import_id && (item.failures.length > 0 || item.status === 'failed') ? (
          <Button size="small" startIcon={<DownloadIcon />} onClick={() => void downloadFailures(item.import_id as number)}>
            原因
          </Button>
        ) : (
          '—'
        )}
      </TableCell>
    </TableRow>
  );

  return (
    <Box className="flex flex-col gap-4">
      <PageHeader
        title="导入中心"
        description="三条通道共用同一套解析与幂等管线：文件上传、截图 OCR、邮箱自动拉取，最终都写入同一张交易表。"
        badge={
          <Chip
            size="small"
            label={history.length > 0 ? `最近批次 #${history[0].id}` : '尚未导入'}
            sx={{ background: '#e9eef6', color: '#1B3A6B', border: '1px solid #cfd9e8', fontWeight: 600 }}
          />
        }
        actions={
          <Box className="flex items-center gap-1.5">
            <Button
              size="small"
              variant="text"
              onClick={() => navigate('/settings?tab=account#mail')}
            >
              邮箱设置
            </Button>
            <Button
              size="small"
              variant="outlined"
              startIcon={<RefreshIcon fontSize="small" />}
              onClick={() => {
                if (tab !== 2) setTab(2);
                void loadHistory();
              }}
            >
              查看导入历史
            </Button>
          </Box>
        }
      />

      <Box className="surface px-2 pt-1">
        <Tabs
          value={tab}
          onChange={(_, value: number) => setTab(value)}
        >
          <Tab label="手动上传" />
          <Tab label="截图 OCR" />
          <Tab label="导入历史" />
        </Tabs>
      </Box>

      {tab === 0 && (
        <Box className="grid grid-cols-1 items-start gap-4 xl:grid-cols-[minmax(0,1.65fr)_minmax(290px,0.8fr)]">
          <SectionCard
            title="上传账单文件"
            description="拖拽或点选，支持多选；解析在服务端完成，原始载荷按行保真落库。"
            action={<Chip size="small" variant="outlined" label={`已选 ${files.length} 个文件`} />}
          >
            <Box
              onDrop={handleDrop}
              onDragOver={handleDragOver}
              onDragEnter={() => setDragActive(true)}
              onDragLeave={() => setDragActive(false)}
              onClick={() => inputRef.current?.click()}
              className={`dropzone flex flex-col items-center justify-center px-6 py-9 text-center ${dragActive ? 'dropzone--active' : ''}`}
            >
              <Box
                className="tint-indigo mb-3 flex h-12 w-12 items-center justify-center rounded-2xl"
                sx={{ color: '#1B3A6B' }}
              >
                <UploadFileIcon />
              </Box>
              <Typography sx={{ fontSize: 14, fontWeight: 650 }}>
                拖拽账单文件到此处，或点击选择
              </Typography>
              <Typography variant="caption" color="text.secondary" className="mt-1">
                {ALLOWED_EXTENSIONS.join('  ·  ')}
              </Typography>
              <input
                ref={inputRef}
                type="file"
                multiple
                hidden
                accept={ALLOWED_EXTENSIONS.join(',')}
                onChange={handleInputChange}
              />
            </Box>

            {files.length > 0 && (
              <Box className="mt-3 flex flex-wrap gap-1.5">
                {files.map((file, index) => (
                  <Chip
                    key={`${file.name}-${index}`}
                    size="small"
                    label={`${file.name} · ${(file.size / 1024).toFixed(1)} KB`}
                    onDelete={() => setFiles((previous) => previous.filter((_, i) => i !== index))}
                    sx={{ background: '#f8fafc', border: '1px solid #e7ebf1', color: '#334155' }}
                  />
                ))}
              </Box>
            )}

            <Box className="mt-4 grid grid-cols-1 gap-2 sm:grid-cols-3">
              <TextField
                select size="small" label="来源提示（可选）" value={sourceHint}
                onChange={(event) => setSourceHint(event.target.value as Source | '')}
              >
                <MenuItem value="">自动识别</MenuItem>
                {SOURCES.map((source) => (
                  <MenuItem key={source} value={source}>{SOURCE_LABELS[source] ?? source}</MenuItem>
                ))}
              </TextField>
              <TextField
                size="small" label="加密 ZIP 密码" type="password" value={zipPassword}
                onChange={(event) => setZipPassword(event.target.value)}
                placeholder="无密码可留空"
              />
              <TextField
                size="small" label="PDF 密码（可选）" type="password" value={pdfPassword}
                onChange={(event) => setPdfPassword(event.target.value)}
                placeholder="银行加密 PDF 才需要"
              />
            </Box>

            <Box className="mt-3 flex flex-wrap items-center gap-2">
              <Button
                variant="contained"
                startIcon={<UploadFileIcon fontSize="small" />}
                disabled={uploading || files.length === 0}
                onClick={() => void doUpload()}
              >
                {uploading ? `导入中 ${progress}%` : `导入 ${files.length} 个文件`}
              </Button>
              <Button
                variant="text"
                disabled={uploading}
                onClick={() => {
                  setFiles([]);
                  setResult(null);
                  setProgress(0);
                }}
              >
                清空
              </Button>
              <Box className="flex items-center gap-1" sx={{ color: '#94a3b8' }}>
                <LockOutlinedIcon sx={{ fontSize: 13 }} />
                <Typography variant="caption">文件仅在本机解析，不上传任何第三方</Typography>
              </Box>
            </Box>

            {uploading && (
              <Box className="mt-3">
                <LinearProgress variant="determinate" value={progress} />
                <Typography variant="caption" color="text.secondary" className="num">
                  上传进度 {progress}%
                </Typography>
              </Box>
            )}
          </SectionCard>

          <Box className="flex flex-col gap-4">
            <SectionCard title="导入规则" description="导入即幂等，重复文件不会造成重复记账。">
              <Box className="flex flex-col gap-2.5">
                {[
                  ['同一文件重复上传', '按文件哈希识别并跳过（错误码 2003）'],
                  ['相同原始流水号', '只入库一条，后续视为跳过'],
                  ['中性流水（还款/转账）', '入库但不计入收支与占比，也不参与重复检测'],
                  ['退款', '归入 income / 退款，不冲抵支出统计'],
                  ['解析失败的行', '保留原因清单，可随时下载 CSV 排查'],
                ].map(([title, desc]) => (
                  <Box key={title} className="flex gap-2">
                    <span className="mt-[7px] h-1.5 w-1.5 shrink-0 rounded-full bg-sky-300" />
                    <Box>
                      <Typography sx={{ fontSize: 12.5, fontWeight: 650, color: '#334155' }}>{title}</Typography>
                      <Typography variant="caption" color="text.secondary">{desc}</Typography>
                    </Box>
                  </Box>
                ))}
              </Box>
            </SectionCard>

            <SectionCard title="邮箱自动导入" description="配置一次后按周期自动抓取账单附件。">
              <Typography variant="body2" color="text.secondary">
                在「配置中心 → 账户与安全」填写 IMAP 服务器与授权码并启用，系统即按周期只读拉取附件；
                同一封邮件按 UID 幂等跳过，不会重复入账。
              </Typography>
              <Button
                size="small"
                variant="outlined"
                className="mt-3"
                onClick={() => navigate('/settings?tab=account#mail')}
              >
                去配置邮箱
              </Button>
            </SectionCard>
          </Box>
        </Box>
      )}

      {tab === 0 && result && (
        <SectionCard
          title="本次导入结果"
          description={`共 ${result.total_files} 个文件：成功 ${result.success_files} / 跳过 ${result.skipped_files} / 失败 ${result.failed_files}`}
          action={
            <Chip
              size="small"
              variant="outlined"
              label={`新增 ${result.inserted_rows} 条 · 行级失败 ${result.failed_rows}`}
              sx={{
                borderColor: result.failed_files > 0 ? '#fde68a' : '#bbf7d0',
                background: result.failed_files > 0 ? '#fffbeb' : '#f0fdf4',
                color: result.failed_files > 0 ? '#b45309' : '#047857',
                fontWeight: 600,
              }}
            />
          }
        >
          <TableContainer sx={{ border: '1px solid #eef2f7', borderRadius: 3 }}>
            <Table size="small">
              <TableHead>
                <TableRow>
                  <TableCell>文件名</TableCell>
                  <TableCell>结果</TableCell>
                  <TableCell align="right">总行数</TableCell>
                  <TableCell align="right">入库</TableCell>
                  <TableCell align="right">跳过</TableCell>
                  <TableCell align="right">失败</TableCell>
                  <TableCell>原因</TableCell>
                  <TableCell>明细</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>{result.files.map(renderFileResult)}</TableBody>
            </Table>
          </TableContainer>
        </SectionCard>
      )}

      {tab === 1 && (
        <SectionCard title="截图 OCR" description="识别只产出候选行，人工校对确认后才入账。">
          <OcrPanel />
        </SectionCard>
      )}

      {tab === 2 && (
        <SectionCard
          title="导入历史"
          description="回滚为软标记，原始行全部保留；含已合并组的批次需先撤销合并。"
          action={
            <>
              {historyLoading && <LinearProgress sx={{ width: 120 }} />}
              <Button size="small" startIcon={<RefreshIcon fontSize="small" />} onClick={() => void loadHistory()}>
                刷新
              </Button>
            </>
          }
        >
          {historyError && (
            <Alert
              severity="error"
              className="mb-2"
              action={<Button color="inherit" size="small" onClick={() => void loadHistory()}>重试</Button>}
            >
              {historyError}
            </Alert>
          )}
          {!historyError && history.length === 0 && !historyLoading ? (
            <Alert severity="info">暂无导入记录，请先到「手动上传」导入账单。</Alert>
          ) : !historyError && !historyLoading ? (
            <TableContainer sx={{ border: '1px solid #eef2f7', borderRadius: 3 }}>
              <Table size="small">
                <TableHead>
                  <TableRow>
                    <TableCell>批次</TableCell>
                    <TableCell>文件名</TableCell>
                    <TableCell>通道</TableCell>
                    <TableCell>状态</TableCell>
                    <TableCell align="right">入库</TableCell>
                    <TableCell align="right">跳过</TableCell>
                    <TableCell align="right">失败</TableCell>
                    <TableCell>时间</TableCell>
                    <TableCell>操作</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {history.map((item) => (
                    <TableRow key={item.id} hover>
                      <TableCell className="num">{item.id}</TableCell>
                      <TableCell sx={{ fontSize: 12.5 }}>{item.file_name}</TableCell>
                      <TableCell>
                        <Chip
                          size="small" variant="outlined"
                          label={{ file: '文件', mail: '邮箱', ocr: 'OCR', manual: '手工' }[item.channel] ?? item.channel}
                        />
                      </TableCell>
                      <TableCell>
                        <Chip size="small" label={STATUS_LABELS[item.status] ?? item.status} color={statusColor(item.status)} />
                      </TableCell>
                      <TableCell align="right" className="num">{item.inserted_rows}</TableCell>
                      <TableCell align="right" className="num">{item.skipped_rows}</TableCell>
                      <TableCell align="right" className="num">{item.failed_rows}</TableCell>
                      <TableCell className="num" sx={{ fontSize: 12, whiteSpace: 'nowrap' }}>{item.created_at}</TableCell>
                      <TableCell>
                        <Box className="flex gap-1">
                          <Button size="small" onClick={() => void downloadFailures(item.id)}>原因</Button>
                          <Button
                            size="small"
                            color="error"
                            disabled={item.is_revoked === 1}
                            onClick={() => setConfirmId(item.id)}
                          >
                            {item.is_revoked === 1 ? '已回滚' : '回滚'}
                          </Button>
                        </Box>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </TableContainer>
          ) : null}
        </SectionCard>
      )}

      <Dialog open={confirmId !== null} onClose={() => setConfirmId(null)}>
        <DialogTitle>确认回滚本次导入？</DialogTitle>
        <DialogContent>
          <DialogContentText sx={{ fontSize: 13.5 }}>
            批次 {confirmId} 内的归一化交易将不再计入统计（软标记 is_revoked=1），
            原始行与导入历史全部保留、绝不物理删除。该操作会写入审计记录。
          </DialogContentText>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setConfirmId(null)}>取消</Button>
          <Button color="error" variant="contained" onClick={() => void doRevoke()}>确认回滚</Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}
