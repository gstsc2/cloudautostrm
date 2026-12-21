import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { afterEach, expect, it, vi } from 'vitest'
import { nextTick, ssrContextKey } from 'vue'
import { renderer, root } from '../dl302/__tests__/workbenchHost'
import DriveAccountSheet from '../DriveAccountSheet.vue'
import DriveBatchRoutingModal from '../DriveBatchRoutingModal.vue'
import { fetchDriveTuning } from '@/api/dl302'
import { http } from '@/api/http'
import { batchDriveAccountAction } from '@/api/extensions'

vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }), onBeforeRouteLeave: vi.fn() }))
vi.mock('@/api/http', () => ({ http: { get: vi.fn(), post: vi.fn() } }))
vi.mock('@/api/extensions', () => ({
  fetchDriveScanProfiles: async () => [],
  batchDriveAccountAction: vi.fn(),
}))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast: { success: vi.fn(), error: vi.fn() } }) }))

let app: ReturnType<typeof renderer.createApp> | undefined

// Run the actual setup, watchers and submit handlers without mounting the login dialogs.
function mountForm(component: typeof DriveAccountSheet | typeof DriveBatchRoutingModal, props: Record<string, unknown>) {
  app = renderer.createApp({ ...component, render: () => null }, props)
  app.provide(ssrContextKey, {})
  app.mount(root)
  return app._instance!.setupState
}

afterEach(() => {
  app?.unmount()
  app = undefined
  vi.resetAllMocks()
})

it.each(['existing_only', 'mirror_only', 'jit', 'post_ingest_mirror', 'auto'])(
  'retains %s when editing only the name and login details', async mode => {
    const save = vi.fn()
    const vm = mountForm(DriveAccountSheet, {
      open: true, onSave: save, driveTypes: [{ code: 'quark', config_fields: [] }],
      editAccount: { id: 2, drive_type: 'quark', name: '旧名称', enabled: true, account_role: 'sub_player',
        master_account_id: 1, offload_mode: mode, config: { cookie: 'one' } },
    })
    await nextTick()
    expect(vm.state.offload_mode).toBe(mode === 'mirror_only' ? 'existing_only' : mode)
    vm.state.name = '新名称'
    vm.state.configData.cookie = 'two'
    vm.handleSubmit()
    expect(save).toHaveBeenCalledWith(expect.objectContaining({
      name: '新名称', config: expect.objectContaining({ cookie: 'two', offload_mode: mode }),
    }))
  },
)

it.each([['auto', 'existing_only'], ['existing_only', 'auto']])('preserves existing copies across defaults in %s and %s', (summary, config) => {
  const save = vi.fn()
  const vm = mountForm(DriveAccountSheet, {
    open: true, onSave: save, driveTypes: [{ code: 'quark', config_fields: [] }],
    editAccount: { id: 1, name: '账号', drive_type: 'quark', offload_mode: summary, config: { offload_mode: config } },
  })
  vm.state.name = '新名称'
  vm.handleSubmit()
  expect(save.mock.calls[0][0].config.offload_mode).toBe('existing_only')
})

it('submits both revisions from when the batch form opened', async () => {
  vi.mocked(http.get).mockResolvedValue({ data: { routing_revision: 'hash-1', saved_revision: 7 } })
  vi.mocked(batchDriveAccountAction).mockResolvedValue({ ok: true, action: 'update_routing', updated_count: 1 })
  const vm = mountForm(DriveBatchRoutingModal, { open: true, accountIds: [2] })
  await new Promise(resolve => setImmediate(resolve))
  vm.form.priority = '50'
  await vm.handleSubmit()
  expect(http.get).toHaveBeenCalledOnce()
  expect(batchDriveAccountAction).toHaveBeenCalledWith({
    account_ids: [2], action: 'update_routing', priority: 50, expected_revision: 'hash-1', expected_policy_revision: 7,
  })
})

it('does not submit a batch without the current versions', async () => {
  vi.mocked(http.get).mockRejectedValue(new Error('unavailable'))
  const vm = mountForm(DriveBatchRoutingModal, { open: true, accountIds: [2] })
  await new Promise(resolve => setImmediate(resolve))
  vm.form.priority = '50'
  await vm.handleSubmit()
  expect(batchDriveAccountAction).not.toHaveBeenCalled()
})

it('uses the workbench for older tuning reports only if the saved policy still matches', async () => {
  const report = { revision: 2, drives: [{ suggestions: [{ can_apply: true }] }] }
  const signal = new AbortController().signal
  for (const revision of [2, 3]) {
    vi.mocked(http.get).mockResolvedValueOnce({ data: report })
      .mockResolvedValueOnce({ data: { saved_revision: revision, routing_revision: 'hash-1' } })
    const request = fetchDriveTuning(24, signal)
    if (revision === 2) await expect(request).resolves.toMatchObject({ routing_revision: 'hash-1' })
    else await expect(request).rejects.toThrow()
  }
})

it('declares a required numeric policy version on saveRoutingWorkbench', () => {
  const filename = path.resolve(__dirname, '../../../../api/dl302.ts')
  const source = ts.createSourceFile(filename, fs.readFileSync(filename, 'utf8'), ts.ScriptTarget.Latest, true)
  const save = source.statements.filter(ts.isFunctionDeclaration).find(fn => fn.name?.text === 'saveRoutingWorkbench')!
  const payload = save.parameters[0].type as ts.TypeLiteralNode
  const field = payload.members.filter(ts.isPropertySignature).find(member => member.name.getText() === 'expected_policy_revision')!
  expect(field.questionToken).toBeUndefined()
  expect(field.type?.kind).toBe(ts.SyntaxKind.NumberKeyword)
})
