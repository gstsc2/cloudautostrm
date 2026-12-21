import type { TaskExecutionItem, TaskItem } from '@/types/tasks'
import { detectDriveTypeByUrl, DRIVE_TYPE_LABELS } from '@/utils/driveType'

const labels = {
  execution: '转存执行',
  auto_search: '自动搜源',
  share_repair: '自动换链',
  magnet_fallback: '磁力兜底',
}

export function eventLabel(item: TaskExecutionItem) {
  return labels[item.event_kind ?? 'execution'] || '追剧活动'
}

export function isTransfer(item: TaskExecutionItem) {
  return item.id > 0 && (!item.event_kind || item.event_kind === 'execution')
}

function driveLabel(url: string) {
  const type = detectDriveTypeByUrl(url)
  return type ? DRIVE_TYPE_LABELS[type] : '分享链接'
}

// 旧记录的摘要、日志和标题共用同一条脱敏路径，链接仅保留网盘类型。
export function safeLogText(value: unknown): string {
  if (typeof value !== 'string') return ''
  return value.trim()
    .replace(/(?:分享|找到的)内容与剧集不符/g, '候选未通过核验')
    .replace(/^阶段=[\w.-]+[：:]\s*/, '')
    .replace(/(?:https?:\/\/|magnet:|ed2k:|ftp:\/\/|(?:[\w-]+\.)+[\w-]+\/)[^\s，。；、（）【】<>"']+/gi, driveLabel)
    .replace(/(?:提取码|访问码|密码|口令|提取密码|解压码|\b(?:share_?|access_?|receive_?)?code\b|sharepwd|pwd|pass(?:word|wd|code))["'】\]]?\s*(?:是|为|[:：=])?\s*["'【\[]?[\w-]+["'】\]]?/gi, '')
    .replace(/(?:reason(?:_code)?|stage)\s*[:=]\s*[\w.:-]+/gi, '')
    .replace(/\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b/gi, '')
    .replace(/[（(]\s*[）)]/g, '')
    .trim()
}

export function eventSummary(item: TaskExecutionItem, receipt = repairReceipt(item)) {
  if (receipt) return receipt.conclusion || receipt.summary || '候选核验结果见详情'
  const snap = item.adapter_snapshot
  const code = String(snap?.reason_code || snap?.reason || snap?.diff?.reason || '')
  const raw = item.message || ''
  if (/\bseason_unconfirmed\b/.test(raw + ' ' + item.run_log)) return candidateResults.get('season_unconfirmed')!
  const known = candidateResults.get(code)
  if (known) return known
  const message = safeLogText(raw)
  if (message && /[\u4e00-\u9fff]/.test(message)) return message
  const results: Record<string, string> = {
    success: '已完成', running: '正在进行', skipped: '已跳过', failed: '未成功', partial: '部分完成',
  }
  return eventLabel(item) + (results[item.status] ?? '暂无详情')
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === 'object' && !Array.isArray(value)
}

function parseDetail(value: unknown) {
  if (typeof value === 'string') {
    try { value = JSON.parse(value) } catch { return }
  }
  if (isRecord(value)) return value
}

const countLabels = {
  found: '搜到', previewed: '实际预览', entered_gate3: '进入核验',
  passed: '通过', skipped_or_rejected: '跳过或未通过',
}
const seasonLabels = new Map([
  ['file_explicit', '文件名明确季号'], ['explicit_file', '文件名明确季号'],
  ['root_dir_inherited', '目录季号继承'],
  ['unconfirmed', '季号未确认'], ['ambiguous', '季号冲突'],
])
const candidateResults = new Map([
  ['account_unavailable', '没有可用的目标账号或保存路径'],
  ['not_previewed', '未安排预览'],
  ['preview_unavailable', '未能预览到正片'],
  ['preview_incomplete', '预览不完整，暂时无法核验'],
  ['target_file_missing', '未找到要追的正片，未自动切换'],
  ['insufficient_work_evidence', '无法确认是同一部作品，未自动切换'],
  ['insufficient_episode_evidence', '未能确认集数或期数，未自动切换'],
  ['insufficient_season_evidence', '季号未确认，未自动切换'],
  ['season_mismatch', '季号与要追的季不符，未自动切换'],
  ['evidence_conflict', '标题和文件中的季号冲突，未自动切换'],
  ['content_mismatch', '已核验，内容不匹配，未自动切换'],
  ['season_unconfirmed', '预览成功但季号未确认，未自动切换'],
  ['identity_mismatch', '已核验，内容不匹配，未自动切换'],
  ['season_ambiguous', '季号冲突，未自动切换'],
  ['preview_failed', '预览失败，未自动切换'],
  ['downgrade_blocked', '画质较低，已保留原链接'],
  ['not_higher', '画质或进度没有提升，已保留原链接'],
  ['verified', '已确认是要追的剧集'],
  ['candidate_verified', '已通过核验'],
  ['queued', '已通过核验，等待转存'],
  ['replaced', '已通过核验，已切换链接'],
  ['passed', '已通过核验'],
])

function isCount(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
}

function candidateRow(row: Record<string, unknown>, index: number) {
  // 只接受序号，不直接展示链接、内部标识或未经筛选的错误信息。
  const number = String(row.candidate_ref ?? '').match(/^(?:候选|#|[Cc])?([0-9]{1,4})$/)?.[1] || index + 1
  const drive = String(row.drive_type || '').toLowerCase()
  const driveName = Object.hasOwn(DRIVE_TYPE_LABELS, drive) ? DRIVE_TYPE_LABELS[drive] : '网盘未标明'
  const unpreviewed = row.reason_code === 'not_previewed' || row.stopped_stage === 'schedule'
  const videos = !unpreviewed && isCount(row.preview_video_count) ? `预览到 ${row.preview_video_count} 个视频` : ''
  const season = !unpreviewed && seasonLabels.get(String(row.season_source))
  const result = candidateResults.get(String(row.reason_code))
    || (unpreviewed ? '未安排预览' : row.stopped_stage === 'passed' ? '已通过核验' : '暂无核验结果')
  return { label: [`候选 ${number}`, driveName, videos, season].filter(Boolean).join(' · '), result }
}

export function repairReceipt(item: TaskExecutionItem | null, logDetail?: unknown) {
  if (item?.event_kind !== 'share_repair' && item?.event_kind !== 'auto_search') return null
  const snapshot = parseDetail(item.adapter_snapshot)
  const sources = [snapshot, snapshot?.detail, snapshot?.detail_json, item.detail, item.detail_json, logDetail]
  let counts: string[] = []
  let candidates: Record<string, unknown>[] = []
  let summaryCode = ''
  for (const raw of sources) {
    const detail = parseDetail(raw)
    if (!detail) continue
    const summary = detail.summary
    if (isRecord(summary)) {
      summaryCode ||= String(summary.reason_code || '')
      if (!counts.length) counts = Object.entries(countLabels).flatMap(([key, label]) =>
        isCount(summary[key]) ? [label + ' ' + summary[key] + ' 条'] : [],
      )
    }
    if (!candidates.length && Array.isArray(detail.candidates)) {
      candidates = detail.candidates.filter(isRecord)
    }
  }
  const codes = candidates.map(row => String(row.reason_code || ''))
  // 一条回执可同时包含已换链和被拒的候选，不能用某个失败候选概括成功结果。
  const priority = ['replaced', 'queued', 'candidate_verified', 'passed', 'season_unconfirmed',
    'insufficient_season_evidence', 'season_ambiguous']
  const code = priority.find(key => codes.includes(key) || summaryCode === key)
    || (candidateResults.has(summaryCode) ? summaryCode : codes.find(key => key !== 'not_previewed' && candidateResults.has(key)))
  const conclusion = candidateResults.get(code || '')
  if (!counts.length && !candidates.length && !conclusion) return null
  return { summary: counts.join(' · '), rows: candidates.map(candidateRow), conclusion }
}

export function activitySource(value: unknown) {
  if (!isRecord(value)) return null
  const drive = String(value.drive_type || '').toLowerCase()
  return {
    driveName: Object.hasOwn(DRIVE_TYPE_LABELS, drive) ? DRIVE_TYPE_LABELS[drive]
      : value.shareurl ? driveLabel(String(value.shareurl)) : '',
    files: isCount(value.files) ? value.files : null,
    bytes: isCount(value.bytes) ? value.bytes : null,
    max_ep: safeLogText(String(value.max_ep ?? '')),
    resolution: safeLogText(value.resolution),
  }
}

export function searchHint(task: Pick<TaskItem, 'extra' | 'enabled' | 'shareurl'>) {
  const search = task.extra?.auto_search
  const reason = search?.last_search_reason
  const status = search?.last_search_status
  if (task.enabled && (status === 'running' || (search?.pending_initial_search && !reason && !status))) {
    return '搜源中…'
  }
  if (reason === 'magnet_offline_submitted') return '已提交磁力下载'
  if (reason === 'failed' || status === 'failed') return '搜源未成功'
  if (reason === 'updated' || status === 'success') return '已找到分享链接'
  if (reason || status) return task.shareurl ? '已搜源，保留原链接' : '已搜源，暂未找到'
  if (search?.last_auto_search_at) return '已自动搜源'
  if (task.enabled && search?.enabled && !task.shareurl) return '待搜源'
  return '尚未执行'
}
