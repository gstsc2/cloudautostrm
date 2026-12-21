import { afterEach, describe, expect, it, vi } from 'vitest'
import { createSSRApp, nextTick, ssrContextKey, type Component } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { renderer, root } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import { http } from '@/api/http'
import type { PlaybackRecord } from '@/api/extensionsHub'
import { fetchQuickSearch } from '@/api/quickSearch'
import { diagnosePlaybackRecord } from '@/lib/playbackDiagnosis'
import PlaybackTelemetryTab from '@/components/business/playback/PlaybackTelemetryTab.vue'
import CommandPalette from '@/components/layout/CommandPalette.vue'
import RuntimeMemoryProfileCard from '@/components/business/settings/system/RuntimeMemoryProfileCard.vue'
import { DRIVE_ACCOUNT_READ, TASK_READ, TASK_WRITE } from '@/constants/permissions'

const { auth, toast, routerPush, confirmDialog } = vi.hoisted(() => ({
  auth: { permissions: [] as string[] },
  toast: { info: vi.fn(), success: vi.fn(), error: vi.fn() },
  routerPush: vi.fn(),
  confirmDialog: vi.fn(),
}))

vi.mock('@/api/http', () => ({
  http: { get: vi.fn(), put: vi.fn(), post: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => auth }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast }) }))
vi.mock('@/composables/useConfirmDialog', () => ({ useConfirmDialog: () => ({ confirm: confirmDialog }) }))
vi.mock('vue-router', async (importOriginal) => ({
  ...(await importOriginal<typeof import('vue-router')>()),
  useRouter: () => ({ push: routerPush }),
}))

let app: ReturnType<typeof renderer.createApp> | undefined

async function settle() {
  await Promise.resolve()
  await Promise.resolve()
  await nextTick()
}

async function mountComponent(component: Component, props = {}) {
  app = renderer.createApp({ ...component, render: () => null }, props)
  app.provide(ssrContextKey, {})
  const vm = app.mount(root)
  await settle()
  const state = vm.$.setupState as Record<string, any>
  const html = async () => {
    const ctx: { teleports?: Record<string, string> } = {}
    const out = await renderToString(createSSRApp({ ...component, setup: () => state }, props), ctx)
    return out + Object.values(ctx.teleports || {}).join('')
  }
  return { state, html }
}

function makeRecord(overrides: Partial<PlaybackRecord> = {}): PlaybackRecord {
  return {
    id: 1,
    route: '/dl2/189/movies/demo.mkv',
    proxy_mode: '302',
    file_path: '/movies/demo.mkv',
    media_title: '测试影片',
    cache_hit: true,
    seed_source_drive: '189',
    seed_source_account: '天翼主号',
    status_code: 302,
    total_ms: 18,
    resolve_ms: 12,
    link_ms: 6,
    resolve_ok: true,
    resolve_reason: 'cache_hit',
    is_seeded: false,
    seed_source_label: null,
    error_stage: null,
    error_reason: null,
    created_at: '2026-12-15T12:00:00Z',
    ...overrides,
  }
}

afterEach(() => {
  app?.unmount()
  app = undefined
  auth.permissions = []
  vi.unstubAllGlobals()
  vi.useRealTimers()
  vi.resetAllMocks()
})

