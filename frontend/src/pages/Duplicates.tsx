/** 重复账单审核：组列表 / 并排差异 / 判定理由 / 合并历史 / 一键撤销。 */

import { useCallback, useEffect, useState, type ReactNode } from 'react';
import { useSearchParams } from 'react-router-dom';
import Alert from '@mui/material/Alert';
import Box from '@mui/material/Box';
import Button from '@mui/material/Button';
import Chip from '@mui/material/Chip';
import Tab from '@mui/material/Tab';
import Table from '@mui/material/Table';
import TableBody from '@mui/material/TableBody';
import TableCell from '@mui/material/TableCell';
import TableContainer from '@mui/material/TableContainer';
import TableHead from '@mui/material/TableHead';
import TableRow from '@mui/material/TableRow';
import Tabs from '@mui/material/Tabs';
import Typography from '@mui/material/Typography';
import RefreshRoundedIcon from '@mui/icons-material/RefreshRounded';
import {
  DATA_CHANGED_EVENT,
  GROUP_STATUSES,
  emitDataChanged,
  emitToast,
  getDuplicateGroup,
  ignoreDuplicateGroup,
  listAudits,
  listDuplicateGroups,
  mergeDuplicateGroup,
  scanDuplicates,
  splitDuplicateGroup,
  undoAudit,
  unignoreDuplicateGroup,
  type AuditOut,
  type DuplicateGroupDetail,
  type DuplicateGroupOut,
  type GroupStatus,
  type PageData,
  type TransactionOut,
} from '../api';
import {
  AUDIT_ACTION_LABELS,
  ConfirmDialog,
  DiffValue,
  GROUP_STATUS_LABELS,
  PaginationBar,
  StatePanel,
  StatusChip,
  formatStampText,
} from '../components/Common';
import { AmountText, PageHeader, SectionCard, SourceBadge } from '../components/UI';

const FIELD_ROWS: Array<{ key: keyof TransactionOut; label: string }> = [
  { key: 'id', label: '交易 ID' },
  { key: 'occurred_at', label: '交易时间' },
  { key: 'amount', label: '金额（元）' },
  { key: 'direction', label: '收支方向' },
  { key: 'source', label: '来源渠道' },
  { key: 'merchant', label: '商户' },
  { key: 'title', label: '标题' },
  { key: 'payment_method', label: '支付方式' },
  { key: 'raw_serial_no', label: '原始流水号' },
  { key: 'category', label: '分类' },
  { key: 'note', label: '备注' },
  { key: 'raw_ref', label: '原始行 ID' },
];

type DialogKind = 'merge' | 'split' | 'ignore' | 'unignore' | 'undo' | null;

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/** 相似度分数以「条形 + 数字」呈现，比裸数字更容易感知强弱。 */
function ScoreBadge({ score, strong = false }: { score: number; strong?: boolean }) {
  const percent = Math.round(score * 100);
  const color = score >= 0.9 ? '#2fae83' : score >= 0.8 ? '#1B3A6B' : '#e5a13c';
  return (
    <Box className="flex items-center gap-2">
      <Box
        className="relative overflow-hidden rounded-full"
        sx={{ width: strong ? 64 : 44, height: 5, background: '#eef2f7' }}
      >
        <Box
          sx={{ width: `${percent}%`, height: '100%', borderRadius: 99, background: color, transition: 'width .3s ease' }}
        />
      </Box>
      <Typography className="num" sx={{ fontSize: strong ? 13.5 : 12, fontWeight: 700, color }}>
        {score.toFixed(4)}
      </Typography>
    </Box>
  );
}

