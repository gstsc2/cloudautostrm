import fs from 'node:fs'
import path from 'node:path'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { nextTick } from 'vue'
import { type ElementNode, renderer, root, body } from './workbenchHost'
import Panel from '../Dl302MultiAccountWorkbenchPanel.vue'
import { buildRoutingPolicy } from '../routingPolicy'
import { getDriveBuiltinPolicyInfo } from '../dl302Guides'
import { http } from '@/api/http'
import type { RoutingPolicyV2 } from '@/types/dl302'

vi.mock('@/api/http', () => ({ http: { get: vi.fn(), patch: vi.fn(), put: vi.fn(), post: vi.fn() } }))
const { errorToast, infoToast, successToast } = vi.hoisted(() => ({
  errorToast: vi.fn(), infoToast: vi.fn(), successToast: vi.fn(),
}))
vi.mock('@/composables/useToast', () => ({
  useToast: () => ({ toast: { success: successToast, info: infoToast, error: errorToast } }),
}))

function fixture() {
  return {
    routing_revision: 'hash-1', saved_revision: 8, applied_go_revision: 8, go_snapshot_synced: true, go_snapshot_error: '',
    readiness_summary: { ready_replicas: 4, warnings: [] as string[] },
    outcome_metrics: { link_delivery_rate: 0.95, confirmed_playback_rate: 0.3, feedback_coverage_rate: 0.35,
      unknown_rate: 0.65, policy_reject_rate: 0, upstream_error_rate: 0.02, timeout_rate: null },
    proxy_detection: { egress_trust: 'ambiguous', suggested_cidr: '192.0.2.4/32', requires_confirmation: true },
    provider_capabilities: { '115': { remote_delete: true }, guangya: { remote_delete: false } },
    compiled_policy: { warnings: [] as string[], effective_accounts: { 1: { enabled: true, proxy: false } } },
    policy_v2: {
      revision: 8, schema_version: 2,
      deployment: { environment: 'cloud_vps', expected_viewers: 7, verified_home_egress: false,
        trusted_proxy_cidrs: ['192.0.2.1/32'], proxy: { enabled_drives: [] as string[], max_mbps: 0, max_streams: 0 } },
      drive_packs: { '115': { enabled: true, write_per_hour: 7 } },
      account_topology: [
        { account_id: 1, drive_type: '115', role: 'storage', cold_miss_master_temp_allow: false, max_qps: 2 },
        { account_id: 2, drive_type: 'guangya', role: 'storage_and_playback', cold_miss_master_temp_allow: false },
      ],
    },
    global_policy: { trusted_proxy_cidrs: [], default_master_policy: 'master_fallback_only', route_strategy: 'priority',
      strict_lease_proxy_fallback: false, strict_lease_max_ips: 0, strict_lease_hold_sec: 1800, entry_rate_limit_mode: 'observe',
      prefer_cached_account: true, sticky_scope: 'auto', entry_cold_rpm: 120, entry_hot_rpm: 600, entry_proxy_concurrency: 32,
      entry_metadata_rpm: 300, playback_write_max_per_min: 30, playback_write_max_per_hour: 240, dl2_jit_timeout_sec: 10,
      cross_drive_offload_mode: 'off', replica_disk_trigger_pct: 80, replica_hot_play_threshold: 5, peer_sub_relay_enabled: true },
    accounts: [
      { id: 1, name: '主库', drive_type: '115', enabled: true, account_role: 'master', priority: 1,
        dl2_weight: 100, master_playback_policy: 'master_storage_only', can_master_storage_only: true },
      { id: 2, name: '光鸭', drive_type: 'guangya', enabled: true, account_role: 'standalone', priority: 2,
        dl2_weight: 100, master_playback_policy: 'inherit' },
    ],
  }
}

function withPlayer() {
  const state = fixture()
  Object.assign(state.accounts[1], { drive_type: '115', account_role: 'sub_player', master_account_id: 1,
    offload_mode: 'auto', replica_cache_dir: '/old', replica_quota_gb: 100 })
  Object.assign(state.policy_v2.account_topology[1], { drive_type: '115', role: 'playback', sources: [1],
    offload_mode: 'auto', replica_cache_dir: '/old', replica_limit_gib: 100 })
  return state
}

let app: ReturnType<typeof renderer.createApp>
async function mount(state = fixture(), config?: () => Promise<{ quark_play_mode: string }>, stats: unknown[] = [], seeds: unknown[] = []) {
  vi.mocked(http.get).mockImplementation(async url => ({ data: url === '/dl302/config' ? await config?.()
    : url.endsWith('/replica-cleanup/history') ? { items: [], runs: [], by_account: [], total_items: 0, total_freed_bytes: 0 }
    : url === '/playback/stats' ? { total: 123, trend: [{ bucket: '16:00', total: 1 }] }
    : url === '/playback/seeding-dashboard' ? { summary: { success: 8, failed: 2 }, by_target: seeds }
    : url === '/dl2/edge/dashboard' ? { fleet_summary: { online_nodes: 2, total_nodes: 3, active_sessions_total: 7 } }
    : url === '/notifications/risk-alerts-config' ? { enabled: true, failure_rate_pct: 30, cooldown_seconds: 300, failure_min_samples: 5 }
    : url.endsWith('/replica-jobs')
    ? { items: [], summary: { pending: 3 } } : url.endsWith('/drive-tuning') ? { drives: [] }
      : url === '/dl2/stats' ? { routing: { accounts: stats } } : state } as any))
  vi.mocked(http.put).mockResolvedValue({ data: state })
  app = renderer.createApp(Panel)
  app.mount(root)
  await settle()
}
async function settle() {
  await new Promise(resolve => setImmediate(resolve))
  await nextTick()
}
const nodes = () => [...root.all(), ...body.all()]
const byId = (id: string) => nodes().find(n => n.props['data-testid'] === id)
const button = (text: string) => nodes().find(n => n.tag === 'button' && n.content.includes(text))!
const input = (name: string) => nodes().find(n => n.props.name === name)
async function click(node: ElementNode) {
  expect(node.props.disabled).toBeFalsy()
  await node.props.onClick()
  await settle()
}
async function toggle(node: ElementNode) {
  node.checked = !node.checked
  node.dispatchEvent(new Event('change'))
  await nextTick()
}
async function choose(select: ElementNode, value: string) {
  expect(select.options.some(option => option.value === value)).toBe(true)
  for (const option of select.options) option.selected = option.value === value
  select.dispatchEvent(new Event('change'))
  await nextTick()
}
function field(label: string, tag = 'input') {
  return nodes().find(n => n.tag === 'label' && n.content.includes(label))!.all().find(n => n.tag === tag)!
}
afterEach(() => {
  app?.unmount()
  vi.unstubAllGlobals()
  vi.resetAllMocks()
})

