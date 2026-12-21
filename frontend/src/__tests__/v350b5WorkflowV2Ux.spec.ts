import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { afterEach, describe, expect, it, vi } from 'vitest'
import * as realVue from 'vue'
import { createSSRApp, defineComponent, h, nextTick, ref, ssrContextKey, type Component } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { renderer, root } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import { http } from '@/api/http'
import type { WorkflowPreset, WorkflowStep } from '@/api/workflows'
import { TASK_READ, TASK_RUN, TASK_WRITE } from '@/constants/permissions'
import WorkflowsPage from '@/pages/WorkflowsPage.vue'
import WorkflowActionPickerModal from '@/components/business/workflows/WorkflowActionPickerModal.vue'
import WorkflowCanvas from '@/components/business/workflows/WorkflowCanvas.vue'
import WorkflowStepModal from '@/components/business/workflows/WorkflowStepModal.vue'
import { WORKFLOW_CATEGORIES } from '@/components/business/workflows/workflowCatalogZh'

const SRC_ROOT = path.resolve(__dirname, '..')

const { auth, toast, confirmMock, routerPush, builtinModulesMock } = vi.hoisted(() => ({
  auth: { permissions: [] as string[] },
  toast: { info: vi.fn(), success: vi.fn(), error: vi.fn() },
  confirmMock: vi.fn().mockResolvedValue(true),
  routerPush: vi.fn(),
  builtinModulesMock: vi.fn(),
}))

vi.mock('@/api/http', () => ({
  http: { get: vi.fn(), patch: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn() },
}))
vi.mock('@/api/extensions', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/extensions')>()
  return {
    ...actual,
    fetchBuiltinExtensionModules: builtinModulesMock,
  }
})
vi.mock('@/stores/auth', () => ({ useAuthStore: () => auth }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast }) }))
vi.mock('@/composables/useConfirmDialog', () => ({ useConfirmDialog: () => ({ confirm: confirmMock }) }))
vi.mock('vue-router', async (importOriginal) => ({
  ...(await importOriginal<typeof import('vue-router')>()),
  useRouter: () => ({ push: routerPush, replace: vi.fn() }),
  useRoute: () => ({ path: '/workflows', query: {} }),
  onBeforeRouteLeave: vi.fn(),
}))

let app: ReturnType<typeof renderer.createApp> | undefined

async function settle() {
  await new Promise((resolve) => setImmediate(resolve))
  await nextTick()
}

async function mount(component: Component, props = {}) {
  app = renderer.createApp({ ...component, render: () => null }, props)
  app.provide(ssrContextKey, {})
  const vm = app.mount(root)
  await settle()
  const state = vm.$.setupState as Record<string, any>
  const html = async () => {
    const ctx: { teleports?: Record<string, string> } = {}
    const out = await renderToString(createSSRApp({ ...component, setup: () => state }, props), ctx)
    return out + Object.values(ctx.teleports ?? {}).join('')
  }
  return { state, html }
}

