import { readFileSync } from 'node:fs'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { compile, effectScope, h, nextTick, provide, ref, ssrContextKey, type Component } from 'vue'
import { compileScript, parse } from 'vue/compiler-sfc'
import { ElementNode, renderer, root } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import { hasAnyDirtySettings, useSettingsDirtyGuard } from '@/composables/useSettingsDirtyGuard'
import { useToast } from '@/composables/useToast'
import Transfer from '@/components/business/settings/system/TransferAndRenameSection.vue'
import Quality from '@/components/business/settings/system/DramaQualityPolicyPanel.vue'
import Workspace from '@/components/business/agent/AgentWorkspace.vue'
import AgentSettings from '@/components/business/agent/AgentSettingsPanel.vue'
import Subscription from '@/components/business/subscriptions/CreateSubscriptionModal.vue'
import Naming from '@/components/business/drama/createTask/TmdbAndNamingSection.vue'
import { CREATE_TASK_FORM_KEY, useCreateTaskForm } from '@/components/business/drama/createTask/useCreateTaskForm'

const confirm = vi.fn()
const tmdb = ref<{ guessit_tmdb_movie_rename_template: string; append_folder_tmdb_id?: boolean }>()
const fetchSettings = vi.fn(async () => ({ available: true, enabled: true, max_tool_steps: 8 }))
const saveQuality = vi.fn(async data => data)
const createKeywordSub = vi.fn()
vi.mock('@/api/http', () => ({ http: { get: vi.fn(async () => ({ data: {} })) } }))
vi.mock('@/api/aiAgent', () => ({
  fetchAgentSettings: () => fetchSettings(),
  fetchWecomAgentConfig: async () => null,
  fetchAgentTools: async () => ({ items: [{ name: 'a' }, { name: 'b' }] }),
  fetchAgentSessions: async () => ({ items: [] }),
}))
vi.mock('@/api/opsCenter', () => ({ createKeywordSub: (data: unknown) => createKeywordSub(data) }))
vi.mock('@/api/systemSettings', () => ({
  fetchDramaQualityPolicy: async () => ({
    profiles: { tv: { wait_cutoff_time: '19:30' }, movie: {}, anime: {}, variety: {} },
    defaults: { upgrade_min_bytes_mb: {}, max_file_size_gb: {} },
  }),
  updateDramaQualityPolicy: (data: unknown) => saveQuality(data),
}))
vi.mock('@/api/monitorOrganize', () => ({
  fetchEpisodeMode: async () => ({ extra_keywords: ['原词'] }),
  fetchNamingCenterAdvanced: async () => ({ naming_style_preset: 'custom' }),
  fetchOrganizeTasks: async () => [],
  updateNamingCenterAdvanced: async () => ({}),
  updateEpisodeMode: async () => ({}),
}))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ permissions: ['task:read', 'task:write'] }) }))
vi.mock('@/composables/useConfirmDialog', () => ({ useConfirmDialog: () => ({ confirm }) }))
vi.mock('@/composables/useAgentDrawer', () => ({
  useAgentDrawer: () => ({ activeSessionId: ref(null), consumePendingPrompt: () => null }),
}))
vi.mock('@/composables/useUiPreferences', () => ({ useUiPreferences: () => ({ prefs: {} }) }))
vi.mock('vue-router', () => ({
  onBeforeRouteLeave: vi.fn(),
  useRouter: () => ({}), useRoute: () => ({ query: { sub: 'naming_style' } }),
}))
vi.mock('@tanstack/vue-query', () => ({ useQueryClient: () => ({ invalidateQueries: vi.fn() }) }))
vi.mock('@/hooks/queries/settings', () => ({
  useTMDBConfigQuery: () => ({ data: tmdb }),
  useMagicRegexRulesQuery: () => ({ data: ref({ rules: [] }) }),
  useNamingCenterAdvancedQuery: () => ({ data: ref({}) }),
}))
vi.mock('@/hooks/mutations/settings', () => ({
  usePatchTMDBConfigMutation: () => ({ mutate: (_: unknown, opts: any) => opts.onSuccess() }),
}))
vi.mock('@/hooks/queries/extensions', () => ({
  usePluginsQuery: () => ({ data: ref([]) }),
  useDriveAccountsQuery: () => ({ data: ref([]) }),
}))
vi.mock('@/hooks/queries/sync', () => ({ useSyncTasksQuery: () => ({ data: ref([]) }) }))
vi.mock('@/hooks/queries/tasks', () => ({ useMagicRegexQuery: () => ({ data: ref({}) }) }))
vi.mock('@/hooks/mutations/tasks', () => ({
  useCreateTaskMutation: () => ({}), useUpdateTaskMutation: () => ({}),
  useCheckTaskShareUrlsMutation: () => ({}), useActivateTaskShareUrlMutation: () => ({}),
}))
vi.mock('@/components/ui/button', () => ({ Button: 'button' }))
vi.mock('@/components/ui/badge', () => ({ Badge: 'span' }))
vi.mock('@/components/ui/input', () => ({
  Input: { props: ['modelValue'], template: '<input :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)">' },
}))
vi.mock('@/components/ui/toggle-switch', () => ({ ToggleSwitch: 'button' }))
vi.mock('@/components/ui/BaseModal.vue', () => ({ default: { template: '<div><slot /></div>' } }))
vi.mock('@/components/business/settings/SettingsSubRail.vue', () => ({ default: { template: '<div><slot /></div>' } }))
vi.mock('@/components/business/drive/Cloud115DirPickerDialog.vue', () => ({ default: () => null }))
vi.mock('@/components/business/drama/createTask/SourceModeAndQualitySection.vue', () => ({ default: () => null }))

