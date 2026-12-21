import { afterEach, expect, it, vi } from 'vitest'
import { nextTick, type Component } from 'vue'
import { renderer, root } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import OperationLogsPage from '@/pages/OperationLogsPage.vue'
import DriveBulkImportModal from '@/components/business/settings/DriveBulkImportModal.vue'

const { snapshot, batchImport, toast } = vi.hoisted(() => ({
  snapshot: vi.fn(async (_body: { include_secrets: boolean }) => ({ filename: 'test.zip' })),
  batchImport: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() },
}))
vi.mock('vue-router', () => ({ useRoute: () => ({ query: { tab: 'backup' } }), useRouter: () => ({}) }))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ permissions: ['audit:read', 'user:write'] }) }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast }) }))
vi.mock('@/api/extensions', () => ({ batchImportDriveAccounts: batchImport }))
vi.mock('@/api/opsCenter', () => ({
  createBackupSnapshot: snapshot,
  fetchBackupList: async () => ({ items: [{ filename: 'test.zip', files: ['database.sqlite3'], size_bytes: 1 }] }),
  restoreBackupSnapshot: async () => ({
    filename: 'test.zip', has_database_snapshot: true, can_full_database_restore: false,
  }),
  fetchAuthSessions: async () => ({ items: [] }),
  fetchSecurityStatus: async () => ({}),
}))
vi.mock('@/components/business/ops/BackupScheduleCard.vue', () => ({ __esModule: true, default: () => null }))
vi.mock('@/components/business/settings/CredentialsHealthCard.vue', () => ({ __esModule: true, default: () => null }))
vi.mock('@/components/ui/BaseModal.vue', () => ({
  default: { inheritAttrs: false, props: ['open'], render() { return this.open ? this.$slots.default() : null } },
}))

let app: ReturnType<typeof renderer.createApp>
async function mount(component: Component, props = {}) {
  vi.stubGlobal('Document', class {})
  vi.stubGlobal('ShadowRoot', class {})
  app = renderer.createApp(component, props)
  app.mount(root)
  await new Promise(resolve => setImmediate(resolve))
}
afterEach(() => {
  app?.unmount()
  vi.unstubAllGlobals()
  vi.clearAllMocks()
})

async function click(text: string) {
  const button = root.all().find(node => node.tag === 'button' && node.content.includes(text))!
  expect(button.props.disabled).toBeFalsy()
  await button.props.onClick()
  await nextTick()
}

it('FW-001 requires a separate opt-in for each manual snapshot', async () => {
  await mount(OperationLogsPage)
  const checkbox = root.all().find(node => node.props.type === 'checkbox' && node.parent?.content.includes('密钥'))!
  expect(checkbox.checked).toBe(false)
  expect(root.content).not.toContain('切勿外传')
  await click('立即创建快照')
  checkbox.checked = true
  checkbox.dispatchEvent(new Event('change'))
  await nextTick()
  expect(root.content).toContain('切勿外传')
  await click('立即创建快照')
  expect(checkbox.checked).toBe(false)
  await click('立即创建快照')
  expect(snapshot.mock.calls.map(([body]) => body.include_secrets)).toEqual([false, true, false])
})

it('FW-001 does not offer full restore after checking a redacted database snapshot', async () => {
  await mount(OperationLogsPage)
  await click('预检')
  expect(root.content).toContain('仅可恢复配置')
  const restore = root.all().find(node => node.tag === 'button' && node.content.includes('整库还原'))!
  expect(restore.props.disabled).toBe(true)
})

async function importLines(lines: string, drive = '115') {
  const onClose = vi.fn()
  const onImported = vi.fn()
  await mount(DriveBulkImportModal, { open: true, onClose, onImported })
  if (drive !== '115') {
    const select = root.all().find(node => node.tag === 'select')!
    for (const option of select.options) option.selected = option.value === drive
    select.dispatchEvent(new Event('change'))
    await nextTick()
  }
  const editor = root.all().find(node => node.tag === 'textarea')!
  editor.value = lines
  editor.dispatchEvent(new Event('input'))
  await nextTick()
  await click('批量导入')
  return { editor, onClose, onImported }
}

it('FW-004 shows every rejection with original line numbers and keeps the editor open', async () => {
  batchImport.mockResolvedValueOnce({ created_count: 0, skipped: [], errors: [
    { index: 1, name: '甲', reason: '标准版只能添加一个账号' },
    { index: 2, name: '乙', reason: '同名账号已存在' },
  ] })
  const { editor, onClose, onImported } = await importLines('# 备注\n甲|sample-a\n\n乙|sample-b')
  expect(root.content).toContain('原第 2 行（甲）：标准版只能添加一个账号')
  expect(root.content).toContain('原第 4 行（乙）：同名账号已存在')
  expect(root.content).not.toContain('sample-a')
  expect(editor.value).toBe('甲|sample-a\n乙|sample-b')
  expect(onClose).not.toHaveBeenCalled()
  expect(onImported).not.toHaveBeenCalled()
  expect(toast.error).toHaveBeenCalledOnce()
  expect(toast.success).not.toHaveBeenCalled()
  expect(toast.info).not.toHaveBeenCalled()
})

it('FW-004 treats a skip plus a failed 123 account as an error and keeps both credential fields', async () => {
  batchImport.mockResolvedValueOnce({
    created_count: 0, skipped: [{ index: 1 }], errors: [{ index: 2, name: '123-池-02', reason: '账号已停用' }],
  })
  const { editor, onClose } = await importLines('甲|id-a|sample-a\nid-b|sample-b', '123pan')
  expect(editor.value).toBe('123-池-02|id-b|sample-b')
  expect(root.content).toContain('原第 2 行（123-池-02）：账号已停用')
  expect(onClose).not.toHaveBeenCalled()
  expect(toast.error).toHaveBeenCalledOnce()
  expect(toast.success).not.toHaveBeenCalled()
})

it('FW-004 refreshes after partial success and retries only failures under their original names', async () => {
  batchImport.mockResolvedValueOnce({
    created_count: 1, skipped: [{ index: 2 }], errors: [{ index: 3, name: '115-池-03', reason: '请重新登录' }],
  }).mockResolvedValueOnce({ created_count: 1, skipped: [], errors: [] })
  const { editor, onClose, onImported } = await importLines('sample-a\nsample-b\nsample-c')
  expect(editor.value).toBe('115-池-03|sample-c')
  expect(onClose).not.toHaveBeenCalled()
  expect(onImported).toHaveBeenCalledOnce()
  expect(toast.info).toHaveBeenCalledOnce()
  expect(toast.success).not.toHaveBeenCalled()
  expect(toast.error).not.toHaveBeenCalled()
  await click('批量导入')
  expect(batchImport.mock.calls[1][0].items).toMatchObject([{ name: '115-池-03', cookie: 'sample-c' }])
  expect(editor.value).toBe('')
  expect(onClose).toHaveBeenCalledOnce()
  expect(onImported).toHaveBeenCalledTimes(2)
  expect(toast.success).toHaveBeenCalledOnce()
})
