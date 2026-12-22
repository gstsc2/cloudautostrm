import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import * as realVue from 'vue'
import { createSSRApp, defineComponent, h, nextTick, reactive, ref } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('@/router', () => ({
  default: {
    currentRoute: { value: { path: '/', fullPath: '/' } },
    replace: vi.fn(),
    push: vi.fn(),
  },
}))

import {
  MAX_RECENT_FAILURES,
  buildTroubleshootingSummary,
  clearRecentFailures,
  getRecentFailures,
  recentFailureCount,
  recordFailure,
  sanitizeErrorCode,
  sanitizeRequestId,
  sanitizeRoutePath,
} from '@/lib/troubleshootingSnapshot'
import { useAuthStore } from '@/stores/auth'
import { resetUiPreferencesForTests } from '@/composables/useUiPreferences'
import { useRangeSelection } from '@/composables/useRangeSelection'

const SRC_ROOT = path.resolve(__dirname, '..')

function loadSfc(sfcPath: string, mocks: Record<string, unknown>) {
  const source = fs.readFileSync(sfcPath, 'utf8')
  const { descriptor } = parse(source, { filename: sfcPath })
  const compiled = compileScript(descriptor, {
    id: path.basename(sfcPath, '.vue') + '_v310',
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
    return () => h('div', {}, [slots.default?.(), slots.actions?.(), slots.footer?.()])
  },
})