// The Node transform supplies SSR renderers. Run the client templates with Vue's test host.
function client(component: Component, path: string) {
  const source = readFileSync(new URL('../components/business/' + path + '.vue', import.meta.url), 'utf8')
  const { descriptor } = parse(source)
  const { bindings } = compileScript(descriptor, { id: path })
  const template = descriptor.template!.content.replace(' as CenterTab', '').replace(/: (boolean|string)\)/g, ')')
  return Object.assign(component, { render: compile(template, { bindingMetadata: bindings, prefixIdentifiers: true }) })
}
client(AgentSettings, 'agent/AgentSettingsPanel')
client(Quality, 'settings/system/DramaQualityPolicyPanel')
client(Transfer, 'settings/system/TransferAndRenameSection')
client(Workspace, 'agent/AgentWorkspace')
client(Subscription, 'subscriptions/CreateSubscriptionModal')
client(Naming, 'drama/createTask/TmdbAndNamingSection')

const settle = () => new Promise(resolve => setImmediate(resolve))
let app: ReturnType<typeof renderer.createApp>
let scope: ReturnType<typeof effectScope>
async function mount(component: Component, props = {}) {
  app = renderer.createApp(component, props)
  app.component('RouterLink', { template: '<a><slot /></a>' })
  app.provide(ssrContextKey, {})
  const state = app.mount(root).$.setupState
  await settle()
  return state
}
const find = (tag: string, text = '') => root.all().find(n => n.tag === tag && n.content.trim().includes(text))!
async function click(label: string) {
  await find('button', label).props.onClick()
  await settle()
}
function paste(text: string) {
  const field = find('textarea')
  expect(String(field.props.rows)).toBe('2')
  // Native textarea paste inserts the clipboard text, then fires input.
  field.value = text
  field.dispatchEvent(new Event('input'))
}
beforeEach(() => {
  scope = effectScope()
  vi.stubGlobal('Document', ElementNode)
  vi.stubGlobal('ShadowRoot', ElementNode)
  vi.stubGlobal('window', Object.assign(new EventTarget(), { requestAnimationFrame: vi.fn() }))
  tmdb.value = { guessit_tmdb_movie_rename_template: '原名{ext}' }
})
afterEach(() => {
  scope.stop()
  app?.unmount()
  Reflect.deleteProperty(ElementNode.prototype, 'style')
  Reflect.deleteProperty(ElementNode.prototype, 'querySelectorAll')
  vi.unstubAllGlobals()
  vi.clearAllMocks()
})

