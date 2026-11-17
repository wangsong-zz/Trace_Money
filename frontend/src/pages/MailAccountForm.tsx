/** 导入邮箱配置表单（从 Settings.tsx 抽出的可复用组件）。

「账户与安全」Tab 与「邮箱与规则」Tab 共用同一份实现，行为完全一致：
6 个服务商预设、IMAP 参数、``type=password`` 授权码、文件夹 Autocomplete + ⟳、
周期 / SSL / 标记已读、[保存][测试连接][立即拉取]、调度状态与拉取日志、四态面板。

增量规则：
* R2① 账号（host / username）变更且授权码留空 ⇒ 内联橙色提示 + 禁用[保存]；
* R2③ 二次确认后 ``DELETE /api/mail/config`` 只清连接凭据；
* R3②③ 读取文件夹前先挡住未保存的连接变更，按 4001/4002/4003 给可操作文案；
* R7 测试连接用**当前表单值**（含选中的文件夹）试连，不落库。

硬约束：授权码绝不明文回显，提交后 / 失败后输入框立即清空；不出现任何掩码。
*/

import { useCallback, useEffect, useState } from 'react';
import Alert from '@mui/material/Alert';
import Autocomplete from '@mui/material/Autocomplete';
import Box from '@mui/material/Box';
import Button from '@mui/material/Button';
import Chip from '@mui/material/Chip';
import Dialog from '@mui/material/Dialog';
import DialogActions from '@mui/material/DialogActions';
import DialogContent from '@mui/material/DialogContent';
import DialogTitle from '@mui/material/DialogTitle';
import FormControlLabel from '@mui/material/FormControlLabel';
import IconButton from '@mui/material/IconButton';
import InputAdornment from '@mui/material/InputAdornment';
import MenuItem from '@mui/material/MenuItem';
import Switch from '@mui/material/Switch';
import Table from '@mui/material/Table';
import TableBody from '@mui/material/TableBody';
import TableCell from '@mui/material/TableCell';
import TableContainer from '@mui/material/TableContainer';
import TableHead from '@mui/material/TableHead';
import TableRow from '@mui/material/TableRow';
import TextField from '@mui/material/TextField';
import Tooltip from '@mui/material/Tooltip';
import Typography from '@mui/material/Typography';
import AddIcon from '@mui/icons-material/Add';
import DeleteIcon from '@mui/icons-material/Delete';
import EditIcon from '@mui/icons-material/Edit';
import RefreshIcon from '@mui/icons-material/Refresh';
import SaveIcon from '@mui/icons-material/Save';
import SearchIcon from '@mui/icons-material/Search';
import SyncIcon from '@mui/icons-material/Sync';
import VisibilityIcon from '@mui/icons-material/Visibility';
import VisibilityOffIcon from '@mui/icons-material/VisibilityOff';
import {
  ERROR_CODES,
  SOURCES,
  clearMailConfig,
  createMailRule,
  deleteMailRule,
  emitDataChanged,
  emitToast,
  getMailConfig,
  getMailScheduler,
  listMailFolders,
  listMailLogs,
  listMailRules,
  pullMail,
  reloadMailScheduler,
  saveMailConfig,
  testMailConnection,
  updateMailRule,
  type MailConfigInput,
  type MailConfigOut,
  type MailFolder,
  type MailLog,
  type MailRule,
  type MailRuleInput,
  type MailSchedulerStatus,
} from '../api';
import {
  ConfirmDialog,
  PaginationBar,
  SOURCE_LABELS,
  StatePanel,
  formatStampText,
} from '../components/Common';
import { SectionCard } from '../components/UI';

/** 把「分钟」翻译成人能一眼看懂的量级：2880 -> 2 天。 */
export const formatInterval = (minutes: number): string => {
  const value = Math.max(1, Math.round(minutes || 0));
  if (value >= 1440 && value % 1440 === 0) return `${value / 1440} 天`;
  if (value >= 60 && value % 60 === 0) return `${value / 60} 小时`;
  return `${value} 分钟`;
};

const EMPTY_MAIL_FORM: MailConfigInput = {
  enabled: false,
  host: '',
  port: 993,
  username: '',
  password: '',
  folder: 'INBOX',
  use_ssl: true,
  mark_as_read: false,
  interval_minutes: 30,
};

const EMPTY_MAIL_RULE: MailRuleInput = {
  name: '',
  sender_pattern: '',
  subject_pattern: '',
  source_hint: null,
  enabled: true,
  priority: 100,
};

interface Notice {
  ok: boolean;
  text: string;
}

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function notifySuccess(message: string): void {
  emitToast(message, 'success');
}

