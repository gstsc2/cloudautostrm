import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { describe, expect, it, vi } from 'vitest'
import * as realVue from 'vue'
import { createSSRApp, defineComponent, h, reactive, ref } from 'vue'
import { renderToString } from 'vue/server-renderer'

vi.mock('@/hooks/queries/extensions', () => ({
  useDriveAccountsQuery: () => ({ data: ref([]), isLoading: ref(false) }),
}))

import { computeDriveTopology } from '@/composables/useDriveTopologyMode'
import type { DriveAccountItem } from '@/types/extensions'

function makeAcc(overrides: Partial<DriveAccountItem>): DriveAccountItem {
  return {
    id: 1,
    name: '测试网盘',
    drive_type: '115',
    config: {},
    profile: {},
    enabled: true,
    is_default: true,
    priority: 100,
    capacity_warning_threshold: 85,
    account_role: 'standalone',
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    ...overrides,
  }
}

function loadSfc(sfcPath: string, mocks: Record<string, unknown>) {
  const source = fs.readFileSync(sfcPath, 'utf8')
  const { descriptor } = parse(source, { filename: sfcPath })
  const compiled = compileScript(descriptor, {
    id: path.basename(sfcPath, '.vue') + '_v332',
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
  const customRequire = (id: string): unknown => {
    if (id === 'vue') return realVue
    if (id === 'lucide-vue-next') return iconProxy
    if (id in mocks) return mocks[id]
    throw new Error(`Unmocked import in SFC test: ${id}`)
  }
  const mod: { exports: any } = { exports: {} }
  const fn = new Function('require', 'exports', 'module', outputText)
  fn(customRequire, mod.exports, mod)
  return mod.exports.default
}

const StubBox = defineComponent({
  name: 'StubBox',
  setup(_p, { slots }) {
    return () => h('div', {}, [slots.default?.(), slots.footer?.()])
  },
})

const ProbeCardStub = defineComponent({
  name: 'Dl2PlaybackProbeCard',
  render() {
    return h('div', { 'data-testid': 'dl2-playback-probe-card' }, 'PROBE_CARD_ALWAYS_VISIBLE')
  },
})

describe('v3.3.2 useDriveTopologyMode 8+ topology matrix (UNI-INV-2)', () => {
  it('classifies empty, disabled-only, single, multi_same_drive, multi_cross_drive, and sub_player accurately', () => {
    expect(computeDriveTopology(undefined).mode).toBe('empty')
    expect(computeDriveTopology([]).mode).toBe('empty')
    expect(computeDriveTopology([makeAcc({ enabled: false })]).mode).toBe('empty')

    const single = computeDriveTopology([makeAcc({ id: 1, name: '115主盘', drive_type: '115', account_role: 'standalone' })])
    expect(single.mode).toBe('single')
    expect(single.singleStorageAccount?.id).toBe(1)
    expect(single.has123Account).toBe(false)
    expect(single.hasQuarkAccount).toBe(false)

    // 单个已升格为 master 的账号视为非单盘（防藏死）
    const singleMaster = computeDriveTopology([makeAcc({ id: 1, drive_type: '115', account_role: 'master' })])
    expect(singleMaster.mode).toBe('multi_same_drive')
    expect(singleMaster.hasNonStandaloneRole).toBe(true)

    // 同盘主+子号 -> multi_same_drive，enabledStorageAccounts 仅含主号
    const masterSub = computeDriveTopology([
      makeAcc({ id: 1, name: '夸克主', drive_type: 'quark', account_role: 'master' }),
      makeAcc({ id: 2, name: '夸克子', drive_type: 'quark', account_role: 'sub_player' }),
    ])
    expect(masterSub.mode).toBe('multi_same_drive')
    expect(masterSub.enabledAccounts).toHaveLength(2)
    expect(masterSub.enabledStorageAccounts).toHaveLength(1)
    expect(masterSub.hasQuarkAccount).toBe(true)

    // 同盘双独立号 -> multi_same_drive
    const sameTwo = computeDriveTopology([
      makeAcc({ id: 1, name: '115A', drive_type: '115' }),
      makeAcc({ id: 2, name: '115B', drive_type: '115' }),
    ])
    expect(sameTwo.mode).toBe('multi_same_drive')

    // 跨盘多号 -> multi_cross_drive + has123Account
    const cross = computeDriveTopology([
      makeAcc({ id: 1, name: '115主', drive_type: '115' }),
      makeAcc({ id: 2, name: '123备', drive_type: '123pan' }),
    ])
    expect(cross.mode).toBe('multi_cross_drive')
    expect(cross.has123Account).toBe(true)
    expect(cross.enabledDriveTypes).toEqual(['115', '123pan'])
  })
})

describe('v3.3.2 Dl302RoutingPanel single-drive compact, anti-hiding & probe card persistence (UNI-INV-2 / UX-INV-5)', () => {
  const sfcPath = path.resolve(__dirname, '../components/business/settings/dl302/Dl302RoutingPanel.vue')

  function renderRoutingPanel(opts: {
    mode: 'single' | 'multi_same_drive'
    formOverrides?: Record<string, any>
    singleAccountOverrides?: Partial<DriveAccountItem>
  }) {
    const singleAcc = makeAcc({ id: 1, name: '唯一115', drive_type: '115', ...opts.singleAccountOverrides })
    const form = reactive({
      dl2_strm_drives: ['cloud189', '115', 'cloud139', '123pan', 'aliyun', 'quark', 'uc', 'guangya'],
      dl2_route_strategy: 'priority',
      dl2_prefer_cached_account: true,
      dl2_default_master_policy: 'master_fallback_only',
      dl2_sticky_scope: 'auto',
      dl2_jit_timeout_sec: 10,
      pan123_transport: 'wan_proxy',
      guangya_transport: 'auto',
      dl2_url_token: 'secret_tok_1234',
      ...opts.formOverrides,
    })

    const Comp = loadSfc(sfcPath, {
      '@/components/ui/button': { Button: StubBox },
      '@/components/ui/input': { Input: StubBox },
      '@/components/ui/setting-card': { SettingCard: StubBox },
      '@/components/ui/toggle-switch': { ToggleSwitch: StubBox },
      '@/components/business/playback/Dl2PlaybackProbeCard.vue': ProbeCardStub,
      './Dl302BasicDeploymentCard.vue': StubBox,
      '@/composables/useDriveTopologyMode': {
        useDriveTopologyMode: () => ({
          isReady: ref(true),
          mode: ref(opts.mode),
          enabledAccounts: ref([singleAcc]),
          enabledStorageAccounts: ref([singleAcc]),
          singleStorageAccount: ref(opts.mode === 'single' ? singleAcc : null),
          enabledDriveTypes: ref(['115']),
          has123Account: ref(false),
          hasQuarkAccount: ref(false),
          hasNonStandaloneRole: ref(false),
        }),
      },
      '@/composables/useUiPreferences': {
        useUiPreferences: () => ({
          prefs: reactive({ dl302_scene_guide_collapsed: false }),
          patchPrefs: vi.fn(),
        }),
      },
      '@/utils/driveType': {
        getDriveTypeLabel: (k: string) => ({ '115': '115', cloud189: '天翼云盘', quark: '夸克' }[k] || k),
      },
      './useDl302State': {
        useDl302Context: () => ({
          props: { mode: 'full' },
          router: { push: vi.fn() },
          canWrite: ref(true),
          configLoaded: ref(true),
          policySubTab: ref('routes'),
          accelStats: ref(null),
          accelLoaded: ref(true),
          accelForm: reactive({ head_cache_enabled: true, head_cache_mb_per_file: 8, head_cache_max_total_mb: 512, prefetch_chunks: 2 }),
          loadAccelStats: vi.fn(),
          handleClearHeadCache: vi.fn(),
          firstPlayLoaded: ref(true),
          firstPlayServerSnapshot: ref({}),
          firstPlayForm: reactive({
            mediainfo_preprobe_enabled: true,
            write_sidecar_json: false,
            max_changed_strm_trigger: 50,
            max_batch_items: 10,
            delay_seconds: 5,
            interval_115_seconds: 5,
            interval_other_seconds: 3,
          }),
          savingAccelAndFirstPlay: ref(false),
          handleSaveAccelAndFirstPlay: vi.fn(),
          reverseProxyStatus: ref(null),
          form,
          showDl2UrlToken: ref(false),
          generateDl2UrlToken: vi.fn(),
          copyDl2UrlToken: vi.fn(),
          DL2_ROUTE_STRATEGY_OPTIONS: [],
          DL2_DRIVE_OPTIONS: [
            { driveType: 'cloud189', route: '/dl2/189', mode: '302 直连', label: '天翼云盘', note: '' },
            { driveType: '115', route: '/dl2/115', mode: '302 直连', label: '115 网盘', note: '' },
            { driveType: 'cloud139', route: '/dl2/139', mode: '302 直连', label: '移动云盘', note: '' },
            { driveType: '123pan', route: '/dl2/123', mode: '302 直连', label: '123 云盘', note: '' },
            { driveType: 'aliyun', route: '/dl2/aliyun', mode: '302 直连', label: '阿里云盘', note: '' },
            { driveType: 'quark', route: '/dl2/quark', mode: 'TV真302/反代', label: '夸克网盘', note: '' },
            { driveType: 'uc', route: '/dl2/uc', mode: '流式反代', label: 'UC 网盘', note: '' },
            { driveType: 'guangya', route: '/dl2/guangya', mode: '流式反代', label: '光鸭云盘', note: '' },
          ],
          dl2Stats: ref(null),
          dl2Warming: ref(false),
          loadDl2Stats: vi.fn(),
          handleWarmupDl2: vi.fn(),
          savingDl302: ref(false),
          saveDl302: vi.fn(),
          pendingStrmRewriteHint: ref(null),
          dismissStrmRewriteHint: vi.fn(),
          handleQuickRewriteExistingStrm: vi.fn(),
          strmSyncing: ref(false),
          strmSyncJob: ref(null),
          strmPausing: ref(false),
          handlePauseStrmSync: vi.fn(),
          formatBytes: (n: number) => `${n} B`,
        }),
      },
    })

    return renderToString(createSSRApp(Comp))
  }

  it('keeps /dl2/ Token and ProbeCard at top of right column while removing duplicate routing status card from RoutingPanel', async () => {
    const html = await renderRoutingPanel({ mode: 'single' })
    expect(html).toContain('PROBE_CARD_ALWAYS_VISIBLE')
    expect(html).toContain('dl2-url-token-card')
    expect(html).toContain('dl302-scene-guide')
    expect(html).not.toContain('123 云盘播放传输策略')
    expect(html).not.toContain('multi-drive-routing-card')
    expect(html).not.toContain('single-drive-routing-summary')
  })

  it('shows legacy <8 drive restore banner and keeps ProbeCard always visible', async () => {
    const htmlNonDefault = await renderRoutingPanel({
      mode: 'single',
      singleAccountOverrides: { dl2_max_qps: 5 },
      formOverrides: { dl2_strm_drives: ['115', 'quark'] },
    })
    expect(htmlNonDefault).not.toContain('multi-drive-routing-card')
    expect(htmlNonDefault).toContain('legacy-partial-dl2-drives-banner')
    expect(htmlNonDefault).toContain('PROBE_CARD_ALWAYS_VISIBLE')
  })
})

describe('v3.2.0 Dl302QuarkPanel unified drive-specific playback strategies (123 + Quark)', () => {
  const sfcPath = path.resolve(__dirname, '../components/business/settings/dl302/Dl302QuarkPanel.vue')

  function renderDrivePoliciesPanel(opts: {
    has123Account: boolean
    hasQuarkAccount: boolean
    hasGuangyaAccount?: boolean
    formOverrides?: Record<string, any>
  }) {
    const form = reactive({
      pan123_transport: 'redirect',
      guangya_transport: 'auto',
      quark_play_mode: 'download',
      quark_wan_streaming_enabled: false,
      quark_lan_default_quality: '4k',
      quark_wan_default_quality: 'super',
      quark_streaming_fallback: 'fallback_raw',
      quark_m3u8_policy: 'auto',
      quark_download_api: 'auto',
      quark_intranet_transport: 'auto',
      ...opts.formOverrides,
    })

    const Comp = loadSfc(sfcPath, {
      '@/components/ui/button': { Button: StubBox },
      '@/components/ui/setting-card': { SettingCard: StubBox },
      '@/composables/useDriveTopologyMode': {
        useDriveTopologyMode: () => ({
          isReady: ref(true),
          has123Account: ref(opts.has123Account),
          hasQuarkAccount: ref(opts.hasQuarkAccount),
          hasGuangyaAccount: ref(Boolean(opts.hasGuangyaAccount)),
        }),
      },
      './useDl302State': {
        useDl302Context: () => ({
          props: { mode: 'policy' },
          canWrite: ref(true),
          configLoaded: ref(true),
          showQuarkCompareTable: ref(false),
          policySubTab: ref('quark'),
          QUARK_PRESETS: [],
          QUARK_PLAY_MODE_GUIDES: {
            all_streaming: { title: '全场景转码 302', tags: [], scenario: '', pros: '', cons: '' },
            wan_streaming: { title: '仅外网转码 302', tags: [], scenario: '', pros: '', cons: '' },
            download: { title: '原画下载', tags: [], scenario: '', pros: '', cons: '' },
          },
          QUARK_API_GUIDES: {
            auto: { scenario: '', pros: '', cons: '' },
            tv: { scenario: '', pros: '', cons: '' },
            web: { scenario: '', pros: '', cons: '' },
          },
          QUARK_TRANSPORT_GUIDES: {
            auto: { scenario: '', pros: '', cons: '' },
            proxy: { scenario: '', pros: '', cons: '' },
            redirect: { scenario: '', pros: '', cons: '' },
          },
          applyQuarkPreset: vi.fn(),
          quarkComboDiagnostics: ref([]),
          form,
          savingDl302: ref(false),
          saveDl302: vi.fn(),
        }),
      },
    })

    return renderToString(createSSRApp(Comp))
  }

  it('expands both 123 and Quark cards when both drives are connected', async () => {
    const html = await renderDrivePoliciesPanel({ has123Account: true, hasQuarkAccount: true })
    expect(html).toContain('drive-policy-123-card')
    expect(html).toContain('drive-policy-quark-card')
    expect(html).toContain('302 直连（默认推荐 · 零服务器带宽）')
    expect(html).toContain('保存传输兜底策略')
    expect(html).toContain('保存夸克播放策略')
    expect(html).toContain('quark-mode-card-all_streaming')
    expect(html).toContain('quark-mode-card-wan_streaming')
    expect(html).toContain('quark-mode-card-download')
    expect(html).toContain('当前选中')
    expect(html).toContain('quark-advanced-toggle')
  })

  it('gently collapses unconnected drives when values are default, and auto-expands on non-default values (anti-hiding)', async () => {
    const collapsedHtml = await renderDrivePoliciesPanel({ has123Account: false, hasQuarkAccount: false })
    expect(collapsedHtml).toContain('drive-policy-123-collapsed')
    expect(collapsedHtml).toContain('drive-policy-quark-collapsed')

    const nonDefaultHtml = await renderDrivePoliciesPanel({
      has123Account: false,
      hasQuarkAccount: false,
      formOverrides: { pan123_transport: 'proxy', quark_play_mode: 'all_streaming' },
    })
    expect(nonDefaultHtml).toContain('drive-policy-123-card')
    expect(nonDefaultHtml).toContain('drive-policy-quark-card')
  })
})

describe('v3.3.2 Header Omnibox, Dl2PlaybackProbeCard, ShareAndAccountSection & SecondDriveIntentWizard contracts', () => {
  it('enforces UX-INV-3 IME composing guard, activeIndex=-1, and TASK_READ lazy query gate in Header.vue', () => {
    const headerSrc = fs.readFileSync(path.resolve(__dirname, '../components/layout/Header.vue'), 'utf8')
    expect(headerSrc).toContain('const activeIndex = ref(-1)')
    expect(headerSrc).toContain('if (e.isComposing || e.keyCode === 229) return')
    expect(headerSrc).toContain('authStore.isAuthenticated && canReadLogs.value && omniboxFocused.value')
    expect(headerSrc).toContain('if (!canReadLogs.value)')
  })

  it('enforces UX-INV-2 sample-strm empty-state dual CTAs, ?focus=probe highlight, and onboarding_probe_passed writeback', () => {
    const probeSrc = fs.readFileSync(
      path.resolve(__dirname, '../components/business/playback/Dl2PlaybackProbeCard.vue'),
      'utf8',
    )
    expect(probeSrc).toContain("'/dl2/probe/sample-strm'")
    expect(probeSrc).toContain('去添加第 1 部追剧（零链接自动搜源）')
    expect(probeSrc).toContain('已有网盘影片？去立即生成 STRM')
    expect(probeSrc).toContain('onboarding_probe_passed: true')
    expect(probeSrc).toContain("route.query.focus")
  })

  it('enforces UNI-INV-2 & UNI-INV-3 in ShareAndAccountSection & SourceModeAndQualitySection without touching SavepathAutoMeta booleans', () => {
    const shareSrc = fs.readFileSync(
      path.resolve(__dirname, '../components/business/drama/createTask/ShareAndAccountSection.vue'),
      'utf8',
    )
    const sourceSrc = fs.readFileSync(
      path.resolve(__dirname, '../components/business/drama/createTask/SourceModeAndQualitySection.vue'),
      'utf8',
    )
    expect(sourceSrc).toContain('搜源方式与画质策略')
    expect(shareSrc).toContain('single-drive-account-bar')
    expect(shareSrc).toContain('dangling-account-warning')
    expect(shareSrc).not.toMatch(/savepath_auto\s*=\s*(?:true|false)/)
  })

  it('renders SecondDriveIntentWizard for same-drive and cross-drive scenarios with zero forbidden words', async () => {
    const wizardPath = path.resolve(__dirname, '../components/business/settings/SecondDriveIntentWizard.vue')
    const Comp = loadSfc(wizardPath, {
      '@/utils/driveType': {
        getDriveTypeLabel: (k: string) => ({ cloud189: '天翼云盘', '123pan': '123 盘', '115': '115' }[k] || k),
      },
    })

    const sameHtml = await renderToString(
      createSSRApp(Comp, {
        driveType: 'cloud189',
        existingAccounts: [makeAcc({ id: 10, name: '天翼主号', drive_type: 'cloud189', config: {} })],
        selectedIntent: 'same_sub_player',
      }),
    )
    expect(sameHtml).toContain('播放分流子号')
    expect(sameHtml).toContain('原主号暂未绑定家庭空间 ID')

    const crossHtml = await renderToString(
      createSSRApp(Comp, {
        driveType: '123pan',
        existingAccounts: [makeAcc({ id: 1, name: '115主盘', drive_type: '115' })],
        selectedIntent: 'cross_cas_backup',
      }),
    )
    expect(crossHtml).toContain('跨盘追剧与存片新主力')
    expect(crossHtml).toContain('零流量秒传灾备盘')
    expect(crossHtml).not.toMatch(/\u5907\u80ce/)
  })
})
