import { readFileSync } from 'node:fs'
import { afterEach, expect, it, vi } from 'vitest'
import { renderToString } from 'vue/server-renderer'
import { createSSRApp, ssrContextKey, nextTick, type Component } from 'vue'
import { renderer, root } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import SystemMaintenanceSection from '@/components/business/settings/system/SystemMaintenanceSection.vue'
import RuntimeMemoryProfileCard from '@/components/business/settings/system/RuntimeMemoryProfileCard.vue'
import SchedulerCalendarSection from '@/components/business/ops/SchedulerCalendarSection.vue'
import { TASK_READ } from '@/constants/permissions'
import { SETTINGS_SEARCH_SHORTCUTS } from '@/constants/quickCommands'

const { route, replace } = vi.hoisted(() => ({ route: { query: {} }, replace: vi.fn() }))
vi.mock('vue-router', () => ({ useRoute: () => route, useRouter: () => ({ replace }) }))
vi.mock('@/components/business/settings/system/LicenseAndVersionSection.vue', () => ({ default: {} }))
vi.mock('@/components/business/settings/system/OutboundProxySection.vue', () => ({ default: {} }))
vi.mock('@/components/business/settings/system/LoginBackgroundSection.vue', () => ({ default: {} }))

const { profile, calendar } = vi.hoisted(() => ({ profile: vi.fn(), calendar: vi.fn() }))
vi.mock('@/api/systemSettings', () => ({ fetchRuntimeMemoryProfile: profile }))
vi.mock('@/api/v218Ops', () => ({ fetchSchedulerCalendar: calendar }))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ permissions: [TASK_READ] }) }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast: { error: vi.fn() } }) }))

let app: ReturnType<typeof renderer.createApp>
async function mount(component: Component) {
  app = renderer.createApp({ ...component, render: () => null })
  app.provide(ssrContextKey, {})
  const vm = app.mount(root)
  await Promise.resolve()
  await nextTick()
  return renderToString(createSSRApp({ ...component, setup: () => vm.$.setupState }))
}
afterEach(() => { app?.unmount() })

it.each([['host', '宿主机已用'], ['cgroup_v2', '容器已用']])('labels memory usage for %s', async (source, label) => {
  profile.mockResolvedValueOnce({
    mode: 'auto', resolved_tier: 'balanced', memory_limit_source: source,
    process_rss_bytes: 208 * 1024 ** 2, memory_usage_pct: 46.2, effective_cache_kib_per_conn: 4096,
  })
  const html = await mount(RuntimeMemoryProfileCard)
  expect(html).toContain('控制面实占 208.0 MB')
  expect(html).toContain(label + ' 46.2%')
  expect(html).not.toContain('RSS')
})

it('places memory controls above cache maintenance only in the cache tab', () => {
  const logs = readFileSync('src/pages/OperationLogsPage.vue', 'utf8')
  const system = readFileSync('src/components/business/settings/system/SystemMaintenanceSection.vue', 'utf8')
  expect(logs).toMatch(/<div v-if="activeTab === 'cache'"[^>]*>\s*<RuntimeMemoryProfileCard \/>\s*<CacheSection \/>/)
  expect(system).not.toContain('RuntimeMemoryProfileCard')
  expect(system).toContain('<LicenseAndVersionSection />')
})

it('routes the memory shortcut through the legacy system link to cache maintenance', async () => {
  const shortcut = SETTINGS_SEARCH_SHORTCUTS.find(item => item.label === '内存与缓存档位')
  expect(shortcut).toBeDefined()
  if (shortcut?.path) {
    expect(shortcut).toMatchObject({ tabLabel: '运维与日志', path: '/logs?tab=cache' })
    return
  }
  expect(shortcut?.section).toBe('system')
  route.query = { section: shortcut?.section, sub: shortcut?.sub }
  app = renderer.createApp({ ...SystemMaintenanceSection, render: () => null })
  app.provide(ssrContextKey, {})
  app.mount(root)
  expect(replace).toHaveBeenCalledWith('/logs?tab=cache')
})

it('prefers server labels and formats older triggers while retaining raw tooltips', async () => {
  calendar.mockResolvedValueOnce({ jobs: [
    { id: 'workflow:1', name: '工作流：入库', trigger: 'custom', trigger_label: '每天 04:50' },
    { id: 'poll', name: '轮询', trigger: 'interval[1:30:00]' },
    { id: 'sync', name: '同步', trigger: "cron[minute='3-59/10']" },
    { id: 'weekly', name: '周报', trigger: 'cron[7 8 * * mon]' },
    { id: 'cleanup', name: '清理', trigger: "cron[minute='11,41']" },
  ] })
  const html = await mount(SchedulerCalendarSection)
  for (const text of ['工作流：入库', '每天 04:50', '每 1 小时 30 分钟', '每 10 分钟（第 3 分起）', '每周一 08:07', '每小时第 11、41 分']) {
    expect(html).toContain(text)
  }
  expect(html).toContain('title="workflow:1"')
  expect(html).toContain('title="custom">每天 04:50')
})
