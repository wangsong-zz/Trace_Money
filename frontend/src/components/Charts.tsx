/** 图表封装（仅总览看板使用）：单独成模块，避免 Recharts 被共享组件带进首屏。
 *
 * 视觉：细网格 + 渐变柱 + 圆角，坐标轴文字低对比度，让数据本身成为主角。
 */

import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  ComposedChart,
  Line,
  Pie,
  PieChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import type { MonthlyPoint } from '../api';

export const CHART_COLORS: string[] = [
  '#1B3A6B', '#5cc9a0', '#f0b452', '#ec7a55', '#a58ad8',
  '#2f588c', '#9ccf6a', '#f29a5c', '#1B3A6B', '#e68aa8',
];

export interface ChartDatum {
  name: string;
  value: number;
  ratio?: number;
}

type ChartClickEntry = { payload?: { name?: string }; name?: string };

function entryName(entry: unknown): string {
  const item = entry as ChartClickEntry | undefined;
  return item?.payload?.name ?? item?.name ?? '';
}

interface TipItem {
  name?: string | number;
  value?: number | string;
  color?: string;
  dataKey?: string | number;
}

/** 统一的浮层卡片：白底、细边、柔和投影。 */
function ChartTip({
  active, payload, label,
}: { active?: boolean; payload?: TipItem[]; label?: string | number }) {
  if (!active || !payload || payload.length === 0) return null;
  return (
    <div
      style={{
        background: 'rgba(255,255,255,0.98)',
        border: '1px solid #e7ecf5',
        borderRadius: 12,
        boxShadow: '0 18px 40px -22px rgba(15,23,42,0.45)',
        padding: '9px 12px',
        minWidth: 132,
      }}
    >
      {label !== undefined && (
        <div style={{ fontSize: 11.5, color: '#94a3b8', marginBottom: 4 }}>{String(label)}</div>
      )}
      {payload.map((item, index) => (
        <div
          key={`${String(item.dataKey ?? item.name)}-${index}`}
          style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12.5, lineHeight: 1.9 }}
        >
          <span
            style={{
              width: 7, height: 7, borderRadius: 99,
              background: item.color ?? '#1B3A6B', display: 'inline-block',
            }}
          />
          <span style={{ color: '#64748b' }}>{String(item.name ?? '')}</span>
          <span className="num" style={{ marginLeft: 'auto', fontWeight: 650, color: '#0f172a' }}>
            ¥{String(item.value ?? 0)}
          </span>
        </div>
      ))}
    </div>
  );
}

const AXIS = { fontSize: 11, fill: '#94a3b8' } as const;

/** 月度收支趋势（纯色柱 + 净额折线）。 */
export function TrendChart({ data }: { data: MonthlyPoint[] }) {
  const rows = data.map((point) => ({
    month: point.month,
    收入: Number(point.income),
    支出: Number(point.expense),
    净额: Number(point.net),
  }));
  return (
    <ResponsiveContainer width="100%" height={300}>
      <ComposedChart data={rows} margin={{ top: 10, right: 8, left: -12, bottom: 0 }} barGap={6}>
        <CartesianGrid strokeDasharray="4 6" stroke="#eef1f6" vertical={false} />
        <XAxis dataKey="month" tick={AXIS} tickLine={false} axisLine={{ stroke: '#e7ebf1' }} dy={4} />
        <YAxis tick={AXIS} tickLine={false} axisLine={false} width={64} />
        <Tooltip content={<ChartTip />} cursor={{ fill: 'rgba(27,58,107,0.07)' }} />
        <Bar dataKey="收入" fill="#5cc9a0" radius={[6, 6, 0, 0]} maxBarSize={26} />
        <Bar dataKey="支出" fill="#3f6098" radius={[6, 6, 0, 0]} maxBarSize={26} />
        <Line
          type="monotone"
          dataKey="净额"
          stroke="#1B3A6B"
          strokeWidth={2.4}
          dot={{ r: 3, fill: '#fff', stroke: '#1B3A6B', strokeWidth: 2 }}
          activeDot={{ r: 5, fill: '#1B3A6B', stroke: '#fff', strokeWidth: 2 }}
        />
      </ComposedChart>
    </ResponsiveContainer>
  );
}

/** 分类占比环形图；点击扇区下钻到明细。 */
export function DonutChart({
  data, onSelect,
}: { data: ChartDatum[]; onSelect?: (name: string) => void }) {
  const total = data.reduce((sum, item) => sum + item.value, 0);
  return (
    <ResponsiveContainer width="100%" height={300}>
        <PieChart>
          <Pie
            data={data}
            dataKey="value"
            nameKey="name"
            cx="50%"
            cy="50%"
            innerRadius={72}
            outerRadius={104}
            paddingAngle={2.5}
            cornerRadius={5}
            stroke="#fff"
            strokeWidth={2}
            onClick={(entry: unknown) => {
              const name = entryName(entry);
              if (name) onSelect?.(name);
            }}
          >
            {data.map((item, index) => (
              <Cell
                key={item.name}
                fill={CHART_COLORS[index % CHART_COLORS.length]}
                style={{ cursor: onSelect ? 'pointer' : 'default', outline: 'none' }}
              />
            ))}
          </Pie>
          <Tooltip content={<ChartTip />} />
          <text x="50%" y="47%" textAnchor="middle" fill="#94a3b8" fontSize={11}>
            合计支出
          </text>
          <text
            x="50%" y="56%" textAnchor="middle" fill="#0f172a" fontSize={19} fontWeight={750}
          >
            ¥{total >= 10000 ? `${(total / 10000).toFixed(1)}万` : total.toFixed(0)}
          </text>
        </PieChart>
      </ResponsiveContainer>
  );
}

/** 来源渠道 / Top 商户横向条形；点击条形下钻到明细。 */
export function RankingBarChart({
  data, onSelect,
}: { data: ChartDatum[]; onSelect?: (name: string) => void }) {
  const height = Math.max(240, data.length * 42);
  return (
    <ResponsiveContainer width="100%" height={height}>
      <BarChart
        data={data}
        layout="vertical"
        margin={{ top: 4, right: 24, left: 0, bottom: 4 }}
        onClick={(entry: unknown) => {
          const name = entryName(entry);
          if (name) onSelect?.(name);
        }}
      >
        <CartesianGrid strokeDasharray="4 6" stroke="#eef2f9" horizontal={false} />
        <XAxis type="number" tick={AXIS} tickLine={false} axisLine={false} />
        <YAxis
          type="category"
          dataKey="name"
          width={104}
          tick={{ fontSize: 11.5, fill: '#475569' }}
          tickLine={false}
          axisLine={false}
        />
        <Tooltip content={<ChartTip />} cursor={{ fill: 'rgba(27,58,107,0.07)' }} />
        <Bar dataKey="value" radius={[0, 7, 7, 0]} maxBarSize={18}>
          {data.map((item, index) => (
            <Cell
              key={item.name}
              fill={CHART_COLORS[index % CHART_COLORS.length]}
              style={{ cursor: onSelect ? 'pointer' : 'default' }}
            />
          ))}
        </Bar>
      </BarChart>
    </ResponsiveContainer>
  );
}

