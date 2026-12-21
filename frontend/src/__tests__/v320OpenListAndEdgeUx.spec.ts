import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { describe, expect, it, vi } from 'vitest'
import * as realVue from 'vue'
import { createSSRApp, defineComponent, h } from 'vue'
import { renderToString } from 'vue/server-renderer'
import * as edgeSnippetHelpers from '@/components/business/settings/dl302/edgeSnippetHelpers'
import {
  buildEdgeInvalidateWebhookUrl,
  buildStrmEdgeBootstrapSnippet,
  isLoopbackHostOrUrl,
  shellQuote,
} from '@/components/business/settings/dl302/edgeSnippetHelpers'

const SRC_ROOT = path.resolve(__dirname, '..')

function loadSfc(sfcPath: string, mocks: Record<string, unknown>) {
  const source = fs.readFileSync(sfcPath, 'utf8')
  const { descriptor } = parse(source, { filename: sfcPath })
  const compiled = compileScript(descriptor, {
    id: path.basename(sfcPath, '.vue') + '_v320_o2',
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

describe('EDGE-INV-1: strmedge 1-minute bootstrap helpers', () => {
  it.each([
    { proxyPort: 8097, adminPort: 8098 },
    { proxyPort: 18097, adminPort: 18098 },
  ])('sets up Docker storage and admin access on port $adminPort without a callback', ({ proxyPort, adminPort }) => {
    const options = {
      pairingToken: 'tok-abc-123',
      nodeName: 'edge-01',
      image: 'strmedge:latest',
      proxyPort,
      adminPort,
      edgeHost: '',
    }
    const compose = buildStrmEdgeBootstrapSnippet({ ...options, kind: 'compose' })
    expect(compose).toContain(`- "${adminPort}:${adminPort}"`)
    expect(compose).toContain('- ./strmedge-data:/data')
    expect(compose).toContain('TZ: "Asia/Shanghai"')
    expect(compose).toContain('STRMEDGE_DB: "/data/strmedge.db"')
    expect(compose).toContain(`STRMEDGE_PROXY_ADDR: ":${proxyPort}"`)
    expect(compose).toContain(`STRMEDGE_ADMIN_ADDR: ":${adminPort}"`)
    expect(compose).toContain('STRMEDGE_ADMIN_TOKEN: "请改成你自己的16位强密码"')
    expect(compose).toContain('STRMEDGE_PAIR_TOKEN: "tok-abc-123"')

    const docker = buildStrmEdgeBootstrapSnippet({ ...options, kind: 'docker' })
    expect(docker).toContain(`-p ${adminPort}:${adminPort}`)
    expect(docker).toContain('-v ./strmedge-data:/data')
    expect(docker).toContain('-e TZ=Asia/Shanghai')
    expect(docker).toContain('-e STRMEDGE_DB=/data/strmedge.db')
    expect(docker).toContain(`-e STRMEDGE_PROXY_ADDR=:${proxyPort}`)
    expect(docker).toContain(`-e STRMEDGE_ADMIN_ADDR=:${adminPort}`)
    expect(docker).toContain("-e STRMEDGE_ADMIN_TOKEN='请改成你自己的16位强密码'")
    expect(docker).toContain("-e STRMEDGE_PAIR_TOKEN='tok-abc-123'")
    for (const snippet of [compose, docker]) {
      expect(snippet).not.toMatch(/STRMEDGE_(WEBHOOK|ADMIN)_URL/)
      expect(snippet).not.toContain('chown')
    }
  })

  it('escapes unsafe shell and YAML characters safely without command injection', () => {
    const evilName = `hk'$(rm -rf /)";\nfoo`
    const quoted = shellQuote(evilName)
    expect(quoted).not.toContain('\n')
    expect(quoted).toBe(`'hk'\\''$(rm -rf /)";foo'`)

    const dockerCmd = buildStrmEdgeBootstrapSnippet({
      kind: 'docker',
      pairingToken: 'tok-abc-123',
      nodeName: evilName,
      image: 'my.reg/strmedge:v1.2',
      proxyPort: 8097,
      adminPort: 8098,
      edgeHost: '100.64.0.8',
    })
    expect(dockerCmd).toContain(`STRMEDGE_NODE_NAME='hk'\\''$(rm -rf /)";foo'`)
    expect(dockerCmd).toContain(`STRMEDGE_WEBHOOK_URL='http://100.64.0.8:8098/api/edge/invalidate'`)
    expect(dockerCmd).toContain(`STRMEDGE_ADMIN_URL='http://100.64.0.8:8098'`)
    expect(dockerCmd).not.toContain(':8097/internal/cache/invalidate')
    expect(dockerCmd).not.toContain('ghcr.io/strmedge/strmedge:v1.1.0')

    const composeYaml = buildStrmEdgeBootstrapSnippet({
      kind: 'compose',
      pairingToken: 'tok-abc-123',
      nodeName: 'edge: "quoted" #comment',
      image: 'my.reg/strmedge:v1.2',
      proxyPort: 18097,
      adminPort: 18098,
      edgeHost: 'edge.example.com',
    })
    expect(composeYaml).toContain('STRMEDGE_PROXY_ADDR: ":18097"')
    expect(composeYaml).toContain('STRMEDGE_ADMIN_ADDR: ":18098"')
    expect(composeYaml).toContain('STRMEDGE_WEBHOOK_URL: "http://edge.example.com:18098/api/edge/invalidate"')
    expect(composeYaml).toContain('STRMEDGE_ADMIN_URL: "http://edge.example.com:18098"')
    expect(composeYaml).toContain('STRMEDGE_NODE_NAME: "edge: \\"quoted\\" #comment"')

    const binaryCmd = buildStrmEdgeBootstrapSnippet({
      kind: 'binary',
      pairingToken: 'tok-abc-123',
      nodeName: 'bare-metal-01',
      image: 'strmedge:latest',
      proxyPort: 9097,
      adminPort: 9098,
      edgeHost: '192.168.10.20',
    })
    expect(binaryCmd).toContain(`STRMEDGE_PROXY_ADDR=':9097'`)
    expect(binaryCmd).toContain(`STRMEDGE_ADMIN_ADDR=':9098'`)
    expect(binaryCmd).toContain(`STRMEDGE_WEBHOOK_URL='http://192.168.10.20:9098/api/edge/invalidate'`)
    expect(binaryCmd).not.toContain('STRMEDGE_ADMIN_TOKEN')
  })

  it('blocks 127.0.0.1 / localhost / ::1 loopback addresses', () => {
    for (const addr of ['127.0.0.1', 'http://127.0.0.1:8098', 'localhost', 'http://localhost:5116', '::1', '0.0.0.0']) {
      expect(isLoopbackHostOrUrl(addr)).toBe(true)
      const built = buildEdgeInvalidateWebhookUrl(addr, 8098)
      expect(built.error).toBeTruthy()
      expect(built.webhookUrl).toBe('')
    }
    const ok = buildEdgeInvalidateWebhookUrl('100.64.0.8', 8098)
    expect(ok.error).toBeNull()
    expect(ok.webhookUrl).toBe('http://100.64.0.8:8098/api/edge/invalidate')
    expect(ok.adminUrl).toBe('http://100.64.0.8:8098')
  })
})

describe('O2 UI: OpenListDriveForm & EdgeNodeDialog contracts', () => {
  it('renders OpenListDriveForm with readonly tip, filters root "/" out of whitelist, and has zero allow_root_scan', async () => {
    const OpenListDriveForm = loadSfc(
      path.join(SRC_ROOT, 'components/business/settings/OpenListDriveForm.vue'),
      {
        '@/composables/useToast': { useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) },
        '@/api/openlistDrivePlugin': { listOpenListMounts: vi.fn() },
      },
    )
    const configData: Record<string, any> = {
      base_url: 'http://192.168.1.50:5244',
      mount_whitelist: ['/', '/pikpak/movies'],
      transport_mode: 'auto',
      link_ttl_sec: 600,
    }
    const app = createSSRApp({
      render: () => h(OpenListDriveForm, { configData }),
    })
    const html = await renderToString(app)
    expect(html).toContain('openlist-readonly-tip')
    expect(html).toContain('/pikpak/movies')
    expect(html).not.toContain('allow_root_scan')

    const sfc = fs.readFileSync(
      path.join(SRC_ROOT, 'components/business/settings/OpenListDriveForm.vue'),
      'utf8',
    )
    expect(sfc).not.toContain('allow_root_scan')
    expect(sfc).toContain("norm === '/'")
    expect(sfc).toContain('onBeforeUnmount')
  })

  function loadEdgeDialog(overrides: Record<string, unknown> = {}) {
    return loadSfc(
      path.join(SRC_ROOT, 'components/business/settings/dl302/EdgeNodeDialog.vue'),
      {
        '@/lib/useModalLeaveGuard': { useModalLeaveGuard: vi.fn() },
        '@/lib/clipboard': { copyToClipboard: vi.fn() },
        '@/composables/useToast': { useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) },
        '@/lib/driveAuth': { extractErrorMessage: (_e: any, fb: string) => fb },
        '@/api/openlistDrivePlugin': {
          fetchOpenListDrivePluginStatus: vi.fn().mockResolvedValue({ feature_enabled: false, plugin_enabled: false }),
        },
        '@/api/edgeGateway': {
          fetchEdgeNodes: vi.fn().mockResolvedValue([]),
          createEdgePairing: vi.fn(),
          createEdgeNode: vi.fn(),
          updateEdgeNode: vi.fn(),
          deleteEdgeNode: vi.fn(),
          rotateEdgeNodeSecret: vi.fn(),
        },
        '@/components/business/settings/dl302/edgeSnippetHelpers': edgeSnippetHelpers,
        ...overrides,
      },
    )
  }

  it('copies the two preparation lines separately in both Docker modes only', async () => {
    const copyToClipboard = vi.fn().mockResolvedValue(true)
    let modalContent!: () => realVue.VNode[]
    const EdgeNodeDialog = loadEdgeDialog({
      '@/lib/clipboard': { copyToClipboard },
      '@/api/edgeGateway': {
        fetchEdgeNodes: vi.fn().mockResolvedValue([]),
        createEdgePairing: vi.fn().mockResolvedValue({ pairing_token: 'test-pair-token' }),
      },
      '@/components/ui/BaseModal.vue': defineComponent({
        setup(_, { slots }) {
          modalContent = slots.default!
          return () => h('div', modalContent())
        },
      }),
    })

    // Read the current slot after each click so the test exercises the dialog's own handlers.
    async function click(label: string) {
      const nodes = [...modalContent()]
      for (const node of nodes) {
        if (node.props?.onClick && (await renderToString(node)).includes(label)) {
          await node.props.onClick()
          return
        }
        if (Array.isArray(node.children)) nodes.push(...node.children.filter(realVue.isVNode))
      }
      throw new Error(`Missing button: ${label}`)
    }

    vi.useFakeTimers()
    try {
      await renderToString(h(EdgeNodeDialog, { open: true, mode: 'pairing' }))
      await click('生成 10 分钟一次性配对码')
      for (const [mode, prefix] of [['docker-compose.yml', 'services:'], ['docker run', 'docker run -d']]) {
        await click(mode)
        const html = await renderToString(h('div', modalContent()))
        expect(html).toContain('数据库权限错误 14')
        expect(html).toContain('16 位以上强密码')
        await click('复制准备命令')
        expect(copyToClipboard).toHaveBeenLastCalledWith(
          'mkdir -p ./strmedge-data &&\nchown -R 10001:10001 ./strmedge-data && chmod 700 ./strmedge-data',
        )
        await click('复制部署命令')
        const snippet = copyToClipboard.mock.lastCall?.[0]
        expect(snippet).toContain(prefix)
        expect(snippet).toContain('test-pair-token')
        expect(snippet).not.toContain('chown')
      }
      await click('二进制直接启动')
      const binary = await renderToString(h('div', modalContent()))
      expect(binary).not.toContain('复制准备命令')
      expect(binary).not.toContain('strmedge-data')
    } finally {
      vi.useRealTimers()
    }
  })

  it('hides openlist in EdgeNodeDialog drive whitelist by default and enforces handshake polling cleanup', async () => {
    const EdgeNodeDialog = loadEdgeDialog()
    const app = createSSRApp({
      render: () => h(EdgeNodeDialog, { open: true, mode: 'create' }),
    })
    const html = await renderToString(app)
    expect(html).not.toContain('OpenList 边缘盘')

    const sfc = fs.readFileSync(
      path.join(SRC_ROOT, 'components/business/settings/dl302/EdgeNodeDialog.vue'),
      'utf8',
    )
    expect(sfc).not.toContain('ghcr.io/strmedge/strmedge:v1.1.0')
    expect(sfc).not.toContain('/internal/cache/invalidate')
    expect(sfc).not.toContain('/api/dl302/edge/nodes')
    expect(sfc).toContain('fetchEdgeNodes')
    expect(sfc).toContain('!prePairNodeIds.value.has(n.node_id)')
    expect(sfc).toContain('stopHandshakePolling()')
    expect(sfc).toContain('onBeforeUnmount')
  })
})
