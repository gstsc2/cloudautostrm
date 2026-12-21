export type SavepathRecommendMode = 'transfer' | 'library'

export interface RecommendAccountLike {
  id?: number
  name: string
  drive_type?: string | null
  enabled?: boolean
  is_default?: boolean
  priority?: number | null
  config?: Record<string, any> | null
}

export interface RecommendMonitorSourceLike {
  id: number
  source_type?: string | null
  account_name?: string | null
  dir_path?: string | null
  enabled?: boolean
}

export interface RecommendOrganizeTaskLike {
  id?: number
  source_id: number
  target_root?: string | null
  enabled?: boolean
}

export interface RecommendCategoryRuleItem {
  target: string
  match?: {
    genre_ids?: number[]
    original_language?: string[]
    origin_country?: string[]
  } | null
}

export interface RecommendCategoryRules {
  movie?: RecommendCategoryRuleItem[] | null
  tv?: RecommendCategoryRuleItem[] | null
}

export interface SavepathAutoMeta {
  mode: SavepathRecommendMode
  drive_type: string | null
  managed_root: string
  relative_subpath: string
  applied_path: string
  user_customized: boolean
}

export interface SavepathCandidate {
  path: string
  source: string
  mode: SavepathRecommendMode
  managedRoot: string
  relativeSubpath: string
  driveType: string | null
}

export type SavepathModeSource = 'manual' | 'user_pref' | 'smart_default'

export interface EffectiveSavepathModeResult {
  mode: SavepathRecommendMode
  source: SavepathModeSource
}

/**
 * Phase 5-2 追剧保存路径双策略优先级：本次手选 > 后端用户偏好 > 智能初值。
 * 智能初值（未设过偏好时：开监控整理→默认转存、未开→默认直达）绝不写入持久化偏好。
 */
export function resolveEffectiveSavepathMode(params: {
  manualChoice?: SavepathRecommendMode | null
  userPref?: SavepathRecommendMode | null
  hasActiveMonitorOrganize: boolean
}): EffectiveSavepathModeResult {
  if (params.manualChoice === 'transfer' || params.manualChoice === 'library') {
    return { mode: params.manualChoice, source: 'manual' }
  }
  if (params.userPref === 'transfer' || params.userPref === 'library') {
    return { mode: params.userPref, source: 'user_pref' }
  }
  return {
    mode: params.hasActiveMonitorOrganize ? 'transfer' : 'library',
    source: 'smart_default',
  }
}

export interface DirectLibraryGateResult {
  allowed: boolean
  fallbackReason: string
}

/**
 * 直达媒体库二次把关：TMDB 已匹配 + 分类规则命中 + 目标目录合法且落在受管媒体库根内。
 */
export function validateDirectLibraryCandidate(params: {
  tmdbId?: number | string | null
  tmdbDetail: any
  categoryRuleTarget: string
  libraryCandidate: SavepathCandidate | null
}): DirectLibraryGateResult {
  const numTmdb = Number(params.tmdbId ?? params.tmdbDetail?.id ?? 0)
  const hasTmdb = Number.isFinite(numTmdb) && numTmdb > 0
  if (!hasTmdb) {
    return {
      allowed: false,
      fallbackReason: '当前链接尚未匹配 TMDB 影片信息，已自动回退到转存目录（您的「直达媒体库」偏好保持不变）',
    }
  }
  if (!String(params.categoryRuleTarget || '').trim()) {
    return {
      allowed: false,
      fallbackReason: '当前作品未命中分类规则，已自动回退到转存目录等待整理（您的「直达媒体库」偏好保持不变）',
    }
  }
  const cand = params.libraryCandidate
  const validDir = Boolean(
    cand
    && cand.path
    && cand.managedRoot
    && cand.managedRoot !== '/'
    && !cand.path.includes('..')
    && isPathWithinRoot(cand.path, cand.managedRoot),
  )
  if (!validDir) {
    return {
      allowed: false,
      fallbackReason: '目标媒体库目录尚未就绪，已自动回退到转存目录（您的「直达媒体库」偏好保持不变）',
    }
  }
  return { allowed: true, fallbackReason: '' }
}