describe('UX31-INV-3: troubleshootingSnapshot whitelist skeleton & zero secret leakage', () => {
  beforeEach(() => {
    clearRecentFailures()
  })

  afterEach(() => {
    clearRecentFailures()
  })

  it('collapses /inbound/*/, /dl2/, /dav/ and whitelists only safe path segments and sorted query keys', () => {
    expect(
      sanitizeRoutePath('http://10.0.0.50:5116/api/inbound/emby/emby_secret_tok_987654?token=abc&path=/电影/私人视频.mkv'),
    ).toBe('/api/inbound/emby/<REDACTED>?path,token')

    expect(
      sanitizeRoutePath('https://nas.example.local:5115/dl2/115/PrivateMovie.2026.mkv?auth_key=xyz&fid=12345'),
    ).toBe('/dl2/<REDACTED>?auth_key,fid')

    expect(
      sanitizeRoutePath('/dav/MyMovies/SecretFolder/S01E01.mkv?BDUSS=secret'),
    ).toBe('/dav/<REDACTED>?BDUSS')

    expect(
      sanitizeRoutePath('/organize/files?path=%2F%E7%94%B5%E5%BD%B1%2F%E7%A7%81%E4%BA%BA.mkv&z=1', {
        baseURL: '/api',
        params: { account_id: 7, path: '/override', 'bad$key': 'drop', a_key: 'secret_val' },
      }),
    ).toBe('/api/organize/files?a_key,account_id,path,z')

    expect(
      sanitizeRoutePath('/api/tasks/12345/executions/abc999def/file.mkv'),
    ).toBe('/api/tasks/:id/executions/:id/:id')

    expect(sanitizeRoutePath('/api/inbound/raw_Secret_Token_1234567890')).toBe('/api/inbound/<REDACTED>')
  })

  it('enforces ring buffer upper bound MAX_RECENT_FAILURES = 20 and validates rid/code', () => {
    for (let i = 1; i <= 35; i += 1) {
      recordFailure({
        method: 'POST',
        url: `/tasks/${i}/run?secret=val${i}`,
        baseURL: '/api',
        status: 500,
        code: 'INTERNAL_ERROR',
        rid: `rid_${i}`,
      })
    }
    expect(recentFailureCount.value).toBe(MAX_RECENT_FAILURES)
    const items = getRecentFailures()
    expect(items).toHaveLength(20)
    expect(items[0].rid).toBe('rid_35')
    expect(items[19].rid).toBe('rid_16')
    expect(items[0].route).toBe('/api/tasks/:id/run?secret')

    expect(sanitizeRequestId('req_abc-123')).toBe('req_abc-123')
    expect(sanitizeRequestId('bad rid with space\ninjected')).toBe('')
    expect(sanitizeRequestId('a'.repeat(65))).toBe('')
    expect(sanitizeErrorCode('db_busy')).toBe('DB_BUSY')
    expect(sanitizeErrorCode('invalid code!')).toBe('')
  })

  it('never leaks private IP, query values, filenames, username, or raw UA into troubleshooting summary', () => {
    recordFailure({
      method: 'GET',
      url: 'http://10.0.0.50:5116/api/organize/files?path=/电影/秘密片名.mkv&token=SUPER_SECRET_TOKEN',
      status: 503,
      code: 'DB_BUSY',
      rid: 'rid_safe_01',
    })
    const text = buildTroubleshootingSummary({
      code: 'DB_BUSY',
      status: 503,
      rid: 'rid_safe_01',
      method: 'GET',
      url: 'http://10.0.0.50:5116/api/inbound/emby/emby_tok_secret_999?token=SUPER_SECRET_TOKEN',
      currentPagePath: '/settings?section=plugins&secret=MY_PASSWORD',
      unhandled5xx24h: 2,
      maxRecent: 5,
    })

    expect(text).toContain('[cloudautostrm 排障摘要 v3.5.3]')
    expect(text).toContain('错误码: DB_BUSY')
    expect(text).toContain('请求 ID (rid): rid_safe_01')
    expect(text).toContain('/api/inbound/emby/<REDACTED>?token')
    expect(text).toContain('/api/organize/files?path,token')
    expect(text).toContain('目录说明: 系统正在整理或刷新数据库，请稍后重试')
    expect(text).toContain('近24h未捕获5xx: 2')

    expect(text).not.toContain('10.0.0.50')
    expect(text).not.toContain('SUPER_SECRET_TOKEN')
    expect(text).not.toContain('秘密片名')
    expect(text).not.toContain('emby_tok_secret_999')
    expect(text).not.toContain('MY_PASSWORD')
    expect(text).not.toContain('Mozilla/5.0')
  })

  it('ensures Toast.vue and http.ts completely abandon legacy buildDiagnosticText / copyDiagnosticText', () => {
    const httpSrc = fs.readFileSync(path.resolve(SRC_ROOT, 'api/http.ts'), 'utf8')
    const toastSrc = fs.readFileSync(path.resolve(SRC_ROOT, 'components/ui/toast/Toast.vue'), 'utf8')
    const catalogSrc = fs.readFileSync(path.resolve(SRC_ROOT, 'lib/errorCatalog.ts'), 'utf8')

    expect(httpSrc).not.toContain('buildDiagnosticText')
    expect(httpSrc).toContain('buildTroubleshootingSummary')
    expect(httpSrc).toContain('recordFailure')
    expect(toastSrc).not.toContain('copyDiagnosticText')
    expect(toastSrc).toContain('copyToClipboard')
    expect(toastSrc).toContain('复制排障摘要')
    expect(catalogSrc).not.toContain('buildDiagnosticText')
  })
})