const MAIL_PRESETS: Array<{ name: string; host: string; port: number; note: string }> = [
  { name: 'QQ 邮箱', host: 'imap.qq.com', port: 993, note: '设置 → 账户 → 开启 IMAP，生成授权码' },
  { name: '163 邮箱', host: 'imap.163.com', port: 993, note: '设置 → POP3/SMTP/IMAP → 开启 IMAP' },
  { name: '126 邮箱', host: 'imap.126.com', port: 993, note: '同 163，需开启 IMAP 服务' },
  { name: 'Gmail', host: 'imap.gmail.com', port: 993, note: '需开启两步验证并生成应用专用密码' },
  { name: 'Outlook', host: 'outlook.office365.com', port: 993, note: '账户 → 安全 → 应用密码' },
  { name: '阿里云邮箱', host: 'imap.aliyun.com', port: 993, note: '设置 → 客户端设置 → 开启 IMAP' },
];

function folderHint(code: number): string {
  if (code === ERROR_CODES.MAIL_CONFIG_MISSING) {
    return '请先保存并启用邮箱配置（授权码已加密保存），再读取文件夹';
  }
  if (code === ERROR_CODES.MAIL_TIMEOUT) {
    return '连接超时，请检查网络与 IMAP 服务器后重试';
  }
  if (code === ERROR_CODES.MAIL_CONNECTION_FAILED) {
    return '连接失败，请检查服务器 / 账号 / 授权码后重试';
  }
  return '请检查邮箱配置后重试';
}

