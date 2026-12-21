import { afterEach, describe, expect, it, vi } from 'vitest'
import { createSSRApp, nextTick, reactive, ssrContextKey } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { renderer, root } from './workbenchHost'
import Dl302DeploymentStep from '../Dl302DeploymentStep.vue'
import { fetchEdgeNodes } from '@/api/edgeGateway'
import type { RoutingDeployment, RoutingWorkbenchV2 } from '@/types/dl302'

vi.mock('@/api/edgeGateway', () => ({ fetchEdgeNodes: vi.fn() }))

let app: ReturnType<typeof renderer.createApp>

async function mountStep(maxStreams: number, maxMbps: number) {
  const deployment = reactive<RoutingDeployment>({
    environment: 'home_nas',
    expected_viewers: 3,
    verified_home_egress: true,
    trusted_proxy_cidrs: [],
    proxy: { enabled_drives: ['quark'], max_streams: maxStreams, max_mbps: maxMbps },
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
  await vi.waitFor(() => expect(fetchEdgeNodes).toHaveBeenCalled())
  await Promise.resolve()
  return { deployment, render }
}

afterEach(() => {
  app?.unmount()
  vi.resetAllMocks()
})

describe('Dl302DeploymentStep edge bandwidth split banner', () => {
  it('shows live equal-split math when 1 enabled stream_headers edge node exists', async () => {
    vi.mocked(fetchEdgeNodes).mockResolvedValueOnce([
      { node_id: 'e1', name: 'VPS-1', enabled: true, scope: 'stream_headers' },
      { node_id: 'e2', name: 'Redirect-Only', enabled: true, scope: 'redirect_only' },
      { node_id: 'e3', name: 'Disabled-Proxy', enabled: false, scope: 'stream_headers' },
    ] as any)

    const { deployment, render } = await mountStep(64, 360)
    const html = await render()
    expect(html).toContain('data-testid="proxy-edge-split-banner"')
    expect(html).toContain('你当前有 2 台可中转机器（本机 + 1 台边缘云），这里填的是所有机器加起来的总上限：本机约分得 180 Mbps · 每台边缘云约分得 180 Mbps（约 22.5 MB/s）、32 路。（想让单台 200M 边缘云跑满约 180 Mbps，这里直接填 360 即可）')

    deployment.proxy.max_mbps = 200
    deployment.proxy.max_streams = 10
    const updatedHtml = await render()
    expect(updatedHtml).toContain('本机约分得 100 Mbps · 每台边缘云约分得 100 Mbps（约 12.5 MB/s）、5 路。')
  })

  it('hides the banner when no enabled stream_headers edge nodes exist or fetch fails', async () => {
    vi.mocked(fetchEdgeNodes).mockResolvedValueOnce([
      { node_id: 'e1', name: 'Redirect-Only', enabled: true, scope: 'redirect_only' },
      { node_id: 'e2', name: 'Disabled', enabled: false, scope: 'stream_headers' },
    ] as any)
    const first = await mountStep(8, 300)
    expect(await first.render()).not.toContain('proxy-edge-split-banner')
    app.unmount()

    vi.mocked(fetchEdgeNodes).mockRejectedValueOnce(new Error('403'))
    const second = await mountStep(8, 300)
    expect(await second.render()).not.toContain('proxy-edge-split-banner')
  })
})
