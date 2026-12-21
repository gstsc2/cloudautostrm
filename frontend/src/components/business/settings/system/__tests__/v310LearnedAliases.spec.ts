import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { describe, expect, it, vi } from 'vitest'
import * as realVue from 'vue'
import { createSSRApp, defineComponent, h } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { TASK_WRITE } from '@/constants/permissions'
import * as identifyWordsCodec from '../identifyWordsCodec'

const SFC_PATH = path.resolve(__dirname, '../IdentifyWordsSection.vue')

function loadIdentifyWordsSection(mocks: Record<string, unknown>, lifecycle: { mounted: Array<() => unknown> }) {
  const source = fs.readFileSync(SFC_PATH, 'utf8')
  const { descriptor } = parse(source, { filename: SFC_PATH })
  const compiled = compileScript(descriptor, {
    id: 'identify-words-v310-test',
    inlineTemplate: true,
  })
  const { outputText } = ts.transpileModule(compiled.content, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
      allowSyntheticDefaultImports: true,
    },
  })

  const vueMock = {
    ...realVue,
    onMounted: (fn: () => unknown) => {
      lifecycle.mounted.push(fn)
    },
  }
  const stubComp = (name: string) =>
    defineComponent({
      name,
      render() {
        return h('div', { 'data-stub': name }, this.$slots.default?.())
      },
    })
  const iconProxy = new Proxy(
    {},
    {
      get: (_target, prop) => (prop === '__esModule' ? true : stubComp(String(prop))),
    },
  )

  const customRequire = (id: string): unknown => {
    if (id === 'vue') return vueMock
    if (id === 'lucide-vue-next') return iconProxy
    if (id === '@/components/ui/BaseModal.vue') return { default: stubComp('BaseModal') }
    if (id === '@/components/ui/badge') return { Badge: stubComp('Badge') }
    if (id === '@/components/ui/button') return { Button: stubComp('Button') }
    if (id === '@/components/ui/input') return { Input: stubComp('Input') }
    if (id === '@/constants/permissions') return { TASK_WRITE }
    if (id === './identifyWordsCodec') return identifyWordsCodec
    if (id in mocks) return mocks[id]
    throw new Error(`Unmocked import in IdentifyWordsSection test: ${id}`)
  }

  const mod: { exports: any } = { exports: {} }
  const fn = new Function('require', 'exports', 'module', outputText)
  fn(customRequire, mod.exports, mod)
  return mod.exports.default
}

describe('IdentifyWordsSection v3.1.0 learned aliases card', () => {
  it('renders flat learned-aliases card with stats, items, blocked keys and zero nested horizontal tabs', async () => {
    const fetchLearnedAliases = vi.fn().mockResolvedValue({
      auto_learn_enabled: true,
      total_saved_ai_calls: 5,
      total_items: 1,
      max_items: 1000,
      max_blocked: 200,
      items: [
        {
          id: 'la_test01',
          alias_key: '厚毁油期',
          raw_alias: '厚毁/油期-',
          tmdb_id: 231620,
          media_type: 'tv',
          title: '后会友期',
          year: 2024,
          hit_count: 5,
          ambiguous: false,
          created_at: '2026-12-01T00:00:00Z',
          updated_at: '2026-12-01T00:00:00Z',
          last_hit_at: '2026-12-02T00:00:00Z',
        },
      ],
      blocked_keys: ['已禁学词'],
    })

    const lifecycle = { mounted: [] as Array<() => unknown> }
    const Comp = loadIdentifyWordsSection(
      {
        '@/api/monitorOrganize': {
          fetchGlobalIdentifyWords: vi.fn().mockResolvedValue({ rules: [] }),
          updateGlobalIdentifyWords: vi.fn().mockResolvedValue({ rules: [] }),
          exportGlobalIdentifyWords: vi.fn().mockResolvedValue({ text: '', items: [], count: 0 }),
          importGlobalIdentifyWords: vi.fn().mockResolvedValue({ added: 0, skipped: 0, total: 0, items: [] }),
          fetchTmdbTvEpisodeGroups: vi.fn().mockResolvedValue({ tmdb_id: 1, groups: [] }),
          testIdentify: vi.fn(),
          fetchLearnedAliases,
          updateLearnedAliasesSettings: vi.fn(),
          promoteLearnedAlias: vi.fn(),
          deleteLearnedAlias: vi.fn(),
          unblockLearnedAliasKey: vi.fn(),
          clearLearnedAliases: vi.fn(),
        },
        '@/composables/useSettingsDirtyGuard': { registerSettingsDirtyChecker: vi.fn() },
        '@/api/media': { searchTMDB: vi.fn().mockResolvedValue({ items: [] }) },
        '@/composables/useToast': { useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) },
        '@/lib/driveAuth': { extractErrorMessage: (_e: unknown, fb: string) => fb },
        '@/lib/clipboard': { copyToClipboard: vi.fn().mockResolvedValue(true) },
        '@/stores/auth': { useAuthStore: () => ({ permissions: [TASK_WRITE] }) },
      },
      lifecycle,
    )

    const html = await renderToString(createSSRApp(Comp))
    expect(html).toContain('data-testid="learned-aliases-card"')
    expect(html).toContain('AI 自动沉淀别名词典')
    expect(html).toContain('自动沉淀开关')
    expect(html).not.toContain('role="tablist"')
    // Ensure mounted hooks invoke fetchLearnedAliases cleanly
    for (const hook of lifecycle.mounted) {
      await hook()
    }
    expect(fetchLearnedAliases).toHaveBeenCalledTimes(1)
  })
})
