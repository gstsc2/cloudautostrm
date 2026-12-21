import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { describe, expect, it, vi } from 'vitest'
import * as realVue from 'vue'
import { createSSRApp, defineComponent, h, reactive, ref } from 'vue'
import { renderToString } from 'vue/server-renderer'

function loadCompiledSfc(sfcPath: string, mocks: Record<string, unknown>) {
  const source = fs.readFileSync(sfcPath, 'utf8')
  const { descriptor } = parse(source, { filename: sfcPath })
  const compiled = compileScript(descriptor, {
    id: 'dl302-cas-panel-v322-test',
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
  render() {
    return h('div', this.$slots.default?.())
  },
})

const SFC_PATH = path.resolve(__dirname, '..', 'Dl302CasPanel.vue')

describe('Dl302CasPanel (v3.2.2 unified grid & zero empty drive placeholders)', () => {
  it('renders bound accounts in one unified responsive grid with zero empty drive boxes and a single muted unbound hint', async () => {
    const drivers = ref([
      {
        code: '115',
        drive_name: '115 网盘',
        account_count: 1,
        enabled_count: 1,
        default_account_name: '115主号',
        accounts: [
          {
            account_id: 1,
            account_name: '115主号',
            drive_type: '115',
            drive_name: '115 网盘',
            enabled: true,
            is_default: true,
            runtime_status: 'active',
            nickname: '主号',
            supports_302: true,
            credential_mode: 'cookie',
          },
        ],
      },
      {
        code: 'quark',
        drive_name: '夸克网盘',
        account_count: 1,
        enabled_count: 1,
        default_account_name: '夸克1号',
        accounts: [
          {
            account_id: 2,
            account_name: '夸克1号',
            drive_type: 'quark',
            drive_name: '夸克网盘',
            enabled: true,
            is_default: true,
            runtime_status: 'active',
            nickname: '夸克',
            supports_302: true,
            credential_mode: 'cookie',
          },
        ],
      },
      {
        code: '123',
        drive_name: '123 云盘',
        account_count: 1,
        enabled_count: 1,
        default_account_name: '123主号',
        accounts: [
          {
            account_id: 3,
            account_name: '123主号',
            drive_type: '123pan',
            drive_name: '123 云盘',
            enabled: true,
            is_default: true,
            runtime_status: 'active',
            nickname: '123',
            supports_302: true,
            credential_mode: 'cookie',
          },
        ],
      },
      { code: 'cloud189', drive_name: '天翼云盘', account_count: 0, enabled_count: 0, accounts: [] },
      { code: 'cloud139', drive_name: '移动云盘', account_count: 0, enabled_count: 0, accounts: [] },
      { code: 'aliyun', drive_name: '阿里云盘', account_count: 0, enabled_count: 0, accounts: [] },
      { code: 'uc', drive_name: 'UC 网盘', account_count: 0, enabled_count: 0, accounts: [] },
    ])

    const ctx = {
      props: { mode: 'policy' },
      router: { push: vi.fn() },
      canWrite: ref(true),
      configLoaded: ref(true),
      policySubTab: ref('cas'),
      activeTab: ref('cas'),
      drivers,
      form: reactive({ cas_root_dir: '/cas', cas_workers: 2 }),
      savingCas: ref(false),
      casEngine: ref({ native_enabled: true, hash_cache_entries: 10, local_cas_files: 3, supported_rapid_drives: ['115', 'quark'] }),
      casSubmitting: reactive({}),
      taskDialog: reactive({ open: false, accountId: 0, accountName: '' }),
      fastComputeDialog: reactive({ open: false, account: null, forceRehash: false }),
      scopedCasDialog: reactive({ open: false, account: null, dirPathsText: '', filePathsText: '', forceRehash: false }),
      currentTask: () => null,
      handleGenerateCas: vi.fn(),
      openScopedCasDialog: vi.fn(),
      submitScopedCas: vi.fn(),
      confirmFastCompute: vi.fn(),
      runTaskAction: vi.fn(),
      openTaskDialog: vi.fn(),
      legacyCasMigrating: ref(false),
      legacyCasResult: ref(null),
      handleLegacyCasMigrate: vi.fn(),
      saveCas: vi.fn(),
      formatBytes: (n: number) => `${n} B`,
      casStatusText: () => '未生成',
      casStatusClass: () => '',
      buildCasSummary: () => '准备就绪',
      accountCasBasePath: () => '/媒体库',
      canGenerateCas: () => true,
      canPauseTask: () => false,
      canResumeTask: () => false,
      canCancelTask: () => false,
      taskPercent: () => 0,
      taskProgressText: () => '0/0',
    }

    const comp = loadCompiledSfc(SFC_PATH, {
      '@/components/ui/button': { Button: StubBox },
      '@/components/ui/input': { Input: StubBox },
      '@/components/ui/setting-card': { SettingCard: StubBox },
      '@/components/ui/alert-dialog': {
        AlertDialog: StubBox,
        AlertDialogContent: StubBox,
        AlertDialogHeader: StubBox,
        AlertDialogFooter: StubBox,
        AlertDialogTitle: StubBox,
        AlertDialogDescription: StubBox,
        AlertDialogCancel: StubBox,
      },
      '../Dl302CasTaskDialog.vue': { __esModule: true, default: StubBox },
      './Dl302CasAutoCard.vue': { __esModule: true, default: StubBox },
      './Dl302CasAssetsCard.vue': { __esModule: true, default: StubBox },
      './Dl302CasTopologyGcCard.vue': { __esModule: true, default: StubBox },
      '@/composables/useDriveTopologyMode': {
        useDriveTopologyMode: () => ({
          isReady: ref(true),
          mode: ref('multi_cross_drive'),
          enabledAccounts: ref([]),
          enabledStorageAccounts: ref([]),
          singleStorageAccount: ref(null),
          enabledDriveTypes: ref(['115', 'quark', '123pan']),
          has123Account: ref(true),
          hasNonStandaloneRole: ref(false),
        }),
      },
      './useDl302State': { useDl302Context: () => ctx },
    })

    const renderFn = comp.setup({}, { expose: () => {}, emit: () => {}, attrs: {}, slots: {} })
    const html = await renderToString(createSSRApp(defineComponent({ render: () => renderFn({}, []) })))

    expect(html).toContain('网盘账号')
    expect(html).not.toContain('驱动账号')
    expect(html).not.toContain('当前驱动下暂无账号')
    expect(html).not.toContain('fast_compute')
    expect(html).toContain('grid gap-4 md:grid-cols-2 xl:grid-cols-3')
    expect(html).toContain('全部 (3)')
    expect(html).toContain('115主号')
    expect(html).toContain('夸克1号')
    expect(html).toContain('123主号')
    expect(html).toContain('天翼云盘、移动云盘、阿里云盘、UC 网盘')
  })
})
