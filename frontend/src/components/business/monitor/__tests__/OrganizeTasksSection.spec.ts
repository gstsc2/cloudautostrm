import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import * as realVue from 'vue'
import { createSSRApp, defineComponent, h, nextTick, ref } from 'vue'
import { renderToString } from 'vue/server-renderer'

import * as realMonitorTypes from '@/types/monitorOrganize'
import * as realMonitorLib from '@/lib/monitorOrganize'
import * as realWashLinkage from '@/lib/washLinkage'
import type { MonitorSourceItem, OrganizeTaskItem } from '@/types/monitorOrganize'

function loadCompiledSfc(
  sfcPath: string,
  mocks: Record<string, unknown>,
  lifecycle: { mounted: Array<() => unknown>; unmounted: Array<() => unknown> },
) {
  const source = fs.readFileSync(sfcPath, 'utf8')
  const { descriptor } = parse(source, { filename: sfcPath })
  const compiled = compileScript(descriptor, {
    id: 'organize-tasks-section-test',
    inlineTemplate: true,
    templateOptions: {
      compilerOptions: {
        isCustomElement: () => false,
      },
    },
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
    onBeforeUnmount: (fn: () => unknown) => {
      lifecycle.unmounted.push(fn)
    },
  }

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
    if (id === 'vue') return vueMock
    if (id === 'lucide-vue-next') return iconProxy
    if (id in mocks) return mocks[id]
    throw new Error(`Unmocked import in OrganizeTasksSection test: ${id}`)
  }

  const mod: { exports: any } = { exports: {} }
  const fn = new Function('require', 'exports', 'module', outputText)
  fn(customRequire, mod.exports, mod)
  return mod.exports.default
}

function walkVNodes(node: unknown, visitor: (vnode: any) => void) {
  if (!node || typeof node !== 'object') return
  const v = node as any
  visitor(v)
  if (Array.isArray(v.children)) {
    for (const child of v.children) walkVNodes(child, visitor)
  } else if (v.children && typeof v.children === 'object' && typeof v.children.default === 'function') {
    walkVNodes(v.children.default(), visitor)
  }
  if (v.component?.subTree) {
    walkVNodes(v.component.subTree, visitor)
  }
  if (Array.isArray(node)) {
    for (const item of node) walkVNodes(item, visitor)
  }
}

function extractText(n: unknown): string {
  if (typeof n === 'string' || typeof n === 'number') return String(n)
  if (Array.isArray(n)) return n.map(extractText).join('')
  if (n && typeof n === 'object') {
    const obj = n as any
    if (typeof obj.children === 'string') return obj.children
    if (Array.isArray(obj.children)) return obj.children.map(extractText).join('')
    if (obj.children && typeof obj.children.default === 'function') {
      return extractText(obj.children.default())
    }
  }
  return ''
}

function collectButtons(vnodeTree: unknown): Array<{ text: string; title: string; onClick: () => unknown }> {
  const buttons: Array<{ text: string; title: string; onClick: () => unknown }> = []
  walkVNodes(vnodeTree, (v) => {
    const onClick = v?.props?.onClick
    if (typeof onClick === 'function') {
      buttons.push({
        text: extractText(v).replace(/\s+/g, ' ').trim(),
        title: String(v?.props?.title || ''),
        onClick,
      })
    }
  })
  return buttons
}

function makeSource(id: number): MonitorSourceItem {
  return {
    id,
    name: `监控源-${id}`,
    source_type: 'account',
    account_name: '115主号',
    dir_path: `/待整理/目录${id}`,
    recursive: true,
    poll_seconds: 600,
    monitor_mode: 'auto',
    settle_scans: 0,
    enabled: true,
  } as MonitorSourceItem
}

function makeTask(id: number, mode: 'apply' | 'dry_run'): OrganizeTaskItem {
  return {
    id,
    name: `整理目录-${id}`,
    source_id: id,
    target_root: `/媒体库/目录${id}`,
    mode,
    conflict_policy: 'skip',
    action_type: 'move',
    media_type: 'tv',
    dir_layout: 'tmdb',
    clean_empty_dirs: false,
    dedupe_policy: 'skip',
    move_sidecars: true,
    post_actions: ['strm'],
    no_new_dirs: false,
    use_tmdb: true,
    max_works_per_run: 0,
    ai_enabled: false,
    period_tag: false,
    tmdb_season_skip_unmatched: false,
    enabled: true,
    last_run_at: '2026-12-10T08:00:00Z',
  } as OrganizeTaskItem
}

const SFC_PATH = path.resolve(__dirname, '..', 'OrganizeTasksSection.vue')

