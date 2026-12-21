import { afterEach, expect, it, vi } from 'vitest'
import { h, nextTick, reactive, ref, type Component } from 'vue'
import { useDl302State } from '../dl302/useDl302State'
import { renderer, root } from '../dl302/__tests__/workbenchHost'
import Topology from '../dl302/Dl302CasTopologyGcCard.vue'
import Credentials from '../CredentialsHealthCard.vue'
import Audit from '../AuditLogSection.vue'
import Workspace from '../../agent/AgentWorkspace.vue'
import Sessions from '../../playback/PlaybackSessionsTab.vue'
import Targets from '../../mediaTargets/MediaTargetsSection.vue'
import { driveSourceLabel } from '@/utils/driveType'
import { playbackMessage } from '@/lib/playbackDiagnosis'

const { save, targets, error } = vi.hoisted(() => ({
  save: vi.fn(async config => config),
  targets: vi.fn(),
  error: vi.fn(),
}))

const sessionDetail = vi.hoisted(() => vi.fn())
vi.mock('../../agent/AgentSettingsPanel.vue', () => ({ default: () => null }))
vi.mock('@/composables/useAgentDrawer', () => ({
  useAgentDrawer: () => ({ activeSessionId: ref(9), consumePendingPrompt: () => null }),
}))
vi.mock('@/api/aiAgent', () => ({
  fetchAgentSettings: async () => ({ available: true }),
  fetchAgentTools: async () => ({ items: [{ name: 'extra_action', label: '查看用量' }] }),
  fetchAgentSessions: async () => ({ items: [
    { id: 9, title: '旧对话', updated_at: '2026-12-19T12:00:00Z' },
    { id: 2, title: '新对话', updated_at: '2026-12-20T12:00:00Z' },
  ] }),
  fetchAgentSessionDetail: sessionDetail,
}))

const route = reactive({ path: '/settings', query: { sub: '' } })
vi.mock('vue-router', () => ({
  useRoute: () => route,
  useRouter: () => ({ replace: ({ query }) => { route.query = query } }),
}))
const calls = vi.hoisted(() => ({
  fetchPlaybackSessions: vi.fn(async () => ({
    items: [{ session_id: 1, drive: 'quark', proxy_mode: 'redirect', resolve_ok: false, resolve_reason: 'local_denied' }],
  })),
  fetchStreamCacheStats: vi.fn(async () => ({})),
  fetchPlaybackFirstPlayConfig: vi.fn(async () => ({
    max_changed_strm_trigger: 50, max_batch_items: 15, delay_seconds: 10, interval_115_seconds: 3, interval_other_seconds: 2,
  })),
  fetchDl2Stats: vi.fn(async () => ({})),
  fetchDL302CasEngine: vi.fn(async () => ({})),
}))
vi.mock('@/api/opsCenter', () => calls)
const get = vi.hoisted(() => vi.fn(async () => ({ data: new Blob() })))
vi.mock('@/api/http', () => ({ http: { get } }))
vi.mock('@/composables/useLongJob', () => ({ useLongJob: () => ({}) }))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ permissions: [] }) }))
vi.mock('@/composables/useLicensePolicy', () => ({ useLicensePolicy: () => ({ isPro: { value: true } }) }))
vi.mock('@/composables/useConfirmDialog', () => ({ useConfirmDialog: () => ({}) }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast: { success: vi.fn(), error } }) }))
vi.mock('@/components/ui/BaseModal.vue', () => ({ default: () => null }))
vi.mock('../../mediaTargets/EmbySyncAndDriftCard.vue', () => ({ default: () => null }))
vi.mock('../../mediaTargets/MediaRefreshLogsDrawer.vue', () => ({ default: () => null }))
vi.mock('../../mediaTargets/MediaTargetDialog.vue', () => ({ default: () => null }))
vi.mock('@/api/mediaTargets', () => ({ fetchMediaTargets: targets }))
vi.mock('@/api/dl302', () => ({
  ...calls,
  fetchDL302SupportedDrivers: async () => [],
  fetchDL302Config: async () => ({}),
  fetchDl2ReverseProxyStatus: async () => ({}),
  fetchCasTopology: async () => ({
    summary: {},
    nodes: ['unknown', 'permanent'].map((blocked_delete_reason, i) => ({
      account_id: i + 1, drive_type: i ? '123pan' : 'quark', drive_usage_pct: null,
      safe_trash_supported: false, blocked_delete_reason,
    })),
  }),
  fetchCasReplicaGcConfig: async () => ({ max_cas_space_gb: 0 }),
  fetchCasReplicaGcHistory: async () => ({ items: [] }),
  saveCasReplicaGcConfig: save,
}))
vi.mock('@/api/v218Ops', () => ({
  fetchCredentialsHealth: async () => ({
    summary: { secrets_present: 5, secrets_total: 5 },
    accounts: [{ id: 1, drive_type: 'quark', runtime_status: 'active' }],
    secrets: ['jwt_secret_key', 'strm_signing_key', 'refresh_token_pepper', 'internal_runtime_notify_token', 'fernet_key']
      .map(key => ({ key, label: key })),
  }),
}))
vi.mock('@/api/audit', () => ({
  fetchAuditLogs: async () => ({
    total: 6,
    items: ['organize_hub.files.mkdir', 'organize_hub.files.rename', 'organize_hub.files.move',
      'task.run', 'drive_account.update', 'dl302.update'].map((action, id) => ({
      id, action, action_label: action, summary: action, ip: '<private_ip>', success: true,
    })),
  }),
}))

