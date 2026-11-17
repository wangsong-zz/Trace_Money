/** 共享视觉原语：页面头、卡片、指标块、来源徽标、金额排版。
 *
 * 全站只用这些组件拼版式，避免每个页面各写一套 padding 与色值。
 */

import type { ReactNode } from 'react';
import Box from '@mui/material/Box';
import Typography from '@mui/material/Typography';
import { SOURCE_LABELS } from './Common';

export type Tone = 'indigo' | 'emerald' | 'rose' | 'slate' | 'amber' | 'navy' | 'coral';

const TONE_META: Record<Tone, { tint: string; ink: string; dot: string }> = {
  indigo: { tint: 'tint-indigo', ink: '#1B3A6B', dot: '#1B3A6B' },
  emerald: { tint: 'tint-emerald', ink: '#2a9a72', dot: '#2fae83' },
  rose: { tint: 'tint-rose', ink: '#cf6740', dot: '#ec7a55' },
  slate: { tint: 'tint-slate', ink: '#5c6b80', dot: '#9fabbb' },
  amber: { tint: 'tint-amber', ink: '#b07a24', dot: '#e5a13c' },
  navy: { tint: 'tint-navy', ink: '#1B3A6B', dot: '#1B3A6B' },
  coral: { tint: 'tint-coral', ink: '#ef6a52', dot: '#FF7F6B' },
};

export function PageHeader({
  title,
  description,
  badge,
  actions,
}: {
  title: string;
  description?: ReactNode;
  badge?: ReactNode;
  actions?: ReactNode;
}) {
  return (
    <Box className="mb-5 flex flex-wrap items-end justify-between gap-3">
      <Box className="min-w-0">
        <Box className="flex flex-wrap items-center gap-2">
          <Typography variant="h4" sx={{ letterSpacing: '-0.03em' }}>
            {title}
          </Typography>
          {badge}
        </Box>
        {description && (
          <Typography variant="body2" color="text.secondary" className="mt-1 max-w-[720px]">
            {description}
          </Typography>
        )}
      </Box>
      {actions && <Box className="flex flex-wrap items-center gap-2">{actions}</Box>}
    </Box>
  );
}

export function SectionCard({
  title,
  description,
  action,
  children,
  className = '',
  bodyClassName = '',
  noPadding = false,
}: {
  title?: ReactNode;
  description?: ReactNode;
  action?: ReactNode;
  children: ReactNode;
  className?: string;
  bodyClassName?: string;
  noPadding?: boolean;
}) {
  return (
    <Box className={`surface ${className}`}>
      {(title || action) && (
        <Box className="flex flex-wrap items-start justify-between gap-2 px-5 pt-4">
          <Box className="min-w-0">
            {title && (
              <Typography variant="subtitle1" sx={{ fontWeight: 680, letterSpacing: '-0.01em' }}>
                {title}
              </Typography>
            )}
            {description && (
              <Typography variant="caption" color="text.secondary" component="div" className="mt-0.5">
                {description}
              </Typography>
            )}
          </Box>
          {action && <Box className="flex shrink-0 items-center gap-1.5">{action}</Box>}
        </Box>
      )}
      <Box className={`${noPadding ? '' : 'px-5 pb-5 pt-3'} ${bodyClassName}`}>{children}</Box>
    </Box>
  );
}

export function StatCard({
  label,
  value,
  hint,
  tone = 'slate',
  icon,
  accent,
}: {
  label: string;
  value: string;
  hint?: ReactNode;
  tone?: Tone;
  icon?: ReactNode;
  accent?: string;
}) {
  const meta = TONE_META[tone];
  return (
    <Box className="surface surface-lift relative overflow-hidden p-4">
      <Box
        className="absolute inset-x-0 top-0 h-[3px]"
        sx={{ background: accent ?? meta.dot }}
      />
      <Box className="flex items-start justify-between gap-2">
        <Typography variant="caption" sx={{ color: 'text.secondary', fontWeight: 600, letterSpacing: '0.02em' }}>
          {label}
        </Typography>
        {icon && (
          <Box
            className={`${meta.tint} flex h-8 w-8 shrink-0 items-center justify-center rounded-[10px]`}
            sx={{ color: meta.ink }}
          >
            {icon}
          </Box>
        )}
      </Box>
      <Typography className="num mt-2" sx={{ fontSize: 26, fontWeight: 750, letterSpacing: '-0.03em', color: meta.ink }}>
        {value}
      </Typography>
      {hint && (
        <Typography variant="caption" color="text.secondary" component="div" className="mt-1">
          {hint}
        </Typography>
      )}
    </Box>
  );
}

const SOURCE_TONE: Record<string, string> = {
  wechat: '#07c160',
  alipay: '#1677ff',
  cmb: '#e0001b',
  boc: '#c8102e',
  ocr: '#7c3aed',
  manual: '#64748b',
};

export function SourceBadge({
  source,
  displaySource,
}: {
  source: string;
  displaySource?: string;
}) {
  // 银行侧（boc/cmb）带渠道前缀的镜像按商户名前缀显示为支付宝/微信，不要求已进入重复组；
  // 原始账单来源保留在 hover 提示中，便于追溯，底层数据不改动。
  const shown = displaySource || source;
  const color = SOURCE_TONE[shown] ?? '#64748b';
  return (
    <Box
      component="span"
      className="inline-flex items-center gap-1.5 rounded-md px-2 py-[3px] text-[12px]"
      title={shown !== source ? `原始账单来源：${SOURCE_LABELS[source] ?? source}` : undefined}
      sx={{
        background: '#f8fafc',
        border: '1px solid #e7ecf5',
        color: '#334155',
        whiteSpace: 'nowrap',
        flexShrink: 0,
      }}
    >
      <span className="inline-block h-[6px] w-[6px] rounded-full" style={{ background: color }} />
      {SOURCE_LABELS[shown] ?? shown}
    </Box>
  );
}

export function AmountText({
  amount,
  direction,
  size = 13.5,
}: {
  amount: string | number;
  direction?: string;
  size?: number;
}) {
  const sign = direction === 'income' ? '+' : direction === 'expense' ? '−' : '';
  const color = direction === 'income' ? '#059669'
    : direction === 'expense' ? '#d9572f'
      : '#64748b';
  return (
    <span className="num whitespace-nowrap" style={{ color, fontWeight: 650, fontSize: size }}>
      {sign}¥{amount}
    </span>
  );
}

/** 头部的小统计块，用于卡片右上角的「辅助数字」。 */
export function MiniStat({ label, value }: { label: string; value: ReactNode }) {
  return (
    <Box>
      <Typography variant="caption" color="text.secondary">{label}</Typography>
      <Typography className="num" sx={{ fontSize: 15, fontWeight: 700 }}>{value}</Typography>
    </Box>
  );
}
