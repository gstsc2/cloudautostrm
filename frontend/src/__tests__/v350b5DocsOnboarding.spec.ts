import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { describe, expect, it } from 'vitest'
import * as realVue from 'vue'
import { createSSRApp, defineComponent, h } from 'vue'
import { renderToString } from 'vue/server-renderer'

const SRC_ROOT = path.resolve(__dirname, '..')
const DOCS_PAGE_PATH = path.join(SRC_ROOT, 'pages', 'DocsPage.vue')

function loadDocsPageSfc() {
  const source = fs.readFileSync(DOCS_PAGE_PATH, 'utf8')
  const { descriptor } = parse(source, { filename: DOCS_PAGE_PATH })
  const compiled = compileScript(descriptor, {
    id: 'DocsPage_v350b5_onboarding',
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
  const BaseModalStub = defineComponent({
    name: 'BaseModal',
    props: ['open', 'title', 'subtitle', 'size', 'zClass', 'icon'],
    emits: ['update:open', 'close'],
    setup(props, { slots }) {
      // Keep the closed dialog's links available for checking their rendered destinations.
      return () => h('div', { hidden: !props.open }, slots.default?.())
    },
  })
  const mocks: Record<string, unknown> = {
    'vue-router': {
      useRoute: () => ({ hash: '', path: '/docs' }),
    },
    '@/components/ui/BaseModal.vue': { __esModule: true, default: BaseModalStub },
    '@/lib/clipboard': { copyToClipboard: async () => true },
  }
  const customRequire = (id: string): unknown => {
    if (id === 'vue') return realVue
    if (id === 'lucide-vue-next') return iconProxy
    if (id in mocks) return mocks[id]
    throw new Error(`Unmocked import in DocsPage test: ${id}`)
  }
  const mod: { exports: any } = { exports: {} }
  const fn = new Function('require', 'exports', 'module', outputText)
  fn(customRequire, mod.exports, mod)
  return { component: mod.exports.default, source }
}

async function renderDocs() {
  const { component, source } = loadDocsPageSfc()
  const app = createSSRApp(component)
  app.component('router-link', defineComponent({
    name: 'RouterLink',
    props: ['to'],
    setup(props, { slots }) {
      return () => h('a', { href: String(props.to || '') }, slots.default?.())
    },
  }))
  return { source, html: await renderToString(app) }
}

describe('v3.5.0-beta.5 DocsPage beginner-friendly onboarding & 1-second rescue', () => {
  it('renders 3 scenario tabs, 4 direct-action steps, 6 quick-rescue cards, search bar, and zero forbidden copy', async () => {
    const { source, html } = await renderDocs()

    expect(html).toContain('data-testid="docs-toc-search"')
    expect(html).toContain('data-testid="docs-onboarding-wizard"')
    expect(html).toContain('data-testid="docs-scenario-home_nas"')
    expect(html).toContain('data-testid="docs-scenario-cloud_vps"')
    expect(html).toContain('data-testid="docs-scenario-auto_drama"')
    expect(html).toContain('data-testid="docs-quick-rescue"')

    // Default home_nas scenario steps & direct action links
    expect(html).toContain('家里 NAS + Emby / 飞牛影视 / VidHub')
    expect(html).toContain('去绑定网盘')
    expect(html).toContain('去填 TMDB')
    expect(html).toContain('去生成 STRM')

    // 6-item 1-second rescue cards visible at the top
    expect(html).toContain('新手翻车 1 秒自救卡')
    expect(html).toContain('播不了 / 报 403 / 外网一直转圈')
    expect(html).toContain('提示「反代出口未加白」被拦截')
    expect(html).toContain('Emby / 飞牛扫不到刚生成的影片')

    // Zero forbidden copy
    expect(source).not.toMatch(/\u6c38\u4e45|\u514d\u8d39/)
  })

  it('links playback settings and renders copyable StrmEdge steps in first-start order', async () => {
    const { html } = await renderDocs()
    for (const id of ['multi-account-offload', 'proxy-settings', 'strmedge-deploy', 'strmedge-nodes', 'playback-clients', 'strmedge-faq']) {
      expect(html).toContain(`data-testid="docs-toc-jump-${id}"`)
      expect(html.split(`<section id="${id}"`)).toHaveLength(2)
    }
    expect(html).toContain('href="/drives/routing"')
    expect(html).toContain('href="/settings?section=plugins&amp;builtin=edge_gateway"')
    expect(html).toContain('固定账号')
    expect(html).toContain('206（分段试读正常）')

    const steps = html.split('<section id="strmedge-deploy"')[1].split('</section>')[0]
    const snippets = Array.from(steps.matchAll(/<pre[^>]*><code>([\s\S]*?)<\/code><\/pre>/g),
      ([, code]) => code.replaceAll('&amp;', '&').replaceAll('&quot;', '"'))
    expect(steps.match(/aria-label="复制/g)).toHaveLength(snippets.length)
    expect(snippets[0]).toMatch(/^docker load -i .*\.tar\.gz$/)
    const dir = '/opt/strmedge/strmedge-data'
    expect(snippets[1]).toBe(`mkdir -p ${dir} && chown -R 10001:10001 ${dir} && chmod 700 ${dir}`)
    const compose = snippets[2]
    expect(compose).toContain(`- ${dir}:/data`)
    expect(compose).toContain('STRMEDGE_DB: "/data/strmedge.db"')
    expect(compose).toContain('STRMEDGE_PROXY_ADDR: ":8097"')
    expect(compose).toContain('STRMEDGE_ADMIN_ADDR: ":8098"')
    expect(compose).toContain('127.0.0.1:8098:8098')
    for (const key of ['STRMEDGE_ADMIN_TOKEN', 'STRMEDGE_PAIR_TOKEN']) {
      expect(compose).toContain(key + ': "${' + key + ':?')
      expect(snippets[3].split('\n')).toContain(key + '=')
    }
    expect(snippets[4]).toContain('docker compose up -d')
    expect(snippets[5]).toContain('8098:127.0.0.1:8098')
  })
})