describe('R6-P2-13', () => {
  it('fills untouched fields without overwriting edits made before the first response', async () => {
    tmdb.value = undefined
    const state = await mount(Transfer)
    state.namingForm.movieTemplate = '草稿{ext}'
    tmdb.value = { guessit_tmdb_movie_rename_template: '原名{ext}', append_folder_tmdb_id: true }
    await nextTick()
    expect(state.namingForm.movieTemplate).toBe('草稿{ext}')
    expect(state.namingForm.appendFolderTmdbId).toBe(true)
    expect(hasAnyDirtySettings()).toBe(true)
    confirm.mockResolvedValueOnce(true)
    await scope.run(useSettingsDirtyGuard)!.confirmLeaveIfDirty()
    expect(state.namingForm.movieTemplate).toBe('原名{ext}')
  })

  it('guards naming, reload and section changes, retaining the draft on cancel and background refresh', async () => {
    const state = await mount(Transfer)
    const { confirmLeaveIfDirty } = scope.run(useSettingsDirtyGuard)!
    expect(hasAnyDirtySettings()).toBe(false)
    const draft = 'R6-{title}.{year}{ext}'
    state.namingForm.movieTemplate = draft
    const reload = new Event('beforeunload', { cancelable: true })
    window.dispatchEvent(reload)
    expect(reload.defaultPrevented).toBe(true)
    confirm.mockResolvedValueOnce(false).mockResolvedValueOnce(false)
    expect(await confirmLeaveIfDirty()).toBe(false)
    await state.restoreBuiltinDefault()
    tmdb.value = { guessit_tmdb_movie_rename_template: '刷新{ext}' }
    await nextTick()
    expect(state.namingForm.movieTemplate).toBe(draft)
    await state.saveNamingStyle()
    expect(hasAnyDirtySettings()).toBe(false)
    state.namingForm.appendFolderTmdbId = true
    confirm.mockResolvedValueOnce(true)
    expect(await confirmLeaveIfDirty()).toBe(true)
    expect(state.namingForm.appendFolderTmdbId).toBe(false)
    expect(state.namingForm.movieTemplate).toBe(draft)
  })

  it('tracks extra keywords independently and restores only on confirmed discard', async () => {
    const state = await mount(Transfer)
    const { confirmLeaveIfDirty } = scope.run(useSettingsDirtyGuard)!
    state.policyForm.varietyExtraKeywordsText = '加更'
    confirm.mockResolvedValueOnce(false).mockResolvedValueOnce(true)
    expect(await confirmLeaveIfDirty()).toBe(false)
    expect(state.policyForm.varietyExtraKeywordsText).toBe('加更')
    expect(await confirmLeaveIfDirty()).toBe(true)
    expect(state.policyForm.varietyExtraKeywordsText).toBe('原词')
    state.policyForm.allowHdrCoexist = true
    expect(hasAnyDirtySettings()).toBe(true)
    await state.savePolicies()
    expect(hasAnyDirtySettings()).toBe(false)
  })

  it('protects the cutoff time through cancellation and failed saves', async () => {
    const state = await mount(Transfer)
    state.activeTab = 'quality_policy'
    await settle()
    const time = root.all().find(n => n.props.placeholder?.includes('19:30'))!
    expect(hasAnyDirtySettings()).toBe(false)
    time.value = '19:43'
    const event = { target: time }
    time.props.onInput(event)
    // The test host does not bubble native events.
    const panel = root.all().find(n => n.props.onClickCapture)!
    panel.props.onInput(event)
    confirm.mockResolvedValueOnce(false)
    expect(await scope.run(useSettingsDirtyGuard)!.confirmLeaveIfDirty()).toBe(false)
    expect(time.value).toBe('19:43')
    const reset = { textContent: '还原', getAttribute: () => null, click: vi.fn() }
    const clickEvent = { target: { closest: () => reset }, stopPropagation: vi.fn() }
    confirm.mockResolvedValueOnce(false)
    await panel.props.onClickCapture(clickEvent)
    expect(clickEvent.stopPropagation).toHaveBeenCalledOnce()
    expect(reset.click).not.toHaveBeenCalled()
    expect(hasAnyDirtySettings()).toBe(true)
    saveQuality.mockRejectedValueOnce(new Error('保存失败'))
    await click('保存画质策略')
    expect(hasAnyDirtySettings()).toBe(true)
    await click('保存画质策略')
    expect(saveQuality.mock.lastCall?.[0].profiles.tv.wait_cutoff_time).toBe('19:43')
    expect(hasAnyDirtySettings()).toBe(false)

    const { toast, toasts } = useToast()
    toast.info('测试')
    panel.props.onChange(event)
    toasts.value.pop()
    expect(hasAnyDirtySettings()).toBe(true)
    confirm.mockResolvedValueOnce(true)
    await panel.props.onClickCapture(clickEvent)
    expect(reset.click).toHaveBeenCalledOnce()
    expect(hasAnyDirtySettings()).toBe(false)
  })
})

