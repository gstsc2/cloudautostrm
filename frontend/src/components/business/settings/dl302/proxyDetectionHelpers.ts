import type { DetectedProxyItem, DetectedProxyKind } from '@/types/dl302'

export const BROAD_PRIVATE_CIDRS = ['10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'] as const

export interface ProxyDetectionLike {
  egress_trust?: string
  suggested_cidr?: string
  requires_confirmation?: boolean
  source?: string
  playback_suggested_cidrs?: string[]
  detected_proxies?: DetectedProxyItem[]
}

export interface NormalizedProxyDetectionItem {
  cidr: string
  kind?: DetectedProxyKind
  sample_host?: string
  hit_count?: number
  can_quick_trust: boolean
}

function isBroadPrivateIpv4Cidr(raw: string): boolean {
  const s = raw.trim()
  if (!s || s.includes(':')) return false
  const m = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\/(\d{1,2})$/.exec(s)
  if (!m) return false
  const a = Number(m[1])
  const b = Number(m[2])
  const c = Number(m[3])
  const d = Number(m[4])
  const prefix = Number(m[5])
  if (a > 255 || b > 255 || c > 255 || d > 255 || prefix < 0 || prefix > 32) return false
  const isPrivate = a === 10 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168)
  return isPrivate && prefix < 30
}

export function findBroadPrivateCidrs(cidrs: string[]): string[] {
  return cidrs.map(c => c.trim()).filter(isBroadPrivateIpv4Cidr)
}

export function isValidCidrOrIp(raw: string): boolean {
  const s = raw.trim()
  if (!s) return false
  const slashIdx = s.indexOf('/')
  const hasPrefix = slashIdx !== -1
  if (hasPrefix && s.indexOf('/', slashIdx + 1) !== -1) return false
  const addr = hasPrefix ? s.slice(0, slashIdx) : s
  const prefixStr = hasPrefix ? s.slice(slashIdx + 1) : ''
  if (hasPrefix && !/^\d+$/.test(prefixStr)) return false

  if (addr.includes(':')) {
    if (!/^[0-9a-fA-F:.]+$/.test(addr)) return false
    try {
      new URL(`http://[${addr}]/`)
    } catch {
      return false
    }
    if (hasPrefix) {
      const prefix = Number(prefixStr)
      if (!Number.isSafeInteger(prefix) || prefix < 1 || prefix > 128) return false
    }
    return true
  }

  const parts = addr.split('.')
  if (parts.length !== 4) return false
  for (const p of parts) {
    if (!/^\d{1,3}$/.test(p)) return false
    const n = Number(p)
    if (n < 0 || n > 255) return false
    if (p.length > 1 && p.startsWith('0')) return false
  }
  if (hasPrefix) {
    const prefix = Number(prefixStr)
    if (!Number.isSafeInteger(prefix) || prefix < 1 || prefix > 32) return false
  }
  return true
}

export function findInvalidLanExemptCidrs(cidrs: string[]): string[] {
  return cidrs.map(c => c.trim()).filter(c => c && !isValidCidrOrIp(c))
}

export function normalizeProxyDetectionItems(
  detection: ProxyDetectionLike | null | undefined,
  trusted: string[],
): NormalizedProxyDetectionItem[] {
  if (!detection) return []
  const trustedSet = new Set(trusted.map(c => c.trim()).filter(Boolean))
  const seen = new Set<string>()
  const seenCidrs = new Set<string>()
  const out: NormalizedProxyDetectionItem[] = []

  const push = (item: NormalizedProxyDetectionItem) => {
    const clean = item.cidr.trim()
    if (!clean) return
    const key = `${item.kind || 'legacy'}:${clean}`
    if (seen.has(key)) return
    // Already-trusted entries are only shown when we need to warn about missing forwarded IP header.
    if (trustedSet.has(clean) && item.kind !== 'trusted_proxy_missing_xff') return
    seen.add(key)
    seenCidrs.add(clean)
    out.push({ ...item, cidr: clean })
  }

  for (const raw of detection.detected_proxies || []) {
    if (!raw) continue
    const cidr = (raw.cidr || raw.peer_cidr || '').trim()
    if (!cidr) continue
    const kind = raw.kind
    const defaultCanTrust = kind !== 'docker_bridge_gateway' && kind !== 'trusted_proxy_missing_xff'
    seenCidrs.add(cidr)
    push({
      cidr,
      kind,
      sample_host: raw.sample_host,
      hit_count: raw.hit_count,
      can_quick_trust: raw.can_quick_trust ?? defaultCanTrust,
    })
  }

  if (detection.requires_confirmation && detection.egress_trust === 'ambiguous' && detection.suggested_cidr) {
    const clean = detection.suggested_cidr.trim()
    if (clean && !seenCidrs.has(clean)) {
      push({
        cidr: clean,
        can_quick_trust: true,
      })
    }
  }

  for (const cidr of detection.playback_suggested_cidrs || []) {
    const clean = (cidr || '').trim()
    if (!clean || seenCidrs.has(clean)) continue
    push({
      cidr: clean,
      can_quick_trust: true,
    })
  }

  return out
}

