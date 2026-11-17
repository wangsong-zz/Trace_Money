/** 配置中心：账户与安全 / 邮箱与规则 / 分类规则 / 检测参数 / 密码本。
 *
 * Tab 索引：0=账户与安全（新增，首位）、1=邮箱与规则、2=分类规则、
 * 3=检测参数、4=密码本。深链 ``/settings?tab=account#mail`` 选中索引 0
 * 并滚动到「邮箱设置」锚点（由 AccountSecurity 内的 ``#mail`` 承载）。
 *
 * 硬约束：授权码与凭据绝不明文回显（只展示 secret_configured / has_value）；
 * 所有删除、批量重算、全量重扫走 ConfirmDialog 二次确认；子页统一四态。
 */

import { useCallback, useEffect, useState } from 'react';
import { useLocation, useSearchParams } from 'react-router-dom';
import Alert from '@mui/material/Alert';
import Box from '@mui/material/Box';
import Button from '@mui/material/Button';
import Chip from '@mui/material/Chip';
import Dialog from '@mui/material/Dialog';
import DialogActions from '@mui/material/DialogActions';
import DialogContent from '@mui/material/DialogContent';
import DialogTitle from '@mui/material/DialogTitle';
import FormControlLabel from '@mui/material/FormControlLabel';
import MenuItem from '@mui/material/MenuItem';
import Paper from '@mui/material/Paper';
import Switch from '@mui/material/Switch';
import Tab from '@mui/material/Tab';
import Table from '@mui/material/Table';
import TableBody from '@mui/material/TableBody';
import TableCell from '@mui/material/TableCell';
import TableContainer from '@mui/material/TableContainer';
import TableHead from '@mui/material/TableHead';
import TableRow from '@mui/material/TableRow';
import Tabs from '@mui/material/Tabs';
import TextField from '@mui/material/TextField';
import Tooltip from '@mui/material/Tooltip';
import Typography from '@mui/material/Typography';
import AddIcon from '@mui/icons-material/Add';
import DeleteIcon from '@mui/icons-material/Delete';
import EditIcon from '@mui/icons-material/Edit';
import PlayArrowIcon from '@mui/icons-material/PlayArrow';
import RefreshIcon from '@mui/icons-material/Refresh';
import SaveIcon from '@mui/icons-material/Save';
import SearchIcon from '@mui/icons-material/Search';
import VpnKeyIcon from '@mui/icons-material/VpnKey';
import {
  CATEGORIES,
  STAT_CALIBER_FALLBACK,
  applyCategoryRules,
  createCategoryRule,
  DEFAULT_CATEGORY,
  deleteCategoryRule,
  deleteSecret,
  emitDataChanged,
  emitToast,
  getSettings,
  listCategoryRules,
  listSecrets,
  previewCategoryRule,
  putSecret,
  scanDuplicates,
  updateCategoryRule,
  updateSettings,
  type Category,
  type CategoryRule,
  type CategoryRuleInput,
  type CategoryRulePreview,
  type SecretItem,
  type SettingsData,
  type SettingsPatch,
} from '../api';
import { ConfirmDialog, StatePanel } from '../components/Common';
import { PageHeader } from '../components/UI';
import AccountSecurity from './AccountSecurity';
import MailAccountForm, { formatInterval } from './MailAccountForm';

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function notifySuccess(message: string): void {
  emitToast(message, 'success');
}

// ---------------------------------------------------------------------------
// 1. 分类规则
// ---------------------------------------------------------------------------
const EMPTY_CATEGORY_RULE: CategoryRuleInput = {
  keyword: '',
  category: DEFAULT_CATEGORY,
  priority: 100,
  enabled: true,
};