let app: ReturnType<typeof renderer.createApp> | undefined
async function mount(component: Component, props = {}) {
  app = renderer.createApp(component, props)
  app.mount(root)
  await new Promise(resolve => setImmediate(resolve))
}
afterEach(() => {
  app?.unmount()
  app = undefined
  vi.unstubAllGlobals()
  route.query.sub = ''
  vi.clearAllMocks()
})

it('跨盘空间允许不限和正整数，显示保护原因与网盘名称', async () => {
  await mount(Topology, { canWrite: true })
  expect(root.content).toContain('已保护禁删：暂不支持自动删源')
  expect(root.content).toContain('已保护禁删：固定保护禁删')
  expect(root.content).toContain('123 盘')
  expect(root.content).toContain('夸克')
  const input = root.all().find(node => node.tag === 'input' && node.parent?.content.includes('单目标盘空间上限'))!
  expect(input.props).toMatchObject({ min: '0', max: 1048576, step: '1', disabled: false })
  const button = root.all().find(node => node.tag === 'button' && node.content.includes('保存瘦身策略'))!
  for (const value of [0, 7, 1048576, -1, 1.5, 1048577, '']) {
    input.props.onInput({ target: { value: String(value) } })
    await nextTick()
    await button.props.onClick()
    await nextTick()
  }
  expect(save.mock.calls.map(([config]) => config.max_cas_space_gb)).toEqual([0, 7, 1048576])
  expect(error).toHaveBeenCalledTimes(4)
})

it.each([
  [true, '请检查路径映射', '成功（有提醒）', 'pill--warning'],
  [true, '', '成功', 'pill--success'],
  [false, '无法连接', '失败', 'pill--danger'],
  [null, '', '未测试', 'pill--muted'],
])('媒体库测试结果只显示一个标记 %s %s', async (last_test_ok, last_error, label, tone) => {
  targets.mockResolvedValue([{ id: 1, name: '家庭影院', kind: 'emby', enabled: true, last_test_ok, last_error }])
  await mount(Targets)
  const cell = root.all().find(el => el.tag === 'td' && el.content.includes(label))!
  const badges = cell.all().filter(el => el.props.class?.includes('pill--'))
  expect(badges).toHaveLength(1)
  expect(badges[0].content.trim()).toBe(label)
  expect(badges[0].props.class).toContain(tone)
  if (last_error) expect(cell.content).toContain(last_error)
})

it('核心密钥数量与名称来自实际状态', async () => {
  await mount(Credentials)
  for (const text of ['夸克 · 在线', '本地核心密钥状态', '5/5', '登录令牌签名密钥', '播放链接防篡改密钥',
    '刷新令牌加盐密钥', '内部运行通信密钥', '凭据加密主密钥']) expect(root.content).toContain(text)
  expect(root.content).not.toMatch(/secrets\.json|jwt_secret_key|quark|四把/)
})

it('审计列表中的摘要、操作和内网地址使用中文', async () => {
  await mount(Audit)
  for (const text of ['新建文件夹', '重命名', '移动文件', '运行任务', '修改网盘账号', '更新播放设置', '内网地址']) {
    expect(root.content).toContain(text)
  }
  expect(root.content).not.toMatch(/organize_hub|task\.run|drive_account|dl302\.update|private_ip/)
})