export function describeProxyDetectionItem(
  item: NormalizedProxyDetectionItem,
  fromPlayback = false,
): { title: string; detail: string; buttonLabel: string; tone: 'amber' | 'sky' } {
  const hostHint = item.sample_host ? `（访问域名：${item.sample_host}）` : ''
  const hitHint = item.hit_count && item.hit_count > 1 ? ` · 已检测到 ${item.hit_count} 次` : ''

  switch (item.kind) {
    case 'untrusted_proxy_with_xff':
      return {
        title: `检测到反向代理 ${item.cidr} 正在转发真实访客地址${hitHint}`,
        detail: `Lucky 或前端反向代理已开启透传真实访客地址，但尚未加入可信白名单。确认该地址是你的反代服务器后，点击右侧按钮加入即可。`,
        buttonLabel: '一键信任该反代',
        tone: 'amber',
      }
    case 'untrusted_domain_via_private_peer':
      return {
        title: `外网域名经内网地址 ${item.cidr} 访问，但未转发真实访客地址${hostHint}${hitHint}`,
        detail: `为防止外网访客被误认成家里设备，已自动按外网宽带上限保护。请先在 Lucky 中开启「传递真实客户端地址」，再把 ${item.cidr} 加入白名单。`,
        buttonLabel: '一键信任该反代',
        tone: 'amber',
      }
    case 'docker_bridge_gateway':
      return {
        title: `检测到流量来自容器网桥网关 ${item.cidr}${hitHint}`,
        detail: `为避免容器转发把外网访客误认成家里内网，局域网免限速已自动暂停。建议改用宿主机网络模式，或在前端部署可信反向代理（如 Lucky）并填写其单机地址。`,
        buttonLabel: '',
        tone: 'sky',
      }
    case 'trusted_proxy_missing_xff':
      return {
        title: `已信任的反向代理 ${item.cidr} 未发送真实访客地址${hitHint}`,
        detail: `系统无法区分不同外网观众，请前往 Lucky 或前端反向代理设置中开启「转发真实客户端地址」（常见默认选项即可）。`,
        buttonLabel: '',
        tone: 'amber',
      }
    case 'audit_503':
      return {
        title: `最近播放时，反向代理服务器 ${item.cidr} 转发了观看地址，网盘因地址限制拒绝了播放${hitHint}`,
        detail: `只信任自己管理的反向代理服务器。确认并保存后，将按它提供的真实地址区分观众。`,
        buttonLabel: '一键信任该反代',
        tone: 'amber',
      }
    default:
      return {
        title: fromPlayback
          ? `最近播放时，反向代理服务器 ${item.cidr} 转发了观看地址，网盘因地址限制拒绝了播放。`
          : `以下反向代理服务器可能在转发观看地址： ${item.cidr}`,
        detail: `只信任自己管理的反向代理服务器。确认并保存后，将按它提供的真实地址区分观众。`,
        buttonLabel: '确认信任此反向代理',
        tone: 'amber',
      }
  }
}

export function parseCidrListInput(raw: string): string[] {
  return [...new Set(raw.split(/[\s,，;；\r\n]+/).map(s => s.trim()).filter(Boolean))]
}
