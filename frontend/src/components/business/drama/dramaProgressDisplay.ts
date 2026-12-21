import type { DramaProgressItem } from '@/api/opsCenter'
import type { DramaProgressEvidence, TaskItem } from '@/types/tasks'
import { parseServerDate } from '@/lib/datetime'

export const EXEC_STATUS_LABEL: Record<string, string> = {
  success: '成功',
  failed: '失败',
  partial: '部分完成',
  skipped: '跳过',
  running: '运行中',
}

export function formatTaskTime(dateStr: string | undefined | null): string {
  if (!dateStr) return '-'
  try {
    const d = parseServerDate(dateStr)
    if (!d) return dateStr
    return d.toLocaleString('zh-CN', {
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    })
  } catch {
    return dateStr
  }
}

/** 季集编号格式化：普通剧集 S01E08，综艺日期/槽位编码（如 120440 / 20261204）自动转人类可读期号 */
export function formatEpisode(season?: number | null, episode?: number | null): string {
  const sn = Number(season)
  const ep = Number(episode)
  if (!Number.isFinite(sn) || sn <= 0 || !Number.isFinite(ep) || ep <= 0) return '-'
  if (ep >= 10000000 && ep <= 29991231) {
    const y = Math.floor(ep / 10000)
    const m = Math.floor((ep % 10000) / 100)
    const d = ep % 100
    if (m >= 1 && m <= 12 && d >= 1 && d <= 31) {
      return `${y}-${String(m).padStart(2, '0')}-${String(d).padStart(2, '0')}`
    }
  }
  if (ep >= 10100 && ep <= 123199) {
    const m = Math.floor(ep / 10000)
    const d = Math.floor((ep % 10000) / 100)
    if (m >= 1 && m <= 12 && d >= 1 && d <= 31) {
      return `S${String(sn).padStart(2, '0')} · ${String(m).padStart(2, '0')}-${String(d).padStart(2, '0')}期`
    }
  }
  return `S${String(sn).padStart(2, '0')}E${String(ep).padStart(2, '0')}`
}

/** 将离散缺失集号列表压缩成可读区间，例如 [1,2,3,4,5,6,7,8,9] -> "E01–E09" */
export function formatMissingEpisodes(eps?: number[] | null): string {
  if (!Array.isArray(eps) || eps.length === 0) return ''
  const sorted = Array.from(new Set(eps.map((n) => Number(n)).filter((n) => Number.isFinite(n) && n > 0))).sort(
    (a, b) => a - b,
  )
  if (!sorted.length) return ''
  const ranges: string[] = []
  let start = sorted[0]
  let prev = sorted[0]
  const fmt = (n: number) => `E${String(n).padStart(2, '0')}`
  for (let i = 1; i < sorted.length; i++) {
    if (sorted[i] === prev + 1) {
      prev = sorted[i]
    } else {
      ranges.push(start === prev ? fmt(start) : `${fmt(start)}–${fmt(prev)}`)
      start = sorted[i]
      prev = sorted[i]
    }
  }
  ranges.push(start === prev ? fmt(start) : `${fmt(start)}–${fmt(prev)}`)
  return ranges.length > 3 ? `${ranges.slice(0, 3).join('、')} 等 ${sorted.length} 集` : ranges.join('、')
}

export interface DramaProgressDisplay {
  tone: 'latest' | 'behind' | 'unknown'
  label: string
  compactLabel: string
  showStatus: boolean
  pill: 'warning' | 'success' | 'muted'
  savedText: string
  latestText: string
  hasOnlyEarlierHoles: boolean
  savedCount: number
  latestCount: number
  missingRangeText: string
  hasBar: boolean
  percent: number
  snapshot: string
  reason: string
  warning: boolean
  summaryText: string
  tooltip: string
}

export function scheduledCheckHint(task: Pick<TaskItem, 'next_scheduled_check_hint'>): string {
  const hint = task.next_scheduled_check_hint?.trim()
  // 日程由服务端决定，不根据播出日期或完结状态自行推断。
  return hint && /[\u4e00-\u9fff]/.test(hint) && !/[a-z_]|\u6c38\u4e45|\u514d\u8d39/i.test(hint) ? hint : ''
}

