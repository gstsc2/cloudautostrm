import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { describe, expect, it, vi } from 'vitest'
import * as realVue from 'vue'
import { createSSRApp, defineComponent, h } from 'vue'
import { renderToString } from 'vue/server-renderer'

const SFC_PATH = path.resolve(__dirname, '..', 'ThoroughDeleteDialog.vue')

describe('ThoroughDeleteDialog v3.3.1 WP-A 6 protections', () => {
  const source = fs.readFileSync(SFC_PATH, 'utf8')

  it('implements AbortController + reqSeq + onBeforeUnmount cleanup', () => {
    expect(source).toContain('previewReqSeq')
    expect(source).toContain('AbortController')
    expect(source).toContain('onBeforeUnmount')
  })

  it('gates submission on protected conflicts, batch limit, non-empty dir, and permanent confirm', () => {
    expect(source).toContain('blocked_by_protection')
    expect(source).toContain('exceeds_batch_limit')
    expect(source).toContain('has_non_empty_dir')
    expect(source).toContain('requires_permanent_confirm')
    expect(source).toContain('will_soft_delete')
    expect(source).toContain('allow_permanent_delete: allowPermanentDelete.value')
    // Mode 2 (record_and_media) displays real STRM count (only mode === 'record_only' shows 0)
    expect(source).toContain("mode === 'record_only' ? 0 : preview.strm_file_count")
  })

  it('blocks truncated or missing previews and submits the bound selection', async () => {
    const { descriptor } = parse(source, { filename: SFC_PATH })
    const script = compileScript(descriptor, { id: 'bound-delete' })
    const js = ts.transpileModule(script.content, {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
    }).outputText
    const submit = vi.fn().mockResolvedValue({ ok: true, errors: [] })
    const preview = { mode: 'record_and_media', related_tasks: [], truncated: true, preview_token: 'first' }
    const api = { previewStorageDelete: async () => ({ ...preview }), executeStorageDelete: submit }
    const modules: Record<string, unknown> = {
      vue: realVue,
      '@/api/organizeHub': api,
      '@/composables/useToast': { useToast: () => ({ toast: { success: vi.fn() } }) },
    }
    type Dialog = {
      loadPreview(): Promise<void>
      handleExecute(): Promise<void>
      submitDisabled: { value: boolean }
    }
    const exports = {} as { default: { setup: (props: unknown, ctx: unknown) => Dialog } }
    new Function('require', 'exports', js)((id: string) => modules[id] || {}, exports)
    const files = [{ path: '/Films/a.mkv', fid: '17', is_dir: false }]
    const props = { open: true, target: { kind: 'files', source_key: 'account:1', files } }
    let dialog!: Dialog
    await renderToString(createSSRApp(defineComponent({
      setup() {
        dialog = exports.default.setup(props, { emit: vi.fn(), expose: vi.fn() })
        return () => null
      },
    })))
    await dialog.loadPreview()
    expect(dialog.submitDisabled.value).toBe(true)
    await dialog.handleExecute()
    preview.truncated = false
    preview.preview_token = ''
    await dialog.loadPreview()
    await dialog.handleExecute()
    expect(submit).not.toHaveBeenCalled()
    preview.preview_token = 'second'
    await dialog.loadPreview()
    await dialog.handleExecute()
    expect(submit).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      items: files, preview_token: 'second', truncated: false,
    }))
  })

  it('previews records in record-only mode and shows the impact of explicit file deletion', async () => {
    const { descriptor } = parse(source, { filename: SFC_PATH })
    const compiled = compileScript(descriptor, { id: 'thorough-delete-test', inlineTemplate: true })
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
        get: (_t, prop) => {
          if (prop === '__esModule') return true
          return defineComponent({ name: String(prop), render: () => h('svg') })
        },
      },
    )
    const previewRecordDelete = vi.fn().mockResolvedValue({ mode: 'record_only', eligible_record_ids: [7] })
    const previewStorageDelete = vi.fn().mockResolvedValue({ mode: 'record_and_media' })
    const mocks: Record<string, unknown> = {
      vue: realVue,
      'lucide-vue-next': iconProxy,
      '@/components/ui/BaseModal.vue': defineComponent({
        props: { open: Boolean },
        render() {
          return this.open ? h('div', { class: 'modal-stub' }, this.$slots.default?.()) : null
        },
      }),
      '@/components/ui/button': {
        Button: defineComponent({
          props: { disabled: Boolean, variant: String, size: String, type: String },
          render() {
            return h('button', { disabled: this.disabled }, this.$slots.default?.())
          },
        }),
      },
      '@/api/organizeHub': {
        previewRecordDelete,
        executeRecordDelete: vi.fn(),
        previewStorageDelete,
        executeStorageDelete: vi.fn(),
      },
      '@/composables/useToast': { useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) },
      '@/lib/driveAuth': { extractErrorMessage: (e: unknown, fb: string) => fb || String(e) },
    }
    const mod: { exports: { default?: unknown } } = { exports: {} }
    const fn = new Function('require', 'module', 'exports', outputText)
    fn((id: string) => {
      if (!(id in mocks)) throw new Error(`Unmocked import: ${id}`)
      return mocks[id]
    }, mod, mod.exports)

    const Comp = mod.exports.default as ReturnType<typeof defineComponent>
    const records = await renderToString(
      createSSRApp(Comp, {
        open: true,
        target: { kind: 'records', record_ids: [7] },
      }),
    )
    expect(previewRecordDelete.mock.calls[0][0]).toEqual({ record_ids: [7], mode: 'record_only' })
    expect(records).toContain('原有本地正片不会被删除')
    expect(records).toContain('影响范围预览')
    expect(records).toMatch(/<button disabled>(?:<!--.*?-->)?\s*确认只删记录<\/button>/)
    expect(previewStorageDelete).not.toHaveBeenCalled()
    const html = await renderToString(
      createSSRApp(Comp, {
        open: true,
        target: { kind: 'files', source_key: 'cloud:1', files: [{ path: '/a.mkv', is_dir: false }], title: 'a.mkv' },
      }),
    )
    expect(previewStorageDelete.mock.calls[0][0]).toMatchObject({ mode: 'record_and_media' })
    expect(html).toContain('确认删除范围 · a.mkv')
    expect(html).toContain('影响范围预览')
    expect(html).toMatch(/<button disabled>(?:<!--.*?-->)?\s*确认删除所列文件<\/button>/)
  })
})
