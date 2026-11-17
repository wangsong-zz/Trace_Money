/** 月历看板：格子显示每天消费金额，点开任意日期查看当日逐笔明细。
 *
 * 口径与总览看板 / 交易明细完全同源：后端 GET /api/stats/calendar 只查
 * v_effective_transactions（已合并组取代表行、中性流水不计入），金额按整数分
 * 聚合；详情复用 GET /api/transactions，因此格子金额与逐笔合计必然一致。
 */

import { useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import Alert from '@mui/material/Alert';
import Box from '@mui/material/Box';
import Button from '@mui/material/Button';
import Chip from '@mui/material/Chip';
import CircularProgress from '@mui/material/CircularProgress';
import Divider from '@mui/material/Divider';
import Drawer from '@mui/material/Drawer';
import IconButton from '@mui/material/IconButton';
import Skeleton from '@mui/material/Skeleton';
import Table from '@mui/material/Table';
import TableBody from '@mui/material/TableBody';
import TableCell from '@mui/material/TableCell';
import TableContainer from '@mui/material/TableContainer';
import TableHead from '@mui/material/TableHead';
import TableRow from '@mui/material/TableRow';
import TextField from '@mui/material/TextField';
import Tooltip from '@mui/material/Tooltip';
import Typography from '@mui/material/Typography';
import ArrowForwardRoundedIcon from '@mui/icons-material/ArrowForwardRounded';
import ChevronLeftRoundedIcon from '@mui/icons-material/ChevronLeftRounded';
import ChevronRightRoundedIcon from '@mui/icons-material/ChevronRightRounded';
import CloseRoundedIcon from '@mui/icons-material/CloseRounded';
import PaidRoundedIcon from '@mui/icons-material/PaidRounded';
import ReceiptLongRoundedIcon from '@mui/icons-material/ReceiptLongRounded';
import RefreshRoundedIcon from '@mui/icons-material/RefreshRounded';
import SavingsRoundedIcon from '@mui/icons-material/SavingsRounded';
import TodayRoundedIcon from '@mui/icons-material/TodayRounded';
import TrendingDownRoundedIcon from '@mui/icons-material/TrendingDownRounded';
import dayjs from 'dayjs';
import {
  DATA_CHANGED_EVENT,
  getCalendar,
  getMonthly,
  listTransactions,
  type CalendarData,
  type CalendarDay,
  type PageData,
  type TransactionOut,
} from '../api';
import { formatStamp } from '../components/Common';
import { AmountText, PageHeader, SectionCard, SourceBadge, StatCard } from '../components/UI';

const WEEK_HEADS = ['一', '二', '三', '四', '五', '六', '日'];
const WEEK_NAMES = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
/** 消费热力：由浅到深的 6 档（浅色主题，文字始终为深色）。 */
const HEAT_COLORS = ['#ffffff', '#fff5f6', '#ffe9ed', '#ffdbe2', '#ffc6d1', '#ffabbb'];
const MONTH_PATTERN = /^\d{4}-(0[1-9]|1[0-2])$/;
const DETAIL_PAGE_SIZE = 200;

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function money(value: string | number | undefined): string {
  const parsed = Number(value ?? 0);
  return (Number.isFinite(parsed) ? parsed : 0).toLocaleString('zh-CN', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
}

/** 支出相对当月峰值的档位；无消费返回 0（白底）。 */
function heatLevel(amount: number, peak: number): number {
  if (amount <= 0 || peak <= 0) return 0;
  return Math.max(1, Math.min(5, Math.ceil((amount / peak) * 5)));
}

interface Cell {
  date: string | null;
  day: number;
}

export default function Calendar() {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const currentMonth = dayjs().format('YYYY-MM');
  const paramMonth = searchParams.get('month') ?? '';
  const [month, setMonth] = useState(
    MONTH_PATTERN.test(paramMonth) ? paramMonth : currentMonth,
  );
  const [selectedDate, setSelectedDate] = useState(searchParams.get('date') ?? '');
  const [data, setData] = useState<CalendarData | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [detail, setDetail] = useState<PageData<TransactionOut> | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState('');

  const monthDate = dayjs(`${month}-01`);

  /** 首屏若本月没有数据，自动跳到最近一个有交易的月份，避免打开就是空白月历。 */
  useEffect(() => {
    if (paramMonth) return;
    let cancelled = false;
    void getMonthly()
      .then((points) => {
        if (cancelled || !points.length) return;
        const active = points.filter(
          (point) => Number(point.expense) > 0 || Number(point.income) > 0,
        );
        const latest = (active.length ? active : points)[active.length ? active.length - 1 : points.length - 1];
        if (!latest || latest.month === month) return;
        setMonth(latest.month);
        setSelectedDate('');
        setSearchParams({ month: latest.month }, { replace: true });
      })
      .catch(() => undefined); // 自动跳转失败不影响手动选月
    return () => { cancelled = true; };
    // 只在挂载时执行一次；后续月份切换由用户操作驱动
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      setData(await getCalendar(month));
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setLoading(false);
    }
  }, [month]);

  useEffect(() => { void load(); }, [load]);
  useEffect(() => {
    window.addEventListener(DATA_CHANGED_EVENT, load);
    return () => window.removeEventListener(DATA_CHANGED_EVENT, load);
  }, [load]);

  /** 点开某天：复用统一筛选拉当日逐笔；月历刷新后同步重取，避免金额漂移。 */
  useEffect(() => {
    if (!selectedDate) {
      setDetail(null);
      setDetailError('');
      return;
    }
    let cancelled = false;
    setDetailLoading(true);
    setDetailError('');
    setDetail(null);
    void listTransactions(
      { start_date: selectedDate, end_date: selectedDate },
      1, DETAIL_PAGE_SIZE, 'occurred_ts',
    )
      .then((page) => { if (!cancelled) setDetail(page); })
      .catch((caught) => { if (!cancelled) setDetailError(errorMessage(caught)); })
      .finally(() => { if (!cancelled) setDetailLoading(false); });
    return () => { cancelled = true; };
  }, [selectedDate, data]);

  const dayMap = useMemo(() => {
    const lookup = new Map<string, CalendarDay>();
    (data?.days ?? []).forEach((item) => lookup.set(item.date, item));
    return lookup;
  }, [data]);

  const peakExpense = Math.max(0, ...(data?.days ?? []).map((item) => Number(item.expense)));

  const cells = useMemo<Cell[]>(() => {
    const first = dayjs(`${month}-01`);
    const offset = (first.day() + 6) % 7; // 周一为一周第一天
    const total = first.daysInMonth();
    const rows = Math.max(5, Math.ceil((offset + total) / 7));
    const list: Cell[] = [];
    for (let index = 0; index < rows * 7; index += 1) {
      const dayNumber = index - offset + 1;
      if (dayNumber < 1 || dayNumber > total) {
        list.push({ date: null, day: 0 });
      } else {
        list.push({ date: first.date(dayNumber).format('YYYY-MM-DD'), day: dayNumber });
      }
    }
    return list;
  }, [month]);

  const changeMonth = (next: string) => {
    if (!MONTH_PATTERN.test(next)) return;
    setMonth(next);
    setSelectedDate('');
    setDetail(null);
    setSearchParams({ month: next }, { replace: true });
  };

  const stepMonth = (delta: number) => {
    changeMonth(dayjs(`${month}-01`).add(delta, 'month').format('YYYY-MM'));
  };

  const selectDay = (date: string) => {
    setSelectedDate(date);
    setSearchParams({ month, date }, { replace: true });
  };

  const closeDetail = () => {
    setSelectedDate('');
    setSearchParams({ month }, { replace: true });
  };

  const activeDays = data?.active_days ?? 0;
  const perActiveDay = activeDays > 0 ? Number(data?.total_expense ?? 0) / activeDays : 0;
  const dayInfo = selectedDate ? dayMap.get(selectedDate) : undefined;
  const netValue = Number(dayInfo?.net ?? 0);
  const netText = netValue < 0 ? `-¥${money(Math.abs(netValue))}` : `¥${money(netValue)}`;
  const today = dayjs().format('YYYY-MM-DD');

  return (
    <Box className="flex flex-col gap-4">
      <PageHeader
        title="月历看板"
        description="按自然日展示每天的消费金额；颜色越深消费越高。点击任意日期，可查看当天逐笔明细与当日小计。"
        badge={
          <Chip
            size="small"
            label={`${data?.txn_count ?? 0} 笔有效交易`}
            sx={{ background: '#e9eef6', color: '#1B3A6B', border: '1px solid #cfd9e8', fontWeight: 600 }}
          />
        }
        actions={
          <>
            <Button size="small" startIcon={<RefreshRoundedIcon fontSize="small" />} onClick={() => void load()}>
              刷新
            </Button>
            <Button
              size="small"
              variant="outlined"
              startIcon={<TodayRoundedIcon fontSize="small" />}
              onClick={() => changeMonth(currentMonth)}
            >
              回到本月
            </Button>
          </>
        }
      />

      {/* 月份工具条 */}
      <Box className="surface flex flex-wrap items-center gap-2 px-4 py-3">
        <Tooltip title="上一个月">
          <IconButton size="small" onClick={() => stepMonth(-1)} aria-label="上一个月">
            <ChevronLeftRoundedIcon fontSize="small" />
          </IconButton>
        </Tooltip>
        <Typography className="num" sx={{ fontSize: 17, fontWeight: 700, minWidth: 128, textAlign: 'center' }}>
          {monthDate.format('YYYY 年 M 月')}
        </Typography>
        <Tooltip title="下一个月">
          <IconButton size="small" onClick={() => stepMonth(1)} aria-label="下一个月">
            <ChevronRightRoundedIcon fontSize="small" />
          </IconButton>
        </Tooltip>
        <Divider orientation="vertical" flexItem sx={{ mx: 1 }} />
        <TextField
          type="month"
          size="small"
          label="跳转月份"
          value={month}
          onChange={(event) => changeMonth(event.target.value)}
          InputLabelProps={{ shrink: true }}
          inputProps={{ 'aria-label': '选择月份' }}
          sx={{ width: 168 }}
        />
        <Box className="flex-1" />
        <Typography variant="caption" color="text.secondary">
          共 {data?.active_days ?? 0} 天有交易 · {data?.start_date ?? ''} 至 {data?.end_date ?? ''}
        </Typography>
      </Box>

      {/* 4 指标卡 */}
      <Box className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
        <StatCard
          label="当月支出" value={`¥${money(data?.total_expense)}`} tone="rose"
          icon={<TrendingDownRoundedIcon fontSize="small" />}
          hint="只统计有效支出，已合并重复流水只计一次"
        />
        <StatCard
          label="当月收入" value={`¥${money(data?.total_income)}`} tone="emerald"
          icon={<PaidRoundedIcon fontSize="small" />}
          hint="含退款；转账 / 还款等中性流水不计入"
        />
        <StatCard
          label="有消费日均支出" value={`¥${money(perActiveDay)}`} tone="indigo"
          icon={<SavingsRoundedIcon fontSize="small" />}
          hint={`按 ${activeDays} 个有消费的日子平均`}
        />
        <StatCard
          label="单日最高消费" value={`¥${money(data?.peak_expense)}`} tone="amber"
          icon={<ReceiptLongRoundedIcon fontSize="small" />}
          hint={data?.peak_date ? `${data.peak_date} · 当月峰值` : '本月暂无消费'}
        />
      </Box>

      {error && (
        <Alert severity="error" action={<Button color="inherit" size="small" onClick={() => void load()}>重试</Button>}>
          {error}
        </Alert>
      )}

      {loading ? (
        <Box className="surface p-4">
          <Box className="grid grid-cols-7 gap-2">
            {Array.from({ length: 35 }).map((_, index) => (
              <Skeleton key={index} variant="rounded" height={104} />
            ))}
          </Box>
        </Box>
      ) : !error && (
        <SectionCard
          title="每日消费"
          description="格内红色数字为当日支出合计，绿色为当日收入；底部细条表示相对当月峰值的消费强度。"
          noPadding
          action={
            <Box className="flex items-center gap-1.5">
              <Typography variant="caption" color="text.secondary">低</Typography>
              {HEAT_COLORS.slice(1).map((color) => (
                <Box key={color} sx={{ width: 15, height: 10, borderRadius: '3px', background: color, border: '1px solid #f1d7de' }} />
              ))}
              <Typography variant="caption" color="text.secondary">高</Typography>
            </Box>
          }
          bodyClassName="px-3 pb-4 pt-2 md:px-4"
        >
          {data && data.txn_count === 0 && (
            <Alert severity="info" sx={{ mb: 2 }}>
              {monthDate.format('YYYY 年 M 月')}暂无交易记录，可用上方月份切换查看其它月份。
            </Alert>
          )}
          <Box sx={{ overflowX: 'auto' }}>
            <Box sx={{ minWidth: 720 }}>
              <Box className="grid grid-cols-7 gap-1.5">
                {WEEK_HEADS.map((label, index) => (
                  <Box key={label} className="pb-1 text-center">
                    <Typography
                      variant="caption"
                      sx={{ fontWeight: 650, color: index >= 5 ? '#b4542f' : '#64748b' }}
                    >
                      {label}
                    </Typography>
                  </Box>
                ))}
                {cells.map((cell, index) => {
                  if (!cell.date) {
                    return (
                      <Box
                        key={`blank-${index}`}
                        sx={{ minHeight: 106, borderRadius: '12px', background: '#fafbfe', border: '1px dashed #eef2f8' }}
                      />
                    );
                  }
                  const info = dayMap.get(cell.date);
                  const expense = Number(info?.expense ?? 0);
                  const income = Number(info?.income ?? 0);
                  const level = heatLevel(expense, peakExpense);
                  const selected = selectedDate === cell.date;
                  const isToday = cell.date === today;
                  return (
                    <Box
                      key={cell.date}
                      component="button"
                      type="button"
                      onClick={() => selectDay(cell.date as string)}
                      aria-label={`${cell.date} 支出 ${money(expense)} 元，${info?.txn_count ?? 0} 笔，点击查看明细`}
                      className="surface-lift flex flex-col items-start text-left"
                      sx={{
                        minHeight: 106,
                        p: 1.15,
                        borderRadius: '12px',
                        cursor: 'pointer',
                        font: 'inherit',
                        background: level > 0 ? HEAT_COLORS[level] : '#ffffff',
                        border: selected ? '2px solid #1B3A6B' : '1px solid #e7ebf1',
                        boxShadow: selected ? '0 8px 24px -14px rgba(36,69,111,0.8)' : 'none',
                        outline: 'none',
                        '&:hover': { borderColor: '#6b86ac' },
                        '&:focus-visible': { outline: '2px solid #1B3A6B', outlineOffset: 1 },
                      }}
                    >
                      <Box className="flex w-full items-center justify-between">
                        <Box
                          className="num"
                          sx={{
                            display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
                            minWidth: 22, height: 22, px: 0.5, borderRadius: '7px',
                            fontSize: 12.5, fontWeight: 700,
                            background: isToday ? '#1B3A6B' : 'transparent',
                            color: isToday ? '#fff' : '#334155',
                          }}
                        >
                          {cell.day}
                        </Box>
                        {(info?.txn_count ?? 0) > 0 && (
                          <Typography variant="caption" sx={{ fontSize: 10.5, color: '#94a3b8' }} className="num">
                            {info?.txn_count} 笔
                          </Typography>
                        )}
                      </Box>
                      <Box className="mt-auto w-full">
                        <Typography
                          className="num"
                          sx={{
                            fontSize: 13.5, fontWeight: 700, lineHeight: 1.35,
                            color: expense > 0 ? '#b4542f' : '#cbd5e1',
                            whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis',
                          }}
                        >
                          {expense > 0 ? `¥${money(expense)}` : '—'}
                        </Typography>
                        {income > 0 && (
                          <Typography className="num" sx={{ fontSize: 11, color: '#059669', lineHeight: 1.4 }}>
                            +¥{money(income)}
                          </Typography>
                        )}
                        <Box sx={{ mt: 0.8, height: 3, borderRadius: 99, background: '#f1f5f9' }}>
                          <Box
                            sx={{
                              height: 3, borderRadius: 99,
                              width: `${peakExpense > 0 ? Math.min(100, (expense / peakExpense) * 100) : 0}%`,
                              background: '#ec7a55',
                            }}
                          />
                        </Box>
                      </Box>
                    </Box>
                  );
                })}
              </Box>
            </Box>
          </Box>
        </SectionCard>
      )}

      {/* 当日明细抽屉 */}
      <Drawer
        anchor="right"
        open={Boolean(selectedDate)}
        onClose={closeDetail}
        PaperProps={{ sx: { width: { xs: '100%', sm: 720 }, maxWidth: '100vw' } }}
      >
        <Box className="flex h-full flex-col">
          <Box className="flex items-start justify-between gap-2 px-5 pb-3 pt-4" sx={{ borderBottom: '1px solid #e7ebf1' }}>
            <Box>
              <Typography sx={{ fontSize: 18, fontWeight: 700, letterSpacing: '-0.01em' }}>
                {selectedDate ? dayjs(selectedDate).format('YYYY 年 M 月 D 日') : '当日明细'}
                <Typography component="span" sx={{ ml: 1, fontSize: 12, fontWeight: 500, color: '#64748b' }}>
                  {selectedDate ? WEEK_NAMES[dayjs(selectedDate).day()] : ''}
                </Typography>
              </Typography>
              <Typography variant="caption" color="text.secondary">
                当日逐笔交易 · 与月历格子同一统计口径
              </Typography>
            </Box>
            <IconButton size="small" onClick={closeDetail} aria-label="关闭当日明细">
              <CloseRoundedIcon fontSize="small" />
            </IconButton>
          </Box>

          <Box className="grid grid-cols-2 gap-2 px-5 py-3 sm:grid-cols-4">
            {[
              ['当日支出', `¥${money(dayInfo?.expense)}`, '#b4542f'],
              ['当日收入', `¥${money(dayInfo?.income)}`, '#059669'],
              ['净额', netText, netValue < 0 ? '#b4542f' : '#334155'],
              ['交易笔数', `${dayInfo?.txn_count ?? 0} 笔`, '#1B3A6B'],
            ].map(([label, value, color]) => (
              <Box key={label} className="tint-slate rounded-xl px-3 py-2">
                <Typography variant="caption" color="text.secondary">{label}</Typography>
                <Typography className="num" sx={{ fontSize: 16, fontWeight: 700, color }}>{value}</Typography>
              </Box>
            ))}
          </Box>

          <Box className="min-h-0 flex-1 overflow-auto px-5 pb-4">
            {detailLoading && (
              <Box className="flex flex-col gap-2 py-4">
                <CircularProgress size={20} />
                <Typography variant="body2" color="text.secondary">正在读取当日明细…</Typography>
              </Box>
            )}
            {!detailLoading && detailError && (
              <Alert severity="error">{detailError}</Alert>
            )}
            {!detailLoading && !detailError && detail && detail.items.length === 0 && (
              <Alert severity="info">这一天没有有效交易记录。</Alert>
            )}
            {!detailLoading && !detailError && detail && detail.items.length > 0 && (
              <>
                <TableContainer>
                  <Table size="small" aria-label="当日交易明细">
                    <TableHead>
                      <TableRow>
                        {['时间', '商户 / 标题', '分类', '来源', '金额'].map((head) => (
                          <TableCell key={head} sx={{ fontWeight: 650, fontSize: 12, color: '#64748b', borderColor: '#e7ebf1' }}>
                            {head}
                          </TableCell>
                        ))}
                      </TableRow>
                    </TableHead>
                    <TableBody>
                      {detail.items.map((item) => (
                        <TableRow key={item.id} hover>
                          <TableCell className="num" sx={{ fontSize: 12.5, whiteSpace: 'nowrap', borderColor: '#f1f5f9' }}>
                            {formatStamp(item.occurred_at).time || '—'}
                          </TableCell>
                          <TableCell sx={{ fontSize: 12.5, borderColor: '#f1f5f9', maxWidth: 210 }}>
                            <Box sx={{ fontWeight: 600, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                              {item.merchant || item.title || '—'}
                            </Box>
                            <Typography variant="caption" color="text.secondary" component="div" noWrap>
                              {item.title || item.note || ''}
                            </Typography>
                            {item.duplicate_group_id !== null && (
                              <Chip size="small" label="已合并" sx={{ mt: 0.4, height: 18, fontSize: 10, color: '#047857', background: '#e8fbf3' }} />
                            )}
                          </TableCell>
                          <TableCell sx={{ fontSize: 12.5, borderColor: '#f1f5f9' }}>{item.category}</TableCell>
                          <TableCell sx={{ borderColor: '#f1f5f9' }}>
                            <SourceBadge source={item.source} displaySource={item.source_display} />
                          </TableCell>
                          <TableCell align="right" sx={{ borderColor: '#f1f5f9' }}>
                            <AmountText amount={money(item.amount)} direction={item.direction} size={13} />
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                </TableContainer>
                {detail.total > detail.items.length && (
                  <Alert severity="warning" sx={{ mt: 2 }}>
                    当日共 {detail.total} 笔，当前显示前 {detail.items.length} 笔，完整清单请到交易明细页查看。
                  </Alert>
                )}
              </>
            )}
          </Box>

          <Box className="flex flex-wrap items-center justify-between gap-2 px-5 py-3" sx={{ borderTop: '1px solid #e7ebf1' }}>
            <Typography variant="caption" color="text.secondary">
              {detail ? `共 ${detail.total} 笔 · 已合并重复流水只计代表行` : '点击月历格子可切换日期'}
            </Typography>
            <Button
              size="small"
              variant="contained"
              endIcon={<ArrowForwardRoundedIcon fontSize="small" />}
              onClick={() => navigate(`/transactions?start_date=${selectedDate}&end_date=${selectedDate}`)}
            >
              在交易明细中查看
            </Button>
          </Box>
        </Box>
      </Drawer>
    </Box>
  );
}
