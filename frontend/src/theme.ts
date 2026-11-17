/** 设计系统：清亮蓝 + 绿橙点缀的扁平「账本」视觉语言。
 *
 * 纯色优先、不使用渐变；背景用极浅灰白，衬托纯白卡片。
 * 所有颜色 / 圆角 / 阴影集中在此，页面里不再散落硬编码色值。
 */

import { alpha, createTheme, type ThemeOptions } from '@mui/material/styles';

export const TOKENS = {
  /** 内容底色：极浅灰白，衬托白色卡片 */
  canvas: '#f7f8fb',
  canvasDeep: '#eef1f6',
  surface: '#ffffff',
  surfaceMuted: '#fafbfd',
  ink: '#2b3648',
  inkMuted: '#6f7c90',
  inkFaint: '#a3aebd',
  line: '#ecf0f5',
  lineStrong: '#dde4ee',
  primary: '#1B3A6B',
  primaryDeep: '#12294f',
  primarySoft: '#e9eef6',
  income: '#2fae83',
  incomeSoft: '#e7f7f0',
  expense: '#ec7a55',
  expenseSoft: '#fdf0e9',
  amber: '#e5a13c',
  amberSoft: '#fdf5e6',
  sky: '#2f588c',
  skySoft: '#eaf0f7',
  sidebarFrom: '#ffffff',
  sidebarTo: '#ffffff',
} as const;

const FONT_STACK = [
  '-apple-system',
  'BlinkMacSystemFont',
  '"Segoe UI Variable"',
  '"Segoe UI"',
  '"PingFang SC"',
  '"Hiragino Sans GB"',
  '"Microsoft YaHei"',
  'sans-serif',
].join(', ');

