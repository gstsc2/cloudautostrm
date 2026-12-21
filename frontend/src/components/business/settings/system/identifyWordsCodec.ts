import type { GlobalIdentifyWordRule, GlobalIdentifyWordRuleType } from '@/types/monitorOrganize'

export const IDENTIFY_WORDS_SHARE_HEADER = '# cloudautostrm 识别词分享词表（兼容常见规则语法）'

const VALID_RULE_TYPES = new Set<GlobalIdentifyWordRuleType>([
  'ignore',
  'replace',
  'regex_replace',
  'tmdb_bind',
  'ep_offset',
])

export type IdentifyWordsImportFormat = 'empty' | 'text' | 'structured'

export interface IdentifyWordsImportResult {
  rules: GlobalIdentifyWordRule[]
  skippedLines: string[]
  format: IdentifyWordsImportFormat
  error?: string
}

export interface IdentifyWordsMergeResult {
  merged: GlobalIdentifyWordRule[]
  addedCount: number
  duplicateCount: number
}

function makeImportedRuleId(index: number): string {
  return `iw_imp_${Date.now().toString(36)}_${index}_${Math.random().toString(36).slice(2, 6)}`
}

function normalizePositiveInt(value: unknown): number | null {
  const raw = String(value ?? '').trim()
  if (!raw || !/^\d+$/.test(raw)) return null
  const num = Number(raw)
  return Number.isSafeInteger(num) && num > 0 ? num : null
}

function normalizeNonNegativeInt(value: unknown): number | null {
  const raw = String(value ?? '').trim()
  if (!raw || !/^\d+$/.test(raw)) return null
  const num = Number(raw)
  return Number.isSafeInteger(num) && num >= 0 && num <= 99 ? num : null
}

function normalizeMediaType(value: unknown): 'auto' | 'tv' | 'movie' {
  const raw = String(value ?? '').trim().toLowerCase()
  if (raw === 'movie' || raw === 'tv') return raw
  return 'auto'
}

export function ruleDedupKey(rule: Pick<GlobalIdentifyWordRule, 'rule_type' | 'pattern' | 'replacement' | 'tmdb_id' | 'media_type' | 'season' | 'episode_group_id' | 'episode_offset'>): string {
  const pattern = String(rule.pattern || '').trim().toLowerCase()
  if (rule.rule_type === 'tmdb_bind') {
    return [
      'tmdb_bind',
      pattern,
      rule.tmdb_id ?? '',
      rule.media_type || 'auto',
      rule.season ?? '',
      String(rule.episode_group_id || '').trim(),
    ].join('|')
  }
  if (rule.rule_type === 'ep_offset') {
    return ['ep_offset', pattern, Number(rule.episode_offset || 0)].join('|')
  }
  if (rule.rule_type === 'ignore') {
    return ['ignore', pattern].join('|')
  }
  return [rule.rule_type, pattern, String(rule.replacement || '').trim()].join('|')
}

export function deduplicateIdentifyRules(rules: GlobalIdentifyWordRule[]): {
  rules: GlobalIdentifyWordRule[]
  duplicateCount: number
} {
  const seen = new Set<string>()
  const unique: GlobalIdentifyWordRule[] = []
  let duplicateCount = 0
  for (const rule of rules) {
    const key = ruleDedupKey(rule)
    if (seen.has(key)) {
      duplicateCount += 1
      continue
    }
    seen.add(key)
    unique.push(rule)
  }
  return { rules: unique, duplicateCount }
}

export function mergeIdentifyRules(
  existing: GlobalIdentifyWordRule[],
  incoming: GlobalIdentifyWordRule[],
  mode: 'merge' | 'replace',
): IdentifyWordsMergeResult {
  if (mode === 'replace') {
    const { rules, duplicateCount } = deduplicateIdentifyRules(incoming)
    return {
      merged: rules,
      addedCount: rules.length,
      duplicateCount,
    }
  }
  const seen = new Set(existing.map((r) => ruleDedupKey(r)))
  const merged = [...existing]
  let addedCount = 0
  let duplicateCount = 0
  for (const rule of incoming) {
    const key = ruleDedupKey(rule)
    if (seen.has(key)) {
      duplicateCount += 1
      continue
    }
    seen.add(key)
    merged.push(rule)
    addedCount += 1
  }
  return { merged, addedCount, duplicateCount }
}

