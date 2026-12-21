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
const SW_PATH = path.resolve(SRC_ROOT, '..', 'public', 'sw.js')

function loadDocsPageSfc() {
  const source = fs.readFileSync(DOCS_PAGE_PATH, 'utf8')
  const { descriptor } = parse(source, { filename: DOCS_PAGE_PATH })
  const compiled = compileScript(descriptor, {
    id: 'DocsPage_v310_fix',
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
      return () => (props.open ? h('div', { 'data-testid': 'base-modal-stub', 'data-z': props.zClass }, slots.default?.()) : null)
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

describe('v3.1.0 DocsPage CAS copy cleanup, mobile table & floating TOC/top controls', () => {
  it('cleans outdated CAS copy, adapts CAS table for mobile, and wires floating BaseModal TOC + top button', async () => {
    const { component, source } = loadDocsPageSfc()
    const app = createSSRApp(component)
    app.component('router-link', defineComponent({
      name: 'RouterLink',
      props: ['to'],
      setup(props, { slots }) {
        return () => h('a', { href: String(props.to || '') }, slots.default?.())
      },
    }))
    const html = await renderToString(app)

    // 1) 4 处旧 CAS 说明已彻底清理
    expect(html).not.toContain('CAS_BACKEND=native')
    expect(html).not.toContain('（v2.62.0）')
    expect(html).not.toContain('为 v2.63.0')
    expect(html).not.toContain('data/dl302.db')
    expect(html).not.toContain('dl302.db')

    // 新现时态与统一主库口径存在
    expect(html).toContain('默认唯一引擎')
    expect(html).toContain('app.db')
    expect(html).toContain('data/cas_store/*.cas')

    // 2) CAS 2 列参数表移除强制 min-w-[560px]，移动端 390px 零横向溢出
    const casSectionStart = source.indexOf('id="cas-settings"')
    const casSectionEnd = source.indexOf('id="external-playback"')
    const casSlice = source.slice(casSectionStart, casSectionEnd)
    expect(casSlice).not.toContain('min-w-[560px]')
    expect(casSlice).toContain('table-fixed')

    // 3) 悬浮「目录 + 返回顶部」双键 + 居中 BaseModal（零 Sheet）+ 监听器清理 + copyToClipboard
    expect(source).toContain('data-testid="docs-floating-nav"')
    expect(source).toContain('bottom-24 right-4 z-30')
    expect(source).toContain('lg:bottom-6 lg:right-6')
    expect(source).toContain('z-class="z-[80]"')
    expect(source).toContain('<BaseModal')
    expect(html).not.toContain('data-testid="base-modal-stub"')
    expect(source).not.toContain('<Sheet')
    expect(source).toContain('closest(\'main\')')
    expect(source).toContain('onBeforeUnmount')
    expect(source).toContain('removeEventListener')
    expect(source).toContain('copyToClipboard')
    expect(source).not.toContain('navigator.clipboard')
    expect(source).not.toMatch(/\u6c38\u4e45|\u514d\u8d39/)

    // 4) sw.js 缓存版本号遵循 cloudautostrm-shell-v3.x.y[-beta.N|-rc.N]-rN 递增规范
    const swSource = fs.readFileSync(SW_PATH, 'utf8')
    expect(swSource).toMatch(/const CACHE_NAME = 'cloudautostrm-shell-v3\.\d+\.\d+(?:-(?:beta|rc)\.\d+)?-r\d+'/)
  })
})