export interface RecommendSavepathsInput {
  accounts: RecommendAccountLike[]
  accountChoice: string
  preferredAccounts: string[]
  driveType: string | null
  mediaType: string
  taskname: string
  tmdbId?: number | string | null
  tmdbDetail: any
  appendFolderTmdbId?: boolean
  categoryRules: RecommendCategoryRules | null
  monitorSources: RecommendMonitorSourceLike[]
  organizeTasks: RecommendOrganizeTaskLike[]
  modePref: SavepathRecommendMode
  enforceDirectGate?: boolean
}

export interface RecommendSavepathsResult {
  transfer: SavepathCandidate | null
  library: SavepathCandidate | null
  chosen: SavepathCandidate | null
  targetAccount: RecommendAccountLike | null
  nameSeg: string
  directEligible?: boolean
  directFallbackReason?: string
}

export function normalizeSavepath(value: string | null | undefined): string {
  const raw = String(value || '').trim().replace(/\\/g, '/')
  if (!raw) return ''
  const rawParts = raw.split('/').map((s) => s.trim()).filter(Boolean)
  const clean: string[] = []
  for (const seg of rawParts) {
    if (seg === '.') continue
    if (seg === '..') {
      if (clean.length > 0) clean.pop()
      continue
    }
    clean.push(seg)
  }
  if (clean.length === 0) return '/'
  return `/${clean.join('/')}`
}

export function isPathWithinRoot(path: string | null | undefined, root: string | null | undefined): boolean {
  const normPath = normalizeSavepath(path)
  const normRoot = normalizeSavepath(root)
  if (!normPath || !normRoot || normRoot === '/') return false
  return normPath === normRoot || normPath.startsWith(`${normRoot}/`)
}

export function sortEnabledAccounts(accounts: RecommendAccountLike[]): RecommendAccountLike[] {
  return [...(accounts || [])]
    .filter((a) => a && a.enabled !== false)
    .sort((a, b) => {
      const pa = Number.isFinite(Number(a.priority)) ? Number(a.priority) : 100
      const pb = Number.isFinite(Number(b.priority)) ? Number(b.priority) : 100
      if (pa !== pb) return pa - pb
      const da = a.is_default ? 1 : 0
      const db = b.is_default ? 1 : 0
      if (da !== db) return db - da
      return (Number(a.id) || 0) - (Number(b.id) || 0)
    })
}

export function resolveTargetAccountForRecommend(params: {
  accounts: RecommendAccountLike[]
  accountChoice: string
  preferredAccounts: string[]
  driveType: string | null
}): RecommendAccountLike | null {
  const list = params.accounts || []
  const choice = String(params.accountChoice || '').trim()
  if (choice && choice !== '__AUTO__') {
    const exact = list.find((a) => String(a.name) === choice)
    if (exact) return exact
  }
  const prefs = (params.preferredAccounts || []).map((x) => String(x || '').trim()).filter(Boolean)
  for (const pname of prefs) {
    const hit = list.find((a) => String(a.name) === pname && a.enabled !== false)
    if (hit) return hit
  }
  for (const pname of prefs) {
    const hit = list.find((a) => String(a.name) === pname)
    if (hit) return hit
  }
  const dt = String(params.driveType || '').trim().toLowerCase()
  const enabledSorted = sortEnabledAccounts(list)
  if (dt) {
    const sameEnabled = enabledSorted.find((a) => String(a.drive_type || '').trim().toLowerCase() === dt)
    if (sameEnabled) return sameEnabled
    const anySame = list.find((a) => String(a.drive_type || '').trim().toLowerCase() === dt)
    if (anySame) return anySame
  }
  // INV-08: 自动选号且无链接/无优先队列时，回退默认最高优先级启用账号，确保仍能识别受管转存目录与媒体库根
  return enabledSorted[0] || list[0] || null
}