it('旧版来源名称保留账号名，播放提醒不显示内部代号', () => {
  expect(driveSourceLabel('夸克 (quark)')).toBe('夸克')
  expect(driveSourceLabel('家庭（123pan）')).toBe('家庭（123 盘）')
  expect(driveSourceLabel('家庭 (备)')).toBe('家庭 (备)')
  expect(playbackMessage('403 local_denied')).toBe('403 本地准入拦截')
})

it.each(['', 'cas', 'webdav', 'proxy'])('进入播放设置时只读取当前分区，切换时不重复加载 %s', async sub => {
  route.query.sub = sub
  let state!: ReturnType<typeof useDl302State>
  await mount({
    setup() {
      state = useDl302State({ mode: 'policy' })
      return () => null
    },
  })
  expect(calls.fetchDL302CasEngine).toHaveBeenCalledTimes(sub === 'cas' ? 1 : 0)
  await state.selectPolicySubTab('cas')
  await nextTick()
  await state.selectPolicySubTab('webdav')
  await nextTick()
  route.query.sub = 'proxy'
  await nextTick()
  expect(state.policySubTab.value).toBe('proxy')
  expect(calls.fetchDL302CasEngine).toHaveBeenCalledTimes(1)
  for (const read of [calls.fetchStreamCacheStats, calls.fetchPlaybackFirstPlayConfig, calls.fetchDl2Stats]) {
    expect(read).toHaveBeenCalledTimes(sub ? 0 : 1)
  }
})

it('播放会话只读取一次，每页 50 条', async () => {
  route.query.sub = 'sessions'
  await mount({
    setup() {
      const state = useDl302State({ mode: 'analytics' })
      return () => state.activeTab.value === 'sessions' ? h(Sessions) : null
    },
  })
  expect(calls.fetchPlaybackSessions).toHaveBeenCalledTimes(1)
  expect(calls.fetchPlaybackSessions).toHaveBeenCalledWith(expect.objectContaining({ page_size: 50 }))
  expect(root.content).toContain('夸克')
  expect(root.content).toContain('本地准入拦截')
})

it('导出单个账号的核对表格时带上账号编号，导出全部时省略', async () => {
  const { downloadThreeWayReconcileExport } = await vi.importActual<typeof import('@/api/opsCenter')>('@/api/opsCenter')
  await downloadThreeWayReconcileExport({ format: 'csv', account_id: 23 })
  await downloadThreeWayReconcileExport({ format: 'csv', account_id: null })
  expect(get).toHaveBeenNthCalledWith(1, '/dl302/reconcile/export', expect.objectContaining({
    params: { format: 'csv', account_id: 23, include_drive_scan: false },
  }))
  expect(get).toHaveBeenNthCalledWith(2, '/dl302/reconcile/export', expect.objectContaining({
    params: { format: 'csv', include_drive_scan: false },
  }))
})

it('助手页面优先打开最近更新的对话，只给助手回复排版并显示中文操作名', async () => {
  vi.stubGlobal('window', { addEventListener: vi.fn(), removeEventListener: vi.fn(), requestAnimationFrame: vi.fn() })
  sessionDetail.mockResolvedValue({ messages: [
    { id: 1, role: 'user', content: '## 提问' },
    { id: 2, role: 'assistant', content: '## 回答', tool_calls: [
      { id: 3, function: { name: 'get_system_overview' } },
      { id: 4, function: { name: 'extra_action' } },
    ] },
    { id: 5, role: 'tool', tool_name: 'run_system_selfcheck' },
    { id: 6, role: 'tool', tool_name: 'unknown_action' },
  ] })
  const ready = mount(Workspace, { mode: 'page' })
  const chat = root.all().find(node => node.props.onScroll)!
  Object.assign(chat, { querySelectorAll: () => [] })
  await ready
  expect(sessionDetail).toHaveBeenCalledTimes(1)
  expect(sessionDetail).toHaveBeenCalledWith(2)
  expect(root.content.indexOf('新对话')).toBeLessThan(root.content.indexOf('旧对话'))
  expect(root.content).toContain('## 提问')
  expect(root.all().filter(node => node.props.innerHTML).map(node => node.props.innerHTML)).toEqual(['<h2>回答</h2>'])
  for (const name of ['查看系统概览', '查看用量', '执行系统自检', '助手操作']) expect(root.content).toContain(name)
  expect(root.content).not.toMatch(/unknown_action|get_system_overview|run_system_selfcheck/)
})