/**
 * 将单条规则序列化为便携文本行（兼容常见识别词语法）。
 */
export function formatIdentifyWordRuleLine(rule: GlobalIdentifyWordRule): string | null {
  const pattern = String(rule.pattern || '').trim()
  if (!pattern) return null

  if (rule.rule_type === 'ignore') {
    return pattern.includes('=>') || pattern.includes('>>') ? `${pattern} => ` : pattern
  }
  if (rule.rule_type === 'replace') {
    const replacement = String(rule.replacement || '').trim()
    return replacement ? `${pattern} => ${replacement}` : `${pattern} => `
  }
  if (rule.rule_type === 'regex_replace') {
    return `regex: ${pattern} => ${String(rule.replacement || '')}`
  }
  if (rule.rule_type === 'tmdb_bind') {
    const tid = normalizePositiveInt(rule.tmdb_id)
    if (!tid) return null
    const parts = [`tmdbid=${tid}`]
    if (rule.media_type === 'tv' || rule.media_type === 'movie') {
      parts.push(`type=${rule.media_type}`)
    }
    if (rule.season !== null && rule.season !== undefined && Number(rule.season) >= 0) {
      parts.push(`s=${Number(rule.season)}`)
    }
    const gid = String(rule.episode_group_id || '').trim()
    if (gid && /^[A-Za-z0-9_-]{1,64}$/.test(gid)) {
      parts.push(`g=${gid}`)
    }
    return `${pattern} => {[${parts.join(';')}]}`
  }
  if (rule.rule_type === 'ep_offset') {
    if (pattern.includes('>>')) {
      return pattern
    }
    const offset = Number(rule.episode_offset || 0)
    if (!Number.isInteger(offset) || offset === 0) return null
    const expr = offset > 0 ? `EP+${offset}` : `EP${offset}`
    return `${pattern} >> ${expr}`
  }
  return null
}

/**
 * 导出当前已启用识别词为可复制分享的便携词表文本。
 */
export function exportIdentifyWordsPortable(rules: GlobalIdentifyWordRule[]): {
  text: string
  exportedCount: number
} {
  const enabledRules = rules.filter((r) => r.enabled !== false)
  const lines: string[] = []
  for (const rule of enabledRules) {
    const line = formatIdentifyWordRuleLine(rule)
    if (line) lines.push(line)
  }
  if (!lines.length) {
    return { text: '', exportedCount: 0 }
  }
  return {
    text: [IDENTIFY_WORDS_SHARE_HEADER, ...lines].join('\n'),
    exportedCount: lines.length,
  }
}

function parseEmbeddedMetaTag(raw: string): {
  tmdb_id: number | null
  media_type: 'auto' | 'tv' | 'movie'
  season: number | null
  episode_group_id: string | null
} | null {
  const mpMatch = raw.match(/\{\[\s*([^\]}]{1,200})\s*\]\}/)
  if (mpMatch) {
    const kv: Record<string, string> = {}
    for (const part of mpMatch[1].split(/[;；,，]+/)) {
      const seg = part.trim()
      if (!seg || !seg.includes('=')) continue
      const idx = seg.indexOf('=')
      kv[seg.slice(0, idx).trim().toLowerCase()] = seg.slice(idx + 1).trim()
    }
    const tid = normalizePositiveInt(kv.tmdbid || kv.tmdb)
    if (!tid) return null
    const gidRaw = String(kv.g || kv.group || kv.episode_group || '').trim()
    const gid = gidRaw && /^[A-Za-z0-9_-]{1,64}$/.test(gidRaw) ? gidRaw : null
    return {
      tmdb_id: tid,
      media_type: normalizeMediaType(kv.type || kv.mtype),
      season: normalizeNonNegativeInt(kv.s ?? kv.season),
      episode_group_id: gid,
    }
  }
  const legacyMatch = raw.match(/[{[(（]\s*tmdb(?:id)?[\s\-_:=]+(?:(tv|movie)[\s\-_:=]+)?(\d{1,10})\s*[}\])）]/i)
  if (legacyMatch) {
    const tid = normalizePositiveInt(legacyMatch[2])
    if (!tid) return null
    return {
      tmdb_id: tid,
      media_type: normalizeMediaType(legacyMatch[1]),
      season: null,
      episode_group_id: null,
    }
  }
  return null
}

