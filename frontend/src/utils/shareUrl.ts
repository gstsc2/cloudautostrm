/**
 * 分享链接子目录定位工具（主链接预览、备用链接预览、搜索结果详情预览共用）。
 */

export function isCloud139HashShareurl(shareurl: string): boolean {
  return /^https?:\/\/(?:yun|caiyun)\.139\.com/i.test(String(shareurl || '').trim())
}

export function buildSubdirShareurl(shareurl: string, dir?: { fid?: string | null; name?: string | null }): string {
  const raw = String(shareurl || '').trim()
  const fid = String(dir?.fid || '').trim()
  // 路径型 fid（如百度网盘的 '/'、'/我的资源'）无法嵌入 URL 定位，直接返回原链接，避免正则拼接把链接截断成裸域名
  if (fid.includes('/')) return raw
  if (isCloud139HashShareurl(raw)) {
    const [head, fragment = ''] = raw.split('#', 2)
    if (fragment) {
      const [fragPath, fragQuery = ''] = fragment.split('?', 2)
      const parts = fragQuery
        .split('&')
        .map((x) => String(x || '').trim())
        .filter((x) => x && !x.startsWith('fid='))
      if (fid && !['0', 'root'].includes(fid)) parts.push(`fid=${encodeURIComponent(fid)}`)
      return `${head}#${parts.length ? `${fragPath}?${parts.join('&')}` : fragPath}`
    }
    let nextHead = head.replace(/([?&])fid=[^&#]*/g, '$1').replace(/[?&]+$/, '').replace('?&', '?')
    if (fid && !['0', 'root'].includes(fid)) {
      nextHead = `${nextHead}${nextHead.includes('?') ? '&' : '?'}fid=${encodeURIComponent(fid)}`
    }
    return nextHead
  }
  if (!fid || fid === '0') {
    const match = raw.match(/.*s\/[a-zA-Z0-9\-_]+(\?[^#]*)?/)
    return (match ? match[0] : raw.split('#')[0]).trim()
  }
  if (raw.includes(fid)) {
    const escapedFid = fid.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
    const m = raw.match(new RegExp(`.*/${escapedFid}[^/]*`))
    if (m?.[0]) return m[0]
  }
  if (raw.includes('#/list/share')) {
    return `${raw.split('#')[0]}#/list/share/${fid}`
  }
  return `${raw.split('#')[0]}#/list/share/${fid}`
}
