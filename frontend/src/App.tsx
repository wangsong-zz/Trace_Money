import { lazy, Suspense, useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { Navigate, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import Alert from '@mui/material/Alert';
import Box from '@mui/material/Box';
import Button from '@mui/material/Button';
import CircularProgress from '@mui/material/CircularProgress';
import Drawer from '@mui/material/Drawer';
import IconButton from '@mui/material/IconButton';
import InputAdornment from '@mui/material/InputAdornment';
import Snackbar from '@mui/material/Snackbar';
import TextField from '@mui/material/TextField';
import Tooltip from '@mui/material/Tooltip';
import Typography from '@mui/material/Typography';
import useMediaQuery from '@mui/material/useMediaQuery';
import { useTheme } from '@mui/material/styles';
import CalendarTodayRoundedIcon from '@mui/icons-material/CalendarTodayRounded';
import CloudUploadRoundedIcon from '@mui/icons-material/CloudUploadRounded';
import DashboardRoundedIcon from '@mui/icons-material/DashboardRounded';
import FileDownloadRoundedIcon from '@mui/icons-material/FileDownloadRounded';
import LockOutlinedIcon from '@mui/icons-material/LockOutlined';
import MenuRoundedIcon from '@mui/icons-material/MenuRounded';
import MergeTypeRoundedIcon from '@mui/icons-material/MergeTypeRounded';
import ReceiptLongRoundedIcon from '@mui/icons-material/ReceiptLongRounded';
import SettingsRoundedIcon from '@mui/icons-material/SettingsRounded';
import ShieldOutlinedIcon from '@mui/icons-material/ShieldOutlined';
import SyncRoundedIcon from '@mui/icons-material/SyncRounded';
import TuneRoundedIcon from '@mui/icons-material/TuneRounded';
import {
  ApiError,
  ERROR_CODES,
  STAT_CALIBER_FALLBACK,
  TOAST_EVENT,
  UNAUTHORIZED_EVENT,
  downloadTransactionsCsv,
  emitDataChanged,
  emitToast,
  getAccessToken,
  getEnums,
  getHealth,
  getSettings,
  pullMail,
  setAccessToken,
  type ToastDetail,
} from './api';
// 路由级代码分割：六个页面各自打包，J900 低配浏览器首屏只需加载框架壳
const Calendar = lazy(() => import('./pages/Calendar'));
const Dashboard = lazy(() => import('./pages/Dashboard'));
const Duplicates = lazy(() => import('./pages/Duplicates'));
const ImportCenter = lazy(() => import('./pages/ImportCenter'));
const Settings = lazy(() => import('./pages/Settings'));
const Transactions = lazy(() => import('./pages/Transactions'));

const DRAWER_WIDTH = 236;

/** 页面分包加载占位，避免切换路由时白屏。 */
function PageLoading() {
  return (
    <Box className="flex min-h-[320px] flex-col items-center justify-center gap-3">
      <CircularProgress size={22} thickness={4} />
      <Typography variant="body2" color="text.secondary">正在加载页面…</Typography>
    </Box>
  );
}

/** 品牌标记：两枚错位卡片暗示「账单 + 合并」。 */
function BrandMark({ size = 34 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 40 40" fill="none" aria-hidden>
      <rect x="3" y="9" width="22" height="24" rx="6" fill="#1B3A6B" />
      <rect x="14" y="5" width="23" height="25" rx="6" fill="#3f6098" />
      <path d="M20 14.5h11M20 20h11M20 25.5h6" stroke="#ffffff" strokeOpacity="0.9"
        strokeWidth="2" strokeLinecap="round" />
    </svg>
  );
}

interface NavItem {
  label: string;
  path: string;
  icon: ReactNode;
  hint: string;
}

const NAV_ITEMS: NavItem[] = [
  { label: '总览看板', path: '/dashboard', icon: <DashboardRoundedIcon fontSize="small" />, hint: '收支趋势与结构' },
  { label: '月历看板', path: '/calendar', icon: <CalendarTodayRoundedIcon fontSize="small" />, hint: '每日消费与当日明细' },
  { label: '交易明细', path: '/transactions', icon: <ReceiptLongRoundedIcon fontSize="small" />, hint: '逐笔核查与编辑' },
  { label: '重复账单审核', path: '/duplicates', icon: <MergeTypeRoundedIcon fontSize="small" />, hint: '并排比对与合并' },
  { label: '导入中心', path: '/imports', icon: <CloudUploadRoundedIcon fontSize="small" />, hint: '文件 / 截图 / 邮箱' },
  { label: '配置中心', path: '/settings', icon: <TuneRoundedIcon fontSize="small" />, hint: '邮箱、规则、参数' },
];

/**
 * 口令门：唯一放行条件是「服务端校验通过」，绝不以「sessionStorage 有 token」代替。
 *
 * 状态流转：
 *   checking ── getHealth() 成功 ─┬─ access_required=false ── grantAccess ── children
 *                                 └─ access_required=true ─┬─ 无 token ── 登录界面
 *                                                          └─ 有 token ── getEnums() 服务端校验
 *                                                               ├─ 通过 ── grantAccess ── children
 *                                                               ├─ 401/1002 ── 清 token ── 登录界面「已失效」
 *                                                               └─ 其它失败 ── 连接异常重试态
 *            ── getHealth() 失败 ── 连接异常重试态（绝不静默放行）
 *   children ── 任意请求 401/1002 ── UNAUTHORIZED_EVENT ── revokeAccess ── 登录界面「已失效」
 */
function AccessGate({ children, onAuthorized }: { children: ReactNode; onAuthorized?: () => void }) {
  const [checking, setChecking] = useState(true);
  const [connectionError, setConnectionError] = useState(false);
  const [required, setRequired] = useState(false);
  const [authorized, setAuthorized] = useState(false);
  const [input, setInput] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  /** ref 保存同步可见的授权 / 校验中状态，避免事件回调读到闭包旧值。 */
  const authorizedRef = useRef(false);
  const verifyingRef = useRef(false);
  const checkIdRef = useRef(0);

  /** 服务端校验通过后才置为已授权；同时通知父层刷新一次性数据（替代整页 reload）。 */
  const grantAccess = useCallback(() => {
    if (authorizedRef.current) return;
    authorizedRef.current = true;
    setAuthorized(true);
    onAuthorized?.();
  }, [onAuthorized]);

  /** 收回主界面：清掉本地 token、复位 busy，可选写入内联错误文案。 */
  const revokeAccess = useCallback((message = '') => {
    setAccessToken('');
    authorizedRef.current = false;
    setAuthorized(false);
    setBusy(false);
    if (message) setError(message);
  }, []);

  /** 挂载 / 重试：先探活，再对历史 token 做服务端校验，绝不因「本地有 token」直接放行。 */
  const runCheck = useCallback(async () => {
    const checkId = ++checkIdRef.current;
    const isCurrent = () => checkId === checkIdRef.current;
    // 同步快照：App 挂载时的 getSettings() 若并发返回 401 会清掉残留 token，
    // 必须在 await 之前记录，否则「口令已失效」会被误判成「从未登录」。
    const tokenAtStart = getAccessToken();
    setChecking(true);
    setConnectionError(false);
    try {
      const health = await getHealth();
      if (!isCurrent()) return;
      setRequired(health.access_required);
      if (!health.access_required) {
        // 兼容未启用口令的部署：无需校验，直接放行
        grantAccess();
        setChecking(false);
        return;
      }
      if (!tokenAtStart) {
        authorizedRef.current = false;
        setAuthorized(false);
        setChecking(false);
        return;
      }
      // 残留 / 已变更的旧口令必须经服务端确认，否则一律不放行
      try {
        await getEnums();
        if (!isCurrent()) return;
        grantAccess();
        setError('');
      } catch (caught) {
        if (!isCurrent()) return;
        const code = caught instanceof ApiError ? caught.code : -1;
        revokeAccess();
        if (code === 401 || code === ERROR_CODES.UNAUTHORIZED) {
          setError('访问口令已失效，请重新输入');
        } else {
          // 校验阶段网络异常同样不得静默放行
          setConnectionError(true);
        }
      }
      setChecking(false);
    } catch {
      if (!isCurrent()) return;
      revokeAccess();
      setConnectionError(true);
      setChecking(false);
    }
  }, [grantAccess, revokeAccess]);

  useEffect(() => {
    void runCheck();
  }, [runCheck]);

  /** 全局 401 兜底：口令变更 / 过期时收回主界面并内联提示。 */
  useEffect(() => {
    const onUnauthorized = () => {
      const wasAuthorized = authorizedRef.current;
      revokeAccess();
      // verify() 正在处理时由它给出「访问口令错误，请重新输入」，不要覆盖
      if (verifyingRef.current) return;
      if (wasAuthorized) setError('访问口令已失效，请重新输入');
    };
    window.addEventListener(UNAUTHORIZED_EVENT, onUnauthorized);
    return () => window.removeEventListener(UNAUTHORIZED_EVENT, onUnauthorized);
  }, [revokeAccess]);

  const verify = async () => {
    if (!input.trim()) {
      setError('请输入访问口令');
      return;
    }
    if (busy) return;
    setBusy(true);
    setError('');
    verifyingRef.current = true;
    setAccessToken(input.trim());
    try {
      await getEnums();
      // 服务端校验通过才放行：直接切状态，不 reload、不渲染未校验的 children
      setInput('');
      grantAccess();
    } catch {
      // 失败：清除错误 token、留在登录界面、内联提示，绝不渲染主界面
      revokeAccess('访问口令错误，请重新输入');
    } finally {
      verifyingRef.current = false;
      setBusy(false);
    }
  };

  if (checking) {
    return (
      <Box className="auth-canvas flex min-h-screen flex-col items-center justify-center gap-4">
        <BrandMark size={48} />
        <CircularProgress size={20} sx={{ color: '#1B3A6B' }} />
        <Typography sx={{ color: 'rgba(27,58,107,0.9)', fontSize: 13 }}>正在连接本地服务…</Typography>
      </Box>
    );
  }
  if (connectionError) {
    return (
      <Box className="auth-canvas flex min-h-screen flex-col items-center justify-center gap-4 p-6">
        <BrandMark size={48} />
        <Typography sx={{ fontSize: 18, fontWeight: 700, color: '#2b3648' }}>
          无法连接本地服务
        </Typography>
        <Typography variant="body2" sx={{ color: 'rgba(74,88,108,0.85)', textAlign: 'center' }}>
          无法确认访问口令状态，暂不开放主界面。请确认服务已启动后重试。
        </Typography>
        <Button variant="contained" onClick={() => void runCheck()}>
          重试连接
        </Button>
      </Box>
    );
  }
  // required 且未获服务端授权时，登录界面是唯一的 return 分支；children 绝不挂载
  if (required && !authorized) {
    return (
      <Box className="auth-canvas flex min-h-screen items-center justify-center p-6">
        <Box
          className="w-full max-w-[440px] rounded-[24px] p-9"
          sx={{
            background: 'rgba(255,255,255,0.97)',
            boxShadow: '0 40px 120px -40px rgba(0,0,0,0.65)',
          }}
        >
          <BrandMark size={42} />
          <Typography className="mt-5" sx={{ fontSize: 22, fontWeight: 750, letterSpacing: '-0.02em' }}>
            账单分析 · 访问口令
          </Typography>
          <Typography variant="body2" color="text.secondary" className="mt-2">
            服务端已启用访问口令。口令只保存在当前浏览器，不会写入日志，也不会明文回显。
          </Typography>
          <Typography sx={{ mt: 3.5, mb: 0.75, fontSize: 12, fontWeight: 650, color: '#475569' }}>
            访问口令
          </Typography>
          <TextField
            fullWidth
            type="password"
            placeholder="请输入访问口令"
            value={input}
            onChange={(event) => {
              setInput(event.target.value);
              setError('');
            }}
            onKeyDown={(event) => {
              if (event.key === 'Enter') {
                void verify();
              }
            }}
            error={Boolean(error)}
            InputProps={{
              startAdornment: (
                <InputAdornment position="start">
                  <LockOutlinedIcon fontSize="small" sx={{ color: '#94a3b8' }} />
                </InputAdornment>
              ),
            }}
            sx={{ '& .MuiOutlinedInput-root': { height: 44 } }}
          />
          <Typography
            variant="caption"
            sx={{ display: 'block', mt: 1, color: error ? '#d9572f' : '#9aa6b6' }}
          >
            {error || '可在 配置中心 → 账户与安全 中修改访问口令'}
          </Typography>
          <Button fullWidth variant="contained" className="mt-4" disabled={busy} onClick={() => void verify()}>
            {busy ? '校验中…' : '进入账本'}
          </Button>
          <Box className="mt-5 flex items-center gap-1.5" sx={{ color: '#94a3b8' }}>
            <ShieldOutlinedIcon sx={{ fontSize: 14 }} />
            <Typography variant="caption">数据仅存于本机 SQLite，零第三方云上传</Typography>
          </Box>
        </Box>
      </Box>
    );
  }
  return <>{children}</>;
}

function SidebarContent({
  path,
  onNavigate,
}: {
  path: string;
  onNavigate: (path: string) => void;
}) {
  const current = NAV_ITEMS.find((item) => item.path === path);
  return (
    <Box className="sidebar-shell flex h-full flex-col text-white">
      <Box className="relative z-10 flex items-center gap-3 px-5 pb-5 pt-6">
        <BrandMark size={36} />
        <Box>
          <Typography sx={{ fontSize: 15, fontWeight: 700, letterSpacing: '-0.01em', lineHeight: 1.2 }}>
            Bill Analyzer
          </Typography>
          <Typography sx={{ fontSize: 11, color: '#1B3A6B', letterSpacing: '0.06em', fontWeight: 600 }}>
            PERSONAL LEDGER
          </Typography>
        </Box>
      </Box>
      <Box className="relative z-10 px-5 pb-2">
        <span
          className="rounded-full px-2 py-0.5 text-[10.5px] font-semibold tracking-wide"
          style={{ background: '#e7f7f0', color: '#2fae83', border: '1px solid rgba(47,174,131,0.3)' }}
        >
          ● 本地离线运行
        </span>
      </Box>

      <Box className="relative z-10 mt-3 flex-1">
        <Typography
          sx={{ px: 2.5, pb: 1, fontSize: 10.5, letterSpacing: '0.14em', color: 'rgba(111,124,144,0.75)' }}
        >
          工作台
        </Typography>
        {NAV_ITEMS.map((item) => {
          const active = path === item.path;
          return (
            <button
              key={item.path}
              type="button"
              className={`nav-item ${active ? 'nav-item--active' : ''}`}
              onClick={() => onNavigate(item.path)}
              title={item.hint}
            >
              <span className="nav-item__icon">{item.icon}</span>
              <span className="flex-1 text-left leading-tight">{item.label}</span>
              {active && <span className="h-1.5 w-1.5 rounded-full" style={{ background: '#ec7a55' }} />}
            </button>
          );
        })}
      </Box>

      <Box className="relative z-10 m-3 rounded-xl p-3"
        sx={{ background: 'rgba(230,241,251,0.65)', border: '1px solid rgba(36,69,111,0.16)' }}>
        <Box className="flex items-center gap-1.5">
          <ShieldOutlinedIcon sx={{ fontSize: 15, color: '#2fae83' }} />
          <Typography sx={{ fontSize: 12, fontWeight: 600, color: '#2b3648' }}>隐私优先</Typography>
        </Box>
        <Typography sx={{ fontSize: 11, color: 'rgba(111,124,144,0.95)', lineHeight: 1.6, mt: 0.5 }}>
          授权码 Fernet 加密存储，原始行永不物理删除。
        </Typography>
      </Box>
      <Typography sx={{ position: 'relative', zIndex: 10, px: 3, pb: 2.5, fontSize: 10.5, color: 'rgba(111,124,144,0.7)' }}>
        {current?.hint ?? '本地账单分析'} · v1.0
      </Typography>
    </Box>
  );
}

export default function App() {
  const [toast, setToast] = useState<ToastDetail | null>(null);
  const [caliberText, setCaliberText] = useState(STAT_CALIBER_FALLBACK);
  const [pulling, setPulling] = useState(false);
  const [mobileOpen, setMobileOpen] = useState(false);
  const navigate = useNavigate();
  const location = useLocation();
  const theme = useTheme();
  const isDesktop = useMediaQuery(theme.breakpoints.up('md'));

  useEffect(() => {
    const handler = (event: Event) => {
      const detail = (event as CustomEvent<ToastDetail>).detail;
      if (detail && detail.message) {
        setToast(detail);
      }
    };
    window.addEventListener(TOAST_EVENT, handler);
    return () => window.removeEventListener(TOAST_EVENT, handler);
  }, []);

  /** 拉取统计口径文案；接口不可用时保留内置兜底文案。 */
  const loadCaliberText = useCallback(() => {
    getSettings()
      .then((settings) => {
        if (settings.stat_caliber_text) {
          setCaliberText(settings.stat_caliber_text);
        }
      })
      .catch(() => {
        // 接口不可用时保留内置兜底文案
      });
  }, []);

  useEffect(() => {
    loadCaliberText();
  }, [loadCaliberText]);

  /**
   * 门禁放行后：清掉连接失败期间滞留的 Toast，并重新同步统计口径。
   * 替代旧的整页 reload，避免闪烁；App 的 emitToast 监听只处理 TOAST_EVENT，
   * 与 UNAUTHORIZED_EVENT 互不重叠，不会重复弹提示。
   */
  const handleAuthorized = useCallback(() => {
    setToast(null);
    loadCaliberText();
  }, [loadCaliberText]);

  /** 顶栏「立即拉取邮箱」：成功显示拉取/入库条数并广播刷新看板，失败显示明确原因。 */
  const doPullMail = async () => {
    if (pulling) return;
    setPulling(true);
    try {
      const envelope = await pullMail('manual');
      const data = envelope.data;
      if (envelope.code === 0 && data) {
        emitToast(
          `邮箱拉取完成：发现附件 ${data.files_found} 个，入库 ${data.files_imported} 个文件（${data.import_ids.length} 个批次）`,
          'success',
        );
        emitDataChanged();
      } else {
        emitToast(
          `邮箱拉取失败（错误码 ${envelope.code}）：${envelope.message || data?.message || '未知原因'}`,
          'error',
        );
      }
    } catch (error) {
      emitToast(
        `邮箱拉取失败：${error instanceof Error ? error.message : String(error)}`,
        'error',
      );
    } finally {
      setPulling(false);
    }
  };

  const go = (path: string) => {
    navigate(path);
    setMobileOpen(false);
  };

  const sidebar = <SidebarContent path={location.pathname} onNavigate={go} />;

  return (
    <AccessGate onAuthorized={handleAuthorized}>
      <Box className="flex min-h-screen">
        {isDesktop ? (
          <Box
            component="aside"
            sx={{
              width: DRAWER_WIDTH,
              flexShrink: 0,
              position: 'fixed',
              inset: '0 auto 0 0',
              zIndex: 1200,
            }}
          >
            {sidebar}
          </Box>
        ) : (
          <Drawer
            open={mobileOpen}
            onClose={() => setMobileOpen(false)}
            ModalProps={{ keepMounted: true }}
            PaperProps={{ sx: { width: DRAWER_WIDTH, border: 0 } }}
          >
            {sidebar}
          </Drawer>
        )}

        <Box
          component="main"
          className="flex min-h-screen flex-1 flex-col"
          sx={{ ml: isDesktop ? `${DRAWER_WIDTH}px` : 0 }}
        >
          <Box
            className="topbar-glass sticky top-0 z-[1100] flex items-center gap-2 px-4 md:px-7"
            sx={{ height: 62 }}
          >
            {!isDesktop && (
              <IconButton size="small" onClick={() => setMobileOpen(true)} aria-label="打开导航">
                <MenuRoundedIcon fontSize="small" />
              </IconButton>
            )}
            <Box className="flex min-w-0 items-center gap-1.5">
              <Typography sx={{ fontSize: 11.5, color: '#a3aec2', letterSpacing: '0.02em' }} noWrap>
                本地账本
              </Typography>
              <span style={{ color: '#cbd5e1', fontSize: 11 }}>/</span>
              <Typography
                sx={{ fontSize: 13, fontWeight: 650, letterSpacing: '-0.01em', color: '#334155' }}
                noWrap
              >
                {NAV_ITEMS.find((item) => item.path === location.pathname)?.label ?? '总览看板'}
              </Typography>
            </Box>
            <Box className="flex-1" />
            <Tooltip title="邮箱设置：前往 配置中心 → 账户与安全">
              <IconButton
                size="small"
                aria-label="邮箱设置"
                onClick={() => go('/settings?tab=account#mail')}
                sx={{ color: '#64748b' }}
              >
                <SettingsRoundedIcon fontSize="small" />
              </IconButton>
            </Tooltip>
            <Tooltip title="IMAP 只读拉取，UID 幂等；不影响邮件已读状态">
              <span>
                <Button
                  size="small"
                  variant="outlined"
                  startIcon={
                    <SyncRoundedIcon
                      fontSize="small"
                      sx={{
                        animation: pulling ? 'spin 1s linear infinite' : 'none',
                        '@keyframes spin': { to: { transform: 'rotate(360deg)' } },
                      }}
                    />
                  }
                  disabled={pulling}
                  onClick={() => void doPullMail()}
                  sx={{ display: { xs: 'none', sm: 'inline-flex' } }}
                >
                  {pulling ? '拉取中…' : '拉取邮箱'}
                </Button>
              </span>
            </Tooltip>
            <Button
              size="small"
              variant="contained"
              startIcon={<FileDownloadRoundedIcon fontSize="small" />}
              onClick={() => {
                // 401 已由门禁内联呈现；其余错误由 api.ts 统一 Toast，避免未捕获的 Promise 异常
                void downloadTransactionsCsv().catch(() => undefined);
              }}
              sx={{ bgcolor: '#1B3A6B', '&:hover': { bgcolor: '#12294f' } }}
            >
              导出 CSV
            </Button>
          </Box>

          <Box className="mx-auto w-full max-w-[1440px] flex-1 px-4 pb-6 pt-6 md:px-7">
            <Suspense fallback={<PageLoading />}>
              <Box key={location.pathname} className="page-enter">
                <Routes>
                  <Route path="/" element={<Navigate to="/dashboard" replace />} />
                  <Route path="/dashboard" element={<Dashboard />} />
                  <Route path="/calendar" element={<Calendar />} />
                  <Route path="/transactions" element={<Transactions />} />
                  <Route path="/duplicates" element={<Duplicates />} />
                  <Route path="/imports" element={<ImportCenter />} />
                  <Route path="/settings" element={<Settings />} />
                  <Route path="*" element={<Navigate to="/dashboard" replace />} />
                </Routes>
              </Box>
            </Suspense>
          </Box>

          <Box
            className="mx-auto w-full max-w-[1440px] px-4 pb-5 md:px-7"
            sx={{ color: '#94a3b8' }}
          >
            <Box className="flex items-start gap-1.5 border-t pt-3" sx={{ borderColor: 'divider' }}>
              <Typography variant="caption" sx={{ color: '#a3aec2', lineHeight: 1.7 }}>
                统计口径：{caliberText}
              </Typography>
            </Box>
          </Box>
        </Box>

        <Snackbar
          open={Boolean(toast)}
          autoHideDuration={4500}
          onClose={() => setToast(null)}
          anchorOrigin={{ vertical: 'bottom', horizontal: 'center' }}
        >
          <Alert
            severity={toast?.severity ?? 'info'}
            variant="filled"
            onClose={() => setToast(null)}
            sx={{ width: '100%', boxShadow: '0 18px 40px -18px rgba(15,23,42,0.55)', minWidth: 280 }}
          >
            {toast?.message ?? ''}
          </Alert>
        </Snackbar>
      </Box>
    </AccessGate>
  );
}
