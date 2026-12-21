import type { ProviderCapabilities } from '@/types/dl302'
import type { DriveScanProfileItem } from '@/types/extensions'

export type QuarkPresetKey = 'lan_remux' | 'anti_limit_302' | 'multi_wan_smooth'

export const QUARK_PRESETS: ReadonlyArray<{
  key: QuarkPresetKey
  title: string
  badge: string
  desc: string
}> = [
  {
    key: 'lan_remux',
    title: '家庭内网看 4K 原盘',
    badge: '画质无损',
    desc: '家中看原画，保留音轨和画质。出门改用云端转码，节省家中上传带宽。',
  },
  {
    key: 'anti_limit_302',
    title: '内外网都用云端转码',
    badge: '最省心推荐',
    desc: '优先直连夸克或 UC 的转码视频，减少下载额度消耗。',
  },
  {
    key: 'multi_wan_smooth',
    title: '多人外网兼顾流畅',
    badge: '多人共享',
    desc: '优先用较小的视频流。需要网页播放时，可能占用服务器带宽。',
  },
]

export const QUARK_PLAY_MODE_GUIDES: Record<
  'all_streaming' | 'wan_streaming' | 'download',
  {
    title: string
    tags: { text: string; tone: 'emerald' | 'sky' | 'amber' }[]
    scenario: string
    pros: string
    cons: string
  }
> = {
  all_streaming: {
    title: '内外网都用云端转码直连（推荐）',
    tags: [{ text: '省下载额度', tone: 'emerald' }, { text: '优先直连', tone: 'sky' }],
    scenario: '日常看剧，希望尽快开始播放。',
    pros: '在家和外出都优先直连云端处理过的视频，减少下载额度消耗。',
    cons: '部分音轨、字幕和画质细节可能丢失。新上传的影片有时需要等待。',
  },
  wan_streaming: {
    title: '仅外网用云端转码直连',
    tags: [{ text: '在家看原画', tone: 'emerald' }, { text: '外出省流量', tone: 'sky' }],
    scenario: '在家看原画，出门用手机追剧。',
    pros: '保留家中观看的画质和音轨，在外减少流量消耗。',
    cons: '需要正确设置内网范围。家中播放原画仍会消耗下载额度。',
  },
  download: {
    title: '原画下载',
    tags: [{ text: '原始画质', tone: 'emerald' }, { text: '使用下载额度', tone: 'amber' }],
    scenario: '需要完整画质、多音轨或内嵌字幕。',
    pros: '按原始文件播放，不转换画质或声音。',
    cons: '可能因下载额度不足而限速。通过网页中转还会占用服务器带宽。',
  },
}

interface PlaybackGuide {
  title: string
  scenario: string
  pros: string
  cons: string
}

export const QUARK_API_GUIDES: Record<'auto' | 'tv' | 'web', PlaybackGuide> = {
  auto: {
    title: '自动（优先电视端）',
    scenario: '适合多数个人和家庭用户。',
    pros: '优先使用电视端登录，无法使用时尝试网页端。',
    cons: '多人在不同地区共用账号时，网盘可能限制播放。',
  },
  tv: {
    title: '仅电视端',
    scenario: '已扫码登录电视端，希望播放器直接连接网盘。',
    pros: '优先直连，减少服务器流量。',
    cons: '登录过期后需要重新扫码。异地同时观看可能受限。',
  },
  web: {
    title: '仅网页端',
    scenario: '只登录了网页端，并且允许服务器转发视频。',
    pros: '无需电视端扫码。',
    cons: '需要允许中转，会占用服务器的上传和下载带宽。',
  },
}

export const QUARK_TRANSPORT_GUIDES: Record<'auto' | 'proxy' | 'redirect', PlaybackGuide> = {
  auto: {
    title: '自动（推荐）',
    scenario: '根据账号登录方式选择合适的播放方式。',
    pros: '电视端优先直连，网页端在允许时使用服务器中转。',
    cons: '不同账号的播放方式可能不同，可在播放记录中查看。',
  },
  proxy: {
    title: '使用本机中转',
    scenario: '播放器无法直接打开网盘链接，且服务器带宽充足。',
    pros: '由服务器代为读取影片，兼容更多播放器。',
    cons: '需要允许中转。多人看高清影片时，服务器带宽可能不足。',
  },
  redirect: {
    title: '仅 302 直连',
    scenario: '已用电视端登录，播放器可以直接打开网盘链接。',
    pros: '播放器直接从网盘获取视频，服务器只提供链接。',
    cons: '部分网页端链接需要登录信息，播放器可能无法打开。',
  },
}

