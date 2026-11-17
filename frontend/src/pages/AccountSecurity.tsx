/** 「账户与安全」Tab（配置中心索引 0）。

两列卡片：A · 导入邮箱 / B · 登录口令；上方状态总览、下方 R8 精简交接清单，
并在 ``#mail`` 锚点内嵌可复用的 ``<MailAccountForm />``，供
``/settings?tab=account#mail`` 深链直达。

换票流程（A5）：二次确认 → ``saveAccessConfig(..., suppressUnauthorized:true)``
→ ``setAccessToken(new)`` + ``getEnums()`` 服务端复核 → 成功保持主界面；
失败（body 当前口令错 / 会话真失效）用 ``getEnums()`` 复核 header 区分处理。

硬约束：三个口令框在提交后与失败后一律立即清空；``type=password`` + 显隐切换；
界面**不出现任何「关闭口令」入口**；``enabled`` 只能 false→true。
*/

import { useCallback, useEffect, useState } from 'react';
import Alert from '@mui/material/Alert';
import Box from '@mui/material/Box';
import Button from '@mui/material/Button';
import Chip from '@mui/material/Chip';
import IconButton from '@mui/material/IconButton';
import InputAdornment from '@mui/material/InputAdornment';
import TextField from '@mui/material/TextField';
import Typography from '@mui/material/Typography';
import CheckCircleOutlineIcon from '@mui/icons-material/CheckCircleOutline';
import MailOutlineIcon from '@mui/icons-material/MailOutline';
import RefreshIcon from '@mui/icons-material/Refresh';
import VpnKeyIcon from '@mui/icons-material/VpnKey';
import VisibilityIcon from '@mui/icons-material/Visibility';
import VisibilityOffIcon from '@mui/icons-material/VisibilityOff';
import {
  ApiError,
  ERROR_CODES,
  applyAccessToken,
  emitToast,
  getAccessConfig,
  getEnums,
  getMailConfig,
  handleUnauthorized,
  saveAccessConfig,
  type AccessConfigOut,
  type MailConfigOut,
} from '../api';
import { ConfirmDialog, StatePanel, formatStampText } from '../components/Common';
import { PageHeader, SectionCard } from '../components/UI';
import MailAccountForm from './MailAccountForm';

const SOURCE_LABELS: Record<AccessConfigOut['source'], string> = {
  none: '尚未设置',
  seed_from_env: '首次启动由 .env 播种',
  ui: '界面设置',
  maintenance: '离线维护覆盖',
};

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/** 密码输入显隐切换的公共 adornment。 */
function VisibilityToggle({
  visible, onToggle,
}: {
  visible: boolean;
  onToggle: () => void;
}) {
  return (
    <InputAdornment position="end">
      <IconButton size="small" onClick={onToggle}
        aria-label={visible ? '隐藏口令' : '显示口令'}>
        {visible
          ? <VisibilityOffIcon sx={{ fontSize: 16 }} />
          : <VisibilityIcon sx={{ fontSize: 16 }} />}
      </IconButton>
    </InputAdornment>
  );
}