function CategoryRulesTab() {
  const [rules, setRules] = useState<CategoryRule[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [dialogOpen, setDialogOpen] = useState(false);
  const [editing, setEditing] = useState<CategoryRule | null>(null);
  const [ruleForm, setRuleForm] = useState<CategoryRuleInput>(EMPTY_CATEGORY_RULE);
  const [saving, setSaving] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<CategoryRule | null>(null);
  const [applyOpen, setApplyOpen] = useState(false);
  const [applying, setApplying] = useState(false);
  const [preview, setPreview] = useState<CategoryRulePreview | null>(null);
  const [previewing, setPreviewing] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      setRules(await listCategoryRules());
    } catch (caught) {
      setError(`分类规则加载失败：${errorText(caught)}`);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const openDialog = (rule: CategoryRule | null) => {
    setEditing(rule);
    setRuleForm(rule ? {
      keyword: rule.keyword,
      category: rule.category,
      priority: rule.priority,
      enabled: rule.enabled,
    } : EMPTY_CATEGORY_RULE);
    setDialogOpen(true);
  };

  const doSave = async () => {
    if (!ruleForm.keyword.trim()) {
      emitToast('关键词不能为空', 'warning');
      return;
    }
    setSaving(true);
    try {
      if (editing) {
        await updateCategoryRule(editing.id, ruleForm);
      } else {
        await createCategoryRule(ruleForm);
      }
      setRules(await listCategoryRules());
      setDialogOpen(false);
      notifySuccess(editing ? '分类规则已更新' : '分类规则已新增');
    } catch (caught) {
      emitToast(`规则保存失败：${errorText(caught)}`, 'error');
    } finally {
      setSaving(false);
    }
  };

  const doDelete = async () => {
    const target = deleteTarget;
    setDeleteTarget(null);
    if (!target) return;
    try {
      await deleteCategoryRule(target.id);
      setRules(await listCategoryRules());
      notifySuccess(`已删除分类规则 ${target.id}`);
    } catch (caught) {
      emitToast(`删除失败：${errorText(caught)}`, 'error');
    }
  };

  const doPreview = async (rule: CategoryRule) => {
    setPreviewing(true);
    setPreview(null);
    try {
      setPreview(await previewCategoryRule(rule.keyword, rule.category));
    } catch (caught) {
      emitToast(`命中预览失败：${errorText(caught)}`, 'error');
    } finally {
      setPreviewing(false);
    }
  };

  const doApply = async () => {
    setApplying(true);
    setApplyOpen(false);
    try {
      const result = await applyCategoryRules();
      setRules(await listCategoryRules());
      notifySuccess(`批量重算完成：更新 ${result.updated_rows} 行（category_manual=1 的手工分类不会被覆盖）`);
      emitDataChanged();
    } catch (caught) {
      emitToast(`批量重算失败：${errorText(caught)}`, 'error');
    } finally {
      setApplying(false);
    }
  };

  return (
    <StatePanel loading={loading} error={error} empty={false} onRetry={() => void load()}>
      <Box className="flex flex-col gap-3">
        <Alert severity="warning" sx={{ fontSize: 12 }}>
          批量重算只把启用规则应用到 <strong>category_manual=0</strong> 的交易，
          <strong>绝不覆盖用户在明细页手工设定的分类（category_manual=1）</strong>；
          重算只改分类，不新增 / 删除任何交易行，统计口径仍唯一走 v_effective_transactions 视图。
        </Alert>
        <Box className="flex flex-wrap items-center gap-2">
          <Button variant="contained" size="small" startIcon={<AddIcon />} onClick={() => openDialog(null)}>新增规则</Button>
          <Button variant="outlined" size="small" startIcon={<PlayArrowIcon />} disabled={applying} onClick={() => setApplyOpen(true)}>
            {applying ? '重算中…' : '批量重算'}
          </Button>
          <Button size="small" startIcon={<RefreshIcon />} onClick={() => void load()}>刷新</Button>
        </Box>

        <StatePanel loading={false} error="" empty={rules.length === 0} emptyText="暂无分类规则，可新增「关键词 → 分类」映射。">
          <TableContainer component={Paper} variant="outlined">
            <Table size="small">
              <TableHead>
                <TableRow>
                  <TableCell>关键词</TableCell><TableCell>目标分类</TableCell>
                  <TableCell align="right">优先级</TableCell><TableCell align="right">命中次数</TableCell>
                  <TableCell>来源</TableCell><TableCell>启用</TableCell><TableCell>操作</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {rules.map((rule) => (
                  <TableRow key={rule.id}>
                    <TableCell>{rule.keyword}</TableCell>
                    <TableCell><Chip size="small" variant="outlined" label={rule.category} /></TableCell>
                    <TableCell align="right">{rule.priority}</TableCell>
                    <TableCell align="right">{rule.hit_count}</TableCell>
                    <TableCell>{rule.source}</TableCell>
                    <TableCell>{rule.enabled ? '是' : '否'}</TableCell>
                    <TableCell>
                      <Box className="flex flex-wrap gap-1">
                        <Button size="small" startIcon={<SearchIcon />} disabled={previewing} onClick={() => void doPreview(rule)}>命中预览</Button>
                        <Button size="small" startIcon={<EditIcon />} onClick={() => openDialog(rule)}>编辑</Button>
                        <Button size="small" color="error" startIcon={<DeleteIcon />} onClick={() => setDeleteTarget(rule)}>删除</Button>
                      </Box>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
        </StatePanel>

        {preview && (
          <Alert severity="info">
            关键词「{preview.keyword}」→ {preview.category}：命中 {preview.matched_count} 条。
            {preview.samples.length > 0 && (
              <Box component="span" className="ml-2">
                样本：{preview.samples.slice(0, 3).map((item) => `${item.merchant || item.title}（¥${item.amount}）`).join('、')}
              </Box>
            )}
          </Alert>
        )}
      </Box>

      <Dialog open={dialogOpen} onClose={() => setDialogOpen(false)} maxWidth="sm" fullWidth>
        <DialogTitle>{editing ? '编辑分类规则' : '新增分类规则'}</DialogTitle>
        <DialogContent>
          <Box className="mt-1 flex flex-col gap-3">
            <TextField size="small" label="关键词（商户 / 标题子串）" value={ruleForm.keyword} onChange={(event) => setRuleForm({ ...ruleForm, keyword: event.target.value })} />
            <TextField
              select size="small" label="映射分类" value={ruleForm.category}
              onChange={(event) => setRuleForm({ ...ruleForm, category: event.target.value as Category })}
            >
              {CATEGORIES.map((category) => <MenuItem key={category} value={category}>{category}</MenuItem>)}
            </TextField>
            <TextField size="small" type="number" label="优先级（小的先匹配）" value={ruleForm.priority} onChange={(event) => setRuleForm({ ...ruleForm, priority: Number(event.target.value) })} />
            <FormControlLabel
              control={<Switch checked={ruleForm.enabled} onChange={(event) => setRuleForm({ ...ruleForm, enabled: event.target.checked })} />}
              label="启用该规则"
            />
          </Box>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setDialogOpen(false)}>取消</Button>
          <Button variant="contained" disabled={saving} onClick={() => void doSave()}>{saving ? '保存中…' : '保存'}</Button>
        </DialogActions>
      </Dialog>

      <ConfirmDialog
        open={deleteTarget !== null}
        title="确认删除该分类规则？"
        description={`关键词「${deleteTarget?.keyword ?? ''}」将被删除；已落库的交易分类不会回退，也不删除任何交易行。`}
        danger confirmLabel="删除"
        onConfirm={() => void doDelete()}
        onCancel={() => setDeleteTarget(null)}
      />
      <ConfirmDialog
        open={applyOpen}
        title="确认批量重算分类？"
        description="将按启用规则重算所有 category_manual=0 的交易分类；category_manual=1 的手工分类保持不变，交易行零增删。建议先在上方做「命中预览」。"
        confirmLabel="开始重算"
        onConfirm={() => void doApply()}
        onCancel={() => setApplyOpen(false)}
      />
    </StatePanel>
  );
}

// ---------------------------------------------------------------------------
// 2. 检测参数
// ---------------------------------------------------------------------------
interface DetectionForm {
  time_window_days: number;
  similarity_threshold: number;
  same_source_penalty: number;
  weights: Record<string, number>;
  ocr_provider: string;
  ocr_timeout_seconds: number;
  ocr_unload_after_seconds: number;
  mail_pull_interval_minutes: number;
  zip_auto_crack: boolean;
}

const WEIGHT_FIELDS: Array<{ key: string; label: string; fallback: number }> = [
  { key: 'w_amount', label: '金额权重 w_amount', fallback: 0.30 },
  { key: 'w_time', label: '时间权重 w_time', fallback: 0.15 },
  { key: 'w_text', label: '文本权重 w_text', fallback: 0.30 },
  { key: 'w_cross', label: '跨源权重 w_cross', fallback: 0.20 },
  { key: 'w_method', label: '支付方式权重 w_method', fallback: 0.05 },
];

function formFromSettings(settings: SettingsData): DetectionForm {
  return {
    time_window_days: settings.time_window_days,
    similarity_threshold: settings.similarity_threshold,
    same_source_penalty: settings.same_source_penalty,
    weights: { ...settings.weights },
    ocr_provider: settings.ocr_provider,
    ocr_timeout_seconds: settings.ocr_timeout_seconds,
    ocr_unload_after_seconds: settings.ocr_unload_after_seconds,
    mail_pull_interval_minutes: settings.mail_pull_interval_minutes,
    zip_auto_crack: settings.zip_auto_crack,
  };
}

function DetectionTab() {
  const [settings, setSettings] = useState<SettingsData | null>(null);
  const [form, setForm] = useState<DetectionForm | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);
  const [rescanOpen, setRescanOpen] = useState(false);
  const [rescanning, setRescanning] = useState(false);
  const [rescanNotice, setRescanNotice] = useState('');

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const data = await getSettings();
      setSettings(data);
      setForm(formFromSettings(data));
    } catch (caught) {
      setError(`检测参数加载失败：${errorText(caught)}`);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const doSave = async () => {
    if (!form) return;
    setSaving(true);
    try {
      const patch: SettingsPatch = {
        time_window_days: form.time_window_days,
        similarity_threshold: form.similarity_threshold,
        same_source_penalty: form.same_source_penalty,
        weights: form.weights,
        ocr_provider: form.ocr_provider,
        ocr_timeout_seconds: form.ocr_timeout_seconds,
        ocr_unload_after_seconds: form.ocr_unload_after_seconds,
        mail_pull_interval_minutes: form.mail_pull_interval_minutes,
        zip_auto_crack: form.zip_auto_crack,
      };
      const updated = await updateSettings(patch);
      setSettings(updated);
      setForm(formFromSettings(updated));
      notifySuccess('检测参数已保存；请点击「触发全量重扫」使新阈值生效');
    } catch (caught) {
      emitToast(`参数保存失败：${errorText(caught)}`, 'error');
    } finally {
      setSaving(false);
    }
  };

  const doRescan = async () => {
    setRescanOpen(false);
    setRescanning(true);
    setRescanNotice('');
    try {
      const result = await scanDuplicates('full');
      const text = `全量重扫完成：扫描 ${result.scanned} 行，疑似对 ${result.candidates} 组，`
        + `新建重复组 ${result.new_groups} 组；满足硬条件的组已自动合并，交易行零写入、不删除任何原始行。`;
      setRescanNotice(text);
      notifySuccess(text);
      emitDataChanged();
    } catch (caught) {
      const text = `全量重扫失败：${errorText(caught)}`;
      setRescanNotice(text);
      emitToast(text, 'error');
    } finally {
      setRescanning(false);
    }
  };

  const weightSum = WEIGHT_FIELDS.reduce(
    (total, field) => total + (form?.weights[field.key] ?? field.fallback),
    0,
  );

  return (
    <StatePanel
      loading={loading} error={error}
      empty={!loading && !error && form === null}
      emptyText="检测参数为空，请重试加载。"
      onRetry={() => void load()}
    >
      {form && (
        <Box className="flex flex-col gap-3">
          <Alert severity="info" sx={{ fontSize: 12 }}>
            统计口径唯一走 <strong>v_effective_transactions</strong> 视图：{settings?.stat_caliber_text || STAT_CALIBER_FALLBACK}
          </Alert>
          <Alert severity="warning" sx={{ fontSize: 12 }}>
            环境变量（如 BILL_ANALYZER_TIME_WINDOW_DAYS）优先级高于本页设置；
            若保存后数值未变化，请检查启动环境变量。修改阈值不会自动重扫，必须手动触发全量重扫。
          </Alert>

          <Paper className="p-4" variant="outlined">
            <Typography variant="subtitle1" className="mb-2">重复检测参数</Typography>
            <Box className="grid grid-cols-1 gap-3 md:grid-cols-3">
              <TextField
                size="small" type="number" label="时间窗口（天，0~90）" value={form.time_window_days}
                onChange={(event) => setForm({ ...form, time_window_days: Number(event.target.value) })}
                helperText="默认 3 天"
              />
              <TextField
                size="small" type="number" label="相似度阈值（0~1）" value={form.similarity_threshold}
                onChange={(event) => setForm({ ...form, similarity_threshold: Number(event.target.value) })}
                helperText="默认 0.75"
                inputProps={{ step: 0.05, min: 0, max: 1 }}
              />
              <TextField
                size="small" type="number" label="同源惩罚系数（0~1）" value={form.same_source_penalty}
                onChange={(event) => setForm({ ...form, same_source_penalty: Number(event.target.value) })}
                helperText="默认 0.85"
                inputProps={{ step: 0.05, min: 0, max: 1 }}
              />
            </Box>
            <Typography variant="subtitle2" className="mt-4 mb-1">5 项评分权重（建议合计 1.00）</Typography>
            <Box className="grid grid-cols-1 gap-3 md:grid-cols-3">
              {WEIGHT_FIELDS.map((field) => (
                <TextField
                  key={field.key}
                  size="small" type="number" label={field.label}
                  value={form.weights[field.key] ?? field.fallback}
                  onChange={(event) => setForm({
                    ...form,
                    weights: { ...form.weights, [field.key]: Number(event.target.value) },
                  })}
                  inputProps={{ step: 0.05, min: 0, max: 1 }}
                />
              ))}
            </Box>
            <Typography variant="caption" color="text.secondary" className="mt-1">
              当前合计：{weightSum.toFixed(2)} · 默认 0.30 / 0.15 / 0.30 / 0.20 / 0.05
            </Typography>
          </Paper>

          <Paper className="p-4" variant="outlined">
            <Typography variant="subtitle1" className="mb-2">OCR 与拉取运行参数</Typography>
            <Box className="grid grid-cols-1 gap-3 md:grid-cols-3">
              <TextField
                select size="small" label="OCR 引擎（ocr_provider）" value={form.ocr_provider}
                onChange={(event) => setForm({ ...form, ocr_provider: event.target.value })}
                helperText="也可用环境变量 BILL_ANALYZER_OCR_PROVIDER 覆盖"
              >
                <MenuItem value="rapidocr">RapidOCR（默认）</MenuItem>
                <MenuItem value="tesseract">Tesseract</MenuItem>
              </TextField>
              <TextField
                size="small" type="number" label="单张超时（秒）" value={form.ocr_timeout_seconds}
                onChange={(event) => setForm({ ...form, ocr_timeout_seconds: Number(event.target.value) })}
                helperText="默认 10s"
              />
              <TextField
                size="small" type="number" label="空闲卸载（秒）" value={form.ocr_unload_after_seconds}
                onChange={(event) => setForm({ ...form, ocr_unload_after_seconds: Number(event.target.value) })}
                helperText="默认 300s，模型懒加载 / 并发 1"
              />
              <TextField
                size="small" type="number" label="邮件拉取周期（分钟）" value={form.mail_pull_interval_minutes}
                onChange={(event) => setForm({ ...form, mail_pull_interval_minutes: Number(event.target.value) })}
                helperText={`约 ${formatInterval(form.mail_pull_interval_minutes)}；2880 = 2 天`}
              />
              <FormControlLabel
                className="md:col-span-2"
                control={(
                  <Switch
                    checked={form.zip_auto_crack}
                    onChange={(event) => setForm({ ...form, zip_auto_crack: event.target.checked })}
                  />
                )}
                label={(
                  <Box>
                    <Typography variant="body2">自动恢复加密账单口令</Typography>
                    <Typography variant="caption" color="text.secondary">
                      支付宝 / 微信的 zip 口令只在 App 消息里推送，邮件里没有；开启后本地穷举 6 位数字口令，不用人工抄录
                    </Typography>
                  </Box>
                )}
              />
            </Box>
          </Paper>

          <Box className="flex flex-wrap items-center gap-2">
            <Button variant="contained" size="small" startIcon={<SaveIcon />} disabled={saving} onClick={() => void doSave()}>
              {saving ? '保存中…' : '保存参数'}
            </Button>
            <Button variant="outlined" size="small" startIcon={<PlayArrowIcon />} disabled={rescanning} onClick={() => setRescanOpen(true)}>
              {rescanning ? '重扫中…' : '触发全量重扫'}
            </Button>
            <Button size="small" startIcon={<RefreshIcon />} onClick={() => void load()}>重新读取</Button>
          </Box>
          {rescanNotice && <Alert severity="info">{rescanNotice}</Alert>}
        </Box>
      )}

      <ConfirmDialog
        open={rescanOpen}
        title="确认触发全量重扫？"
        description="按当前时间窗口 / 阈值 / 权重重新检测全部有效交易；满足硬条件的组直接自动合并，其余只生成待审核的疑似重复组；交易行零写入、不删除任何原始行，已有审核结论保留。"
        confirmLabel="开始全量重扫"
        onConfirm={() => void doRescan()}
        onCancel={() => setRescanOpen(false)}
      />
    </StatePanel>
  );
}

// ---------------------------------------------------------------------------
// 3. 密码本
// ---------------------------------------------------------------------------
function SecretsTab() {
  const [items, setItems] = useState<SecretItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [dialogOpen, setDialogOpen] = useState(false);
  const [secretKey, setSecretKey] = useState('');
  const [secretValue, setSecretValue] = useState('');
  const [saving, setSaving] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<SecretItem | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      setItems(await listSecrets());
    } catch (caught) {
      setError(`密码本加载失败：${errorText(caught)}`);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const doSave = async () => {
    if (!secretKey.trim()) {
      emitToast('凭据名称不能为空', 'warning');
      return;
    }
    if (!secretValue) {
      emitToast('凭据值不能为空', 'warning');
      return;
    }
    setSaving(true);
    try {
      await putSecret({ key: secretKey.trim(), value: secretValue });
      setSecretKey('');
      setSecretValue('');
      setDialogOpen(false);
      setItems(await listSecrets());
      notifySuccess('凭据已加密保存（界面不回显明文）');
    } catch (caught) {
      emitToast(`凭据保存失败：${errorText(caught)}`, 'error');
    } finally {
      setSaving(false);
    }
  };

  const doDelete = async () => {
    const target = deleteTarget;
    setDeleteTarget(null);
    if (!target) return;
    try {
      await deleteSecret(target.key);
      setItems(await listSecrets());
      notifySuccess(`已删除凭据 ${target.key}`);
    } catch (caught) {
      emitToast(`删除失败：${errorText(caught)}`, 'error');
    }
  };

  return (
    <StatePanel loading={loading} error={error} empty={false} onRetry={() => void load()}>
      <Box className="flex flex-col gap-3">
        <Alert severity="info" sx={{ fontSize: 12 }}>
          密码本用于加密 ZIP / PDF 附件解密兜底（微信 / 支付宝 ZIP、招行 PDF）。
          值以 Fernet 本地加密写入 data/，接口只返回 key 与 has_value，
          <strong>绝不明文回显</strong>；密钥 data/.secret_key 必须与 bill.db 一起备份。
        </Alert>
        <Box className="flex flex-wrap gap-2">
          <Button variant="contained" size="small" startIcon={<AddIcon />} onClick={() => setDialogOpen(true)}>新增凭据</Button>
          <Button size="small" startIcon={<RefreshIcon />} onClick={() => void load()}>刷新</Button>
        </Box>
        <StatePanel loading={false} error="" empty={items.length === 0} emptyText="密码本为空；导入加密附件时也可在导入中心临时填写密码。">
          <TableContainer component={Paper} variant="outlined">
            <Table size="small">
              <TableHead>
                <TableRow>
                  <TableCell>凭据名称（key）</TableCell><TableCell>是否已配置</TableCell>
                  <TableCell>更新时间</TableCell><TableCell>操作</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {items.map((item) => (
                  <TableRow key={item.key}>
                    <TableCell><Box className="flex items-center gap-1"><VpnKeyIcon fontSize="small" color="action" />{item.key}</Box></TableCell>
                    <TableCell>
                      <Chip size="small" variant="outlined" color={item.has_value ? 'success' : 'default'} label={item.has_value ? '已配置（不回显）' : '未配置'} />
                    </TableCell>
                    <TableCell>{item.updated_at || '—'}</TableCell>
                    <TableCell>
                      <Button size="small" color="error" startIcon={<DeleteIcon />} onClick={() => setDeleteTarget(item)}>删除</Button>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
        </StatePanel>
      </Box>

      <Dialog open={dialogOpen} onClose={() => setDialogOpen(false)} maxWidth="sm" fullWidth>
        <DialogTitle>新增 / 覆盖凭据</DialogTitle>
        <DialogContent>
          <Box className="mt-1 flex flex-col gap-3">
            <TextField size="small" label="凭据名称（key）" value={secretKey} onChange={(event) => setSecretKey(event.target.value)} helperText="同名会覆盖已有密文" />
            <TextField size="small" type="password" label="凭据值（密码）" value={secretValue} onChange={(event) => setSecretValue(event.target.value)} helperText="保存后输入框立即清空，界面不会回显" />
          </Box>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => { setDialogOpen(false); setSecretValue(''); }}>取消</Button>
          <Button variant="contained" disabled={saving} onClick={() => void doSave()}>{saving ? '保存中…' : '加密保存'}</Button>
        </DialogActions>
      </Dialog>

      <ConfirmDialog
        open={deleteTarget !== null}
        title="确认删除该凭据？"
        description={`凭据「${deleteTarget?.key ?? ''}」的密文将被移除；后续解密同名加密附件需重新录入密码。已导入的账单不受影响。`}
        danger confirmLabel="删除"
        onConfirm={() => void doDelete()}
        onCancel={() => setDeleteTarget(null)}
      />
    </StatePanel>
  );
}

// ---------------------------------------------------------------------------
// 配置中心容器
// ---------------------------------------------------------------------------
export default function Settings() {
  const [searchParams] = useSearchParams();
  const location = useLocation();
  const [tab, setTab] = useState(0);
  const [caliberText, setCaliberText] = useState(STAT_CALIBER_FALLBACK);

  useEffect(() => {
    let active = true;
    getSettings()
      .then((data) => {
        if (active && data.stat_caliber_text) setCaliberText(data.stat_caliber_text);
      })
      .catch(() => {
        // 接口不可用时保留内置兜底文案
      });
    return () => { active = false; };
  }, []);

  // 深链只在挂载时解析一次：避免之后用户切换 Tab 被 ?tab=account 拉回索引 0。
  useEffect(() => {
    if (searchParams.get('tab') === 'account') setTab(0);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // #mail 锚点：等 Tab 0 的异步内容渲染出来后再滚动。
  useEffect(() => {
    if (location.hash !== '#mail') return undefined;
    const timer = window.setTimeout(() => {
      document.getElementById('mail')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }, 220);
    return () => window.clearTimeout(timer);
  }, [location.hash]);

  return (
    <Box className="flex flex-col gap-4">
      <PageHeader
        title="配置中心"
        description="账户与安全、邮箱拉取、分类规则、检测阈值与密码本都在这里维护；凭据只在本机加密保存，接口永不明文回显。"
        badge={
          <Tooltip title={caliberText} arrow placement="bottom">
            <Chip
              size="small"
              label="统计口径说明"
              sx={{ background: '#f0fdf9', color: '#047857', border: '1px solid #d1fae5', fontWeight: 600, cursor: 'help' }}
            />
          </Tooltip>
        }
      />
      <Box className="surface px-2 pt-1">
        <Tabs
          value={tab}
          onChange={(_, value: number) => setTab(value)}
          variant="scrollable"
          scrollButtons="auto"
        >
          <Tab label="账户与安全" />
          <Tab label="邮箱与规则" />
          <Tab label="分类规则" />
          <Tab label="检测参数" />
          <Tab label="密码本" />
        </Tabs>
      </Box>
      {tab === 0 && <AccountSecurity />}
      {tab === 1 && <MailAccountForm />}
      {tab === 2 && <CategoryRulesTab />}
      {tab === 3 && <DetectionTab />}
      {tab === 4 && <SecretsTab />}
    </Box>
  );
}
