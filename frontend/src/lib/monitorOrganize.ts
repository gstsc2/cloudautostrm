import type { MonitorDirLayout, MonitorPostAction, OrganizeRunStats } from '@/types/monitorOrganize'
import { parseServerDate } from '@/lib/datetime'

/** 时间显示：后端返回 ISO 字符串（含无时区 naive UTC 自动补 Z），空值统一显示破折号 */
export function formatTime(value?: string | null): string {
  if (!value) return '—'
  const date = parseServerDate(value)
  if (!date) return String(value)
  return date.toLocaleString('zh-CN', { hour12: false })
}

export function formatDuration(start?: string | null, end?: string | null): string {
  if (!start || !end) return '—'
  const s = parseServerDate(start)
  const e = parseServerDate(end)
  if (!s || !e) return '—'
  const ms = e.getTime() - s.getTime()
  if (!Number.isFinite(ms) || ms < 0) return '—'
  const seconds = Math.round(ms / 1000)
  if (seconds < 60) return `${seconds} 秒`
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return `${minutes} 分 ${seconds % 60} 秒`
  return `${Math.floor(minutes / 60)} 时 ${minutes % 60} 分`
}

/** 轮询间隔（秒）→ 人类可读 */
export function pollText(seconds?: number | null): string {
  const value = Number(seconds ?? 0)
  if (!Number.isFinite(value) || value <= 0) return '不轮询'
  if (value < 60) return `${value} 秒`
  if (value % 3600 === 0) return `${value / 3600} 小时`
  if (value % 60 === 0) return `${value / 60} 分钟`
  return `${value} 秒`
}

export function modeText(mode?: string | null): string {
  return mode === 'apply' ? '直接执行' : '试运行'
}

export function mediaTypeText(mediaType?: string | null): string {
  const map: Record<string, string> = { auto: '自动', movie: '电影', tv: '剧集' }
  const key = String(mediaType || '')
  if (!key) return '—'
  return map[key] || key
}

export function stageText(stage?: string | null): string {
  const map: Record<string, string> = { rule: '规则', tmdb: 'TMDB', ai: 'AI', manual: '人工锁定', none: '未识别' }
  if (!stage) return '未知'
  return map[stage] || stage
}

export function actionText(action?: string | null): string {
  const map: Record<string, string> = { move: '移动', rename: '改名', skip: '跳过', none: '无动作' }
  const key = String(action || '')
  if (!key) return '—'
  return map[key] || key
}

export function runStatusText(status?: string | null): string {
  const map: Record<string, string> = {
    running: '运行中',
    success: '成功',
    partial: '部分成功',
    failed: '失败',
    stopped: '已停止',
  }
  const key = String(status || '')
  return map[key] || key || '未知'
}

/** 运行状态 → 全局 pill 类名（styles/globals.css 的 .pill--*） */
export function runStatusPill(status?: string | null): string {
  switch (status) {
    case 'success':
      return 'pill--success'
    case 'partial':
      return 'pill--warning'
    case 'failed':
      return 'pill--danger'
    case 'running':
      return 'pill--primary'
    default:
      return 'pill--muted'
  }
}

/** 计划明细行状态 → 全局 pill 类名 */
export function planStatusPill(status?: string | null): string {
  switch (status) {
    case 'applied':
      return 'pill--success'
    case 'failed':
      return 'pill--danger'
    case 'skipped':
      return 'pill--muted'
    case 'needs_confirm':
      return 'pill--warning'
    default:
      return 'pill--info'
  }
}

/** stats_json 是后端写的 JSON 字符串，解析失败就当没有 */
export function parseRunStats(raw?: string | null): OrganizeRunStats | null {
  if (!raw) return null
  try {
    const parsed = JSON.parse(raw) as unknown
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) return parsed as OrganizeRunStats
    return null
  } catch {
    return null
  }
}

