import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { describe, expect, it, vi } from 'vitest'
import { createSSRApp, defineComponent, h } from 'vue'
import { renderToString } from 'vue/server-renderer'
import * as realVue from 'vue'
import * as shareUrl from '@/utils/shareUrl'
import * as createTaskHelpers from '../createTask/createTaskHelpers'

const FRONTEND_SRC = path.resolve(__dirname, '../../../..')

function compileSfc(sfcPath: string, customRequire: (id: string) => unknown) {
  const source = fs.readFileSync(sfcPath, 'utf8')
  const { descriptor } = parse(source, { filename: sfcPath })
  const compiled = compileScript(descriptor, {
    id: path.basename(sfcPath),
    inlineTemplate: true,
  })
  const { outputText } = ts.transpileModule(compiled.content, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
      allowSyntheticDefaultImports: true,
    },
  })
  const mod: { exports: any } = { exports: {} }
  const fn = new Function('require', 'exports', 'module', outputText)
  fn(customRequire, mod.exports, mod)
  return mod.exports.default
}

const BaseModalStub = defineComponent({
  name: 'BaseModal',
  props: {
    open: Boolean,
    hideHeader: Boolean,
    width: String,
    zClass: String,
    contentClass: String,
  },
  render() {
    return h(
      'div',
      {
        'data-testid': 'base-modal-stub',
        'data-open': String(Boolean(this.open)),
        'data-z-class': this.zClass || '',
        class: this.zClass || '',
      },
      this.$slots.default?.(),
    )
  },
})

describe('v3.3.0 LIVE-P0 & LIVE-P1 fixes', () => {
  it('LIVE-P0: StreamLogDialog marks done+failed/error/ok=false as error (not green done)', async () => {
    async function renderAfterDoneEvent(donePayload: Record<string, any>) {
      const Comp = compileSfc(
        path.join(FRONTEND_SRC, 'components/business/common/StreamLogDialog.vue'),
        (id) => {
          if (id === 'vue') return realVue
          if (id === '@/components/ui/BaseModal.vue') return BaseModalStub
          if (id === '@/composables/useToast') return { useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) }
          if (id === '@/lib/clipboard') return { copyToClipboard: vi.fn(async () => true) }
          if (id === '@/composables/useStreamLog') {
            return {
              useStreamLog: (opts: any) => {
                opts.onMessage({ type: 'init', message: '开始' })
                opts.onMessage({ type: 'done', ...donePayload })
                opts.onDone?.()
                return { start: vi.fn(), stop: vi.fn() }
              },
            }
          }
          throw new Error(`Unmocked import: ${id}`)
        },
      )
      return await renderToString(
        createSSRApp(
          defineComponent({
            render() {
              return h(Comp, { visible: true, url: '/api/tasks/run/stream', autoStart: false })
            },
          }),
        ),
      )
    }

    const failedHtml = await renderAfterDoneEvent({ status: 'failed', message: '账户 Cookie 已失效' })
    expect(failedHtml).toContain('失败')
    expect(failedHtml).toContain('bg-[hsl(var(--destructive))]')
    expect(failedHtml).toContain('text-red-400')
    expect(failedHtml).not.toContain('bg-emerald-500')
    expect(failedHtml).not.toContain('>已完成<')

    const errorHtml = await renderAfterDoneEvent({ status: 'error', message: '网络超时' })
    expect(errorHtml).toContain('失败')
    expect(errorHtml).toContain('bg-[hsl(var(--destructive))]')
    expect(errorHtml).not.toContain('bg-emerald-500')

    const okFalseHtml = await renderAfterDoneEvent({ ok: false, message: '执行失败' })
    expect(okFalseHtml).toContain('失败')
    expect(okFalseHtml).toContain('bg-[hsl(var(--destructive))]')

    const successHtml = await renderAfterDoneEvent({ status: 'success', message: '全部完成' })
    expect(successHtml).toContain('已完成')
    expect(successHtml).toContain('bg-emerald-500')
    expect(successHtml).toContain('text-emerald-400')
  })

  it('LIVE-P1: SharePreviewDialog maps props.zIndex to static z-[110]/z-[100]/z-[90] and CreateTaskSheet passes :z-index="110"', async () => {
    const iconProxy = new Proxy(
      {},
      {
        get: (_t, prop) =>
          defineComponent({
            name: String(prop),
            render() {
              return h('svg')
            },
          }),
      },
    )
    const simpleComp = defineComponent({
      render() {
        return h('span', this.$slots.default?.())
      },
    })

    const SharePreviewDialog = compileSfc(
      path.join(FRONTEND_SRC, 'components/business/drama/SharePreviewDialog.vue'),
      (id) => {
        if (id === 'vue') return realVue
        if (id === '@/components/ui/BaseModal.vue') return BaseModalStub
        if (id === '@/components/ui/button') return { Button: simpleComp }
        if (id === '@/components/ui/badge') return { Badge: simpleComp }
        if (id === 'lucide-vue-next') return iconProxy
        if (id === '@/utils/shareUrl') return shareUrl
        if (id === './createTask/createTaskHelpers') return createTaskHelpers
        if (id === '@/api/tasks') return { previewShare: vi.fn(async () => ({ items: [], total: 0 })) }
        if (id === '@/lib/datetime') return { formatDateTime: (v: any) => String(v || ''), formatShortDateTime: (v: any) => String(v || '') }
        throw new Error(`Unmocked import: ${id}`)
      },
    )

    const html110 = await renderToString(
      createSSRApp(
        defineComponent({
          render() {
            return h(SharePreviewDialog, { visible: true, shareurl: 'https://pan.quark.cn/s/abc', zIndex: 110 })
          },
        }),
      ),
    )
    expect(html110).toContain('data-z-class="z-[95]"')
    expect(html110).not.toContain('data-z-class="z-[80]"')

    const htmlDefault = await renderToString(
      createSSRApp(
        defineComponent({
          render() {
            return h(SharePreviewDialog, { visible: true, shareurl: 'https://pan.quark.cn/s/abc' })
          },
        }),
      ),
    )
    expect(htmlDefault).toContain('data-z-class="z-[90]"')

    const htmlLow = await renderToString(
      createSSRApp(
        defineComponent({
          render() {
            return h(SharePreviewDialog, { visible: true, shareurl: 'https://pan.quark.cn/s/abc', zIndex: 80 })
          },
        }),
      ),
    )
    expect(htmlLow).toContain('data-z-class="z-[85]"')

    const createSheetSrc = fs.readFileSync(
      path.join(FRONTEND_SRC, 'components/business/drama/CreateTaskSheet.vue'),
      'utf8',
    )
    const mainPreviewIdx = createSheetSrc.indexOf('v-model:visible="showPreviewModal"')
    expect(mainPreviewIdx).toBeGreaterThan(-1)
    const mainPreviewBlock = createSheetSrc.slice(mainPreviewIdx, mainPreviewIdx + 400)
    expect(mainPreviewBlock).toContain(':z-index="110"')
  })
})