function evidenceNotice(state: DramaProgressEvidence['state'], pending?: number[] | null) {
  switch (state) {
    case 'anchor_pending':
      return { label: '起始文件待确认', reason: '已暂停自动全量转存，请先确认从哪个文件开始追剧。' }
    case 'library_lag': {
      const episodes = formatMissingEpisodes(pending)
      return { label: '已转存待入库', reason: `${episodes ? episodes + ' ' : ''}等待媒体库确认，无需重复转存。` }
    }
    case 'unknown':
    case 'conflict':
      return { label: '进度待核验', reason: '保留上次可信进度，核验前不会重复转存。' }
    case 'new':
      return { label: '尚未首次转存', reason: '' }
    case 'retired_empty':
      return { label: '已确认无有效副本', reason: '不会自动重新转存整部剧。' }
    case 'caught_up':
      return { label: '已追平', reason: '' }
    case 'complete':
      return { label: '已完结', reason: '' }
    case 'partial':
      return { label: '部分已存', reason: '' }
  }
}

// 分集核对结果不混用汇总中的旧集数，否则待入库的剧集会再次被标为缺集。
function progressFromEvidence(evidence: DramaProgressEvidence, source?: Partial<DramaProgressItem> | null) {
  const { state } = evidence
  const empty = state === 'new' || state === 'retired_empty'
  const complete = state === 'caught_up' || state === 'complete' || state === 'library_lag'
  const missing = state === 'partial' ? evidence.missing_episodes ?? source?.missing_episodes ?? [] : []
  const behind = state === 'partial'
    ? Math.max(missing.length, evidence.behind_episodes ?? source?.behind_episodes ?? 0)
    : complete ? 0 : null
  const saved = empty ? null : evidence.saved_episode || source?.saved_episode
  const season = empty ? null : evidence.saved_season || source?.saved_season
  // 进度条按已播集数封顶，文字保留实际转存的集号或日期。
  return {
    tmdb_season: source?.tmdb_season,
    tmdb_episode: source?.tmdb_episode,
    saved_episode: saved,
    saved_season: season,
    available: !!saved,
    behind_episodes: behind,
    missing_episodes: missing,
    snapshot_captured_at: source?.snapshot_captured_at,
  }
}

function directoryNotice(p: Partial<DramaProgressItem>) {
  const reason = p.savepath_message?.trim() || p.reason?.trim() || ''
  const readable = /[\u4e00-\u9fff]/.test(reason) && !/\w+_\w+|https?:|快照/.test(reason)
  if (p.savepath_message && readable && p.savepath_empty_state !== 'scan_unavailable') return reason
  switch (p?.savepath_empty_state) {
    case 'organized_cleared':
      return '文件已整理入库，转存目录已清空'
    case 'empty_with_library_progress':
      return '转存目录暂无文件，当前进度来自媒体库'
    case 'never_transferred':
      return '尚未转存文件'
    case 'scan_unavailable':
      return readable && /掉线|离线|权限|失败|未完成|不完整|无法|异常|登录|不可用/.test(reason)
        ? reason : '未能完整读取转存目录，请检查网盘登录状态和访问权限'
    default:
      if (!reason) return ''
      if (reason.includes('已合并转存目录')) return '进度已合并上次扫描结果和媒体库缓存'
      if (reason.includes('取自媒体库缓存')) return '当前进度来自媒体库缓存'
      if (/无快照|no_snapshot|snapshot_missing/.test(reason)) return '尚无扫描记录，请先扫描转存目录'
      if (/快照未记录/.test(reason)) return '上次扫描未找到已存集数'
      if (/快照|snapshot|scan_failed/.test(reason)) return '上次扫描未能确认进度，请重新扫描'
      if (/tmdb/i.test(reason)) return '暂时无法获取最新播出集数'
      return readable ? reason : '暂时无法确认追剧进度'
  }
}

/**
 * 卡片视图与列表视图同源追剧进度模型：
 * - 对齐「已是最新 / 落后 N 集 / 缺 N 集 / 未知」
 * - 进度条按实际已存集数（latest - behind）计算，避免缺前序集却显示 100% 满格
 */
