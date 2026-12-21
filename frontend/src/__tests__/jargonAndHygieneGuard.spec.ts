import fs from 'node:fs'
import path from 'node:path'
import { describe, expect, it } from 'vitest'

const SRC_ROOT = path.resolve(__dirname, '..')

function walkSourceFiles(dir: string, out: string[] = []): string[] {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name)
    if (entry.isDirectory()) {
      if (entry.name === '__tests__' || entry.name === 'node_modules') continue
      walkSourceFiles(full, out)
    } else if (
      entry.isFile() &&
      /\.(vue|ts)$/.test(entry.name) &&
      !/\.(spec|test)\.ts$/.test(entry.name) &&
      entry.name !== 'openapi.gen.ts'
    ) {
      out.push(full)
    }
  }
  return out
}

function stripPreservingNewlines(input: string, re: RegExp): string {
  return input.replace(re, (match) => match.replace(/[^\n]/g, ' '))
}

function extractVisibleTemplateLines(vueSource: string): Array<{ line: number; text: string }> {
  const m = vueSource.match(/<template[^>]*>([\s\S]*)<\/template>/)
  if (!m || m.index == null) return []
  const startLine = vueSource.slice(0, m.index).split('\n').length
  const body = m[1]
  // Collect visible attribute values (placeholder, title, label, description, aria-label) per line
  const attrTextRe = /(?:placeholder|title|label|description|aria-label)="([^"]*)"/g
  const rawLines = body.split('\n')
  const attrPerLine = rawLines.map((line) => {
    const found: string[] = []
    for (const am of line.matchAll(attrTextRe)) found.push(am[1])
    return found.join(' ')
  })
  // Strip HTML comments, multi-line tags, and multi-line {{ ... }} expressions while preserving line numbers
  let stripped = stripPreservingNewlines(body, /<!--[\s\S]*?-->/g)
  stripped = stripPreservingNewlines(stripped, /<[^>]+>/g)
  stripped = stripPreservingNewlines(stripped, /\{\{[\s\S]*?\}\}/g)
  const textLines = stripped.split('\n')
  const rows: Array<{ line: number; text: string }> = []
  for (let i = 0; i < textLines.length; i++) {
    const visible = `${textLines[i]} ${attrPerLine[i] || ''}`.trim()
    if (visible) rows.push({ line: startLine + i, text: visible })
  }
  return rows
}