export function categoryFromTmdb(mt: string, detail: any): string {
  const mediaType = String(mt || '').toLowerCase()
  if (mediaType === 'movie') return '电影'
  const genres = Array.isArray(detail?.genres) ? detail.genres : []
  const ids = new Set<number>()
  const names = new Set<string>()
  for (const g of genres) {
    const id = Number((g as any)?.id)
    if (Number.isFinite(id) && id > 0) ids.add(id)
    const n = String((g as any)?.name || '').trim().toLowerCase()
    if (n) names.add(n)
  }
  const hasAnime = ids.has(16) || Array.from(names).some((n) => n.includes('animation') || n.includes('动画'))
  if (hasAnime) return '动漫'
  const varietyIds = new Set([10764, 10767, 10763])
  const hasVariety =
    Array.from(varietyIds).some((id) => ids.has(id))
    || Array.from(names).some((n) => n.includes('reality') || n.includes('talk') || n.includes('真人秀') || n.includes('脱口秀'))
  if (hasVariety) return '综艺'
  return '电视剧'
}

export function ensureCategorySegment(base: string, category: string): string {
  const p = normalizeSavepath(base)
  const c = String(category || '').trim()
  if (!p || !c) return p
  const segs = p.split('/').filter(Boolean)
  if (segs.includes(c)) return p
  return normalizeSavepath(`${p}/${c}`)
}

export function yearFromTmdbDetail(mt: string, detail: any): number | null {
  const mediaType = String(mt || '').toLowerCase()
  const raw = mediaType === 'movie' ? String(detail?.release_date || '') : String(detail?.first_air_date || '')
  if (raw.length >= 4 && /^\d{4}/.test(raw)) return Number(raw.slice(0, 4))
  return null
}

export function appendYearSuffix(name: string, year: number | null): string {
  const n = String(name || '').trim()
  if (!n) return ''
  if (!year || !Number.isFinite(year) || year < 1900 || year > 2100) return n
  if (/\(\d{4}\)\s*$/.test(n)) return n
  return `${n}(${year})`
}

export function appendTmdbIdSuffix(name: string, tmdbId?: number | string | null): string {
  const n = String(name || '').trim()
  if (!n) return ''
  const rawId = String(tmdbId ?? '').trim()
  if (!/^[1-9]\d*$/.test(rawId)) return n
  if (/tmdb(?:_?id|-)/i.test(n)) return n
  return `${n} [tmdbid=${rawId}]`
}

export function matchCategoryRuleTarget(
  mt: string,
  detail: any,
  rules: RecommendCategoryRules | null,
): string {
  if (!rules) return ''
  const bucket = mt === 'movie' ? (rules.movie || []) : (rules.tv || [])
  if (!bucket.length) return ''
  const genreIds = new Set<number>(
    (Array.isArray(detail?.genres) ? detail.genres : [])
      .map((g: any) => Number(g?.id))
      .filter((id: number) => Number.isFinite(id) && id > 0),
  )
  const origLang = String(detail?.original_language || '').trim().toLowerCase()
  const countries = new Set<string>(
    (Array.isArray(detail?.origin_country) ? detail.origin_country : [])
      .map((c: any) => String(c || '').trim().toUpperCase())
      .filter(Boolean),
  )
  for (const rule of bucket) {
    const m = rule.match
    if (!m || Object.keys(m).length === 0) {
      return normalizeSavepath(rule.target)
    }
    let matched = true
    if (Array.isArray(m.genre_ids) && m.genre_ids.length > 0) {
      const want = m.genre_ids.map((x) => Number(x))
      if (!want.some((id) => genreIds.has(id))) matched = false
    }
    if (matched && Array.isArray(m.original_language) && m.original_language.length > 0) {
      const langs = m.original_language.map((x) => String(x).trim().toLowerCase())
      if (!origLang || !langs.includes(origLang)) matched = false
    }
    if (matched && Array.isArray(m.origin_country) && m.origin_country.length > 0) {
      const cs = m.origin_country.map((x) => String(x).trim().toUpperCase())
      if (!cs.some((c) => countries.has(c))) matched = false
    }
    if (matched && rule.target) {
      return normalizeSavepath(rule.target)
    }
  }
  return ''
}