describe('UX31-INV-1: cross-device view preference hydration with zero echo PATCH & user switch reset', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    resetUiPreferencesForTests()
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('hydrates useHomeLayout from server with 0 echo PATCH, debounces user edits, and resets on user switch', async () => {
    const httpMod = await import('@/api/http')
    const patchSpy = vi.spyOn(httpMod.http, 'patch').mockResolvedValue({ data: {} } as any)
    const getSpy = vi.spyOn(httpMod.http, 'get').mockResolvedValue({
      data: {
        home_layout: {
          order: ['storage', 'hero', 'hot', 'calendar', 'activity'],
          visible: { hero: true, hot: false, calendar: true, activity: true, storage: true },
          sizes: { hero: 'L', hot: 'M', calendar: 'S', activity: 'M', storage: 'M' },
          splitRatio: 99,
          canvasWidth: 'ultra',
        },
      },
    } as any)

    const auth = useAuthStore()
    auth.accessToken = 'tok-u1'
    auth.user = { id: 1, username: 'alice', is_admin: true } as any

    const homeMod = await import('@/composables/useHomeLayout')
    homeMod.resetHomeLayoutForTests()
    const { layout, setCanvasWidth } = homeMod.useHomeLayout()

    await vi.advanceTimersByTimeAsync(50)
    await nextTick()

    expect(getSpy).toHaveBeenCalledTimes(1)
    expect(layout.order[0]).toBe('storage')
    expect(layout.visible.hot).toBe(false)
    expect(layout.splitRatio).toBe(70)
    expect(layout.canvasWidth).toBe('ultra')
    await vi.advanceTimersByTimeAsync(500)
    expect(patchSpy).toHaveBeenCalledTimes(0)

    setCanvasWidth('compact')
    await nextTick()
    await vi.advanceTimersByTimeAsync(350)
    expect(patchSpy).toHaveBeenCalledTimes(1)
    expect(patchSpy.mock.calls[0][0]).toBe('/system-settings/ui-preferences')
    expect((patchSpy.mock.calls[0][1] as any).home_layout.canvasWidth).toBe('compact')

    patchSpy.mockClear()
    auth.user = { id: 2, username: 'bob', is_admin: false } as any
    await nextTick()
    await vi.advanceTimersByTimeAsync(500)
    expect(layout.canvasWidth).toBe('wide')
    expect(layout.visible.hot).toBe(true)
    expect(patchSpy).toHaveBeenCalledTimes(0)
  })

  it('preserves >=12 accounts auto-table when hydrated drive_view_mode is legacy "cards" and respects manual:*', async () => {
    const sfcPath = path.resolve(SRC_ROOT, 'components/business/settings/DriveAccountsSection.vue')
    const patchSpy = vi.fn().mockResolvedValue(undefined)
    const uiPrefs = reactive({ drive_view_mode: 'cards' })
    const uiPrefsSynced = ref(true)
    const authUser = ref<{ id: number } | null>({ id: 1 })
    const twelveAccounts = Array.from({ length: 12 }, (_, idx) => ({
      id: idx + 1,
      name: `账号${idx + 1}`,
      drive_type: 'quark',
      enabled: true,
      config: {},
      profile: {},
    }))

    const Comp = loadSfc(sfcPath, {
      'vue-router': { useRouter: () => ({ push: vi.fn(), replace: vi.fn() }), useRoute: () => ({ query: {} }) },
      '@tanstack/vue-query': { useQueryClient: () => ({ invalidateQueries: vi.fn() }) },
      './AccountPlaybackStatus.vue': StubBox,
      '@/components/ui/BaseModal.vue': StubBox,
      '@/components/ui/CronPresetInput.vue': StubBox,
      '@/components/ui/button': { Button: StubBox },
      '@/components/ui/badge': { Badge: StubBox },
      '@/components/ui/input': { Input: StubBox },
      '@/components/ui/card': { Card: StubBox, CardContent: StubBox },
      '@/components/ui/skeleton': { Skeleton: StubBox },
      '@/components/ui/alert-dialog': {
        AlertDialog: StubBox,
        AlertDialogContent: StubBox,
        AlertDialogHeader: StubBox,
        AlertDialogFooter: StubBox,
        AlertDialogTitle: StubBox,
        AlertDialogDescription: StubBox,
        AlertDialogCancel: StubBox,
      },
      '@/api/dashboard': { fetchSystemOverview: vi.fn() },
      '@/lib/datetime': { parseServerDate: () => null },
      '@/hooks/queries/extensions': {
        useDriveAccountsQuery: () => ({ data: ref(twelveAccounts), isLoading: ref(false), isFetching: ref(false), refetch: vi.fn() }),
        useDriveTypesQuery: () => ({ data: ref([]) }),
        useDriveAccountProbeSchedulerQuery: () => ({ data: ref(null), isLoading: ref(false) }),
        useDriveAccountLsdirCacheStatusQuery: () => ({ data: ref(null) }),
      },
      '@/hooks/mutations/extensions': {
        useCreateDriveAccountMutation: () => ({ mutateAsync: vi.fn(), isPending: ref(false) }),
        useUpdateDriveAccountMutation: () => ({ mutateAsync: vi.fn(), isPending: ref(false) }),
        useSetDriveAccountDefaultMutation: () => ({ mutateAsync: vi.fn(), isPending: ref(false) }),
        useRefreshDriveAccountProfilesMutation: () => ({ mutateAsync: vi.fn(), isPending: ref(false) }),
        useRefreshDriveAccountLsdirCacheMutation: () => ({ mutateAsync: vi.fn(), isPending: ref(false) }),
        usePatchDriveAccountProbeSchedulerMutation: () => ({ mutateAsync: vi.fn(), isPending: ref(false) }),
      },
      '@/api/extensions': {
        batchDriveAccountAction: vi.fn(),
        batchRefreshDriveLsdirCache: vi.fn(),
        deleteDriveAccount: vi.fn(),
        fetchBulkDriveProbeStatus: vi.fn().mockResolvedValue({ running: false }),
        fetchDriveAccountReferences: vi.fn(),
        getDriveAccountSignInJob: vi.fn(),
        probeDriveAccount: vi.fn(),
        refreshDriveAccountProfilesAsync: vi.fn(),
        setDriveAccountStatus: vi.fn(),
        signInDriveAccount: vi.fn(),
        startDriveAccountOpenToken: vi.fn(),
        triggerDriveAccount115LifeDelta: vi.fn(),
      },
      '@/api/opsCenter': { fetchOperationLogs: vi.fn() },
      '@/composables/useToast': { useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) },
      '@/composables/useUiPreferences': {
        useUiPreferences: () => ({ prefs: uiPrefs, syncedFromServer: uiPrefsSynced, patchPrefs: patchSpy }),
      },
      '@/stores/auth': {
        useAuthStore: () => ({
          get user() {
            return authUser.value
          },
          permissions: ['drive_account:write', 'task:read'],
        }),
      },
      '@/constants/permissions': { DRIVE_ACCOUNT_WRITE: 'drive_account:write', TASK_READ: 'task:read' },
      '@/lib/driveAuth': {
        parseAuthChallenge: vi.fn(),
        extractErrorMessage: () => 'err',
        supportsDriveSignIn: () => false,
        supportsFullQrcodeAuth: () => false,
        supportsQrcodeAuth: () => false,
        supportsSmsLoginAuth: () => false,
        supportsTvQrcodeAuth: () => false,
      },
      '@/lib/capacity': { formatBytes: () => '0 B', formatPercent: () => '0%', formatDateTime: () => '-' },
      '@/lib/lsdirCache': { isLsdirRefreshActive: () => false, lsdirRefreshBadge: () => null },
      '@/lib/cron': { validateCrontab5: () => null, validateTimezone: () => null },
      '@/components/business/drive/DriveIcon.vue': StubBox,
      './DriveAccountSheet.vue': StubBox,
      './DriveAccountAuthDialog.vue': StubBox,
      './Cloud115LifeDialog.vue': StubBox,
      './DriveFileTrashDialog.vue': StubBox,
      './DriveBulkImportModal.vue': StubBox,
      './DriveBatchRoutingModal.vue': StubBox,
      './DriveProtocolDiagnosticModal.vue': StubBox,
      './SecondDriveNextStepModal.vue': StubBox,
    })

    const htmlAutoTable = await renderToString(createSSRApp(Comp))
    expect(patchSpy).toHaveBeenCalledTimes(0)
    expect(htmlAutoTable).toContain('<table')

    uiPrefs.drive_view_mode = 'manual:cards'
    const htmlManualCards = await renderToString(createSSRApp(Comp))
    expect(patchSpy).toHaveBeenCalledTimes(0)
    expect(htmlManualCards).not.toContain('<table')
  })
})