export const WORKBENCH_WHO_NEEDS_IT: ReadonlyArray<{
  audience: string
  setup: string
  capacity: string
}> = [
  {
    audience: '个人或家庭',
    setup: '保留常规账号即可。',
    capacity: '家中多台设备共用宽带时，可在第 1 步确认家宽。',
  },
  {
    audience: '亲友共享',
    setup: '同一网盘设一个主号，再绑定播放子号。',
    capacity: '优先用子号播放，子号不可用时由主号接手。',
  },
  {
    audience: '多人同时观看',
    setup: '增加播放子号，或在其他网盘备好同一部影片。',
    capacity: '确认影片已备好后，再将主号设为「只存片，不播放」。',
  },
]

export function routingMessage(message: unknown, fallback: string): string {
  if (typeof message !== 'string') return fallback
  if (/\b4200040\b|限制分享|分享受限/.test(message)) return '网盘暂时限制了分享，请稍后重试。'
  if (/\b429\b/.test(message)) return '请求过于频繁，请稍后重试。'
  if (/\b403\b/.test(message)) return '网盘拒绝了访问，请检查账号权限。'
  if (!/[\u4e00-\u9fff]/.test(message) || /\b(?:[45]\d{2}|\d{5,})\b|\w+_\w+|\w+=|https?:\/\//i.test(message)) return fallback
  return message
}

export function replicaJobReason(job: { state: string; last_error?: string | null; reason?: string | null }): string {
  if (['completed', 'verified', 'ready'].includes(job.state)) return ''
  const reason = job.last_error?.trim() || job.reason?.trim()
  if (!reason && job.state !== 'failed') return ''
  return routingMessage(reason, job.state === 'failed' ? '暂无失败明细，请查看运行日志' : '任务未完成，请检查账号状态和剩余空间后重试。')
}

export const replicaJobTypes: Record<string, string> = { P1: '点播时优先复制', P2: '入库后复制', P3: '核对其他网盘的影片' }

export interface DriveSeedingHint {
  sameDriveText: string
  supportsSameDriveSub: boolean
  crossDriveText: string
  crossTargetDrives: readonly string[]
}

const rapidUploadTo123Pan = '可凭文件指纹尝试零流量秒传至 123 云盘（123 云端已有同片时生效）'

export const WORKBENCH_DRIVE_SEEDING_HINTS: Record<string, DriveSeedingHint> = {
  '123pan': {
    sameDriveText: '可零流量秒传到 123 云盘播放子号',
    supportsSameDriveSub: true,
    crossDriveText: '可接收天翼、夸克、UC、百度、光鸭发来的同片零流量秒传；传到其他网盘需先下载核对',
    crossTargetDrives: [],
  },
  '115': {
    sameDriveText: '可自动复制到子号，同一部剧每次最多合并分享 25 集，支持子号互传',
    supportsSameDriveSub: true,
    crossDriveText: '可凭文件指纹尝试零流量秒传至阿里云盘（阿里云端已有同片时生效）',
    crossTargetDrives: ['aliyun'],
  },
  'cloud189': {
    sameDriveText: '优先使用家庭云已有的影片，无需重复上传',
    supportsSameDriveSub: true,
    crossDriveText: rapidUploadTo123Pan,
    crossTargetDrives: ['123pan'],
  },
  'quark': {
    sameDriveText: '可通过分享自动复制到子号，支持子号互传',
    supportsSameDriveSub: true,
    crossDriveText: rapidUploadTo123Pan,
    crossTargetDrives: ['123pan'],
  },
  'uc': {
    sameDriveText: '可通过分享自动复制到子号，支持子号互传',
    supportsSameDriveSub: true,
    crossDriveText: rapidUploadTo123Pan,
    crossTargetDrives: ['123pan'],
  },
  'baidu': {
    sameDriveText: '暂不支持自动复制到子号',
    supportsSameDriveSub: false,
    crossDriveText: rapidUploadTo123Pan,
    crossTargetDrives: ['123pan'],
  },
  'guangya': {
    sameDriveText: '只播放子号已有的影片，不自动复制',
    supportsSameDriveSub: false,
    crossDriveText: rapidUploadTo123Pan,
    crossTargetDrives: ['123pan'],
  },
  'aliyun': {
    sameDriveText: '只播放子号已有的影片，不自动复制',
    supportsSameDriveSub: false,
    crossDriveText: '可凭文件指纹尝试零流量秒传至 115 网盘（115 云端已有同片时生效）',
    crossTargetDrives: ['115'],
  },
  'cloud139': {
    sameDriveText: '可零流量秒传到移动云盘播放子号',
    supportsSameDriveSub: true,
    crossDriveText: '暂不支持零流量秒传到其他网盘（需先下载核对，带宽小时自动跳过）',
    crossTargetDrives: [],
  },
  'xunlei': {
    sameDriveText: '仅支持常规播放，不自动复制到子号',
    supportsSameDriveSub: false,
    crossDriveText: '不支持跨盘零流量秒传',
    crossTargetDrives: [],
  },
  'openlist': {
    sameDriveText: '仅支持常规播放，不自动复制到子号',
    supportsSameDriveSub: false,
    crossDriveText: '不支持跨盘零流量秒传',
    crossTargetDrives: [],
  },
}

// Fallbacks mirror PROVIDER_CAPABILITIES and the lsdir scan profiles.
type BuiltinDrive = {
  scan: [number, number]
  playback: string
  seeding: string
  summary: string
  writes?: number
  remoteDelete?: boolean
}
const existingOnly = { seeding: '仅使用已有影片', remoteDelete: false }
const playerBound = {
  ...existingOnly,
  playback: '需本机中转播放',
  summary: '请开启「允许中转」并勾选此网盘。默认禁止远程删除，不自动复制到子号。',
}
const direct = { playback: '直连网盘播放（本机不转发视频）', seeding: '零流量秒传到子号', writes: 30 }
const tvFirst = { playback: '优先电视端转码直连，网页端自动中转', seeding: '通过分享自动复制到子号', writes: 12 }
const builtinDrives: Record<string, BuiltinDrive> = {
  '115': {
    scan: [1, 1], playback: '直连网盘播放（各播放器单独获取链接）', seeding: '同一部剧合并分享，可开启子号互传', writes: 5,
    summary: '每个账号默认只允许 1 个外网地址观看，换地址等待 2 小时。同一部剧可合并分享，减少主号的分享次数。',
  },
  '123pan': {
    ...direct, scan: [2.5, 2],
    summary: '不限制同时观看的地址数。多人同时看同一部影片受限时，会自动复制一份临时播放。复制到子号支持零流量秒传。',
  },
  cloud139: {
    ...direct, scan: [2, 2],
    summary: '不限制同时观看的地址数。可零流量秒传到子号，扫描网盘遇到异常时会自动降速。',
  },
  cloud189: {
    scan: [3, 3], playback: direct.playback, seeding: '优先用家庭云已有影片', writes: 5,
    summary: '不限制同时观看的地址数，优先使用家庭云已有的影片，扫描速度可留空使用默认值。',
  },
  quark: {
    ...tvFirst, scan: [1, 1],
    summary: '优先直连电视端转码视频，节省下载额度。扫描时会控制速度，减少网盘限制。',
  },
  uc: {
    ...tvFirst, scan: [1, 1],
    summary: '优先直连电视端转码视频，节省下载额度。扫描时会控制速度，减少网盘限制。',
  },
  aliyun: {
    scan: [1.2, 1], playback: '直连网盘播放', seeding: '只播放子号已有的影片',
    summary: '播放时自动提供网盘要求的来源信息。每次只运行一个扫描任务，避免触发网盘限制。',
  },
  baidu: { ...playerBound, scan: [1.5, 2] },
  xunlei: { ...playerBound, scan: [1.5, 1] },
  guangya: {
    ...existingOnly, scan: [1.5, 2], playback: '自动兼容直连与中转',
    summary: '光鸭云盘没有回收站，系统已默认禁止远程删除与自动清理，防止误删原片。',
  },
  openlist: {
    ...existingOnly, scan: [1.5, 1], playback: '常规直连 / 按配置转发',
    summary: '按 OpenList 设置播放。默认禁止远程删除，不自动复制到子号。',
  },
}

export function getDriveBuiltinPolicyInfo(
  driveType: string, capability?: Partial<ProviderCapabilities>, scanProfile?: Partial<DriveScanProfileItem>,
) {
  const key = driveType.trim().toLowerCase()
  const base = builtinDrives[key]
  const strict = capability?.strict_egress ?? (key === '115')
  const maxIps = capability?.max_concurrent_egress_default ?? (strict ? 1 : 0)
  const cooldown = capability?.recent_ip_history_min ?? (strict ? 120 : 0)
  const writes = capability?.write_per_min ?? base?.writes
  const rps = scanProfile?.default_rps ?? base?.scan[0] ?? 1.2
  const speed = Number.isInteger(rps) ? rps.toFixed(1) : String(rps)
  const concurrency = scanProfile?.default_concurrency ?? base?.scan[1] ?? 1
  const limit = maxIps > 0 ? `单号限 ${maxIps} 个地址` : '不限同时观看地址数'
  const chips = base ? [base.playback] : []
  chips.push(cooldown ? `${limit} · 换地址等 ${cooldown} 分` : limit)
  if (key === '123pan') chips.push('多人同时观看受限时临时复制一份播放')
  if (base) chips.push(base.seeding)
  if (base?.writes && writes) chips.push(`子号每分钟最多复制 ${writes} 次`)
  if ((capability?.remote_delete ?? base?.remoteDelete) === false) chips.push('禁用远程删除')
  chips.push(`每秒扫描 ${speed} 次 · 同时运行 ${concurrency} 个任务`)
  let summary = base?.summary ?? '留空即可使用网盘的默认播放和扫盘设置。'
  if (key === '115' && (cooldown !== 120 || maxIps !== 1)) {
    const wait = cooldown ? `换地址等待 ${cooldown} 分钟` : '换地址无需等待'
    summary = `${limit}，${wait}。同一部剧可合并分享，减少主号的分享次数。`
  }
  return {
    chips,
    summary,
    defaultMaxIpsPlaceholder: maxIps ? `默认 ${maxIps} 个` : '默认不限',
    defaultCooldownPlaceholder: `默认 ${cooldown} 分钟`,
    defaultScanRpsPlaceholder: `默认 ${speed} 次/秒`,
    defaultScanConcurrencyPlaceholder: `默认 ${concurrency}`,
  }
}

export function getDriveSeedingHint(driveType: string): DriveSeedingHint | null {
  const key = String(driveType || '').trim().toLowerCase()
  return Object.prototype.hasOwnProperty.call(WORKBENCH_DRIVE_SEEDING_HINTS, key)
    ? WORKBENCH_DRIVE_SEEDING_HINTS[key] : null
}

export const CAS_ZERO_TRAFFIC_SUMMARY = '天翼、夸克、UC、百度和光鸭可零流量秒传到 123 云盘。115 与阿里云盘可互相秒传。123 和移动云盘可秒传到同盘子号，传到其他网盘需先下载并核对影片，带宽较小时自动跳过。'

function driveMatrixRow(type: string, drive: string, multiRole: string, note: string) {
  const hint = WORKBENCH_DRIVE_SEEDING_HINTS[type]
  return { drive, multiRole, seeding: hint.sameDriveText, casBackup: hint.crossDriveText, note }
}

export const WORKBENCH_DRIVE_MATRIX = [
  driveMatrixRow('123pan', '123 云盘', '支持', '无需本机下载再上传。'),
  driveMatrixRow('115', '115 网盘', '支持', '默认每个账号限 1 个观看地址，换地址等待 2 小时。可限制每日分享次数，复制前会检查剩余空间。'),
  driveMatrixRow('cloud189', '天翼云盘', '支持', '先检查家庭空间是否已有影片。'),
  driveMatrixRow('quark', '夸克 / UC', '支持', '可用云端转码节省下载额度。'),
  driveMatrixRow('baidu', '百度网盘', '常规播放', '播放时需允许本机中转。'),
  driveMatrixRow('guangya', '光鸭云盘', '支持', '没有回收站，已禁用远程删除。'),
  driveMatrixRow('aliyun', '阿里云盘', '支持', '请先确认子号中已有影片。'),
  driveMatrixRow('cloud139', '移动云盘（139）', '支持', '无需本机下载再上传。'),
  driveMatrixRow('xunlei', '迅雷 / OpenList', '常规播放', 'OpenList 仅支持常规账号。'),
]

export const WORKBENCH_SETUP_STEPS = [
  { step: '1', title: '选环境', detail: '带宽有限时选「只直连网盘」。选「允许中转」时，勾选网盘并填写路数和带宽上限。' },
  { step: '2', title: '分配账号', detail: '自动分配主子号，或点「改角色」手动绑定。可用「模拟预演」查看账号分配。' },
  { step: '3', title: '保存并核对', detail: '保存后查看顶部两个版本。未同步时，按提示处理并重新检查。' },
]

export function parseCIDRText(text: string): string[] | null {
  const parts = String(text || '')
    .split(/[\r\n,]+/)
    .map((s) => s.trim())
    .filter(Boolean)
  if (!parts.length) return null
  return Array.from(new Set(parts))
}