export function findDriveTransferRoot(params: {
  accounts: RecommendAccountLike[]
  targetAcc: RecommendAccountLike | null
  driveType: string | null
  sources: RecommendMonitorSourceLike[]
}): { root: string; source: string } {
  const { accounts, targetAcc, sources } = params
  const effectiveDt = String(params.driveType || targetAcc?.drive_type || '').trim().toLowerCase()
  const chosenName = targetAcc ? String(targetAcc.name) : ''

  if (targetAcc) {
    const accTransfer = normalizeSavepath(String((targetAcc.config as any)?.default_transfer_dir || ''))
    if (accTransfer && accTransfer !== '/') {
      return { root: accTransfer, source: `${targetAcc.name} 默认转存目录` }
    }
  }
  if (chosenName) {
    const src = sources.find(
      (s) =>
        s.enabled !== false
        && s.source_type === 'account'
        && s.account_name === chosenName
        && normalizeSavepath(s.dir_path)
        && normalizeSavepath(s.dir_path) !== '/',
    )
    if (src) {
      return { root: normalizeSavepath(src.dir_path), source: `${chosenName} 监控源目录` }
    }
  }
  if (effectiveDt) {
    const dtAccounts = sortEnabledAccounts(accounts).filter(
      (a) => String(a.drive_type || '').trim().toLowerCase() === effectiveDt,
    )
    for (const a of dtAccounts) {
      const p = normalizeSavepath(String((a.config as any)?.default_transfer_dir || ''))
      if (p && p !== '/') return { root: p, source: `${a.name} 默认转存目录` }
    }
    const dtNames = new Set(dtAccounts.map((a) => String(a.name)))
    const src = sources.find(
      (s) =>
        s.enabled !== false
        && s.source_type === 'account'
        && s.account_name
        && dtNames.has(s.account_name)
        && normalizeSavepath(s.dir_path)
        && normalizeSavepath(s.dir_path) !== '/',
    )
    if (src) {
      return { root: normalizeSavepath(src.dir_path), source: `${src.account_name} 监控源目录` }
    }
  }
  return { root: '', source: '' }
}

export function findDriveLibraryRoot(params: {
  accounts: RecommendAccountLike[]
  targetAcc: RecommendAccountLike | null
  driveType: string | null
  sources: RecommendMonitorSourceLike[]
  jobs: RecommendOrganizeTaskLike[]
}): { root: string; source: string } {
  const { accounts, targetAcc, sources, jobs } = params
  const effectiveDt = String(params.driveType || targetAcc?.drive_type || '').trim().toLowerCase()
  const chosenName = targetAcc ? String(targetAcc.name) : ''

  if (targetAcc) {
    const accLib = normalizeSavepath(String((targetAcc.config as any)?.default_library_root || ''))
    if (accLib && accLib !== '/') {
      return { root: accLib, source: `${targetAcc.name} 默认媒体库` }
    }
  }
  const sourceById = new Map<number, RecommendMonitorSourceLike>()
  for (const s of sources) sourceById.set(s.id, s)
  if (chosenName) {
    for (const j of jobs) {
      if (j.enabled === false) continue
      const s = sourceById.get(j.source_id)
      const tr = normalizeSavepath(j.target_root)
      if (s && s.account_name === chosenName && tr && tr !== '/') {
        return { root: tr, source: `${chosenName} 监控目标库` }
      }
    }
  }
  if (effectiveDt) {
    const dtAccounts = sortEnabledAccounts(accounts).filter(
      (a) => String(a.drive_type || '').trim().toLowerCase() === effectiveDt,
    )
    for (const a of dtAccounts) {
      const p = normalizeSavepath(String((a.config as any)?.default_library_root || ''))
      if (p && p !== '/') return { root: p, source: `${a.name} 默认媒体库` }
    }
    const dtNames = new Set(dtAccounts.map((a) => String(a.name)))
    for (const j of jobs) {
      if (j.enabled === false) continue
      const s = sourceById.get(j.source_id)
      const tr = normalizeSavepath(j.target_root)
      if (s && s.account_name && dtNames.has(s.account_name) && tr && tr !== '/') {
        return { root: tr, source: `${s.account_name} 监控目标库` }
      }
    }
  }
  return { root: '', source: '' }
}