describe('OrganizeTasksSection (v2.63.0 WP-2.1)', () => {
  const mockFetchTasks = vi.fn()
  const mockFetchSources = vi.fn()
  const mockFetchEpisodeMode = vi.fn()
  const mockFetchRedundantSettings = vi.fn()
  const mockFetchDramaQualityPolicy = vi.fn()
  const licenseStatus = ref({ effective_policy: { allow_smart_wash: false } })
  const mountedHooks: Array<() => unknown> = []
  const unmountedHooks: Array<() => unknown> = []
  const originalWindow = (globalThis as any).window

  function setupComponent() {
    const comp = loadCompiledSfc(
      SFC_PATH,
      {
        'vue-router': { useRouter: () => ({ push: vi.fn(), replace: vi.fn() }) },
        '@/lib/useModalLeaveGuard': { useModalLeaveGuard: vi.fn() },
        '@/api/organizeHub': { browseStorageDir: vi.fn(), fetchStorageSources: vi.fn() },
        '@/api/tmdb': { fetchTMDBConfig: vi.fn().mockResolvedValue({}) },
        '@/api/monitorOrganize': {
          applyOrganizeTask: vi.fn(),
          cloneOrganizeTask: vi.fn(),
          createMonitorSource: vi.fn(),
          createOrganizeTask: vi.fn(),
          deleteMonitorSource: vi.fn(),
          deleteOrganizeTask: vi.fn(),
          fetchEpisodeMode: mockFetchEpisodeMode,
          fetchMonitorSources: mockFetchSources,
          fetchOrganizeTasks: mockFetchTasks,
          planOrganizeTask: vi.fn(),
          scanMonitorSource: vi.fn(),
          updateMonitorSource: vi.fn(),
          updateOrganizeTask: vi.fn(),
        },
        '@/api/opsCenter': { fetchRedundantSettings: mockFetchRedundantSettings },
        '@/api/systemSettings': { fetchDramaQualityPolicy: mockFetchDramaQualityPolicy },
        '@/components/ui/button': {
          Button: defineComponent({
            props: { variant: String, size: String, disabled: Boolean, title: String },
            emits: ['click'],
            render() {
              return h(
                'button',
                {
                  type: 'button',
                  title: this.title,
                  disabled: this.disabled,
                  onClick: (e: unknown) => this.$emit('click', e),
                },
                this.$slots.default?.(),
              )
            },
          }),
        },
        '@/components/ui/input': {
          Input: defineComponent({
            props: { modelValue: String, placeholder: String },
            render() {
              return h('input', { value: this.modelValue, placeholder: this.placeholder })
            },
          }),
        },
        '@/components/ui/skeleton': {
          Skeleton: defineComponent({
            render() {
              return h('div', { class: 'skeleton-stub' })
            },
          }),
        },
        '@/components/ui/toggle-switch': {
          ToggleSwitch: defineComponent({
            props: { modelValue: Boolean, disabled: Boolean },
            render() {
              return h('button', { type: 'button', role: 'switch', 'aria-checked': String(Boolean(this.modelValue)) })
            },
          }),
        },
        '@/components/ui/BaseModal.vue': defineComponent({
          name: 'BaseModalStub',
          props: { open: Boolean, title: String, subtitle: String },
          render() {
            if (!this.open) return null
            return h('div', { class: 'base-modal-stub', role: 'dialog' }, [
              this.title ? h('h4', this.title) : null,
              this.$slots.default?.(),
              this.$slots.footer?.(),
            ])
          },
        }),
        '@/composables/useConfirmDialog': { useConfirmDialog: () => ({ confirm: vi.fn().mockResolvedValue(true) }) },
        '@/composables/useLicensePolicy': { useLicensePolicy: () => ({ status: licenseStatus, isPro: ref(false) }) },
        '@/components/ui/pro-badge/ProFeatureBadge.vue': defineComponent(() => () => h('a', 'Pro')),
        '@/composables/useToast': {
          useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }),
        },
        '@/hooks/queries/extensions': { useDriveAccountsQuery: () => ({ data: ref([]) }) },
        '@/hooks/queries/settings': { useNamingCenterAdvancedQuery: () => ({ data: ref(null) }) },
        '@/constants/permissions': {
          DRIVE_ACCOUNT_READ: 'drive:read',
          TASK_READ: 'task:read',
          TASK_RUN: 'task:run',
          TASK_WRITE: 'task:write',
        },
        '@/lib/capacity': { formatBytes: (n: number) => `${n} B` },
        '@/lib/driveAuth': { extractErrorMessage: (_e: unknown, fallback: string) => fallback },
        '@/lib/monitorOrganize': realMonitorLib,
        '@/lib/washLinkage': realWashLinkage,
        '@/stores/auth': {
          useAuthStore: () => ({ permissions: ['drive:read', 'task:read', 'task:run', 'task:write'] }),
        },
        '@/types/monitorOrganize': realMonitorTypes,
        './MonitorModal.vue': defineComponent({
          name: 'MonitorModalStub',
          render() {
            return h('div', { class: 'monitor-modal-stub' })
          },
        }),
        './OrganizeRunDrawer.vue': defineComponent({
          name: 'OrganizeRunDrawerStub',
          render() {
            return h('div', { class: 'run-drawer-stub' })
          },
        }),
      },
      { mounted: mountedHooks, unmounted: unmountedHooks },
    )
    const renderFn = comp.setup({}, { expose: () => {}, emit: () => {}, attrs: {}, slots: {} })
    return {
      renderFn,
      renderHtml: async () => {
        const app = createSSRApp(defineComponent({ render: () => renderFn({}, []) }))
        app.component(
          'router-link',
          defineComponent({
            props: { to: [String, Object] },
            render() {
              return h('a', { href: String(this.to || '#') }, this.$slots.default?.())
            },
          }),
        )
        return renderToString(app)
      },
    }
  }

  beforeEach(() => {
    licenseStatus.value.effective_policy.allow_smart_wash = false
    mountedHooks.length = 0
    unmountedHooks.length = 0
    ;(globalThis as any).window = {
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }
    mockFetchSources.mockReset().mockResolvedValue([1, 2, 3, 4, 5].map(makeSource))
    mockFetchTasks.mockReset().mockResolvedValue([
      makeTask(1, 'apply'),
      makeTask(2, 'dry_run'),
      makeTask(3, 'apply'),
      makeTask(4, 'dry_run'),
      makeTask(5, 'dry_run'),
    ])
    mockFetchEpisodeMode.mockReset().mockResolvedValue({ mode: 'standard' })
    mockFetchRedundantSettings.mockReset().mockResolvedValue({ accounts: [] })
    mockFetchDramaQualityPolicy.mockReset().mockResolvedValue({ enabled: false, scope: 'all', profiles: {} })
  })

  afterEach(() => {
    if (originalWindow === undefined) {
      delete (globalThis as any).window
    } else {
      ;(globalThis as any).window = originalWindow
    }
    vi.restoreAllMocks()
  })

  it('expands first row (idx < 3) on 3-col items-start grid, removes mode filter, renders 试运行 & always-visible 执行 buttons, and toggles expand/collapse all', async () => {
    const { renderFn, renderHtml } = setupComponent()
    expect(mountedHooks.length).toBeGreaterThan(0)
    await mountedHooks[0]()
    await nextTick()

    const initialHtml = await renderHtml()
    expect(initialHtml).toContain('智能洗版设置已保留')
    licenseStatus.value.effective_policy.allow_smart_wash = true
    await nextTick()
    expect(await renderHtml()).not.toContain('智能洗版设置已保留')
    // 1. 3-column grid uses items-start so collapsed cards do not leave vertical blank holes
    expect(initialHtml).toContain('grid items-start gap-3.5 sm:grid-cols-2 xl:grid-cols-3')
    // 1b. v3.2.0: 模式筛选下拉已移除
    expect(initialHtml).not.toContain('全部模式')

    // 2. First 3 cards (idx < 3) expanded by default; cards 4 & 5 collapsed
    const countExpandedDetails = (html: string) => (html.match(/整理动作/g) || []).length
    expect(countExpandedDetails(initialHtml)).toBe(3)
    expect(initialHtml).toContain('全部展开')

    // 3. v3.2.0: 所有卡片左侧均常驻 [编辑] [试运行] [执行]（不再按 row.mode 隐藏执行按钮）
    let buttons = collectButtons(renderFn({}, []))
    expect(buttons.filter((b) => b.text === '试运行')).toHaveLength(5)
    expect(buttons.filter((b) => b.text === '执行')).toHaveLength(5)

    // 3b. 点击「执行」弹出居中 BaseModal 确认框，提供「立即执行」与「改为先试运行」
    const firstApplyBtn = buttons.find((b) => b.text === '执行')
    expect(firstApplyBtn).toBeDefined()
    firstApplyBtn!.onClick()
    await nextTick()
    const modalHtml = await renderHtml()
    expect(modalHtml).toContain('确认立即执行整理？')
    expect(modalHtml).toContain('立即执行')
    expect(modalHtml).toContain('改为先试运行')

    // 4. Click 「全部展开」 -> all 5 cards expanded, button flips to 「全部收起」
    const expandAllBtn = buttons.find((b) => b.text.includes('全部展开'))
    expect(expandAllBtn).toBeDefined()
    expandAllBtn!.onClick()
    await nextTick()

    const expandedAllHtml = await renderHtml()
    expect(countExpandedDetails(expandedAllHtml)).toBe(5)
    expect(expandedAllHtml).toContain('全部收起')

    // 5. Click 「全部收起」 -> all 5 cards collapsed (0 expanded details), button flips back to 「全部展开」
    buttons = collectButtons(renderFn({}, []))
    const collapseAllBtn = buttons.find((b) => b.text.includes('全部收起'))
    expect(collapseAllBtn).toBeDefined()
    collapseAllBtn!.onClick()
    await nextTick()

    const collapsedAllHtml = await renderHtml()
    expect(countExpandedDetails(collapsedAllHtml)).toBe(0)
    expect(collapsedAllHtml).toContain('全部展开')

    // 6. Click single card expand button -> exactly 1 card expanded
    buttons = collectButtons(renderFn({}, []))
    const singleExpandBtn = buttons.find((b) => b.title === '展开详情')
    expect(singleExpandBtn).toBeDefined()
    singleExpandBtn!.onClick()
    await nextTick()

    const singleExpandedHtml = await renderHtml()
    expect(countExpandedDetails(singleExpandedHtml)).toBe(1)

    unmountedHooks.forEach((fn) => fn())
  })
})