export const themeOptions: ThemeOptions = {
  palette: {
    mode: 'light',
    primary: { main: TOKENS.primary, dark: TOKENS.primaryDeep, light: '#6b86ac', contrastText: '#fff' },
    secondary: { main: TOKENS.sky },
    success: { main: TOKENS.income, light: '#66cfa8' },
    warning: { main: TOKENS.amber },
    error: { main: TOKENS.expense },
    info: { main: TOKENS.sky },
    text: { primary: TOKENS.ink, secondary: TOKENS.inkMuted, disabled: TOKENS.inkFaint },
    divider: TOKENS.line,
    background: { default: TOKENS.canvas, paper: TOKENS.surface },
    action: {
      hover: 'rgba(27,58,107,0.06)',
      selected: 'rgba(27,58,107,0.10)',
    },
  },
  shape: { borderRadius: 12 },
  typography: {
    fontFamily: FONT_STACK,
    h3: { fontSize: 30, fontWeight: 750, letterSpacing: '-0.03em' },
    h4: { fontSize: 26, fontWeight: 750, letterSpacing: '-0.025em' },
    h5: { fontSize: 21, fontWeight: 700, letterSpacing: '-0.02em' },
    h6: { fontSize: 17, fontWeight: 700, letterSpacing: '-0.01em' },
    subtitle1: { fontSize: 15, fontWeight: 650 },
    subtitle2: { fontSize: 13, fontWeight: 650, color: TOKENS.inkMuted },
    body1: { fontSize: 14 },
    body2: { fontSize: 13.5, lineHeight: 1.65 },
    caption: { fontSize: 12, lineHeight: 1.6 },
    button: { fontSize: 13, fontWeight: 600, letterSpacing: 0 },
  },
  components: {
    MuiCssBaseline: {
      styleOverrides: {
        body: {
          backgroundColor: TOKENS.canvas,
          backgroundImage: 'none',
          backgroundAttachment: 'fixed',
          color: TOKENS.ink,
          WebkitFontSmoothing: 'antialiased',
        },
        '::selection': { background: 'rgba(27,58,107,0.20)' },
      },
    },
    MuiPaper: {
      defaultProps: { elevation: 0 },
      styleOverrides: {
        root: {
          backgroundImage: 'none',
          border: `1px solid ${TOKENS.line}`,
          borderRadius: 16,
        },
        outlined: { border: `1px solid ${TOKENS.line}`, boxShadow: 'none' },
      },
    },
    MuiButton: {
      defaultProps: { disableElevation: true },
      styleOverrides: {
        root: {
          textTransform: 'none',
          borderRadius: 10,
          fontWeight: 600,
          paddingInline: 14,
          minHeight: 34,
          whiteSpace: 'nowrap',
        },
        sizeSmall: { minHeight: 30, paddingInline: 11, fontSize: 12.5 },
        containedPrimary: {
          backgroundImage: 'none',
          backgroundColor: TOKENS.primary,
          boxShadow: 'none',
          '&:hover': { backgroundColor: TOKENS.primaryDeep },
          '&.Mui-disabled': {
            backgroundColor: '#eef2f9',
            color: '#aab6c9',
            boxShadow: 'none',
          },
        },
        containedError: {
          '&.Mui-disabled': {
            backgroundImage: 'none',
            backgroundColor: '#eef2f9',
            color: '#aab6c9',
          },
        },
        outlined: {
          borderColor: TOKENS.lineStrong,
          color: '#3d5a7a',
          background: '#fff',
          '&:hover': { borderColor: TOKENS.primary, background: TOKENS.primarySoft, color: TOKENS.primaryDeep },
        },
        text: { '&:hover': { background: 'rgba(27,58,107,0.08)' } },
      },
    },
    MuiIconButton: {
      styleOverrides: { root: { borderRadius: 10 } },
    },
    MuiOutlinedInput: {
      styleOverrides: {
        root: {
          borderRadius: 10,
          backgroundColor: '#fff',
          fontSize: 13.5,
          transition: 'box-shadow .18s ease, border-color .18s ease',
          '& fieldset': { borderColor: TOKENS.lineStrong },
          '&:hover fieldset': { borderColor: '#c3d2e5' },
          '&.Mui-focused': { boxShadow: '0 0 0 3px rgba(27,58,107,0.14)' },
          '&.Mui-focused fieldset': { borderColor: TOKENS.primary, borderWidth: 1 },
        },
        inputSizeSmall: { paddingTop: 8, paddingBottom: 8 },
      },
    },
    MuiInputLabel: {
      // 注意：MUI 的收缩态还会乘 scale(0.75)，这里保持 15 才能得到约 11px 的可读标签
      styleOverrides: { root: { fontSize: 15, color: TOKENS.inkMuted } },
    },
    MuiFormHelperText: { styleOverrides: { root: { fontSize: 12, marginLeft: 2 } } },
    MuiChip: {
      styleOverrides: {
        root: { borderRadius: 8, fontWeight: 550, fontSize: 12 },
        sizeSmall: { height: 24 },
        outlined: { borderColor: TOKENS.lineStrong, backgroundColor: '#fff' },
      },
    },
    MuiTableContainer: { styleOverrides: { root: { borderRadius: 14 } } },
    MuiTable: { styleOverrides: { root: { borderCollapse: 'separate', borderSpacing: 0 } } },
    MuiTableHead: {
      styleOverrides: {
        root: {
          '& .MuiTableCell-root': {
            backgroundColor: '#f9fbfd',
            color: TOKENS.inkMuted,
            fontWeight: 600,
            fontSize: 12,
            letterSpacing: '0.02em',
            borderBottom: `1px solid ${TOKENS.line}`,
            whiteSpace: 'nowrap',
          },
        },
      },
    },
    MuiTableCell: {
      styleOverrides: {
        root: { borderBottom: `1px solid ${TOKENS.line}`, padding: '10px 14px', fontSize: 13 },
        sizeSmall: { padding: '9px 12px' },
      },
    },
    MuiTableRow: {
      styleOverrides: {
        root: {
          '&.Mui-selected': { backgroundColor: alpha(TOKENS.primary, 0.09) },
          '&.Mui-selected:hover': { backgroundColor: alpha(TOKENS.primary, 0.14) },
        },
      },
    },
    MuiTabs: {
      styleOverrides: {
        root: { minHeight: 44 },
        indicator: { height: 3, borderRadius: 3, backgroundColor: TOKENS.primary },
        flexContainer: { gap: 4 },
      },
    },
    MuiTab: {
      styleOverrides: {
        root: {
          textTransform: 'none',
          fontWeight: 600,
          fontSize: 13.5,
          minHeight: 44,
          minWidth: 0,
          paddingInline: 16,
          borderRadius: 10,
          color: TOKENS.inkMuted,
          '&.Mui-selected': { color: TOKENS.primaryDeep },
        },
      },
    },
    MuiDialog: {
      styleOverrides: {
        paper: { borderRadius: 20, border: 'none', boxShadow: '0 32px 80px -32px rgba(30,54,86,0.35)' },
      },
    },
    MuiDialogTitle: { styleOverrides: { root: { fontSize: 17, fontWeight: 700, paddingBottom: 8 } } },
    MuiAlert: {
      styleOverrides: {
        root: { borderRadius: 12, fontSize: 13, alignItems: 'flex-start', border: '1px solid transparent' },
        standardInfo: { backgroundColor: '#e9eef6', borderColor: '#cfd9e8', color: '#2a4d80' },
        standardSuccess: { backgroundColor: '#e7f7f0', borderColor: '#c4ead9', color: '#217a5c' },
        standardWarning: { backgroundColor: '#fdf5e6', borderColor: '#f0d9a6', color: '#8a5d15' },
        standardError: { backgroundColor: '#fdf0e9', borderColor: '#f6cfc0', color: '#b4542f' },
        outlined: { borderColor: TOKENS.line },
        message: { paddingTop: 1 },
      },
    },
    MuiTooltip: {
      styleOverrides: {
        tooltip: { backgroundColor: '#33445c', fontSize: 12, borderRadius: 8, padding: '6px 10px' },
        arrow: { color: '#33445c' },
      },
    },
    MuiSkeleton: { styleOverrides: { root: { borderRadius: 12, backgroundColor: 'rgba(163,174,189,0.20)' } } },
    MuiLinearProgress: {
      styleOverrides: { root: { height: 6, borderRadius: 99, backgroundColor: 'rgba(27,58,107,0.14)' }, bar: { borderRadius: 99, backgroundColor: TOKENS.primary } },
    },
    MuiSwitch: {
      styleOverrides: {
        root: { padding: 8 },
        switchBase: { '&.Mui-checked + .MuiSwitch-track': { backgroundColor: TOKENS.primary, opacity: 1 } },
        track: { borderRadius: 99, backgroundColor: '#cbd5e1', opacity: 1 },
      },
    },
    MuiDivider: { styleOverrides: { root: { borderColor: TOKENS.line } } },
    MuiListItemButton: {
      styleOverrides: { root: { borderRadius: 10, marginInline: 8, marginBlock: 2 } },
    },
    MuiSnackbarContent: { styleOverrides: { root: { borderRadius: 12 } } },
    MuiFormControlLabel: { styleOverrides: { label: { fontSize: 13 } } },
  },
};

export const theme = createTheme(themeOptions);
