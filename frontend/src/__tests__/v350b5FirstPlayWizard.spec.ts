import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { describe, expect, it } from 'vitest'
import * as realVue from 'vue'
import { createSSRApp, defineComponent, h } from 'vue'
import { renderToString } from 'vue/server-renderer'

const SRC_ROOT = path.resolve(__dirname, '..')
const WIZARD_PATH = path.join(SRC_ROOT, 'components', 'business', 'home', 'FirstPlayWizardModal.vue')
const HOME_PATH = path.join(SRC_ROOT, 'pages', 'HomePage.vue')
const SHORTCUTS_PATH = path.join(SRC_ROOT, 'components', 'layout', 'HeaderShortcutsPopover.vue')

function loadWizardSfc() {
  const source = fs.readFileSync(WIZARD_PATH, 'utf8')
  const { descriptor } = parse(source, { filename: WIZARD_PATH })
  const compiled = compileScript(descriptor, {
    id: 'FirstPlayWizardModal_v350b5',
    inlineTemplate: true,
    templateOptions: { compilerOptions: { isCustomElement: () => false } },
  })
  const { outputText } = ts.transpileModule(compiled.content, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
      allowSyntheticDefaultImports: true,
    },
  })
  const iconProxy = new Proxy(
    {},
    {
      get: (_target, prop) => {
        if (prop === '__esModule') return true
        return defineComponent({
          name: String(prop),
          render() {
            return h('svg', { 'data-icon': String(prop) })
          },
        })
      },
    },
  )
  const BaseModalStub = defineComponent({
    name: 'BaseModal',
    props: ['open', 'title', 'subtitle', 'size', 'zClass', 'icon'],
    emits: ['update:open'],
    setup(props, { slots }) {
      return () => (props.open ? h('div', { 'data-testid': 'base-modal-stub', 'data-z': props.zClass }, slots.default?.()) : null)
    },
  })
  const mocks: Record<string, unknown> = {
    'vue-router': { useRouter: () => ({ push: () => {} }) },
    '@tanstack/vue-query': { useQueryClient: () => ({ invalidateQueries: () => Promise.resolve() }) },
    '@/components/ui/BaseModal.vue': { __esModule: true, default: BaseModalStub },
    '@/composables/useToast': { useToast: () => ({ toast: { success: () => {}, error: () => {}, info: () => {} } }) },
    '@/composables/useUiPreferences': { useUiPreferences: () => ({ patchPrefs: () => Promise.resolve() }) },
    '@/api/dashboard': { fetchSystemOverview: async () => ({}) },
    '@/api/dl302': {
      fetchDL302Config: async () => ({ strm_prefix_url: 'http://192.168.1.10:5115' }),
      fetchDL302SupportedDrivers: async () => [],
      generateDL302Strm: async () => ({}),
    },
    '@/api/dl2Probe': {
      fetchDl2ProbeSampleStrm: async () => ({ ok: false, empty: true, strm_rel_path: null }),
      runDl2PlaybackProbe: async () => ({ ok: true, elapsed_ms: 120, stage1_input: {}, stage2_lookup: {}, stage3_resolve: {}, stage4_upstream: {}, hints: [] }),
    },
    '@/api/mediaTargets': {
      fetchMediaTargets: async () => [],
      fetchRemoteLibraries: async () => ({ ok: true, libraries: [] }),
      testMediaTarget: async () => ({ ok: true, message: 'ok' }),
    },
  }
  const customRequire = (id: string): unknown => {
    if (id === 'vue') return realVue
    if (id === 'lucide-vue-next') return iconProxy
    if (id in mocks) return mocks[id]
    throw new Error(`Unmocked import in FirstPlayWizardModal test: ${id}`)
  }
  const mod: { exports: any } = { exports: {} }
  const fn = new Function('require', 'exports', 'module', outputText)
  fn(customRequire, mod.exports, mod)
  return { component: mod.exports.default, source }
}

describe('v3.5.0-beta.5 FirstPlayWizardModal & Home 3+1 rescue shortcut bar', () => {
  it('renders 4-step wizard with honest timing separation, scoped safety notice, explicit tier limits, and zero forbidden copy', async () => {
    const { component, source } = loadWizardSfc()
    const app = createSSRApp({
      render() {
        return h(component, { open: true })
      },
    })
    const html = await renderToString(app)

    expect(html).toContain('data-testid="first-play-wizard"')
    expect(html).toContain('data-testid="first-play-transparency-box"')
    expect(html).toContain('data-testid="first-play-step-1"')
    expect(html).toContain('data-testid="first-play-step-2"')
    expect(html).toContain('data-testid="first-play-step-3"')
    expect(html).toContain('data-testid="first-play-step-4"')

    // 3 explicit honesty guardrails
    expect(html).toContain('本向导不动网盘原片')
    expect(html).toContain('小体积')
    expect(html).not.toContain('零体积')
    expect(html).toContain('每种限绑 1 个账号')
    expect(html).toContain('基础版上限 8 路 / 300 Mbps')
    expect(html).toContain('模型调用费用由对应服务商计费')
    expect(source).toContain('换链耗时：')
    expect(source).toContain('上游首包验证：')
    expect(source).toContain('不含播放器本地解码')
    expect(source).toContain('mapping_warning')
    expect(source).toContain('goToAndClose(\'/settings?section=media_library&sub=targets\')')
    expect(source).toContain('goToAndClose(\'/drives/strm?sub=reconcile\')')
    expect(source).toContain('onboarding_probe_passed: true')
    expect(source).not.toMatch(/\u6c38\u4e45|\u514d\u8d39/)
    expect(source).not.toContain('<Sheet')
  })

  it('moves rescue shortcuts into global HeaderShortcutsPopover and keeps HomePage Hero clean', () => {
    const homeSrc = fs.readFileSync(HOME_PATH, 'utf8')
    const shortcutsSrc = fs.readFileSync(SHORTCUTS_PATH, 'utf8')
    expect(homeSrc).toContain('FirstPlayWizardModal')
    expect(homeSrc).not.toContain('data-testid="home-rescue-shortcuts"')

    expect(shortcutsSrc).toContain('FirstPlayWizardModal')
    expect(shortcutsSrc).toContain('shortcut-first-play')
    expect(shortcutsSrc).toContain('shortcut-playback-logs')
    expect(shortcutsSrc).toContain('shortcut-strm-reconcile')
    expect(shortcutsSrc).toContain('shortcut-organize-rollback')
    expect(shortcutsSrc).toContain('首次播通检测')
    expect(shortcutsSrc).toContain('播不了查原因')
    expect(shortcutsSrc).toContain('扫不到查对账')
    expect(shortcutsSrc).toContain('撤销手动整理')
    expect(shortcutsSrc).toContain('/organize/files?history=1')
    expect(shortcutsSrc).toContain('/drives/strm?sub=reconcile')
    expect(shortcutsSrc).not.toContain('/drives/files')
    expect(shortcutsSrc).not.toContain('缓存与维护')
    expect(shortcutsSrc).not.toContain('定时调度')
    expect(shortcutsSrc).not.toMatch(/\u6c38\u4e45|\u514d\u8d39/)
    expect(homeSrc).not.toMatch(/\u6c38\u4e45|\u514d\u8d39/)
  })
})