export function computeDramaProgressDisplay(
  task: Pick<TaskItem, 'tmdb_id' | 'tmdb_media_type' | 'drama_update_progress' | 'progress_evidence'>,
  info?: Partial<DramaProgressItem>,
): DramaProgressDisplay | null {
  const previous = task.drama_update_progress
  const evidence = task.progress_evidence ?? previous?.progress_evidence ?? info?.progress_evidence
  const state = evidence?.state
  if (task.tmdb_media_type === 'movie' || (!state && !(task.tmdb_id && task.tmdb_media_type === 'tv'))) return null

  const source = previous ?? info
  const p: Partial<DramaProgressItem> = state ? progressFromEvidence(evidence, source) : { ...previous, ...info }
  const notice = state && evidenceNotice(state, evidence.pending_import ?? source?.pending_import)
  const confirmed = state === 'caught_up' || state === 'complete'
  const uncertain = state === 'unknown' || state === 'conflict' || state === 'anchor_pending'
  if (!state && (info?.savepath_empty_state !== undefined || info?.reason)) {
    p.savepath_message = info.savepath_message
  }
  if (!p.savepath_empty_state && /^(scan_unavailable|scan_failed)$/.test(p.reason || '')) {
    p.savepath_empty_state = 'scan_unavailable'
  }
  const unavailable = p.savepath_empty_state === 'scan_unavailable'
  // 汇总的总集数可能包含未播剧集，只有口径一致时才用它更新已播进度。
  const summaryTotal = info?.total_episodes
  const summaryCount = info?.saved_episodes
  const useSummary = !state && !!summaryTotal && typeof summaryCount === 'number'
    && (!p.tmdb_episode || summaryTotal === p.tmdb_episode)
    && (info?.slots_verified !== false || !previous?.available)
  if (useSummary) {
    p.tmdb_episode = summaryTotal
    p.behind_episodes = Math.max(0, summaryTotal - summaryCount, info?.missing_episodes?.length ?? 0)
    p.available = info?.slots_verified !== false
    p.is_latest = p.available && !p.behind_episodes
    if (info?.saved_episode_numbers?.length) {
      p.saved_episode = info.saved_episode_numbers.reduce((max, ep) => Math.max(max, ep), 0)
      p.saved_season = p.tmdb_season
    }
  } else if (!state && summaryTotal && summaryTotal !== p.tmdb_episode) {
    p.missing_episodes = previous?.missing_episodes
  }
  const saved = Number(p?.saved_episode) || 0
  const latest = Number(p?.tmdb_episode) || 0
  const behind = typeof p?.behind_episodes === 'number' ? Math.max(0, p.behind_episodes) : 0
  const sameSeason =
    Number(p?.saved_season || 0) > 0 && Number(p?.saved_season) === Number(p?.tmdb_season || 0)
  const showProgress = state
    ? sameSeason && saved > 0 && !uncertain && (state !== 'partial' || behind > 0)
    : !unavailable && p.savepath_empty_state !== 'never_transferred'
  const hasOnlyEarlierHoles = Boolean(showProgress && p.available && sameSeason && latest > 0 && saved >= latest && behind > 0)
  const missingRangeText = formatMissingEpisodes(p?.missing_episodes)

  let tone: 'latest' | 'behind' | 'unknown' = 'unknown'
  let label = '未知'
  let compactLabel = '未知'
  if (notice && (state !== 'partial' || !behind)) {
    label = compactLabel = notice.label
    if (confirmed) tone = 'latest'
  } else if (p?.savepath_empty_state === 'scan_unavailable') {
    label = compactLabel = '扫描未完成'
  } else if (p?.savepath_empty_state === 'never_transferred') {
    label = compactLabel = '尚未转存'
  } else if (p.available && p.is_latest && !behind) {
    tone = 'latest'
    label = '已是最新'
    compactLabel = '最新'
  } else if ((p.available || state === 'partial') && typeof p.behind_episodes === 'number') {
    tone = behind > 0 ? 'behind' : 'latest'
    if (hasOnlyEarlierHoles) {
      label = `缺 ${behind} 集`
      compactLabel = `缺 ${behind} 集`
    } else if (behind > 0) {
      label = `落后 ${behind} 集`
      compactLabel = `落后 ${behind}`
    } else {
      label = '已是最新'
      compactLabel = '最新'
    }
  }

  const effectiveSavedCount =
    latest > 0
      ? p?.available && typeof p.behind_episodes === 'number'
        ? Math.max(0, Math.min(latest, latest - behind))
        : Math.max(0, Math.min(latest, saved))
      : 0

  const savedText = state && saved > 0 && !p.saved_season ? `第 ${saved} 集`
    : useSummary && !p.saved_season ? '已存 ' + summaryCount + ' 集' : formatEpisode(p.saved_season, p.saved_episode)
  const latestText = useSummary && !p.tmdb_season ? '共 ' + summaryTotal + ' 集' : formatEpisode(p.tmdb_season, p.tmdb_episode)
  const snapshot = formatTaskTime(p?.snapshot_captured_at)
  const warning = uncertain || unavailable || (!p.savepath_empty_state && !!p.reason)
  let reason = notice?.reason ?? directoryNotice(p)
  const cached = info?.library_cached ?? info?.library_cache_stale ?? previous?.library_cached ?? previous?.library_cache_stale
  const updated = info?.library_updated_at || info?.library_cache_updated_at
    || previous?.library_updated_at || previous?.library_cache_updated_at
  if (!state && updated && parseServerDate(updated) && (cached !== false || unavailable)) {
    const stamp = '媒体库缓存更新于 ' + formatTaskTime(updated)
    reason = reason ? reason + '（' + stamp + '）' : stamp
  } else if (!state && (cached || p.reason?.includes('缓存'))) {
    const time = p.reason?.match(/\d{4}[-/]\d{1,2}[-/]\d{1,2}[ T]\d{1,2}:\d{2}/)?.[0]
    if (time) reason += '（媒体库缓存更新于 ' + time.replace('T', ' ') + '）'
    else if (!reason) reason = '当前进度来自媒体库缓存'
    else if (!reason.includes('缓存')) reason += '（媒体库缓存）'
  }
  const savedLabel = savedText === '-' ? '' : savedText.startsWith('已存') ? savedText
    : /^\d{4}-/.test(savedText) ? '已存至 ' + savedText : '已存 ' + savedText
  const latestLabel = latestText === '-' ? '' : latestText.startsWith('共') ? latestText : 'TMDB 最新 ' + latestText
  const identical = !!savedLabel && savedText === latestText && tone === 'latest'
  const summaryText = hasOnlyEarlierHoles
    ? missingRangeText
      ? `已存 ${effectiveSavedCount}/${latest} 集 · 缺 ${missingRangeText}`
      : `已存 ${effectiveSavedCount}/${latest} 集`
    : identical ? savedLabel + '（已是最新）' : [savedLabel, latestLabel].filter(Boolean).join(' · ')

  const tooltipLines = notice ? [label] : []
  if (savedText !== '-') tooltipLines.push(hasOnlyEarlierHoles ? `已存：${effectiveSavedCount}/${latest} 集（最高 ${savedText}）` : savedLabel)
  if (latestText !== '-') tooltipLines.push(latestLabel)
  if (missingRangeText) tooltipLines.push(`缺集：${missingRangeText}`)
  if (snapshot !== '-') tooltipLines.push(`上次扫描：${snapshot}`)
  if (reason) tooltipLines.push(`原因：${reason}`)

  return {
    tone,
    label,
    compactLabel,
    showStatus: !identical || label !== '已是最新',
    pill: tone === 'behind' || unavailable || uncertain ? 'warning' : tone === 'latest' ? 'success' : 'muted',
    savedText,
    latestText,
    hasOnlyEarlierHoles,
    savedCount: effectiveSavedCount,
    latestCount: latest,
    missingRangeText,
    hasBar: showProgress && latest > 0,
    percent: showProgress && latest > 0 ? Math.min(100, Math.max(0, Math.round((effectiveSavedCount / latest) * 100))) : 0,
    snapshot,
    reason,
    warning,
    summaryText,
    tooltip: tooltipLines.join('\n'),
  }
}

export function formatExecStatusLabel(status?: string | null): string {
  const key = String(status || '').trim().toLowerCase()
  return EXEC_STATUS_LABEL[key] || '未知'
}