/**
 * INV-08 核心纯函数：将相对分类规则 target（如 `电视剧/国产剧`）严格锚定在受管媒体库根（如 `/媒体库`、`/Emby`）下，
 * 绝不因规则路径不带 `/媒体库/` 前缀而丢弃账号根逃逸到云盘根目录 `/`！
 */
export function joinLibraryRootWithRuleTarget(
  libRootRaw: string,
  ruleTargetRaw: string,
  fallbackCategory: string,
): { libDir: string; managedRoot: string; categorySubpath: string } {
  const normLibRoot = normalizeSavepath(libRootRaw)
  const hasLibRoot = Boolean(normLibRoot && normLibRoot !== '/')
  const normRule = normalizeSavepath(ruleTargetRaw)
  const hasRule = Boolean(normRule && normRule !== '/')
  const fallbackCat = String(fallbackCategory || '电视剧').trim() || '电视剧'

  if (hasLibRoot) {
    if (!hasRule) {
      const libDir = ensureCategorySegment(normLibRoot, fallbackCat)
      const rel = libDir === normLibRoot ? '' : libDir.slice(normLibRoot.length + 1)
      return { libDir, managedRoot: normLibRoot, categorySubpath: rel }
    }
    // 已显式落在 normLibRoot 内：保持不重复拼接
    if (normRule === normLibRoot || normRule.startsWith(`${normLibRoot}/`)) {
      const rel = normRule === normLibRoot ? '' : normRule.slice(normLibRoot.length + 1)
      return { libDir: normRule, managedRoot: normLibRoot, categorySubpath: rel }
    }
    // 规则带旧默认 `/媒体库` 前缀但账号根不是 `/媒体库`（例如 `/Emby`）：替换为账号根
    let ruleRel = normRule.replace(/^\/+/, '')
    if (normRule === '/媒体库') {
      ruleRel = ''
    } else if (normRule.startsWith('/媒体库/') && normLibRoot !== '/媒体库') {
      ruleRel = normRule.slice('/媒体库/'.length)
    }
    if (!ruleRel) {
      return { libDir: normLibRoot, managedRoot: normLibRoot, categorySubpath: '' }
    }
    // 防止尾段重名套娃（例如 normLibRoot='/媒体库/电视剧' + ruleRel='电视剧/国产剧' -> '/媒体库/电视剧/国产剧'）
    const rootSegs = normLibRoot.split('/').filter(Boolean)
    const ruleSegs = ruleRel.split('/').filter(Boolean)
    if (rootSegs.length > 0 && ruleSegs.length > 0 && rootSegs[rootSegs.length - 1] === ruleSegs[0]) {
      ruleSegs.shift()
    }
    const cleanRel = ruleSegs.join('/')
    const libDir = cleanRel ? normalizeSavepath(`${normLibRoot}/${cleanRel}`) : normLibRoot
    return { libDir, managedRoot: normLibRoot, categorySubpath: cleanRel }
  }

  // 未配置任何账号/监控媒体库根时，保底锚定到 `/媒体库`，禁止直接裸落云盘根目录 `/电视剧/...`
  const defaultRoot = '/媒体库'
  if (hasRule) {
    if (normRule === defaultRoot || normRule.startsWith(`${defaultRoot}/`)) {
      const rel = normRule === defaultRoot ? '' : normRule.slice(defaultRoot.length + 1)
      return { libDir: normRule, managedRoot: defaultRoot, categorySubpath: rel }
    }
    const cleanRel = normRule.replace(/^\/+/, '')
    return {
      libDir: normalizeSavepath(`${defaultRoot}/${cleanRel}`),
      managedRoot: defaultRoot,
      categorySubpath: cleanRel,
    }
  }
  return {
    libDir: normalizeSavepath(`${defaultRoot}/${fallbackCat}`),
    managedRoot: defaultRoot,
    categorySubpath: fallbackCat,
  }
}