/** 运行详情抽屉里的 12 格统计 */
export function runStatsTiles(stats: OrganizeRunStats | null): { label: string; value: string | number }[] {
  if (!stats) return []
  return [
    { label: '扫描目录', value: stats.dirs_scanned ?? 0 },
    { label: '扫描文件', value: stats.scanned_files ?? 0 },
    { label: '新增文件', value: stats.new_files ?? 0 },
    { label: '变化文件', value: stats.changed_files ?? 0 },
    { label: '作品数', value: stats.works ?? (stats.movies ?? 0) + (stats.tv ?? 0) },
    { label: '电影 / 剧集', value: `${stats.movies ?? 0} / ${stats.tv ?? 0}` },
    { label: '计划条目', value: stats.planned ?? 0 },
    { label: '待确认', value: stats.needs_confirm ?? 0 },
    { label: '已执行', value: stats.applied ?? 0 },
    { label: '跳过', value: stats.skipped ?? 0 },
    { label: '失败', value: stats.failed ?? 0 },
    { label: '错误数', value: stats.errors?.length ?? 0 },
  ]
}

/** 分类规则里的列表字段：数组 → "a,b" */
export function joinList(value: unknown): string {
  return Array.isArray(value) ? value.map((item) => String(item)).join(',') : ''
}

/** "a, b，c" → ['a','b','c']（中英文逗号、空白都算分隔） */
export function splitList(value: string): string[] {
  return String(value || '')
    .split(/[,，\s]+/)
    .map((item) => item.trim())
    .filter(Boolean)
}

// ---------------------------------------------------------------- 任务表单文案

/** 动作类型：move 移动+改名 / rename 原地改名 */
export function actionTypeText(actionType?: string | null): string {
  return actionType === 'rename' ? '原地重命名' : '移动到目标库'
}

const DIR_LAYOUTS: string[] = ['auto', 'flat', 'source', 'keep_category']

/** 老数据里的 rebuild 已并入 auto，未知值一律回落到 auto（否则提交会被后端 422） */
export function normalizeDirLayout(raw?: string | null): MonitorDirLayout {
  const key = String(raw || '')
  if (key === 'rebuild') return 'auto'
  return (DIR_LAYOUTS.includes(key) ? key : 'auto') as MonitorDirLayout
}

/** 目录布局 */
export function dirLayoutText(layout?: string | null): string {
  const map: Record<string, string> = {
    auto: '自动（分类/作品/季）',
    flat: '平铺（作品直接放目标库）',
    source: '沿用源目录结构',
    keep_category: '保留源分类一层',
  }
  const key = String(layout || '')
  if (!key) return '—'
  return map[key] || key
}

/** 洗版去重策略 */
export function dedupePolicyText(policy?: string | null): string {
  return policy === 'keep_best' ? '洗版只留最优版本' : '不处理'
}

/** 冲突策略文案 */
export function conflictPolicyText(policy?: string | null): string {
  const map: Record<string, string> = {
    skip: '跳过',
    redundant: '移入冗余区',
    upgrade: '智能洗版（旧版进冗余）',
    replace: '覆盖',
    coexist: '共存',
  }
  const key = String(policy || '')
  return map[key] || key || '跳过'
}

/** 执行后动作选项（勾选框顺序即此处顺序） */
export const POST_ACTION_OPTIONS: { value: MonitorPostAction; label: string }[] = [
  { value: 'strm', label: '生成 STRM' },
  { value: 'nfo', label: '生成 NFO' },
  { value: 'refresh', label: '刷新媒体库' },
  { value: 'notify', label: '发送通知' },
]

export function postActionText(action?: string | null): string {
  return POST_ACTION_OPTIONS.find((item) => item.value === action)?.label || String(action || '')
}

/** 后端 post_actions 可能是数组、JSON 字符串或 null，统一成合法子集 */
export function normalizePostActions(raw: unknown): MonitorPostAction[] {
  let list: unknown = raw
  if (typeof raw === 'string') {
    try {
      list = JSON.parse(raw)
    } catch {
      list = raw.split(/[,，\s]+/).filter(Boolean)
    }
  }
  if (!Array.isArray(list)) return []
  const allowed = POST_ACTION_OPTIONS.map((item) => item.value)
  return list
    .map((item) => String(item || '').trim())
    .filter((item): item is MonitorPostAction => allowed.includes(item as MonitorPostAction))
}

export function postActionsText(actions?: string[] | null): string {
  if (!actions || !actions.length) return '—'
  return actions.map((item) => postActionText(item)).join(' / ')
}