export default function AccountSecurity() {
  const [access, setAccess] = useState<AccessConfigOut | null>(null);
  const [mail, setMail] = useState<MailConfigOut | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [refreshing, setRefreshing] = useState(false);

  const [current, setCurrent] = useState('');
  const [newToken, setNewToken] = useState('');
  const [confirmToken, setConfirmToken] = useState('');
  const [showCurrent, setShowCurrent] = useState(false);
  const [showNew, setShowNew] = useState(false);
  const [showConfirm, setShowConfirm] = useState(false);
  const [saving, setSaving] = useState(false);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [inlineError, setInlineError] = useState('');
  const [inlineSuccess, setInlineSuccess] = useState('');

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const [accessState, mailState] = await Promise.all([
        getAccessConfig(),
        getMailConfig(),
      ]);
      setAccess(accessState);
      setMail(mailState);
    } catch (caught) {
      setError(`账户状态加载失败：${errorText(caught)}`);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const doRefresh = async () => {
    setRefreshing(true);
    try {
      await load();
      emitToast('账户状态已刷新', 'success');
    } finally {
      setRefreshing(false);
    }
  };

  const clearTokenFields = (): void => {
    setCurrent('');
    setNewToken('');
    setConfirmToken('');
    setShowCurrent(false);
    setShowNew(false);
    setShowConfirm(false);
  };

  const openConfirm = () => {
    setInlineError('');
    setInlineSuccess('');
    if (access?.enabled && !current) {
      setInlineError('请输入当前访问口令');
      return;
    }
    if (newToken.length < 8) {
      setInlineError('新访问口令长度至少 8 位');
      return;
    }
    if (newToken !== confirmToken) {
      setInlineError('两次输入的新口令不一致');
      return;
    }
    setConfirmOpen(true);
  };

  const submit = async () => {
    setConfirmOpen(false);
    // 提交后立刻清空三个口令框（无论成功失败都不留在 DOM）。
    const payload = {
      current_token: access?.enabled ? current : null,
      new_token: newToken,
      confirm_new_token: confirmToken,
    };
    const nextToken = newToken;
    clearTokenFields();
    setSaving(true);
    setInlineError('');
    setInlineSuccess('');
    try {
      await saveAccessConfig(payload);
      // 换票：setAccessToken(new) 后由 getEnums() 让服务端校验 header。
      const verified = await applyAccessToken(nextToken);
      if (!verified) {
        handleUnauthorized(401, ERROR_CODES.UNAUTHORIZED);
        return;
      }
      setInlineSuccess('口令已更新；其它已打开的标签页请用新口令重新登录。');
      emitToast('口令已更新', 'success');
      await load();
    } catch (caught) {
      clearTokenFields();
      const code = caught instanceof ApiError ? caught.code : -1;
      if (code === ERROR_CODES.UNAUTHORIZED || code === 401) {
        // 401 广播已被该请求抑制：用 getEnums() 复核 header 区分两种失败。
        try {
          await getEnums();
          setInlineError('当前口令错误，请重新输入');
        } catch {
          handleUnauthorized(401, ERROR_CODES.UNAUTHORIZED);
        }
      } else if (code === ERROR_CODES.INVALID_PARAM) {
        setInlineError(errorText(caught));
      } else {
        setInlineError(`保存失败：${errorText(caught)}`);
      }
    } finally {
      setSaving(false);
    }
  };

  const scrollToMail = (): void => {
    document.getElementById('mail')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  };

  // A6 / Q8：host && username && secret_configured ⇒ 导入邮箱已配置；
  // folder 非空即算已配置，INBOX 标注「默认」；口令以 AccessConfigOut.enabled 为准。
  const mailConfigured = Boolean(mail?.host && mail?.username && mail?.secret_configured);
  const folderLabel = mail?.folder
    ? (mail.folder === 'INBOX' ? 'INBOX（默认）' : mail.folder)
    : '—';
  const accessEnabled = Boolean(access?.enabled);

  const checklist: Array<{ label: string; done: boolean; detail: string }> = [
    {
      label: '导入邮箱',
      done: mailConfigured,
      detail: mailConfigured
        ? `${mail?.username} · ${mail?.host} · 文件夹 ${folderLabel} · 授权码已加密保存`
        : '尚未填写完整的 IMAP 服务器 / 账号 / 授权码',
    },
    {
      label: '登录口令',
      done: accessEnabled,
      detail: accessEnabled
        ? `已启用 · 来源「${SOURCE_LABELS[access?.source ?? 'none']}」`
        : '尚未启用，可在右侧卡片「立即设置」',
    },
    {
      label: '数据与备份',
      done: true,
      detail: '账单、设置与口令哈希均落本机 SQLite；备份请打包整个 data/ 目录（含 .secret_key）',
    },
    {
      label: '多会话交接',
      done: true,
      detail: '改口令后其它已打开的标签页旧口令立即失效，需用新口令重新登录',
    },
  ];

  return (
    <Box className="flex flex-col gap-4">
      <PageHeader
        title="账户与安全"
        description="导入邮箱与登录口令的状态、配置与交接清单都在这里；凭据只在本机加密保存，接口永不明文回显。"
        actions={
          <Button size="small" variant="outlined" startIcon={<RefreshIcon fontSize="small" />}
            disabled={refreshing} onClick={() => void doRefresh()}>
            {refreshing ? '刷新中…' : '刷新状态'}
          </Button>
        }
      />

      <StatePanel
        loading={loading} error={error}
        empty={!loading && !error && access === null}
        emptyText="账户状态为空，请重试加载。"
        onRetry={() => void load()}
      >
        <Box className="flex flex-col gap-4">
          <SectionCard
            title="状态总览"
            description="口令持久化于 SQLite，界面可改；环境变量仅首次启动播种，播种后不参与运行期判定、不锁定界面。"
          >
            <Box className="flex flex-wrap items-center gap-2">
              <Chip size="small" variant="outlined"
                color={accessEnabled ? 'success' : 'warning'}
                icon={<VpnKeyIcon sx={{ fontSize: 14 }} />}
                label={`登录口令：${accessEnabled ? '已启用' : '未启用'}`} />
              <Chip size="small" variant="outlined"
                color={mailConfigured ? 'success' : 'default'}
                icon={<MailOutlineIcon sx={{ fontSize: 14 }} />}
                label={`导入邮箱：${mailConfigured ? '已配置' : '未配置'}`} />
              <Chip size="small" variant="outlined"
                label={`口令来源：${SOURCE_LABELS[access?.source ?? 'none']}`} />
              <Chip size="small" variant="outlined"
                label={`最近更新：${access?.updated_at ? formatStampText(access.updated_at) : '—'}`} />
              <Box className="flex-1" />
              <Button size="small" variant="text" onClick={scrollToMail}>前往邮箱设置 ↓</Button>
            </Box>
          </SectionCard>

          <Box className="grid grid-cols-1 items-start gap-4 xl:grid-cols-2">
            {/* A · 导入邮箱 */}
            <SectionCard
              title="A · 导入邮箱"
              description="IMAP 只读拉取账单附件；授权码用 Fernet 加密存于本机，接口只回「已配置」。"
              action={
                <Chip size="small" variant="outlined"
                  color={mailConfigured ? 'success' : 'default'}
                  label={mailConfigured ? '已配置' : '未配置'} />
              }
            >
              <Box className="flex flex-col gap-2.5">
                {[
                  ['IMAP 服务器', mail?.host || '—'],
                  ['端口 / SSL', mail ? `${mail.port} / ${mail.use_ssl ? '开启' : '关闭'}` : '—'],
                  ['邮箱账号', mail?.username || '—'],
                  ['邮件文件夹', folderLabel],
                  ['授权码', mail?.secret_configured ? '已加密保存（不回显）' : '未配置'],
                  ['自动拉取', mail?.enabled ? '已启用' : '未启用'],
                ].map(([label, value]) => (
                  <Box key={label} className="flex items-start justify-between gap-3">
                    <Typography variant="caption" color="text.secondary" sx={{ whiteSpace: 'nowrap' }}>
                      {label}
                    </Typography>
                    <Typography variant="body2" sx={{ fontSize: 12.5, textAlign: 'right', wordBreak: 'break-all' }}>
                      {value}
                    </Typography>
                  </Box>
                ))}
                <Box className="mt-1 flex flex-wrap gap-2">
                  <Button size="small" variant="contained" onClick={scrollToMail}>去配置邮箱</Button>
                  <Typography variant="caption" color="text.secondary" sx={{ alignSelf: 'center' }}>
                    下方可直接保存、测试连接、读取文件夹与清空配置
                  </Typography>
                </Box>
              </Box>
            </SectionCard>

            {/* B · 登录口令 */}
            <SectionCard
              title="B · 登录口令"
              description="口令以 PBKDF2-HMAC-SHA256 单向哈希写入 SQLite；明文零落库、日志已脱敏。"
              action={
                <Chip size="small" variant="outlined"
                  color={accessEnabled ? 'success' : 'warning'}
                  label={accessEnabled ? '已启用' : '未启用'} />
              }
            >
              <Box className="flex flex-col gap-3">
                <Alert severity="info" sx={{ fontSize: 12 }}>
                  {accessEnabled
                    ? '修改须先输入当前口令；成功后本次会话自动换票，其它标签页需用新口令重新登录。'
                    : '当前未启用访问口令。设置后所有 /api 接口都需要携带 X-Access-Token，请妥善保存。'}
                </Alert>
                {accessEnabled && (
                  <TextField
                    size="small" fullWidth label="当前访问口令"
                    type={showCurrent ? 'text' : 'password'}
                    value={current} onChange={(event) => setCurrent(event.target.value)}
                    autoComplete="off"
                    InputProps={{
                      endAdornment: (
                        <VisibilityToggle visible={showCurrent}
                          onToggle={() => setShowCurrent((previous) => !previous)} />
                      ),
                    }}
                  />
                )}
                <TextField
                  size="small" fullWidth label="新访问口令（至少 8 位）"
                  type={showNew ? 'text' : 'password'}
                  value={newToken} onChange={(event) => setNewToken(event.target.value)}
                  autoComplete="new-password"
                  InputProps={{
                    endAdornment: (
                      <VisibilityToggle visible={showNew}
                        onToggle={() => setShowNew((previous) => !previous)} />
                    ),
                  }}
                />
                <TextField
                  size="small" fullWidth label="确认新口令"
                  type={showConfirm ? 'text' : 'password'}
                  value={confirmToken} onChange={(event) => setConfirmToken(event.target.value)}
                  autoComplete="new-password"
                  InputProps={{
                    endAdornment: (
                      <VisibilityToggle visible={showConfirm}
                        onToggle={() => setShowConfirm((previous) => !previous)} />
                    ),
                  }}
                />
                {inlineError && <Alert severity="error" sx={{ fontSize: 12.5 }}>{inlineError}</Alert>}
                {inlineSuccess && <Alert severity="success" sx={{ fontSize: 12.5 }}>{inlineSuccess}</Alert>}
                <Box className="flex flex-wrap items-center gap-2">
                  <Button size="small" variant="contained" disabled={saving} onClick={openConfirm}>
                    {saving ? '处理中…' : accessEnabled ? '修改口令' : '立即设置'}
                  </Button>
                  <Typography variant="caption" color="text.secondary">
                    提交后三个输入框立即清空，界面不回显、不显示掩码
                  </Typography>
                </Box>
              </Box>
            </SectionCard>
          </Box>

          {/* 深链锚点：/settings?tab=account#mail */}
          <Box id="mail" className="scroll-mt-20">
            <SectionCard
              title="邮箱设置"
              description="与「邮箱与规则」Tab 完全相同的表单：保存、测试连接（当前表单值）、立即拉取、文件夹与调度状态。"
            >
              <MailAccountForm />
            </SectionCard>
          </Box>

          <SectionCard
            title="R8 · 精简交接清单"
            description="交接给下一位维护者时，逐项确认即可；口令以 /api/access/config 的 enabled 为准。"
          >
            <Box className="flex flex-col gap-3">
              {checklist.map((item) => (
                <Box key={item.label} className="flex items-start gap-2">
                  <CheckCircleOutlineIcon
                    sx={{ fontSize: 17, mt: '2px', color: item.done ? '#2fae83' : '#cbd5e1' }}
                  />
                  <Box>
                    <Typography sx={{ fontSize: 12.5, fontWeight: 650, color: '#334155' }}>
                      {item.label} · {item.done ? '就绪' : '待办'}
                    </Typography>
                    <Typography variant="caption" color="text.secondary">{item.detail}</Typography>
                  </Box>
                </Box>
              ))}
            </Box>
          </SectionCard>
        </Box>
      </StatePanel>

      <ConfirmDialog
        open={confirmOpen}
        title={accessEnabled ? '确认修改访问口令？' : '确认设置访问口令？'}
        description={
          accessEnabled
            ? '修改成功后本次会话会自动换成新口令；其它已打开的标签页与旧口令立即失效。请确认已妥善保存新口令。'
            : '设置后所有 /api 接口都需要携带访问口令，且不能通过界面关闭。请确认已妥善保存新口令。'
        }
        confirmLabel={accessEnabled ? '确认修改' : '确认设置'}
        busy={saving}
        onConfirm={() => void submit()}
        onCancel={() => setConfirmOpen(false)}
      />
    </Box>
  );
}