describe('v3.5.0-beta.3 播放记录人话诊断（playbackDiagnosis）', () => {
  it('区分副本未准备好和本机规则限制', () => {
    const rec = makeRecord({ status_code: 503, resolve_ok: false })
    for (const reason of [{ reason_code: 'replica_unavailable' }, { error_reason: 'replica_unavailable' }]) {
      expect(diagnosePlaybackRecord({ ...rec, ...reason })).toMatchObject({
        badge: '暂无可播放副本', actionTo: '/drives/routing',
      })
    }
    expect(diagnosePlaybackRecord({ ...rec, reason_code: 'local_denied' })?.badge).toBe('本机策略未放行')
  })

  it('returns null for normal 302 direct playback success to avoid UI noise', () => {
    expect(diagnosePlaybackRecord(makeRecord())).toBeNull()
    expect(diagnosePlaybackRecord(makeRecord({ proxy_mode: 'hls_302', status_code: 302 }))).toBeNull()
    expect(diagnosePlaybackRecord(makeRecord({ proxy_mode: 'redirect', status_code: 302, cache_hit: false }))).toBeNull()
  })

  it('diagnoses proxy modes for quark, xunlei, baidu and generic stream proxy', () => {
    const quark = diagnosePlaybackRecord(
      makeRecord({ proxy_mode: 'proxy', status_code: 206, seed_source_drive: 'quark', route: '/dl2/quark/a.mkv' }),
    )
    expect(quark).toMatchObject({
      badge: '夸克窗口流代',
      tone: 'amber',
      actionTo: '/settings?section=dl302&sub=quark',
    })

    const xunlei = diagnosePlaybackRecord(
      makeRecord({ proxy_mode: 'proxy', status_code: 200, seed_source_drive: 'xunlei', route: '/dl2/xunlei/a.mkv' }),
    )
    expect(xunlei).toMatchObject({
      badge: '迅雷按需流代',
      tone: 'amber',
      actionTo: '/settings?section=dl302&sub=routes',
    })

    const baidu = diagnosePlaybackRecord(
      makeRecord({ proxy_mode: 'proxy', status_code: 206, seed_source_drive: 'baidu', route: '/dl2/baidu/a.mkv' }),
    )
    expect(baidu).toMatchObject({
      badge: '百度按需流代',
      tone: 'amber',
    })

    const genericProxy = diagnosePlaybackRecord(
      makeRecord({ proxy_mode: 'proxy', status_code: 206, seed_source_drive: '189' }),
    )
    expect(genericProxy).toMatchObject({
      badge: '流式反代中转',
      tone: 'amber',
      actionTo: '/settings?section=dl302&sub=routes',
    })
  })

  it('diagnoses risk/cooldown/rate-limit, small-bandwidth guard, 404 and auth failures', () => {
    const localDenied = diagnosePlaybackRecord(
      makeRecord({
        seed_source_drive: '115',
        status_code: 503,
        resolve_ok: false,
        error_stage: 'resolve',
        error_reason: 'DL2_ADMISSION_DENIED',
      }),
    )
    expect(localDenied).toMatchObject({
      badge: '本机策略未放行',
      tone: 'rose',
      actionTo: '/drives/routing',
    })

    const cooldown115 = diagnosePlaybackRecord(
      makeRecord({
        seed_source_drive: '115',
        status_code: 503,
        resolve_ok: false,
        error_stage: 'resolve',
        error_reason: 'risk_frozen',
      }),
    )
    expect(cooldown115).toMatchObject({
      badge: '115 冷却拦截',
      tone: 'rose',
      actionTo: '/drives/routing',
    })

    const rateLimited = diagnosePlaybackRecord(
      makeRecord({
        seed_source_drive: '189',
        status_code: 429,
        resolve_ok: false,
        error_stage: 'rate_limit',
        error_reason: 'too_many_requests',
      }),
    )
    expect(rateLimited).toMatchObject({
      badge: '起播受限',
      tone: 'rose',
      actionTo: '/drives/routing',
    })

    const smallBw = diagnosePlaybackRecord(
      makeRecord({
        proxy_mode: 'proxy',
        status_code: 403,
        resolve_ok: false,
        error_stage: 'proxy',
        error_reason: 'small_bandwidth_no_proxy',
      }),
    )
    expect(smallBw).toMatchObject({
      badge: '小带宽禁中转',
      tone: 'rose',
      actionTo: '/settings?section=dl302&sub=routes',
    })

    // Real Go/Python small-bandwidth & client_aborted & 123pan /dav/ contracts
    expect(
      diagnosePlaybackRecord(
        makeRecord({
          proxy_mode: 'proxy',
          status_code: 503,
          resolve_ok: false,
          error_stage: 'resolve',
          resolve_reason: 'admission_denied',
          error_reason: 'DL2_CONFIG_UNAVAILABLE: DirectPlaybackUnavailable',
        }),
      ),
    ).toMatchObject({ badge: '小带宽禁中转', tone: 'rose' })

    expect(
      diagnosePlaybackRecord(
        makeRecord({
          proxy_mode: 'proxy',
          status_code: 503,
          resolve_ok: false,
          error_reason: 'HTTP 503: media proxy denied by routing policy',
        }),
      ),
    ).toMatchObject({ badge: '小带宽禁中转', tone: 'rose' })

    expect(
      diagnosePlaybackRecord(
        makeRecord({
          proxy_mode: 'proxy',
          status_code: 503,
          resolve_ok: false,
          error_reason: '当前策略禁止服务器中转',
        }),
      ),
    ).toMatchObject({ badge: '小带宽禁中转', tone: 'rose' })

    // Unregistered reverse proxy forwarding header must show dedicated '反代出口未加白' diagnosis (not small-bandwidth)
    const unverifiedEgress = diagnosePlaybackRecord(
      makeRecord({
        proxy_mode: '302',
        status_code: 503,
        resolve_ok: false,
        client_ip: '192.168.9.122',
        resolve_reason: 'admission_denied',
        error_reason: 'DirectPlaybackUnavailable: unverified_egress（检测到未登记反代的转发头，请将该反代 IP 加入可信反向代理网段）',
      }),
    )
    expect(unverifiedEgress).toMatchObject({
      badge: '反代出口未加白',
      tone: 'rose',
      actionTo: '/settings?section=dl302&sub=proxy',
    })
    expect(unverifiedEgress?.suggestion).toContain('192.168.9.122/32')

    // Normal 206 proxy seek/disconnect (client_aborted) must NOT be misclassified as rose error
    expect(
      diagnosePlaybackRecord(
        makeRecord({
          proxy_mode: 'proxy',
          status_code: 206,
          seed_source_drive: 'quark',
          route: '/dl2/quark/q.mkv',
          resolve_ok: false,
          error_stage: 'proxy',
          resolve_reason: 'client_aborted',
        }),
      ),
    ).toMatchObject({ badge: '夸克窗口流代', tone: 'amber' })

    // 123pan canonical drive_type and /dav/ prefix inference
    expect(
      diagnosePlaybackRecord(
        makeRecord({
          proxy_mode: 'proxy',
          status_code: 206,
          seed_source_drive: '',
          route: '/dav/123pan/movies/a.mkv',
        }),
      ),
    ).toMatchObject({ badge: '123 兜底流代', tone: 'amber' })
    expect(
      diagnosePlaybackRecord(
        makeRecord({
          proxy_mode: 'proxy',
          status_code: 206,
          seed_source_drive: '123pan',
          route: '/dl2/123/movies/a.mkv',
        }),
      ),
    ).toMatchObject({ badge: '123 兜底流代', tone: 'amber' })

    const notFound = diagnosePlaybackRecord(
      makeRecord({
        status_code: 404,
        resolve_ok: false,
        error_stage: 'resolve',
        error_reason: 'DL2_PATH_NOT_FOUND',
      }),
    )
    expect(notFound).toMatchObject({
      badge: '资源未命中',
      tone: 'rose',
      actionTo: '/drives/strm',
    })

    const noAccErr = diagnosePlaybackRecord(
      makeRecord({
        status_code: 503,
        resolve_ok: false,
        error_stage: 'resolve',
        error_reason: 'DL2_NO_ACCOUNT',
      }),
    )
    expect(noAccErr).toMatchObject({
      badge: '没有可用账号',
      tone: 'rose',
      actionTo: '/drives',
    })

    const authErr = diagnosePlaybackRecord(
      makeRecord({
        status_code: 401,
        resolve_ok: false,
        error_stage: 'auth',
        error_reason: 'cookie_expired',
      }),
    )
    expect(authErr).toMatchObject({
      badge: '账号鉴权异常',
      tone: 'rose',
      actionTo: '/drives',
    })
  })

  it('diagnoses cross-drive and sub-account fallback records', () => {
    const crossDrive = diagnosePlaybackRecord(
      makeRecord({
        is_seeded: true,
        resolve_reason: 'seed:cross_drive:src=115',
        seed_source_label: '115 → 天翼',
      }),
    )
    expect(crossDrive).toMatchObject({
      badge: '跨盘分流回退',
      tone: 'sky',
      actionTo: '/drives/routing',
    })
    expect(crossDrive?.summary).toContain('115 → 天翼')

    const subPlayer = diagnosePlaybackRecord(
      makeRecord({
        is_seeded: true,
        resolve_reason: 'seed:sub_player:src=115主号',
      }),
    )
    expect(subPlayer).toMatchObject({
      badge: '子号分流回退',
      tone: 'sky',
      actionTo: '/drives/routing',
    })
  })

  it('renders expandable diagnosis capsules in PlaybackTelemetryTab only for diagnosable rows', async () => {
    auth.permissions = [TASK_READ]
    const records = [
      makeRecord({ id: 101, media_title: '正常302影片', proxy_mode: '302', status_code: 302 }),
      makeRecord({
        id: 102,
        media_title: '夸克代理影片',
        proxy_mode: 'proxy',
        status_code: 206,
        seed_source_drive: 'quark',
        route: '/dl2/quark/q.mkv',
      }),
    ]
    vi.mocked(http.get).mockImplementation(async (url: string) => {
      if (url === '/playback/records') return { data: { total: 2, page: 1, page_size: 50, items: records } }
      if (url === '/playback/stats') {
        return {
          data: {
            hours: 24,
            total: 2,
            cache_hits: 1,
            cache_hit_rate: 0.5,
            errors: 0,
            avg_ms: { resolve: 10, total: 20 },
            by_drive: {},
            by_error_stage: {},
          },
        }
      }
      return { data: null }
    })

    const { state, html } = await mountComponent(PlaybackTelemetryTab)
    const initialHtml = await html()
    expect(initialHtml.match(/data-testid="playback-diag-toggle"/g)).toHaveLength(1)
    expect(initialHtml).toContain('看原因')
    expect(initialHtml).not.toContain('data-testid="playback-diag-panel"')

    state.toggleDiag(102)
    await nextTick()
    const expandedHtml = await html()
    expect(expandedHtml).toContain('data-testid="playback-diag-panel"')
    expect(expandedHtml).toContain('夸克窗口流代')
    expect(expandedHtml).toContain('/settings?section=dl302&amp;sub=quark')

    state.toggleDiag(102)
    await nextTick()
    expect(await html()).not.toContain('data-testid="playback-diag-panel"')
  })
})

