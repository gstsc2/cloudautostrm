import type { PlaybackRecord } from '@/api/extensionsHub'

export function playbackMessage(message?: string | null) {
  return (message || '').replaceAll('local_denied', '本地准入拦截').replaceAll('replica_unavailable', '暂无可播放副本')
}

export function proxyModeLabel(raw: string): string {
  const low = String(raw || '').toLowerCase()
  if (low === 'hls_302') return '分段直连'
  if (low === 'hls_proxy') return '分段中转'
  if (low.includes('proxy')) return '服务器中转'
  return '302 直链'
}

export type PlaybackDiagnosisTone = 'amber' | 'rose' | 'sky' | 'neutral'

export interface PlaybackDiagnosis {
  badge: string
  tone: PlaybackDiagnosisTone
  summary: string
  suggestion: string
  actionLabel?: string
  actionTo?: string
}

function inferDriveFromRecord(rec: PlaybackRecord): string {
  const direct = String(rec.seed_source_drive || '').trim().toLowerCase()
  if (direct) return direct
  const route = String(rec.route || '').trim().toLowerCase()
  const match = route.match(/^\/(?:dl2|revproxy|dav)\/([^/?#]+)/)
  if (match && match[1]) return match[1].toLowerCase()
  return ''
}

type DiagnosisRecord = PlaybackRecord & { reason_code?: string | null; code?: string | null }

const routes = '/settings?section=dl302&sub=routes'
const accounts = '/drives/routing'

function failure(badge: string, summary: string, suggestion: string, actionTo = routes): PlaybackDiagnosis {
  return {
    badge, summary, suggestion, tone: 'rose', actionTo,
    actionLabel: actionTo === accounts ? '查看分流设置' : actionTo === '/drives' ? '检查网盘账号' : '检查播放设置',
  }
}

// New records have structured codes. Older collectors put the same codes in
// error_reason and resolve_reason, sometimes after a generic error prefix.
function playbackFailure(rec: DiagnosisRecord, text: string): PlaybackDiagnosis | null {
  const reason = String(rec.reason_code || '').trim().toLowerCase()
  const code = String(rec.code || '').trim().toLowerCase()
  const legacy = new Set(text.split(/[^a-z0-9_]+/))
  const has = (...names: string[]) => names.some(name => reason === name || code === name)
  const generic = (!reason || reason === 'local_denied') &&
    (!code || has('dl2_admission_denied', 'dl2_config_unavailable'))
  const matches = (...names: string[]) => has(...names) || (generic && names.some(name => legacy.has(name)))

  if (matches('unverified_egress') || (generic && text.includes('无法确认客户端出口'))) {
    const peer = String(rec.client_ip || '').trim()
    const cidr = peer ? `（${peer}/${peer.includes(':') ? 128 : 32}）` : ''
    return {
      badge: '反代出口未加白', tone: 'rose',
      summary: '播放服务无法确认观众的真实出口地址，已暂停本次起播。',
      suggestion: `请核对转发请求的服务器${cidr}。确认是自己的反向代理后，再将其加入「可信反向代理网段」。`,
      actionLabel: '检查可信反代', actionTo: '/settings?section=dl302&sub=proxy',
    }
  }
  if (matches('dl2_no_account', 'no_account', 'account_disabled')) {
    return failure('没有可用账号', '当前网盘没有可用于播放的账号。', '请检查账号是否已启用、登录是否有效，以及账号是否允许播放。', '/drives')
  }
  if (matches('always_proxy_edge_disabled')) {
    return failure('需要主服务器中转', '此账号要求始终由服务器中转，当前外部节点无法接手。', '请通过主服务器播放，或检查该账号的中转设置。')
  }
  if (matches('proxy_forbidden', 'webdav_proxy_forbidden', 'proxy_disabled', 'proxy_policy_denied', 'small_bandwidth',
    'proxy_denied', 'small_bandwidth_no_proxy', 'zero_proxy', 'cloud_zero_proxy', 'no_proxy', 'bandwidth_guard') ||
    (generic && (/media proxy denied|禁(?:止)?(?:该网盘)?(?:服务器)?中转|小带宽/.test(text) ||
      /^(?:dl2_config_unavailable:\s*)?directplaybackunavailable$/.test(rec.error_reason?.trim().toLowerCase() || '')))) {
    return failure('小带宽禁中转', '这次播放需要服务器转发视频，当前播放策略禁止中转。', '请使用能直连网盘的播放器，或在确认带宽足够后允许该网盘中转。')
  }
  if (matches('dl2_rate_limited', 'upstream_rate_limit', 'rate_limited', 'too_many_requests')) {
    return failure('起播受限', '网盘提示请求过于频繁，暂时无法取得播放地址。', '请停止连续重试，稍后再播放。频繁出现时请检查账号的请求频率。', accounts)
  }
  if (matches('dl2_quota_exhausted', 'quota_exhausted')) {
    return failure('播放流量已用完', '网盘提示当前账号的可用流量不足。', '请核对网盘剩余流量，等待额度恢复或切换账号。', '/drives')
  }
  if (matches('unauthorized', 'invalid_token', 'cookie_expired', 'auth_failed')) {
    return failure('账号鉴权异常', '网盘未接受当前账号的登录凭证。', '请检查登录状态，必要时重新登录网盘账号。', '/drives')
  }
  if (matches('replica_unavailable', 'no_ready_replica')) {
    return failure('暂无可播放副本', '主号只用来存储文件，子号都没能准备好播放副本。', '请稍后重试。如果仍无法播放，请检查子号的可用空间和副本准备进度。', accounts)
  }
  if (matches('storage_master_blocked', 'dl2_master_playback_blocked', 'no_verified_backup', 'replicaunavailable')) {
    return failure('暂无可播放副本', '原账号当前不能播放，其他账号也没有可用副本。', '请检查主号播放权限和子号副本的准备进度。', accounts)
  }
  if (matches('recent_ip_history', 'egress_capacity', 'max_egress_reached')) {
    return failure('观看地址受限', '账号已占用其他观看地址，或暂时不能切换出口。', '请保持网络出口稳定，等待原地址释放或改用其他播放账号。', accounts)
  }
  if (matches('resolve_budget', 'daily_budget', 'write_budget', 'write_budget_exceeded')) {
    return failure('操作次数已达上限', '当前账号的解析或写入次数已达到设置的上限。', '请等待额度恢复，并检查账号的次数限制。', accounts)
  }
  if (matches('risk_freeze', 'risk_frozen', 'account_frozen', 'provider_blocked', 'cooldown', 'risk_control') ||
      (generic && /cooling down|冷却中/.test(text))) {
    return failure(inferDriveFromRecord(rec) === '115' ? '115 冷却拦截' : '账号暂时受限',
      '账号正在冷却或已被网盘限制使用。', '请暂停重试，查看账号状态并等待限制解除。', accounts)
  }
  if (matches('dl2_config_unavailable', 'stale_policy', 'authority_unavailable')) {
    return failure('播放配置暂不可用', '播放服务暂时无法确认最新的播放配置。', '请稍后重试，若持续失败请检查播放服务和配置同步状态。')
  }
  if (matches('local_denied', 'dl2_admission_denied', 'admission_denied', 'dl2_disabled', 'dl2_forbidden', 'edge_drive_forbidden')) {
    return failure('本机策略未放行', '当前播放请求未通过本机的播放规则检查。', '请检查播放功能是否开启、账号角色和当前入口的播放权限。', accounts)
  }
  if (matches('protocol_error', 'upstream_error', 'dl2_upstream_failed')) {
    return failure('网盘响应异常', '播放服务未能从网盘取得有效的播放地址。', '请稍后重试，并检查服务器到网盘的连接和账号状态。')
  }
  return null
}

function isNotFoundError(status: number, reasonText: string): boolean {
  if (status === 404 || status === 410) return true
  return /dl2_path_not_found|not_found|no such file|enoent/.test(reasonText) || reasonText.includes('不存在')
}

function isAuthOrAccountError(status: number, errStage: string, reasonText: string): boolean {
  if (status === 401 || status === 403 || errStage === 'auth') return true
  return (
    /dl2_no_account|no_account|unauthorized|forbidden|invalid_token|cookie_expired|auth_failed/.test(reasonText) ||
    reasonText.includes('无可用') ||
    reasonText.includes('登录失效') ||
    reasonText.includes('鉴权')
  )
}

function isSeededOrFallback(rec: PlaybackRecord, resolveReason: string, reasonText: string): boolean {
  if (rec.is_seeded) return true
  if (resolveReason.startsWith('seed:')) return true
  return /cross_drive|sub_player|cas_backup|fallback/.test(reasonText)
}

/**
 * 将单条播放记录翻译为人话诊断结果；正常 302 直出成功返回 null，避免增加列表噪音。
 */
export function diagnosePlaybackRecord(rec: DiagnosisRecord): PlaybackDiagnosis | null {
  const status = Number(rec.status_code || 0)
  const proxyMode = String(rec.proxy_mode || '').trim().toLowerCase()
  const isProxy = proxyMode.includes('proxy')
  const isHls = proxyMode.includes('hls')
  const drive = inferDriveFromRecord(rec)
  const errStage = String(rec.error_stage || '').trim().toLowerCase()
  const errReason = String(rec.error_reason || '').trim()
  const resolveReason = String(rec.resolve_reason || '').trim()
  const reasonText = `${errReason} ${resolveReason}`.toLowerCase()
  const isClientAborted =
    resolveReason.toLowerCase() === 'client_aborted' ||
    errReason.toLowerCase().includes('client_aborted') ||
    status === 499
  const isError =
    !(isClientAborted && (status < 400 || status === 499)) &&
    (status >= 400 || Boolean(errStage) || rec.resolve_ok === false)

  if (isError) {
    const specific = playbackFailure(rec, reasonText)
    if (specific) return specific
    if (status === 429 || errStage === 'rate_limit') {
      return failure('起播受限', '播放请求过于频繁。', '请暂停连续重试，稍后再播放。', accounts)
    }
    const detail = [rec.reason_code, rec.code, reasonText].join(' ').toLowerCase()
    if (isNotFoundError(status, detail)) {
      return {
        badge: '资源未命中',
        tone: 'rose',
        summary: '网盘中未能找到该路径对应的视频文件，可能是文件已被移动、重命名、删除，或本地目录索引尚未同步。',
        suggestion: '请先确认网盘内文件仍在原位置，再前往「STRM 同步与运维」执行一次增量同步刷新路径。',
        actionLabel: '前往 STRM 同步',
        actionTo: '/drives/strm',
      }
    }
    if (isAuthOrAccountError(status, errStage, detail)) {
      return {
        badge: '账号鉴权异常',
        tone: 'rose',
        summary: '网盘账号登录状态已失效、权限不足或尚未启用对应账号，导致无法获取有效播放地址。',
        suggestion: '请前往「网盘账号管理」核对账号启用状态，必要时重新扫码或更新登录凭证。',
        actionLabel: '检查网盘账号',
        actionTo: '/drives',
      }
    }
    if (status === 503) {
      return failure('播放服务暂不可用', '本次起播未成功，播放记录没有说明具体原因。', '请稍后重试，若持续失败请检查播放服务状态和同一时间的日志。')
    }
    return {
      badge: '起播失败',
      tone: 'rose',
      summary:
        status >= 500
          ? '网盘上游接口响应异常或换链超时，本次未能成功拿到播放流。'
          : '本次播放请求在地址解析或拉流阶段中断，未能正常起播。',
      suggestion: '建议稍后重试；若连续失败，可前往「播放与 302 策略」执行一键探针测速或检查网盘登录状态。',
      actionLabel: '排查播放策略',
      actionTo: '/settings?section=dl302&sub=routes',
    }
  }

  // 4. 走服务端流式反代（未走 302 直链）
  if (isProxy) {
    if (drive === 'quark' || drive === 'uc') {
      const isQuark = drive === 'quark'
      return {
        badge: isQuark ? '夸克窗口流代' : 'UC 窗口流代',
        tone: 'amber',
        summary: isQuark
          ? '夸克原画直链绑定了登录会话与请求头，播放器无法直接 302 跳转，因此由本机按窗口流式代发给播放器。'
          : 'UC 网盘直链强校验登录会话，播放器无法直接 302 拉流，因此由本机流式代发以保证正常起播。',
        suggestion: isQuark
          ? '如需节省服务器带宽，可在「网盘专属播放策略」切换夸克转码 302 模式，或将热门片源转存至支持真 302 的网盘。'
          : '如需降低本机流量占用，建议将高频观影片源存放到支持真 302 直链的网盘。',
        actionLabel: isQuark ? '调整夸克策略' : '调整网盘策略',
        actionTo: '/settings?section=dl302&sub=quark',
      }
    }
    if (drive === 'xunlei' || drive === 'thunder' || drive === 'baidu' || drive === 'panbaidu') {
      const isXunlei = drive === 'xunlei' || drive === 'thunder'
      return {
        badge: isXunlei ? '迅雷按需流代' : '百度按需流代',
        tone: 'amber',
        summary: isXunlei
          ? '迅雷网盘直链会校验下载端身份与防盗链请求头，播放器直连容易失败，系统已自动按需切为流式反代。'
          : '百度网盘直链校验专用请求头与限速规则，播放器无法直接 302 拉取，系统已自动按需切为流式反代。',
        suggestion: '这是该网盘的正常兼容路径；若服务器上行带宽有限，可在「播放与 302 策略」核对中转策略或换存直链网盘。',
        actionLabel: '查看播放策略',
        actionTo: '/settings?section=dl302&sub=routes',
      }
    }
    if (drive === '123' || drive === '123pan' || drive === 'pan123' || drive === 'guangya') {
      const isGuangya = drive === 'guangya'
      return {
        badge: isGuangya ? '光鸭兜底流代' : '123 兜底流代',
        tone: 'amber',
        summary: '当前网盘因策略配置或直链校验限制触发了传输兜底，视频流经由本机中转后发送给播放器。',
        suggestion: '若希望尽量直连以节省本机带宽，可前往「网盘专属播放策略」核对 123 / 光鸭传输兜底选项。',
        actionLabel: '调整兜底策略',
        actionTo: '/settings?section=dl302&sub=quark',
      }
    }
    return {
      badge: isHls ? 'HLS 流式反代' : '流式反代中转',
      tone: 'amber',
      summary: isHls
        ? '当前播放通过本机改写并中转 HLS 播放清单与分片，未直接返回 302 直链。'
        : '本次播放由本机流式反代中转输出（未走 302 直链），常见于手动指定反代、透明反代接管或直链需补全请求头。',
      suggestion: '如服务器上行带宽较小，可前往「播放与 302 策略」确认是否开启了强制反代模式。',
      actionLabel: '查看播放策略',
      actionTo: '/settings?section=dl302&sub=routes',
    }
  }

  // 5. 跨盘 / 子号分流回退（虽走 302 成功，但非原主号直出）
  if (isSeededOrFallback(rec, resolveReason, reasonText)) {
    const isCrossDrive = resolveReason.includes('cross_drive') || reasonText.includes('cross_drive')
    if (isCrossDrive) {
      return {
        badge: '跨盘分流回退',
        tone: 'sky',
        summary: rec.seed_source_label
          ? `为规避原网盘风控或限速，本次已自动切换至跨盘副本（来源：${rec.seed_source_label}）完成 302 直链播放。`
          : '为降低原网盘风控与限速影响，本次已自动分流至跨盘副本完成 302 播放。',
        suggestion: '跨盘分流正在生效；如需调整卸载目标或自动清理周期，可前往「分流与风控」设置。',
        actionLabel: '管理分流策略',
        actionTo: '/drives/routing',
      }
    }
    return {
      badge: '子号分流回退',
      tone: 'sky',
      summary: rec.seed_source_label
        ? `为分担主号播放压力，本次已自动由分流子号或副本（来源：${rec.seed_source_label}）接管完成起播。`
        : '为避免主号高频拉流触发风控，本次已自动切换至分流子号或副本完成起播。',
      suggestion: '多账号分流运行正常；可前往「分流与风控」查看各账号占比与自动清理规则。',
      actionLabel: '查看分流配置',
      actionTo: '/drives/routing',
    }
  }

  // 正常 302 直出成功，不显示诊断噪音
  return null
}