function normalizeStructuredRule(item: unknown, index: number): GlobalIdentifyWordRule | null {
  if (!item || typeof item !== 'object') return null
  const obj = item as Record<string, unknown>
  const ruleType = String(obj.rule_type || 'replace').trim() as GlobalIdentifyWordRuleType
  if (!VALID_RULE_TYPES.has(ruleType)) return null
  const pattern = String(obj.pattern || '').trim()
  if (!pattern) return null

  const tmdbId = ruleType === 'tmdb_bind' ? normalizePositiveInt(obj.tmdb_id) : null
  if (ruleType === 'tmdb_bind' && !tmdbId) return null

  const isMpv2OffsetRule = ruleType === 'ep_offset' && pattern.includes('>>')
  const episodeOffset = ruleType === 'ep_offset' ? Number(obj.episode_offset || 0) : 0
  if (
    ruleType === 'ep_offset' &&
    !isMpv2OffsetRule &&
    (!Number.isInteger(episodeOffset) || episodeOffset === 0)
  ) {
    return null
  }

  return {
    id: String(obj.id || '').trim() || makeImportedRuleId(index),
    enabled: obj.enabled !== false,
    rule_type: ruleType,
    pattern,
    replacement:
      ruleType === 'replace' || ruleType === 'regex_replace'
        ? String(obj.replacement ?? '')
        : '',
    tmdb_id: tmdbId,
    media_type: ruleType === 'tmdb_bind' ? normalizeMediaType(obj.media_type) : 'auto',
    season:
      ruleType === 'tmdb_bind' && obj.season !== null && obj.season !== undefined && String(obj.season) !== ''
        ? normalizeNonNegativeInt(obj.season)
        : null,
    episode_group_id:
      ruleType === 'tmdb_bind' && obj.episode_group_id
        ? String(obj.episode_group_id).trim() || null
        : null,
    episode_offset: episodeOffset,
    note: String(obj.note || '').trim(),
  }
}

const UNAMBIGUOUS_REGEX_BACKREF_RE = /(?:\\[1-9]|\\g<\w+>)/
const UNAMBIGUOUS_REGEX_SYNTAX_RE =
  /(?:\\[dDsSwWbBAZz()[\]{}.*+?^$|\\]|\(\?(?:[:=!]|<[=!]|P<|[imsx-]+[:)])|\([^()\r\n]*\|[^()\r\n]*\)|\[(?:\^|[0-9a-zA-Z]+-[0-9a-zA-Z]+)[^\]]*\]|(?:\.\*|\.\+|\.\?|[\])][*+?]|\([^()\r\n]+\)[*+?])|\{\d{1,3}(?:,\d{0,3})?\}|^\^|\$$)/

