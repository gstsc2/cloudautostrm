import { detectDriveTypeByUrl } from './driveType'

/**
 * 分享链接子目录定位工具（主链接预览、备用链接预览、搜索结果详情预览共用）。
 */

export function isCloud139HashShareurl(shareurl: string): boolean {
  const s = String(shareurl || '').trim()
  return (
    /^https?:\/\/(?:yun|caiyun|mcloud)\.139\.com/i.test(s)
    || /^https?:\/\/(?:[a-z0-9-]+\.)?cloud\.189\.cn\/[^\s#]*#\/(?:t|s)\//i.test(s)
    || /^https?:\/\/content\.21cn\.com/i.test(s)
  )
}

const locationKey = /^(?:fid|cid|pid|pdir_fid|parent_?id|parent_?file_?id|folder_?id|file_?id|catalogid|path|dir)$/i

function splitLocation(part: string) {
  const [path, query = ''] = part.split('?', 2)
  const params = query.split('&').filter(p => p && !locationKey.test(p.split('=', 1)[0]))
  return { path, params }
}

function joinLocation(path: string, params: string[]) {
  return params.length ? path + '?' + params.join('&') : path
}

export function normalizeDirectory(fid: string | null | undefined) {
  const value = String(fid ?? '').trim()
  return ['0', 'root', '/'].includes(value) ? '' : value
}

export function buildSubdirShareurl(shareurl: string, dir?: { fid?: string | null; name?: string | null }): string {
  const raw = String(shareurl || '').trim()
  if (!raw) return raw
  const fid = normalizeDirectory(dir?.fid)
  const [head, fragment = ''] = raw.split('#', 2)
  const base = splitLocation(head)
  const hash = splitLocation(fragment)
  const drive = detectDriveTypeByUrl(raw)
  const encoded = encodeURIComponent(fid)
  // 保留移动、天翼的分享路由和原始分享码（可能是无键参数）。
  if (isCloud139HashShareurl(raw) && hash.path && !hash.path.startsWith('/list/share/')) {
    if (fid) hash.params.push('fid=' + encoded)
    return joinLocation(base.path, base.params) + '#' + joinLocation(hash.path, hash.params)
  }

  // 原目录 hash 中也可能携带访问码。
  base.params.push(...hash.params)
  if (/^(?:pwd|password|passcode|code)=/i.test(hash.path)) base.params.push(hash.path)
  if (/^(?:115|baidu|cloud189)$/.test(drive || '') && /^[a-z0-9]{4,8}$/i.test(hash.path)) {
    base.params.push('pwd=' + hash.path)
  }
  if (drive === 'aliyun') {
    base.path = base.path.replace(/\/folder\/.*$/i, '').replace(/\/$/, '')
    if (fid) base.path += '/folder/' + encoded
  } else if (fid && (isCloud139HashShareurl(raw) || drive === 'cloud189' || drive === 'baidu')) {
    base.params.push((drive === 'baidu' && fid.startsWith('/') ? 'path=' : 'fid=') + encoded)
  } else if (fid) {
    return joinLocation(base.path, base.params) + '#/list/share/' + encoded
  }
  return joinLocation(base.path, base.params)
}

export function hasShareDirectory(shareurl: string) {
  return /\/folder\/[^/?#]+|#\/list\/share\//i.test(shareurl)
    || shareurl.split(/[?&#]/).slice(1).some(part => locationKey.test(part.split('=', 1)[0]))
}
