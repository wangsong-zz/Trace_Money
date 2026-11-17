/** 五个页面共享组件：四态面板、二次确认、分页、差异高亮。
 *
 * 图表封装已拆到 ./Charts，避免 Recharts 被所有页面的静态 import 带进首屏。
 */

import type { ReactNode } from 'react';
import dayjs from 'dayjs';
import Alert from '@mui/material/Alert';
import Box from '@mui/material/Box';
import Button from '@mui/material/Button';
import Chip from '@mui/material/Chip';
import Dialog from '@mui/material/Dialog';
import DialogActions from '@mui/material/DialogActions';
import DialogContent from '@mui/material/DialogContent';
import DialogContentText from '@mui/material/DialogContentText';
import DialogTitle from '@mui/material/DialogTitle';
import Skeleton from '@mui/material/Skeleton';
import Typography from '@mui/material/Typography';
import InboxOutlinedIcon from '@mui/icons-material/InboxOutlined';

export const SOURCE_LABELS: Record<string, string> = {
  wechat: '微信支付',
  alipay: '支付宝',
  cmb: '招商银行信用卡',
  boc: '中国银行',
  ocr: '截图 OCR',
  manual: '手工录入',
};

export const DIRECTION_LABELS: Record<string, string> = {
  expense: '支出',
  income: '收入',
  neutral: '不计入（转账/还款）',
};

export const GROUP_STATUS_LABELS: Record<string, string> = {
  pending: '待审核',
  merged: '已合并',
  split: '已拆分',
  ignored: '已忽略',
  undone: '已撤销',
};

export const AUDIT_ACTION_LABELS: Record<string, string> = {
  detect: '检测成组',
  merge: '确认合并',
  split: '判定拆分',
  ignore: '暂不处理',
  unignore: '取消忽略',
  undo: '撤销合并',
  revoke_import: '回滚导入',
  edit: '行内编辑',
  delete: '软删除',
};

/** 后端时间统一为带时区的 ISO 串，这里拆成「日期 / 时分」便于表格排版。 */
export function formatStamp(value: string | null | undefined): { date: string; time: string } {
  if (!value) return { date: '—', time: '' };
  const parsed = dayjs(value);
  if (!parsed.isValid()) return { date: value, time: '' };
  return { date: parsed.format('YYYY-MM-DD'), time: parsed.format('HH:mm') };
}

/** 单行紧凑时间文案：2026-11-13 21:07 */
export function formatStampText(value: string | null | undefined): string {
  if (!value) return '—';
  const parsed = dayjs(value);
  return parsed.isValid() ? parsed.format('YYYY-MM-DD HH:mm') : value;
}

// ---------------------------------------------------------------------------
// 四态面板 / 二次确认 / 分页 / 差异高亮
// ---------------------------------------------------------------------------
interface StatePanelProps {
  loading: boolean;
  error: string;
  empty: boolean;
  emptyText?: string;
  onRetry?: () => void;
  children: ReactNode;
}

/** 5 个页面统一四态：加载 / 空 / 错误 / 正常。 */
export function StatePanel({
  loading, error, empty, emptyText = '暂无数据', onRetry, children,
}: StatePanelProps) {
  if (loading) {
    return (
      <Box className="flex flex-col gap-3">
        <Skeleton variant="rounded" height={72} />
        <Skeleton variant="rounded" height={52} />
        <Skeleton variant="rounded" height={52} />
        <Skeleton variant="rounded" height={52} />
        <Skeleton variant="rounded" height={180} />
      </Box>
    );
  }
  if (error) {
    return (
      <Alert
        severity="error"
        action={onRetry ? <Button color="inherit" size="small" onClick={onRetry}>重试</Button> : undefined}
      >
        {error}
      </Alert>
    );
  }
  if (empty) {
    return (
      <Box
        className="flex min-h-[180px] flex-col items-center justify-center gap-2 rounded-2xl p-8 text-center"
        sx={{ border: '1px dashed #dfe6f3', background: '#fcfdff' }}
      >
        <Box className="tint-slate flex h-11 w-11 items-center justify-center rounded-2xl" sx={{ color: '#94a3b8' }}>
          <InboxOutlinedIcon fontSize="small" />
        </Box>
        <Typography sx={{ fontSize: 13.5, fontWeight: 600, color: '#475569' }}>暂无内容</Typography>
        <Typography variant="body2" color="text.secondary" className="max-w-[420px]">
          {emptyText}
        </Typography>
      </Box>
    );
  }
  return <>{children}</>;
}

interface ConfirmDialogProps {
  open: boolean;
  title: string;
  description: ReactNode;
  confirmLabel?: string;
  cancelLabel?: string;
  danger?: boolean;
  busy?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}

