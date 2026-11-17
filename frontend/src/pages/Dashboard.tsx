/** 总览看板：区间快选 + 4 指标卡 + 月度趋势 + 分类/渠道结构 + Top 商户 + 去重提示。 */

import { useCallback, useEffect, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import Box from '@mui/material/Box';
import Button from '@mui/material/Button';
import Chip from '@mui/material/Chip';
import TextField from '@mui/material/TextField';
import Typography from '@mui/material/Typography';
import dayjs from 'dayjs';
import DownloadRoundedIcon from '@mui/icons-material/DownloadRounded';
import PaidRoundedIcon from '@mui/icons-material/PaidRounded';
import ReceiptLongRoundedIcon from '@mui/icons-material/ReceiptLongRounded';
import RefreshRoundedIcon from '@mui/icons-material/RefreshRounded';
import SavingsRoundedIcon from '@mui/icons-material/SavingsRounded';
import TrendingDownRoundedIcon from '@mui/icons-material/TrendingDownRounded';
import {
  DATA_CHANGED_EVENT,
  downloadTransactionsCsv,
  filterQuery,
  getByCategory,
  getBySource,
  getMonthly,
  getStatsOverview,
  getTopMerchants,
  type CategorySlice,
  type MerchantTop,
  type MonthlyPoint,
  type SourceSlice,
  type StatsOverview,
  type TransactionFilters,
} from '../api';
import { DonutChart, RankingBarChart, TrendChart, type ChartDatum } from '../components/Charts';
import { SOURCE_LABELS, StatePanel } from '../components/Common';
import { PageHeader, SectionCard, StatCard } from '../components/UI';

interface DashboardData {
  overview: StatsOverview;
  monthly: MonthlyPoint[];
  categories: CategorySlice[];
  sources: SourceSlice[];
  merchants: MerchantTop[];
}

type RangePreset = 'month' | 'quarter' | 'year' | 'all';

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function rangeOf(preset: RangePreset): { start: string; end: string } {
  const today = dayjs();
  switch (preset) {
    case 'month':
      return { start: today.startOf('month').format('YYYY-MM-DD'), end: today.format('YYYY-MM-DD') };
    case 'quarter':
      return { start: today.subtract(2, 'month').startOf('month').format('YYYY-MM-DD'), end: today.format('YYYY-MM-DD') };
    case 'year':
      return { start: today.startOf('year').format('YYYY-MM-DD'), end: today.format('YYYY-MM-DD') };
    default:
      return { start: '', end: '' };
  }
}

export default function Dashboard() {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const [startDate, setStartDate] = useState(searchParams.get('start_date') ?? '');
  const [endDate, setEndDate] = useState(searchParams.get('end_date') ?? '');
  const [data, setData] = useState<DashboardData | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [preset, setPreset] = useState<RangePreset>('all');

  useEffect(() => {
    setStartDate(searchParams.get('start_date') ?? '');
    setEndDate(searchParams.get('end_date') ?? '');
  }, [searchParams]);

  const filters: TransactionFilters = {
    start_date: startDate || undefined,
    end_date: endDate || undefined,
  };

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const [overview, monthly, categories, sources, merchants] = await Promise.all([
        getStatsOverview(filters),
        getMonthly(filters),
        getByCategory(filters),
        getBySource(filters),
        getTopMerchants(filters, 8),
      ]);
      setData({ overview, monthly, categories, sources, merchants });
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setLoading(false);
    }
    // filters 由 date 状态派生，日期变化时通过 load 的依赖显式触发
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [startDate, endDate]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    window.addEventListener(DATA_CHANGED_EVENT, load);
    return () => window.removeEventListener(DATA_CHANGED_EVENT, load);
  }, [load]);

  const drillDown = (extra: TransactionFilters) => {
    const query = filterQuery({ ...filters, ...extra });
    navigate(`/transactions${query ? `?${query}` : ''}`);
  };

  const applyPreset = (next: RangePreset) => {
    setPreset(next);
    const { start, end } = rangeOf(next);
    setStartDate(start);
    setEndDate(end);
  };

  const categoryData: ChartDatum[] = (data?.categories ?? []).map((item) => ({
    name: item.category,
    value: Number(item.amount),
    ratio: item.ratio,
  }));
  const sourceData: ChartDatum[] = (data?.sources ?? []).map((item) => ({
    name: SOURCE_LABELS[item.source] ?? item.source,
    value: Number(item.amount),
    ratio: item.ratio,
  }));

  const isEmpty = !loading && !error && data !== null && data.overview.txn_count === 0;
  const overview = data?.overview;
  const topCategory = data?.categories?.[0];
  const monthlyPeak = data?.monthly?.length
    ? data.monthly.reduce((peak, item) => (Number(item.expense) > Number(peak.expense) ? item : peak))
    : undefined;

  return (
    <Box className="flex flex-col gap-4">
      <PageHeader
        title="总览看板"
        description="所有统计都只走 v_effective_transactions 视图：已合并组取代表行、中性流水不计入、退款单独归类。"
        badge={
          <Chip
            size="small"
            label={`${overview?.txn_count ?? 0} 笔有效交易`}
            sx={{ background: '#e9eef6', color: '#1B3A6B', border: '1px solid #cfd9e8', fontWeight: 600 }}
          />
        }
        actions={
          <>
            <Button
              size="small"
              startIcon={<RefreshRoundedIcon fontSize="small" />}
              onClick={() => void load()}
              sx={{ color: '#1B3A6B' }}
            >
              刷新
            </Button>
            <Button
              size="small"
              variant="outlined"
              startIcon={<DownloadRoundedIcon fontSize="small" />}
              onClick={() => void downloadTransactionsCsv(filters)}
            >
              按当前筛选导出
            </Button>
          </>
        }
      />

      {/* 区间快选条 */}
      <Box className="surface flex flex-wrap items-center gap-2 px-4 py-3">
        <Typography variant="caption" sx={{ color: 'text.secondary', fontWeight: 600, mr: 0.5 }}>
          统计区间
        </Typography>
        {([
          ['month', '本月'],
          ['quarter', '近三个月'],
          ['year', '今年'],
          ['all', '全部'],
        ] as Array<[RangePreset, string]>).map(([key, label]) => (
          <Button
            key={key}
            size="small"
            variant={preset === key ? 'contained' : 'text'}
            onClick={() => applyPreset(key)}
            sx={
              preset === key
                ? { minWidth: 0, bgcolor: '#1B3A6B', '&:hover': { bgcolor: '#12294f' } }
                : { minWidth: 0 }
            }
          >
            {label}
          </Button>
        ))}
        <Box className="mx-1 h-5 w-px" sx={{ background: '#e7ebf1' }} />
        <TextField
          size="small"
          type="date"
          label="开始日期"
          InputLabelProps={{ shrink: true }}
          value={startDate}
          onChange={(event) => {
            setStartDate(event.target.value);
            setPreset('all');
          }}
          sx={{ width: 168 }}
        />
        <Typography variant="caption" color="text.secondary">至</Typography>
        <TextField
          size="small"
          type="date"
          label="结束日期"
          InputLabelProps={{ shrink: true }}
          value={endDate}
          onChange={(event) => {
            setEndDate(event.target.value);
            setPreset('all');
          }}
          sx={{ width: 168 }}
        />
        <Box className="flex-1" />
        {overview && overview.merged_saved_count > 0 && (
          <Chip
            size="small"
            variant="outlined"
            label={`已合并去重 ${overview.merged_saved_count} 笔`}
            sx={{ borderColor: '#fed7aa', background: '#fffbeb', color: '#b45309', fontWeight: 600 }}
            onClick={() => navigate('/duplicates')}
          />
        )}
      </Box>

      <StatePanel
        loading={loading}
        error={error}
        empty={isEmpty}
        emptyText="当前筛选范围内没有有效交易，请先到「导入中心」导入账单，或在配置中心启用邮箱自动拉取。"
        onRetry={() => void load()}
      >
        {data && overview && (
          <Box className="flex flex-col gap-4">
            <Box className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
              <StatCard
                label="总收入"
                value={`¥ ${overview.total_income}`}
                tone="emerald"
                icon={<SavingsRoundedIcon fontSize="small" />}
                hint={`区间累计 · 含退款归集`}
                accent="#2fae83"
              />
              <StatCard
                label="总支出"
                value={`¥ ${overview.total_expense}`}
                tone="coral"
                icon={<TrendingDownRoundedIcon fontSize="small" />}
                hint={topCategory ? `最大支出类别：${topCategory.category}` : '区间累计'}
              />
              <StatCard
                label="净额"
                value={`¥ ${overview.net_amount}`}
                tone="navy"
                icon={<PaidRoundedIcon fontSize="small" />}
                hint={monthlyPeak ? `支出最高月份：${monthlyPeak.month}` : '收入 − 支出'}
              />
              <StatCard
                label="有效交易笔数"
                value={String(overview.txn_count)}
                tone="slate"
                icon={<ReceiptLongRoundedIcon fontSize="small" />}
                hint={`覆盖 ${data.categories.length} 个分类 · ${data.sources.length} 个渠道`}
                accent="#9fabbb"
              />
            </Box>

            <SectionCard
              title="月度收支趋势"
              description="柱：收入 / 支出；折线：净额。金额以整数分聚合，无浮点误差。"
              action={
                <Chip size="small" variant="outlined" label={`${data.monthly.length} 个月`} />
              }
            >
              {data.monthly.length === 0 ? (
                <Typography variant="body2" color="text.secondary">暂无月度数据</Typography>
              ) : (
                <TrendChart data={data.monthly} />
              )}
            </SectionCard>

            <Box className="grid grid-cols-1 gap-4 xl:grid-cols-2">
              <SectionCard
                title="分类占比"
                description="只统计支出；收入 / 退款 / 还款不计入分母，切片合计 100%。"
              >
                {categoryData.length === 0 ? (
                  <Typography variant="body2" color="text.secondary">暂无分类数据</Typography>
                ) : (
                  <>
                    <DonutChart data={categoryData} onSelect={(name) => drillDown({ categories: [name] })} />
                    <Box className="mt-2 flex flex-wrap gap-1.5">
                      {data.categories.map((item, index) => (
                        <Chip
                          key={item.category}
                          size="small"
                          variant="outlined"
                          label={`${item.category} ${(item.ratio * 100).toFixed(1)}%`}
                          onClick={() => drillDown({ categories: [item.category] })}
                          sx={{
                            borderColor: index === 0 ? '#cfd9e8' : '#e7ebf1',
                            background: index === 0 ? '#e9eef6' : '#fff',
                            color: index === 0 ? '#1B3A6B' : '#475569',
                          }}
                        />
                      ))}
                    </Box>
                  </>
                )}
              </SectionCard>

              <SectionCard title="来源渠道占比" description="点击条形下钻明细；用于核对三家账单是否都已收齐。">
                {sourceData.length === 0 ? (
                  <Typography variant="body2" color="text.secondary">暂无渠道数据</Typography>
                ) : (
                  <RankingBarChart
                    data={sourceData}
                    onSelect={(name) => {
                      const key = Object.keys(SOURCE_LABELS).find((item) => SOURCE_LABELS[item] === name) ?? name;
                      drillDown({ sources: [key] });
                    }}
                  />
                )}
              </SectionCard>
            </Box>

            <SectionCard title="Top 商户" description="按支出金额排序，点击标签下钻到该商户的逐笔明细。">
              {data.merchants.length === 0 ? (
                <Typography variant="body2" color="text.secondary">暂无商户数据</Typography>
              ) : (
                <Box className="grid grid-cols-1 gap-2 sm:grid-cols-2 xl:grid-cols-4">
                  {data.merchants.map((item, index) => (
                    <Box
                      key={item.merchant}
                      onClick={() => drillDown({ keyword: item.merchant })}
                      className="surface-lift flex cursor-pointer items-center gap-3 rounded-xl px-3 py-2.5"
                      sx={{ border: '1px solid #eef2f7', background: '#fdfdff' }}
                    >
                      <Box
                        className="num flex h-7 w-7 shrink-0 items-center justify-center rounded-lg text-[11.5px] font-bold"
                        sx={{
                          background: index < 3 ? '#e9eef6' : '#f1f5f9',
                          color: index < 3 ? '#1B3A6B' : '#64748b',
                        }}
                      >
                        {index + 1}
                      </Box>
                      <Box className="min-w-0 flex-1">
                        <Typography noWrap sx={{ fontSize: 13, fontWeight: 600 }}>{item.merchant}</Typography>
                        <Typography variant="caption" color="text.secondary">
                          {item.count} 笔
                        </Typography>
                      </Box>
                      <Typography className="num" sx={{ fontSize: 13, fontWeight: 700, color: '#475569' }}>
                        ¥{item.amount}
                      </Typography>
                    </Box>
                  ))}
                </Box>
              )}
            </SectionCard>
          </Box>
        )}
      </StatePanel>
    </Box>
  );
}
