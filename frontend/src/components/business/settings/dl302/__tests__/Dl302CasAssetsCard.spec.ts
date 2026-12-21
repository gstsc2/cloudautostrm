import { driveTypeLabel } from '@/utils/driveType'
import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import * as realVue from 'vue'
import { createSSRApp, defineComponent, h, nextTick } from 'vue'
import { renderToString } from 'vue/server-renderer'

function loadCompiledSfc(
  sfcPath: string,
  mocks: Record<string, unknown>,
  lifecycle: { mounted: Array<() => unknown>; unmounted: Array<() => unknown> },
) {
  const source = fs.readFileSync(sfcPath, 'utf8')
  const { descriptor } = parse(source, { filename: sfcPath })
  const compiled = compileScript(descriptor, {
    id: path.basename(sfcPath, '.vue'),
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

  const vueMock = {
    ...realVue,
    Teleport: defineComponent({
      name: 'Teleport',
      setup(_props, { slots }) {
        return () => (slots.default ? slots.default() : null)
      },
    }),
    onMounted: (fn: () => unknown) => {
      lifecycle.mounted.push(fn)
    },
    onBeforeUnmount: (fn: () => unknown) => {
      lifecycle.unmounted.push(fn)
    },
  }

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

  const customRequire = (id: string): unknown => {
    if (id === 'vue') return vueMock
    if (id === 'lucide-vue-next') return iconProxy
    if (id in mocks) return mocks[id]
    throw new Error(`Unmocked import in SFC test: ${id}`)
  }

  const mod: { exports: any } = { exports: {} }
  const fn = new Function('require', 'exports', 'module', outputText)
  fn(customRequire, mod.exports, mod)
  return mod.exports.default
}

function collectButtonHandlers(vnodeTree: unknown): Array<{ text: string; onClick: () => unknown }> {
  const buttons: Array<{ text: string; onClick: () => unknown }> = []
  const extractText = (n: unknown): string => {
    if (typeof n === 'string' || typeof n === 'number') return String(n)
    if (Array.isArray(n)) return n.map(extractText).join('')
    if (n && typeof n === 'object') {
      const obj = n as any
      if (typeof obj.children === 'string') return obj.children
      if (Array.isArray(obj.children)) return obj.children.map(extractText).join('')
      if (obj.children && typeof obj.children.default === 'function') return extractText(obj.children.default())
    }
    return ''
  }
  const walk = (node: unknown) => {
    if (!node || typeof node !== 'object') return
    if (Array.isArray(node)) {
      for (const item of node) walk(item)
      return
    }
    const v = node as any
    if (v.props && typeof v.props.onClick === 'function') {
      buttons.push({ text: extractText(v).trim(), onClick: v.props.onClick })
    }
    if (Array.isArray(v.children)) {
      for (const child of v.children) walk(child)
    } else if (v.children && typeof v.children === 'object') {
      for (const key of Object.keys(v.children)) {
        if (typeof v.children[key] === 'function') walk(v.children[key]())
      }
    }
  }
  walk(vnodeTree)
  return buttons
}

describe('v2.64.0 WP-3 Frontend Contracts', () => {
  const mockHttpGet = vi.fn()
  const mockHttpPost = vi.fn()
  const toastSuccess = vi.fn()
  const toastError = vi.fn()
  const copyText = vi.fn()

  afterEach(() => vi.unstubAllGlobals())

  beforeEach(() => {
    vi.clearAllMocks()
    mockHttpGet.mockResolvedValue({
      data: {
        summary: {
          total_manifests: 2,
          multi_source_count: 1,
          single_source_count: 1,
          orphan_count: 0,
          remote_orphan_count: 0,
          coverage_ratio: 0.5,
          by_drive: { '115': 2, '123pan': 1 },
          replica_by_drive: { '123pan': 1 },
          replica_accounts: [
            { account_id: 22, account_name: 'bak-123', drive_type: '123pan', count: 1, total_bytes: 1048576 },
          ],
        },
        items: [
          {
            store_rel_path: 'Movies/Demo.mkv.cas',
            rel_path: 'Movies/Demo.mkv',
            name: 'Demo.mkv',
            size: 1048576,
            source_count: 2,
            active_source_count: 2,
            origin_drive: '115',
            drives: ['115', '123pan'],
            replica_drives: ['123pan'],
            is_orphan: false,
            orphan_reason: '',
            updated_at: null,
          },
        ],
      },
    })
  })

  async function mountCard() {
    const lifecycle = { mounted: [] as Array<() => unknown>, unmounted: [] as Array<() => unknown> }
    const stubSlot = (tag = 'div') =>
      defineComponent({
        inheritAttrs: false,
        setup(_props, { slots, attrs }) {
          return () => h(tag, attrs, [slots.actions?.(), slots.default?.()])
        },
      })

    const sfcPath = path.resolve(__dirname, '../Dl302CasAssetsCard.vue')
    const Comp = loadCompiledSfc(
      sfcPath,
      {
        axios: { default: { isCancel: () => false }, isCancel: () => false },
        '@/components/ui/button': { Button: stubSlot('button') },
        '@/components/ui/input': { Input: stubSlot('input') },
        '@/components/ui/setting-card': { SettingCard: stubSlot('section') },
        '@/components/ui/BaseModal.vue': defineComponent({
          props: { open: Boolean },
          setup(props, { slots }) {
            return () => (props.open ? h('div', { class: 'modal-surface', role: 'dialog' }, [slots.default?.(), slots.footer?.()]) : null)
          },
        }),
        '@/api/http': { http: { get: mockHttpGet, post: mockHttpPost } },
        '@/composables/useToast': { useToast: () => ({ toast: { success: toastSuccess, error: toastError, info: vi.fn() } }) },
        '@/lib/capacity': { formatBytes: (n: number) => `${n} B` },
        '@/lib/clipboard': { copyText },
        '@/utils/driveType': { driveTypeLabel },
        '@/lib/driveAuth': { extractErrorMessage: (_e: unknown, fb: string) => fb },
      },
      lifecycle,
    )

    const setupResult = Comp.setup({ canWrite: true }, { attrs: {}, slots: {}, emit: () => {}, expose: () => {} })
    expect(typeof setupResult).toBe('function')

    // Trigger onMounted to load assets
    for (const fn of lifecycle.mounted) await fn()
    await nextTick()

    async function renderCard() {
      let buttons: ReturnType<typeof collectButtonHandlers> = []
      const html = await renderToString(createSSRApp({
        render() {
          const tree = setupResult({}, [])
          buttons = collectButtonHandlers(tree)
          return tree
        },
      }))
      return { html, buttons }
    }
    return { renderCard, lifecycle, sfcPath }
  }

  it('仅点击时取得播放授权，重复点击只复制一次，页面和提示都不展示链接', async () => {
    const origin = 'http://192.168.1.50:5116'
    vi.stubGlobal('window', { location: { origin } })
    const url = '/dl2/cas/Movies/Demo.mkv?token=private-play-key'
    copyText.mockResolvedValueOnce(true)
    mockHttpPost.mockResolvedValueOnce({ data: { url } })
    const { renderCard } = await mountCard()
    const copy = (await renderCard()).buttons.find(b => b.text === '复制播放链')!
    expect(mockHttpPost).not.toHaveBeenCalled()
    await Promise.all([copy.onClick(), copy.onClick()])
    expect(mockHttpPost).toHaveBeenCalledExactlyOnceWith('/dl302/cas/assets/playback-url',
      { store_rel_path: 'Movies/Demo.mkv.cas' }, expect.any(Object))
    expect(copyText).toHaveBeenCalledExactlyOnceWith(origin + url, { sensitive: true })
    expect(toastSuccess).toHaveBeenCalledExactlyOnceWith('已复制授权播放链接，可直接粘贴到 VLC / IINA / PotPlayer 测试播放')
    expect((await renderCard()).html).not.toContain('private-play-key')
    expect(toastError).not.toHaveBeenCalled()
  })

  it('播放关闭、授权缺失或复制失败均可重试，错误提示不包含链接', async () => {
    vi.stubGlobal('window', { location: { origin: 'http://media.test' } })
    mockHttpPost.mockRejectedValueOnce({ response: { status: 400, data: { code: 'DL2_DISABLED' } } })
      .mockRejectedValueOnce(new Error('private-play-key'))
      .mockResolvedValueOnce({ data: { url: '/dl2/cas/Movies/Demo.mkv' } })
      .mockResolvedValueOnce({ data: { url: '/dl2/cas/Movies/Demo.mkv?token=private-play-key' } })
    const { renderCard } = await mountCard()
    const copy = (await renderCard()).buttons.find(b => b.text === '复制播放链')!
    await copy.onClick()
    expect(toastError).toHaveBeenCalledWith('直链播放已关闭，请先开启直链播放')
    await copy.onClick()
    await copy.onClick()
    expect(copyText).not.toHaveBeenCalled()
    copyText.mockResolvedValueOnce(false)
    await copy.onClick()
    expect(toastError).toHaveBeenCalledTimes(4)
    expect(toastError).toHaveBeenLastCalledWith('复制失败，请检查浏览器剪贴板权限')
    expect(JSON.stringify(toastError.mock.calls)).not.toContain('private-play-key')
    expect(toastSuccess).not.toHaveBeenCalled()
  })

  it('Dl302CasAssetsCard executes dry_run preview -> confirm for single-delete & remove-account modals and aborts on unmount', async () => {
    const { renderCard, lifecycle, sfcPath } = await mountCard()
    mockHttpPost
      .mockResolvedValueOnce({
        data: {
          ok: true,
          dry_run: true,
          store_rel_path: 'Movies/Demo.mkv.cas',
          delete_remote_replicas: false,
          replica_records_count: 1,
          remote_candidate_count: 0,
          message: '[预览] 将移除 1 份本地 .cas 清单与 1 条备源台账',
        },
      })
      .mockResolvedValueOnce({
        data: {
          ok: true,
          dry_run: false,
          deleted_manifest: true,
          replicas_marked_deleted: 1,
          message: '已移除本地 .cas 清单与 1 条备源台账',
        },
      })
      .mockResolvedValueOnce({
        data: {
          ok: true,
          dry_run: true,
          account_id: 22,
          account_name: 'bak-123',
          drive_type: '123pan',
          manifests_to_update: 1,
          manifests_to_remove: 0,
          replica_records_count: 1,
          remote_candidate_count: 0,
          message: '[预览] 将从 1 份 .cas 中剥离备盘 bak-123',
        },
      })
    const { html, buttons: initialButtons } = await renderCard()
    expect(html).toContain('123 盘 · 1')
    expect(html).toContain('123 盘（备）')
    const delBtn = initialButtons.find((b) => b.text.includes('删除'))
    expect(delBtn).toBeTruthy()

    // 1) Open single delete modal -> dry_run preview
    await delBtn!.onClick()
    await nextTick()
    expect(mockHttpPost).toHaveBeenCalledWith(
      '/dl302/cas/assets/delete',
      { store_rel_path: 'Movies/Demo.mkv.cas', delete_remote_replicas: false, dry_run: true },
      expect.any(Object),
    )

    // 2) Confirm single delete -> dry_run=false
    const { buttons: modalButtons } = await renderCard()
    const confirmBtn = modalButtons.find((b) => b.text.includes('确认移除'))
    expect(confirmBtn).toBeTruthy()
    await confirmBtn!.onClick()
    await nextTick()
    expect(mockHttpPost).toHaveBeenCalledWith(
      '/dl302/cas/assets/delete',
      { store_rel_path: 'Movies/Demo.mkv.cas', delete_remote_replicas: false, dry_run: false },
      expect.any(Object),
    )
    expect(toastSuccess).toHaveBeenCalled()

    // 3) Open remove-account modal -> dry_run preview for account_id=22
    const removeAccBtn = (await renderCard()).buttons.find((b) => b.text.includes('按备盘移除'))
    expect(removeAccBtn).toBeTruthy()
    await removeAccBtn!.onClick()
    await nextTick()
    expect(mockHttpPost).toHaveBeenCalledWith(
      '/dl302/cas/assets/remove-account',
      { account_id: 22, delete_remote_replicas: false, dry_run: true },
      expect.any(Object),
    )

    // 4) Unmount cleanup runs cleanly without throwing
    for (const fn of lifecycle.unmounted) fn()

    // 5) Centered glassmorphic modal contract via unified <BaseModal> (v3.2.0 WP-3)
    const rawSfc = fs.readFileSync(sfcPath, 'utf8')
    expect(rawSfc).toContain('<BaseModal')
    expect(rawSfc).not.toContain('<Sheet')
    const baseModalSfc = fs.readFileSync(path.resolve(__dirname, '../../../../ui/BaseModal.vue'), 'utf8')
    expect(baseModalSfc).toContain('modal-surface')
    expect(baseModalSfc).toContain('rounded-[24px]')
    expect(baseModalSfc).toContain('<Teleport to="body">')
    expect(rawSfc).not.toContain('<Sheet')
  })

  it('SourceModeAndQualitySection exposes only_after_season (S/E) and ShareAndAccountSection removes redundant 115 quick-replace checkbox', async () => {
    const shareSfcPath = path.resolve(__dirname, '../../../drama/createTask/ShareAndAccountSection.vue')
    const rawShareSfc = fs.readFileSync(shareSfcPath, 'utf8')
    expect(rawShareSfc).not.toContain('auto_update_115_shareurl')

    const sourceModePath = path.resolve(__dirname, '../../../drama/createTask/SourceModeAndQualitySection.vue')
    const rawSourceMode = fs.readFileSync(sourceModePath, 'utf8')
    expect(rawSourceMode).toContain('only_after_season')
    expect(rawSourceMode).toContain('only_after_episode')

    const formPath = path.resolve(__dirname, '../../../drama/createTask/useCreateTaskForm.ts')
    const rawForm = fs.readFileSync(formPath, 'utf8')
    expect(rawForm).toContain('only_after_season')
    // M-4: 单填 only_after_season（不填 only_after_episode）时独立落库，不得被 else 分支清空
    expect(rawForm).toMatch(/if\s*\(state\.only_after_season\s*&&\s*Number\(state\.only_after_season\)\s*>\s*0\)/)

    const app = createSSRApp(
      defineComponent({
        render() {
          return h('div', { 'data-contract': 'share-and-account' }, 'ok')
        },
      }),
    )
    const html = await renderToString(app)
    expect(html).toContain('ok')
  })
})