describe('v3.2.1 UI Jargon, Links, Clipboard & Copy Hygiene Guard', () => {
  const sourceEntries = walkSourceFiles(SRC_ROOT).map((file) => ({
    file,
    rel: path.relative(SRC_ROOT, file).replace(/\\/g, '/'),
    content: fs.readFileSync(file, 'utf8'),
  }))

  it('blocks http(s)://tool.lu external crontab links across frontend/src', { timeout: 15000 }, () => {
    const hits: string[] = []
    for (const { rel, content } of sourceEntries) {
      if (/tool\.lu/i.test(content)) {
        hits.push(rel)
      }
    }
    expect(hits).toEqual([])
  })

  it('blocks raw navigator.clipboard.writeText outside lib/clipboard.ts', { timeout: 15000 }, () => {
    const hits: string[] = []
    for (const { rel, content } of sourceEntries) {
      if (rel === 'lib/clipboard.ts') continue
      if (/navigator\.clipboard\.writeText/.test(content)) {
        hits.push(rel)
      }
    }
    expect(hits).toEqual([])
  })

  it('blocks forbidden commercial copy words and colloquial fallback term across all .vue and .ts sources', { timeout: 15000 }, () => {
    const bannedRe = new RegExp('(\\u6c38\\u4e45|\\u514d\\u8d39|\\u5907\\u80ce)')
    const hits: string[] = []
    for (const { rel, content } of sourceEntries) {
      const lines = content.split('\n')
      lines.forEach((line, idx) => {
        if (bannedRe.test(line)) {
          hits.push(`${rel}:${idx + 1}`)
        }
      })
    }
    expect(hits).toEqual([])
  })

  it('blocks raw drive_key / drive_type template interpolation in Dl302RoutingPanel.vue (UX-INV-5)', () => {
    const routingPath = path.resolve(SRC_ROOT, 'components/business/settings/dl302/Dl302RoutingPanel.vue')
    const content = fs.readFileSync(routingPath, 'utf8')
    expect(content).not.toMatch(/\{\{\s*(?:acc\.drive_key|m\.drive_type)\s*\}\}/)
  })

  it('blocks raw code variable names & legacy dataplane jargon in visible Vue template text', { timeout: 15000 }, () => {
    const jargonPatterns: Array<[string, RegExp]> = [
      ['fast_compute_only', /\bfast_compute_only\b/],
      ['supported_rapid_drives', /\bsupported_rapid_drives\b/],
      ['startfid', /\bstartfid\b/i],
      ['offload_mode', /\boffload_mode\b/],
      ['sort_index', /\bsort_index\b/],
      ['update_subdir', /\bupdate_subdir\b/],
      ['cas_root_dir', /\bcas_root_dir\b/],
      ['rematerialize', /\brematerialize\b/],
      ['dry_run', /\bdry_run\b/],
      ['include_remote_replicas', /\binclude_remote_replicas\b/],
      ['delete_remote_replicas', /\bdelete_remote_replicas\b/],
      ['防抖聚合', /防抖聚合/],
      ['Go数据面', /Go\s*(?:原生|播放)?数据面/],
      ['garbled_placeholder', /厚毁\/油期-/],
      ['frontend_extract_typo', /自动从前端提取/],
    ]
    const hits: string[] = []
    for (const { file, rel, content } of sourceEntries) {
      if (!file.endsWith('.vue')) continue
      for (const row of extractVisibleTemplateLines(content)) {
        for (const [name, rx] of jargonPatterns) {
          if (rx.test(row.text)) {
            hits.push(`${rel}:${row.line} [${name}] -> ${row.text.slice(0, 80)}`)
          }
        }
      }
    }
    expect(hits).toEqual([])
  })

  it('enforces 100% pure-Chinese copy with zero internal keys or jargon across Workflow V2 UI and catalog', async () => {
    const workflowJargonPatterns: Array<[string, RegExp]> = [
      ['internal_field', /\b(?:new_files|issues_count|missing_mediainfo|strm_written|mediainfo_written|seeded_replicas|freed_space_mb|deadlinks_found|pt_pushed_count|pt_retired_count|workflow_name|trigger_source|playback_error_spike|pt_download_done|replica_space_high|deadlink_confirmed|offline_done|pt_qb|dry_run|st_nlink)\b/],
      ['CAS', /\bCAS\b/],
      ['LRU', /\bLRU\b/],
      ['STRM', /\bSTRM\b/i],
      ['MediaInfo', /\bMediaInfo\b/i],
      ['Cron', /\bCron\b/i],
      ['qB', /\bqB\b/],
      ['HR', /H&R|\bHR\b/],
      ['TG', /\bTG\b/],
      ['ID_label', /\bID\b/],
    ]
    const workflowVueFiles = sourceEntries.filter(
      ({ rel }) =>
        rel === 'pages/WorkflowsPage.vue' ||
        (rel.startsWith('components/business/workflows/') && rel.endsWith('.vue')),
    )
    const hits: string[] = []
    for (const { rel, content } of workflowVueFiles) {
      for (const row of extractVisibleTemplateLines(content)) {
        for (const [name, rx] of workflowJargonPatterns) {
          if (rx.test(row.text)) {
            hits.push(`${rel}:${row.line} [${name}] -> ${row.text.slice(0, 80)}`)
          }
        }
      }
    }

    const catalog = await import('@/components/business/workflows/workflowCatalogZh')
    const catalogTexts: Array<[string, string]> = [
      ...Object.entries(catalog.WORKFLOW_TRIGGER_NAMES).map(([k, v]) => [`trigger:${k}`, v] as [string, string]),
      ...Object.entries(catalog.WORKFLOW_STATUS_LABELS).map(([k, v]) => [`status:${k}`, v] as [string, string]),
      ...catalog.WORKFLOW_CATEGORIES.flatMap((c) => [
        [`category:${c.id}:label`, c.label] as [string, string],
        [`category:${c.id}:desc`, c.shortDesc] as [string, string],
      ]),
      ...catalog.WORKFLOW_ACTIONS.flatMap((a) => [
        [`action:${a.type}:name`, a.name] as [string, string],
        [`action:${a.type}:desc`, a.description] as [string, string],
        ...a.keywords.map((kw, i) => [`action:${a.type}:kw:${i}`, kw] as [string, string]),
      ]),
      ...catalog.WORKFLOW_EVENTS.flatMap((e) => [
        [`event:${e.type}:label`, e.label] as [string, string],
        [`event:${e.type}:desc`, e.description] as [string, string],
      ]),
      ...Object.entries(catalog.WORKFLOW_METRICS).map(([k, v]) => [`metric:${k}`, v] as [string, string]),
      ...Object.entries(catalog.WORKFLOW_NOTIFY_CATEGORIES).map(([k, v]) => [`notifyCat:${k}`, v] as [string, string]),
      ...catalog.WORKFLOW_NOTIFY_TOKENS.flatMap((t) => [
        [`token:${t.label}`, t.label] as [string, string],
        [`token:${t.token}`, t.token] as [string, string],
      ]),
      ...Object.entries(catalog.WORKFLOW_SOURCE_FILTER_LABELS).map(([k, v]) => [`sourceFilter:${k}`, v] as [string, string]),
      ...catalog.WORKFLOW_ACTIONS.flatMap((a) =>
        catalog
          .summarizeStepConfigZh({
            id: 's1',
            type: a.type,
            name: a.name,
            enabled: true,
            on_error: 'abort',
            config: catalog.createDefaultStepConfig(a.type),
          })
          .map((pill, i) => [`summary:${a.type}:${i}`, pill] as [string, string]),
      ),
    ]
    for (const [key, text] of catalogTexts) {
      for (const [name, rx] of workflowJargonPatterns) {
        if (rx.test(text)) {
          hits.push(`workflowCatalogZh:${key} [${name}] -> ${text}`)
        }
      }
    }
    expect(hits).toEqual([])
  })
})