export function looksLikeUnprefixedRegexPair(lhs: string, rhs: string): boolean {
  if (UNAMBIGUOUS_REGEX_BACKREF_RE.test(rhs)) return true
  const withoutPlainDots = lhs.replace(/(?<!\\)\.(?![*+?{])/g, '')
  return UNAMBIGUOUS_REGEX_SYNTAX_RE.test(withoutPlainDots)
}

function looksLikeMpv2OffsetLine(line: string): boolean {
  const sepIdx = line.indexOf('>>')
  if (sepIdx <= 0) return false
  const lhs = line.slice(0, sepIdx).trim()
  const rhs = line.slice(sepIdx + 2).trim()
  if (!lhs || !rhs) return false
  return /\b(?:EP|E)\s*[+\-*/]?\s*\d+|\bS\d{1,2}\s*:/i.test(rhs)
}

/**
 * 解析粘贴的共享识别词（同时兼容便携规则文本与结构化备份列表），并自动去重。
 */
export function parseIdentifyWordsImport(rawText: string): IdentifyWordsImportResult {
  const trimmed = String(rawText || '').trim()
  if (!trimmed) {
    return { rules: [], skippedLines: [], format: 'empty' }
  }

  // 结构化备份格式：[...] 或 { items / rules / words: [...] }
  // 注意：避免把 `[压制组]` 或 `片名 {[tmdbid=123]}` 这类单行规则误判为损坏的备份内容
  const looksLikeStructuredBackup =
    (trimmed.startsWith('{') && !/^\{(?:\[|\s*tmdb)/i.test(trimmed)) ||
    (trimmed.startsWith('[') && (trimmed.includes('":') || trimmed.startsWith('[{') || trimmed === '[]'))
  if (looksLikeStructuredBackup) {
    try {
      const parsed = JSON.parse(trimmed)
      let list: unknown[] | null = null
      if (Array.isArray(parsed)) {
        list = parsed
      } else if (parsed && typeof parsed === 'object') {
        const obj = parsed as Record<string, unknown>
        for (const listKey of ['items', 'rules', 'words'] as const) {
          if (Array.isArray(obj[listKey])) {
            list = obj[listKey] as unknown[]
            break
          }
        }
      }
      if (!list) {
        return {
          rules: [],
          skippedLines: [trimmed],
          format: 'structured',
          error: '未能识别粘贴的备份内容，请确认内容完整或改用逐行规则文本',
        }
      }
      const parsedRules: GlobalIdentifyWordRule[] = []
      const skippedLines: string[] = []
      list.forEach((entry, idx) => {
        const normalized = normalizeStructuredRule(entry, idx)
        if (normalized) parsedRules.push(normalized)
        else skippedLines.push(`第 ${idx + 1} 条规则字段不完整`)
      })
      const { rules } = deduplicateIdentifyRules(parsedRules)
      return { rules, skippedLines, format: 'structured' }
    } catch {
      return {
        rules: [],
        skippedLines: [trimmed],
        format: 'structured',
        error: '粘贴的备份格式不完整，无法解析，请检查是否漏复制了首尾括号',
      }
    }
  }

  const parsedRules: GlobalIdentifyWordRule[] = []
  const skippedLines: string[] = []
  const rawLines = trimmed.split(/\r?\n/)

  rawLines.forEach((rawLine, idx) => {
    const line = rawLine.trim()
    if (!line || line.startsWith('#') || line.startsWith('//')) return

    // 1. 格式替换：regex: 匹配表达式 => 替换内容（留空表示删除）
    const regexPrefixMatch = line.match(/^re(?:gex)?\s*:\s*(.+?)\s*(?:=>|＝＞)\s*(.*)$/i)
    if (regexPrefixMatch) {
      const pattern = regexPrefixMatch[1].trim()
      const replacement = regexPrefixMatch[2]
      if (pattern) {
        parsedRules.push({
          id: makeImportedRuleId(idx),
          enabled: true,
          rule_type: 'regex_replace',
          pattern,
          replacement,
          tmdb_id: null,
          media_type: 'auto',
          season: null,
          episode_group_id: null,
          episode_offset: 0,
          note: '',
        })
      } else {
        skippedLines.push(line)
      }
      return
    }
    if (/^re(?:gex)?\s*:/i.test(line)) {
      skippedLines.push(line)
      return
    }

    // 2. 集号偏移（含简单 `关键词 >> EP-12` 与定位型 `前定位 <> 后定位 >> EP+12` / `词 >> S02:EP-12`）
    if (line.includes('>>') && !line.includes('=>') && !line.includes('＝＞')) {
      const offsetMatch = line.match(/^(.+?)\s*>>\s*(?:EP|E)?\s*([+-]?\d+)\s*$/i)
      if (offsetMatch && !offsetMatch[1].includes('<>')) {
        const pattern = offsetMatch[1].trim()
        const offset = Number(offsetMatch[2])
        if (pattern && Number.isInteger(offset) && offset !== 0 && offset >= -5000 && offset <= 5000) {
          parsedRules.push({
            id: makeImportedRuleId(idx),
            enabled: true,
            rule_type: 'ep_offset',
            pattern,
            replacement: '',
            tmdb_id: null,
            media_type: 'auto',
            season: null,
            episode_group_id: null,
            episode_offset: offset,
            note: '',
          })
        } else {
          skippedLines.push(line)
        }
        return
      }
      if (looksLikeMpv2OffsetLine(line)) {
        parsedRules.push({
          id: makeImportedRuleId(idx),
          enabled: true,
          rule_type: 'ep_offset',
          pattern: line,
          replacement: '',
          tmdb_id: null,
          media_type: 'auto',
          season: null,
          episode_group_id: null,
          episode_offset: 0,
          note: '',
        })
        return
      }
      skippedLines.push(line)
      return
    }

    // 3. 含 => 分隔符：直绑作品 / 右栏留空按屏蔽词 / 无前缀格式替换 / 普通片名替换
    const arrowMatch = line.match(/^(.+?)\s*(?:=>|＝＞)\s*(.*)$/)
    if (arrowMatch) {
      const pattern = arrowMatch[1].trim()
      const rhs = arrowMatch[2].trim()
      if (!pattern) {
        skippedLines.push(line)
        return
      }
      const meta = parseEmbeddedMetaTag(rhs)
      if (meta && meta.tmdb_id) {
        parsedRules.push({
          id: makeImportedRuleId(idx),
          enabled: true,
          rule_type: 'tmdb_bind',
          pattern,
          replacement: '',
          tmdb_id: meta.tmdb_id,
          media_type: meta.media_type === 'auto' ? 'tv' : meta.media_type,
          season: meta.season,
          episode_group_id: meta.episode_group_id,
          episode_offset: 0,
          note: '',
        })
        return
      }
      if (!rhs) {
        parsedRules.push({
          id: makeImportedRuleId(idx),
          enabled: true,
          rule_type: 'ignore',
          pattern,
          replacement: '',
          tmdb_id: null,
          media_type: 'auto',
          season: null,
          episode_group_id: null,
          episode_offset: 0,
          note: '',
        })
        return
      }
      const ruleType: GlobalIdentifyWordRuleType = looksLikeUnprefixedRegexPair(pattern, rhs)
        ? 'regex_replace'
        : 'replace'
      parsedRules.push({
        id: makeImportedRuleId(idx),
        enabled: true,
        rule_type: ruleType,
        pattern,
        replacement: rhs,
        tmdb_id: null,
        media_type: 'auto',
        season: null,
        episode_group_id: null,
        episode_offset: 0,
        note: '',
      })
      return
    }

    // 4. 直接带 {[tmdbid=...]} / {tmdb-...} 的单行直绑规则
    const inlineMeta = parseEmbeddedMetaTag(line)
    if (inlineMeta && inlineMeta.tmdb_id) {
      const cleanedPattern = line
        .replace(/\{\[\s*[^\]}]{1,200}\s*\]\}/g, '')
        .replace(/[{[(（]\s*tmdb(?:id)?[\s\-_:=]+(?:(?:tv|movie)[\s\-_:=]+)?\d{1,10}\s*[}\])）]/gi, '')
        .trim()
      if (cleanedPattern) {
        parsedRules.push({
          id: makeImportedRuleId(idx),
          enabled: true,
          rule_type: 'tmdb_bind',
          pattern: cleanedPattern,
          replacement: '',
          tmdb_id: inlineMeta.tmdb_id,
          media_type: inlineMeta.media_type === 'auto' ? 'tv' : inlineMeta.media_type,
          season: inlineMeta.season,
          episode_group_id: inlineMeta.episode_group_id,
          episode_offset: 0,
          note: '',
        })
        return
      }
      skippedLines.push(line)
      return
    }

    if (line.includes('<>')) {
      skippedLines.push(line)
      return
    }

    // 5. 纯屏蔽词
    parsedRules.push({
      id: makeImportedRuleId(idx),
      enabled: true,
      rule_type: 'ignore',
      pattern: line,
      replacement: '',
      tmdb_id: null,
      media_type: 'auto',
      season: null,
      episode_group_id: null,
      episode_offset: 0,
      note: '',
    })
  })

  const { rules } = deduplicateIdentifyRules(parsedRules)
  return { rules, skippedLines, format: 'text' }
}