export default function MailAccountForm() {
  const [config, setConfig] = useState<MailConfigOut | null>(null);
  const [form, setForm] = useState<MailConfigInput>(EMPTY_MAIL_FORM);
  const [showPassword, setShowPassword] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testNotice, setTestNotice] = useState<Notice | null>(null);
  const [pulling, setPulling] = useState(false);
  const [pullNotice, setPullNotice] = useState<Notice | null>(null);
  const [rules, setRules] = useState<MailRule[]>([]);
  const [rulesError, setRulesError] = useState('');
  const [ruleDialogOpen, setRuleDialogOpen] = useState(false);
  const [editingRule, setEditingRule] = useState<MailRule | null>(null);
  const [ruleForm, setRuleForm] = useState<MailRuleInput>(EMPTY_MAIL_RULE);
  const [ruleSaving, setRuleSaving] = useState(false);
  const [deleteRuleTarget, setDeleteRuleTarget] = useState<MailRule | null>(null);
  const [logs, setLogs] = useState<MailLog[]>([]);
  const [logsTotal, setLogsTotal] = useState(0);
  const [logsPage, setLogsPage] = useState(1);
  const [logsLoading, setLogsLoading] = useState(false);
  const [logsError, setLogsError] = useState('');
  const [folders, setFolders] = useState<MailFolder[]>([]);
  const [foldersLoading, setFoldersLoading] = useState(false);
  const [foldersNotice, setFoldersNotice] = useState<Notice | null>(null);
  const [scheduler, setScheduler] = useState<MailSchedulerStatus | null>(null);
  const [schedulerNotice, setSchedulerNotice] = useState('');
  const [reloading, setReloading] = useState(false);
  const [clearOpen, setClearOpen] = useState(false);
  const [clearing, setClearing] = useState(false);

  /** 账号变更且授权码留空：前端先挡一次（后端 save_config 再兜底一次）。 */
  const accountChanged = Boolean(
    config && (
      form.host.trim() !== config.host || form.username.trim() !== config.username
    ),
  );
  const accountBlocked = accountChanged && form.password === '' && Boolean(config?.secret_configured);

  /** 读取文件夹前：连接参数或授权码存在未保存变更时不发请求，避免裸 4002。 */
  const hasUnsavedConnectionChanges = useCallback((): boolean => {
    if (!config) return false;
    return (
      form.host.trim() !== config.host ||
      form.username.trim() !== config.username ||
      form.password !== ''
    );
  }, [config, form.host, form.username, form.password]);

  const loadFolders = useCallback(async () => {
    if (hasUnsavedConnectionChanges()) {
      setFoldersNotice({ ok: false, text: '请先保存新邮箱配置，再读取文件夹' });
      return;
    }
    setFoldersNotice(null);
    setFoldersLoading(true);
    try {
      const outcome = await listMailFolders();
      const items = outcome.data ?? [];
      // INBOX 置顶，其次把当前选中的文件夹标出来；freeSolo 仍允许手输中文名。
      const ordered = [...items].sort((left, right) => {
        if (left.name === 'INBOX') return -1;
        if (right.name === 'INBOX') return 1;
        return Number(right.current) - Number(left.current)
          || left.name.localeCompare(right.name);
      });
      setFolders(ordered);
      if (outcome.code === 0) {
        const text = `已读取 ${items.length} 个文件夹`;
        setFoldersNotice({ ok: true, text });
        emitToast(text, 'success');
      } else {
        const text = `文件夹读取失败（错误码 ${outcome.code}）：${folderHint(outcome.code)}`;
        setFoldersNotice({ ok: false, text });
        emitToast(text, 'error');
      }
    } catch (caught) {
      const text = `文件夹读取失败：${errorText(caught)}`;
      setFoldersNotice({ ok: false, text });
      emitToast(text, 'error');
    } finally {
      setFoldersLoading(false);
    }
  }, [hasUnsavedConnectionChanges]);

  const loadLogs = useCallback(async (page = 1) => {
    setLogsLoading(true);
    setLogsError('');
    try {
      const data = await listMailLogs(page, 20);
      setLogs(data.items);
      setLogsTotal(data.total);
      setLogsPage(data.page);
    } catch (caught) {
      setLogsError(`拉取日志加载失败：${errorText(caught)}`);
    } finally {
      setLogsLoading(false);
    }
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    setRulesError('');
    try {
      const [cfg, ruleList, sched] = await Promise.all([
        getMailConfig(),
        listMailRules(),
        getMailScheduler(),
      ]);
      setConfig(cfg);
      setForm({
        enabled: cfg.enabled,
        host: cfg.host,
        port: cfg.port,
        username: cfg.username,
        password: '',
        folder: cfg.folder,
        use_ssl: cfg.use_ssl,
        mark_as_read: cfg.mark_as_read,
        interval_minutes: cfg.interval_minutes,
      });
      setShowPassword(false);
      setRules(ruleList);
      setScheduler(sched);
      await loadLogs(1);
    } catch (caught) {
      setError(`邮箱配置加载失败：${errorText(caught)}`);
    } finally {
      setLoading(false);
    }
  }, [loadLogs]);

  useEffect(() => {
    void load();
  }, [load]);

  const setField = <K extends keyof MailConfigInput>(key: K, value: MailConfigInput[K]): void => {
    setForm((previous) => ({ ...previous, [key]: value }));
  };

  const clearPassword = (): void => {
    setForm((previous) => ({ ...previous, password: '' }));
    setShowPassword(false);
  };

  const doSaveConfig = async () => {
    if (accountBlocked) return;
    setSaving(true);
    try {
      const saved = await saveMailConfig(form);
      setConfig(saved);
      // 保存成功后立刻清空授权码输入框，界面绝不留明文。
      clearPassword();
      setFoldersNotice(null);
      const sched = await getMailScheduler();
      setScheduler(sched);
      notifySuccess(
        accountChanged
          ? '邮箱配置已保存，可点 ⟳ 读取新邮箱文件夹'
          : '邮箱配置已保存（授权码不回显，输入框已清空）',
      );
    } catch (caught) {
      clearPassword();
      emitToast(`保存失败：${errorText(caught)}`, 'error');
    } finally {
      setSaving(false);
    }
  };

  const doTestConnection = async () => {
    setTesting(true);
    setTestNotice(null);
    try {
      // R7：用当前表单值（含选中文件夹）试连，服务端不落库、不写 mail_config。
      const envelope = await testMailConnection({
        host: form.host,
        port: form.port,
        username: form.username,
        password: form.password,
        folder: form.folder,
        use_ssl: form.use_ssl,
      });
      const detail = envelope.data?.message || envelope.message;
      const ok = envelope.code === 0 && Boolean(envelope.data?.success);
      setTestNotice({
        ok,
        text: ok
          ? `连接成功（错误码 ${envelope.code}）：${detail}`
          : `连接失败（错误码 ${envelope.code}）：${detail}`,
      });
      emitToast(ok ? 'IMAP 连接测试成功' : `IMAP 连接失败：${detail}`, ok ? 'success' : 'error');
    } catch (caught) {
      const text = `连接测试异常：${errorText(caught)}`;
      setTestNotice({ ok: false, text });
      emitToast(text, 'error');
    } finally {
      clearPassword();
      setTesting(false);
    }
  };

  const doPull = async () => {
    setPulling(true);
    setPullNotice(null);
    try {
      const envelope = await pullMail('manual');
      const data = envelope.data;
      if (envelope.code === 0 && data) {
        const text = `拉取完成：发现附件 ${data.files_found} 个，成功入库 ${data.files_imported} 个文件，`
          + `关联导入批次 ${data.import_ids.length} 个。${data.message}`;
        setPullNotice({ ok: true, text });
        notifySuccess(`邮箱拉取入库 ${data.files_imported} 条`);
        emitDataChanged();
        await loadLogs(1);
      } else {
        const text = `拉取失败（错误码 ${envelope.code}）：${envelope.message || data?.message || '未知原因'}`;
        setPullNotice({ ok: false, text });
        emitToast(text, 'error');
        await loadLogs(1);
      }
    } catch (caught) {
      const text = `拉取异常：${errorText(caught)}`;
      setPullNotice({ ok: false, text });
      emitToast(text, 'error');
    } finally {
      setPulling(false);
    }
  };

  const doClearConfig = async () => {
    setClearOpen(false);
    setClearing(true);
    try {
      const cleared = await clearMailConfig();
      setConfig(cleared);
      setForm({
        ...EMPTY_MAIL_FORM,
        port: cleared.port,
        use_ssl: cleared.use_ssl,
        mark_as_read: cleared.mark_as_read,
        interval_minutes: cleared.interval_minutes,
      });
      clearPassword();
      setFolders([]);
      setFoldersNotice(null);
      setTestNotice(null);
      setScheduler(await getMailScheduler());
      notifySuccess('连接凭据已清空；邮件规则、拉取日志与账单数据均保留');
    } catch (caught) {
      emitToast(`清空失败：${errorText(caught)}`, 'error');
    } finally {
      setClearing(false);
    }
  };

  const openRuleDialog = (rule: MailRule | null) => {
    setEditingRule(rule);
    setRuleForm(rule ? {
      name: rule.name,
      sender_pattern: rule.sender_pattern,
      subject_pattern: rule.subject_pattern,
      source_hint: rule.source_hint,
      enabled: rule.enabled,
      priority: rule.priority,
    } : EMPTY_MAIL_RULE);
    setRuleDialogOpen(true);
  };

  const doSaveRule = async () => {
    if (!ruleForm.sender_pattern.trim() && !ruleForm.subject_pattern.trim()) {
      emitToast('发件人匹配串与主题匹配串至少填写一个', 'warning');
      return;
    }
    setRuleSaving(true);
    try {
      const payload: MailRuleInput = {
        ...ruleForm,
        source_hint: ruleForm.source_hint || null,
      };
      if (editingRule) {
        await updateMailRule(editingRule.id, payload);
      } else {
        await createMailRule(payload);
      }
      setRules(await listMailRules());
      setRuleDialogOpen(false);
      notifySuccess(editingRule ? '邮件规则已更新' : '邮件规则已新增');
    } catch (caught) {
      emitToast(`规则保存失败：${errorText(caught)}`, 'error');
    } finally {
      setRuleSaving(false);
    }
  };

  const doDeleteRule = async () => {
    const target = deleteRuleTarget;
    setDeleteRuleTarget(null);
    if (!target) return;
    try {
      await deleteMailRule(target.id);
      setRules(await listMailRules());
      notifySuccess(`已删除邮件规则 ${target.id}`);
    } catch (caught) {
      emitToast(`删除失败：${errorText(caught)}`, 'error');
    }
  };

  const doReloadScheduler = async () => {
    setReloading(true);
    setSchedulerNotice('');
    try {
      const envelope = await reloadMailScheduler();
      const state = envelope.data;
      setScheduler(await getMailScheduler());
      const text = envelope.code === 0
        ? `调度已重载：每 ${state?.interval_minutes ?? '-'} 分钟，注册状态 ${state?.registered ? '已注册' : '未注册'}`
        : `调度未注册（错误码 ${envelope.code}）：${envelope.message}${state?.reason ? ` · ${state.reason}` : ''}`;
      setSchedulerNotice(text);
      emitToast(text, envelope.code === 0 ? 'success' : 'warning');
    } catch (caught) {
      const text = `调度重载异常：${errorText(caught)}`;
      setSchedulerNotice(text);
      emitToast(text, 'error');
    } finally {
      setReloading(false);
    }
  };

  const activePreset = MAIL_PRESETS.find((item) => item.host === form.host);
  const autoPullEnabled = form.enabled && Boolean(config?.secret_configured);

  return (
    <StatePanel
      loading={loading} error={error}
      empty={!loading && !error && config === null}
      emptyText="邮箱配置为空，请重试加载。"
      onRetry={() => void load()}
    >
      <Box className="flex flex-col gap-4">
        {/* 状态总览 + 主操作 */}
        <Box className="surface flex flex-wrap items-center gap-3 px-4 py-3">
          <Box className="flex items-center gap-2">
            <span
              className="inline-block h-2 w-2 rounded-full"
              style={{
                background: autoPullEnabled ? '#2fae83' : '#cbd5e1',
                boxShadow: autoPullEnabled ? '0 0 0 3px rgba(16,185,129,0.16)' : 'none',
              }}
            />
            <Box>
              <Typography sx={{ fontSize: 13, fontWeight: 680 }}>
                邮箱自动拉取：{autoPullEnabled ? '已启用' : '未启用'}
              </Typography>
              <Typography variant="caption" color="text.secondary">
                {form.username || '尚未填写邮箱账号'}
                {config?.last_pull_at ? ` · 上次拉取 ${formatStampText(config.last_pull_at)}` : ''}
              </Typography>
            </Box>
          </Box>
          <Box className="flex flex-wrap items-center gap-1.5">
            <Chip
              size="small" variant="outlined"
              color={config?.secret_configured ? 'success' : 'default'}
              label={config?.secret_configured ? '授权码已加密保存' : '未配置授权码'}
            />
            <Chip size="small" variant="outlined" label={`周期 ${formatInterval(form.interval_minutes)}`} />
            <Chip
              size="small" variant="outlined"
              color={scheduler?.registered ? 'success' : 'default'}
              label={scheduler?.registered ? '定时调度已注册' : '定时调度未注册'}
            />
          </Box>
          <Box className="flex-1" />
          <Box className="flex flex-wrap items-center gap-2">
            <Button
              variant="contained" size="small" startIcon={<SaveIcon fontSize="small" />}
              disabled={saving || accountBlocked} onClick={() => void doSaveConfig()}
            >
              {saving ? '保存中…' : '保存配置'}
            </Button>
            <Button
              variant="outlined" size="small" startIcon={<SearchIcon fontSize="small" />}
              disabled={testing} onClick={() => void doTestConnection()}
            >
              {testing ? '测试中…' : '测试连接'}
            </Button>
            <Button
              variant="outlined" size="small" startIcon={<SyncIcon fontSize="small" />}
              disabled={pulling} onClick={() => void doPull()}
            >
              {pulling ? '拉取中…' : '立即拉取'}
            </Button>
            <Button
              size="small" color="error" variant="text"
              disabled={clearing} onClick={() => setClearOpen(true)}
            >
              {clearing ? '清空中…' : '清空配置'}
            </Button>
          </Box>
        </Box>

        {accountBlocked && (
          <Alert severity="warning" sx={{ fontSize: 12.5 }}>
            邮箱账号已变更，请填写新的 IMAP 授权码后再保存（旧账号的授权码不会被复用）。
          </Alert>
        )}
        {(testNotice || pullNotice || foldersNotice) && (
          <Box className="flex flex-col gap-2">
            {testNotice && <Alert severity={testNotice.ok ? 'success' : 'error'}>{testNotice.text}</Alert>}
            {pullNotice && <Alert severity={pullNotice.ok ? 'success' : 'error'}>{pullNotice.text}</Alert>}
            {foldersNotice && <Alert severity={foldersNotice.ok ? 'success' : 'warning'}>{foldersNotice.text}</Alert>}
          </Box>
        )}

        <Box className="grid grid-cols-1 gap-4 xl:grid-cols-[minmax(0,1.35fr)_minmax(300px,0.85fr)]">
          <SectionCard
            title="IMAP 连接参数"
            description="先点服务商快速填充服务器，再填入邮箱账号与授权码；授权码不是登录密码。"
            action={
              <FormControlLabel
                sx={{ mr: 0 }}
                control={<Switch checked={form.enabled} onChange={(event) => setField('enabled', event.target.checked)} />}
                label={<Typography sx={{ fontSize: 12.5, fontWeight: 600 }}>启用自动拉取</Typography>}
              />
            }
          >
            <Box className="mb-3 flex flex-wrap gap-1.5">
              {MAIL_PRESETS.map((preset) => {
                const active = activePreset?.host === preset.host;
                return (
                  <Chip
                    key={preset.host}
                    size="small"
                    label={preset.name}
                    variant={active ? 'filled' : 'outlined'}
                    onClick={() => {
                      setField('host', preset.host);
                      setField('port', preset.port);
                      setField('use_ssl', true);
                    }}
                    sx={
                      active
                        ? { background: '#e9eef6', color: '#1B3A6B', border: '1px solid #cfd9e8', fontWeight: 600 }
                        : { color: '#475569' }
                    }
                  />
                );
              })}
            </Box>
            {activePreset && (
              <Typography variant="caption" color="text.secondary" className="mb-3 block">
                {activePreset.name} 提示：{activePreset.note}
              </Typography>
            )}

            <Box className="grid grid-cols-1 gap-x-3 gap-y-4 sm:grid-cols-2">
              <TextField
                size="small" label="IMAP 服务器" value={form.host}
                onChange={(event) => setField('host', event.target.value)}
                placeholder="imap.qq.com / imap.163.com"
              />
              <TextField
                size="small" label="端口" type="number" value={form.port}
                onChange={(event) => setField('port', Number(event.target.value))}
              />
              <TextField
                size="small" label="邮箱账号" value={form.username}
                onChange={(event) => setField('username', event.target.value)}
                placeholder="you@qq.com"
              />
              <TextField
                size="small" label="IMAP 授权码" type={showPassword ? 'text' : 'password'}
                value={form.password}
                onChange={(event) => setField('password', event.target.value)}
                placeholder="留空 = 沿用已保存的授权码"
                helperText={
                  accountBlocked
                    ? '账号已变更，必须填写新的授权码'
                    : config?.secret_configured ? '已保存授权码（不回显）' : '尚未配置授权码'
                }
                InputProps={{
                  endAdornment: (
                    <InputAdornment position="end">
                      <IconButton
                        size="small" aria-label={showPassword ? '隐藏授权码' : '显示授权码'}
                        onClick={() => setShowPassword((previous) => !previous)}
                      >
                        {showPassword
                          ? <VisibilityOffIcon sx={{ fontSize: 16 }} />
                          : <VisibilityIcon sx={{ fontSize: 16 }} />}
                      </IconButton>
                    </InputAdornment>
                  ),
                }}
              />
              <Autocomplete
                size="small"
                freeSolo
                options={folders.map((item) => item.name)}
                value={form.folder}
                loading={foldersLoading}
                onChange={(_, value) => setField('folder', (value as string) ?? '')}
                onInputChange={(_, value) => setField('folder', value)}
                renderInput={(params) => (
                  <TextField
                    {...params}
                    label="邮件文件夹"
                    placeholder="INBOX"
                    helperText="点右侧 ⟳ 可读取邮箱文件夹；也可直接输入，中文名会自动编码"
                    InputProps={{
                      ...params.InputProps,
                      endAdornment: (
                        <>
                          <Tooltip title="读取邮箱里的文件夹列表（需先保存配置）">
                            <IconButton
                              size="small"
                              disabled={foldersLoading}
                              onClick={() => void loadFolders()}
                              sx={{ mr: 0.5 }}
                            >
                              <RefreshIcon sx={{ fontSize: 16 }} />
                            </IconButton>
                          </Tooltip>
                          {params.InputProps.endAdornment}
                        </>
                      ),
                    }}
                  />
                )}
              />
              <TextField
                size="small" label="拉取周期（分钟）" type="number" value={form.interval_minutes}
                onChange={(event) => setField('interval_minutes', Number(event.target.value))}
                placeholder="2880"
                helperText={`当前 ≈ ${formatInterval(form.interval_minutes)}（1440 = 1 天，2880 = 2 天）`}
              />
            </Box>
            <Box className="mt-3 flex flex-wrap items-center gap-4">
              <FormControlLabel
                control={<Switch checked={form.use_ssl} onChange={(event) => setField('use_ssl', event.target.checked)} />}
                label="使用 SSL"
              />
              <FormControlLabel
                control={<Switch checked={form.mark_as_read} onChange={(event) => setField('mark_as_read', event.target.checked)} />}
                label="标记已读（不建议）"
              />
            </Box>
            <Typography variant="caption" color="text.secondary" className="mt-2 block">
              测试连接使用当前表单值（含选中的文件夹），不会写入配置；提交后授权码输入框会立即清空。
            </Typography>
          </SectionCard>

          <Box className="flex flex-col gap-4">
            <SectionCard title="调度状态" description="保存配置会自动重载调度；未启用或缺少授权码时不会注册作业。">
              <Box className="flex flex-wrap gap-1.5">
                <Chip size="small" variant="outlined" color={scheduler?.enabled ? 'success' : 'default'}
                  label={`配置启用：${scheduler?.enabled ? '是' : '否'}`} />
                <Chip size="small" variant="outlined" color={scheduler?.scheduler_allowed ? 'success' : 'default'}
                  label={`调度允许：${scheduler?.scheduler_allowed ? '是' : '否'}`} />
                <Chip size="small" variant="outlined" label={`周期：${formatInterval(scheduler?.interval_minutes ?? 30)}`} />
                <Chip size="small" variant="outlined" color={scheduler?.apscheduler_available ? 'success' : 'warning'}
                  label={`APScheduler：${scheduler?.apscheduler_available ? '可用' : '缺失'}`} />
                <Chip size="small" variant="outlined"
                  label={`下次自动执行：${scheduler?.next_run_at ? formatStampText(scheduler.next_run_at) : '—'}`} />
              </Box>
              <Box className="mt-3 flex items-center gap-2">
                <Button size="small" variant="outlined" startIcon={<RefreshIcon fontSize="small" />}
                  disabled={reloading} onClick={() => void doReloadScheduler()}>
                  {reloading ? '重载中…' : '重载调度'}
                </Button>
                <Tooltip title="仅当配置已启用且授权码完整时才会注册定时任务；未满足条件时返回 4002，属预期状态">
                  <Typography
                    variant="caption"
                    sx={{ color: '#94a3b8', cursor: 'help', borderBottom: '1px dashed #cbd5e1' }}
                  >
                    关于 4002
                  </Typography>
                </Tooltip>
              </Box>
              {schedulerNotice && <Alert severity="info" className="mt-3">{schedulerNotice}</Alert>}
            </SectionCard>

            <SectionCard title="安全说明">
              <Box className="flex flex-col gap-2.5">
                {[
                  ['授权码加密', '以 Fernet 密文存于本机 SQLite，接口只返回「是否已配置」。'],
                  ['只读抓取', '使用 BODY.PEEK，默认不改变已读状态、不删除任何邮件。'],
                  ['UID 幂等', '同一封邮件按 UID 跳过，重复拉取不会重复入账。'],
                  ['附件幂等', '同一附件按文件哈希去重（错误码 2003）。'],
                  ['清空范围', '清空配置只移除连接凭据，规则、拉取日志与账单数据全部保留。'],
                ].map(([title, desc]) => (
                  <Box key={title} className="flex gap-2">
                    <span className="mt-[7px] h-1.5 w-1.5 shrink-0 rounded-full bg-emerald-400" />
                    <Box>
                      <Typography sx={{ fontSize: 12.5, fontWeight: 650, color: '#334155' }}>{title}</Typography>
                      <Typography variant="caption" color="text.secondary">{desc}</Typography>
                    </Box>
                  </Box>
                ))}
              </Box>
            </SectionCard>
          </Box>
        </Box>

        <SectionCard
          title="邮件筛选规则"
          description="匹配串支持子串与通配符，大小写不敏感；按优先级升序匹配，命中后按 source_hint 决定解析器。"
          action={
            <Button size="small" startIcon={<AddIcon fontSize="small" />} onClick={() => openRuleDialog(null)}>
              新增规则
            </Button>
          }
        >
          <StatePanel
            loading={false} error={rulesError} empty={rules.length === 0}
            emptyText="暂无邮件筛选规则。未配置规则时，所有附件都按自动识别处理。"
          >
            <TableContainer sx={{ border: '1px solid #eef2f7', borderRadius: 3 }}>
              <Table size="small">
                <TableHead>
                  <TableRow>
                    <TableCell>名称</TableCell><TableCell>发件人匹配</TableCell>
                    <TableCell>主题匹配</TableCell><TableCell>来源提示</TableCell>
                    <TableCell align="right">优先级</TableCell><TableCell>启用</TableCell>
                    <TableCell>操作</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {rules.map((rule) => (
                    <TableRow key={rule.id} hover>
                      <TableCell sx={{ fontWeight: 600 }}>{rule.name || `规则 ${rule.id}`}</TableCell>
                      <TableCell className="num" sx={{ fontSize: 12.5 }}>{rule.sender_pattern || '—'}</TableCell>
                      <TableCell sx={{ fontSize: 12.5 }}>{rule.subject_pattern || '—'}</TableCell>
                      <TableCell>{rule.source_hint ? (SOURCE_LABELS[rule.source_hint] ?? rule.source_hint) : '自动识别'}</TableCell>
                      <TableCell align="right" className="num">{rule.priority}</TableCell>
                      <TableCell>
                        <Chip size="small" variant="outlined" color={rule.enabled ? 'success' : 'default'} label={rule.enabled ? '启用' : '停用'} />
                      </TableCell>
                      <TableCell>
                        <Box className="flex gap-1">
                          <Button size="small" startIcon={<EditIcon fontSize="small" />} onClick={() => openRuleDialog(rule)}>编辑</Button>
                          <Button size="small" color="error" startIcon={<DeleteIcon fontSize="small" />} onClick={() => setDeleteRuleTarget(rule)}>删除</Button>
                        </Box>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </TableContainer>
          </StatePanel>
        </SectionCard>

        <SectionCard
          title="拉取日志"
          description="每条记录对应一次 IMAP 拉取批次，便于核对扫描量与入库量。"
          action={<Button size="small" startIcon={<RefreshIcon fontSize="small" />} onClick={() => void loadLogs(logsPage)}>刷新</Button>}
        >
          <StatePanel
            loading={logsLoading} error={logsError} empty={logs.length === 0}
            emptyText="暂无拉取记录，点击「立即拉取」或等待定时任务执行。"
            onRetry={() => void loadLogs(logsPage)}
          >
            <TableContainer sx={{ border: '1px solid #eef2f7', borderRadius: 3 }}>
              <Table size="small">
                <TableHead>
                  <TableRow>
                    <TableCell>批次</TableCell><TableCell>开始时间</TableCell><TableCell>状态</TableCell>
                    <TableCell align="right">扫描邮件</TableCell><TableCell align="right">发现附件</TableCell>
                    <TableCell align="right">入库文件</TableCell><TableCell>说明</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {logs.map((log) => (
                    <TableRow key={log.id} hover>
                      <TableCell className="num">{log.id}</TableCell>
                      <TableCell className="num" sx={{ fontSize: 12, whiteSpace: 'nowrap' }}>{log.started_at}</TableCell>
                      <TableCell><Chip size="small" variant="outlined" label={log.status} color={log.status === 'success' ? 'success' : log.status === 'failed' ? 'error' : 'warning'} /></TableCell>
                      <TableCell align="right" className="num">{log.mails_scanned}</TableCell>
                      <TableCell align="right" className="num">{log.files_found}</TableCell>
                      <TableCell align="right" className="num">{log.files_imported}</TableCell>
                      <TableCell sx={{ fontSize: 12.5, color: 'text.secondary' }}>{log.message || '—'}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </TableContainer>
            <PaginationBar page={logsPage} size={20} total={logsTotal} onPageChange={(page) => void loadLogs(page)} />
          </StatePanel>
        </SectionCard>
      </Box>

      <Dialog open={ruleDialogOpen} onClose={() => setRuleDialogOpen(false)} maxWidth="sm" fullWidth>
        <DialogTitle>{editingRule ? '编辑邮件规则' : '新增邮件规则'}</DialogTitle>
        <DialogContent>
          <Box className="mt-1 flex flex-col gap-3">
            <TextField size="small" label="规则名称" value={ruleForm.name} onChange={(event) => setRuleForm({ ...ruleForm, name: event.target.value })} />
            <TextField size="small" label="发件人匹配串" value={ruleForm.sender_pattern} onChange={(event) => setRuleForm({ ...ruleForm, sender_pattern: event.target.value })} placeholder="如 wechat / 10000@qq.com" />
            <TextField size="small" label="主题匹配串" value={ruleForm.subject_pattern} onChange={(event) => setRuleForm({ ...ruleForm, subject_pattern: event.target.value })} placeholder="如 微信支付账单 / 信用卡对账单" />
            <TextField
              select size="small" label="来源提示（可选）"
              value={ruleForm.source_hint ?? ''}
              onChange={(event) => setRuleForm({ ...ruleForm, source_hint: event.target.value || null })}
            >
              <MenuItem value="">自动识别</MenuItem>
              {SOURCES.map((source) => <MenuItem key={source} value={source}>{SOURCE_LABELS[source] ?? source}</MenuItem>)}
            </TextField>
            <TextField size="small" type="number" label="优先级（小的先匹配）" value={ruleForm.priority} onChange={(event) => setRuleForm({ ...ruleForm, priority: Number(event.target.value) })} />
            <FormControlLabel
              control={<Switch checked={ruleForm.enabled} onChange={(event) => setRuleForm({ ...ruleForm, enabled: event.target.checked })} />}
              label="启用该规则"
            />
          </Box>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setRuleDialogOpen(false)}>取消</Button>
          <Button variant="contained" disabled={ruleSaving} onClick={() => void doSaveRule()}>{ruleSaving ? '保存中…' : '保存'}</Button>
        </DialogActions>
      </Dialog>

      <ConfirmDialog
        open={deleteRuleTarget !== null}
        title="确认删除该邮件规则？"
        description={`规则 ${deleteRuleTarget?.id ?? ''}「${deleteRuleTarget?.name || '未命名'}」将被删除，仅影响后续邮件筛选，不会删除任何已导入账单。`}
        danger confirmLabel="删除"
        onConfirm={() => void doDeleteRule()}
        onCancel={() => setDeleteRuleTarget(null)}
      />
      <ConfirmDialog
        open={clearOpen}
        title="确认清空邮箱连接配置？"
        description="将清空 IMAP 服务器、账号、已加密的授权码与文件夹，并停用自动拉取；邮件筛选规则、拉取日志和所有账单数据都会完整保留。清空后需重新填写授权码才能恢复拉取。"
        danger confirmLabel="清空配置" busy={clearing}
        onConfirm={() => void doClearConfig()}
        onCancel={() => setClearOpen(false)}
      />
    </StatePanel>
  );
}