export function recommendDramaSavepaths(input: RecommendSavepathsInput): RecommendSavepathsResult {
  const mt = String(input.mediaType || '').toLowerCase()
  const category = categoryFromTmdb(mt, input.tmdbDetail)
  const titleFromTmdb = String(input.tmdbDetail?.name || input.tmdbDetail?.title || '').trim()
  const baseNameSeg = String(input.taskname || '').trim() || titleFromTmdb
  const year = yearFromTmdbDetail(mt, input.tmdbDetail)
  const baseWithYear = appendYearSuffix(baseNameSeg, year)
  const effectiveTmdbId = input.tmdbId ?? input.tmdbDetail?.id
  const nameSeg = input.appendFolderTmdbId ? appendTmdbIdSuffix(baseWithYear, effectiveTmdbId) : baseWithYear

  const targetAcc = resolveTargetAccountForRecommend({
    accounts: input.accounts,
    accountChoice: input.accountChoice,
    preferredAccounts: input.preferredAccounts,
    driveType: input.driveType,
  })
  const effectiveDt = String(input.driveType || targetAcc?.drive_type || '').trim().toLowerCase() || null

  if (!nameSeg) {
    return {
      transfer: null,
      library: null,
      chosen: null,
      targetAccount: targetAcc,
      nameSeg: '',
      directEligible: false,
      directFallbackReason: '',
    }
  }

  const transferInfo = findDriveTransferRoot({
    accounts: input.accounts,
    targetAcc,
    driveType: effectiveDt,
    sources: input.monitorSources,
  })
  const transferCandidate: SavepathCandidate | null = transferInfo.root
    ? {
        path: normalizeSavepath(`${transferInfo.root}/${nameSeg}`),
        source: transferInfo.source,
        mode: 'transfer',
        managedRoot: transferInfo.root,
        relativeSubpath: nameSeg,
        driveType: effectiveDt,
      }
    : null

  const libInfo = findDriveLibraryRoot({
    accounts: input.accounts,
    targetAcc,
    driveType: effectiveDt,
    sources: input.monitorSources,
    jobs: input.organizeTasks,
  })
  const ruleTarget = matchCategoryRuleTarget(mt, input.tmdbDetail, input.categoryRules)
  const joined = joinLibraryRootWithRuleTarget(libInfo.root, ruleTarget, category)
  const libRelSubpath = joined.categorySubpath ? `${joined.categorySubpath}/${nameSeg}` : nameSeg
  const libraryCandidate: SavepathCandidate | null = joined.libDir
    ? {
        path: normalizeSavepath(`${joined.libDir}/${nameSeg}`),
        source: libInfo.source ? `${libInfo.source} + 分类规则` : '默认分类规则',
        mode: 'library',
        managedRoot: joined.managedRoot,
        relativeSubpath: libRelSubpath,
        driveType: effectiveDt,
      }
    : null

  const directGate = validateDirectLibraryCandidate({
    tmdbId: input.tmdbId,
    tmdbDetail: input.tmdbDetail,
    categoryRuleTarget: ruleTarget,
    libraryCandidate,
  })

  let chosen: SavepathCandidate | null
  let directFallbackReason = ''
  if (input.modePref === 'library') {
    if (input.enforceDirectGate && !directGate.allowed) {
      chosen = transferCandidate || libraryCandidate
      directFallbackReason = transferCandidate ? directGate.fallbackReason : ''
    } else {
      chosen = libraryCandidate || transferCandidate
    }
  } else {
    chosen = transferCandidate || libraryCandidate
  }

  return {
    transfer: transferCandidate,
    library: libraryCandidate,
    chosen,
    targetAccount: targetAcc,
    nameSeg,
    directEligible: directGate.allowed,
    directFallbackReason,
  }
}

export function buildSavepathAutoMeta(
  candidate: SavepathCandidate | null,
  userCustomized = false,
  preferredMode?: SavepathRecommendMode,
): (SavepathAutoMeta & { preferred_mode?: SavepathRecommendMode }) | null {
  if (!candidate) return null
  return {
    mode: candidate.mode,
    preferred_mode: preferredMode || candidate.mode,
    drive_type: candidate.driveType,
    managed_root: candidate.managedRoot,
    relative_subpath: candidate.relativeSubpath,
    applied_path: candidate.path,
    user_customized: userCustomized,
  }
}