describe('UX31-INV-2: TasksPage hides 115 offline panel and skips offline request for non-115 users', () => {
  const tasksSfcPath = path.resolve(SRC_ROOT, 'pages/TasksPage.vue')

  function renderTasksPage(opts: {
    accounts: Array<{ id: number; name: string; drive_type: string; enabled: boolean }> | undefined
    permissions?: string[]
    query?: Record<string, string>
  }) {
    const fetchOfflineSpy = vi.fn().mockResolvedValue({ items: [] })
    const patchPrefsSpy = vi.fn().mockResolvedValue(undefined)
    const Comp = loadSfc(tasksSfcPath, {
      'vue-router': {
        useRoute: () => ({ query: opts.query ?? {} }),
        useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
      },
      '@tanstack/vue-query': { useQueryClient: () => ({ invalidateQueries: vi.fn() }) },
      '@/api/tasks': { batchDramaTasksAction: vi.fn(), cloneTask: vi.fn(), updateTask: vi.fn() },
      '@/api/opsCenter': {
        fetchDramaProgressSummary: vi.fn().mockResolvedValue({ items: [] }),
        fetchOfflineTasks: fetchOfflineSpy,
      },
      '@/components/ui/button': { Button: StubBox },
      '@/components/ui/input': { Input: StubBox },
      '@/components/ui/skeleton': { Skeleton: StubBox },
      '@/components/ui/alert-dialog': {
        AlertDialog: StubBox,
        AlertDialogContent: StubBox,
        AlertDialogHeader: StubBox,
        AlertDialogFooter: StubBox,
        AlertDialogTitle: StubBox,
        AlertDialogDescription: StubBox,
        AlertDialogAction: StubBox,
        AlertDialogCancel: StubBox,
      },
      '@/components/business/drama/TaskCard.vue': StubBox,
      '@/components/business/drama/DramaProgressSummaryItem.vue': StubBox,
      '@/components/business/drama/TaskListRow.vue': StubBox,
      '@/components/business/drama/TaskExecutionLogDialog.vue': StubBox,
      '@/components/business/drama/ResourceSearchDialog.vue': StubBox,
      '@/components/business/drama/OfflineTasksSection.vue': StubBox,
      '@/components/business/drama/DramaSchedulerModal.vue': StubBox,
      '@/components/business/drama/OfflineAdFilterModal.vue': StubBox,
      '@/components/business/drama/DramaTaskLauncher.vue': StubBox,
      '@/components/ui/page-header/PageHeader.vue': StubBox,
      '@/components/ui/page-frame/PageFrame.vue': StubBox,
      '@/constants/permissions': {
        DRIVE_ACCOUNT_READ: 'drive_account:read',
        TASK_RUN: 'task:run',
        TASK_WRITE: 'task:write',
      },
      '@/stores/auth': {
        useAuthStore: () => ({
          user: { id: 1 },
          permissions: opts.permissions ?? ['drive_account:read', 'task:write', 'task:run'],
        }),
      },
      '@/hooks/queries/tasks': {
        useTasksQuery: () => ({ data: ref([]), isLoading: ref(false) }),
        useTaskSchedulerSettingQuery: () => ({ data: ref(null) }),
      },
      '@/hooks/queries/settings': { useSaveRuleConfigQuery: () => ({ data: ref(null) }) },
      '@/api/systemSettings': { patchSaveRuleConfig: vi.fn() },
      '@/utils/taskSort': {
        TASKS_SORT_MODE_KEY: 'k',
        isValidTaskSortMode: (v: unknown) => v === 'created' || v === 'recent',
        readInitialTaskSortMode: () => 'created',
        sortDramaTasks: (arr: any[]) => arr,
      },
      '@/hooks/mutations/tasks': {
        useDeleteTaskMutation: () => ({ mutateAsync: vi.fn(), isPending: ref(false) }),
        useSetTaskStatusMutation: () => ({ mutateAsync: vi.fn(), isPending: ref(false) }),
        useRepairBannedMutation: () => ({ mutateAsync: vi.fn(), isPending: ref(false) }),
        useStopCompletedMutation: () => ({ mutateAsync: vi.fn(), isPending: ref(false) }),
        useSyncSnapshotsMutation: () => ({ mutateAsync: vi.fn(), isPending: ref(false) }),
        useUpdateSchedulerMutation: () => ({ mutateAsync: vi.fn(), isPending: ref(false) }),
        useRunAllTasksMutation: () => ({ mutateAsync: vi.fn(), isPending: ref(false) }),
      },
      '@/composables/useToast': { useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) },
      '@/composables/useUiPreferences': {
        useUiPreferences: () => ({
          prefs: reactive({ task_view_prefs: { view_mode: 'list', sort_mode: 'recent' } }),
          syncedFromServer: ref(true),
          patchPrefs: patchPrefsSpy,
        }),
      },
      '@/composables/useRangeSelection': { useRangeSelection },
      '@/composables/useDramaTaskLauncher': {
        useDramaTaskLauncher: () => ({
          openCreate: vi.fn(),
          openEdit: vi.fn(),
          openQuickSave: vi.fn(),
          openSearch: vi.fn(),
        }),
      },
      '@/hooks/queries/extensions': {
        useDriveAccountsQuery: () => ({ data: ref(opts.accounts) }),
      },
      '@/utils/driveType': { getDriveTypeLabel: (t: string) => t },
      '@/utils/taskAccount': { resolveTaskAccount: () => ({ label: '', driveType: '' }) },
    })

    return { Comp, fetchOfflineSpy, patchPrefsSpy }
  }

  it.each([
    { permissions: ['task:read'], count: 0 },
    { permissions: ['task:read', 'task:write'], count: 2 },
  ])('FW-005 gates header and empty task actions for $permissions', async ({ permissions, count }) => {
    const { Comp } = renderTasksPage({ accounts: [], permissions })
    const html = await renderToString(createSSRApp(Comp))
    expect(html).toContain('还没有追剧任务')
    expect(html.match(/新建追剧任务/g) ?? []).toHaveLength(count)
  })

  it('never imports useDriveTopologyMode in TasksPage.vue (L0 [P1-1])', () => {
    const src = fs.readFileSync(tasksSfcPath, 'utf8')
    expect(src).not.toContain('useDriveTopologyMode')
  })

  it('hides #offline-downloads and makes 0 fetchOfflineTasks calls for pure quark user', async () => {
    const { Comp, fetchOfflineSpy, patchPrefsSpy } = renderTasksPage({
      accounts: [{ id: 1, name: '夸克主盘', drive_type: 'quark', enabled: true }],
    })
    const html = await renderToString(createSSRApp(Comp))
    expect(html).not.toContain('id="offline-downloads"')
    expect(fetchOfflineSpy).toHaveBeenCalledTimes(0)
    expect(patchPrefsSpy).toHaveBeenCalledTimes(0)
  })

  it('shows #offline-downloads and calls fetchOfflineTasks when a disabled 115 account exists', async () => {
    const { Comp, fetchOfflineSpy } = renderTasksPage({
      accounts: [{ id: 2, name: '115停用号', drive_type: '115', enabled: false }],
    })
    const html = await renderToString(createSSRApp(Comp))
    expect(html).toContain('id="offline-downloads"')
    expect(fetchOfflineSpy).toHaveBeenCalledTimes(1)
  })

  it('shows #offline-downloads on explicit ?tab=offline even for pure quark user (anti-hiding)', async () => {
    const { Comp, fetchOfflineSpy } = renderTasksPage({
      accounts: [{ id: 1, name: '夸克主盘', drive_type: 'quark', enabled: true }],
      query: { tab: 'offline' },
    })
    const html = await renderToString(createSSRApp(Comp))
    expect(html).toContain('id="offline-downloads"')
    expect(fetchOfflineSpy).toHaveBeenCalledTimes(1)
  })

  it('falls back to showing #offline-downloads when user lacks DRIVE_ACCOUNT_READ permission', async () => {
    const { Comp, fetchOfflineSpy } = renderTasksPage({
      accounts: undefined,
      permissions: ['task:write', 'task:run'],
    })
    const html = await renderToString(createSSRApp(Comp))
    expect(html).toContain('id="offline-downloads"')
    expect(fetchOfflineSpy).toHaveBeenCalledTimes(1)
  })
})
