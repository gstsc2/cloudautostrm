import { buildSubdirShareurl } from '@/utils/shareUrl'
import { getDriveTypeLabel } from '@/utils/driveType'
import type { TMDBBrief } from '@/types/media'

export function statusLabel(status: string): string {
  if (status === 'ok') return '可用'
  if (status === 'invalid') return '失效'
  return '未验证'
}

export function statusClass(status: string): string {
  if (status === 'ok') return 'border-green-200 bg-green-50 text-green-600'
  if (status === 'invalid') return 'border-red-200 bg-red-50 text-red-500'
  return 'text-[hsl(var(--muted-foreground))]'
}

export function extractRunweekFromTmdbDetail(detail: any): number[] {
  const raw: any[] =
    Array.isArray(detail?.episode_weekdays) && detail.episode_weekdays.length
      ? detail.episode_weekdays
      : Array.isArray(detail?.update_weekdays)
        ? detail.update_weekdays
        : []
  const normalized = raw
    .map((x) => Number(x))
    .filter((x): x is number => Number.isFinite(x) && x >= 1 && x <= 7)
  return Array.from(new Set<number>(normalized)).sort((a, b) => a - b)
}

const GLUED_PASSCODE_IN_URL_RE =
  /(?:%20|\+)*(?:%EF%BC%88|%28|%E3%80%90|%5B|[（([【])?(?:%20|\+)*(?:%E8%AE%BF%E9%97%AE%E7%A0%81|%E6%8F%90%E5%8F%96%E7%A0%81|%E5%AF%86%E7%A0%81|%E5%8F%A3%E4%BB%A4|访问码|提取码|密码|口令)(?:%EF%BC%9A|%3A|%3D|%20|\+|[：:=\s])*([A-Za-z0-9]{4,8})(?:%20|\+)*(?:%EF%BC%89|%29|%E3%80%91|%5D|[)）\]】])?/i

function detachGluedPasscodeFromUrl(url: string): { cleaned: string; pwd: string } {
  const m = url.match(GLUED_PASSCODE_IN_URL_RE)
  if (!m || m.index == null) return { cleaned: url, pwd: '' }
  const cand = (m[1] || '').trim()
  const cleaned = (url.slice(0, m.index) + url.slice(m.index + m[0].length))
    .replace(/[?&]+$/, '')
    .replace(/\?&+/, '?')
    .replace(/&{2,}/g, '&')
  const pwd = cand && !/^(?:19|20)\d{2}$/.test(cand) && !/^\d{3,4}p$/i.test(cand) ? cand : ''
  return { cleaned, pwd }
}

