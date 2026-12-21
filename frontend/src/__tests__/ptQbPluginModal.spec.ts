import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { afterEach, describe, expect, it, vi } from 'vitest'
import * as realVue from 'vue'
import { createSSRApp, defineComponent, h, ref } from 'vue'
import { renderToString } from 'vue/server-renderer'

vi.mock('@/api/http', () => ({
  http: {
    get: vi.fn(),
    put: vi.fn(),
    post: vi.fn(),
  },
}))

import {
  buildPtQbConfigSavePayload,
  createDefaultPtQbConfig,
  mergePtQbConfig,
  type PtQbPluginConfig,
} from '@/api/ptQbPlugin'

const SRC_ROOT = path.resolve(__dirname, '..')

function loadSfc(
  sfcPath: string,
  mocks: Record<string, unknown>,
  vueOverrides?: Partial<typeof realVue>,
) {
  const source = fs.readFileSync(sfcPath, 'utf8')
  const { descriptor } = parse(source, { filename: sfcPath })
  const compiled = compileScript(descriptor, {
    id: path.basename(sfcPath, '.vue') + '_ptqb_test',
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
  const vueModule = vueOverrides ? { ...realVue, ...vueOverrides } : realVue
  const customRequire = (id: string): unknown => {
    if (id === 'vue') return vueModule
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
  props: ['open', 'title', 'subtitle', 'zClass', 'width', 'mode', 'modelValue', 'disabled'],
  setup(props, { slots }) {
    return () =>
      h(
        'div',
        {
          'data-open': String(props.open ?? ''),
          'data-title': String(props.title ?? ''),
          'data-z': String(props.zClass ?? ''),
          'data-width': String(props.width ?? ''),
          'data-mode': String(props.mode ?? ''),
        },
        [slots['header-extra']?.(), slots.default?.(), slots.footer?.()],
      )
  },
})

function buildPtQbApiMock(overrides: Record<string, unknown> = {}) {
  const cfg = createDefaultPtQbConfig()
  cfg.qb.url = 'http://qb.example.test:8080'
  cfg.qb.has_password = true
  cfg.qb.password = '***'
  cfg.sources = [
    {
      id: 'src_aabb1122',
      name: '示例站点',
      protocol: 'rss',
      url: '',
      rss_url: '***',
      api_key: '',
      has_rss_url: true,
      has_api_key: false,
      url_masked: '***',
      allow_lan: false,
      category_hint: 'auto',
      rss_auto_push: true,
      enabled: true,
    },
  ]
  cfg.subscriptions = [
    {
      id: 'sub_11223344',
      title: '庆余年',
      season: 2,
      tmdb_id: null,
      category: 'tv',
      min_tier: '4k_web',
      skip_hr: true,
      promo_mode: 'free_only',
      enabled: true,
      downloaded_episodes: ['S02E01'],
    },
  ]

  return {
    createDefaultPtQbConfig,
    mergePtQbConfig,
    buildPtQbConfigSavePayload,
    extractPtQbErrorMessage: (_err: unknown, fallback = '操作失败') => fallback,
    isPtQbAbortError: () => false,
    formatPtBytes: (n: number) => `${n} B`,
    formatPtSpeed: (n: number) => `${n} B/s`,
    formatPtEta: () => '10 分',
    formatPtSeedDuration: () => '72.0 小时',
    formatPtUnixTime: () => '2026-01-01 00:00:00',
    generatePtIdentifier: (prefix: 'src' | 'sub') => `${prefix}_12345678`,
    getPtTorrentStateLabel: () => '做种上传',
    isPtTorrentPaused: () => false,
    PT_TIERS: ['4k_remux', '4k_bluray', '4k_web_dv_hdr', '4k_web', '1080p_remux', '1080p_bluray', '1080p_web', '720p'],
    PT_MEDIA_CATEGORY_LABELS: {
      movie: '电影',
      tv: '剧集',
      anime: '动漫',
      documentary: '纪录片',
      uhd_bluray: '4K 原盘',
      default: '默认兜底',
    },
    PT_SOURCE_CATEGORY_HINT_LABELS: {
      auto: '自动识别',
      movie: '电影',
      tv: '剧集',
      anime: '动漫',
      documentary: '纪录片',
      uhd_bluray: '4K 原盘',
    },
    PT_TIER_LABELS: {
      '4k_remux': '4K Remux',
      '4k_bluray': '4K 蓝光原盘/压制',
      '4k_web_dv_hdr': '4K WEB 杜比/HDR',
      '4k_web': '4K WEB',
      '1080p_remux': '1080p Remux',
      '1080p_bluray': '1080p BluRay',
      '1080p_web': '1080p WEB',
      '720p': '720p',
    },
    PT_PROMO_MODE_LABELS: {
      free_only: '仅零下载量优惠（Free / 2xFree）',
      half_or_free: '50% 优惠或零下载量优惠',
      any: '不限优惠',
    },
    PT_MISSING_PROMO_LABELS: {
      skip: '保守跳过（推荐保号）',
      allow: '放行并标注未知优惠',
    },
    PT_PROMO_BADGE_LABELS: {
      '2xfree': '2x 零下载量优惠',
      free: '零下载量优惠',
      half: '50% 优惠',
      normal: '常规计费',
      unknown: '优惠未知',
    },
    fetchPtQbConfig: vi.fn().mockResolvedValue(cfg),
    savePtQbConfig: vi.fn().mockResolvedValue(cfg),
    testPtQbConnection: vi.fn().mockResolvedValue({
      ok: true,
      webapi_version: '2.11.2',
      free_space_on_disk: 200 * 1024 ** 3,
      dl_info_speed: 1024,
      up_info_speed: 2048,
    }),
    testPtQbSource: vi.fn().mockResolvedValue({
      items: [],
      has_promo_fields: false,
      has_hr_fields: false,
    }),
    searchPtQbTorrents: vi.fn().mockResolvedValue({ items: [], errors: [] }),
    pushPtQbTorrent: vi.fn().mockResolvedValue({ infohash: 'a'.repeat(40) }),
    pollPtQbRss: vi.fn().mockResolvedValue({ summary: { pushed: 0, skipped: 0, errors: 0 }, pushed: [], skipped: [], errors: [] }),
    pollPtQbSubscriptions: vi.fn().mockResolvedValue({ summary: { pushed: 0, skipped: 0, errors: 0 }, pushed: [], skipped: [], errors: [] }),
    fetchPtQbTorrents: vi.fn().mockResolvedValue({
      items: [],
      server_state: {
        free_space_on_disk: 200 * 1024 ** 3,
        dl_info_speed: 1024,
        up_info_speed: 2048,
      },
    }),
    runPtQbTorrentAction: vi.fn().mockResolvedValue({ ok: true }),
    hardlinkPtQbTorrent: vi.fn().mockResolvedValue({ hardlink_dest: '/media/movies/demo.mkv' }),
    retirePtQbTorrents: vi.fn().mockResolvedValue({ items: [], dry_run: true }),
    ...overrides,
  }
}

afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('PT × qBittorrent 内建轻插件前端规范与渲染门禁', () => {
  it('supports deep link ?section=plugins&builtin=pt_qb opening z-[85] BaseModal in PluginsSection', async () => {
    const sfcPath = path.resolve(SRC_ROOT, 'components/business/settings/PluginsSection.vue')
    const Comp = loadSfc(sfcPath, {
      'vue-router': {
        useRoute: () => ({ path: '/settings', query: { section: 'plugins', builtin: 'pt_qb' } }),
        useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
      },
      '@tanstack/vue-query': {
        useQueryClient: () => ({ invalidateQueries: vi.fn() }),
        useMutation: () => ({ mutate: vi.fn(), isPending: ref(false) }),
        useQuery: () => ({ data: ref(null), isLoading: ref(false) }),
      },
      '@/components/ui/BaseModal.vue': StubBox,
      '@/components/ui/card': { Card: StubBox, CardHeader: StubBox, CardTitle: StubBox, CardDescription: StubBox, CardContent: StubBox },
      '@/components/ui/button': { Button: StubBox },
      '@/components/ui/input': { Input: StubBox },
      '@/components/ui/skeleton': { Skeleton: StubBox },
      '@/components/ui/badge': { Badge: StubBox },
      '@/components/ui/toggle-switch': { ToggleSwitch: StubBox },
      '@/components/business/settings/PluginHubMarketAndAI.vue': StubBox,
      '@/components/business/settings/ptQb/PtQbModalPanel.vue': StubBox,
      '@/hooks/queries/extensions': {
        usePluginsQuery: () => ({ data: ref([]), isLoading: ref(false) }),
        useSyncPluginsQuery: () => ({ data: ref([]), isLoading: ref(false) }),
        useBuiltinExtensionModulesQuery: () => ({
          data: ref([
            {
              module_key: 'pt_qb',
              name: 'PT 下载与保种',
              badge_label: '内测插件',
              description: 'RSS 与 Torznab 搜种、追剧订阅、qBittorrent 下载和硬链接入库。',
              category: '下载与整理',
              enabled: true,
              explicit: true,
              inferred_enabled: false,
              can_write: true,
              action_label: '管理下载',
              modal_width: 'max-w-5xl',
            },
          ]),
        }),
      },
      '@/api/extensions': {
        deleteCustomPlugin: vi.fn(),
        downloadPluginTemplate: vi.fn(),
        fetchCustomPluginLogs: vi.fn(),
        fetchPluginUploadPolicy: vi.fn(),
        refreshPlugins: vi.fn(),
        refreshSyncPlugins: vi.fn(),
        runScheduledPlugin: vi.fn(),
        testCustomPlugin: vi.fn(),
        toggleBuiltinExtensionModule: vi.fn(),
        updatePlugin: vi.fn(),
        updateSyncPlugin: vi.fn(),
        uploadCustomPlugin: vi.fn(),
      },
      '@/lib/monitorOrganize': { formatTime: () => '' },
      '@/composables/useToast': { useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) },
      '@/composables/useConfirmDialog': { useConfirmDialog: () => ({ confirm: vi.fn() }) },
      '@/constants/permissions': {
        PLUGIN_READ: 'plugin:read',
        PLUGIN_WRITE: 'plugin:write',
        SYNC_READ: 'sync:read',
        TASK_READ: 'task:read',
      },
      '@/stores/auth': {
        useAuthStore: () => ({ permissions: ['task:read'] }),
      },
      '@/types/extensions': { PLUGIN_CATEGORIES: ['联动与工具'] },
    })

    const html = await renderToString(createSSRApp(Comp))
    expect(html).toContain('PT 下载与保种')
    expect(html).toContain('data-open="true"')
    expect(html).toContain('data-title="PT 下载与保种"')
    expect(html.match(/内测插件/g)).toHaveLength(2)
    expect(html).toContain('data-z="z-[85]"')
    expect(html).toContain('data-width="max-w-5xl"')
  })

  it('enforces z-[85]/z-[90] modal hierarchy, zero <Sheet>, zero secondary horizontal tabs, zero toast.warning and safe table overflow', () => {
    const pluginsSrc = fs.readFileSync(path.resolve(SRC_ROOT, 'components/business/settings/PluginsSection.vue'), 'utf8')
    const mainPanelSrc = fs.readFileSync(
      path.resolve(SRC_ROOT, 'components/business/settings/ptQb/PtQbModalPanel.vue'),
      'utf8',
    )
    const sourceSearchSrc = fs.readFileSync(
      path.resolve(SRC_ROOT, 'components/business/settings/ptQb/PtQbSourceAndSearchModal.vue'),
      'utf8',
    )
    const retireModalSrc = fs.readFileSync(
      path.resolve(SRC_ROOT, 'components/business/settings/ptQb/PtQbRetirePreviewModal.vue'),
      'utf8',
    )

    expect(pluginsSrc).toContain("z-class=\"z-[85]\"")
    expect(pluginsSrc).toContain("'pt_qb'")
    expect(sourceSearchSrc).toContain('z-class="z-[90]"')
    expect(retireModalSrc).toContain('z-class="z-[90]"')

    for (const src of [pluginsSrc, mainPanelSrc, sourceSearchSrc, retireModalSrc]) {
      expect(src).not.toMatch(/<Sheet\b/)
      expect(src).not.toMatch(/toast\.warning\s*\(/)
    }

    for (const src of [mainPanelSrc, sourceSearchSrc, retireModalSrc]) {
      // 严禁二级横向 Tab 套 Tab
      expect(src).not.toMatch(/role="tablist"|TabsList|TabsTrigger/)
      // 严禁同一容器 class 属性同时写 overflow-x-auto 与 overflow-hidden
      expect(src).not.toMatch(/class="[^"]*(?:overflow-x-auto[^"]*overflow-hidden|overflow-hidden[^"]*overflow-x-auto)[^"]*"/)
    }

    // 手工推种绝不透传裸下载链，仅传 source_id / guid_hash / query / category
    expect(sourceSearchSrc).not.toContain('download_url')
    expect(sourceSearchSrc).toContain('source_id: item.source_id')
    expect(sourceSearchSrc).toContain('guid_hash: item.guid_hash')
  })

  it('renders PtQbModalPanel three-layer flat layout and both nested z-[90] child modals cleanly', async () => {
    const apiMock = buildPtQbApiMock()
    const commonMocks = {
      '@tanstack/vue-query': {
        useQueryClient: () => ({ invalidateQueries: vi.fn() }),
      },
      '@/hooks/queries/extensions': {
        useBuiltinExtensionModulesQuery: () => ({
          data: ref([
            {
              module_key: 'pt_qb',
              name: 'PT 下载与保种',
              enabled: true,
              can_write: true,
            },
          ]),
        }),
      },
      '@/api/extensions': {
        toggleBuiltinExtensionModule: vi.fn().mockResolvedValue({ module_key: 'pt_qb', enabled: true }),
      },
      '@/components/ui/BaseModal.vue': StubBox,
      '@/components/ui/badge': { Badge: StubBox },
      '@/components/ui/button': { Button: StubBox },
      '@/components/ui/input': { Input: StubBox },
      '@/components/ui/toggle-switch': { ToggleSwitch: StubBox },
      '@/api/ptQbPlugin': apiMock,
      '@/composables/useToast': { useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) },
      '@/composables/useConfirmDialog': { useConfirmDialog: () => ({ confirm: vi.fn().mockResolvedValue(false) }) },
      '@/constants/permissions': { TASK_WRITE: 'task:write', TASK_RUN: 'task:run' },
      '@/stores/auth': { useAuthStore: () => ({ permissions: ['task:read', 'task:write', 'task:run'] }) },
    }

    const MainComp = loadSfc(
      path.resolve(SRC_ROOT, 'components/business/settings/ptQb/PtQbModalPanel.vue'),
      {
        ...commonMocks,
        './PtQbSourceAndSearchModal.vue': StubBox,
        './PtQbRetirePreviewModal.vue': StubBox,
      },
    )
    const mainHtml = await renderToString(createSSRApp(MainComp))
    expect(mainHtml).toContain('qBittorrent 实时状态与保种队列')
    expect(mainHtml).toContain('搜种推种')
    expect(mainHtml).toContain('立即轮询 RSS')
    expect(mainHtml).toContain('立即轮询 PT 追剧订阅')
    expect(mainHtml).toContain('站点源管理（RSS / Torznab）')
    expect(mainHtml).toContain('精简 PT 追剧订阅')
    expect(mainHtml).toContain('按类型分流（5 类目录与限速）')
    expect(mainHtml).toContain('画质优选与保号硬过滤')
    expect(mainHtml).toContain('同卷硬链保种入库、路径映射与达标自动退种')
    expect(mainHtml).toContain('退种预演（不实际退种）')
    expect(mainHtml).toContain('二期预留：保守刷流参数')

    const SourceSearchComp = loadSfc(
      path.resolve(SRC_ROOT, 'components/business/settings/ptQb/PtQbSourceAndSearchModal.vue'),
      commonMocks,
    )
    const sourceHtml = await renderToString(
      createSSRApp(SourceSearchComp, {
        open: true,
        mode: 'source',
        sources: [],
        promoMode: 'free_only',
        missingPromoPolicy: 'skip',
        canWrite: true,
        canRun: true,
      }),
    )
    expect(sourceHtml).toContain('data-z="z-[90]"')
    expect(sourceHtml).toContain('测试连通与预览前 5 条')

    const RetireComp = loadSfc(
      path.resolve(SRC_ROOT, 'components/business/settings/ptQb/PtQbRetirePreviewModal.vue'),
      commonMocks,
    )
    const retireHtml = await renderToString(
      createSSRApp(RetireComp, {
        open: true,
        canRun: true,
      }),
    )
    expect(retireHtml).toContain('data-z="z-[90]"')
    expect(retireHtml).toContain('达标退种预演与确认执行')
  })

  it('starts 8s torrent polling when open with qb.url and clears timer + aborts requests on unmount', async () => {
    vi.useFakeTimers()
    const mountedHooks: Array<() => void> = []
    const unmountHooks: Array<() => void> = []
    const capturedSignals: AbortSignal[] = []

    const fetchTorrentsSpy = vi.fn((_scope?: string, signal?: AbortSignal) => {
      if (signal) capturedSignals.push(signal)
      return Promise.resolve({
        items: [],
        server_state: { free_space_on_disk: 100 * 1024 ** 3, dl_info_speed: 0, up_info_speed: 0 },
      })
    })
    const apiMock = buildPtQbApiMock({
      fetchPtQbTorrents: fetchTorrentsSpy,
    })

    const MainComp = loadSfc(
      path.resolve(SRC_ROOT, 'components/business/settings/ptQb/PtQbModalPanel.vue'),
      {
        '@tanstack/vue-query': {
          useQueryClient: () => ({ invalidateQueries: vi.fn() }),
        },
        '@/hooks/queries/extensions': {
          useBuiltinExtensionModulesQuery: () => ({
            data: ref([
              {
                module_key: 'pt_qb',
                name: 'PT 下载与保种',
                enabled: true,
                can_write: true,
              },
            ]),
          }),
        },
        '@/api/extensions': {
          toggleBuiltinExtensionModule: vi.fn().mockResolvedValue({ module_key: 'pt_qb', enabled: true }),
        },
        '@/components/ui/badge': { Badge: StubBox },
        '@/components/ui/button': { Button: StubBox },
        '@/components/ui/input': { Input: StubBox },
        '@/components/ui/toggle-switch': { ToggleSwitch: StubBox },
        './PtQbSourceAndSearchModal.vue': StubBox,
        './PtQbRetirePreviewModal.vue': StubBox,
        '@/api/ptQbPlugin': apiMock,
        '@/composables/useToast': { useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) },
        '@/composables/useConfirmDialog': { useConfirmDialog: () => ({ confirm: vi.fn() }) },
        '@/constants/permissions': { TASK_WRITE: 'task:write', TASK_RUN: 'task:run' },
        '@/stores/auth': { useAuthStore: () => ({ permissions: ['task:read', 'task:write', 'task:run'] }) },
      },
      {
        onMounted: (fn: () => void) => {
          mountedHooks.push(fn)
        },
        onBeforeUnmount: (fn: () => void) => {
          unmountHooks.push(fn)
        },
      },
    )

    await renderToString(createSSRApp(MainComp))
    expect(mountedHooks.length).toBe(1)
    expect(unmountHooks.length).toBe(1)

    // 模拟挂载：拉取配置并启动 8s 轮询
    mountedHooks[0]()
    await Promise.resolve()
    await Promise.resolve()
    await Promise.resolve()

    expect(fetchTorrentsSpy).toHaveBeenCalledTimes(1)
    expect(vi.getTimerCount()).toBe(1)

    // 推进 8 秒触发下一次轮询
    await vi.advanceTimersByTimeAsync(8000)
    expect(fetchTorrentsSpy).toHaveBeenCalledTimes(2)

    // 模拟关闭弹窗卸载组件：定时器必须归零且在途 signal 被取消
    unmountHooks[0]()
    expect(vi.getTimerCount()).toBe(0)
    expect(capturedSignals[capturedSignals.length - 1]?.aborted).toBe(true)

    // 再推进 16 秒不再触发任何请求
    await vi.advanceTimersByTimeAsync(16000)
    expect(fetchTorrentsSpy).toHaveBeenCalledTimes(2)
  })

  it('guards polling and connection-error badge when pt_qb is muted, and supports inline enable without losing draft', async () => {
    vi.useFakeTimers()
    const mountedHooks: Array<() => void> = []
    const unmountHooks: Array<() => void> = []
    const capturedButtons: Array<{ text: string; disabled: boolean; onClick?: () => unknown }> = []
    const capturedInputs: Array<{ placeholder: string; onUpdate?: (v: string) => void }> = []

    const modulesData = ref([
      {
        module_key: 'pt_qb',
        name: 'PT 下载与保种',
        enabled: false,
        can_write: true,
      },
    ])
    const invalidateQueriesSpy = vi.fn()
    const toggleBuiltinSpy = vi.fn().mockResolvedValue({ module_key: 'pt_qb', enabled: true })
    const fetchTorrentsSpy = vi.fn().mockResolvedValue({
      items: [],
      server_state: { free_space_on_disk: 120 * 1024 ** 3, dl_info_speed: 0, up_info_speed: 0 },
    })
    const saveConfigSpy = vi.fn((draft: PtQbPluginConfig) => Promise.resolve(mergePtQbConfig(draft)))
    const apiMock = buildPtQbApiMock({
      fetchPtQbTorrents: fetchTorrentsSpy,
      savePtQbConfig: saveConfigSpy,
    })

    function extractText(nodes: unknown): string {
      if (!Array.isArray(nodes)) return ''
      return nodes
        .map((n: any) => {
          if (typeof n === 'string') return n
          if (typeof n?.children === 'string') return n.children
          if (Array.isArray(n?.children)) return extractText(n.children)
          return ''
        })
        .join('')
        .trim()
    }

    const CapturingButton = defineComponent({
      name: 'CapturingButton',
      inheritAttrs: false,
      props: ['disabled'],
      setup(props, { slots, attrs }) {
        return () => {
          const children = slots.default?.() || []
          const text = extractText(children)
          capturedButtons.push({
            text,
            disabled: Boolean(props.disabled),
            onClick: typeof attrs.onClick === 'function' ? (attrs.onClick as () => unknown) : undefined,
          })
          return h('button', { disabled: props.disabled }, children)
        }
      },
    })

    const CapturingInput = defineComponent({
      name: 'CapturingInput',
      inheritAttrs: false,
      props: ['modelValue', 'placeholder', 'disabled'],
      setup(props, { attrs }) {
        return () => {
          const onUpdate = attrs['onUpdate:modelValue']
          capturedInputs.push({
            placeholder: String(props.placeholder || ''),
            onUpdate: typeof onUpdate === 'function' ? (onUpdate as (v: string) => void) : undefined,
          })
          return h('input', { value: props.modelValue, placeholder: props.placeholder, disabled: props.disabled })
        }
      },
    })

    const MainComp = loadSfc(
      path.resolve(SRC_ROOT, 'components/business/settings/ptQb/PtQbModalPanel.vue'),
      {
        '@tanstack/vue-query': {
          useQueryClient: () => ({ invalidateQueries: invalidateQueriesSpy }),
        },
        '@/hooks/queries/extensions': {
          useBuiltinExtensionModulesQuery: () => ({ data: modulesData }),
        },
        '@/api/extensions': {
          toggleBuiltinExtensionModule: toggleBuiltinSpy,
        },
        '@/components/ui/badge': { Badge: StubBox },
        '@/components/ui/button': { Button: CapturingButton },
        '@/components/ui/input': { Input: CapturingInput },
        '@/components/ui/toggle-switch': { ToggleSwitch: StubBox },
        './PtQbSourceAndSearchModal.vue': StubBox,
        './PtQbRetirePreviewModal.vue': StubBox,
        '@/api/ptQbPlugin': apiMock,
        '@/composables/useToast': { useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) },
        '@/composables/useConfirmDialog': { useConfirmDialog: () => ({ confirm: vi.fn() }) },
        '@/constants/permissions': { TASK_WRITE: 'task:write', TASK_RUN: 'task:run' },
        '@/stores/auth': { useAuthStore: () => ({ permissions: ['task:read', 'task:write', 'task:run'] }) },
      },
      {
        onMounted: (fn: () => void) => {
          mountedHooks.push(fn)
        },
        onBeforeUnmount: (fn: () => void) => {
          unmountHooks.push(fn)
        },
      },
    )

    const mutedHtml = await renderToString(createSSRApp(MainComp))
    expect(mutedHtml).toContain('扩展已静音')
    expect(mutedHtml).toContain('立即启用扩展')
    expect(mutedHtml).toContain('启用并保存配置')
    expect(mutedHtml).not.toContain('连接异常')

    // 挂载并加载配置：静音态严禁触发 GET /pt-qb/torrents，且零 8s 定时器
    mountedHooks[0]()
    await Promise.resolve()
    await Promise.resolve()
    await Promise.resolve()
    await vi.advanceTimersByTimeAsync(16000)

    expect(fetchTorrentsSpy).toHaveBeenCalledTimes(0)
    expect(vi.getTimerCount()).toBe(0)

    // 确认依赖 require_enabled 的执行按钮在静音态已禁用
    const testQbBtn = capturedButtons.find((b) => b.text.includes('测试连接'))
    const searchBtn = capturedButtons.find((b) => b.text.includes('搜种推种'))
    expect(testQbBtn?.disabled).toBe(true)
    expect(searchBtn?.disabled).toBe(true)

    // 模拟用户在静音弹窗内直接填写新草稿地址
    const qbUrlInput = capturedInputs.find((i) => i.placeholder.includes(':8080'))
    expect(qbUrlInput?.onUpdate).toBeTypeOf('function')
    qbUrlInput?.onUpdate?.('http://draft-qb.example.test:8080')

    // 弹窗内点击「启用并保存配置」：先自动启用扩展，不丢未保存草稿，再保存并恢复 8s 轮询
    const saveBtn = capturedButtons.find((b) => b.text.includes('启用并保存配置'))
    expect(saveBtn?.disabled).toBe(false)
    await saveBtn?.onClick?.()
    await Promise.resolve()
    await Promise.resolve()

    expect(toggleBuiltinSpy).toHaveBeenCalledTimes(1)
    expect(toggleBuiltinSpy).toHaveBeenCalledWith('pt_qb', true)
    expect(invalidateQueriesSpy).toHaveBeenCalledWith({ queryKey: ['builtin-extension-modules'] })
    expect(saveConfigSpy).toHaveBeenCalledTimes(1)
    expect(saveConfigSpy.mock.calls[0][0].qb.url).toBe('http://draft-qb.example.test:8080')
    expect(fetchTorrentsSpy).toHaveBeenCalled()
    expect(vi.getTimerCount()).toBe(1)

    // 再推进 8 秒确认正常恢复 8s 定时轮询，卸载清零
    const callsBeforeTick = fetchTorrentsSpy.mock.calls.length
    await vi.advanceTimersByTimeAsync(8000)
    expect(fetchTorrentsSpy.mock.calls.length).toBeGreaterThan(callsBeforeTick)
    unmountHooks[0]()
    expect(vi.getTimerCount()).toBe(0)
  })

  it('preserves untouched persisted fields and brush_reserved while stripping read-only server helper keys', () => {
    const baseline: PtQbPluginConfig = createDefaultPtQbConfig()
    baseline.brush_reserved.max_daily_upload_gb = 888
    baseline.brush_reserved.max_concurrent_downloading = 4
    baseline.filter_policy.official_groups = ['MTeam', 'CustomGroup']
    baseline.qb.has_password = true
    baseline.last_rss_poll_at = 1710000000
    baseline.last_rss_summary = { pushed: 2, skipped: 5, errors: 0 }
    baseline.sources = [
      {
        id: 'src_01020304',
        name: '演示源',
        protocol: 'rss',
        url: '',
        rss_url: '***',
        api_key: '',
        url_masked: '***',
        has_rss_url: true,
        has_api_key: false,
        allow_lan: false,
        category_hint: 'auto',
        rss_auto_push: true,
        enabled: true,
      },
    ]
    baseline.subscriptions = [
      {
        id: 'sub_01020304',
        title: '三体',
        season: 1,
        tmdb_id: null,
        category: 'tv',
        min_tier: '4k_web',
        skip_hr: true,
        promo_mode: 'free_only',
        enabled: true,
        downloaded_episodes: ['S01E01', 'S01E02'],
      },
    ]

    const payload = buildPtQbConfigSavePayload(baseline, baseline) as Record<string, any>
    expect(payload.brush_reserved.max_daily_upload_gb).toBe(888)
    expect(payload.brush_reserved.max_concurrent_downloading).toBe(4)
    expect(payload.filter_policy.official_groups).toEqual(['MTeam', 'CustomGroup'])
    expect(payload.last_rss_poll_at).toBeUndefined()
    expect(payload.last_rss_summary).toBeUndefined()
    expect(payload.qb.has_password).toBeUndefined()
    expect(payload.sources[0].url_masked).toBeUndefined()
    expect(payload.sources[0].has_rss_url).toBeUndefined()
    expect(payload.sources[0].has_api_key).toBeUndefined()
    expect(payload.subscriptions[0].downloaded_episodes).toBeUndefined()
  })
})
