import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { describe, expect, it, vi } from 'vitest'
import * as realVue from 'vue'
import { createSSRApp, defineComponent, h, reactive, ref } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { TASK_WRITE } from '@/constants/permissions'
import * as identifyWordsCodec from '@/components/business/settings/system/identifyWordsCodec'
import * as sharePackHint from '@/components/business/drama/createTask/sharePackHint'
import type { GlobalIdentifyWordRule } from '@/types/monitorOrganize'

const IDENTIFY_WORDS_SFC = path.resolve(
  __dirname,
  '../components/business/settings/system/IdentifyWordsSection.vue',
)
const SOURCE_MODE_SFC = path.resolve(
  __dirname,
  '../components/business/drama/createTask/SourceModeAndQualitySection.vue',
)
const USE_CREATE_TASK_FORM_FILE = path.resolve(
  __dirname,
  '../components/business/drama/createTask/useCreateTaskForm.ts',
)
const MONITOR_ORGANIZE_API_FILE = path.resolve(__dirname, '../api/monitorOrganize.ts')
const CODEC_FILE = path.resolve(
  __dirname,
  '../components/business/settings/system/identifyWordsCodec.ts',
)

function compileSfcWithMocks(
  sfcPath: string,
  id: string,
  mocks: Record<string, unknown>,
  lifecycle?: { mounted: Array<() => unknown> },
) {
  const source = fs.readFileSync(sfcPath, 'utf8')
  const { descriptor } = parse(source, { filename: sfcPath })
  const compiled = compileScript(descriptor, {
    id,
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

  const vueMock = lifecycle
    ? {
        ...realVue,
        onMounted: (fn: () => unknown) => {
          lifecycle.mounted.push(fn)
        },
      }
    : realVue

  const stubComp = (name: string) =>
    defineComponent({
      name,
      render() {
        return h('div', { 'data-stub': name }, [
          this.$slots.default?.(),
          this.$slots.footer?.(),
        ])
      },
    })
  const iconProxy = new Proxy(
    {},
    {
      get: (_target, prop) => (prop === '__esModule' ? true : stubComp(String(prop))),
    },
  )

  const customRequire = (reqId: string): unknown => {
    if (reqId === 'vue') return vueMock
    if (reqId === 'lucide-vue-next') return iconProxy
    if (reqId === '@/components/ui/BaseModal.vue') {
      return { __esModule: true, default: stubComp('BaseModal') }
    }
    if (reqId === '@/components/ui/badge') return { Badge: stubComp('Badge') }
    if (reqId === '@/components/ui/button') return { Button: stubComp('Button') }
    if (reqId === '@/components/ui/input') return { Input: stubComp('Input') }
    if (reqId === '@/constants/permissions') return { TASK_WRITE }
    if (reqId in mocks) return mocks[reqId]
    throw new Error(`Unmocked import in ${id}: ${reqId}`)
  }

  const mod: { exports: any } = { exports: {} }
  const fn = new Function('require', 'exports', 'module', outputText)
  fn(customRequire, mod.exports, mod)
  return mod.exports.default
}

describe('Wave 24E UX upgrades (post-audit fixes)', () => {
  describe('Top 3B: identify-words portable export, import parsing, MPv2 offset & regex parity', () => {
    const sampleRules: GlobalIdentifyWordRule[] = [
      {
        id: 'r1',
        enabled: true,
        rule_type: 'ignore',
        pattern: '抢鲜版',
        replacement: '',
        tmdb_id: null,
        media_type: 'auto',
        season: null,
        episode_group_id: null,
        episode_offset: 0,
        note: '',
      },
      {
        id: 'r2',
        enabled: true,
        rule_type: 'replace',
        pattern: '花少6',
        replacement: '花儿与少年 S06',
        tmdb_id: null,
        media_type: 'auto',
        season: null,
        episode_group_id: null,
        episode_offset: 0,
        note: '',
      },
      {
        id: 'r3',
        enabled: true,
        rule_type: 'regex_replace',
        pattern: '【[^】]{1,40}】',
        replacement: '',
        tmdb_id: null,
        media_type: 'auto',
        season: null,
        episode_group_id: null,
        episode_offset: 0,
        note: '',
      },
      {
        id: 'r4',
        enabled: true,
        rule_type: 'tmdb_bind',
        pattern: '某谐音剧名',
        replacement: '',
        tmdb_id: 231620,
        media_type: 'tv',
        season: 2,
        episode_group_id: 'grp_01',
        episode_offset: 0,
        note: '',
      },
      {
        id: 'r5',
        enabled: true,
        rule_type: 'ep_offset',
        pattern: '某长篇番剧',
        replacement: '',
        tmdb_id: null,
        media_type: 'auto',
        season: null,
        episode_group_id: null,
        episode_offset: -12,
        note: '',
      },
      {
        id: 'r6',
        enabled: true,
        rule_type: 'ep_offset',
        pattern: '前定位 <> 后定位 >> EP+12',
        replacement: '',
        tmdb_id: null,
        media_type: 'auto',
        season: null,
        episode_group_id: null,
        episode_offset: 0,
        note: '',
      },
      {
        id: 'r7',
        enabled: false,
        rule_type: 'ignore',
        pattern: '停用测试词',
        replacement: '',
        tmdb_id: null,
        media_type: 'auto',
        season: null,
        episode_group_id: null,
        episode_offset: 0,
        note: '',
      },
    ]

    it('exports enabled rules (including MPv2 >> offset rules verbatim) and round-trips losslessly', () => {
      const exported = identifyWordsCodec.exportIdentifyWordsPortable(sampleRules)
      expect(exported.exportedCount).toBe(6)
      expect(exported.text).toContain('抢鲜版')
      expect(exported.text).toContain('花少6 => 花儿与少年 S06')
      expect(exported.text).toContain('regex: 【[^】]{1,40}】 => ')
      expect(exported.text).toContain('某谐音剧名 => {[tmdbid=231620;type=tv;s=2;g=grp_01]}')
      expect(exported.text).toContain('某长篇番剧 >> EP-12')
      expect(exported.text).toContain('前定位 <> 后定位 >> EP+12')
      expect(exported.text).not.toContain('停用测试词')

      const imported = identifyWordsCodec.parseIdentifyWordsImport(exported.text)
      expect(imported.format).toBe('text')
      expect(imported.error).toBeUndefined()
      expect(imported.skippedLines).toEqual([])
      expect(imported.rules).toHaveLength(6)
      expect(imported.rules[5]).toMatchObject({
        rule_type: 'ep_offset',
        pattern: '前定位 <> 后定位 >> EP+12',
        episode_offset: 0,
      })

      // ignore rule containing arrow/offset delimiter exports with trailing =>
      const arrowIgnoreLine = identifyWordsCodec.formatIdentifyWordRuleLine({
        ...sampleRules[0],
        pattern: 'A>>B',
      })
      expect(arrowIgnoreLine).toBe('A>>B => ')
    })

    it('accepts {items}, {rules}, {words}, and array backups and preserves MPv2 offset rules', () => {
      const mpv2Rule = { rule_type: 'ep_offset', pattern: '词 >> S02:EP-12', episode_offset: 0 }
      for (const payload of [
        { items: [mpv2Rule] },
        { rules: [mpv2Rule] },
        { words: [mpv2Rule] },
        [mpv2Rule],
      ]) {
        const res = identifyWordsCodec.parseIdentifyWordsImport(JSON.stringify(payload))
        expect(res.format).toBe('structured')
        expect(res.error).toBeUndefined()
        expect(res.rules).toHaveLength(1)
        expect(res.rules[0]).toMatchObject({
          rule_type: 'ep_offset',
          pattern: '词 >> S02:EP-12',
          episode_offset: 0,
        })
      }

      const textMpv2 = identifyWordsCodec.parseIdentifyWordsImport(
        '前定位 <> 后定位 >> EP+12\n某剧 >> S02:EP-12\nShow <> End >> EP*2\n[压制组]',
      )
      expect(textMpv2.error).toBeUndefined()
      expect(textMpv2.rules).toHaveLength(4)
      expect(textMpv2.rules[0]).toMatchObject({ rule_type: 'ep_offset', episode_offset: 0 })
      expect(textMpv2.rules[1]).toMatchObject({ rule_type: 'ep_offset', episode_offset: 0 })
      expect(textMpv2.rules[2]).toMatchObject({ rule_type: 'ep_offset', pattern: 'Show <> End >> EP*2', episode_offset: 0 })
      expect(textMpv2.rules[3]).toMatchObject({ rule_type: 'ignore', pattern: '[压制组]' })

      const broken = identifyWordsCodec.parseIdentifyWordsImport('[{"rule_type": "ignore", "pattern": ')
      expect(broken.format).toBe('structured')
      expect(broken.rules).toEqual([])
      expect(broken.error).toBeTruthy()
      expect(broken.error).not.toMatch(/JSON|Regex|TUF/i)
    })

    it('matches backend unambiguous unprefixed regex detection without misclassifying normal titles', () => {
      // Plain titles with parentheses, plus sign, or dots MUST stay `replace`
      const plainParsed = identifyWordsCodec.parseIdentifyWordsImport(
        [
          '花儿与少年(2024) => 花儿与少年 S06',
          'Apple TV+ => AppleTV',
          'Y隐.瞒.之.事 => 隐瞒之事',
        ].join('\n'),
      )
      expect(plainParsed.rules.map((r) => r.rule_type)).toEqual(['replace', 'replace', 'replace'])

      // Unambiguous anchors / escapes / backrefs / alternation / quantifiers MUST be `regex_replace`
      const regexParsed = identifyWordsCodec.parseIdentifyWordsImport(
        [
          '^\\[广告\\] => 无',
          '结尾标记$ => 干净',
          '第\\d{2}集 => 剧集',
          '(.+)_raw => \\1',
          '(A|B)版 => 标准版',
          '(?i)dune => Dune',
          '(foo)+ => bar',
        ].join('\n'),
      )
      expect(regexParsed.rules.map((r) => r.rule_type)).toEqual([
        'regex_replace',
        'regex_replace',
        'regex_replace',
        'regex_replace',
        'regex_replace',
        'regex_replace',
        'regex_replace',
      ])
    })

    it('deduplicates correctly in both merge and replace modes', () => {
      const existing = sampleRules.slice(0, 2)
      const incoming: GlobalIdentifyWordRule[] = [
        { ...sampleRules[1], id: 'dup_1' },
        { ...sampleRules[4], id: 'new_1' },
        { ...sampleRules[4], id: 'dup_in_incoming' },
      ]

      const merged = identifyWordsCodec.mergeIdentifyRules(existing, incoming, 'merge')
      expect(merged.addedCount).toBe(1)
      expect(merged.duplicateCount).toBe(2)
      expect(merged.merged).toHaveLength(3)

      const replaced = identifyWordsCodec.mergeIdentifyRules(existing, incoming, 'replace')
      expect(replaced.addedCount).toBe(2)
      expect(replaced.duplicateCount).toBe(1)
      expect(replaced.merged).toHaveLength(2)
    })
  })

  describe('Top 3B UI: backend API wiring, MPv2 save allowance, clipboard & hygiene', () => {
    it('wires exportGlobalIdentifyWords & importGlobalIdentifyWords, allows MPv2 >> ep_offset saves, and blocks forbidden words/jargon', async () => {
      const lifecycle = { mounted: [] as Array<() => unknown> }
      const Comp = compileSfcWithMocks(
        IDENTIFY_WORDS_SFC,
        'identify-words-wave24e-test',
        {
          '@/api/monitorOrganize': {
            fetchGlobalIdentifyWords: vi.fn().mockResolvedValue({ rules: [] }),
            updateGlobalIdentifyWords: vi.fn().mockResolvedValue({ rules: [] }),
            exportGlobalIdentifyWords: vi.fn().mockResolvedValue({ text: '', items: [], count: 0 }),
            importGlobalIdentifyWords: vi.fn().mockResolvedValue({ added: 0, skipped: 0, total: 0, items: [] }),
            fetchTmdbTvEpisodeGroups: vi.fn().mockResolvedValue({ tmdb_id: 1, groups: [] }),
            testIdentify: vi.fn(),
            fetchLearnedAliases: vi.fn().mockResolvedValue({
              auto_learn_enabled: true,
              total_saved_ai_calls: 0,
              total_items: 0,
              max_items: 1000,
              max_blocked: 200,
              items: [],
              blocked_keys: [],
            }),
            updateLearnedAliasesSettings: vi.fn(),
            promoteLearnedAlias: vi.fn(),
            deleteLearnedAlias: vi.fn(),
            unblockLearnedAliasKey: vi.fn(),
            clearLearnedAliases: vi.fn(),
          },
          '@/composables/useSettingsDirtyGuard': { registerSettingsDirtyChecker: vi.fn() },
          '@/api/media': { searchTMDB: vi.fn().mockResolvedValue({ items: [] }) },
          '@/composables/useToast': {
            useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }),
          },
          '@/lib/driveAuth': { extractErrorMessage: (_e: unknown, fb: string) => fb },
          '@/lib/clipboard': { copyToClipboard: vi.fn().mockResolvedValue(true) },
          './identifyWordsCodec': identifyWordsCodec,
          '@/stores/auth': { useAuthStore: () => ({ permissions: [TASK_WRITE] }) },
        },
        lifecycle,
      )

      const html = await renderToString(createSSRApp(Comp))
      expect(html).toContain('data-testid="copy-identify-words-btn"')
      expect(html).toContain('复制分享词表')
      expect(html).toContain('data-testid="import-identify-words-btn"')
      expect(html).toContain('导入共享词表')
      expect(html).toContain('合并追加（推荐）')
      expect(html).toContain('覆盖导入')

      const apiSrc = fs.readFileSync(MONITOR_ORGANIZE_API_FILE, 'utf8')
      expect(apiSrc).toContain("'/monitor-organize/identify-words/export'")
      expect(apiSrc).toContain("'/monitor-organize/identify-words/import'")

      const sfcSrc = fs.readFileSync(IDENTIFY_WORDS_SFC, 'utf8')
      const codecSrc = fs.readFileSync(CODEC_FILE, 'utf8')
      expect(sfcSrc).toContain('exportGlobalIdentifyWords()')
      expect(sfcSrc).toContain('importGlobalIdentifyWords({')
      expect(sfcSrc).toContain('import-replace-empty-warning')
      expect(sfcSrc).toContain("String(r.pattern || '').includes('>>')")
      expect(sfcSrc).toContain('!isMpv2OffsetRule')
      expect(sfcSrc).toContain("from '@/lib/clipboard'")
      expect(sfcSrc).not.toContain('navigator.clipboard.writeText')
      expect(sfcSrc).not.toContain('toast.warning')
      expect(sfcSrc).not.toContain('<Sheet')
      expect(sfcSrc).toContain('z-class="z-[80]"')

      const importSection = sfcSrc.slice(sfcSrc.indexOf('<!-- 共享词表导入弹窗'))
      for (const snippet of [importSection, codecSrc]) {
        expect(snippet).not.toMatch(/永久|免费|备胎/)
      }
      expect(importSection).not.toMatch(/\b(?:JSON|Regex|TUF)\b/i)
      expect(importSection).not.toContain('正则')
    })
  })

  describe('Top 5: real mainBatchPreview-driven multi-work collection pack guidance', () => {
    it('evaluates batchPreview strictly without falling back to pre-existing form state.tmdb_id', () => {
      // Multi-drama pack pasted into a task that ALREADY has form state.tmdb_id = 9527 -> STILL SHOW
      expect(
        sharePackHint.getMultiFolderPackHint({
          batchPreview: {
            ok: true,
            video_count: 12,
            identified_tmdb_id: null,
            root_dir_names: ['庆余年', '繁花'],
          },
          identifiedTmdbId: 9527,
          shareurl: 'https://pan.quark.cn/s/pack123',
        }),
      ).toBe(sharePackHint.MULTI_FOLDER_PACK_HINT)

      // 0-video 2-folder empty share -> MUST NOT falsely show hint
      expect(
        sharePackHint.getMultiFolderPackHint({
          batchPreview: {
            ok: true,
            video_count: 0,
            identified_tmdb_id: null,
            root_dir_names: ['A', 'B'],
          },
          previewItems: [
            { is_dir: true, name: 'A' },
            { is_dir: true, name: 'B' },
          ],
          shareurl: 'https://pan.quark.cn/s/empty123',
        }),
      ).toBe('')

      // When batchPreview is explicitly passed as null, do NOT fall back to previewItems
      expect(
        sharePackHint.getMultiFolderPackHint({
          batchPreview: null,
          previewItems: [
            { is_dir: true, name: 'A' },
            { is_dir: true, name: 'B' },
          ],
          shareurl: 'https://pan.quark.cn/s/loading123',
        }),
      ).toBe('')

      // Single show already identified in batchPreview -> hide
      expect(
        sharePackHint.shouldShowMultiFolderPackHint({
          ok: true,
          video_count: 12,
          identified_tmdb_id: 9527,
          root_dir_names: ['庆余年 S01', '庆余年 S02'],
        }),
      ).toBe(false)

      // Fewer than 2 folders or failed preview -> hide
      expect(
        sharePackHint.shouldShowMultiFolderPackHint({
          ok: true,
          video_count: 12,
          identified_tmdb_id: null,
          root_dir_names: ['合集'],
        }),
      ).toBe(false)
      expect(
        sharePackHint.shouldShowMultiFolderPackHint({
          ok: false,
          video_count: 10,
          identified_tmdb_id: null,
          root_dir_names: ['A', 'B'],
        }),
      ).toBe(false)
    })

    it('renders the hint in SourceModeAndQualitySection strictly from mainBatchPreview', async () => {
      const renderWithBatchPreview = async (overrides: {
        tmdb_id: number | null
        mainBatchPreview: {
          shareurl: string
          ok: boolean
          video_count: number
          identified_tmdb_id: number | null
          root_dir_names: string[]
        } | null
      }) => {
        const ctx = {
          state: reactive({
            shareurl: 'https://pan.quark.cn/s/pack123456',
            tmdb_id: overrides.tmdb_id,
            magnet_fallback_enabled: false,
            auto_search_trigger: 'when_outdated',
            auto_search_min_interval_minutes: 180,
            auto_search_enabled: true,
            dedup_library_episodes: true,
            auto_season_subdir: false,
            season_folder_template: '',
            allow_multi_version_coexist: false,
            multi_version_label: '',
            only_after_season: null,
            only_after_episode: null,
            auto_delete_on_complete: false,
          }),
          sourceMode: ref<'auto' | 'manual'>('manual'),
          switchSourceMode: vi.fn(),
          normalizeMainShareurlInput: vi.fn(),
          shareMismatch: ref(null),
          switchShareAccount: vi.fn(),
          previewing: ref(false),
          previewError: ref(''),
          previewItems: ref([
            { fid: 'f1', name: '庆余年', is_dir: true },
            { fid: 'f2', name: '繁花', is_dir: true },
          ]),
          previewTotal: ref(2),
          showPreviewModal: ref(false),
          previewHint: ref('已预览 2 个文件'),
          mainBatchPreview: ref(overrides.mainBatchPreview),
          backupLinks: ref([]),
          MAX_BACKUP_LINKS: 9,
          backupInput: ref(''),
          backupChecking: ref(false),
          backupEditSnapshot: ref(''),
          promotingIndex: ref(-1),
          hasEnabled115Account: ref(false),
          qualitySummaryPillText: ref('画质策略：跟随全局'),
          openQualityPolicyPanel: vi.fn(),
          clearLegacyShareLinks: vi.fn(),
          mainLinkStatus: ref('ok'),
          mainLinkReason: ref(''),
          addBackupFromInput: vi.fn(),
          onBackupUrlEdited: vi.fn(),
          removeBackupLink: vi.fn(),
          moveBackupLink: vi.fn(),
          promoteBackupLink: vi.fn(),
          openBackupPreview: vi.fn(),
          checkAllShareLinks: vi.fn(),
          openResourceSearch: vi.fn(),
          openResourceSearchForBackup: vi.fn(),
          statusLabel: () => '可用',
          statusClass: () => '',
          handlePreview: vi.fn(),
        }
        const Comp = compileSfcWithMocks(SOURCE_MODE_SFC, 'source-mode-wave24e-test', {
          './useCreateTaskForm': { useCreateTaskFormContext: () => ctx },
          './sharePackHint': sharePackHint,
        })
        return renderToString(createSSRApp(Comp))
      }

      // Task ALREADY has tmdb_id (from launcher), but pasted share is an unidentified multi-folder pack -> MUST SHOW
      const shownWithExistingTmdb = await renderWithBatchPreview({
        tmdb_id: 9527,
        mainBatchPreview: {
          shareurl: 'https://pan.quark.cn/s/pack123456',
          ok: true,
          video_count: 12,
          identified_tmdb_id: null,
          root_dir_names: ['庆余年', '繁花'],
        },
      })
      expect(shownWithExistingTmdb).toContain('data-testid="multi-folder-pack-hint"')
      expect(shownWithExistingTmdb).toContain(sharePackHint.MULTI_FOLDER_PACK_HINT)

      // Empty 2-folder share (video_count === 0) -> MUST HIDE
      const hiddenEmpty = await renderWithBatchPreview({
        tmdb_id: null,
        mainBatchPreview: {
          shareurl: 'https://pan.quark.cn/s/pack123456',
          ok: true,
          video_count: 0,
          identified_tmdb_id: null,
          root_dir_names: ['空目录A', '空目录B'],
        },
      })
      expect(hiddenEmpty).not.toContain('data-testid="multi-folder-pack-hint"')

      // Identified single show -> MUST HIDE
      const hiddenIdentified = await renderWithBatchPreview({
        tmdb_id: 9527,
        mainBatchPreview: {
          shareurl: 'https://pan.quark.cn/s/pack123456',
          ok: true,
          video_count: 12,
          identified_tmdb_id: 9527,
          root_dir_names: ['庆余年 S01', '庆余年 S02'],
        },
      })
      expect(hiddenIdentified).not.toContain('data-testid="multi-folder-pack-hint"')

      // Unloaded / subdir-cleared mainBatchPreview -> MUST HIDE
      const hiddenNull = await renderWithBatchPreview({
        tmdb_id: null,
        mainBatchPreview: null,
      })
      expect(hiddenNull).not.toContain('data-testid="multi-folder-pack-hint"')

      // Verify useCreateTaskForm manages & exposes mainBatchPreview
      const formSrc = fs.readFileSync(USE_CREATE_TASK_FORM_FILE, 'utf8')
      expect(formSrc).toContain('const mainBatchPreview = ref<SharePreviewBatchItem | null>(null)')
      expect(formSrc).toContain('mainBatchPreview.value = null')
      expect(formSrc).toContain('mainBatchPreview.value = directorySelected ? null : (row || null)')
      expect(formSrc).toContain('mainBatchPreview,')
    })
  })
})
