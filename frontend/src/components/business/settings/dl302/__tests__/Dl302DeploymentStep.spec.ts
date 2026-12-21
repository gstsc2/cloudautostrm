import { afterEach, describe, expect, it, vi } from 'vitest'
import { createSSRApp, nextTick, reactive, ssrContextKey } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { renderer, root } from './workbenchHost'
import Dl302DeploymentStep from '../Dl302DeploymentStep.vue'
import { fetchEdgeFleetDashboard } from '@/api/dl302Edge'
import type { RoutingDeployment, RoutingWorkbenchV2 } from '@/types/dl302'

vi.mock('@/api/dl302Edge', () => ({ fetchEdgeFleetDashboard: vi.fn() }))

let app: ReturnType<typeof renderer.createApp>

async function mountStep(
  maxStreams: number,
  maxMbps: number,
  environment: RoutingDeployment['environment'] = 'home_nas',
  extra: Partial<RoutingDeployment> = {},
) {
  const deployment = reactive<RoutingDeployment>({
    environment,
    expected_viewers: 3,
    verified_home_egress: environment === 'home_nas',
    trusted_proxy_cidrs: [],
    proxy: { enabled_drives: ['quark'], max_streams: maxStreams, max_mbps: maxMbps },
    ...extra,
  })
  const state = {
    policy_v2: { deployment, account_topology: [] },
    provider_capabilities: { quark: {} },
    proxy_detection: { requires_confirmation: false, egress_trust: 'direct_verified', suggested_cidr: '' },
    go_snapshot_synced: true,
    saved_revision: 1,
    applied_go_revision: 1,
  } as unknown as RoutingWorkbenchV2

  app = renderer.createApp({ ...Dl302DeploymentStep, render: () => null }, { modelValue: deployment, state, trusted: [] })
  app.provide(ssrContextKey, {})
  const vm = app.mount(root)
  const render = async () => {
    await nextTick()
    return renderToString(createSSRApp({ ...Dl302DeploymentStep, setup: () => vm.$.setupState }, { modelValue: deployment, state, trusted: [] }))
  }
  await vi.waitFor(() => expect(fetchEdgeFleetDashboard).toHaveBeenCalled())
  await Promise.resolve()
  return { deployment, render }
}

afterEach(() => {
  app?.unmount()
  vi.resetAllMocks()
})

describe('Dl302DeploymentStep v3.5.2 per-node quota and LAN exemption', () => {
  it('removes legacy equal-split banner and shows independent fleet concurrency summary', async () => {
    vi.mocked(fetchEdgeFleetDashboard).mockResolvedValueOnce({
      fleet_summary: {
        total_nodes: 2,
        enabled_nodes: 2,
        fleet_allocated_streams: 24,
        fleet_stream_cap: 64,
      },
    } as any)

    const { deployment, render } = await mountStep(8, 30)
    const html = await render()
    expect(html).not.toContain('proxy-edge-split-banner')
    expect(html).not.toContain('本机约分得')
    expect(html).toContain('本机外网中转带宽上限（Mbps）')
    expect(html).toContain('本机最大同时中转路数')
    expect(html).toContain('不会再去平分边缘云节点的带宽')
    expect(html).toContain('data-testid="fleet-concurrency-summary"')
    expect(html).toContain('24 / 64')
    expect(html).toContain('剩余 40 路')

    deployment.proxy.max_mbps = 0
    deployment.proxy.max_streams = 0
    const pureEdgeHtml = await render()
    expect(pureEdgeHtml).toContain('data-testid="pure-edge-origin-banner"')
    expect(pureEdgeHtml).toContain('本机零中转模式')
    expect(pureEdgeHtml).not.toContain('role="alert"')
  })

  it('shows lan_bandwidth_exempt toggle only in home_nas and hides it in cloud VPS modes', async () => {
    vi.mocked(fetchEdgeFleetDashboard).mockRejectedValue(new Error('403'))

    const home = await mountStep(8, 300, 'home_nas', { lan_exempt_cidrs: ['192.168.9.0/24'] })
    const homeHtml = await home.render()
    expect(homeHtml).toContain('data-testid="lan-bandwidth-exempt-toggle"')
    expect(homeHtml).toContain('家里局域网播放不限速')
    expect(homeHtml).toContain('192.168.9.0/24')
    expect(homeHtml).not.toContain('proxy-edge-split-banner')
    app.unmount()

    const revproxy = await mountStep(8, 300, 'cloud_vps_proxy')
    const revproxyHtml = await revproxy.render()
    expect(revproxyHtml).not.toContain('data-testid="lan-bandwidth-exempt-card"')
    app.unmount()

    const pure = await mountStep(0, 0, 'cloud_vps')
    const pureHtml = await pure.render()
    expect(pureHtml).not.toContain('data-testid="lan-bandwidth-exempt-card"')
  })

  it('warns on broad private trusted proxy CIDRs and rejects malformed or /0 lan_exempt_cidrs', async () => {
    vi.mocked(fetchEdgeFleetDashboard).mockRejectedValue(new Error('403'))
    const deployment = reactive<RoutingDeployment>({
      environment: 'home_nas',
      expected_viewers: 3,
      verified_home_egress: true,
      trusted_proxy_cidrs: ['192.168.9.0/24'],
      lan_exempt_cidrs: ['0.0.0.0/0'],
      proxy: { enabled_drives: ['quark'], max_streams: 8, max_mbps: 300 },
    })
    const state = {
      policy_v2: { deployment, account_topology: [] },
      provider_capabilities: { quark: {} },
      proxy_detection: { requires_confirmation: false, egress_trust: 'direct_verified', suggested_cidr: '' },
      go_snapshot_synced: true,
      saved_revision: 1,
      applied_go_revision: 1,
    } as unknown as RoutingWorkbenchV2

    app = renderer.createApp({ ...Dl302DeploymentStep, render: () => null }, {
      modelValue: deployment,
      trustedText: '192.168.9.0/24',
      state,
      trusted: ['192.168.9.0/24'],
    })
    app.provide(ssrContextKey, {})
    const vm = app.mount(root)
    await vi.waitFor(() => expect(fetchEdgeFleetDashboard).toHaveBeenCalled())
    await nextTick()
    const html = await renderToString(createSSRApp({ ...Dl302DeploymentStep, setup: () => vm.$.setupState }, {
      modelValue: deployment,
      trustedText: '192.168.9.0/24',
      state,
      trusted: ['192.168.9.0/24'],
    }))
    expect(html).toContain('data-testid="deployment-broad-cidr-warning"')
    expect(html).toContain('192.168.9.0/24')
    expect(html).toContain('data-testid="lan-exempt-cidrs-error"')
    expect(html).toContain('0.0.0.0/0')
  })
})