describe('R6-P2-14 + UX-03', () => {
  beforeEach(() => {
    Object.defineProperty(ElementNode.prototype, 'style', { configurable: true, get() { return {} } })
    Object.assign(ElementNode.prototype, { querySelectorAll: () => [] })
  })

  it('uses the fallback while loading and respects an empty registry', async () => {
    const ready = mount(Workspace)
    expect(root.content).toContain('能力 (35)')
    const state = await ready
    state.tools = []
    await click('API 设置')
    expect(root.content).toContain('使用 0 个工具')
  })

  it('keeps edits across tools and chat without reloading, and shows the registry size', async () => {
    await mount(Workspace)
    await click('API 设置')
    const calls = fetchSettings.mock.calls.length
    expect(root.content).toContain('使用 2 个工具')
    const steps = root.all().find(n => n.props.max === '15')!
    steps.props.onInput({ target: { value: '11' } })
    const prompt = find('textarea')
    prompt.value = '先问我再改名'
    prompt.dispatchEvent(new Event('input'))
    for (const tab of ['能力 (2)', '返回对话']) {
      await click(tab)
      await click('API 设置')
      expect(root.all().find(n => n.props.max === '15')?.value).toBe(11)
      expect(find('textarea').value).toBe('先问我再改名')
      expect(root.content).toContain('修改还没保存')
    }
    expect(fetchSettings).toHaveBeenCalledTimes(calls)
  })
})

describe.each(['\r\n', '\n', '，、,'])('R6-P2-15 separator %j', separator => {
  it('submits separate search terms', async () => {
    const state = await mount(Subscription, { open: true, initialSource: 'keyword' })
    state.keywordForm.name = '测试'
    paste(['沙丘', '三体'].join(separator))
    await click('创建订阅')
    expect(createKeywordSub).toHaveBeenCalledWith(expect.objectContaining({ keywords: ['沙丘', '三体'] }))
  })
  it('keeps separate exclusions in both preview and task payloads', async () => {
    const emit = vi.fn()
    let form!: ReturnType<typeof useCreateTaskForm>
    await mount({
      setup() {
        form = useCreateTaskForm({ open: false }, emit)
        provide(CREATE_TASK_FORM_KEY, form)
        return () => h(Naming)
      },
    })
    form.state.taskname = '测试'
    form.state.savepath = '/测试'
    const words = ['花絮', '预告', '彩蛋']
    paste(words.join(separator))
    expect(form.sharePreviewContext.value.exclude_keywords).toEqual(words)
    form.handleRunOnce()
    expect(emit.mock.lastCall?.[1].extra.exclude_keywords).toEqual(words)
  })
})
