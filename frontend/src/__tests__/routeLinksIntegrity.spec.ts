import fs from 'node:fs'
import path from 'node:path'
import { describe, expect, it } from 'vitest'

const SRC_ROOT = path.resolve(__dirname, '..')
const ROUTES_PATH = path.join(SRC_ROOT, 'router', 'routes.ts')

function walkFiles(dir: string, exts: string[]): string[] {
  const out: string[] = []
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    if (entry.name === '__tests__' || entry.name === 'node_modules') continue
    const full = path.join(dir, entry.name)
    if (entry.isDirectory()) {
      out.push(...walkFiles(full, exts))
    } else if (exts.some((ext) => entry.name.endsWith(ext))) {
      out.push(full)
    }
  }
  return out
}

const FORBIDDEN_DEAD_OR_WRONG_LINKS = [
  "'/drives/files'",
  '"/drives/files"',
  "'/monitor'",
  '"/monitor"',
  "'/drama'",
  '"/drama"',
  'section=engines&sub=media_servers',
  'section=system&sub=notifications',
  'section=dl302&sub=strm',
  '/tasks?action=create',
  '/drives/strm?section=reconcile',
]

describe('L1 full-repo internal route integrity & modal z-index ceiling guard', () => {
  it('ensures zero dead/wrong route literals across the entire frontend src tree', () => {
    const routesSrc = fs.readFileSync(ROUTES_PATH, 'utf8')
    expect(routesSrc).toContain("path: 'organize/files'")
    expect(routesSrc).toContain("path: 'organize/directories'")
    expect(routesSrc).toContain("path: 'tasks'")
    expect(routesSrc).toContain("path: 'drives/strm'")

    const allFiles = walkFiles(SRC_ROOT, ['.vue', '.ts'])
    const violations: string[] = []
    for (const full of allFiles) {
      const rel = path.relative(SRC_ROOT, full).replace(/\\/g, '/')
      const content = fs.readFileSync(full, 'utf8')
      for (const bad of FORBIDDEN_DEAD_OR_WRONG_LINKS) {
        if (content.includes(bad)) {
          violations.push(`${rel} contains forbidden link literal ${bad}`)
        }
      }
    }
    expect(violations).toEqual([])

    // Key deep-links land on exact target sub-tabs
    const shortcuts = fs.readFileSync(path.join(SRC_ROOT, 'components/layout/HeaderShortcutsPopover.vue'), 'utf8')
    expect(shortcuts).toContain('/organize/files?history=1')
    expect(shortcuts).toContain('/drives/strm?sub=reconcile')
    expect(shortcuts).toContain('/settings?section=media_library&sub=targets')

    const docs = fs.readFileSync(path.join(SRC_ROOT, 'pages/DocsPage.vue'), 'utf8')
    expect(docs).toContain('/organize/directories')
    expect(docs).toContain('/settings?section=media_library&sub=targets')
    expect(docs).toContain('/settings?section=notifications')
    expect(docs).toContain('/settings?section=dl302&sub=proxy')
    expect(docs).toContain('/settings?section=dl302&sub=quark')
    expect(docs).not.toContain('to="/dl302"')

    const diag = fs.readFileSync(path.join(SRC_ROOT, 'lib/playbackDiagnosis.ts'), 'utf8')
    expect(diag).toContain('/settings?section=dl302&sub=proxy')
  })

  it('enforces Toaster.vue exclusive ownership of z-[100] with zero z-[100+] overlays elsewhere', () => {
    const vueFiles = walkFiles(SRC_ROOT, ['.vue'])
    const violations: string[] = []
    const badZRe = /\bz-\[(1\d{2,}|[2-9]\d{2,})\]/g
    for (const full of vueFiles) {
      const rel = path.relative(SRC_ROOT, full).replace(/\\/g, '/')
      if (rel === 'components/ui/toast/Toaster.vue') continue
      const content = fs.readFileSync(full, 'utf8')
      const matches = content.match(badZRe)
      if (matches) {
        violations.push(`${rel}: ${matches.join(', ')}`)
      }
    }
    expect(violations).toEqual([])
  })
})