function loadSfc(sfcPath: string, mocks: Record<string, unknown>) {
  const source = fs.readFileSync(sfcPath, 'utf8')
  const { descriptor } = parse(source, { filename: sfcPath })
  const compiled = compileScript(descriptor, {
    id: path.basename(sfcPath, '.vue') + '_v350_b5',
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

const SIX_PRESETS: WorkflowPreset[] = [
  {
    preset_key: 'pt_auto_loop',
    name: 'PT 全自动下载入库退种闭环',
    description: '下载完成后整理本地文件，补齐资料并刷新媒体库，最后移除达标的做种任务。',
    enabled: true,
    trigger_type: 'event',
    trigger_config: { event_type: 'pt_download_done', cooldown_sec: 30 },
    steps: [
      { id: 'step_1', type: 'organize_run_task', name: '执行整理入库', enabled: true, on_error: 'abort', config: { source_filter: 'local', skip_post_actions: true } },
      { id: 'step_2', type: 'pt_safe_retire', name: 'PT 达标安全退种', enabled: true, on_error: 'continue', config: { preview_only: false, delete_files_if_hardlinked: false } },
    ],
  },
  {
    preset_key: 'sunday_space_slim',
    name: '每周日空间自动大瘦身',
    description: '每周日清理冷门副本与播放缓存，核验硬链接后清理达标种子的源文件，并生成脱敏备份。',
    enabled: true,
    trigger_type: 'cron',
    trigger_config: { cron: '0 4 * * 0', timezone: 'Asia/Shanghai' },
    steps: [
      { id: 'step_1', type: 'cas_replica_slim', name: '冷门秒传副本瘦身', enabled: true, on_error: 'abort', config: { cold_days: 30, preview_only: false } },
    ],
  },
  {
    preset_key: 'dawn_self_heal_patrol',
    name: '凌晨全库自愈巡检（仅异常告警）',
    description: '每天凌晨清理本系统生成的失效快捷文件，补齐编码信息并巡检，仅在发现问题时通知。',
    enabled: true,
    trigger_type: 'cron',
    trigger_config: { cron: '20 3 * * *', timezone: 'Asia/Shanghai' },
    steps: [
      { id: 'step_1', type: 'deadlink_review_clean', name: '疑似死链复核与清理', enabled: true, on_error: 'abort', config: { clean_mode: 'clean_owned' } },
    ],
  },
  {
    preset_key: 'risk_freeze_self_rescue',
    name: '账号风控冻结自救',
    description: '账号进入风控冷却期后清理子号冷门缓存，尝试补片并发送提醒。',
    enabled: true,
    trigger_type: 'event',
    trigger_config: { event_type: 'risk_freeze', cooldown_sec: 120 },
    steps: [
      { id: 'step_1', type: 'sub_cache_slim', name: '子号播放缓存瘦身', enabled: true, on_error: 'continue', config: {} },
    ],
  },
  {
    preset_key: 'offline_auto_ingest',
    name: '网盘离线全自动入库',
    description: '网盘离线下载完成后整理入库，生成影音快捷文件，补齐资料并刷新媒体库。',
    enabled: true,
    trigger_type: 'event',
    trigger_config: { event_type: 'offline_done', cooldown_sec: 45 },
    steps: [
      { id: 'step_1', type: 'organize_run_task', name: '执行整理入库', enabled: true, on_error: 'abort', config: { source_filter: 'offline', skip_post_actions: true } },
    ],
  },
  {
    preset_key: 'dual_source_drama_fill',
    name: '网盘与 PT 双源追剧补位联动',
    description: '每六小时执行网盘追剧，按片名搜索并推送新集，生成影音快捷文件后刷新媒体库。',
    enabled: true,
    trigger_type: 'cron',
    trigger_config: { cron: '35 */6 * * *', timezone: 'Asia/Shanghai' },
    steps: [
      { id: 'step_1', type: 'drama_run_task', name: '执行追剧任务', enabled: true, on_error: 'abort', config: { skip_post_process: true } },
    ],
  },
]

afterEach(() => {
  app?.unmount()
  app = undefined
  auth.permissions = []
  vi.useRealTimers()
  vi.resetAllMocks()
  confirmMock.mockResolvedValue(true)
})

describe('v3.5.0-beta.5 工作流 V2 前端体验与 OpenList Pro 卡片验收', () => {
  it('1. 新建工作流默认展示 6 套一键中文剧本画廊，支持一键创建与载入画布微调', async () => {
    auth.permissions = [TASK_READ, TASK_WRITE, TASK_RUN]
    const createdFlow = {
      id: 101,
      name: SIX_PRESETS[0].name,
      description: SIX_PRESETS[0].description,
      enabled: true,
      trigger_type: 'event',
      trigger_config: { event_type: 'pt_download_done', cooldown_sec: 30 },
      steps: SIX_PRESETS[0].steps,
    }
    vi.mocked(http.get)
      .mockResolvedValueOnce({ data: { items: [], presets: SIX_PRESETS } })
      .mockResolvedValueOnce({ data: { items: [createdFlow], presets: SIX_PRESETS } })
      .mockResolvedValueOnce({ data: [] })
    vi.mocked(http.post).mockResolvedValueOnce({ data: createdFlow })

    const { state, html } = await mount(WorkflowsPage)
    expect(state.showGallery).toBe(true)
    const galleryHtml = await html()
    for (const preset of SIX_PRESETS) {
      expect(galleryHtml).toContain(preset.name)
    }
    expect(galleryHtml).toContain('一键创建并启用')
    expect(galleryHtml).toContain('载入画布微调')
    expect(galleryHtml).toContain('从空白画布自由搭建')
    // FW-010: the gallery is already open for an empty collection.
    expect(galleryHtml).not.toContain('新建工作流')

    // 载入画布微调 -> 写入草稿且 dirty === true
    state.loadPresetIntoCanvas(SIX_PRESETS[1])
    expect(state.showGallery).toBe(false)
    expect(state.draft.name).toBe('每周日空间自动大瘦身')
    expect(state.draft.steps).toHaveLength(1)
    expect(state.dirty).toBe(true)
    expect(await html()).toContain('新建工作流')

    // 一键创建并启用 -> 调用 POST /workflows/from-preset
    await state.persist(SIX_PRESETS[0])
    expect(http.post).toHaveBeenCalledWith('/workflows/from-preset', {
      preset_key: 'pt_auto_loop',
      enabled: true,
    })
    expect(state.selectedId).toBe(101)
    expect(state.showGallery).toBe(false)
  })

  it('2. 居中毛玻璃 5 大类双栏动作选择器：静态 z-[85]、无 Sheet/Tablist、每类 2..5 张共 18 动作与中文搜索', async () => {
    const pickerSrc = fs.readFileSync(
      path.resolve(SRC_ROOT, 'components/business/workflows/WorkflowActionPickerModal.vue'),
      'utf8',
    )
    expect(pickerSrc).toContain('z-class="z-[85]"')
    expect(pickerSrc).not.toMatch(/<Sheet\b/)
    expect(pickerSrc).not.toMatch(/role="tablist"|TabsList|TabsTrigger/)

    const { state } = await mount(WorkflowActionPickerModal, { open: true, ptPluginEnabled: true })
    expect(WORKFLOW_CATEGORIES).toHaveLength(5)
    let total = 0
    for (const cat of WORKFLOW_CATEGORIES) {
      state.activeCategory = cat.id
      await settle()
      const count = state.displayedActions.length
      expect(count).toBeGreaterThanOrEqual(2)
      expect(count).toBeLessThanOrEqual(5)
      total += count
    }
    expect(total).toBe(18)

    state.searchQuery = '死链'
    await settle()
    expect(state.displayedActions.map((a: any) => a.type)).toEqual(['deadlink_review_clean'])

    state.searchQuery = '瘦身'
    await settle()
    expect(state.displayedActions.map((a: any) => a.type)).toEqual(['cas_replica_slim', 'sub_cache_slim'])
  })

  it('3. PT 未启用时 2 张 PT 动作卡灰显禁用并渲染前往开启扩展引导，其余 16 张正常可选', async () => {
    builtinModulesMock.mockResolvedValue([
      { module_key: 'pt_qb', name: 'PT 下载与保种', enabled: false },
    ])
    const onSelect = vi.fn()
    const { state, html } = await mount(WorkflowActionPickerModal, { open: true, onSelect })
    expect(builtinModulesMock).toHaveBeenCalledTimes(1)
    expect(state.resolvedPtEnabled).toBe(false)

    // 追剧与下载分类包含 2 张 PT 卡 + 1 张普通追剧卡
    state.activeCategory = 'drama_download'
    await settle()
    const pickerHtml = await html()
    expect(pickerHtml).toContain('需先在插件扩展中开启 PT 下载与保种扩展')
    expect(pickerHtml).toContain('前往开启扩展')
    expect(pickerHtml).toContain('/settings?section=plugins&amp;builtin=pt_qb')

    let disabledCount = 0
    let enabledCount = 0
    for (const cat of WORKFLOW_CATEGORIES) {
      state.activeCategory = cat.id
      await settle()
      for (const action of state.displayedActions) {
        if (state.isActionDisabled(action)) {
          disabledCount += 1
          state.handleSelect(action)
        } else {
          enabledCount += 1
        }
      }
    }
    expect(disabledCount).toBe(2)
    expect(enabledCount).toBe(16)
    expect(onSelect).not.toHaveBeenCalled()

    // 点击可用动作卡正常触发 select
    state.activeCategory = 'patrol_ops'
    await settle()
    state.handleSelect(state.displayedActions[0])
    expect(onSelect).toHaveBeenCalledWith('library_health_scan')
  })

  it.each(['failed', 'skipped', 'partial', 'success'] as const)(
    '4. 竖向步骤流参数胶囊、z-[90] 折叠弹窗、单步试跑严格推导 %s 状态与卸载清零',
    async (serverStatus) => {
      vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
      const step: WorkflowStep = {
        id: 'step_1',
        type: 'cas_replica_slim',
        name: '冷门秒传副本瘦身',
        enabled: true,
        on_error: 'abort',
        config: { cold_days: 30, preview_only: true, max_space_gb: 0, account_ids: null },
      }
      const stepModalSrc = fs.readFileSync(
        path.resolve(SRC_ROOT, 'components/business/workflows/WorkflowStepModal.vue'),
        'utf8',
      )
      expect(stepModalSrc).toContain('z-class="z-[90]"')
      expect(stepModalSrc).toContain('<details')
      expect(stepModalSrc).toContain('更多高级选项')

      // 校验通知弹窗零英文变量且支持点击插入中文动态标签
      const notifyStep: WorkflowStep = {
        id: 'step_notify',
        type: 'notify_dispatch',
        name: '发送消息通知',
        enabled: true,
        on_error: 'continue',
        config: { title: '{工作流名称}', content: '完成：', channels: null, event_category: 'system' },
      }
      const notifyMount = await mount(WorkflowStepModal, { step: notifyStep, stepId: notifyStep.id })
      const notifyHtml = await notifyMount.html()
      expect(notifyHtml).toContain('新增文件数')
      expect(notifyHtml).toContain('释放空间')
      expect(notifyHtml).not.toContain('{new_files}')
      notifyMount.state.insertNotifyToken('{释放空间MB}')
      expect(notifyMount.state.cfg.content).toBe('完成：{释放空间MB}')
      app?.unmount()
      app = undefined

      // 校验步骤卡核心参数中文胶囊 + 450ms 单步试跑轮询与终态严格推导
      vi.mocked(http.post).mockResolvedValueOnce({
        data: { ok: true, job_id: 'wf-trial-1-99', status: 'running' },
      })
      vi.mocked(http.get).mockResolvedValueOnce({
        data: {
          job_id: 'wf-trial-1-99',
          status: serverStatus,
          duration_ms: 88,
          summary: `服务端返回 ${serverStatus}`,
          error_message: serverStatus === 'failed' ? '模拟失败原因' : null,
          metrics: {},
        },
      })

      const { state, html } = await mount(WorkflowCanvas, {
        flow: { name: '测试流', enabled: true, trigger_type: 'manual', trigger_config: {}, steps: [step] },
        results: [],
        locked: false,
        canRun: true,
      })
      const initialHtml = await html()
      expect(initialHtml).toContain('超过 30 天未播')
      expect(initialHtml).toContain('仅预演不删盘')
      expect(initialHtml).toContain('一键试跑')

      await state.startStepTrial(step)
      expect(http.post).toHaveBeenCalledWith('/workflows/trial-step', { step })
      expect(vi.getTimerCount()).toBe(1)

      await vi.advanceTimersByTimeAsync(449)
      expect(http.get).not.toHaveBeenCalled()
      await vi.advanceTimersByTimeAsync(1)
      expect(http.get).toHaveBeenCalledWith(
        '/workflows/trial-step/wf-trial-1-99',
        expect.objectContaining({ signal: expect.any(AbortSignal) }),
      )

      const doneHtml = await html()
      const expectedBadge = {
        failed: '试跑 · 失败',
        skipped: '试跑 · 已跳过',
        partial: '试跑 · 部分成功',
        success: '试跑 · 成功',
      }[serverStatus]
      expect(doneHtml).toContain(expectedBadge)
      expect(doneHtml).toContain('88 ms')
      expect(vi.getTimerCount()).toBe(0)

      // 再次启动运行中试跑并卸载，验证定时器归零且 AbortSignal 中止
      vi.mocked(http.post).mockResolvedValueOnce({
        data: { ok: true, job_id: 'wf-trial-1-100', status: 'running' },
      })
      vi.mocked(http.get).mockImplementationOnce(() => new Promise(() => {}))
      await state.startStepTrial(step)
      await vi.advanceTimersByTimeAsync(450)
      const inFlightSignal = vi.mocked(http.get).mock.calls.at(-1)?.[1]?.signal
      app?.unmount()
      app = undefined
      expect(inFlightSignal?.aborted).toBe(true)
      expect(vi.getTimerCount()).toBe(0)
    },
  )

  it('5. 任务 B：PluginsSection 显示三项 Pro 扩展，未授权禁开且旧链接打开 Pro 配置', async () => {
    const sfcPath = path.resolve(SRC_ROOT, 'components/business/settings/PluginsSection.vue')
    const capturedSwitches: Array<{ modelValue: boolean; disabled: boolean }> = []
    const StubSwitch = defineComponent({
      name: 'StubSwitch',
      props: ['modelValue', 'disabled', 'title'],
      setup(props) {
        return () => {
          capturedSwitches.push({
            modelValue: Boolean(props.modelValue),
            disabled: Boolean(props.disabled),
          })
          return h('button', {
            role: 'switch',
            'data-checked': String(Boolean(props.modelValue)),
            'data-disabled': String(Boolean(props.disabled)),
          })
        }
      },
    })
    const StubBox = defineComponent({
      name: 'StubBox',
      props: ['open', 'title', 'zClass', 'width'],
      setup(props, { slots }) {
        return () =>
          h(
            'div',
            { 'data-open': String(props.open ?? ''), 'data-title': String(props.title ?? '') },
            [slots.default?.(), slots.footer?.()],
          )
      },
    })

    const Comp = loadSfc(sfcPath, {
      '@/components/business/settings/system/OpenListSection.vue': StubBox,
      'vue-router': {
        useRoute: () => ({ path: '/settings', query: { section: 'plugins', builtin: 'openlist_bridge' } }),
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
      '@/components/ui/toggle-switch': { ToggleSwitch: StubSwitch },
      '@/components/business/settings/PluginHubMarketAndAI.vue': StubBox,
      '@/hooks/queries/extensions': {
        usePluginsQuery: () => ({ data: ref([]), isLoading: ref(false) }),
        useSyncPluginsQuery: () => ({ data: ref([]), isLoading: ref(false) }),
        useBuiltinExtensionModulesQuery: () => ({
          data: ref([
            {
              module_key: 'openlist_bridge',
              name: 'OpenList 跨盘同步连接',
              description: '仅用于跨盘同步与播放回退。',
              category: '跨盘与挂载',
              enabled: true,
              pro_required: false,
              licensed: true,
              explicit: false,
              inferred_enabled: false,
              can_write: true,
              action_label: '配置连接',
              modal_width: 'max-w-2xl',
            },
            ...[
              { module_key: 'pt_qb', name: 'PT 下载与保种' },
              { module_key: 'edge_gateway', name: '外部 302 边缘网关' },
            ].map((mod) => ({
              ...mod, enabled: false, pro_required: true, licensed: false, can_write: true,
            })),
            {
              module_key: 'openlist_drive',
              name: 'OpenList 海外与边缘网盘（Pro）',
              description: '通过外部服务挂载海外网盘与边缘存储。',
              category: '跨盘与挂载',
              enabled: false,
              pro_required: true,
              licensed: false,
              explicit: false,
              inferred_enabled: false,
              can_write: true,
              action_label: '管理说明',
              modal_width: 'max-w-2xl',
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
        useAuthStore: () => ({ permissions: ['task:read', 'sync:read'] }),
      },
      '@/types/extensions': { PLUGIN_CATEGORIES: ['联动与工具'] },
    })

    const html = await renderToString(createSSRApp(Comp))
    // 已启用的同步模块不计入插件数量
    expect(html).toContain('已启用 0 / 3')
    expect(html).toContain('PT 下载与保种')
    expect(html).toContain('外部 302 边缘网关')
    expect(html).toContain('OpenList 海外与边缘网盘')
    expect(html).not.toContain('OpenList 海外与边缘网盘（Pro）')
    expect(html).toContain('#E5B869')
    expect(html).toMatch(/>\s*Pro\s*</)
    expect(html).toContain('该能力为 Pro 专享，请先激活授权')
    expect(html).toContain('管理与兜底配置')
    expect(html).toContain('原生 302 失败时的只读播放兜底回退')
    expect(html).not.toContain('跨盘同步与播放回退连接')
    expect(html).not.toContain('OpenList 跨盘同步连接')
    expect(html).not.toContain('启用同步连接')
    expect(capturedSwitches).toEqual(Array(3).fill({ modelValue: false, disabled: true }))
    expect(html).toContain('data-open="true" data-title="OpenList 海外与边缘网盘与播放兜底"')
    expect(html).toContain('前往网盘账号管理')
    expect(html).toContain('mode="pro_fallback"')
  })
})