/** 从网盘官方复制的整段分享文案中抽取纯净链接，并把周边或粘连在 URL 尾部的「提取码/访问码/密码/口令」自动合并入 ?pwd= */
export function extractShareUrlFromPastedText(raw: string): string {
  const text = String(raw || '').trim()
  if (!text) return ''
  if (/^(?!https?:)[a-z][a-z\d+.-]*:/i.test(text)) return text
  if (!/\s/.test(text) && /^https?:\/\//i.test(text)) {
    const { cleaned, pwd } = detachGluedPasscodeFromUrl(text)
    if (pwd) {
      return /[?&#](?:pwd|password|passcode|passwd|accessCode|access_code|receive_code|sharepwd)=/i.test(cleaned)
        ? cleaned
        : mergeShareurlPasscode(cleaned, pwd)
    }
    return text
  }
  const urlMatch = text.match(/https?:\/\/[^\s"'<>《》「」【】（）()，,；;！!]+/i)
  if (!urlMatch) return text
  const stripped = detachGluedPasscodeFromUrl(urlMatch[0].replace(/[.,;!?）)】\]>"'，。；：:]+$/, ''))
  let url = stripped.cleaned
  const startIdx = urlMatch.index ?? 0
  const tail = text.slice(startIdx + urlMatch[0].length)
  const head = text.slice(0, startIdx)
  let pwd = stripped.pwd
  if (!pwd) {
    for (const chunk of [tail, head]) {
      const m = chunk.match(/(?:提取码|访问码|密码|口令|pwd|passcode|password)\s*[:：=]?\s*([A-Za-z0-9]{4,8})/i)
      if (m?.[1]) {
        const cand = m[1].trim()
        if (!/^(?:19|20)\d{2}$/.test(cand) && !/^\d{3,4}p$/i.test(cand)) {
          pwd = cand
          break
        }
      }
    }
  }
  if (pwd && !/[?&#](?:pwd|password|passcode|passwd|accessCode|access_code|receive_code|sharepwd)=/i.test(url)) {
    url = mergeShareurlPasscode(url, pwd)
  }
  return url
}

/** 将提取码安全写入分享链接（兼容带 # hash 的 139/189/夸克链接，严禁覆写天翼 ?code= 分享码） */
export function mergeShareurlPasscode(rawUrl: string, passcode: string): string {
  const url = String(rawUrl || '').trim()
  const code = String(passcode || '').trim()
  if (!url || !code) return url
  const isCloud189 = /cloud\.189\.cn|content\.21cn\.com/i.test(url)
  const pwdKeysRe = isCloud189
    ? /(?:[?&#](?:pwd|password|passwd|passcode|accessCode|access_code|receive_code|sharepwd)=)([A-Za-z0-9]{2,16})/i
    : /(?:[?&#](?:pwd|password|passwd|passcode|accessCode|access_code|receive_code|sharepwd|code)=)([A-Za-z0-9]{2,16})/i
  const existing = url.match(pwdKeysRe)
  if (existing && existing[1].toLowerCase() === code.toLowerCase()) return url
  const hashIdx = url.indexOf('#')
  const beforeHash = hashIdx >= 0 ? url.slice(0, hashIdx) : url
  const hashPart = hashIdx >= 0 ? url.slice(hashIdx) : ''
  const replaceRe = isCloud189
    ? /([?&])(pwd|password|passwd|passcode|accessCode|access_code)=[^&#]*/i
    : /([?&])(pwd|password|passwd|passcode|accessCode|access_code|code)=[^&#]*/i
  const replaced = beforeHash.replace(replaceRe, `$1pwd=${encodeURIComponent(code)}`)
  if (replaced !== beforeHash) return `${replaced}${hashPart}`
  const sep = beforeHash.includes('?') ? '&' : '?'
  return `${beforeHash}${sep}pwd=${encodeURIComponent(code)}${hashPart}`
}

/** 剥除分享链接上的子目录定位（#/list/share/xxx、fid= 参数），保留天翼/移动必填 hash 路由 */
export function stripShareurlSubdir(shareurl: string): string {
  return buildSubdirShareurl(shareurl, { fid: 'root' })
}

export function getTmdbTitle(item: TMDBBrief): string {
  return item.title || item.name || item.original_title || item.original_name || ''
}

export function getTmdbYear(item: TMDBBrief): string {
  const d = item.release_date || item.first_air_date
  return d ? d.slice(0, 4) : ''
}

export function getTmdbPoster(item: TMDBBrief): string {
  return item.poster_path ? `https://image.tmdb.org/t/p/w92${item.poster_path}` : ''
}

export interface EffectiveDriveOrderPill {
  key: string
  label: string
  driveType: string
  accountName: string
}

/** v3.3.1 (ROI-1 / INV-54): 0ms 纯函数按全局账号 priority 计算生效网盘与 115 磁力离线顺位胶囊。 */
export function computeEffectiveDriveOrderPills(
  accounts: Array<{
    id?: number
    name?: string
    drive_type?: string
    enabled?: boolean
    priority?: number
    is_default?: boolean
    account_role?: string | null
  }>,
  magnetFallbackEnabled: boolean,
): EffectiveDriveOrderPill[] {
  const usable = (accounts || [])
    .filter((a) => {
      if (!a || a.enabled === false) return false
      const r = String(a.account_role || 'standalone').trim().toLowerCase()
      return r !== 'sub_player' && r !== 'cas_backup'
    })
    .slice()
    .sort((a, b) => {
      const pa = Number(a.priority ?? 100) || 100
      const pb = Number(b.priority ?? 100) || 100
      if (pa !== pb) return pa - pb
      const da = a.is_default ? 0 : 1
      const db = b.is_default ? 0 : 1
      if (da !== db) return da - db
      return (Number(a.id ?? 0) || 0) - (Number(b.id ?? 0) || 0)
    })
  const pills: EffectiveDriveOrderPill[] = []
  const seenDrives = new Set<string>()
  for (const acc of usable) {
    const dt = String(acc.drive_type || '').trim().toLowerCase()
    if (!dt || seenDrives.has(dt)) continue
    seenDrives.add(dt)
    const name = String(acc.name || '').trim()
    if (dt === '115') {
      pills.push({ key: '115-share', label: '115 分享', driveType: '115', accountName: name })
      if (magnetFallbackEnabled) {
        pills.push({ key: '115-magnet', label: '115 磁力离线', driveType: 'magnet', accountName: name })
      }
    } else {
      pills.push({ key: dt, label: getDriveTypeLabel(dt), driveType: dt, accountName: name })
    }
  }
  return pills
}
