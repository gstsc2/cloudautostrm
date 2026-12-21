import { describe, expect, it, vi } from 'vitest'
import { createSSRApp, ref } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { createMemoryHistory, createRouter } from 'vue-router'
import { APP_NAV_ITEMS, filterVisibleNavItems, isNavGroupActive, isNavPathActive } from '@/constants/navigation'
import { filterQuickCommands } from '@/constants/quickCommands'
import { TASK_READ } from '@/constants/permissions'
import { appRoutes, redirectLegacyRouting } from '@/router/routes'
import Dl302Section from '@/components/business/settings/Dl302Section.vue'

vi.mock('@/components/business/settings/dl302/useDl302State', () => ({
  DL302_CTX_KEY: Symbol(),
  useDl302State: () => ({
    loading: ref(true), POLICY_SUB_TABS: [], policySubTab: ref('routes'),
    hasUnsavedChanges: ref(false),
  }),
}))
vi.mock('@/api/http', () => ({ http: {} }))

describe('网盘 → 分流与风控', () => {
  it('shows a single active drive entry, with the same permission in navigation and search', () => {
    const group = APP_NAV_ITEMS.find(item => item.id === 'group-drives')!
    expect(group.children?.slice(0, 3).map(item => item.path)).toEqual(['/drives', '/drives/routing', '/drives/strm'])
    expect(group.children?.[1]).toMatchObject({
      id: 'drives-routing', label: '分流与风控', mobileLabel: '分流风控', permission: TASK_READ, tour: 'nav-drives-routing',
    })
    expect(isNavGroupActive('/drives/routing', group)).toBe(true)
    expect(isNavPathActive('/drives/routing', '/drives')).toBe(false)
    expect(isNavPathActive('/drives/routing', '/drives/routing')).toBe(true)
    expect(filterVisibleNavItems([], group.children)).toEqual([])
    expect(filterQuickCommands('分流与风控', [TASK_READ]).map(item => item.to)).toEqual(['/drives/routing'])
    expect(filterQuickCommands('分流与风控', [])).toEqual([])
  })

  it('redirects the old bookmark including query-only navigation from settings', async () => {
    const children = appRoutes[0].children!.filter(r => ['settings', 'DrivesRoutingRisk'].includes(String(r.name)))
    const router = createRouter({
      history: createMemoryHistory(),
      routes: children.map(r => ({ path: '/' + r.path, name: r.name, meta: r.meta, component: {} })),
    })
    router.beforeEach(redirectLegacyRouting)
    await router.push('/settings?section=dl302&sub=routes')
    expect(router.currentRoute.value.name).toBe('settings')
    await router.push('/settings?section=dl302&sub=routing')
    expect(router.currentRoute.value).toMatchObject({
      path: '/drives/routing', name: 'DrivesRoutingRisk', meta: { title: '分流与风控', permission: TASK_READ },
    })
  })

  it('keeps settings dl302 policy mode clean without redundant routing shortcut card', async () => {
    const router = createRouter({ history: createMemoryHistory(), routes: appRoutes })
    const html = await renderToString(createSSRApp(Dl302Section, { mode: 'policy' }).use(router))
    expect(html).not.toContain('前往分流与风控')
    expect(html).not.toContain('workbench-multi-account-topology')
  })
})
