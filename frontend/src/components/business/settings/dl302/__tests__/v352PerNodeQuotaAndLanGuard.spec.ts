import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { describe, expect, it, vi } from 'vitest'
import * as realVue from 'vue'
import { createSSRApp, defineComponent, h } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { buildRoutingPolicy, proxyBudgetError } from '../routingPolicy'
import {
  findBroadPrivateCidrs,
  findInvalidLanExemptCidrs,
  normalizeProxyDetectionItems,
} from '../proxyDetectionHelpers'
import Dl302ProxyDetection from '../Dl302ProxyDetection.vue'
import EdgeFleetDashboardCards from '../EdgeFleetDashboardCards.vue'
import * as edgeSnippetHelpers from '../edgeSnippetHelpers'
import type { RoutingDeployment, RoutingPolicyV2, RoutingWorkbenchV2 } from '@/types/dl302'

const DL302_DIR = path.resolve(__dirname, '..')

function loadSfc(sfcPath: string, mocks: Record<string, unknown>) {
  const source = fs.readFileSync(sfcPath, 'utf8')
  const { descriptor } = parse(source, { filename: sfcPath })
  const compiled = compileScript(descriptor, {
    id: path.basename(sfcPath, '.vue') + '_v352',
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
  const stubEl = defineComponent({
    name: 'StubEl',
    setup(_p, { slots, attrs }) {
      return () => h('div', attrs, slots.default?.())
    },
  })
  const customRequire = (id: string): unknown => {
    if (id === 'vue') return realVue
    if (id === 'lucide-vue-next') return iconProxy
    if (id in mocks) return mocks[id]
    if (id.startsWith('@/components/ui/')) {
      return new Proxy(
        { default: stubEl },
        { get: (t, p) => (p === '__esModule' ? true : (t as any)[p] ?? stubEl) },
      )
    }
    throw new Error(`Unexpected require in test: ${id}`)
  }
  const mod: { exports: Record<string, any> } = { exports: {} }
  const fn = new Function('require', 'module', 'exports', outputText)
  fn(customRequire, mod, mod.exports)
  return mod.exports.default
}

describe('v3.5.2 routingPolicy::proxyBudgetError and buildRoutingPolicy', () => {
  const baseDeployment = (streams: number, mbps: number, drives = ['quark']): RoutingDeployment => ({
    environment: 'home_nas',
    expected_viewers: 2,
    verified_home_egress: true,
    trusted_proxy_cidrs: [],
    proxy: { enabled_drives: drives, max_streams: streams, max_mbps: mbps, lan_bandwidth_exempt: true },
    lan_exempt_cidrs: [' 192.168.9.0/24 ', ''],
  })

  it('allows pure edge mode (0/0) even when enabled_drives is non-empty', () => {
    expect(proxyBudgetError(baseDeployment(0, 0, ['quark', '115']))).toBe('')
  })

  it('blocks half-zero budgets with plain-Chinese message', () => {
    expect(proxyBudgetError(baseDeployment(0, 100))).toContain('都填为 0')
    expect(proxyBudgetError(baseDeployment(4, 0))).toContain('都填为 0')
  })

  it('blocks out-of-range integers', () => {
    expect(proxyBudgetError(baseDeployment(65, 100))).toContain('0 到 64')
    expect(proxyBudgetError(baseDeployment(4, 10001))).toContain('0 到 10000')
  })

  it('preserves lan_bandwidth_exempt and trimmed lan_exempt_cidrs in home_nas', () => {
    const dep = baseDeployment(0, 0, ['quark'])
    const policy = buildRoutingPolicy(
      { policy_v2: { schema_version: 2, revision: 1, deployment: dep, drive_packs: {}, account_topology: [] } as RoutingPolicyV2 },
      dep,
      new Map(),
      {},
    )
    expect(policy.deployment.proxy.lan_bandwidth_exempt).toBe(true)
    expect(policy.deployment.lan_exempt_cidrs).toEqual(['192.168.9.0/24'])
  })
})

describe('v3.5.2 Dl302ProxyDetection plain-Chinese kinds', () => {
  it('renders all four diagnostic kinds and hides quick-trust when can_quick_trust is false', async () => {
    const state = {
      proxy_detection: {
        viewer_egress: '',
        egress_trust: 'unknown',
        suggested_cidr: '',
        requires_confirmation: false,
        impact_note: '',
        detected_proxies: [
          { cidr: '192.168.9.122/32', kind: 'untrusted_proxy_with_xff', hit_count: 3, can_quick_trust: true },
          { cidr: '192.168.9.200/32', kind: 'untrusted_domain_via_private_peer', sample_host: 'emby.example.com', can_quick_trust: false },
          { cidr: '172.17.0.1/32', kind: 'docker_bridge_gateway', can_quick_trust: false },
          { cidr: '192.168.9.10/32', kind: 'trusted_proxy_missing_xff', can_quick_trust: false },
        ],
      },
    } as unknown as RoutingWorkbenchV2

    const html = await renderToString(createSSRApp({
      render: () => h(Dl302ProxyDetection, { state, trusted: ['192.168.9.10/32'] }),
    }))

    expect(html).toContain('检测到反向代理 192.168.9.122/32 正在转发真实访客地址')
    expect(html).toContain('proxy-detection-trust-192.168.9.122/32')
    expect(html).toContain('一键信任该反代')

    expect(html).toContain('emby.example.com')
    expect(html).toContain('已自动按外网宽带上限保护')
    expect(html).not.toContain('proxy-detection-trust-192.168.9.200/32')

    expect(html).toContain('容器网桥网关 172.17.0.1/32')
    expect(html).toContain('局域网免限速已自动暂停')
    expect(html).not.toContain('proxy-detection-trust-172.17.0.1/32')

    expect(html).toContain('已信任的反向代理 192.168.9.10/32 未发送真实访客地址')
    expect(html).not.toContain('proxy-detection-trust-192.168.9.10/32')
  })

  it('detects broad private CIDRs accurately including /24 while allowing /32 and /128', () => {
    expect(findBroadPrivateCidrs([
      '192.168.9.122/32',
      '192.168.9.0/30',
      '192.168.9.0/24',
      '10.0.0.0/8',
      '10.20.0.0/16',
      '172.16.0.0/12',
      '172.20.0.0/24',
      '172.15.0.0/16',
      '172.32.0.0/16',
      '192.168.0.0/16',
      '203.0.113.0/24',
      'fd00::1/128',
    ])).toEqual([
      '192.168.9.0/24',
      '10.0.0.0/8',
      '10.20.0.0/16',
      '172.16.0.0/12',
      '172.20.0.0/24',
      '192.168.0.0/16',
    ])
    expect(findBroadPrivateCidrs(['192.168.9.122/32', '::1/128'])).toEqual([])
  })

  it('validates lan_exempt_cidrs and rejects malformed CIDRs or /0', () => {
    expect(findInvalidLanExemptCidrs(['192.168.9.0/24', '10.0.0.1/32', 'fd00::/64', '192.168.9.10'])).toEqual([])
    expect(findInvalidLanExemptCidrs(['0.0.0.0/0', '::/0', '999.1.1.1/24', '192.168.1.0/33', 'not-a-cidr']))
      .toEqual(['0.0.0.0/0', '::/0', '999.1.1.1/24', '192.168.1.0/33', 'not-a-cidr'])
  })

  it('deduplicates detected_proxies (including peer_cidr) against legacy suggested_cidr and playback_suggested_cidrs', async () => {
    const state = {
      proxy_detection: {
        viewer_egress: '192.168.9.122',
        egress_trust: 'ambiguous',
        suggested_cidr: '192.168.9.122/32',
        requires_confirmation: true,
        source: 'playback_telemetry',
        playback_suggested_cidrs: ['192.168.9.122/32', '192.168.9.200/32', '192.168.9.201/32'],
        impact_note: '',
        detected_proxies: [
          { cidr: '192.168.9.122/32', kind: 'untrusted_proxy_with_xff', hit_count: 4, can_quick_trust: true },
          { peer_cidr: '192.168.9.200/32', kind: 'untrusted_domain_via_private_peer', sample_host: 'emby.example.com', can_quick_trust: false },
        ],
      },
    } as unknown as RoutingWorkbenchV2

    const items = normalizeProxyDetectionItems(state.proxy_detection, [])
    expect(items.map((i) => i.cidr)).toEqual(['192.168.9.122/32', '192.168.9.200/32', '192.168.9.201/32'])

    const html = await renderToString(createSSRApp({
      render: () => h(Dl302ProxyDetection, { state, trusted: [] }),
    }))
    expect(html.match(/192\.168\.9\.122\/32/g)?.length).toBeGreaterThanOrEqual(1)
    expect(html.match(/proxy-detection-trust-192\.168\.9\.122\/32/g)).toHaveLength(1)
    expect(html.match(/proxy-detection-item-untrusted_proxy_with_xff/g)).toHaveLength(1)
    expect(html.match(/proxy-detection-item-legacy/g)).toHaveLength(1)
    expect(html).toContain('proxy-detection-trust-192.168.9.201/32')
    expect(html).not.toContain('proxy-detection-trust-192.168.9.200/32')
  })

  it('skips already-trusted entries except trusted_proxy_missing_xff', () => {
    const items = normalizeProxyDetectionItems({
      detected_proxies: [
        { cidr: '192.168.9.122/32', kind: 'untrusted_proxy_with_xff' },
        { cidr: '192.168.9.122/32', kind: 'trusted_proxy_missing_xff' },
      ],
    }, ['192.168.9.122/32'])
    expect(items).toHaveLength(1)
    expect(items[0].kind).toBe('trusted_proxy_missing_xff')
    expect(items[0].can_quick_trust).toBe(false)
  })
})

describe('v3.5.2 Dl302ReverseProxyPanel security fix', () => {
  it('removes dangerous bulk private CIDR button and warns when broad private CIDRs exist', () => {
    const src = fs.readFileSync(path.join(DL302_DIR, 'Dl302ReverseProxyPanel.vue'), 'utf8')
    expect(src).not.toContain('applyLanTrustedPreset')
    expect(src).not.toContain('reverse-proxy-trusted-preset-lan-btn')
    expect(src).not.toContain('填入常见内网段')
    expect(src).toContain('reverse-proxy-broad-cidr-warning')
    expect(src).toContain('findBroadPrivateCidrs')
    expect(src).toContain('192.168.9.122/32')
  })
})

describe('v3.5.2 EdgeNodeDialog per-node independent quota', () => {
  function loadDialog(updateEdgeNode = vi.fn(), createEdgeNode = vi.fn()) {
    const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn() }
    let modalContent!: () => realVue.VNode[]
    const Dialog = loadSfc(path.join(DL302_DIR, 'EdgeNodeDialog.vue'), {
      '@/lib/useModalLeaveGuard': { useModalLeaveGuard: vi.fn() },
      '@/lib/clipboard': { copyToClipboard: vi.fn() },
      '@/composables/useToast': { useToast: () => ({ toast }) },
      '@/lib/driveAuth': { extractErrorMessage: (_e: any, fb: string) => fb },
      '@/api/openlistDrivePlugin': {
        fetchOpenListDrivePluginStatus: vi.fn().mockResolvedValue({ feature_enabled: false, plugin_enabled: false }),
      },
      '@/api/edgeGateway': {
        fetchEdgeNodes: vi.fn().mockResolvedValue([]),
        createEdgePairing: vi.fn(),
        createEdgeNode,
        updateEdgeNode,
        deleteEdgeNode: vi.fn(),
        rotateEdgeNodeSecret: vi.fn(),
      },
      '@/components/business/settings/dl302/edgeSnippetHelpers': edgeSnippetHelpers,
      '@/components/ui/BaseModal.vue': defineComponent({
        setup(_, { slots }) {
          modalContent = slots.default!
          return () => h('div', modalContent())
        },
      }),
    })
    return { Dialog, toast, modalContent: () => modalContent() }
  }

  it('hides quota inputs for redirect_only and shows them for stream_headers', async () => {
    const { Dialog } = loadDialog()
    const redirectHtml = await renderToString(h(Dialog, {
      open: true,
      mode: 'edit',
      node: { node_id: 'n1', name: 'R1', scope: 'redirect_only', enabled: true },
    }))
    expect(redirectHtml).not.toContain('edge-node-quota-section')

    const proxyHtml = await renderToString(h(Dialog, {
      open: true,
      mode: 'edit',
      node: {
        node_id: 'n2',
        name: 'HK-200M',
        scope: 'stream_headers',
        enabled: true,
        max_proxy_mbps: 180,
        max_proxy_streams: 16,
      },
    }))
    expect(proxyHtml).toContain('edge-node-quota-section')
    expect(proxyHtml).toContain('该节点中转带宽上限（Mbps）')
    expect(proxyHtml).toContain('该节点最大同时中转路数')
    expect(proxyHtml).toContain('value="180"')
    expect(proxyHtml).toContain('value="16"')
  })

  it('rejects half-zero and half-empty quotas client-side and saves only changed fields', async () => {
    const updateEdgeNode = vi.fn().mockResolvedValue({})
    const { Dialog, modalContent } = loadDialog(updateEdgeNode)
    await renderToString(h(Dialog, {
      open: true,
      mode: 'edit',
      node: {
        node_id: 'n2',
        name: 'HK-200M',
        scope: 'stream_headers',
        enabled: true,
        max_proxy_mbps: 180,
        max_proxy_streams: 16,
      },
    }))

    function findByTestId(id: string): realVue.VNode | undefined {
      const queue = [...modalContent()]
      while (queue.length) {
        const node = queue.shift()!
        if (node.props?.['data-testid'] === id) return node
        if (Array.isArray(node.children)) queue.push(...node.children.filter(realVue.isVNode))
      }
      return undefined
    }

    // Half-zero
    findByTestId('edge-node-max-proxy-mbps')!.props!['onUpdate:modelValue']('0')
    let html = await renderToString(h('div', modalContent()))
    expect(html).toContain('edge-node-quota-error')
    expect(html).toContain('将两项都填为 0')

    // Half-empty
    findByTestId('edge-node-max-proxy-mbps')!.props!['onUpdate:modelValue']('')
    html = await renderToString(h('div', modalContent()))
    expect(html).toContain('需要同时填写')

    // Valid custom quota change (only mbps changed -> emit atomic pair with unchanged streams)
    findByTestId('edge-node-max-proxy-mbps')!.props!['onUpdate:modelValue']('220')
    html = await renderToString(h('div', modalContent()))
    expect(html).not.toContain('edge-node-quota-error')

    const queue = [...modalContent()]
    let saveBtn: realVue.VNode | undefined
    while (queue.length) {
      const node = queue.shift()!
      if (node.props?.onClick && (await renderToString(node)).includes('保存修改')) {
        saveBtn = node
        break
      }
      if (Array.isArray(node.children)) queue.push(...node.children.filter(realVue.isVNode))
    }
    await saveBtn!.props!.onClick()
    expect(updateEdgeNode).toHaveBeenCalledWith('n2', { max_proxy_mbps: 220, max_proxy_streams: 16 })
  })

  it('discloses main server inheritance and warns when quota_source is disabled with blank inputs', async () => {
    const { Dialog } = loadDialog()
    const html = await renderToString(h(Dialog, {
      open: true,
      mode: 'edit',
      node: {
        node_id: 'n3',
        name: 'SG-Inherited',
        scope: 'stream_headers',
        enabled: true,
        quota_source: 'disabled',
        max_proxy_mbps: null,
        max_proxy_streams: null,
      },
    }))
    expect(html).toContain('沿用主服务器的本机中转带宽与路数上限')
    expect(html).toContain('edge-node-quota-disabled-warning')
    expect(html).toContain('主服务器当前本机中转上限为 0')
  })
})

describe('v3.5.2 Dl302BasicDeploymentCard dirty state guard', () => {
  it('does not force dirty on home_nas with empty enabled_drives and watches joined lan_exempt_cidrs', () => {
    const src = fs.readFileSync(path.join(DL302_DIR, 'Dl302BasicDeploymentCard.vue'), 'utf8')
    expect(src).not.toContain('if (cur.proxy.enabled_drives.length === 0) return true')
    expect(src).not.toContain('保存后自动配齐：')
    expect(src).toContain("(state.value?.lan_exempt_cidrs ?? []).join('\\n')")
  })
})

describe('v3.5.2 EdgeFleetDashboardCards independent quota summary', () => {
  it('shows edge total bandwidth, origin status, fleet concurrency, and per-node quota badges without legacy wording', async () => {
    const dashboard = {
      ok: true,
      protocol: 'v1.2',
      deployment_mode: 'home_nas',
      fleet_summary: {
        total_nodes: 2,
        enabled_nodes: 2,
        online_nodes: 2,
        offline_nodes: 0,
        saturated_nodes: 0,
        active_sessions_total: 4,
        active_302_sessions_total: 2,
        active_proxy_sessions_total: 2,
        origin_fallback_total: 0,
        proxy_mbps_total: 90,
        redirect_estimated_mbps_total: 0,
        origin_proxy_mbps: 0,
        origin_proxy_streams: 0,
        edge_total_proxy_mbps: 630,
        edge_total_proxy_streams: 40,
        fleet_allocated_streams: 40,
        fleet_stream_cap: 64,
      },
      nodes: [
        {
          node_id: 'e1',
          name: 'HK-200M',
          scope: 'stream_headers',
          online_status: 'online',
          enabled: true,
          quota_source: 'custom',
          effective_max_proxy_mbps: 180,
          effective_max_proxy_streams: 16,
          allocated_quota: { max_mbps: 180, max_streams: 16, lease_until: 0 },
          live_metrics: { proxy_mbps: 90, active_302_sessions: 1, active_proxy_sessions: 2, resolve_p95_ms: 40, l1_hit_rate: 0.9, l2_hit_rate: 0.5, applied_policy_revision: 5, policy_in_sync: true },
        },
        {
          node_id: 'e2',
          name: 'SG-Paused',
          scope: 'stream_headers',
          online_status: 'online',
          enabled: true,
          quota_source: 'disabled',
          effective_max_proxy_mbps: 0,
          effective_max_proxy_streams: 0,
          allocated_quota: { max_mbps: 0, max_streams: 0, lease_until: 0 },
          live_metrics: { proxy_mbps: 0, bandwidth_utilization_pct: 0, active_302_sessions: 1, active_proxy_sessions: 0, resolve_p95_ms: 25, l1_hit_rate: 0.8, l2_hit_rate: 0.2, applied_policy_revision: 5, policy_in_sync: true },
        },
      ],
    } as any

    const html = await renderToString(createSSRApp(EdgeFleetDashboardCards, { dashboard, canWrite: false, pending: {} }))
    expect(html).toContain('边缘节点总带宽')
    expect(html).toContain('90 / 630 Mbps')
    expect(html).toContain('本机已关闭中转')
    expect(html).toContain('全集群并发分配')
    expect(html).toContain('40 / 64 路')
    expect(html).toContain('剩余 24 路')
    expect(html).toContain('独立配额')
    expect(html).toContain('已暂停中转')
    expect(html).not.toContain('源站自留')
    expect(html).not.toContain('总池')
  })
})
