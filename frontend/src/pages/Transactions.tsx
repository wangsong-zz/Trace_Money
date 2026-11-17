/** 交易明细：统一筛选、分页、行内编辑、软删除、合并标记跳证据链、按筛选导出。 */

import { useEffect, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import Alert from '@mui/material/Alert';
import Box from '@mui/material/Box';
import Button from '@mui/material/Button';
import Checkbox from '@mui/material/Checkbox';
import Chip from '@mui/material/Chip';
import Dialog from '@mui/material/Dialog';
import DialogActions from '@mui/material/DialogActions';
import DialogContent from '@mui/material/DialogContent';
import DialogTitle from '@mui/material/DialogTitle';
import FormControlLabel from '@mui/material/FormControlLabel';
import IconButton from '@mui/material/IconButton';
import MenuItem from '@mui/material/MenuItem';
import Table from '@mui/material/Table';
import TableBody from '@mui/material/TableBody';
import TableCell from '@mui/material/TableCell';
import TableContainer from '@mui/material/TableContainer';
import TableHead from '@mui/material/TableHead';
import TableRow from '@mui/material/TableRow';
import TextField from '@mui/material/TextField';
import Tooltip from '@mui/material/Tooltip';
import Typography from '@mui/material/Typography';
import DataObjectRoundedIcon from '@mui/icons-material/DataObjectRounded';
import DeleteOutlineRoundedIcon from '@mui/icons-material/DeleteOutlineRounded';
import DownloadRoundedIcon from '@mui/icons-material/DownloadRounded';
import EditRoundedIcon from '@mui/icons-material/EditRounded';
import FilterAltOffRoundedIcon from '@mui/icons-material/FilterAltOffRounded';
import RefreshRoundedIcon from '@mui/icons-material/RefreshRounded';
import {
  CATEGORIES,
  DATA_CHANGED_EVENT,
  DIRECTIONS,
  SOURCES,
  deleteTransaction,
  downloadTransactionsCsv,
  emitDataChanged,
  filterQuery,
  getTransactionRaw,
  listTransactions,
  patchTransaction,
  type Category,
  type PageData,
  type RawTransactionOut,
  type TransactionFilters,
  type TransactionOut,
} from '../api';
import {
  ConfirmDialog,
  DIRECTION_LABELS,
  PaginationBar,
  SOURCE_LABELS,
  StatePanel,
  formatStamp,
} from '../components/Common';
import { AmountText, PageHeader, SectionCard, SourceBadge } from '../components/UI';

const PAGE_SIZE = 20;

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function toggleValue(list: string[] | undefined, value: string): string[] {
  const current = list ?? [];
  return current.includes(value)
    ? current.filter((item) => item !== value)
    : [...current, value];
}

function filtersFromParams(params: URLSearchParams): TransactionFilters {
  const list = (key: string): string[] | undefined => {
    const raw = params.get(key);
    return raw ? raw.split(',').map((item) => item.trim()).filter(Boolean) : undefined;
  };
  return {
    start_date: params.get('start_date') ?? undefined,
    end_date: params.get('end_date') ?? undefined,
    sources: list('sources'),
    categories: list('categories'),
    directions: list('directions'),
    min_amount: params.get('min_amount') ?? undefined,
    max_amount: params.get('max_amount') ?? undefined,
    keyword: params.get('keyword') ?? undefined,
    only_merged: params.get('only_merged') === 'true',
  };
}

function FilterChips({
  title, values, selected, onToggle, labels,
}: {
  title: string;
  values: readonly string[];
  selected: string[];
  onToggle: (value: string) => void;
  labels?: Record<string, string>;
}) {
  return (
    <Box className="flex flex-wrap items-center gap-1.5">
      <Typography variant="caption" sx={{ minWidth: 34, color: 'text.secondary', fontWeight: 600 }}>
        {title}
      </Typography>
      {values.map((value) => {
        const active = selected.includes(value);
        return (
          <Chip
            key={value}
            size="small"
            label={labels?.[value] ?? value}
            variant={active ? 'filled' : 'outlined'}
            onClick={() => onToggle(value)}
            sx={
              active
                ? { background: '#e9eef6', color: '#1B3A6B', border: '1px solid #cfd9e8', fontWeight: 600 }
                : { color: '#475569' }
            }
          />
        );
      })}
    </Box>
  );
}

export default function Transactions() {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const [filters, setFilters] = useState<TransactionFilters>(() => filtersFromParams(searchParams));
  const [page, setPage] = useState(1);
  const [data, setData] = useState<PageData<TransactionOut> | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [refreshKey, setRefreshKey] = useState(0);

  const [editId, setEditId] = useState<number | null>(null);
  const [editCategory, setEditCategory] = useState<Category>('其他');
  const [editNote, setEditNote] = useState('');
  const [deleteTarget, setDeleteTarget] = useState<number | null>(null);
  const [rawDialog, setRawDialog] = useState<RawTransactionOut | null>(null);
  const [busy, setBusy] = useState(false);

  const filterKey = JSON.stringify(filters);

  useEffect(() => {
    setFilters(filtersFromParams(searchParams));
    setPage(1);
  }, [searchParams]);

  useEffect(() => {
    let active = true;
    const load = async () => {
      setLoading(true);
      setError('');
      try {
        const result = await listTransactions(filters, page, PAGE_SIZE, '-occurred_ts');
        if (active) setData(result);
      } catch (caught) {
        if (active) setError(errorMessage(caught));
      } finally {
        if (active) setLoading(false);
      }
    };
    void load();
    return () => { active = false; };
    // filterKey 是 filters 的稳定序列化，避免对象引用导致重复请求
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filterKey, page, refreshKey]);

  useEffect(() => {
    const handler = () => setRefreshKey((value) => value + 1);
    window.addEventListener(DATA_CHANGED_EVENT, handler);
    return () => window.removeEventListener(DATA_CHANGED_EVENT, handler);
  }, []);

  const updateFilters = (patch: Partial<TransactionFilters>) => {
    setFilters((current) => ({ ...current, ...patch }));
    setPage(1);
  };

  const startEdit = (row: TransactionOut) => {
    setEditId(row.id);
    setEditCategory(row.category);
    setEditNote(row.note);
  };

  const saveEdit = async () => {
    if (editId === null) return;
    setBusy(true);
    try {
      await patchTransaction(editId, { category: editCategory, note: editNote });
      setEditId(null);
      emitDataChanged();
      setRefreshKey((value) => value + 1);
    } finally {
      setBusy(false);
    }
  };

  const confirmDelete = async () => {
    if (deleteTarget === null) return;
    setBusy(true);
    try {
      await deleteTransaction(deleteTarget);
      setDeleteTarget(null);
      emitDataChanged();
      setRefreshKey((value) => value + 1);
    } finally {
      setBusy(false);
    }
  };

  const openRaw = async (id: number) => {
    try {
      setRawDialog(await getTransactionRaw(id));
    } catch {
      // request() 已统一 Toast，这里不重复提示
    }
  };

  const rows = data?.items ?? [];
  const activeFilterCount =
    (filters.sources?.length ?? 0)
    + (filters.categories?.length ?? 0)
    + (filters.directions?.length ?? 0)
    + (filters.keyword ? 1 : 0)
    + (filters.start_date ? 1 : 0)
    + (filters.end_date ? 1 : 0)
    + (filters.min_amount ? 1 : 0)
    + (filters.max_amount ? 1 : 0)
    + (filters.only_merged ? 1 : 0);

  return (
    <Box className="flex flex-col gap-4">
      <PageHeader
        title="交易明细"
        description="列表与导出同样只走 v_effective_transactions：merged 组只取代表行、neutral 排除、退款归 income/退款。"
        badge={
          <Chip
            size="small"
            label={activeFilterCount > 0 ? `${activeFilterCount} 个筛选条件生效` : '未筛选'}
            sx={{
              background: activeFilterCount > 0 ? '#e9eef6' : '#f1f5f9',
              color: activeFilterCount > 0 ? '#1B3A6B' : '#64748b',
              border: '1px solid #e7ebf1',
              fontWeight: 600,
            }}
          />
        }
        actions={
          <>
            <Button
              size="small"
              startIcon={<RefreshRoundedIcon fontSize="small" />}
              onClick={() => setRefreshKey((value) => value + 1)}
            >
              刷新
            </Button>
            <Button
              size="small"
              variant="outlined"
              startIcon={<DownloadRoundedIcon fontSize="small" />}
              onClick={() => void downloadTransactionsCsv(filters)}
            >
              按筛选导出 CSV
            </Button>
          </>
        }
      />

      <SectionCard
        title="筛选条件"
        description="金额区间按「元」输入，后端以整数分比较；条件变化会立即重新查询。"
        action={
          <Button
            size="small"
            startIcon={<FilterAltOffRoundedIcon fontSize="small" />}
            onClick={() => {
              setFilters({});
              setPage(1);
            }}
          >
            清空筛选
          </Button>
        }
      >
        <Box className="flex flex-col gap-2.5">
          <Box className="flex flex-wrap items-center gap-2">
            <TextField
              size="small" type="date" label="开始日期"
              InputLabelProps={{ shrink: true }} sx={{ width: 160 }}
              value={filters.start_date ?? ''}
              onChange={(event) => updateFilters({ start_date: event.target.value || undefined })} />
            <TextField
              size="small" type="date" label="结束日期"
              InputLabelProps={{ shrink: true }} sx={{ width: 160 }}
              value={filters.end_date ?? ''}
              onChange={(event) => updateFilters({ end_date: event.target.value || undefined })} />
            <TextField
              size="small" label="关键词" placeholder="商户 / 标题 / 备注"
              sx={{ width: 220 }} value={filters.keyword ?? ''}
              onChange={(event) => updateFilters({ keyword: event.target.value || undefined })} />
            <TextField
              size="small" label="最小金额" sx={{ width: 116 }}
              value={filters.min_amount ?? ''}
              onChange={(event) => updateFilters({ min_amount: event.target.value || undefined })} />
            <Typography variant="caption" color="text.secondary">～</Typography>
            <TextField
              size="small" label="最大金额" sx={{ width: 116 }}
              value={filters.max_amount ?? ''}
              onChange={(event) => updateFilters({ max_amount: event.target.value || undefined })} />
            <FormControlLabel
              control={
                <Checkbox size="small" checked={Boolean(filters.only_merged)}
                  onChange={(event) => updateFilters({ only_merged: event.target.checked })} />
              }
              label={<Typography variant="body2">仅看已合并</Typography>}
              sx={{ ml: 0.5 }}
            />
          </Box>
          <Box className="h-px w-full" sx={{ background: '#f1f5f9' }} />
          <FilterChips title="渠道" values={SOURCES} selected={filters.sources ?? []}
            labels={SOURCE_LABELS}
            onToggle={(value) => updateFilters({ sources: toggleValue(filters.sources, value) })} />
          <FilterChips title="方向" values={DIRECTIONS} selected={filters.directions ?? []}
            labels={DIRECTION_LABELS}
            onToggle={(value) => updateFilters({ directions: toggleValue(filters.directions, value) })} />
          <FilterChips title="分类" values={CATEGORIES} selected={filters.categories ?? []}
            onToggle={(value) => updateFilters({ categories: toggleValue(filters.categories, value) })} />
        </Box>
      </SectionCard>

      <StatePanel
        loading={loading}
        error={error}
        empty={rows.length === 0}
        emptyText="当前筛选条件下没有交易记录，试着放宽日期范围或清空筛选。"
        onRetry={() => setRefreshKey((value) => value + 1)}
      >
        <Box className="surface overflow-hidden">
          <Box className="flex flex-wrap items-center gap-2 px-4 py-3">
            <Typography variant="subtitle1" sx={{ fontWeight: 680 }}>查询结果</Typography>
            <Typography variant="caption" color="text.secondary" className="num">
              查询串：{filterQuery(filters) || '全部'}
            </Typography>
            <Box className="flex-1" />
            <Chip size="small" variant="outlined" label={`${data?.total ?? 0} 条命中`} />
          </Box>
          <TableContainer>
            <Table size="small" sx={{ minWidth: 1080 }}>
              <TableHead>
                <TableRow>
                  <TableCell>交易时间</TableCell>
                  <TableCell align="right">金额（元）</TableCell>
                  <TableCell>方向</TableCell>
                  <TableCell>商户 / 标题</TableCell>
                  <TableCell sx={{ minWidth: 132 }}>来源</TableCell>
                  <TableCell>分类</TableCell>
                  <TableCell>备注</TableCell>
                  <TableCell>标记</TableCell>
                  <TableCell align="right" sx={{ minWidth: 108 }}>操作</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {rows.map((row) => {
                  const stamp = formatStamp(row.occurred_at);
                  return (
                    <TableRow key={row.id} hover>
                      <TableCell sx={{ whiteSpace: 'nowrap' }}>
                        <Typography className="num" sx={{ fontSize: 12.5, color: '#334155' }}>{stamp.date}</Typography>
                        <Typography className="num" variant="caption" color="text.secondary">{stamp.time}</Typography>
                      </TableCell>
                      <TableCell align="right">
                        <AmountText amount={row.amount} direction={row.direction} />
                      </TableCell>
                      <TableCell>
                        <Chip
                          size="small"
                          variant="outlined"
                          label={DIRECTION_LABELS[row.direction] ?? row.direction}
                          sx={{
                            borderColor: row.direction === 'income' ? '#bbf7d0'
                              : row.direction === 'expense' ? '#f6cfc0' : '#e7ebf1',
                            background: row.direction === 'income' ? '#f0fdf4'
                              : row.direction === 'expense' ? '#fff5f7' : '#fff',
                            color: row.direction === 'income' ? '#047857'
                              : row.direction === 'expense' ? '#b4542f' : '#64748b',
                          }}
                        />
                      </TableCell>
                      <TableCell>
                        <Typography sx={{ fontSize: 13, fontWeight: 600, color: '#1e293b' }}>
                          {row.merchant || '—'}
                        </Typography>
                        <Typography variant="caption" color="text.secondary">
                          {row.title || '—'}
                        </Typography>
                      </TableCell>
                      <TableCell><SourceBadge source={row.source} displaySource={row.source_display} /></TableCell>
                      <TableCell>
                        {editId === row.id ? (
                          <TextField
                            select size="small" value={editCategory}
                            onChange={(event) => setEditCategory(event.target.value as Category)}
                            sx={{ minWidth: 118 }}
                          >
                            {CATEGORIES.map((item) => (
                              <MenuItem key={item} value={item}>{item}</MenuItem>
                            ))}
                          </TextField>
                        ) : (
                          <Box component="span" className="inline-flex items-center gap-1">
                            <Chip size="small" variant="outlined" label={row.category} sx={{ color: '#475569' }} />
                            {row.category_manual === 1 && (
                              <Tooltip title="手工分类，批量重算不会覆盖">
                                <span className="text-[10.5px] font-semibold" style={{ color: '#1B3A6B' }}>手工</span>
                              </Tooltip>
                            )}
                          </Box>
                        )}
                      </TableCell>
                      <TableCell sx={{ maxWidth: 180 }}>
                        {editId === row.id ? (
                          <TextField size="small" value={editNote}
                            onChange={(event) => setEditNote(event.target.value)} sx={{ width: 150 }} />
                        ) : (
                          <Typography variant="caption" color="text.secondary" noWrap>
                            {row.note || '—'}
                          </Typography>
                        )}
                      </TableCell>
                      <TableCell>
                        {row.duplicate_group_id ? (
                          <Chip
                            size="small" label="已合并" variant="outlined"
                            onClick={() => navigate(`/duplicates?group=${row.duplicate_group_id}`)}
                            sx={{ borderColor: '#fde68a', background: '#fffbeb', color: '#b45309', fontWeight: 600 }}
                          />
                        ) : <Typography variant="caption" color="text.secondary">—</Typography>}
                      </TableCell>
                      <TableCell align="right" sx={{ whiteSpace: 'nowrap' }}>
                        {editId === row.id ? (
                          <Box className="flex justify-end gap-1">
                            <Button size="small" variant="contained" disabled={busy} onClick={() => void saveEdit()}>
                              保存
                            </Button>
                            <Button size="small" onClick={() => setEditId(null)}>取消</Button>
                          </Box>
                        ) : (
                          <Box className="flex justify-end">
                            <Tooltip title="编辑分类 / 备注">
                              <IconButton size="small" onClick={() => startEdit(row)}>
                                <EditRoundedIcon sx={{ fontSize: 17 }} />
                              </IconButton>
                            </Tooltip>
                            <Tooltip title="查看原始保真行">
                              <IconButton size="small" onClick={() => void openRaw(row.id)}>
                                <DataObjectRoundedIcon sx={{ fontSize: 17 }} />
                              </IconButton>
                            </Tooltip>
                            <Tooltip title="软删除（可核查，不物理删除）">
                              <IconButton size="small" onClick={() => setDeleteTarget(row.id)}>
                                <DeleteOutlineRoundedIcon sx={{ fontSize: 17, color: '#d9572f' }} />
                              </IconButton>
                            </Tooltip>
                          </Box>
                        )}
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </TableContainer>
          <Box className="px-4 pb-3">
            <PaginationBar
              page={page} size={PAGE_SIZE} total={data?.total ?? 0}
              onPageChange={setPage}
            />
          </Box>
        </Box>
      </StatePanel>

      <ConfirmDialog
        open={deleteTarget !== null}
        title="软删除这条交易？"
        description="该行将不再计入统计（is_deleted=1），但原始保真行全部保留，可随时在数据库中核查。"
        confirmLabel="确认删除"
        danger
        busy={busy}
        onConfirm={() => void confirmDelete()}
        onCancel={() => setDeleteTarget(null)}
      />

      <Dialog open={rawDialog !== null} onClose={() => setRawDialog(null)} maxWidth="md" fullWidth>
        <DialogTitle>原始保真行 #{rawDialog?.id ?? ''}</DialogTitle>
        <DialogContent>
          {rawDialog && (
            <>
              <Alert severity="info" sx={{ mb: 2, fontSize: 12 }}>
                展示的是解析落库时的完整原始载荷，只读；归一化字段在交易明细视图之外亦可追溯。
              </Alert>
              <Box
                component="pre"
                className="num"
                sx={{
                  fontSize: 11.5, whiteSpace: 'pre-wrap', wordBreak: 'break-all',
                  background: '#0f172a', color: '#e2e8f0', p: 2, borderRadius: 2, maxHeight: 420, overflow: 'auto',
                }}
              >
                {JSON.stringify(rawDialog, null, 2)}
              </Box>
            </>
          )}
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setRawDialog(null)}>关闭</Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}