describe('v3.5.0-beta.3 全局快捷搜索（quickSearch + CommandPalette）', () => {
  it('手机快捷键聚焦搜索框，首次退出只关搜索，再次退出才交给底层弹窗', async () => {
    vi.stubGlobal('window', Object.assign(new EventTarget(), { innerWidth: 390, innerHeight: 844 }))
    const { state } = await mountComponent(CommandPalette)
    const focus = vi.fn()
    state.inputRef = { focus }
    const modalClose = vi.fn()
    window.addEventListener('keydown', e => { if (e.key === 'Escape') modalClose() })
    const key = (key: string) => window.dispatchEvent(Object.assign(new Event('keydown'), { key, ctrlKey: key === 'k' }))
    key('k')
    await nextTick()
    expect(focus).toHaveBeenCalledOnce()
    expect(state.open).toBe(true)
    key('Escape')
    expect(state.open).toBe(false)
    expect(modalClose).not.toHaveBeenCalled()
    key('Escape')
    expect(modalClose).toHaveBeenCalledOnce()
  })

  it('calls /system/quick-search with default limit<=10, custom limit, signal and silent toast header', async () => {
    const controller = new AbortController()
    vi.mocked(http.get)
      .mockResolvedValueOnce({ data: { query: '庆余年', items: [], counts: {} } })
      .mockResolvedValueOnce({ data: { query: '庆余年', items: [], counts: {} } })
    await fetchQuickSearch('庆余年')
    expect(http.get).toHaveBeenNthCalledWith(1, '/system/quick-search', {
      params: { q: '庆余年', limit: 5 },
      signal: undefined,
      headers: { 'X-Silent-Toast': '1' },
    })
    const res = await fetchQuickSearch('庆余年', { limit: 8, signal: controller.signal })
    expect(res.query).toBe('庆余年')
    expect(http.get).toHaveBeenNthCalledWith(2, '/system/quick-search', {
      params: { q: '庆余年', limit: 8 },
      signal: controller.signal,
      headers: { 'X-Silent-Toast': '1' },
    })
  })

  it('debounces 180ms, enforces permission guard, merges live entities into keyboard nav and aborts stale races', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    vi.stubGlobal('window', Object.assign(new EventTarget(), { innerWidth: 1280 }))

    // 1. No permission -> never hits /system/quick-search
    auth.permissions = []
    const noPerm = await mountComponent(CommandPalette)
    noPerm.state.openPalette()
    noPerm.state.query = '夸克'
    await nextTick()
    await vi.advanceTimersByTimeAsync(250)
    expect(http.get).not.toHaveBeenCalled()
    app?.unmount()
    app = undefined

    // 2. With DRIVE_ACCOUNT_READ -> debounces 180ms, handles race lock & keyboard navigation
    auth.permissions = [DRIVE_ACCOUNT_READ]
    let resolveFirst!: (val: unknown) => void
    vi.mocked(http.get)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveFirst = resolve
          }),
      )
      .mockResolvedValueOnce({
        data: {
          query: '夸克主',
          items: [
            {
              id: 'acc-9',
              entity_id: 9,
              kind: 'drive_account',
              group: '网盘账号',
              label: '夸克主力号',
              desc: 'quark · 剩余 2.1 TB',
              badge: '夸克',
              enabled: true,
              to: '/drives?account=9',
            },
            {
              id: 'wf-2',
              entity_id: 2,
              kind: 'workflow',
              group: '可视化工作流',
              label: '夸克晚间入库',
              desc: '定时触发',
              badge: '定时',
              enabled: false,
              to: '/workflows?id=2',
            },
          ],
          counts: { drive_account: 1, workflow: 1 },
        },
      })

    const { state, html } = await mountComponent(CommandPalette)
    state.openPalette()
    state.query = '夸克'
    await nextTick()

    // Not fired at 179ms
    await vi.advanceTimersByTimeAsync(179)
    expect(http.get).not.toHaveBeenCalled()

    // Fired at 180ms
    await vi.advanceTimersByTimeAsync(1)
    expect(http.get).toHaveBeenCalledTimes(1)
    const firstSignal = vi.mocked(http.get).mock.calls[0][1]?.signal as AbortSignal
    expect(firstSignal.aborted).toBe(false)

    // User types next character -> first request aborted immediately
    state.query = '夸克主'
    await nextTick()
    expect(firstSignal.aborted).toBe(true)

    await vi.advanceTimersByTimeAsync(180)
    await settle()
    expect(http.get).toHaveBeenCalledTimes(2)

    // Delayed first response resolves late -> must be ignored by reqSeq
    resolveFirst({
      data: {
        query: '夸克',
        items: [
          {
            id: 'stale-1',
            entity_id: 1,
            kind: 'task',
            group: '追剧任务',
            label: '过期旧结果',
            desc: '不应该出现',
            badge: '115',
            enabled: true,
            to: '/tasks?id=1',
          },
        ],
        counts: { task: 1 },
      },
    })
    await settle()

    const rendered = await html()
    expect(rendered).toContain('夸克主力号')
    expect(rendered).toContain('夸克晚间入库')
    expect(rendered).toContain('启用')
    expect(rendered).toContain('停用')
    expect(rendered).not.toContain('过期旧结果')

    // ArrowDown moves to second item, Enter navigates to its route and closes palette
    const mkKey = (key: string) => ({ key, isComposing: false, keyCode: 0, preventDefault: vi.fn() }) as unknown as KeyboardEvent
    state.handlePaletteKeydown(mkKey('ArrowDown'))
    expect(state.activeIndex).toBe(1)
    state.handlePaletteKeydown(mkKey('Enter'))
    expect(routerPush).toHaveBeenCalledWith('/workflows?id=2')
    expect(state.open).toBe(false)
    expect(state.entityItems).toEqual([])
  })

  it('aborts on clear/close and silently falls back to static menu on API failure without toast spam', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    vi.stubGlobal('window', Object.assign(new EventTarget(), { innerWidth: 1280 }))
    auth.permissions = [TASK_READ]

    // Pending request aborted when clearing query
    vi.mocked(http.get).mockImplementationOnce(() => new Promise(() => {}))
    const { state } = await mountComponent(CommandPalette)
    state.openPalette()
    state.query = '刮削'
    await nextTick()
    await vi.advanceTimersByTimeAsync(180)
    const pendingSignal = vi.mocked(http.get).mock.calls[0][1]?.signal as AbortSignal
    expect(pendingSignal.aborted).toBe(false)

    state.query = ''
    await nextTick()
    expect(pendingSignal.aborted).toBe(true)
    expect(state.entityItems).toEqual([])

    // API failure silently falls back to static commands
    vi.mocked(http.get).mockRejectedValueOnce(new Error('Network timeout'))
    state.query = '刮削'
    await nextTick()
    await vi.advanceTimersByTimeAsync(180)
    await settle()

    expect(state.entityItems).toEqual([])
    expect(state.allPaletteItems.length).toBeGreaterThan(0)
    expect(toast.error).not.toHaveBeenCalled()
    expect(toast.info).not.toHaveBeenCalled()
  })
})

