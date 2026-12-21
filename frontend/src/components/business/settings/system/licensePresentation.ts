import type { LicenseAndRulesStatus, LicenseState } from '@/api/license'
import { parseServerDate } from '@/lib/datetime'

export const stateCopy: Record<LicenseState, [string, string]> = {
  none: ['公益基础版', '个人自建不限时，10 大网盘每种限绑 1 个账号，无需激活即可使用。'],
  pro_active: ['Pro 赞助支持版', '授权生效中。感谢你支持项目持续开发与维护。'],
  grace: ['Pro 宽限期', '进阶功能仍可用。联网后可点击「立即同步续租」核验授权。'],
  legacy_grace: ['老用户 60 天无缝过渡', '从首次升级起享有完整 Pro 能力，过渡期内无需操作。'],
  fallback_active: ['离线版本保底', '当前版本在保底范围内，离线也可继续使用 Pro 功能。'],
  expired_degraded: ['已回落基础版', '进阶设置已保留。如果只是暂时断网，联网后可同步续租。'],
  revoked: ['授权已解除', '本机已回落基础版。可查看已绑设备，核对席位后重新激活。'],
  device_mismatch: ['设备不匹配', '证书属于其他设备，请点击换机或重新激活。'],
  time_untrusted: ['时钟异常', '请校准本机日期、时间与时区，再联网点击「立即同步续租」。'],
  invalid_cert: ['证书无法验证', '请重新导入属于本机的完整证书，或联网重新激活。'],
  online_recheck_required: ['需要联网复验', '本地授权状态需要重新联网核验，请点击「立即同步续租」恢复进阶能力。基础播放和媒体库不受影响。'],
}

const dateTime = new Intl.DateTimeFormat('zh-CN', {
  year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
})

export function licenseTime(value?: string | null) {
  const date = parseServerDate(value)
  return date ? dateTime.format(date) : '暂无记录'
}

export function fallbackRange(version?: string | null) {
  if (!version) return '暂无版本保底'
  const clean = version.replace(/^v/i, '')
  const major = clean.match(/^(\d+)\.999\.999$/)
  return major ? `v${major[1]}.x 全周期保底` : `保底覆盖至 v${clean}`
}

// 仅用于展示，是否生效始终取自服务端。
export function graceProgress(status: LicenseAndRulesStatus) {
  if (['none', 'device_mismatch', 'revoked', 'invalid_cert', 'time_untrusted', 'online_recheck_required'].includes(status.state)) return null
  const legacy = status.state === 'legacy_grace'
  const total = legacy ? 60 : Math.max(1, status.offline_grace_total_days || 14)
  const until = legacy ? status.legacy_grace_until : status.offline_until
  const reported = legacy ? status.days_remaining : status.offline_grace_days_remaining
  const deadline = parseServerDate(until)
  const remaining = reported ?? (deadline ? Math.ceil((deadline.getTime() - Date.now()) / 86400000) : null)
  if (remaining == null) return null
  const days = Math.min(total, Math.max(0, remaining))
  return { title: legacy ? '老用户过渡期' : '断网续租宽限', total, days, until }
}

export function formatLicenseKey(value: string) {
  const raw = value.trim().toUpperCase()
  if ('CAS-PRO-'.startsWith(raw)) return raw
  const compact = raw.replace(/[^A-Z0-9]/g, '')
  const prefixed = /^CAS[- ]PRO/.test(raw) || (compact.startsWith('CASPRO') && compact.length === 26)
  const groups = (prefixed ? compact.slice(6) : compact).match(/.{1,5}/g)
  return groups ? 'CAS-PRO-' + groups.join('-') : ''
}

export function validLicenseKey(value: string) {
  return /^CAS-PRO-(?:[A-Z0-9]{5}-){3}[A-Z0-9]{5}$/.test(value)
}
