import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { describe, expect, it, vi } from 'vitest'
import * as realVue from 'vue'
import { createSSRApp, defineComponent, h, ref } from 'vue'
import { renderToString } from 'vue/server-renderer'

const SRC_ROOT = path.resolve(__dirname, '..')

function loadSfc(sfcPath: string, mocks: Record<string, unknown>) {
  const source = fs.readFileSync(sfcPath, 'utf8')
  const { descriptor } = parse(source, { filename: sfcPath })
  const compiled = compileScript(descriptor, {
    id: path.basename(sfcPath, '.vue') + '_v310_b2',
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
  const customRequire = (id: string): unknown => {
    if (id === 'vue') return realVue
    if (id === 'lucide-vue-next') return iconProxy
    if (id in mocks) return mocks[id]
    throw new Error(`Unmocked import in SFC test: ${id}`)
  }
  const mod: { exports: any } = { exports: {} }
  const fn = new Function('require', 'exports', 'module', outputText)
  fn(customRequire, mod.exports, mod)
  return mod.exports.default
}

const StubBox = defineComponent({
  name: 'StubBox',
  props: ['open', 'title', 'zClass', 'width'],
  setup(props, { slots }) {
    return () =>
      h(
        'div',
        { 'data-open': String(props.open ?? ''), 'data-title': String(props.title ?? '') },
        [slots['header-extra']?.(), slots.default?.(), slots.actions?.(), slots.footer?.()],
      )
  },
})

describe('UX31-INV-5: PluginsSection RBAC isolation, legacy redirects & standalone Edge panel', () => {
  it('guards usePluginsQuery, useSyncPluginsQuery & uploadPolicy with canReadPlugin=false for TASK_READ-only user', async () => {
    const sfcPath = path.resolve(SRC_ROOT, 'components/business/settings/PluginsSection.vue')
    const pluginsEnabledResults: boolean[] = []
    const syncPluginsEnabledResults: boolean[] = []
    const uploadPolicyEnabledResults: boolean[] = []
    const permissions = ['task:read']
    const query = { section: 'plugins', builtin: 'edge_gateway' }

    const Comp = loadSfc(sfcPath, {
      'vue-router': {
        useRoute: () => ({ path: '/settings', query }),
        useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
      },
      '@tanstack/vue-query': {
        useQueryClient: () => ({ invalidateQueries: vi.fn() }),
        useMutation: () => ({ mutate: vi.fn(), isPending: ref(false) }),
        useQuery: (opts: any) => {
          if (Array.isArray(opts?.queryKey) && opts.queryKey[0] === 'plugin-upload-policy') {
            uploadPolicyEnabledResults.push(Boolean(typeof opts.enabled === 'function' ? opts.enabled() : opts.enabled))
          }
          return { data: ref(null), isLoading: ref(false) }
        },
      },
      '@/components/ui/BaseModal.vue': StubBox,
      '@/components/ui/card': { Card: StubBox, CardHeader: StubBox, CardTitle: StubBox, CardDescription: StubBox, CardContent: StubBox },
      '@/components/ui/button': { Button: StubBox },
      '@/components/ui/input': { Input: StubBox },
      '@/components/ui/skeleton': { Skeleton: StubBox },
      '@/components/ui/badge': { Badge: StubBox },
      '@/components/ui/toggle-switch': { ToggleSwitch: StubBox },
      '@/components/business/settings/PluginHubMarketAndAI.vue': StubBox,
      '@/components/business/settings/ptQb/PtQbModalPanel.vue': StubBox,
      '@/components/business/settings/musicStrm/MusicStrmModalPanel.vue': StubBox,
      '@/components/business/settings/dl302/Dl302EdgeGatewayPanel.vue': StubBox,
      '@/hooks/queries/extensions': {
        usePluginsQuery: (enabledFn?: () => boolean) => {
          pluginsEnabledResults.push(Boolean(enabledFn ? enabledFn() : true))
          return { data: ref([]), isLoading: ref(false) }
        },
        useSyncPluginsQuery: (enabledFn?: () => boolean) => {
          syncPluginsEnabledResults.push(Boolean(enabledFn ? enabledFn() : true))
          return { data: ref([
            { plugin_key: 'emby', module_name: 'old-emby', source_type: 'py', runtime_status: 'migrated_to_media_targets' },
            { plugin_key: 'plex', module_name: 'old-plex', source_type: 'py', runtime_status: 'migration_needs_manual' },
            { plugin_key: 'custom_sync', module_name: 'custom_sync', source_type: 'custom_py', config_fields: [] },
          ]), isLoading: ref(false) }
        },
        useBuiltinExtensionModulesQuery: () => ({
          data: ref([
            { module_key: 'pt_qb', name: 'PT 下载与保种', badge_label: '内测插件', enabled: false },
            { module_key: 'music_strm', name: '音乐流 STRM', badge_label: '内测插件', enabled: false },
            {
              module_key: 'edge_gateway',
              name: '外部 302 边缘网关',
              description: '测试描述',
              category: '播放与加速',
              enabled: true,
              explicit: false,
              inferred_enabled: true,
              can_write: false,
              action_label: '管理节点',
              modal_width: 'max-w-4xl',
            },
          ]),
        }),
      },
      '@/api/extensions': {
        deleteCustomPlugin: vi.fn(),
        downloadPluginTemplate: vi.fn(),
        fetchCustomPluginLogs: vi.fn(),
        fetchPluginUploadPolicy: vi.fn(),
        refreshPlugins: vi.fn(),
        refreshSyncPlugins: vi.fn(),
        runScheduledPlugin: vi.fn(),
        testCustomPlugin: vi.fn(),
        toggleBuiltinExtensionModule: vi.fn(),
        updatePlugin: vi.fn(),
        updateSyncPlugin: vi.fn(),
        uploadCustomPlugin: vi.fn(),
      },
      '@/lib/monitorOrganize': { formatTime: () => '' },
      '@/composables/useToast': { useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) },
      '@/composables/useConfirmDialog': { useConfirmDialog: () => ({ confirm: vi.fn() }) },
      '@/constants/permissions': {
        PLUGIN_READ: 'plugin:read',
        PLUGIN_WRITE: 'plugin:write',
        SYNC_READ: 'sync:read',
        TASK_READ: 'task:read',
      },
      '@/stores/auth': {
        useAuthStore: () => ({ permissions }),
      },
      '@/types/extensions': { PLUGIN_CATEGORIES: ['联动与工具'] },
    })

    const html = await renderToString(createSSRApp(Comp))
    expect(pluginsEnabledResults).toEqual([false])
    expect(syncPluginsEnabledResults).toEqual([false])
    expect(uploadPolicyEnabledResults).toEqual([false])
    expect(html).toContain('官方内建扩展模块')
    expect(html).toContain('外部 302 边缘网关')
    expect(html).not.toContain('自定义插件与扩展市场')
    // ?builtin=edge_gateway auto-opens the modal
    expect(html).toContain('data-open="true"')
    expect(html).toContain('data-title="外部 302 边缘网关"')
    expect(html).not.toContain('需要手动核对')

    permissions.push('plugin:read')
    const visible = await renderToString(createSSRApp(Comp))
    expect(syncPluginsEnabledResults).toEqual([false, true])
    expect(visible).toContain('Plex 需要手动核对')
    expect(visible).toContain('媒体库与刮削补全 → 媒体库目标')
    expect(visible).not.toContain('old-emby')
    expect(visible).not.toContain('old-plex')
    expect(visible).toContain('custom_sync')
    expect(html).toMatch(/PT 下载与保种<\/h3>\s*<span[^>]*>内测插件/)
    expect(html).toMatch(/音乐流 STRM<\/h3>\s*<span[^>]*>内测插件/)
    expect(html.match(/内测插件/g)).toHaveLength(2)
    for (const [key, title, permission] of [
      ['pt_qb', 'PT 下载与保种', 'task:read'],
      ['music_strm', '音乐流 STRM', 'sync:read'],
    ]) {
      permissions.splice(0, permissions.length, permission)
      query.builtin = key
      const dialog = await renderToString(createSSRApp(Comp))
      expect(dialog).toContain(`data-title="${title}"`)
      expect(dialog.match(/内测插件/g)).toHaveLength(3)
    }
  })

  it('mounts Dl302EdgeGatewayPanel standalone without DL302_CTX_KEY provide (zero throw)', async () => {
    const sfcPath = path.resolve(SRC_ROOT, 'components/business/settings/dl302/Dl302EdgeGatewayPanel.vue')
    const Comp = loadSfc(sfcPath, {
      '@/lib/clipboard': { copyToClipboard: vi.fn() },
      '@/components/ui/button': { Button: StubBox },
      '@/components/ui/input': { Input: StubBox },
      '@/components/ui/setting-card': { SettingCard: StubBox },
      '@/components/ui/skeleton': { Skeleton: StubBox },
      '@/components/ui/toggle-switch': { ToggleSwitch: StubBox },
      '@/api/edgeGateway': {
        batchToggleEdgeNodes: vi.fn(),
        fetchEdgeNodes: vi.fn().mockResolvedValue([]),
        invalidateAllEdgeNodes: vi.fn(),
        testEdgeNodeWebhook: vi.fn(),
        updateEdgeNode: vi.fn(),
      },
      '@/composables/useToast': { useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) },
      '@/lib/datetime': { parseServerDate: () => null },
      '@/lib/driveAuth': { extractErrorMessage: () => 'err' },
      '@/constants/permissions': { TASK_WRITE: 'task:write' },
      '@/stores/auth': { useAuthStore: () => ({ permissions: ['task:write'] }) },
      './EdgeNodeDialog.vue': StubBox,
      './useDl302State': { DL302_CTX_KEY: Symbol('dl302') },
    })

    const html = await renderToString(createSSRApp(Comp).component('RouterLink', StubBox))
    expect(html).toBeTruthy()
  })

  it('gates OpenListSection test-escape-hatch button strictly by TASK_WRITE while allowing SYNC_WRITE to save', async () => {
    const sfcPath = path.resolve(SRC_ROOT, 'components/business/settings/system/OpenListSection.vue')
    const permissions = ['sync:write']
    const mutate = vi.fn()
    const testOpenListEscapeHatch = vi.fn().mockResolvedValue({ ok: true, message: '连接成功', mappings: [] })
    const mappings = { '115': '/媒体库' }
    const buttons = new Map<string, () => void | Promise<void>>()
    const Button = defineComponent({
      props: ['onClick', 'disabled'],
      setup(props, { slots }) {
        return () => {
          const children = slots.default?.() ?? []
          const label = children.map((node) => typeof node.children === 'string' ? node.children : '').join('').trim()
          if (!props.disabled) buttons.set(label, props.onClick)
          return h('button', children)
        }
      },
    })
    const Comp = loadSfc(sfcPath, {
      '@/components/ui/button': { Button },
      '@/components/ui/input': { Input: StubBox },
      '@/components/ui/badge': { Badge: StubBox },
      '@/components/ui/setting-card': { SettingCard: StubBox },
      '@/composables/useToast': { useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) },
      '@/constants/permissions': { SYNC_WRITE: 'sync:write', TASK_WRITE: 'task:write' },
      '@/stores/auth': { useAuthStore: () => ({ permissions }) },
      '@/hooks/queries/settings': {
        useOpenListConfigQuery: () => ({ data: ref({ url: ' https://example.org ', has_token: true, fallback_mappings: mappings }), isLoading: ref(false), isFetching: ref(false), refetch: vi.fn() }),
      },
      '@/hooks/mutations/settings': {
        usePatchOpenListConfigMutation: () => ({ mutate, isPending: ref(false) }),
      },
      '@/api/openlist': { testOpenListEscapeHatch },
      '@/utils/driveType': { getDriveTypeLabel: (k: string) => k },
    })

    const html = await renderToString(createSSRApp(Comp))
    expect(html).toContain('访问令牌 Token')
    expect(html).toContain('已设置')
    expect(html).not.toContain('播放兜底回退映射')
    expect(html).not.toContain('Pro')
    expect(html).not.toContain('测试基础连接')
    expect(html).not.toContain('测试连通与全部映射')
    buttons.get('保存 OpenList 配置')!()
    const url = 'https://example.org'
    expect(mutate.mock.calls[0][0]).toStrictEqual({ url })

    const pro = { mode: 'pro_fallback' }
    const restricted = await renderToString(createSSRApp(Comp, pro))
    expect(restricted).toContain('播放兜底回退映射')
    expect(restricted).not.toContain('测试连通与全部映射')
    expect(restricted).not.toContain('测试基础连接')

    permissions.splice(0, 1, 'task:write')
    const syncHtml = await renderToString(createSSRApp(Comp))
    expect(syncHtml).toContain('测试基础连接')
    await buttons.get('测试基础连接')!()
    expect(testOpenListEscapeHatch).toHaveBeenCalledWith({ url, token: null, fallback_mappings: {} })

    buttons.clear()
    const proHtml = await renderToString(createSSRApp(Comp, pro))
    expect(proHtml).toContain('测试连通与全部映射')
    await buttons.get('测试连通与全部映射')!()
    expect(testOpenListEscapeHatch).toHaveBeenLastCalledWith({ url, token: null, fallback_mappings: mappings })
    buttons.get('保存 OpenList 配置')!()
    expect(mutate.mock.calls[1][0]).toStrictEqual({ url, fallback_mappings: mappings })
  })

  it('verifies SettingsPage redirects legacy dl302&sub=edge to plugins and openlist to sync and LibraryHealthSection defaults to /', () => {
    const settingsSrc = fs.readFileSync(path.resolve(SRC_ROOT, 'pages/SettingsPage.vue'), 'utf8')
    const pluginsSrc = fs.readFileSync(path.resolve(SRC_ROOT, 'components/business/settings/PluginsSection.vue'), 'utf8')
    const dl302Src = fs.readFileSync(path.resolve(SRC_ROOT, 'components/business/settings/Dl302Section.vue'), 'utf8')
    const healthSrc = fs.readFileSync(path.resolve(SRC_ROOT, 'components/business/mediaTargets/LibraryHealthSection.vue'), 'utf8')
    const syncSrc = fs.readFileSync(path.resolve(SRC_ROOT, 'pages/SyncPage.vue'), 'utf8')

    expect(settingsSrc).toContain('permission: [PLUGIN_READ, TASK_READ, SYNC_READ]')
    expect(settingsSrc).toContain("builtin: 'edge_gateway'")
    expect(settingsSrc).toContain("openlist: '/sync?openlist=1'")

    expect(pluginsSrc).toContain('z-class="z-[85]"')
    expect(pluginsSrc).not.toContain('<Sheet')

    expect(dl302Src).not.toContain('Dl302EdgeGatewayPanel')
    expect(healthSrc).not.toContain('scanRoot.value = latestRoot')
    expect(syncSrc).toContain('<OpenListSection mode="sync"')
    expect(syncSrc).not.toContain("builtin: 'openlist_bridge'")
  })
})