export default function Duplicates() {
  const [searchParams] = useSearchParams();
  const [tab, setTab] = useState(0);
  const [statusFilter, setStatusFilter] = useState<GroupStatus | ''>('');
  const [page, setPage] = useState(1);
  const [groups, setGroups] = useState<DuplicateGroupOut[]>([]);
  const [total, setTotal] = useState(0);
  const [pendingCount, setPendingCount] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [detail, setDetail] = useState<DuplicateGroupDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState('');
  const [representativeId, setRepresentativeId] = useState<number | null>(null);

  const [audits, setAudits] = useState<PageData<AuditOut>>({ items: [], total: 0, page: 1, size: 50 });
  const [auditLoading, setAuditLoading] = useState(false);
  const [auditError, setAuditError] = useState('');

  const [dialog, setDialog] = useState<DialogKind>(null);
  const [dialogTarget, setDialogTarget] = useState(0);
  const [busy, setBusy] = useState(false);

  const loadGroups = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const status = tab === 0 ? 'pending' : statusFilter;
      const data = await listDuplicateGroups(status, page, 20);
      setGroups(data.items);
      setTotal(data.total);
      setPendingCount(data.pending_count);
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setLoading(false);
    }
  }, [tab, statusFilter, page]);

  const loadDetail = useCallback(async (id: number) => {
    setDetailLoading(true);
    setDetailError('');
    try {
      const data = await getDuplicateGroup(id);
      setDetail(data);
      setRepresentativeId(data.representative_txn_id ?? data.members[0]?.txn_id ?? null);
    } catch (caught) {
      setDetail(null);
      setDetailError(errorMessage(caught));
    } finally {
      setDetailLoading(false);
    }
  }, []);

  const loadAudits = useCallback(async () => {
    setAuditLoading(true);
    setAuditError('');
    try {
      setAudits(await listAudits(undefined, 1, 50));
    } catch (caught) {
      setAuditError(errorMessage(caught));
    } finally {
      setAuditLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadGroups();
  }, [loadGroups]);

  // 明细页「已合并」标记跳转：/duplicates?group=<id> 直接打开证据链
  useEffect(() => {
    const raw = searchParams.get('group');
    if (!raw) return;
    const groupId = Number(raw);
    if (Number.isFinite(groupId) && groupId > 0) {
      setTab(1);
      setSelectedId(groupId);
      void loadDetail(groupId);
    }
  }, [searchParams, loadDetail]);

  useEffect(() => {
    if (tab === 2) {
      void loadAudits();
    }
  }, [tab, loadAudits]);

  useEffect(() => {
    const handler = () => {
      void loadGroups();
      if (selectedId) void loadDetail(selectedId);
    };
    window.addEventListener(DATA_CHANGED_EVENT, handler);
    return () => window.removeEventListener(DATA_CHANGED_EVENT, handler);
  }, [loadGroups, loadDetail, selectedId]);

  const selectGroup = (id: number) => {
    setSelectedId(id);
    void loadDetail(id);
  };

  const reload = async () => {
    await Promise.all([
      loadGroups(),
      tab === 2 ? loadAudits() : Promise.resolve(),
      selectedId ? loadDetail(selectedId) : Promise.resolve(),
    ]);
    emitDataChanged();
  };

  const runScan = async () => {
    setBusy(true);
    try {
      const result = await scanDuplicates('full');
      emitToast(
        `全量重扫完成：比较 ${result.scanned_pairs} 对，新增 ${result.new_groups} 个疑似组`,
        'success',
      );
      await reload();
    } catch (caught) {
      emitToast(errorMessage(caught), 'error');
    } finally {
      setBusy(false);
    }
  };

  const openDialog = (kind: DialogKind, target: number) => {
    setDialog(kind);
    setDialogTarget(target);
  };

  const dialogContent: { title: string; description: ReactNode; confirmLabel: string; danger: boolean } = (() => {
    switch (dialog) {
      case 'merge':
        return {
          title: '确认合并这组重复账单？',
          description: (
            <Box className="flex flex-col gap-2">
              <Typography variant="body2">
                合并后<strong>统计口径将只计 1 笔</strong>（代表行），组内其余记录不计入看板与明细。
              </Typography>
              <Typography variant="body2">
                <strong>原始行全部保留、绝不物理删除</strong>，可在「合并历史」中一键撤销恢复。
              </Typography>
              <Typography variant="body2" color="text.secondary">
                此操作只修改重复组状态与成员角色，不改动任何交易行。
              </Typography>
            </Box>
          ),
          confirmLabel: '确认合并',
          danger: true,
        };
      case 'split':
        return {
          title: '判定为两笔真实消费？',
          description: '将写入抑制对，之后不再把这两笔提示为疑似重复；交易行不做任何改动。',
          confirmLabel: '确认拆分',
          danger: false,
        };
      case 'ignore':
        return {
          title: '暂不处理该组？',
          description: '组置为「已忽略」并写入抑制对；可随时取消忽略重新审核。',
          confirmLabel: '确认忽略',
          danger: false,
        };
      case 'unignore':
        return {
          title: '取消忽略并重新审核？',
          description: '删除该组的抑制对并回到「待审核」状态。',
          confirmLabel: '取消忽略',
          danger: false,
        };
      case 'undo':
        return {
          title: '一键撤销这次合并？',
          description: '组置为「已撤销」并解除成员关联，统计自动恢复为 N 笔；交易行逐字段保持原样。',
          confirmLabel: '撤销合并',
          danger: true,
        };
      default:
        return { title: '', description: '', confirmLabel: '确认', danger: false };
    }
  })();

  const handleConfirm = async () => {
    if (!dialog) return;
    setBusy(true);
    try {
      switch (dialog) {
        case 'merge':
          await mergeDuplicateGroup(dialogTarget, representativeId, '人工确认合并');
          break;
        case 'split':
          await splitDuplicateGroup(dialogTarget, '判定为两笔真实消费');
          break;
        case 'ignore':
          await ignoreDuplicateGroup(dialogTarget, false, '暂不处理');
          break;
        case 'unignore':
          await unignoreDuplicateGroup(dialogTarget);
          break;
        case 'undo': {
          const result = await undoAudit(dialogTarget);
          emitToast(
            result.verified
              ? `已撤销：恢复 ${result.restored_members} 笔独立记录，逐字段校验通过。该组已解除，如需重新审核请点「全量重扫」`
              : '已撤销，但快照校验未通过，请检查审计详情',
            result.verified ? 'success' : 'warning',
          );
          break;
        }
        default:
          break;
      }
      setDialog(null);
      await reload();
    } catch (caught) {
      emitToast(errorMessage(caught), 'error');
    } finally {
      setBusy(false);
    }
  };

  const members = detail?.members ?? [];

  const detailPane = (
    <Box className="surface p-5">
      <StatePanel
        loading={detailLoading}
        error={detailError}
        empty={!selectedId}
        emptyText="从左侧选择一个疑似重复组，查看并排全字段、判定理由与审计链路。"
        onRetry={() => selectedId && void loadDetail(selectedId)}
      >
        {detail && (
          <Box>
            <Box className="mb-4 flex flex-wrap items-start gap-2">
              <Box className="min-w-0 flex-1">
                <Box className="flex flex-wrap items-center gap-2">
                  <Typography variant="h5">组 #{detail.id}</Typography>
                  <StatusChip value={detail.status} labels={GROUP_STATUS_LABELS} />
                  <Chip size="small" variant="outlined" label={`${detail.member_count} 条成员`} />
                </Box>
                <Box className="mt-2 max-w-[260px]">
                  <ScoreBadge score={detail.score} strong />
                </Box>
              </Box>
              <Box className="flex flex-wrap items-center gap-2">
                {detail.status === 'pending' && (
                  <>
                    <Button size="small" variant="outlined" onClick={() => openDialog('split', detail.id)}>
                      判定拆分
                    </Button>
                    <Button size="small" variant="outlined" onClick={() => openDialog('ignore', detail.id)}>
                      忽略
                    </Button>
                    <Button size="small" variant="contained" onClick={() => openDialog('merge', detail.id)}>
                      确认合并
                    </Button>
                  </>
                )}
                {detail.status === 'ignored' && (
                  <Button size="small" variant="outlined" onClick={() => openDialog('unignore', detail.id)}>
                    取消忽略
                  </Button>
                )}
              </Box>
            </Box>

            <Typography variant="subtitle2" className="mb-1.5">代表行（合并后计入统计的那一笔）</Typography>
            <Box className="mb-4 grid grid-cols-1 gap-2 sm:grid-cols-2">
              {members.map((member) => {
                const active = representativeId === member.txn_id;
                const txn = member.transaction;
                return (
                  <Box
                    key={member.txn_id}
                    onClick={() => setRepresentativeId(member.txn_id)}
                    className="surface-lift cursor-pointer rounded-xl px-3 py-2.5"
                    sx={{
                      border: active ? '1.5px solid #1B3A6B' : '1px solid #eef2f7',
                      background: active ? '#f6f6ff' : '#fff',
                    }}
                  >
                    <Box className="flex items-center justify-between gap-2">
                      <Typography className="num" sx={{ fontSize: 12.5, fontWeight: 700, color: active ? '#1B3A6B' : '#475569' }}>
                        #{member.txn_id}
                        {member.role === 'representative' && (
                          <span className="ml-1.5 text-[10.5px] font-semibold text-slate-400">默认</span>
                        )}
                      </Typography>
                      {active && (
                        <span className="rounded-full bg-sky-600 px-1.5 py-[1px] text-[10px] font-semibold text-white">
                          已选
                        </span>
                      )}
                    </Box>
                    <Box className="mt-1 flex items-center justify-between gap-2">
                      <Typography variant="caption" color="text.secondary" noWrap>
                        {txn?.merchant || txn?.title || '—'}
                      </Typography>
                      {txn && <AmountText amount={txn.amount} direction={txn.direction} size={12.5} />}
                    </Box>
                    {txn && (
                      <Box className="mt-1.5 flex items-center gap-1.5">
                        <SourceBadge source={txn.source} displaySource={txn.source_display} />
                        <Typography className="num" variant="caption" color="text.secondary">
                          {formatStampText(txn.occurred_at)}
                        </Typography>
                      </Box>
                    )}
                  </Box>
                );
              })}
            </Box>

            <Typography variant="subtitle2" className="mb-1.5">判定理由（证据链）</Typography>
            <Box className="mb-4 flex flex-col gap-1.5">
              {detail.reasons.length === 0 && (
                <Typography variant="body2" color="text.secondary">暂无判定理由</Typography>
              )}
              {detail.reasons.map((reason, index) => (
                <Box
                  key={`${reason.key}-${index}`}
                  className="flex items-center gap-2 rounded-lg px-2.5 py-1.5"
                  sx={{ background: '#fafbff', border: '1px solid #f1f4fb' }}
                >
                  <Box className="h-1.5 w-1.5 shrink-0 rounded-full" sx={{ background: '#6b86ac' }} />
                  <Typography sx={{ fontSize: 12.5, fontWeight: 600, color: '#334155', minWidth: 96 }}>
                    {reason.label}
                  </Typography>
                  <Typography variant="caption" color="text.secondary" className="min-w-0 flex-1">
                    {reason.detail}
                  </Typography>
                  <Typography className="num" sx={{ fontSize: 11.5, fontWeight: 700, color: '#1B3A6B' }}>
                    {reason.score.toFixed(3)}
                  </Typography>
                </Box>
              ))}
            </Box>

            <Typography variant="subtitle2" className="mb-2">并排全字段（差异高亮）</Typography>
            <TableContainer sx={{ border: '1px solid #eef2f7', borderRadius: 3 }}>
              <Table size="small">
                <TableHead>
                  <TableRow>
                    <TableCell sx={{ minWidth: 118 }}>字段</TableCell>
                    {members.map((member) => (
                      <TableCell key={member.txn_id} sx={{ minWidth: 190 }}>
                        交易 #{member.txn_id}
                        {representativeId === member.txn_id ? ' · 代表行' : ''}
                      </TableCell>
                    ))}
                  </TableRow>
                </TableHead>
                <TableBody>
                  {FIELD_ROWS.map((field) => {
                    const values = members.map((member) => {
                      const raw = member.transaction?.[field.key];
                      return raw === null || raw === undefined ? '' : String(raw);
                    });
                    const differing = new Set(values).size > 1;
                    return (
                      <TableRow key={field.key}>
                        <TableCell sx={{ fontWeight: 600, color: 'text.secondary', background: '#fcfdff' }}>
                          {field.label}
                        </TableCell>
                        {members.map((member, index) => (
                          <TableCell key={member.txn_id}>
                            <DiffValue value={values[index]} highlight={differing} />
                          </TableCell>
                        ))}
                      </TableRow>
                    );
                  })}
                  <TableRow>
                    <TableCell sx={{ fontWeight: 600, color: 'text.secondary', background: '#fcfdff' }}>
                      原始行载荷
                    </TableCell>
                    {members.map((member) => (
                      <TableCell key={member.txn_id}>
                        <details>
                          <summary style={{ cursor: 'pointer', fontSize: 12, color: '#1B3A6B' }}>查看 raw_payload</summary>
                          <pre style={{ fontSize: 11, whiteSpace: 'pre-wrap', wordBreak: 'break-all' }}>
                            {JSON.stringify(member.raw?.raw_payload ?? {}, null, 2)}
                          </pre>
                        </details>
                      </TableCell>
                    ))}
                  </TableRow>
                </TableBody>
              </Table>
            </TableContainer>

            <Typography variant="subtitle2" className="mb-2 mt-5">该组审计记录</Typography>
            {detail.audits.length === 0 ? (
              <Typography variant="body2" color="text.secondary">暂无审计记录</Typography>
            ) : (
              <Box className="flex flex-col gap-2 pl-1">
                {detail.audits.slice(0, 6).map((audit) => (
                  <Box key={audit.id} className="relative flex gap-2.5 pl-3">
                    <span className="absolute left-0 top-[7px] h-1.5 w-1.5 rounded-full bg-sky-300" />
                    <Typography className="num" variant="caption" sx={{ color: '#94a3b8', minWidth: 118 }}>
                      {formatStampText(audit.created_at)}
                    </Typography>
                    <Typography variant="caption" sx={{ fontWeight: 600, color: '#475569', minWidth: 66 }}>
                      {AUDIT_ACTION_LABELS[audit.action] ?? audit.action}
                    </Typography>
                    <Typography variant="caption" color="text.secondary">
                      {audit.detail}
                    </Typography>
                  </Box>
                ))}
              </Box>
            )}
          </Box>
        )}
      </StatePanel>
    </Box>
  );

  return (
    <Box className="flex flex-col gap-4">
      <PageHeader
        title="重复账单审核"
        description="同日、同店、同额且出自两份不同账单的重复账单自动合并（两边都有精确时刻时还须相差 ≤10 分钟，只有日期的账单跳过时间判定），其余留人工审核；合并只改组状态与成员角色，交易行零写入、可一键撤销。"
        badge={
          <Chip
            size="small"
            label={`待处理 ${pendingCount}`}
            sx={{
              background: pendingCount > 0 ? '#fffbeb' : '#f1f5f9',
              color: pendingCount > 0 ? '#b45309' : '#64748b',
              border: '1px solid #fde68a',
              fontWeight: 600,
            }}
          />
        }
        actions={
          <Button
            size="small" variant="outlined" startIcon={<RefreshRoundedIcon fontSize="small" />}
            disabled={busy} onClick={() => void runScan()}
          >
            全量重扫
          </Button>
        }
      />

      <Box className="surface px-2 pt-1">
        <Tabs value={tab} onChange={(_, value: number) => setTab(value)}>
          <Tab label="待审核" />
          <Tab label="全部组" />
          <Tab label="合并历史 / 撤销" />
        </Tabs>
      </Box>

      {tab === 2 ? (
        <SectionCard
          title="合并历史"
          description="每次合并 / 撤销都会写入审计；撤销会逐字段校验快照是否还原。"
          action={<Chip size="small" variant="outlined" label={`${audits.total} 条记录`} />}
        >
          <StatePanel
            loading={auditLoading}
            error={auditError}
            empty={audits.items.length === 0}
            emptyText="暂无审计记录，完成一次合并后这里会留下完整链路。"
            onRetry={() => void loadAudits()}
          >
            <TableContainer sx={{ border: '1px solid #eef2f7', borderRadius: 3 }}>
              <Table size="small">
                <TableHead>
                  <TableRow>
                    <TableCell>ID</TableCell>
                    <TableCell>动作</TableCell>
                    <TableCell>组</TableCell>
                    <TableCell>成员</TableCell>
                    <TableCell>得分</TableCell>
                    <TableCell>时间</TableCell>
                    <TableCell>说明</TableCell>
                    <TableCell align="right">操作</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {audits.items.map((audit) => (
                    <TableRow key={audit.id} hover>
                      <TableCell className="num">{audit.id}</TableCell>
                      <TableCell>
                        <Chip
                          size="small" variant="outlined"
                          label={AUDIT_ACTION_LABELS[audit.action] ?? audit.action}
                          sx={{
                            borderColor: audit.action === 'merge' ? '#cfd9e8' : audit.action === 'undo' ? '#f6cfc0' : '#e7ebf1',
                            background: audit.action === 'merge' ? '#e9eef6' : audit.action === 'undo' ? '#fdf0e9' : '#fff',
                            color: audit.action === 'merge' ? '#1B3A6B' : audit.action === 'undo' ? '#b4542f' : '#475569',
                          }}
                        />
                      </TableCell>
                      <TableCell className="num">{audit.group_id || '—'}</TableCell>
                      <TableCell className="num">{audit.member_ids.join(', ') || '—'}</TableCell>
                      <TableCell className="num">{audit.score.toFixed(4)}</TableCell>
                      <TableCell className="num" sx={{ whiteSpace: 'nowrap', fontSize: 12 }}>
                        {formatStampText(audit.created_at)}
                      </TableCell>
                      <TableCell sx={{ fontSize: 12.5, color: 'text.secondary' }}>{audit.detail}</TableCell>
                      <TableCell align="right">
                        {audit.action === 'merge' && (
                          <Button size="small" color="error" onClick={() => openDialog('undo', audit.id)}>
                            一键撤销
                          </Button>
                        )}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </TableContainer>
          </StatePanel>
        </SectionCard>
      ) : (
        <Box className="grid grid-cols-1 gap-4 lg:grid-cols-[minmax(300px,0.85fr)_minmax(0,2fr)]">
          <Box className="surface flex flex-col p-4">
            {tab === 1 && (
              <Box className="mb-3 flex flex-wrap gap-1.5">
                <Chip
                  size="small"
                  label="全部"
                  variant={statusFilter === '' ? 'filled' : 'outlined'}
                  onClick={() => { setStatusFilter(''); setPage(1); }}
                  sx={statusFilter === '' ? { background: '#e9eef6', color: '#1B3A6B', border: '1px solid #cfd9e8', fontWeight: 600 } : { color: '#475569' }}
                />
                {GROUP_STATUSES.map((status) => (
                  <Chip
                    key={status}
                    size="small"
                    label={GROUP_STATUS_LABELS[status]}
                    variant={statusFilter === status ? 'filled' : 'outlined'}
                    onClick={() => { setStatusFilter(status); setPage(1); }}
                    sx={statusFilter === status ? { background: '#e9eef6', color: '#1B3A6B', border: '1px solid #cfd9e8', fontWeight: 600 } : { color: '#475569' }}
                  />
                ))}
              </Box>
            )}
            <StatePanel
              loading={loading}
              error={error}
              empty={groups.length === 0}
              emptyText={
                tab === 0
                  ? '当前没有待审核的疑似重复组。重复检测需要同一笔支出出现在两份以上账单里（例如同一笔消费同时记在微信/支付宝和信用卡账单），单一来源的账本不会产生重复组。'
                  : '没有符合条件的重复组'
              }
              onRetry={() => void loadGroups()}
            >
              <Box className="flex flex-col gap-1.5">
                {groups.map((group) => {
                  const active = selectedId === group.id;
                  return (
                    <Box
                      key={group.id}
                      onClick={() => selectGroup(group.id)}
                      className="surface-lift cursor-pointer rounded-xl px-3 py-2.5"
                      sx={{
                        border: active ? '1.5px solid #1B3A6B' : '1px solid #eef2f7',
                        background: active ? '#f6f6ff' : '#fff',
                      }}
                    >
                      <Box className="flex items-center justify-between gap-2">
                        <Typography className="num" sx={{ fontSize: 13, fontWeight: 700, color: active ? '#1B3A6B' : '#1e293b' }}>
                          组 #{group.id}
                        </Typography>
                        <StatusChip value={group.status} labels={GROUP_STATUS_LABELS} />
                      </Box>
                      <Box className="mt-1.5 flex items-center justify-between gap-2">
                        <ScoreBadge score={group.score} />
                        <Typography className="num" variant="caption" color="text.secondary">
                          {group.member_count} 条成员
                        </Typography>
                      </Box>
                    </Box>
                  );
                })}
              </Box>
              <PaginationBar page={page} size={20} total={total} onPageChange={setPage} />
            </StatePanel>
          </Box>
          {detailPane}
        </Box>
      )}

      <Alert severity="info" variant="outlined" sx={{ fontSize: 12 }}>
        判定依据：金额完全相等为硬门槛，叠加 ±3 天时间窗、商户相似度阈值与跨来源加分；
        命中即生成待审核组，最终由你决定合并 / 拆分 / 忽略。
      </Alert>

      <ConfirmDialog
        open={dialog !== null}
        title={dialogContent.title}
        description={dialogContent.description}
        confirmLabel={dialogContent.confirmLabel}
        danger={dialogContent.danger}
        busy={busy}
        onConfirm={() => void handleConfirm()}
        onCancel={() => setDialog(null)}
      />
    </Box>
  );
}
