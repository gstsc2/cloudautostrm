export const MULTI_FOLDER_PACK_HINT =
  '检测到该链接包含多个文件夹（疑似合集包），建议点击右侧「预览选目录」勾选目标剧集子目录'

export interface SharePackHintPreviewInput {
  ok?: boolean | null
  video_count?: number | null
  identified_tmdb_id?: number | string | null
  root_dir_names?: readonly string[] | null
}

function hasIdentifiedTmdbId(value: number | string | null | undefined): boolean {
  if (value === null || value === undefined) return false
  const text = String(value).trim()
  if (!text) return false
  const num = Number(text)
  return Number.isFinite(num) ? num > 0 : true
}

/**
 * 判定分享链接批次预览结果是否属于「未识别出单部作品的多文件夹疑似合集包」。
 */
export function shouldShowMultiFolderPackHint(preview?: SharePackHintPreviewInput | null): boolean {
  if (!preview || !preview.ok) return false
  if (Number(preview.video_count || 0) <= 0) return false
  if (hasIdentifiedTmdbId(preview.identified_tmdb_id)) return false
  const dirs = (preview.root_dir_names || [])
    .map((name) => String(name || '').trim())
    .filter(Boolean)
  return dirs.length >= 2
}

/**
 * 计算主分享链接下方是否展示「疑似合集包选目录引导」文案。
 * 当传入 batchPreview（包括 null）时，严格以 batchPreview.identified_tmdb_id / video_count / root_dir_names 为准，
 * 不再回退读取表单中预填的 state.tmdb_id，避免以下两类误判：
 * 1) 已有 TMDB 的任务粘贴多剧合集包时漏提示；
 * 2) 空文件夹合集包（video_count === 0）误提示。
 */
export function getMultiFolderPackHint(params: {
  batchPreview?: SharePackHintPreviewInput | null
  previewItems?: ReadonlyArray<{ is_dir?: boolean | null; name?: string | null }> | null
  identifiedTmdbId?: number | string | null
  shareurl?: string | null
  previewError?: string | null
  mainLinkStatus?: string | null
}): string {
  if (!String(params.shareurl || '').trim()) return ''
  if (String(params.previewError || '').trim()) return ''
  if (params.mainLinkStatus === 'invalid') return ''
  if ('batchPreview' in params) {
    return shouldShowMultiFolderPackHint(params.batchPreview)
      ? MULTI_FOLDER_PACK_HINT
      : ''
  }
  if (hasIdentifiedTmdbId(params.identifiedTmdbId)) return ''

  const rootDirNames = (params.previewItems || [])
    .filter((item) => Boolean(item?.is_dir))
    .map((item) => String(item?.name || '').trim())
    .filter(Boolean)

  return rootDirNames.length >= 2 ? MULTI_FOLDER_PACK_HINT : ''
}
