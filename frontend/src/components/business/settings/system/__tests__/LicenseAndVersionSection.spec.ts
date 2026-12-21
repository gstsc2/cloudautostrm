import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { afterEach, describe, expect, it, vi } from 'vitest'
import * as Vue from 'vue'
import { defineComponent, h, nextTick } from 'vue'
import { compileScript, parse } from 'vue/compiler-sfc'
import { http } from '@/api/http'
import * as api from '@/api/license'
import * as policy from '@/composables/useLicensePolicy'
import * as presentation from '../licensePresentation'
import * as clipboard from '@/lib/clipboard'
import { renderer, root, ElementNode } from '../../dl302/__tests__/workbenchHost'

vi.mock('@/api/http', () => ({ http: { get: vi.fn(), post: vi.fn() } }))
const get = vi.mocked(http.get)
const post = vi.mocked(http.post)
const toast = { error: vi.fn(), success: vi.fn(), info: vi.fn() }
const read = (file: string) => fs.readFileSync(path.resolve(__dirname, '..', file), 'utf8')

// Node 测试环境下编译客户端模板，复用工作台的 Vue 渲染器。仅替换通用控件和弹窗外壳。
const wrapper = defineComponent((_, { slots }) => () => h('div', slots.default?.()))
const button = defineComponent((_, { slots }) => () => h('button', slots.default?.()))
const dialog = defineComponent({
  props: { open: Boolean },
  setup: (props, { slots, emit }) => () => props.open && h('div', {
    role: 'alertdialog', onCancel: () => emit('update:open', false),
  }, slots.default?.()),
})
const ui: Record<string, unknown> = {
  vue: Vue,
  'lucide-vue-next': new Proxy({}, { get: () => () => h('svg') }),
  '@/api/license': api,
  '@/lib/clipboard': clipboard,
  '@/composables/useLicensePolicy': policy,
  '@/composables/useToast': { useToast: () => ({ toast }) },
  './licensePresentation': presentation,
  '@/components/ui/button': { Button: button },
  '@/components/ui/input': { Input: defineComponent({
    props: { modelValue: String },
    setup: (props, { emit }) => () => h('input', {
      modelValue: props.modelValue, onInput: (text: string) => emit('update:modelValue', text),
    }),
  }) },
  '@/components/ui/skeleton': { Skeleton: wrapper },
  '@/components/ui/BaseModal.vue': defineComponent({
    props: { open: Boolean },
    setup: (props, { slots }) => () => props.open && h('div', { role: 'dialog' }, [slots.default?.(), slots.footer?.()]),
  }),
  '@/components/ui/alert-dialog': {
    AlertDialog: dialog, AlertDialogContent: wrapper, AlertDialogHeader: wrapper,
    AlertDialogTitle: wrapper, AlertDialogFooter: wrapper, AlertDialogDescription: wrapper,
    AlertDialogCancel: button, AlertDialogAction: button,
  },
}

function compile(file: string) {
  const { descriptor } = parse(read(file), { filename: file })
  const script = compileScript(descriptor, { id: file, inlineTemplate: true })
  const { outputText } = ts.transpileModule(script.content, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true },
  })
  const exports: { default?: Vue.Component } = {}
  new Function('require', 'exports', outputText)((name: string) => ui[name], exports)
  return exports.default!
}

ui['./LicenseSeatSwapModal.vue'] = compile('LicenseSeatSwapModal.vue')
const Section = compile('LicenseAndVersionSection.vue')
const key = 'CAS-PRO-ABCDE-12345-FGHIJ-67890'
const server = 'https://license.example.com'
const first = { device_id: 'a'.repeat(32), device_id_masked: 'aaaa…aaaa', device_label: '书房', bound_at: '2026-01-01', last_heartbeat_at: null }
const second = { ...first, device_id: 'b'.repeat(32), device_id_masked: '', device_label: '卧室' }
const devices = { devices: [first, second], seats_used: 2, max_seats: 2, remaining_swaps_24h: 2 }

function fixture(state: api.LicenseState = 'none', extra: Partial<api.LicenseAndRulesStatus> = {}) {
  const pro = ['pro_active', 'grace', 'fallback_active', 'legacy_grace'].includes(state)
  return {
    app_version: 'v3.3.0', tier: pro ? 'pro' : 'standard', state, device_id: 'local',
    server_url: server, max_seats: 2, seats_used: pro ? 1 : 0, rules_bundle: { version: '1.2' },
    ...extra,
  }
}