/** 删除 / 合并 / 回滚 / 撤销一律走二次确认。 */
export function ConfirmDialog({
  open, title, description, confirmLabel = '确认', cancelLabel = '取消',
  danger = false, busy = false, onConfirm, onCancel,
}: ConfirmDialogProps) {
  return (
    <Dialog open={open} onClose={busy ? undefined : onCancel} maxWidth="sm" fullWidth>
      <DialogTitle sx={{ pt: 3, px: 3 }}>{title}</DialogTitle>
      <DialogContent sx={{ px: 3 }}>
        {typeof description === 'string' ? (
          <DialogContentText component="div" sx={{ fontSize: 13.5 }}>{description}</DialogContentText>
        ) : (
          description
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2.5, gap: 1 }}>
        <Button onClick={onCancel} disabled={busy}>{cancelLabel}</Button>
        <Button
          variant="contained"
          color={danger ? 'error' : 'primary'}
          onClick={onConfirm}
          disabled={busy}
        >
          {busy ? '处理中…' : confirmLabel}
        </Button>
      </DialogActions>
    </Dialog>
  );
}

interface PaginationBarProps {
  page: number;
  size: number;
  total: number;
  onPageChange: (page: number) => void;
}

/** 统一分页条：page / size / total。 */
export function PaginationBar({ page, size, total, onPageChange }: PaginationBarProps) {
  const pages = Math.max(1, Math.ceil(total / Math.max(1, size)));
  const windowStart = Math.max(1, Math.min(page - 2, pages - 4));
  const windowEnd = Math.min(pages, windowStart + 4);
  const numbers: number[] = [];
  for (let index = windowStart; index <= windowEnd; index += 1) numbers.push(index);

  return (
    <Box className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t px-1 pt-3"
      sx={{ borderColor: 'divider' }}>
      <Typography variant="caption" color="text.secondary" className="num">
        共 {total} 条 · 第 {page} / {pages} 页 · 每页 {size} 条
      </Typography>
      <Box className="flex items-center gap-1">
        <Button size="small" variant="text" disabled={page <= 1} onClick={() => onPageChange(1)}>
          首页
        </Button>
        <Button size="small" variant="outlined" disabled={page <= 1} onClick={() => onPageChange(page - 1)}>
          上一页
        </Button>
        {numbers.map((number) => (
          <Button
            key={number}
            size="small"
            variant={number === page ? 'contained' : 'text'}
            sx={{ minWidth: 34, px: 1 }}
            onClick={() => onPageChange(number)}
          >
            {number}
          </Button>
        ))}
        <Button size="small" variant="outlined" disabled={page >= pages} onClick={() => onPageChange(page + 1)}>
          下一页
        </Button>
      </Box>
    </Box>
  );
}

/** 并排详情中不一致字段高亮。 */
export function DiffValue({
  value, highlight = false,
}: { value: string | number | null | undefined; highlight?: boolean }) {
  const text = value === null || value === undefined || value === '' ? '—' : String(value);
  return (
    <Box
      component="span"
      className="num"
      sx={{
        px: 0.8, py: 0.3, borderRadius: 1.2, fontSize: 12.5,
        backgroundColor: highlight ? '#fff7ed' : 'transparent',
        border: highlight ? '1px solid #fed7aa' : '1px solid transparent',
        color: highlight ? '#9a3412' : 'inherit',
        fontWeight: highlight ? 650 : 400,
      }}
    >
      {text}
    </Box>
  );
}

const STATUS_TONE: Record<string, { color: 'success' | 'warning' | 'info' | 'default'; dot: string }> = {
  merged: { color: 'success', dot: '#2fae83' },
  pending: { color: 'warning', dot: '#e5a13c' },
  undone: { color: 'info', dot: '#2f588c' },
  split: { color: 'default', dot: '#94a3b8' },
  ignored: { color: 'default', dot: '#cbd5e1' },
};

export function StatusChip({ value, labels }: { value: string; labels: Record<string, string> }) {
  const tone = STATUS_TONE[value] ?? { color: 'default' as const, dot: '#94a3b8' };
  return (
    <Chip
      size="small"
      label={labels[value] ?? value}
      color={tone.color}
      variant="outlined"
      icon={
        <span
          className="ml-2 inline-block h-[6px] w-[6px] rounded-full"
          style={{ background: tone.dot }}
        />
      }
      sx={{ '& .MuiChip-icon': { ml: 1, mr: -0.5 } }}
    />
  );
}

// 图表封装见 ./Charts.tsx：Recharts 仅随「总览看板」路由按需加载。
