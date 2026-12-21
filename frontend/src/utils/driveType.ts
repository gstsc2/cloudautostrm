export type DriveType = 'quark' | '115' | 'baidu' | 'xunlei' | 'aliyun' | 'uc' | '123pan' | 'cloud189' | 'cloud139' | 'guangya'

export const DRIVE_TYPE_LABELS: Record<string, string> = {
  quark: '夸克',
  '115': '115',
  baidu: '百度网盘',
  xunlei: '迅雷',
  aliyun: '阿里云盘',
  uc: 'UC',
  '123pan': '123 盘',
  cloud189: '天翼云盘',
  cloud139: '移动云盘',
  guangya: '光鸭云盘',
  openlist: 'OpenList 边缘网盘',
}

export function getDriveTypeLabel(code: string | null | undefined) {
  const key = String(code || '').trim()
  const normalized = key.toLowerCase()
  return Object.hasOwn(DRIVE_TYPE_LABELS, normalized) ? DRIVE_TYPE_LABELS[normalized] : key || '未知类型'
}

export const driveTypeLabel = getDriveTypeLabel

/** 兼容旧版来源名称，例如「夸克 (quark)」。保留用户自定义的账号名。 */
export function driveSourceLabel(label: string) {
  const value = label.trim()
  const suffix = /^(.*?)\s*[(（]([a-z0-9]+)[)）]$/i.exec(value)
  const code = (suffix?.[2] || value).toLowerCase()
  if (!Object.hasOwn(DRIVE_TYPE_LABELS, code)) return value
  const name = suffix?.[1]?.trim()
  const drive = driveTypeLabel(code)
  return !name || name === drive || name.toLowerCase() === code ? drive : `${name}（${drive}）`
}

export function detectDriveTypeByUrl(url: string): DriveType | null {
  const raw = String(url || '').trim()
  if (!/^https?:\/\//i.test(raw)) return null
  let host: string
  try {
    host = new URL(raw).hostname.replace(/\.$/, '').toLowerCase()
  } catch {
    return null
  }
  if (/(^|\.)pan\.quark\.cn$/.test(host)) return 'quark'
  if (/(^|\.)(115|anxia|115cdn|115vod)\.com$/.test(host)) return '115'
  if (/(^|\.)(pan|yun)\.baidu\.com$/.test(host)) return 'baidu'
  if (/(^|\.)pan\.xunlei\.com$/.test(host)) return 'xunlei'
  if (/(^|\.)(alipan|aliyundrive)\.(com|cn)$/.test(host)) return 'aliyun'
  if (/(^|\.)(drive|fast)\.uc\.cn$/.test(host)) return 'uc'
  if (/(^|\.)(123pan|123865|123864|123684|123685|123952|123912|123592|123565|123242)\.(com|cn)$/.test(host)) return '123pan'
  if (/(^|\.)(cloud\.189\.cn|content\.21cn\.com)$/.test(host)) return 'cloud189'
  if (/(^|\.)(yun|caiyun|mcloud)\.139\.com$/.test(host)) return 'cloud139'
  if (/(^|\.)(guangyapan\.com|guangya\.cn)$/.test(host)) return 'guangya'
  return null
}