let app: ReturnType<typeof renderer.createApp> | undefined
const modal = () => root.all().find(node => node.props.role === 'dialog')
const alert = () => root.all().find(node => node.props.role === 'alertdialog')
const byButton = (name: string, parent = root) => parent.all().find(n => n.tag === 'button' && n.content.trim() === name)!
const input = (placeholder: string, parent = root) => parent.all().find(n => n.tag === 'input' && n.props.placeholder?.includes(placeholder))!

async function settle() {
  await new Promise(resolve => setImmediate(resolve))
  await nextTick()
}
async function click(node: ElementNode) {
  expect(node.props.disabled).toBeFalsy()
  await node.props.onClick()
  await settle()
}
async function fill(node: ElementNode, text: string) {
  node.props.onInput(text)
  await nextTick()
}
async function submit() {
  await root.all().find(node => node.tag === 'form')!.props.onSubmit(new Event('submit'))
  await settle()
}
async function mount(data = fixture()) {
  get.mockResolvedValue({ data })
  app = renderer.createApp(Section)
  app.mount(root)
  await settle()
}
afterEach(() => {
  app?.unmount()
  app = undefined
  vi.unstubAllGlobals()
  vi.resetAllMocks()
})

describe('授权与版本', () => {
  it('离线面板展示完整的本机标识，局域网也可一键复制', async () => {
    const id = '0123456789abcdef'.repeat(4)
    await mount(fixture('none', { device_id: id }))
    const panel = root.all().find(n => n.tag === 'details')!
    expect(panel.content).toContain('本机设备标识（64 位）')
    expect(panel.content).toContain(id)
    const field = { value: '', style: {}, setAttribute: vi.fn(), focus: vi.fn(), select: vi.fn(), setSelectionRange: vi.fn() }
    const execCommand = vi.fn(() => true)
    vi.stubGlobal('navigator', {})
    vi.stubGlobal('document', Object.assign(new EventTarget(), {
      createElement: () => field, body: { appendChild: vi.fn() }, execCommand,
    }))
    await click(byButton('复制设备 ID', panel))
    expect(execCommand).toHaveBeenCalledWith('copy')
    expect(field.value).toBe(id)
    expect(toast.success).toHaveBeenCalledWith('已复制设备 ID')
    execCommand.mockReturnValue(false)
    await click(byButton('复制设备 ID', panel))
    expect(toast.success).toHaveBeenCalledOnce()
    expect(toast.error).toHaveBeenCalledOnce()
  })

  it('展示基础版保障，默认收起证书，未填完整授权码不提交', async () => {
    await mount()
    const panel = root.all().find(n => n.tag === 'details')!
    expect(panel.props.open).toBeFalsy()
    for (const text of ['公益基础版', '个人自建不限时，10 大网盘每种限绑 1 个账号，无需激活即可使用。', '120 分钟', '不删除 .strm', '不锁媒体库', '备份与恢复', '不中断单号播放']) {
      expect(root.content).toContain(text)
    }
    const cells = root.all().filter(n => n.tag === 'td').map(n => n.content)
    expect(cells).toMatchObject([
      expect.stringContaining('10 大网盘每种限绑 1 个账号；基础 OpenList 独立连接'),
      expect.stringContaining('支持同网盘多账号与主子号分工'),
      '本地运行，无需联网核验',
      expect.stringContaining('14 天断网宽限'),
      expect.stringContaining('支持手动创建与播放已有 .cas 清单'),
      expect.stringContaining('CAS 跨盘自动切换与 404 自动补救'),
      expect.stringContaining('内置写入限速保护'),
      expect.stringContaining('OpenList 海外网盘托管'),
      expect.stringContaining('AI 运维助手 35 项全工具'),
      expect.stringContaining('智能自动洗版'),
    ])
    await fill(input('CAS-PRO'), '123')
    await submit()
    expect(post).not.toHaveBeenCalled()
    expect(toast.error).toHaveBeenCalledOnce()
  })

  it.each([
    ['pro_active', '授权生效中'], ['grace', 'Pro 宽限期'], ['fallback_active', '离线版本保底'],
    ['expired_degraded', '已回落基础版'], ['revoked', '授权已解除'], ['time_untrusted', '请校准本机日期'],
    ['invalid_cert', '证书无法验证'], ['device_mismatch', '证书属于其他设备，请点击换机或重新激活'],
  ] as const)('呈现 %s 的状态与指引', async (state, text) => {
    await mount(fixture(state, { fallback_max_version: '3.999.999' }))
    const summary = root.all().find(n => n.tag === 'article')!
    expect(summary.content).toContain(text)
    expect(root.content).toContain('v3.x 全周期保底')
  })

  it.each([
    ['legacy_grace', 60, 35], ['pro_active', 14, 10], ['grace', 14, 1], ['grace', 14, 0],
  ] as const)('区分 %s 的 %i 天进度（剩余 %i 天）', async (state, total, days) => {
    await mount(fixture(state, {
      days_remaining: state === 'legacy_grace' ? days : 100,
      offline_grace_days_remaining: state === 'legacy_grace' ? null : days,
      last_verified_at: '2026-01-02T03:00:00Z',
      legacy_grace_until: '2026-02-14T03:00:00Z',
    }))
    const bar = root.all().find(n => n.props.role === 'progressbar')!
    expect(bar.props['aria-valuemax']).toBe(total)
    expect(bar.props['aria-valuenow']).toBe(days)
    expect(bar.children[0].props.style.width).toBe(`${days / total * 100}%`)
    expect(root.content).toContain(`剩余 ${days} 天`)
    expect(root.content).toContain(state === 'legacy_grace' ? '老用户 60 天无缝过渡' : '上次联网核验')
  })

  it('409 满席位后显式选择第二台设备，确认释放后按原备注继续激活', async () => {
    await mount()
    post.mockRejectedValueOnce({ response: { status: 409, data: { detail: { code: 'SEAT_LIMIT_REACHED' } } } })
      .mockResolvedValueOnce({ data: devices })
      .mockResolvedValueOnce({ data: { ...fixture('pro_active'), seats_used: 1, remaining_swaps_24h: 1 } })
    get.mockResolvedValue({ data: fixture('pro_active') })
    await fill(input('CAS-PRO'), 'abcde12345fghij67890')
    await fill(input('客厅群晖'), '客厅主机')
    expect(input('CAS-PRO').props.modelValue).toBe(key)
    await submit()
    expect(post.mock.calls[1][0]).toBe('/license/devices')
    expect(post.mock.calls[1][1]).toEqual({ license_key: key, server_url: undefined })
    expect(modal()!.content).toContain('席位已满')
    expect(modal()!.content).toContain('最近心跳')
    expect(modal()!.content).not.toContain(second.device_id)
    expect(alert()).toBeUndefined()
    const row = modal()!.all().find(n => n.tag === 'article' && n.content.includes('卧室'))!
    await click(byButton('替换并激活本机', row))
    expect(alert()!.content).toContain('卧室')
    expect(alert()!.content).toContain('今日还可换机 2 次')
    expect(post).toHaveBeenCalledTimes(2)
    await click(byButton('确认换机并激活', alert()))
    expect(post.mock.calls[2][0]).toBe('/license/swap')
    expect(post.mock.calls[2][1]).toMatchObject({
      license_key: key,
      target_device_id: second.device_id,
      server_url: undefined,
      device_label: '客厅主机',
    })
    expect(String(post.mock.calls[2][1].swap_tx_id)).toMatch(/^swap-/)
    expect(alert()).toBeUndefined()
    expect(modal()).toBeUndefined()
    expect(input('CAS-PRO').props.modelValue).toBe('')
    expect(root.content).toContain('授权生效中')
  })

  it('从管理入口补填授权码，保护本机且不猜测剩余换机次数', async () => {
    await mount(fixture('pro_active'))
    await click(byButton('管理已绑设备 / 换机'))
    expect(post).not.toHaveBeenCalled()
    post.mockResolvedValueOnce({ data: {
      ...devices, devices: [{ ...first, is_current: true }, second], remaining_swaps_24h: undefined,
    } })
    await fill(input('CAS-PRO', modal()), key)
    await click(byButton('查看已绑设备'))
    expect(modal()!.content).toContain('本机')
    expect(modal()!.all().filter(n => n.tag === 'button' && n.content.trim() === '替换并激活本机')).toHaveLength(1)
    await click(byButton('替换并激活本机'))
    expect(alert()!.content).toContain('24 小时内最多可换机 3 次')
    expect(alert()!.content).not.toContain('今日还可换机')
    alert()!.props.onCancel()
    await settle()
    expect(alert()).toBeUndefined()
    expect(post).toHaveBeenCalledOnce()
  })

  it('关闭设备列表时取消请求，晚到的结果不会污染下次打开的列表', async () => {
    await mount()
    let resolve!: (response: unknown) => void
    post.mockReturnValueOnce(new Promise(done => { resolve = done }))
    await fill(input('CAS-PRO'), key)
    await click(byButton('管理已绑设备 / 换机'))
    const signal = post.mock.calls[0][2]?.signal
    await click(byButton('关闭', modal()))
    expect(signal?.aborted).toBe(true)
    post.mockResolvedValueOnce({ data: { ...devices, devices: [] } })
    await click(byButton('管理已绑设备 / 换机'))
    resolve({ data: devices })
    await settle()
    expect(modal()!.content).not.toContain('卧室')
  })

  it('其他冲突不触发换机，不直接显示接口返回的错误文本', async () => {
    await mount()
    post.mockRejectedValueOnce({ response: { status: 409, data: { code: 'OTHER', message: 'internal details' } } })
    await fill(input('CAS-PRO'), key)
    await submit()
    expect(modal()).toBeUndefined()
    expect(toast.error.mock.calls[0][0]).not.toContain('internal details')
    expect(input('CAS-PRO').props.modelValue).toBe(key)
  })

  it('离线导入仅提交证书，不混入输入中的授权码和站点', async () => {
    await mount()
    await fill(input('CAS-PRO'), key)
    const textarea = root.all().find(n => n.tag === 'textarea')!
    vi.stubGlobal('Document', ElementNode)
    Object.assign(textarea, { getRootNode: () => root })
    textarea.value = '  {"certificate":"sample"}  '
    textarea.dispatchEvent(new Event('input'))
    await nextTick()
    post.mockResolvedValueOnce({ data: fixture('fallback_active') })
    await click(byButton('导入证书'))
    expect(post.mock.calls[0].slice(0, 2)).toEqual(['/license/activate', { offline_cert_json: '{"certificate":"sample"}' }])
    expect(root.content).toContain('离线版本保底')
    expect(input('CAS-PRO').props.modelValue).toBe(key)
  })

  it('解绑本机需要确认，未远程释放时说明后续步骤', async () => {
    await mount(fixture('pro_active'))
    post.mockResolvedValueOnce({ data: { ...fixture(), remote_unbound: false } })
    await click(byButton('解绑本机'))
    expect(alert()!.content).toContain('本机证书将移除')
    expect(post).not.toHaveBeenCalled()
    await click(byButton('确认解绑', alert()))
    expect(post.mock.calls[0][0]).toBe('/license/deactivate')
    expect(toast.info.mock.calls[0][0]).toContain('管理已绑设备')
    expect(root.content).toContain('基础版不限时')
  })

  it('换机配额为零时保留设备信息，不提供释放操作', async () => {
    await mount()
    post.mockResolvedValueOnce({ data: { ...devices, remaining_swaps_24h: 0 } })
    await fill(input('CAS-PRO'), key)
    await click(byButton('管理已绑设备 / 换机'))
    expect(modal()!.content).toContain('今日还可换机 0 次')
    expect(byButton('替换并激活本机').props.disabled).toBe(true)
    expect(alert()).toBeUndefined()
  })

  it('续租和规则更新自动选择地址，刷新状态不覆盖输入中的备注', async () => {
    await mount(fixture('grace'))
    await fill(input('客厅群晖'), '新备注')
    post.mockResolvedValueOnce({ data: fixture('pro_active') })
    await click(byButton('立即同步续租'))
    expect(post.mock.calls[0].slice(0, 2)).toEqual(['/license/heartbeat', { server_url: undefined }])
    expect(root.content).toContain('授权生效中')
    post.mockResolvedValueOnce({ data: { not_modified: true } })
    await click(byButton('立即检查更新'))
    expect(post.mock.calls[1].slice(0, 2)).toEqual(['/license/rules-bundle/refresh', { force: false }])
    expect(input('客厅群晖').props.modelValue).toBe('新备注')
  })

  it.each([
    ['builtin', '来源：内置默认规则'],
    ['local_cached', '来源：本地已验证规则包'],
    ['remote_signed', '来源：GitHub 在线签名同步'],
    ['signed_hot_update', '来源：GitHub 在线签名同步'],
  ])('检查更新后显示规则来源 %s，手填地址只用于授权', async (source, label) => {
    await mount(fixture('pro_active'))
    await fill(input('默认使用系统配置'), 'https://custom.example.org')
    post.mockResolvedValueOnce({ data: { updated: true, source, counts: {}, version: '3.5.0' } })
    await click(byButton('立即检查更新'))
    expect(post.mock.calls[0][1]).toStrictEqual({ force: false })
    expect(root.content).toContain('自动同步番剧字幕组识别与各网盘防风控参数（默认每日通过 GitHub 自动检查更新）')
    expect(root.content).toContain(label)
    post.mockResolvedValueOnce({ data: fixture('pro_active') })
    await click(byButton('立即同步续租'))
    expect(post.mock.calls[1][1]).toEqual({ server_url: 'https://custom.example.org' })
  })

  it('激活后晚到的查询不能覆盖新状态', async () => {
    await mount()
    let resolve!: (response: unknown) => void
    get.mockReturnValueOnce(new Promise(done => { resolve = done }))
    const previous = byButton('刷新状态').props.onClick()
    await fill(input('CAS-PRO'), key)
    post.mockResolvedValueOnce({ data: fixture('pro_active') })
    await submit()
    expect(get.mock.calls.at(-1)?.[1]?.signal?.aborted).toBe(true)
    resolve({ data: fixture('device_mismatch') })
    await previous
    await settle()
    expect(root.content).toContain('授权生效中')
    expect(root.content).not.toContain('设备不匹配')
  })

  it('并发读取共用快照，最后一个使用者卸载时取消请求', async () => {
    let current!: ReturnType<typeof policy.useLicensePolicy>
    const Probe = defineComponent(() => {
      current = policy.useLicensePolicy()
      return () => null
    })
    get.mockReturnValue(new Promise(() => {}))
    const showSecond = Vue.ref(true)
    app = renderer.createApp(() => h('div', [h(Probe), showSecond.value && h(Probe)]))
    app.mount(root)
    expect(get).toHaveBeenCalledOnce()
    const signal = get.mock.calls[0][1]?.signal
    showSecond.value = false
    await nextTick()
    expect(signal?.aborted).toBe(false)
    void current.refreshLicensePolicy()
    expect(signal?.aborted).toBe(true)
    const next = get.mock.calls[1][1]?.signal
    app.unmount()
    app = undefined
    expect(next?.aborted).toBe(true)
  })

  it('检查授权入口、层级与文案', () => {
    expect(read('SystemMaintenanceSection.vue')).toContain('LicenseAndVersionSection')
    expect(read('../../../../pages/SettingsPage.vue')).toContain("license: { section: 'system'")
    expect(read('../../../ui/pro-badge/ProFeatureBadge.vue')).toContain('/settings?section=license')
    expect(read('LicenseSeatSwapModal.vue')).toContain('z-[80]')
    expect(read('LicenseSeatSwapModal.vue')).toContain('z-[95]')
    for (const file of ['LicenseAndVersionSection.vue', 'LicenseSeatSwapModal.vue', 'licensePresentation.ts',
      '../../../ui/pro-badge/ProFeatureBadge.vue', '../../../../composables/useLicensePolicy.ts', '../../../../api/license.ts']) {
      expect(read(file)).not.toMatch(/\u8d2d\u4e70|\u6c38\u4e45|\u514d\u8d39|2\s*\u53f0|\u5907\u80ce|Py[C]apsule|EVP[_]DigestVerify|gar[b]le|Lease[P]ayloadV2|50[0]06|toast\.warning|Go\s*数据面|<Sheet|<Tabs/)
    }
  })
})