describe('v3.5.0-beta.3 RuntimeMemoryProfileCard 刷新读数反馈与预期说明', () => {
  it('shows last-updated clock, gives explicit toast feedback on manual refresh and handles failure', async () => {
    auth.permissions = [TASK_READ, TASK_WRITE]
    const baseProfile = {
      mode: 'auto' as const,
      resolved_tier: 'balanced' as const,
      pressure_clamped: false,
      effective_cache_kib_per_conn: 4096,
      effective_mmap_mb: 16,
      pool_size: 4,
      max_overflow: 4,
      pool_recycle_sec: 1800,
      memory_limit_bytes: 4 * 1024 ** 3,
      memory_limit_source: 'cgroup_v2',
      memory_usage_pct: 46.2,
      process_rss_bytes: 208 * 1024 ** 2,
      db_driver: 'sqlite3',
    }
    vi.mocked(http.get)
      .mockResolvedValueOnce({ data: baseProfile })
      .mockResolvedValueOnce({ data: { ...baseProfile, process_rss_bytes: 215.5 * 1024 ** 2 } })
      .mockRejectedValueOnce(new Error('offline'))

    const { state, html } = await mountComponent(RuntimeMemoryProfileCard)
    // Mount load does NOT spam toast.info
    expect(toast.info).not.toHaveBeenCalled()
    const mountedHtml = await html()
    expect(mountedHtml).toMatch(/更新于 \d{2}:\d{2}:\d{2}/)
    expect(mountedHtml).toContain(
      '档位控制数据库页缓存上限，也限制扫描大型媒体库时的内存峰值。',
    )

    // Manual refresh triggers explicit info toast
    await state.refresh(undefined, true)
    await settle()
    expect(toast.info).toHaveBeenCalledWith('已刷新读数（控制面实占 215.5 MB）')
    expect(await html()).toContain('控制面实占 215.5 MB')

    // Manual refresh error triggers error toast
    await state.refresh(undefined, true)
    await settle()
    expect(toast.error).toHaveBeenCalledWith('未能更新内存读数，请稍后重试')
    expect(await html()).toContain('未能更新内存信息，请刷新读数。')
  })
})