describe('Policy V2 workbench', () => {
  it('saves traffic balancing as the global strategy', async () => {
    await mount()
    await click(byId('route-least_used')!)
    expect(root.content).toContain('优先把新播放分给今日流量用得最少的账号')
    await click(button('保存并生效'))
    expect(vi.mocked(http.put).mock.calls[0][1].global_policy).toEqual({ route_strategy: 'least_used' })
  })

  it.each([['', 'least_used'], ['least_used', '']])('changes 123 strategy from %s to %s without replacing drive settings', async (from, to) => {
    const state = fixture()
    state.global_policy.route_strategy = 'sticky_ip'
    state.accounts[1].drive_type = state.policy_v2.account_topology[1].drive_type = '123pan'
    const pack = { enabled: true, write_per_min: 3, remote_delete: false }
    Object.assign(state.policy_v2.drive_packs, { '123pan': { ...pack, ...(from && { route_strategy: from }) } })
    await mount(state)
    await click(byId('drive-nav-123pan')!)
    const select = byId('drive-route-strategy-123pan')!
    expect(select.props.disabled).toBeFalsy()
    expect(select.value).toBe(from)
    expect(select.content).toContain('跟随全局（固定账号）')
    select.props.onChange({ target: { value: to } })
    await nextTick()
    await click(byId('workbench-simulate-open-btn')!)
    vi.mocked(http.post).mockResolvedValueOnce({ data: { results: [] } })
    await click(byId('workbench-simulate-run-btn')!)
    await click(button('关闭'))
    await click(button('保存并生效'))
    const payload = vi.mocked(http.put).mock.calls[0][1]
    expect(payload.policy_v2.drive_packs).toEqual({
      '115': { enabled: true, write_per_hour: 7 },
      '123pan': { ...pack, ...(to && { route_strategy: to }) },
    })
    expect(payload.global_policy?.route_strategy).toBeUndefined()
    expect(vi.mocked(http.post).mock.calls[0][1].policy_v2.drive_packs).toEqual(payload.policy_v2.drive_packs)
  })

  it('toggles per-drive auto_proxy_on_direct_failure, tracks dirty state, and preserves untouched drive pack fields', async () => {
    const state = fixture()
    state.accounts[1].drive_type = state.policy_v2.account_topology[1].drive_type = '123pan'
    const pack123 = { enabled: true, write_per_min: 5, route_strategy: 'least_used' as const }
    Object.assign(state.policy_v2.drive_packs, { '123pan': pack123 })
    await mount(state)
    await click(byId('drive-nav-123pan')!)
    const checkbox = byId('drive-auto-proxy-123pan')!
    expect(checkbox.props.checked).toBe(false)
    expect(checkbox.props.disabled).toBeFalsy()
    expect(root.content).toContain('直连受限时自动借中转兜底')
    const label = nodes().find(n => n.tag === 'label' && n.content.includes('直连受限时自动借中转兜底'))!
    expect(label.props.title).toBe('仅在所有直连账号因异地地址受限或 403/限流无法播放时，自动借已开启的本机/边缘中转临时救场，不影响正常直连。')

    // Turn ON -> dirty, then turn back OFF -> clean again (field originally absent)
    checkbox.props.onChange({ target: { checked: true } })
    await nextTick()
    expect(byId('workbench-save-bar')!.content).toContain('1 项未保存')
    checkbox.props.onChange({ target: { checked: false } })
    await nextTick()
    expect(button('保存并生效').props.disabled).toBe(true)

    // Turn ON and save + simulate
    checkbox.props.onChange({ target: { checked: true } })
    await nextTick()
    await click(byId('workbench-simulate-open-btn')!)
    vi.mocked(http.post).mockResolvedValueOnce({ data: { results: [] } })
    await click(byId('workbench-simulate-run-btn')!)
    await click(button('关闭'))
    await click(button('保存并生效'))
    const payload = vi.mocked(http.put).mock.calls[0][1]
    expect(payload.policy_v2.drive_packs).toEqual({
      '115': { enabled: true, write_per_hour: 7 },
      '123pan': { ...pack123, auto_proxy_on_direct_failure: true },
    })
    expect(vi.mocked(http.post).mock.calls[0][1].policy_v2.drive_packs).toEqual(payload.policy_v2.drive_packs)
  })

  it('preserves explicit false when disabling a previously enabled auto_proxy_on_direct_failure drive pack', async () => {
    const state = fixture()
    Object.assign(state.policy_v2.drive_packs['115'], { auto_proxy_on_direct_failure: true })
    await mount(state)
    await click(byId('drive-nav-115')!)
    const checkbox = byId('drive-auto-proxy-115')!
    expect(checkbox.props.checked).toBe(true)
    checkbox.props.onChange({ target: { checked: false } })
    await nextTick()
    expect(byId('workbench-save-bar')!.content).toContain('1 项未保存')
    await click(button('保存并生效'))
    expect(vi.mocked(http.put).mock.calls[0][1].policy_v2.drive_packs['115']).toEqual({
      enabled: true, write_per_hour: 7, auto_proxy_on_direct_failure: false,
    })
  })

  it.each([[12.4 * 1024 ** 3, '12.4 GB'], [512 * 1024 ** 2, '512 MB'], [0, '']])('shows 123 usage for %s bytes', async (bytes, label) => {
    const state = fixture()
    state.accounts[1].drive_type = '123pan'
    await mount(state, undefined, [1, 2].map(account_id => ({ account_id, daily_streamed_bytes: bytes })))
    await click(byId('drive-nav-123pan')!)
    if (label) expect(root.content).toContain('今日约用 ' + label)
    else expect(root.content).not.toContain('今日约用')
    await click(byId('drive-nav-115')!)
    expect(root.content).not.toContain('今日约用')
  })

  it('keeps drive route strategy dropdowns editable while draft is dirty', async () => {
    const state = fixture()
    state.global_policy.route_strategy = 'priority'
    state.accounts[1].drive_type = state.policy_v2.account_topology[1].drive_type = '123pan'
    await mount(state)
    await click(byId('route-least_used')!)
    expect(byId('workbench-save-bar')!.content).toContain('1 项未保存')
    await click(byId('drive-nav-123pan')!)
    const pan123Select = byId('drive-route-strategy-123pan')!
    expect(pan123Select.props.disabled).toBeFalsy()
    expect(pan123Select.props.class).toContain('max-w-full')
    pan123Select.props.onChange({ target: { value: 'sticky_ip' } })
    await nextTick()
    expect(pan123Select.props.disabled).toBeFalsy()
    await click(byId('drive-nav-115')!)
    const pan115Select = byId('drive-route-strategy-115')!
    expect(pan115Select.props.disabled).toBeFalsy()
    pan115Select.props.onChange({ target: { value: 'weighted_rr' } })
    await nextTick()
    await click(button('保存并生效'))
    const payload = vi.mocked(http.put).mock.calls[0][1]
    expect(payload.global_policy).toEqual({ route_strategy: 'least_used' })
    expect(payload.policy_v2.drive_packs).toEqual({
      '115': { enabled: true, write_per_hour: 7, route_strategy: 'weighted_rr' },
      '123pan': { enabled: true, route_strategy: 'sticky_ip' },
    })
  })

  it('preserves non-zero 123 account traffic when stats return 0 without duplicate badges', async () => {
    const state = fixture()
    Object.assign(state.accounts[1], { drive_type: '123pan', dl2_daily_streamed_bytes: 12 * 1024 ** 3 })
    state.accounts.push({ ...state.accounts[1], id: 3, name: '停用123', enabled: false, dl2_daily_streamed_bytes: 2 * 1024 ** 3 })
    await mount(state, undefined, [{ account_id: 2, daily_streamed_bytes: 0 }, { account_id: 3, daily_streamed_bytes: 0 }])
    await click(byId('drive-nav-123pan')!)
    expect(root.content).toContain('今日约用 12.0 GB')
    expect(root.content).toContain('今日约用 2.0 GB')
    expect(root.content).not.toContain('今日已播')
    expect(root.content.match(/今日约用/g)).toHaveLength(2)
  })

  it('warns about trusted reverse proxy when only a per-drive override selects sticky_ip', async () => {
    const state = fixture()
    state.global_policy.route_strategy = 'least_used'
    state.global_policy.strict_lease_max_ips = 0
    state.proxy_detection.requires_confirmation = false
    state.policy_v2.deployment.trusted_proxy_cidrs = []
    state.accounts[1].drive_type = state.policy_v2.account_topology[1].drive_type = '123pan'
    await mount(state)
    expect(byId('workbench-preflight-warnings')).toBeUndefined()
    await click(byId('drive-nav-123pan')!)
    const select = byId('drive-route-strategy-123pan')!
    select.props.onChange({ target: { value: 'sticky_ip' } })
    await nextTick()
    expect(byId('workbench-preflight-warnings')?.content).toContain('使用反向代理时，请核对可信服务器地址')
  })

  it('falls back safely when global route_strategy is an unexpected legacy value', async () => {
    const state = fixture()
    state.global_policy.route_strategy = 'auto' as any
    await mount(state)
    expect(root.content).toContain('按顺序使用账号，账号忙或无法播放时换下一个。')
  })

  it.each([
    ['off', '仅出故障时换'], ['wan_only', '仅外网时换'], ['always', '优先换其他盘'],
  ])('keeps the playback option %s bound to its original value', async (mode, label) => {
    const state = fixture()
    state.global_policy.cross_drive_offload_mode = mode === 'off' ? 'always' : 'off'
    await mount(state)
    expect(root.content).toContain('有其他网盘同片时生效')
    expect(root.content).toContain('别的网盘里也有同一部片时，看片自动换过去放，替原盘减压。')
    expect(root.content).toContain('给新子号复制影片时，优先让已经有片的老子号分享过去，少占用主号分享次数（仅 115 / 夸克 / UC 生效）。')
    const option = byId('offload-' + mode)!
    expect(option.content).toBe(label)
    await click(option)
    await click(button('保存并生效'))
    expect(vi.mocked(http.put).mock.calls[0]?.[1]).toMatchObject({ global_policy: { cross_drive_offload_mode: mode } })
  })

  it.each(['115', 'quark', 'uc', '123pan', 'aliyun'])('shows the enabled sharing badge only on supported drives (%s)', async drive => {
    const state = withPlayer()
    state.accounts.push({ ...state.accounts[1], id: 3, name: '子号乙' })
    for (const account of state.accounts) account.drive_type = drive
    await mount(state)
    expect(root.content.includes('已允许子号互传')).toBe(['115', 'quark', 'uc'].includes(drive))
    await toggle(byId('workbench-peer-relay-toggle')!)
    expect(root.content).not.toContain('已允许子号互传')
  })

  it('shows same-drive options and distinguishes missing and enabled cross-drive targets', async () => {
    const state = fixture()
    state.accounts.push({ ...state.accounts[0], id: 3, name: '123 主库', drive_type: '123pan' })
    await mount(state)

    expect(byId('overview-guangya')!.content).toContain('已接入接收盘 · 123 云盘')
    await click(byId('overview-123pan')!)
    const receiver = byId('workbench-drive-seeding-hint-123pan')!
    expect(receiver.content).toContain('同盘复制：可零流量秒传到 123 云盘播放子号')
    expect(receiver.content).toContain('跨盘秒传：可接收天翼、夸克、UC、百度、光鸭发来的同片零流量秒传；传到其他网盘需先下载核对')
    const subLink = byId('workbench-drive-add-link-123pan')!
    expect(subLink.props.href).toBe('/drives')
    expect(subLink.content).toBe('去添加123 云盘播放子号 →')

    await click(byId('drive-nav-115')!)
    expect(byId('workbench-drive-seeding-hint-115')!.content).toContain('跨盘秒传：可凭文件指纹尝试零流量秒传至阿里云盘（阿里云端已有同片时生效）')
    const combinedLink = byId('workbench-drive-add-link-115')!
    expect(combinedLink.props.href).toBe('/drives')
    expect(combinedLink.content).toBe('去添加播放子号或阿里云盘 →')

    await click(byId('drive-nav-guangya')!)
    const source = byId('workbench-drive-seeding-hint-guangya')!
    expect(source.content).toContain('跨盘秒传：可凭文件指纹尝试零流量秒传至 123 云盘（123 云端已有同片时生效）')
    expect(source.content).toContain('已接入接收盘：123 云盘')
    expect(byId('workbench-drive-add-link-guangya')).toBeUndefined()
  })

  it('offers only the missing target when a sub-account is enabled but the target is disabled', async () => {
    const state = withPlayer()
    state.accounts.push({ ...state.accounts[0], id: 3, name: '阿里', drive_type: 'aliyun', enabled: false })
    await mount(state)

    await click(byId('drive-nav-115')!)
    expect(byId('workbench-drive-seeding-hint-115')!.content).not.toContain('已接入接收盘')
    expect(byId('workbench-drive-add-link-115')!.content).toBe('去添加阿里云盘 →')
  })

  it('projects explicit modes by account ID even without legacy rows and preserves the original policy', () => {
    const policy_v2 = withPlayer().policy_v2 as RoutingPolicyV2
    const policy = buildRoutingPolicy({ policy_v2 }, policy_v2.deployment,
      new Map([[1, false], [2, false]]), {}, [
        { account_id: 2, offload_mode: 'existing_only', replica_quota_gb: 51, replica_cache_dir: '/player' },
        { account_id: 1, master_playback_policy: 'master_active' },
      ])
    expect(policy.account_topology).toMatchObject([
      { account_id: 1, master_playback_policy: 'master_active', role: 'storage_and_playback', max_qps: 2 },
      { account_id: 2, offload_mode: 'existing_only', replica_limit_gib: 51, replica_cache_dir: '/player' },
    ])
    expect(policy_v2.account_topology[1]).toMatchObject({ replica_cache_dir: '/old', replica_limit_gib: 100 })
  })

  it('locks down every media relay control, including expanded tuning, and clears budgets on save', async () => {
    const state = fixture()
    state.policy_v2.deployment.environment = 'cloud_vps_proxy'
    state.policy_v2.deployment.proxy = { enabled_drives: ['115'], max_streams: 2, max_mbps: 30 }
    state.global_policy.strict_lease_proxy_fallback = true
    await mount(state)
    await click(byId('workbench-advanced-engine-toggle')!)
    expect(body.content).not.toContain('子号全忙或冷却')
    expect(body.content).toContain('同时经本机中转')
    await click(button('完成（回主栏保存）'))
    await click(byId('environment-cloud_vps')!)
    expect(root.content).toContain('本机不转发视频')
    await click(byId('workbench-advanced-engine-toggle')!)
    expect(body.content).not.toMatch(/子号全忙或冷却|同时经本机中转/)
    await click(button('完成（回主栏保存）'))
    await click(byId('overview-115')!)
    await click(byId('workbench-tune-1')!)
    expect(body.content).not.toContain('账号专用代理')
    await click(button('完成（回主栏保存）'))
    await click(byId('workbench-proxy-toggle')!)
    expect(byId('proxy-drive-115')).toBeUndefined()
    expect(input('max_streams')).toBeUndefined()
    await click(button('完成（回主栏保存）'))
    await click(button('保存并生效'))
    expect(http.put).toHaveBeenCalledWith('/dl302/routing-workbench', {
      expected_revision: 'hash-1', expected_policy_revision: 8, policy_v2: expect.any(Object),
      global_policy: { strict_lease_proxy_fallback: false }, account_updates: [],
    }, { headers: { 'X-Silent-Toast': '1' } })
    expect(vi.mocked(http.put).mock.calls[0][1].policy_v2.deployment.proxy)
      .toEqual({ enabled_drives: [], max_streams: 0, max_mbps: 0 })
  })

  it('auto-assigns advertised recommended drives on proxy env switch and still requires both budgets before saving', async () => {
    await mount()
    await click(byId('proxy-allow')!)
    await click(byId('workbench-proxy-toggle')!)
    expect(byId('proxy-drive-quark')).toBeUndefined()
    expect(byId('proxy-drive-guangya')).toBeDefined()
    expect(byId('proxy-drive-guangya')!.checked).toBe(true)
    await toggle(byId('proxy-drive-115')!)
    input('max_streams')!.props.onInput({ target: { value: '0' } })
    await nextTick()
    expect(button('保存并生效').props.disabled).toBe(true)
    input('max_streams')!.props.onInput({ target: { value: '3' } })
    input('max_mbps')!.props.onInput({ target: { value: '0' } })
    await nextTick()
    expect(button('保存并生效').props.disabled).toBe(true)
    input('max_mbps')!.props.onInput({ target: { value: '45' } })
    await nextTick()
    await click(button('完成（回主栏保存）'))
    await click(button('保存并生效'))
    expect(vi.mocked(http.put).mock.calls[0][1].policy_v2.deployment.proxy)
      .toEqual({ enabled_drives: ['guangya', '115'], max_streams: 3, max_mbps: 45 })
  })

  it('keeps Guangya protected, toggles storage only, preserves untouched fields and refreshes', async () => {
    const state = fixture()
    await mount(state)
    await click(byId('overview-guangya')!)
    expect(root.content).toContain('仅存不删 · 保护原片')
    expect(root.content).toContain('已禁用远程删除')
    expect(byId('cold-miss-2')).toBeUndefined()
    await click(byId('drive-nav-115')!)
    expect(byId('cold-miss-1')!.checked).toBe(false)
    await toggle(byId('cold-miss-1')!)
    await click(button('保存并生效'))
    const policy = structuredClone(state.policy_v2)
    policy.account_topology[0].cold_miss_master_temp_allow = true
    Object.assign(policy.account_topology[0], { master_playback_policy: 'master_storage_only' })
    expect(http.put).toHaveBeenCalledWith('/dl302/routing-workbench', {
      expected_revision: 'hash-1', expected_policy_revision: 8, policy_v2: policy, global_policy: {}, account_updates: [],
    }, { headers: { 'X-Silent-Toast': '1' } })
    expect(http.patch).not.toHaveBeenCalled()
    expect(vi.mocked(http.get).mock.calls.filter(([url]) => url === '/dl302/routing-workbench')).toHaveLength(2)
  })

  it('shows honest outcomes, deduplicated warnings and a recheck that keeps drafts', async () => {
    const state = fixture()
    state.applied_go_revision = 7
    state.compiled_policy.warnings = state.readiness_summary.warnings = ['Legacy media proxy settings are inactive under cloud_vps.']
    await mount(state)
    expect(root.content).not.toContain('规则已同步生效')
    expect(root.content.match(/原来的中转设置已停用/g)).toHaveLength(1)
    expect(root.content).toMatch(/获取链接成功率.*95%.*确认开始播放的比例.*30%.*播放结果未知.*65%/s)
    await click(byId('overview-115')!)
    expect(root.content).toMatch(/规则拦截 0%.*网盘异常 2%.*超时 —/s)
    await toggle(byId('cold-miss-1')!)
    vi.mocked(http.get).mockResolvedValueOnce({ data: { ...state, applied_go_revision: 8, go_snapshot_error: '校验失败' } })
    await click(button('重新检查同步'))
    expect(http.get).toHaveBeenCalledWith('/dl302/routing-workbench', { params: { reconcile_sync: 1 } })
    expect(root.content).toContain('校验失败')
    expect(root.content).not.toContain('规则已同步生效')
    expect(byId('cold-miss-1')!.checked).toBe(true)
  })

  it('123 网盘未设地址上限时，最近的观看地址计入在播统计，且不显示释放按钮', async () => {
    const state = withPlayer()
    for (const row of [...state.accounts, ...state.policy_v2.account_topology]) row.drive_type = '123pan'
    Object.assign(state, { strict_lease_total: 0 })
    Object.assign(state.accounts[1], {
      active_strict_leases: 0, recent_viewer_ip_count: 1,
      recent_viewer_ips: [{ client_ip: '39.144.155.117', request_count: 1, seconds_ago: 10 }],
    })
    await mount(state)
    expect(byId('status-playing')!.content.trim()).toBe('正在播放 1')
    expect(root.content).toContain('当前观看地址（IP） 1 个')
    await click(byId('status-playing')!)
    expect(byId('workbench-recent-ips-2')!.content).toContain('39.144.155.117')
    expect(byId('workbench-quick-release-2')).toBeUndefined()
    expect(root.content).not.toContain('释放观看地址')
  })

  it('多个账号使用同一观看地址时只计一次，已停用账号不计入', async () => {
    const state = fixture()
    Object.assign(state.accounts[0], { active_leases: [{ client_ip: '192.0.2.1' }] })
    Object.assign(state.accounts[1], { recent_viewer_ips: [{ client_ip: '192.0.2.1' }, { client_ip: '192.0.2.2' }] })
    state.accounts.push({ ...state.accounts[1], id: 3, enabled: false })
    Object.assign(state.accounts[2], { recent_viewer_ips: [{ client_ip: '192.0.2.3' }] })
    await mount(state)
    expect(byId('status-playing')!.content.trim()).toBe('正在播放 2')
    expect(root.content).toContain('当前观看地址（IP） 2 个')
  })

  it('shows recent requests on unrestricted 123pan players independently of active leases', async () => {
    const state = withPlayer()
    for (const row of [...state.accounts, ...state.policy_v2.account_topology]) row.drive_type = '123pan'
    const ips = ['39.144.155.117', '192.0.2.8', '2001:db8::1']
    Object.assign(state.accounts[1], {
      active_strict_leases: 0, recent_viewer_ip_count: ips.length,
      recent_viewer_ips: ips.map((client_ip, i) => ({
        client_ip, request_count: 3 - i, seconds_ago: i * 65, last_seen_at: '2026-12-21T00:00:00Z',
      })),
    })
    await mount(state)
    expect(byId('workbench-lease-detail-btn-2')!.content).toContain('未设地址上限（不限同时观看）')
    const recent = byId('workbench-recent-ips-2')!
    expect(recent.content).toContain('近 30 分钟请求 IP（3）：39.144.155.117、192.0.2.8 等 3 个')
    expect(recent.content).not.toContain(ips[2])
    expect(byId('workbench-recent-ips-1')).toBeUndefined()
    expect(byId('workbench-quick-release-2')).toBeUndefined()
    await click(recent)
    expect(body.content).toContain('近 30 分钟实际请求播放的客户端地址（IP）')
    for (const ip of ips) expect(body.content).toContain(ip)
    expect(body.content).toContain('请求 3 次 · 刚刚')
    expect(body.content).toContain('请求 1 次 · 2 分钟前')
    await click(button('关闭'))
    await click(byId('workbench-lease-detail-btn-1')!)
    expect(body.content).toContain('近 30 分钟内暂无客户端请求此账号。')
  })

  it('keeps minute, hour, daily, stored and idle seeding chips on their own player rows', async () => {
    const state = withPlayer()
    for (const id of [3, 4, 5, 6]) state.accounts.push({ ...state.accounts[1], id, name: '子号' + id })
    Object.assign(state, { write_budget_snapshot: { accounts: {
      2: { last_minute_attempts: 1, last_hour_attempts: 2 }, 3: { last_hour_attempts: 3 },
      5: { replicas_created_total: 4 },
    } } })
    await mount(state, undefined, [], [
      { drive: '115', account_name: '子号4', last_at: '2026-12-21T00:00:00Z', success: 2, total: 3 },
    ])
    const rows = root.all().filter(n => n.tag === 'article' && n.props.class?.includes('account-row'))
    const chips = ['刚刚参与播种', '近 1 小时播种 3 次', '近 24 小时播种 2/3', '已存副本 4 部', '暂未参与播种']
    chips.forEach((chip, index) => {
      const row = rows.find(n => n.all().some(el => el.props['data-testid'] === 'workbench-lease-detail-btn-' + (index + 2)))!
      expect(chips.filter(label => row.content.includes(label))).toEqual([chip])
    })
  })

  it('shows Go IP details, history and freeze separately and reloads after clearing', async () => {
    const state = fixture()
    Object.assign(state.compiled_policy.effective_accounts[1], { max_egress: 1, ip_history_min: 120 })
    Object.assign(state, { authority_source: 'go_authority', authority_ready: true, authority_epoch: 14, strict_lease_total: 1 })
    Object.assign(state.accounts[0], {
      runtime_source: 'go_authority', active_strict_leases: 1,
      active_leases: [{ client_ip: '192.0.2.8', expires_in_sec: 20 }],
      cooldown_leases_count: 1, cooldown_leases: [{ client_ip: '192.0.2.9', cooldown_remaining_sec: 16 }],
      ip_history_count: 2, ip_history_remaining_sec: 91, risk_frozen: true, risk_freeze_remaining_sec: 45,
    })
    await mount(state)
    expect(http.get).toHaveBeenCalledWith('/dl302/routing-workbench', { params: undefined })
    expect(root.content).toContain('播放服务在线')
    expect(root.content).toContain('规则已同步生效')
    expect(root.content).not.toMatch(/\u7eaa元|\u8d26本|\u51c6入引擎|#14/)
    expect(root.content).toContain('当前观看地址（IP） 1 个')
    expect(root.content).toMatch(/115 保护期.*历史观看地址 2 个.*剩余 1 分钟 31 秒/s)
    expect(root.content).toContain('风控冷却中，已冻结 · 剩余 45 秒')
    await click(byId('workbench-lease-detail-btn-1')!)
    expect(body.content).toContain('192.0.2.8')
    expect(body.content).toContain('192.0.2.9')
    expect(body.content).toContain('只清除当前和历史观看地址，不会解除风控冷却，也不会重置复制次数。')
    const refreshed = structuredClone(state)
    Object.assign(refreshed.accounts[0], { active_strict_leases: 0, active_leases: [], cooldown_leases: [],
      cooldown_leases_count: 0, ip_history_count: 0, ip_history_remaining_sec: 0, risk_freeze_remaining_sec: 42 })
    vi.mocked(http.post).mockResolvedValueOnce({ data: { cleared_total: 2 } })
    vi.mocked(http.get).mockResolvedValueOnce({ data: refreshed })
    await click(body.all().find(n => n.tag === 'button' && n.content.includes('清除本号观看地址记录'))!)
    expect(http.post).toHaveBeenCalledWith('/dl302/routing-workbench/accounts/1/release-leases')
    expect(root.content).toContain('当前观看地址（IP） 0 个')
    expect(root.content).toContain('风控冷却中，已冻结 · 剩余 42 秒')
    expect(body.content).not.toContain('192.0.2.8')
  })

  it('signals delayed data and reconciles the applied version with Go on demand', async () => {
    const state = fixture()
    await mount({ ...state, authority_source: 'ledger_db', authority_ready: false, applied_go_revision: 6 })
    expect(root.content).toContain('播放服务离线，显示本地记录')
    expect(root.content).toContain('播放服务尚未就绪')
    expect(root.content).not.toContain('规则已同步生效')
    vi.mocked(http.get).mockResolvedValueOnce({ data: { ...state, authority_source: 'go_authority', authority_ready: true } })
    await click(button('重新检查同步'))
    expect(http.get).toHaveBeenCalledWith('/dl302/routing-workbench', { params: { reconcile_sync: 1 } })
    expect(root.content).toContain('规则已同步生效')
    expect(successToast).toHaveBeenCalledExactlyOnceWith('已刷新，规则已同步生效')
    expect(root.content).not.toContain('播放服务尚未就绪')
  })

  it('never reports a historical acknowledgement as live while offline, even after saving', async () => {
    const state = { ...fixture(), authority_ready: false, authority_source: 'go_authority', authority_epoch: 9 }
    await mount(state)
    const offline = '已保存（播放服务离线，待恢复后核对）'
    const badge = root.all().find(n => n.tag === 'span' && n.content === offline)
    expect(badge?.props.class).toContain('bg-amber')
    await click(byId('overview-115')!)
    expect(root.content).not.toMatch(/规则已同步生效|播放服务在线|\u7eaa元|\u8d26本|\u51c6入引擎/)
    await toggle(byId('cold-miss-1')!)
    await click(button('保存并生效'))
    expect(infoToast).toHaveBeenCalledWith(offline)
    expect(successToast).not.toHaveBeenCalled()
    expect(root.content).not.toContain('规则已同步生效')
  })

  it.each(['resolve', 'reject'])('ignores a late Quark config %s after a newer load', async outcome => {
    const state = withPlayer()
    for (const account of state.accounts) account.drive_type = 'quark'
    for (const node of state.policy_v2.account_topology) node.drive_type = 'quark'
    const slow = Promise.withResolvers<{ quark_play_mode: string }>()
    const config = vi.fn().mockReturnValueOnce(slow.promise)
      .mockResolvedValueOnce({ quark_play_mode: outcome === 'resolve' ? 'all_streaming' : 'download' })
    await mount(state, config)
    await toggle(byId('cold-miss-1')!)
    vi.mocked(http.put).mockRejectedValueOnce({ response: { status: 409 } })
    await click(button('保存并生效'))
    await click(byId('workbench-discard-btn')!)
    expect(config).toHaveBeenCalledTimes(2)
    const warning = '多人观看原画会消耗下载额度'
    expect(root.content.includes(warning)).toBe(outcome === 'reject')
    if (outcome === 'resolve') slow.resolve({ quark_play_mode: 'download' })
    else slow.reject(new Error('旧请求失败'))
    await settle()
    expect(root.content.includes(warning)).toBe(outcome === 'reject')
  })

  it('shows the reason only on unfinished replica jobs', async () => {
    await mount()
    const get = vi.mocked(http.get).getMockImplementation()!
    const items = ['failed', 'completed', 'verified', 'ready'].map((state, id) => ({
      state, id, attempts: 1, drive_type: '115', last_error: id ? '旧错误' : '4200040 限制分享',
    }))
    vi.mocked(http.get).mockImplementation((url, options) => url.endsWith('/replica-jobs')
      ? Promise.resolve({ data: { items, summary: {} } } as any) : get(url, options))
    await click(byId('workbench-jobs-toggle')!)
    await vi.waitFor(() => expect(byId('workbench-job-error')?.content).toBe('原因：网盘暂时限制了分享，请稍后重试。'))
    expect(body.content).toContain('子号复制队列')
    expect(body.content).toContain('查看后台正在往播放子号复制哪些影片')
    expect(body.content).not.toMatch(/4200040|旧错误/)
    expect(body.all().filter(n => n.props['data-testid'] === 'workbench-job-error')).toHaveLength(1)
  })

  it('shows a fallback for failed replicas without details and uses a supplied reason', async () => {
    await mount()
    const get = vi.mocked(http.get).getMockImplementation()!
    const items = ['', '文件已移除'].map((reason, id) => ({
      state: 'failed', id, attempts: 1, drive_type: '115', last_error: '  ', reason,
    }))
    vi.mocked(http.get).mockImplementation((url, options) => url.endsWith('/replica-jobs')
      ? Promise.resolve({ data: { items, summary: {} } } as any) : get(url, options))
    await click(byId('workbench-jobs-toggle')!)
    await vi.waitFor(() => expect(body.content).toContain('暂无失败明细，请查看运行日志'))
    expect(body.content).toContain('文件已移除')
  })

  it('loads the queue count up front, defers cleanup history and locks immediate actions on edits', async () => {
    await mount()
    expect(vi.mocked(http.get).mock.calls.some(([url]) => url.endsWith('/replica-cleanup/history'))).toBe(false)
    expect(byId('workbench-jobs-toggle')!.content).toMatch(/子号复制队列\s*\(3\)/)
    expect(byId('workbench-jobs-toggle')!.props.title).toBe('查看后台正在往播放子号复制哪些影片')
    expect(byId('workbench-replica-gc-card')).toBeUndefined()
    expect(byId('workbench-replica-cleanup-btn')).toBeUndefined()
    await click(byId('workbench-cleanup-toggle')!)
    await vi.waitFor(() => expect(byId('workbench-replica-gc-card')).toBeDefined())
    const threshold = byId('workbench-replica-gc-card')!.all().find(n => n.tag === 'input')!
    threshold.props.onInput({ target: { value: '75' } })
    await nextTick()
    expect(byId('workbench-replica-cleanup-btn')!.props.disabled).toBe(true)
    expect(body.content).toContain('1 项未保存')
    await click(button('完成（回主栏保存）'))
    await click(button('保存并生效'))
    expect(vi.mocked(http.put).mock.calls[0][1].global_policy).toEqual({ replica_disk_trigger_pct: 75 })
    await click(byId('workbench-jobs-toggle')!)
    await vi.waitFor(() => expect(vi.mocked(http.get).mock.calls.some(([url]) => url.endsWith('/replica-jobs'))).toBe(true))
  })

  it('keeps trust unchanged until explicit confirmation, then adds once to the draft', async () => {
    await mount()
    expect(button('保存并生效').props.disabled).toBe(true)
    expect(root.content).toContain('192.0.2.4/32')
    await click(button('确认信任此反向代理'))
    expect(root.content).not.toContain('确认信任此反向代理')
    expect(http.patch).not.toHaveBeenCalled()
    await click(button('保存并生效'))
    expect(vi.mocked(http.put).mock.calls[0][1].policy_v2.deployment.trusted_proxy_cidrs)
      .toEqual(['192.0.2.1/32', '192.0.2.4/32'])
  })

  it('saves account, global and deployment edits together against the two original revisions', async () => {
    const state = fixture()
    state.accounts[0].master_playback_policy = 'master_active'
    state.policy_v2.account_topology[0].role = 'storage_and_playback'
    await mount(state)
    await click(byId('proxy-allow')!)
    await click(byId('overview-115')!)
    await toggle(byId('workbench-peer-relay-toggle')!)
    await choose(byId('workbench-inline-master-policy-1')!, 'master_storage_only')
    await toggle(byId('cold-miss-1')!)
    await click(button('保存并生效'))
    expect(http.put).toHaveBeenCalledTimes(1)
    expect(http.patch).not.toHaveBeenCalled()
    expect(http.put).toHaveBeenCalledWith('/dl302/routing-workbench', {
      expected_revision: 'hash-1', expected_policy_revision: 8,
      global_policy: { peer_sub_relay_enabled: false },
      account_updates: [{ account_id: 1, master_playback_policy: 'master_storage_only' }],
      policy_v2: {
        ...state.policy_v2,
        deployment: {
          ...state.policy_v2.deployment,
          environment: 'home_nas',
          verified_home_egress: false,
          proxy: { enabled_drives: ['guangya'], max_streams: 8, max_mbps: 300 },
        },
        account_topology: [
          { ...state.policy_v2.account_topology[0], role: 'storage', master_playback_policy: 'master_storage_only', cold_miss_master_temp_allow: true },
          state.policy_v2.account_topology[1],
        ],
      },
    }, { headers: { 'X-Silent-Toast': '1' } })
  })

  it('projects the same normalized account edits into the V2 policy in a mixed save', async () => {
    const state = withPlayer()
    state.policy_v2.account_topology[0].cold_miss_master_temp_allow = true
    await mount(state)
    await click(byId('proxy-allow')!)
    await choose(byId('workbench-inline-master-policy-1')!, 'master_active')
    await click(byId('workbench-tune-2')!)
    await choose(field('何时复制到子号', 'select'), 'existing_only')
    await click(byId('workbench-tune-more-2')!)
    for (const [label, value] of [
      ['缓存目录（不可为 /）', '  /movies/cache  '], ['单号缓存配额上限', '345.7'],
      ['每秒最多获取链接', '2.5'], ['每日最多获取链接', '700'],
      ['同时观看的地址数', '3'], ['更换地址后等待', '12.5'],
    ]) field(label).props.onInput({ target: { value } })
    await nextTick()
    await click(button('完成（回主栏保存）'))
    await click(button('保存并生效'))
    const { account_updates, policy_v2 } = vi.mocked(http.put).mock.calls[0][1]
    expect(account_updates).toEqual([
      { account_id: 1, master_playback_policy: 'master_active' },
      { account_id: 2, offload_mode: 'existing_only', replica_cache_dir: '/movies/cache', replica_quota_gb: 346,
        dl2_max_qps: 2.5, dl2_daily_redirect_limit: 700, strict_lease_max_ips: 3, ip_switch_cooldown_sec: 750 },
    ])
    expect(policy_v2.deployment.environment).toBe('home_nas')
    expect(policy_v2.account_topology).toMatchObject([
      { account_id: 1, role: 'storage_and_playback', cold_miss_master_temp_allow: false,
        master_playback_policy: 'master_active', max_qps: 2 },
      { account_id: 2, role: 'playback', sources: [1], offload_mode: 'existing_only', replica_cache_dir: '/movies/cache',
        replica_limit_gib: 346, max_qps: 2.5, daily_redirect_limit: 700,
        custom_max_egress: 3, custom_ip_history_min: 13 },
    ])
    expect(state.policy_v2.account_topology[1]).toMatchObject({ replica_cache_dir: '/old', offload_mode: 'auto' })
  })

  it.each(['account', 'topology'])('normalizes legacy %s modes in the form and on save', async source => {
    const state = withPlayer()
    const row = source === 'account' ? state.accounts[1] : state.policy_v2.account_topology[1]
    Object.assign(row, { offload_mode: 'mirror\u005fonly' })
    await mount(state)
    await click(byId('workbench-tune-2')!)
    const select = field('何时复制到子号', 'select') as ElementNode & { selectedIndex: number }
    expect(select.options[select.selectedIndex].value).toBe('existing_only')
    await click(button('完成（回主栏保存）'))
    await click(byId('proxy-allow')!)
    await click(button('保存并生效'))
    const { account_updates, policy_v2 } = vi.mocked(http.put).mock.calls[0][1]
    expect(account_updates).toEqual([])
    expect(policy_v2.account_topology[1].offload_mode).toBe('existing_only')
    expect(row).toMatchObject({ offload_mode: 'mirror\u005fonly' })
  })

  it('uses provider and scan profile values before static defaults', () => {
    const base = getDriveBuiltinPolicyInfo('123pan')
    expect(base.chips).toEqual(expect.arrayContaining([
      '零流量秒传到子号', '不限同时观看地址数', '子号每分钟最多复制 30 次', '每秒扫描 2.5 次 · 同时运行 2 个任务',
      '多人同时观看受限时临时复制一份播放',
    ]))
    expect(base.summary).toContain('自动复制一份临时播放')
    expect(getDriveBuiltinPolicyInfo('115', { recent_ip_history_min: 45 }).summary).toContain('等待 45 分钟')
    const live = getDriveBuiltinPolicyInfo('123pan', {
      strict_egress: true, max_concurrent_egress_default: 3, recent_ip_history_min: 10,
      write_per_min: 7, remote_delete: false,
    }, { default_rps: 1.75, default_concurrency: 4 })
    expect(live.chips).toEqual(expect.arrayContaining([
      '单号限 3 个地址 · 换地址等 10 分', '禁用远程删除', '子号每分钟最多复制 7 次', '每秒扫描 1.75 次 · 同时运行 4 个任务',
    ]))
  })

  it('shows exhausted player quota and full IP slots even with a healthy score', async () => {
    const state = withPlayer()
    Object.assign(state.accounts[1], { active_strict_leases: 1 })
    Object.assign(state.compiled_policy.effective_accounts, { 2: { enabled: true, max_egress: 1 } })
    await mount(state, undefined, [
      { account_id: 2, quota_exhausted: true, health_score: 100, last_error: 'code=5113 自用下载流量不足' },
      { account_id: 1, health_score: 100, last_error: 'old error' },
    ])
    expect(byId('workbench-account-error-1')).toBeUndefined()
    await click(byId('status-alert')!)
    expect(root.content).toContain('流量耗尽')
    expect(root.content).toContain('观看地址已满')
    expect(byId('workbench-account-error-2')!.content).toContain('今日播放流量已用完')
  })

  it('keeps past restrictions out of alerts and clears current playback limits', async () => {
    const state = withPlayer()
    Object.assign(state.accounts[0], { drive_type: '123pan', share_recently_restricted: true, capacity_unknown: true })
    Object.assign(state.accounts[1], { drive_type: '123pan', dl2_daily_streamed_bytes: 2500000000, dl2_quota_exhausted: true })
    await mount(state)
    expect(root.content).toContain('近 24 小时曾受限')
    expect(root.content).toContain('空间未知')
    expect(root.content).toContain('今日约用 2.3 GB')
    expect(root.content).not.toContain('今日已播')
    await click(byId('status-alert')!)
    expect(root.content).not.toContain('近 24 小时曾受限')
    vi.mocked(http.post).mockResolvedValueOnce({ data: { ok: true, account_id: 2, cleared: true } })
    await byId('clear-cooldown-2')!.props.onClick(new Event('click'))
    await settle()
    expect(http.post).toHaveBeenCalledWith('/drive-accounts/2/clear-cooldown', null, expect.anything())
    expect(successToast).toHaveBeenCalledWith('已解除冷却，账号可重新参与播放')
  })

  it('hides idle budgets', async () => {
    const state = withPlayer()
    Object.assign(state, { write_budget_snapshot: { accounts: {
      '2': { last_minute_attempts: 0, last_hour_attempts: 0, rejected_total: 0 },
    } } })
    await mount(state)
    expect(byId('workbench-write-budget-strip')).toBeUndefined()
  })

  it('shows only active names, including a rejection with no writes', async () => {
    const state = withPlayer()
    Object.assign(state, { write_budget_snapshot: { accounts: {
      '1': { last_minute_attempts: 0, last_hour_attempts: 0 },
      '子号': { rejected_total: 12 },
    } } })
    await mount(state)
    const strip = byId('workbench-write-budget-strip')!
    expect(strip.content).toContain('子号')
    expect(strip.content).toContain('拦截 12')
    expect(strip.content).not.toContain('主库')
  })

  it('shows share restrictions in alerts and inherited defaults on the drive and tuning forms', async () => {
    const state = withPlayer()
    Object.assign(state.accounts[0], { share_restricted: true, share_cooldown_remaining_sec: 120, share_restricted_reason: 'errno=4200040 限制分享' })
    await mount(state)
    const header = byId('workbench-drive-builtin-policy-115')!
    expect(header.content).toContain('单号限 1 个地址 · 换地址等 120 分')
    expect(header.content).toContain('每秒扫描 1.0 次 · 同时运行 1 个任务')
    expect(header.props.title).toContain('换地址等待 2 小时')
    await click(byId('status-alert')!)
    expect(byId('workbench-badge-share-restricted-1')!.content).toBe('分享暂时受限 · 2分')
    expect(byId('workbench-account-error-1')!.content).toContain('网盘暂时限制了分享')
    expect(byId('workbench-tune-2')).toBeUndefined()
    await click(byId('workbench-tune-1')!)
    expect(byId('tuning-builtin-policy-summary')!.content).toContain(header.props.title)
    expect(field('同时观看的地址数').props.placeholder).toBe('默认 1 个')
  })

  it.each([[null, '—'], [undefined, '—'], [0, '0'], [12, '12']] as const)(
    'displays the measured rejection count or a dash for %s', async (rejected, expected) => {
      const state = withPlayer()
      Object.assign(state, { write_budget_snapshot: { accounts: {
        '2': { last_minute_attempts: null, last_hour_attempts: 3, rejected_total: rejected },
      } } })
      await mount(state)
      const strip = byId('workbench-write-budget-strip')!
      expect(strip.content).toContain('115 · 光鸭')
      expect(strip.content).not.toContain('2近 1 分')
      expect(strip.content).toContain('近 1 分钟 — · 近 1 小时 3')
      expect(strip.content).toContain('拦截 ' + expected)
    })

  it('preserves V2 playback choices when only deployment changes and legacy values differ', async () => {
    const state = withPlayer()
    state.accounts[0].master_playback_policy = 'inherit'
    Object.assign(state.policy_v2.account_topology[0], { role: 'storage_and_playback', master_playback_policy: 'master_active' })
    Object.assign(state.policy_v2.account_topology[1], { offload_mode: 'existing_only' })
    await mount(state)
    await click(byId('workbench-tune-2')!)
    const select = field('何时复制到子号', 'select') as ElementNode & { selectedIndex: number }
    expect(select.options[select.selectedIndex].value).toBe('existing_only')
    await click(button('完成（回主栏保存）'))
    await click(byId('proxy-allow')!)
    await click(button('保存并生效'))
    const { account_updates, policy_v2 } = vi.mocked(http.put).mock.calls[0][1]
    expect(account_updates).toEqual([])
    expect(policy_v2.account_topology).toEqual(state.policy_v2.account_topology)
  })

  it('clears limits without leaking legacy sentinels and restores automatic seeding and inherited playback', async () => {
    const state = withPlayer()
    Object.assign(state.accounts[1], { offload_mode: 'mirror\u005fonly', dl2_max_qps: 3, dl2_daily_redirect_limit: 20,
      strict_lease_max_ips: 2, ip_switch_cooldown_sec: 120 })
    Object.assign(state.policy_v2.account_topology[1], { offload_mode: 'existing_only', max_qps: 3,
      daily_redirect_limit: 20, custom_max_egress: 2, custom_ip_history_min: 2 })
    await mount(state)
    await choose(byId('workbench-inline-master-policy-1')!, 'inherit')
    await click(byId('workbench-tune-2')!)
    await choose(field('何时复制到子号', 'select'), 'auto')
    await click(byId('workbench-tune-more-2')!)
    for (const label of ['每秒最多获取链接', '每日最多获取链接', '同时观看的地址数', '更换地址后等待']) {
      field(label).props.onInput({ target: { value: '' } })
    }
    field('单号缓存配额上限').props.onInput({ target: { value: '0' } })
    await nextTick()
    await click(button('完成（回主栏保存）'))
    await click(button('保存并生效'))
    const { account_updates, policy_v2 } = vi.mocked(http.put).mock.calls[0][1]
    expect(account_updates[1]).toMatchObject({ strict_lease_max_ips: -1, dl2_max_qps: null, dl2_daily_redirect_limit: null })
    expect(policy_v2.account_topology).toMatchObject([
      { role: 'storage_and_playback', master_playback_policy: 'master_fallback_only' },
      { offload_mode: 'auto', max_qps: 0, daily_redirect_limit: 0,
        custom_max_egress: 0, custom_ip_history_min: 0, replica_limit_gib: 0 },
    ])
  })

  it('does not suggest trusting a direct peer or an address covered by saved trust', async () => {
    const state = fixture()
    state.proxy_detection.egress_trust = 'direct_verified'
    await mount(state)
    expect(root.content).not.toContain('确认信任此反向代理')
    const trusted = fixture()
    trusted.proxy_detection.requires_confirmation = false
    trusted.policy_v2.deployment.trusted_proxy_cidrs = ['192.0.2.0/24']
    vi.mocked(http.get).mockResolvedValueOnce({ data: trusted })
    await click(button('重新检查同步'))
    expect(root.content).not.toContain('确认信任此反向代理')
  })

  it('surfaces unverified reverse proxy observed on playback telemetry for one-click confirmation', async () => {
    const state = fixture()
    state.proxy_detection = {
      egress_trust: 'ambiguous',
      suggested_cidr: '192.168.9.122/32',
      requires_confirmation: true,
      source: 'playback_telemetry',
      playback_suggested_cidrs: ['192.168.9.122/32'],
    }
    await mount(state)
    expect(root.content).toContain('最近播放时，反向代理服务器')
    expect(root.content).toContain('192.168.9.122/32')
    await click(button('确认信任此反向代理'))
    expect(root.content).not.toContain('确认信任此反向代理')
  })

  it('retains all edits for an explicit retry after a network error', async () => {
    await mount()
    await click(byId('overview-115')!)
    await toggle(byId('workbench-peer-relay-toggle')!)
    await toggle(byId('cold-miss-1')!)
    vi.mocked(http.put).mockRejectedValueOnce(new Error('连接失败'))
    await click(button('保存并生效'))
    expect(byId('cold-miss-1')!.checked).toBe(true)
    expect(errorToast).toHaveBeenCalledWith('连接失败')
    await click(button('保存并生效'))
    expect(http.put).toHaveBeenCalledTimes(2)
    expect(vi.mocked(http.put).mock.calls[1]).toEqual(vi.mocked(http.put).mock.calls[0])
    expect(http.patch).not.toHaveBeenCalled()
  })

  it('blocks a stale save on HTTP 409 and waits for an explicit reload', async () => {
    await mount()
    await click(byId('overview-115')!)
    await toggle(byId('cold-miss-1')!)
    vi.mocked(http.put).mockRejectedValueOnce({ response: { status: 409 } })
    await click(button('保存并生效'))
    expect(errorToast).toHaveBeenCalledWith('检测到配置已在其他窗口更新，为防覆盖已取消本次保存，请刷新最新配置后重做')
    expect(byId('cold-miss-1')!.checked).toBe(true)
    expect(button('保存并生效').props.disabled).toBe(true)
    await button('保存并生效').props.onClick()
    expect(http.put).toHaveBeenCalledTimes(1)
    expect(http.patch).not.toHaveBeenCalled()
    const latest = fixture()
    latest.saved_revision = 9
    latest.policy_v2.deployment.environment = 'home_nas'
    vi.mocked(http.get).mockImplementation(async url => ({ data: url.endsWith('routing-workbench') ? latest : { drives: [] } } as any))
    await click(byId('workbench-discard-btn')!)
    expect(byId('proxy-allow')!.props['aria-pressed']).toBe(true)
    await click(byId('drive-nav-115')!)
    expect(byId('cold-miss-1')!.checked).toBe(false)
  })

  it('uses the fresh engine acknowledgement after saving', async () => {
    await mount()
    await click(byId('proxy-allow')!)
    const pending = fixture()
    pending.saved_revision = pending.policy_v2.revision = 9
    pending.go_snapshot_synced = false
    pending.go_snapshot_error = '未收到回复'
    vi.mocked(http.get).mockResolvedValueOnce({ data: pending })
    await click(button('保存并生效'))
    expect(root.content).not.toContain('规则已同步生效')
    expect(root.content).toContain('未收到回复')
    expect(vi.mocked(http.put).mock.calls[0][1].policy_v2.deployment)
      .toMatchObject({
        environment: 'home_nas',
        verified_home_egress: false,
        proxy: { enabled_drives: ['guangya'], max_streams: 8, max_mbps: 300 },
      })
  })

  it('previews role, bindings and protection before submitting', async () => {
    await mount()
    await click(byId('overview-115')!)
    await click(button('改角色'))
    expect(body.content).toMatch(/账号角色.*主存号.*绑定主号.*主号保护.*只存片，不播放/s)
    const roles = body.all().find(n => n.tag === 'select')!
    expect(roles.options.map(option => option.value)).toEqual(['primary', 'sub_player'])
    expect(body.content).toContain('系统会核对内容，再按「换其他网盘播放」的设置选择网盘')
    expect(body.content).not.toContain('115 主号配 115 子号')
    await choose(roles, 'sub_player')
    expect(body.content).toContain('115 主号配 115 子号')
    expect(body.content).toContain('「跨盘秒传」设置自动备份')
    expect(body.content).toContain('自动切换到有同一部影片的网盘')
    const diff = body.all().find(n => n.props['data-testid'] === 'role-diff')!
    expect(diff.content).toContain('主存号 → 播放子号')
    expect(diff.content).toContain('只存片，不播放 → 不适用')
    expect(http.post).not.toHaveBeenCalled()
  })

  it('shows existing backup accounts as information and sends a real primary role on conversion', async () => {
    const state = fixture()
    state.accounts[0].account_role = 'cas_backup'
    state.accounts[0].master_playback_policy = 'inherit'
    state.policy_v2.account_topology[0].role = 'cas_backup'
    await mount(state)
    await click(byId('overview-115')!)
    expect(root.content).toContain('跨盘备份号')
    await click(button('改角色'))
    const roles = body.all().find(n => n.props['data-testid'] === 'workbench-role-select')!
    expect(roles.options.map(option => option.value)).toEqual(['primary', 'sub_player'])
    expect(body.content).toContain('跨盘备份号 → 主存号')
    const updated = structuredClone(state)
    updated.accounts[0].account_role = 'master'
    updated.policy_v2.account_topology[0].role = 'storage_and_playback'
    vi.mocked(http.post).mockResolvedValueOnce({ data: updated })
    await click(body.all().find(n => n.props['data-testid'] === 'workbench-role-confirm-btn')!)
    expect(http.post).toHaveBeenCalledWith('/dl302/routing-workbench/account-role',
      expect.objectContaining({ account_id: 1, account_role: 'master' }))
    expect(root.content).not.toContain('跨盘备份号')
  })

  it('never submits a legacy fallback even when the deployment permits relay', async () => {
    const state = withPlayer()
    state.policy_v2.deployment.environment = 'cloud_vps_proxy'
    state.policy_v2.deployment.proxy = { enabled_drives: ['115'], max_streams: 2, max_mbps: 30 }
    state.global_policy.strict_lease_proxy_fallback = true
    await mount(state)
    await click(byId('workbench-simulate-open-btn')!)
    vi.mocked(http.post).mockResolvedValueOnce({ data: { results: [] } })
    await click(byId('workbench-simulate-run-btn')!)
    expect(http.post).toHaveBeenCalledWith('/dl302/routing-workbench/simulate', expect.objectContaining({
      draft_global_policy: expect.objectContaining({ strict_lease_proxy_fallback: false }),
    }), { headers: { 'X-Silent-Toast': '1' } })
    await click(button('关闭'))
    await toggle(byId('cold-miss-1')!)
    await click(button('保存并生效'))
    expect(http.put).toHaveBeenCalledWith('/dl302/routing-workbench', expect.objectContaining({
      global_policy: expect.objectContaining({ strict_lease_proxy_fallback: false }),
    }), expect.anything())
  })

  it('lets the simulator alone report an invalid viewer IP', async () => {
    await mount(withPlayer())
    await click(byId('workbench-simulate-open-btn')!)
    const viewers = field('模拟观看地址', 'textarea')
    viewers.value = '999.999.999.999'
    viewers.dispatchEvent(new Event('input'))
    vi.mocked(http.post).mockRejectedValueOnce({ response: { data: { message: '无效的模拟 IP 地址' } } })
    await click(byId('workbench-simulate-run-btn')!)
    expect(http.post).toHaveBeenCalledWith('/dl302/routing-workbench/simulate',
      expect.objectContaining({ client_ips: [viewers.value] }), { headers: { 'X-Silent-Toast': '1' } })
    expect(errorToast).toHaveBeenCalledExactlyOnceWith('无效的模拟 IP 地址')
  })

  it('修改观看地址后清空旧结果，忽略修改前发出的请求', async () => {
    await mount(withPlayer())
    await click(byId('workbench-simulate-open-btn')!)
    vi.mocked(http.post).mockResolvedValueOnce({ data: { results: [] } })
    await click(byId('workbench-simulate-run-btn')!)
    expect(body.content).toContain('预演结果')
    const viewers = field('模拟观看地址', 'textarea')
    viewers.value = '192.168.1.50'
    viewers.dispatchEvent(new Event('input'))
    await nextTick()
    expect(body.content).not.toContain('预演结果')
    let resolve!: (result: any) => void
    vi.mocked(http.post).mockImplementationOnce(() => new Promise(done => { resolve = done }))
    const pending = click(byId('workbench-simulate-run-btn')!)
    viewers.value = '192.168.1.51'
    viewers.dispatchEvent(new Event('input'))
    resolve({ data: { results: [] } })
    await pending
    expect(body.content).not.toContain('预演结果')
  })

  it('opens alert settings and simulation in separate dialogs', async () => {
    await mount()
    await click(byId('workbench-risk-toggle')!)
    expect(body.content).toContain('主动告警已开启')
    await click(button('关闭'))
    await click(byId('workbench-simulate-open-btn')!)
    expect(body.content).toContain('部署环境和中转权限以已保存规则为准')
    expect(body.content).not.toContain('主动告警已开启')
  })

  it('shows activity and filters the account tree without dropping drafts', async () => {
    const state = withPlayer()
    Object.assign(state.accounts[1], { active_strict_leases: 1, cooldown_leases_count: 1 })
    await mount(state)
    expect(root.content).toContain('123 次')
    expect(root.content).toContain('近 24 小时复制')
    expect(root.content).toContain('成功 8 · 失败 2')
    expect(root.content).toContain('在线 2 / 3')
    await toggle(byId('cold-miss-1')!)
    for (const filter of ['playing', 'alert']) {
      await click(byId('status-' + filter)!)
      expect(byId('workbench-tune-1')).toBeUndefined()
      expect(byId('workbench-quick-release-2')!.content).toContain('清除地址记录')
    }
    await click(byId('status-protected')!)
    expect(byId('workbench-tune-2')).toBeUndefined()
    expect(byId('cold-miss-1')!.checked).toBe(true)
  })

  it('refreshes saved cleanup items after a run', async () => {
    await mount()
    await click(byId('workbench-cleanup-toggle')!)
    await vi.waitFor(() => expect(body.content).toContain('暂无清理记录'))
    const account = { drive_type: '115', account_id: 12, account_name: '子号甲', freed_bytes: 1024 ** 3 }
    const saved = { items: [{ ...account, title: '风景.mkv', reason: 'stale_deleted', ts: '2026-12-01T00:00:00Z' }],
      by_account: [{ ...account, evicted_count: 1 }], runs: [], total_items: 1, total_freed_bytes: account.freed_bytes }
    vi.mocked(http.post).mockResolvedValueOnce({ data: { ok: true, evicted_count: 1, freed_bytes: account.freed_bytes } })
    const get = vi.mocked(http.get).getMockImplementation()!
    vi.mocked(http.get).mockImplementation((url, options) => url.endsWith('/replica-cleanup/history')
      ? Promise.resolve({ data: saved } as any) : get(url, options))
    await click(byId('workbench-replica-cleanup-btn')!)
    await vi.waitFor(() => expect(body.content).toContain('风景.mkv'))
    expect(body.content).toContain('子号甲')
    expect(body.content).toContain('1.00 GB')
    expect(body.content).toContain('已删除失效的缓存影片')
    expect(vi.mocked(http.get).mock.calls.filter(([url]) => url.endsWith('/replica-cleanup/history'))).toHaveLength(2)
  })

  it.each(['home_nas', 'cloud_vps_proxy'])('restores edited relay settings and the exact %s mode after pure redirect', async environment => {
    const state = fixture()
    Object.assign(state.policy_v2.deployment, {
      environment, verified_home_egress: environment === 'home_nas',
      proxy: { enabled_drives: ['115'], max_streams: 7, max_mbps: 109 },
    })
    await mount(state)
    expect(root.content).toContain('确认信任此反向代理')
    await click(byId('workbench-proxy-toggle')!)
    expect(body.content).toContain('确认信任此反向代理')
    expect(byId('limit-revproxy')!.checked).toBe(environment === 'cloud_vps_proxy')
    await toggle(byId('proxy-drive-guangya')!)
    input('max_streams')!.props.onInput({ target: { value: '5' } })
    input('max_mbps')!.props.onInput({ target: { value: '123' } })
    await nextTick()
    expect(body.content).toContain('3 项未保存')
    await click(button('完成（回主栏保存）'))
    await click(byId('environment-cloud_vps')!)
    await click(byId('workbench-proxy-toggle')!)
    expect(byId('limit-revproxy')!.props.disabled).toBe(true)
    expect(byId('verified-home-egress')!.props.disabled).toBe(true)
    expect(byId('verified-home-egress')!.checked).toBe(false)
    await click(button('完成（回主栏保存）'))
    await click(byId('proxy-allow')!)
    expect(root.content).toContain('已选 2 个网盘 · 5 路 / 123 Mbps')
    await click(button('保存并生效 (3)'))
    expect(vi.mocked(http.put).mock.calls[0][1].policy_v2.deployment).toEqual({
      ...state.policy_v2.deployment, environment, verified_home_egress: environment === 'home_nas',
      proxy: { enabled_drives: ['115', 'guangya'], max_streams: 5, max_mbps: 123 },
    })
  })

  it.each(['home_nas', 'cloud_vps_proxy', 'cloud_vps'])('maps relay controls to %s and enforces independent public addresses', async environment => {
    const state = fixture()
    await mount(state)
    await click(byId('proxy-allow')!)
    await click(byId('workbench-proxy-toggle')!)
    const home = byId('verified-home-egress')!
    expect(home.checked).toBe(false)
    await toggle(home)
    expect(home.checked).toBe(true)
    await toggle(byId('limit-revproxy')!)
    expect(home.checked).toBe(false)
    expect(home.props.disabled).toBe(true)
    if (environment !== 'cloud_vps_proxy') {
      await toggle(byId('limit-revproxy')!)
      expect(home.checked).toBe(false)
      expect(home.props.disabled).toBe(false)
      await toggle(home)
    }
    await click(button('完成（回主栏保存）'))
    if (environment === 'cloud_vps') await click(byId('environment-cloud_vps')!)
    await click(byId('route-sticky_ip')!)
    await click(byId('offload-always')!)
    await click(button('保存并生效'))
    const payload = vi.mocked(http.put).mock.calls[0][1]
    expect(payload.global_policy).toEqual({ route_strategy: 'sticky_ip', cross_drive_offload_mode: 'always' })
    expect(payload.policy_v2.deployment).toEqual({
      ...state.policy_v2.deployment, environment, verified_home_egress: environment === 'home_nas',
      proxy: environment === 'cloud_vps' ? { enabled_drives: [], max_streams: 0, max_mbps: 0 }
        : { enabled_drives: ['guangya'], max_streams: 8, max_mbps: 300 },
    })
  })

  it('puts disabled masters below enabled players and locks their routing controls', async () => {
    const state = withPlayer()
    Object.assign(state.accounts[0], { enabled: false, ip_history_count: 1 })
    Object.assign(state.accounts[1], { name: '115 播放号', active_strict_leases: 1 })
    for (const acc of state.accounts) Object.assign(acc, { daily_share_used: 0, effective_daily_share_limit: 60 })
    await mount(state, undefined, state.accounts.map(acc => ({ account_id: acc.id, health_score: 100 })))

    const rows = byId('workbench-drive-card-115')!.all().filter(n => n.props.class?.includes('account-row'))
    expect(rows).toHaveLength(2)
    const [active, disabled] = rows
    expect(active.content).toContain('115 播放号')
    expect(active.content).toContain('100分')
    expect(active.content).toContain('今日分享 0/60')
    expect(byId('workbench-tune-2')!.props.disabled).toBeFalsy()
    expect(disabled.content).toContain('主库')
    expect(disabled.props.class).toContain('opacity-60')
    expect(disabled.content).toContain('已禁用 · 不参与分流播放')
    expect(disabled.content).toContain('已停用')
    expect(disabled.content).not.toMatch(/100分|今日分享|获取链接成功/)
    expect(byId('cold-miss-1')).toBeUndefined()
    const role = disabled.all().find(n => n.tag === 'button' && n.content.includes('改角色'))
    for (const control of [byId('workbench-inline-master-policy-1'), byId('workbench-tune-1'), role, byId('workbench-quick-release-1')]) {
      expect(control?.props.disabled).toBe(true)
      expect(control?.props.title).toBe('请先前往「网盘账号」页启用后再调整')
    }
  })

  it('counts and prefills only enabled 115 accounts', async () => {
    const state = withPlayer()
    state.accounts[0].enabled = false
    await mount(state)
    expect(byId('guard-115')!.content).toContain('1 个账号可预填')
    await click(button('一键开启推荐保护'))
    expect(byId('guard-115')!.content).toContain('已预填 1 个账号')
    await click(button('保存并生效'))
    expect(vi.mocked(http.put).mock.calls[0][1].account_updates).toEqual([
      { account_id: 2, strict_lease_max_ips: 1, ip_switch_cooldown_sec: 7200 },
    ])
  })

  it('hides protection when all 115 accounts are disabled but still allows releasing active leases', async () => {
    const state = withPlayer()
    for (const acc of state.accounts) acc.enabled = false
    Object.assign(state.accounts[1], { active_strict_leases: 1 })
    await mount(state)
    expect(byId('workbench-drive-card-115')!.content).not.toContain('正在播放')
    expect(byId('guard-115')).toBeUndefined()
    await click(byId('workbench-quick-release-2')!)
    expect(body.content).toContain('观看地址与冷却明细')
  })

  it('does not offer to undo persisted 115 protection or show it outside the drive panel', async () => {
    const state = withPlayer()
    for (const acc of state.accounts) Object.assign(acc, { strict_lease_max_ips: 1, ip_switch_cooldown_sec: 7200 })
    await mount(state)
    expect(byId('guard-115')!.content).toContain('推荐保护已生效')
    expect(byId('guard-115')!.all().some(n => n.tag === 'button')).toBe(false)
    await click(byId('drive-overview')!)
    expect(byId('guard-115')).toBeUndefined()
    await click(byId('status-protected')!)
    expect(byId('guard-115')).toBeUndefined()
    await click(button('返回分盘视图'))
    expect(byId('overview-115')).toBeDefined()
    expect(byId('workbench-sticky-save-bar')).toBeUndefined()
  })

  it('fills only fully blank 115 rows and undoes only untouched new values across view changes', async () => {
    const state = withPlayer()
    state.accounts.push({ ...state.accounts[1], id: 3 }, { ...state.accounts[1], id: 4 })
    Object.assign(state.accounts[0], { strict_lease_max_ips: 1, ip_switch_cooldown_sec: 7200 })
    Object.assign(state.accounts[2], { strict_lease_max_ips: 0 })
    await mount(state)
    await click(button('一键开启推荐保护'))
    expect(byId('guard-115')!.content).toContain('已预填 2 个账号')
    await click(byId('workbench-tune-2')!)
    field('更换地址后等待').props.onInput({ target: { value: '155' } })
    await nextTick()
    await click(byId('workbench-release-leases-2')!)
    expect(body.content).toContain('观看地址与冷却明细')
    expect(button('清除本号观看地址记录').props.disabled).toBe(true)
    await click(button('关闭'))
    await click(button('完成（回主栏保存）'))
    await click(byId('status-protected')!)
    await click(byId('drive-nav-115')!)
    await click(button('撤回本次自动预填'))
    expect(root.content).toContain('2 项未保存')
    await click(button('保存并生效'))
    expect(vi.mocked(http.put).mock.calls[0][1].account_updates).toEqual([
      { account_id: 2, strict_lease_max_ips: 1, ip_switch_cooldown_sec: 9300 },
    ])
  })

  it('accepts newly persisted protection as the baseline and never as pending prefill', async () => {
    const state = withPlayer()
    await mount(state)
    await click(button('一键开启推荐保护'))
    const saved = structuredClone(state)
    for (const acc of saved.accounts) Object.assign(acc, { strict_lease_max_ips: 1, ip_switch_cooldown_sec: 7200 })
    vi.mocked(http.put).mockResolvedValueOnce({ data: saved })
    vi.mocked(http.get).mockResolvedValueOnce({ data: saved })
    await click(button('保存并生效'))
    expect(byId('guard-115')!.content).toContain('推荐保护已生效')
    expect(root.content).not.toContain('撤回本次自动预填')
    expect(byId('workbench-sticky-save-bar')).toBeUndefined()
  })

  it('prioritizes alerts over multi-account drives, counts enabled roles and retains drafts in cross-drive results', async () => {
    const state = withPlayer()
    const extra = { ...state.accounts[0], id: 3, name: '第三号', drive_type: 'uc', account_role: 'standalone' }
    state.accounts.push(extra, { ...extra, id: 4, enabled: false }, { ...extra, id: 5, account_role: 'cas_backup' })
    Object.assign(extra, { risk_frozen: true, active_strict_leases: 2 })
    Object.assign(state.accounts[0], { active_strict_leases: 1 })
    await mount(state)
    expect(byId('workbench-drive-card-uc')).toBeDefined()
    expect(byId('workbench-inline-master-policy-3')).toBeUndefined()
    expect(root.content).toContain('已禁用')
    await click(byId('drive-overview')!)
    expect(byId('overview-uc')!.content).toContain('1 个主号 · 0 个子号 · 1 个备份号')
    await click(byId('overview-115')!)
    await toggle(byId('cold-miss-1')!)
    await click(byId('status-playing')!)
    expect(byId('workbench-tune-3')).toBeDefined()
    expect(byId('workbench-tune-1')).toBeDefined()
    expect(byId('workbench-tune-2')).toBeUndefined()
    await click(button('返回分盘视图'))
    expect(byId('workbench-tune-3')).toBeUndefined()
    expect(byId('cold-miss-1')!.checked).toBe(true)
  })

  it('shows an add-account link without navigation when no drive is configured', async () => {
    const state = fixture()
    state.accounts = []
    state.policy_v2.account_topology = []
    await mount(state)
    expect(byId('workbench-drive-rail')).toBeUndefined()
    expect(root.all().find(n => n.tag === 'a' && n.content.includes('前往添加网盘账号'))?.props.href).toBe('/drives')
  })

  it('locks tuning suggestions immediately when the same dialog edits a global setting', async () => {
    await mount()
    const report = { routing_revision: 'hash-1', revision: 8, drives: [{ drive_type: '115', suggestions: [{ id: 'test', title: '调整', can_apply: true }] }] }
    vi.mocked(http.get).mockResolvedValueOnce({ data: report })
    await click(byId('workbench-advanced-engine-toggle')!)
    expect(button('一键应用此建议').props.disabled).toBeFalsy()
    field('全局默认每个账号').props.onInput({ target: { value: '3' } })
    await nextTick()
    expect(button('一键应用此建议').props.disabled).toBe(true)
    expect(byId('workbench-save-bar')!.content).toContain('1 项未保存')
    expect(byId('trusted-proxy-input')).toBeUndefined()
  })

  it('retains relay memory through a saved pure deployment and a fresh acknowledgement', async () => {
    const state = fixture()
    const original = { ...state.policy_v2.deployment, environment: 'home_nas', verified_home_egress: true,
      proxy: { enabled_drives: ['115'], max_streams: 12, max_mbps: 456 } }
    state.policy_v2.deployment = original
    await mount(state)
    await click(byId('environment-cloud_vps')!)
    const pure = fixture()
    vi.mocked(http.put).mockResolvedValueOnce({ data: pure })
    vi.mocked(http.get).mockResolvedValueOnce({ data: pure })
    await click(button('保存并生效'))
    expect(vi.mocked(http.put).mock.calls[0][1].policy_v2.deployment).toEqual(pure.policy_v2.deployment)
    await click(byId('proxy-allow')!)
    await click(button('保存并生效'))
    expect(vi.mocked(http.put).mock.calls[1][1].policy_v2.deployment).toEqual(original)
  })

  it('never treats topology-only 115 limits as a blank draft', async () => {
    const state = withPlayer()
    for (const node of state.policy_v2.account_topology) {
      Object.assign(node, { custom_max_egress: 1, custom_ip_history_min: 120 })
    }
    await mount(state)
    expect(byId('guard-115')!.content).toContain('推荐保护已生效')
    expect(byId('guard-115')!.all().some(n => n.tag === 'button')).toBe(false)
    await click(byId('route-smart')!)
    await click(button('保存并生效'))
    expect(vi.mocked(http.put).mock.calls[0][1].account_updates).toEqual([])
  })

  it('pauses the background refresh in every dialog and resumes it after closing', async () => {
    vi.stubGlobal('document', Object.assign(new EventTarget(), { hidden: false }))
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    try {
      await mount(withPlayer())
      const reads = () => vi.mocked(http.get).mock.calls.filter(([url]) => url === '/dl302/routing-workbench').length
      for (const [id, label] of [
        ['workbench-proxy-toggle', '完成（回主栏保存）'], ['workbench-cleanup-toggle', '完成（回主栏保存）'],
        ['workbench-advanced-engine-toggle', '完成（回主栏保存）'], ['workbench-tune-1', '完成（回主栏保存）'],
        ['workbench-jobs-toggle', '关闭'], ['workbench-risk-toggle', '关闭'], ['workbench-simulate-open-btn', '关闭'],
        ['workbench-lease-detail-btn-1', '关闭'],
      ]) {
        await click(byId(id)!)
        await vi.advanceTimersByTimeAsync(60_000)
        expect(reads(), id).toBe(1)
        await click(button(label))
      }
      await click(button('改角色'))
      await vi.advanceTimersByTimeAsync(60_000)
      expect(reads()).toBe(1)
      await click(button('取消'))
      await vi.advanceTimersByTimeAsync(60_000)
      expect(reads()).toBe(2)
      expect(successToast).not.toHaveBeenCalled()
      expect(infoToast).not.toHaveBeenCalled()
      expect(errorToast).not.toHaveBeenCalled()
    } finally {
      vi.useRealTimers()
    }
  })

  it('offers assignment for unassigned drives and keeps the master-only guard disabled without a fallback', async () => {
    const state = withPlayer()
    state.accounts[0].can_master_storage_only = false
    state.accounts[0].master_playback_policy = 'inherit'
    state.accounts[1].account_role = 'standalone'
    await mount(state)
    expect(byId('workbench-auto-assign-btn')!.content).toContain('全盘一键组队')
    const options = byId('workbench-inline-master-policy-1')!.options
    expect(options.map(option => option.value)).toEqual(['inherit', 'master_fallback_only', 'master_storage_only', 'master_active'])
    expect(options[2].props.disabled).toBe(true)
    expect(byId('workbench-inline-master-policy-2')).toBeUndefined()
    await click(byId('route-weighted_rr')!)
    expect(byId('workbench-auto-assign-btn')!.props.disabled).toBe(true)
    // Top save bar is visible at initial scroll position, so duplicate bottom sticky bar stays hidden
    expect(byId('workbench-sticky-save-bar')).toBeUndefined()
    await click(byId('workbench-discard-btn')!)
    expect(byId('workbench-auto-assign-btn')!.props.disabled).toBeFalsy()
  })

  it('toggles per-account always_proxy switch and submits both account_updates and policy_v2', async () => {
    const state = withPlayer()
    await mount(state)
    await click(byId('workbench-tune-1')!)
    expect(body.content).toContain('始终走服务器中转')
    expect(body.content).toContain('将该账号播放收敛到当前服务器单一固定出口 IP')
    const sw = body.all().find(n => n.props['data-testid'] === 'workbench-always-proxy-1')!
    expect(sw).toBeDefined()
    await toggle(sw)
    await click(button('完成（回主栏保存）'))
    expect(root.content).toContain('始终走服务器中转')
    await click(button('保存并生效'))
    expect(http.put).toHaveBeenCalledWith('/dl302/routing-workbench', expect.objectContaining({
      account_updates: expect.arrayContaining([expect.objectContaining({ account_id: 1, always_proxy: true })]),
      policy_v2: expect.objectContaining({
        account_topology: expect.arrayContaining([expect.objectContaining({ account_id: 1, always_proxy: true })]),
      }),
    }), expect.anything())
  })

  it('keeps the workbench and guides free of restricted copy', () => {
    for (const file of ['Dl302MultiAccountWorkbenchPanel.vue', 'dl302Guides.ts', 'Dl302DeploymentStep.vue',
      'Dl302WorkbenchRadarBanner.vue', 'Dl302WorkbenchPolicyStrip.vue', 'Dl302WorkbenchDriveCockpit.vue',
      'Dl302AccountTuningModal.vue', 'Dl302ReplicaJobsCard.vue', '../AccountPlaybackStatus.vue', 'Dl302ProxyDetection.vue', 'Dl302DriveTuningCard.vue',
      'useRoutingWorkbenchState.ts', 'routingAccountDrafts.ts', 'Dl302RoutingStatus.vue', 'Dl302RoutingAdvanced.vue', 'Dl302ReplicaCleanupCard.vue', 'routingPolicy.ts']) {
      const source = fs.readFileSync(path.resolve(__dirname, '..', file), 'utf8')
      expect(source, file).not.toMatch(/播种|铺片|接力|播副本|跨盘副本分流|同盘：|跨盘：|预铺|急播冷缺失/)
      expect(source, file).not.toMatch(/\bC\x49DR\b|\u6c38\u4e45|\u514d\u8d39|\u5907\u80ce|\u7269化|302\u6743重|\u0053ingleFlight|\u0045gress|\u004aIT|\u7eaa元|\u8d26本|\u51c6入引擎/)
    }
  })
})
