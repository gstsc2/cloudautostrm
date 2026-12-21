import { afterEach, describe, expect, it, vi } from 'vitest'
import { createSSRApp, nextTick, ref, ssrContextKey, type Component } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { renderer, root } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import { SUBREQ_WRITE, TASK_READ } from '@/constants/permissions'
import SharePreviewDialog from '@/components/business/drama/SharePreviewDialog.vue'
import TaskListRow from '@/components/business/drama/TaskListRow.vue'
import { detectDriveTypeByUrl } from '@/utils/driveType'
import { buildSubdirShareurl } from '@/utils/shareUrl'
import { eventSummary } from '@/components/business/drama/taskActivity'
import type { TaskExecutionItem } from '@/types/tasks'
import TaskCard from '@/components/business/drama/TaskCard.vue'
import TaskExecutionLogDialog from '@/components/business/drama/TaskExecutionLogDialog.vue'
import { useCreateTaskForm } from '@/components/business/drama/createTask/useCreateTaskForm'
import SubreqSection from '@/components/business/settings/SubreqSection.vue'
import RuntimeMemoryProfileCard from '@/components/business/settings/system/RuntimeMemoryProfileCard.vue'
import StrmControlCard from '@/components/business/settings/dl302/StrmControlCard.vue'
import type { TaskItem } from '@/types/tasks'

const { http, tasks, toast, db } = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn(), patch: vi.fn() },
  tasks: { previewShareBatch: vi.fn(), previewShare: vi.fn(), fetchTaskExecutions: vi.fn() },
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() },
  db: { driver: '' },
}))
vi.mock('@/api/http', () => ({ http }))
vi.mock('@/api/tasks', () => tasks)
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ permissions: [SUBREQ_WRITE, TASK_READ] }) }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast }) }))
vi.mock('@/components/ui/BaseModal.vue', () => ({
  default: { inheritAttrs: false, props: ['open'], setup: (p: any, { slots }: any) => () => p.open && slots.default() },
}))
vi.mock('@/hooks/queries/extensions', () => ({
  usePluginsQuery: () => ({ data: ref([]) }),
  useDriveAccountsQuery: () => ({ data: ref([
    { name: '原账号', drive_type: 'quark', enabled: true, runtime_status: 'active' },
    { name: '失效账号', drive_type: '115', enabled: true, runtime_status: 'expired' },
    { name: '备用盘', drive_type: '115', enabled: true, runtime_status: 'active', account_role: 'cas_backup' },
    { name: '新账号', drive_type: '115', enabled: true, runtime_status: 'active' },
  ]) }),
}))
vi.mock('@/hooks/queries/sync', () => ({ useSyncTasksQuery: () => ({ data: ref([]) }) }))
vi.mock('@/hooks/queries/tasks', () => ({ useMagicRegexQuery: () => ({ data: ref({}) }) }))
vi.mock('@/hooks/queries/settings', () => ({ useNamingCenterAdvancedQuery: () => ({ data: ref({}) }) }))
vi.mock('@/hooks/mutations/tasks', () => ({
  useCreateTaskMutation: () => ({}),
  useUpdateTaskMutation: () => ({ mutateAsync: http.patch }),
  useActivateTaskShareUrlMutation: () => ({}),
  useCheckTaskShareUrlsMutation: () => ({}),
}))
vi.mock('@tanstack/vue-query', async original => ({
  ...await original<typeof import('@tanstack/vue-query')>(),
  useQueryClient: () => ({}),
  useQuery: () => ({ data: ref(db.driver) }),
}))
vi.mock('@/components/business/settings/dl302/useDl302State', () => ({
  useDl302Context: () => {
    const form = { strm_mode: 'auto', strm_root_dir: '', strm_prefix_url: '' }
    return { form, savedStrmSnapshot: form, strmSummary: {}, savingStrm: ref(false), configLoaded: ref(false), enabledEmbyTargetCount: ref(0) }
  },
}))

let app: ReturnType<typeof renderer.createApp> | undefined
async function mount(component: Component, props = {}) {
  app = renderer.createApp({ ...component, render: () => null }, props)
  app.provide(ssrContextKey, {})
  const instance = app.mount(root).$
  if (!('setupState' in instance)) throw new Error('Missing Vue setup state')
  const state = instance.setupState as Record<string, any>
  await new Promise(resolve => setImmediate(resolve))
  await nextTick()
  const html = () => renderToString(createSSRApp({ ...component, setup: () => state }, props))
  return { state, html }
}

afterEach(() => {
  app?.unmount()
  app = undefined
  vi.useRealTimers()
  vi.resetAllMocks()
})

const task = {
  id: 8, taskname: '山海', tmdb_id: 9, tmdb_media_type: 'tv', enabled: true,
  account_name: '原账号', savepath: '/山海', shareurl: 'https://pan.quark.cn/s/abc', extra: {},
} as TaskItem

describe('新建任务识别主分享链接', () => {
  const shareurl = 'https://pan.quark.cn/s/abcdef123456'
  const item = {
    shareurl, ok: true, resolved_pdir_fid: 'folder', identified_title: '戴帽子的猫',
    preview_complete: true, preview_state: 'complete', video_count: 1,
    identified_tmdb_id: 1117898, identified_media_type: 'movie', identified_year: 2026, identified_stage: 'tmdb',
  }

  async function newForm() {
    http.get.mockImplementation(async url => ({
      data: url === '/tmdb/config' ? { append_folder_tmdb_id: true }
        : url === '/media/movie/1117898' ? { release_date: '2026-01-01' } : [],
    }))
    const { state: form } = await mount({ setup: () => useCreateTaskForm({ open: true }, vi.fn()) })
    form.activeAccounts[0].config = { default_transfer_dir: '/转存目录' }
    vi.useFakeTimers()
    form.switchSourceMode('manual')
    form.state.shareurl = shareurl
    await nextTick()
    return form
  }

  it('粘贴链接并自动进入子目录后仍按识别出的影片推荐保存目录', async () => {
    const form = await newForm()
    tasks.previewShareBatch.mockResolvedValue({ items: [item] })
    await vi.advanceTimersByTimeAsync(1800)
    expect(tasks.previewShareBatch).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ identify: true, shareurls: [shareurl] }))
    expect(form.state).toMatchObject({
      shareurl: shareurl + '#/list/share/folder',
      taskname: '戴帽子的猫', tmdb_id: 1117898, tmdb_media_type: 'movie',
      savepath: '/转存目录/戴帽子的猫(2026) [tmdbid=1117898]',
    })
  })

  it('验证主链接时保留填写的名称和目录，已绑定后不再请求识别', async () => {
    const form = await newForm()
    Object.assign(form.state, { taskname: '我的片名', savepath: '/我的目录' })
    tasks.previewShareBatch.mockResolvedValue({ items: [item] })
    await form.checkAllShareLinks()
    await vi.advanceTimersByTimeAsync(0)
    expect(form.state).toMatchObject({ taskname: '我的片名', savepath: '/我的目录', tmdb_id: 1117898 })
    Object.assign(form.state, { tmdb_id: 88, tmdb_media_type: 'tv' })
    await form.checkAllShareLinks()
    expect(tasks.previewShareBatch).toHaveBeenLastCalledWith(expect.objectContaining({ identify: false }))
    expect(form.state).toMatchObject({ taskname: '我的片名', tmdb_id: 88, tmdb_media_type: 'tv' })
  })

  it('等待预览时手选的作品优先', async () => {
    const form = await newForm()
    let finish!: (value: unknown) => void
    tasks.previewShareBatch.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    await vi.advanceTimersByTimeAsync(900)
    Object.assign(form.state, { taskname: '自选剧集', tmdb_id: 88, tmdb_media_type: 'tv' })
    finish({ items: [item] })
    await vi.advanceTimersByTimeAsync(0)
    expect(form.state).toMatchObject({ taskname: '自选剧集', tmdb_id: 88, tmdb_media_type: 'tv' })
  })
})

describe('分享目录切换', () => {
  it('展示分享失败原因和处理建议，缺少提示时也不显示英文错误', async () => {
    const error = { message: 'Request failed with status code 400' }
    tasks.previewShare.mockRejectedValueOnce({
      ...error, response: { data: { message: '分享已失效', hint: '请更换分享链接' } },
    }).mockRejectedValueOnce(error)
    const { state, html } = await mount(SharePreviewDialog, { visible: true, shareurl: task.shareurl })
    expect(await html()).toContain('分享已失效 · 请更换分享链接')
    await state.refresh()
    expect(state.error).toBe('分享预览失败')
  })

  it('手机和桌面都区分待展开、空目录和已知数量', async () => {
    tasks.previewShare.mockResolvedValueOnce({ items: [null, 0, 41].map((children_count, i) => ({
      fid: String(i), name: '剧集', is_dir: true, children_count, include_items: 0,
    })) })
    const { html } = await mount(SharePreviewDialog, { visible: true, shareurl: task.shareurl })
    const result = await html()
    for (const label of ['待展开', '0项', '41项']) expect(result.split(label)).toHaveLength(3)
  })

  it('先返回的上级列表不会被子目录覆盖，提交前再次核对目录', async () => {
    const folder = { fid: 'dir', name: '子目录', is_dir: true }
    const file = { fid: 'top', name: '上级文件', is_dir: false }
    let resolveChild!: (res: unknown) => void
    tasks.previewShare.mockResolvedValueOnce({ items: [folder] })
      .mockImplementationOnce(() => new Promise(resolve => { resolveChild = resolve }))
      .mockResolvedValueOnce({ items: [file] })
    const transfer = vi.fn()
    const { state } = await mount(SharePreviewDialog, {
      visible: true, shareurl: task.shareurl, selectableFiles: true, onTransferSelected: transfer,
    })
    const child = state.enterDir(folder)
    await state.goBack()
    state.toggleItemSelect(file)
    resolveChild({ items: [{ ...file, fid: 'wrong' }] })
    await child
    expect(state.items).toEqual([file])
    state.dirStack.push({ pdir_fid: folder.fid })
    state.triggerTransferSelected()
    expect(transfer).not.toHaveBeenCalled()
    state.dirStack.pop()
    state.triggerTransferSelected()
    expect(transfer).toHaveBeenCalledWith(expect.objectContaining({ fids: ['top'], pdir_fid: undefined }))
  })

  it('服务端解析起始目录，变更访问码须刷新，显式目录冲突禁用全部提交', async () => {
    const file = { fid: 'top', name: 'S01E03', is_dir: false }
    const submit = vi.fn()
    let finish!: (res: unknown) => void
    tasks.previewShare.mockResolvedValueOnce({ pdir_fid: 'resolved', items: [file] })
      .mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    const { state, html } = await mount(SharePreviewDialog, {
      visible: true, shareurl: task.shareurl, selectableFiles: true, showSelectToggle: true,
      shareActions: [{ key: 'replace_main', label: '替换主链接' }],
      onPickFolder: submit, onTransferSelected: submit, onShareAction: submit, onSetOnlyAfter: submit, onToggleSelect: submit,
    })
    const tryAll = () => {
      state.triggerTransferSelected()
      state.triggerSetOnlyAfter()
      state.pickCurrentFolder()
      state.triggerShareAction('replace_main')
      state.triggerToggleSelect()
    }
    state.toggleItemSelect(file)
    state.triggerTransferSelected()
    expect(submit).toHaveBeenCalledWith(expect.objectContaining({ pdir_fid: 'resolved', root: false }))
    submit.mockClear()
    state.passcodeInput = 'abcd'
    tryAll()
    expect(submit).not.toHaveBeenCalled()
    const pending = state.enterDir({ fid: 'requested', is_dir: true, name: '子目录' })
    tryAll()
    expect(submit).not.toHaveBeenCalled()
    expect((await html()).match(/<button[^>]*disabled/g)?.length).toBeGreaterThanOrEqual(4)
    finish({ pdir_fid: 'wrong', items: [file] })
    await pending
    expect(state.error).toContain('目录不一致')
    expect(state.items).toEqual([])
    tryAll()
    expect(submit).not.toHaveBeenCalled()
  })

  it('阿里子目录与强制回根从预览传递至换链、选中转存和表单提交', async () => {
    const shareurl = 'https://www.alipan.com/s/abc/folder/parent01?fid=old&cid=old#/list/share/old'
    const file = { fid: 'video', name: '山海', is_dir: false }
    const action = vi.fn()
    const transfer = vi.fn()
    const pick = vi.fn()
    tasks.previewShare.mockResolvedValueOnce({ pdir_fid: 'parent01', items: [] })
      .mockResolvedValueOnce({ pdir_fid: 'child02', items: [file] })
      .mockResolvedValueOnce({ pdir_fid: 'root', items: [file] })
    const { state } = await mount(SharePreviewDialog, {
      visible: true, shareurl, selectableFiles: true, onShareAction: action, onTransferSelected: transfer, onPickFolder: pick,
    })
    expect(state.shareurlHasFid).toBe(true)
    state.passcodeInput = 'abcd'
    await state.enterDir({ fid: 'child02', name: '子目录', is_dir: true })
    const submit = () => {
      state.toggleItemSelect(file)
      state.triggerTransferSelected()
      state.pickCurrentFolder()
      state.triggerShareAction('replace_main')
    }
    submit()
    const child = 'https://www.alipan.com/s/abc/folder/child02?pwd=abcd'
    expect(action).toHaveBeenCalledWith(expect.objectContaining({ shareurl: child, root: false, pdir_fid: 'child02' }))
    await state.goRoot()
    submit()
    const rootUrl = 'https://www.alipan.com/s/abc?pwd=abcd'
    expect(action).toHaveBeenLastCalledWith(expect.objectContaining({ shareurl: rootUrl, root: true }))
    expect(pick).toHaveBeenLastCalledWith(expect.objectContaining({ root: true }))
    app?.unmount()
    const emit = vi.fn()
    http.get.mockResolvedValue({ data: {} })
    const { state: form } = await mount({ setup: () => useCreateTaskForm({ open: true, editTask: task }, emit) })
    form.state.account_choice = '__AUTO__'
    for (const [index, target] of [child, rootUrl].entries()) {
      form.onPickShareFolder(pick.mock.calls[index][0])
      expect(form.state.shareurl).toBe(target)
      form.onPreviewTransferSelected(transfer.mock.calls[index][0], 'main')
      expect(emit).toHaveBeenLastCalledWith('run-once', expect.objectContaining({
        shareurl: target, shareurls: [target], extra: expect.objectContaining({ selected_fids: ['video'] }),
      }))
    }
  })

  it('编辑时保留原起始文件，同盘换链后显式清除并提交', async () => {
    http.get.mockResolvedValue({ data: {} })
    const editTask = { ...task, startfid: 'old-video' }
    const { state: form } = await mount({ setup: () => useCreateTaskForm({ open: true, editTask }, vi.fn()) })
    expect(form.state.startfid).toBe('old-video')
    const shareurl = 'https://pan.quark.cn/s/new'
    form.state.shareurl = shareurl
    await form.handleSubmit()
    expect(http.patch).toHaveBeenCalledWith(expect.objectContaining({
      payload: expect.objectContaining({ shareurl, startfid: null, taskname: task.taskname, savepath: task.savepath }),
    }))
  })

  it('确认根目录后忽略迟到的自动下钻，换链后也不再重新定位', async () => {
    http.get.mockResolvedValue({ data: {} })
    const { state: form } = await mount({ setup: () => useCreateTaskForm({ open: true, editTask: task }, vi.fn()) })
    const shareurl = 'https://pan.quark.cn/s/confirmed'
    let resolve!: (res: unknown) => void
    tasks.previewShareBatch.mockImplementationOnce(() => new Promise(done => { resolve = done }))
    vi.useFakeTimers()
    form.state.shareurl = shareurl
    await nextTick()
    await vi.advanceTimersByTimeAsync(900)
    expect(tasks.previewShareBatch).toHaveBeenCalledTimes(1)
    form.onPickShareFolder({ root: true, shareurl })
    resolve({ items: [{ ok: true, shareurl, pdir_fid: 'late', preview_complete: true, preview_state: 'complete', video_count: 1 }] })
    await nextTick()
    expect(form.state.shareurl).toBe(shareurl)
    form.onResourceAction('replace_main', [{ shareurl: task.shareurl, directorySelected: true }])
    await nextTick()
    await vi.advanceTimersByTimeAsync(900)
    expect(tasks.previewShareBatch).toHaveBeenCalledTimes(1)
    expect(form.state.shareurl).toBe(task.shareurl)
  })

  it('清除旧目录参数，同时保留分享码和天翼路由', () => {
    const raw = 'https://h5.cloud.189.cn/share.html?fid=old&pwd=abcd#/s/id?folderId=old&fid=old'
    expect(buildSubdirShareurl(raw, { fid: 'new' })).toBe('https://h5.cloud.189.cn/share.html?pwd=abcd#/s/id?fid=new')
    expect(buildSubdirShareurl(raw, { fid: 'root' })).toBe('https://h5.cloud.189.cn/share.html?pwd=abcd#/s/id')
    expect(buildSubdirShareurl('https://www.aliyundrive.com/s/abc/folder/old', { fid: 'new' }))
      .toBe('https://www.aliyundrive.com/s/abc/folder/new')
  })

  it('旧请求报错时不能提前结束新请求的加载状态', async () => {
    let finish!: (res: unknown) => void
    tasks.previewShare.mockResolvedValueOnce({ items: [] }).mockRejectedValueOnce(new Error('旧错误'))
      .mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    const { state } = await mount(SharePreviewDialog, { visible: true, shareurl: task.shareurl })
    const old = state.refresh()
    const latest = state.goRoot()
    await old
    expect(state.previewing).toBe(true)
    expect(state.error).toBe('')
    finish({ items: [] })
    await latest
    expect(state.previewing).toBe(false)
  })
})

describe('追剧进度来源', () => {
  const card = (progress: Record<string, unknown>) => renderToString(createSSRApp(TaskCard, {
    task: { ...task, drama_update_progress: { available: false, ...progress } },
  }))
  it.each([
    ['organized_cleared', '文件已整理入库'],
    ['empty_with_library_progress', '转存目录暂无文件，当前进度来自媒体库'],
    ['never_transferred', '尚未转存文件'],
    ['scan_unavailable', '网盘掉线，请重新登录'],
  ])('%s', async (savepath_empty_state, expected) => {
    const html = await card({ savepath_empty_state, reason: savepath_empty_state === 'scan_unavailable' ? expected : '' })
    expect(html).toContain(expected)
    if (savepath_empty_state !== 'organized_cleared') expect(html).not.toContain('已整理入库')
    if (savepath_empty_state === 'scan_unavailable') expect(html).not.toMatch(/暂无文件|尚未转存/)
  })
  it.each([['卡片', TaskCard], ['列表', TaskListRow]] as const)('%s 以汇总四态覆盖旧进度，扫描失败不显示满格', async (_, component) => {
    const progress = { available: true, is_latest: true, behind_episodes: 0, saved_season: 1, tmdb_season: 1,
      saved_episode: 8, tmdb_episode: 8, savepath_empty_state: 'organized_cleared',
      snapshot_captured_at: '2026-12-16T09:00:00Z', library_cache_updated_at: '2026-12-16T09:10:00Z' }
    const render = (info: Record<string, unknown>) => renderToString(createSSRApp(component, {
      task: { ...task, drama_update_progress: progress },
      progressInfo: { id: task.id, library_cached: true, library_updated_at: '2026-12-16T12:37:00Z',
        saved_episodes: 8, total_episodes: 8, progress_percent: 100, ...info },
    }))
    const output = await render({ savepath_empty_state: 'scan_unavailable', savepath_message: '转存目录扫描不可用，请检查网盘登录和目录权限' })
    expect(output).toContain('扫描未完成')
    expect(output).toContain('转存目录扫描不可用，请检查网盘登录和目录权限')
    expect(output).toContain('上次扫描')
    expect(output).toMatch(/媒体库缓存更新于 .{1,20}:37/)
    expect(output).not.toMatch(/已是最新|>最新<|(?:width:\s*|（)100%|已整理入库|快照|scan_unavailable/)
    expect(await render({ savepath_empty_state: 'never_transferred' })).toContain('尚未转存')
    expect(await render({ savepath_empty_state: 'organized_cleared' })).toContain('文件已整理入库')
    const cached = await render({ savepath_empty_state: 'empty_with_library_progress', saved_episodes: 6, missing_episodes: [3, 4] })
    expect(cached).toContain('当前进度来自媒体库')
    expect(cached).toContain('75%')
    expect(cached).not.toContain('已是最新')
  })

  it.each(['无快照', '快照未记录已存最新集数', 'snapshot_missing', 'internal_reason'])('不透传 %s', async reason => {
    expect(await card({ reason })).not.toMatch(/快照|snapshot_missing|internal_reason/)
  })

  it('掉线时即使上次进度已追平也保留警示', async () => {
    const html = await card({ available: true, is_latest: true, savepath_empty_state: 'scan_unavailable' })
    expect(html).toContain('扫描未完成')
    expect(html).toContain('请检查网盘登录状态和访问权限')
    expect(html).not.toMatch(/已是最新|暂无文件|尚未转存/)
  })
  it('保留旧缓存时间，旧版缺少扫描结论时不推断已搬空', async () => {
    const html = await card({ savepath_empty_state: 'empty_with_library_progress',
      library_cache_stale: true, library_cache_updated_at: '2026-12-16T12:30:00Z' })
    expect(html).toMatch(/媒体库缓存更新于 .{1,20}:30/)
    const oldCache = await card({ savepath_empty_state: 'empty_with_library_progress',
      reason: '沿用媒体库缓存，更新于 2026-12-15 08:10' })
    expect(oldCache).toContain('媒体库缓存更新于 2026-12-15 08:10')
    const legacy = await card({ reason: '已存集数取自媒体库缓存（转存目录快照为空）' })
    expect(legacy).toContain('当前进度来自媒体库缓存')
    expect(legacy).not.toMatch(/已整理入库|暂无文件|尚未转存/)
  })
})

it('日志区分季号未确认和查实不匹配，兼容旧版和字符串回执', async () => {
  const base = { event_kind: 'share_repair', message: '分享内容与剧集不符，已跳过 https://example.com/secret 提取码 abcd season_unconfirmed', status: 'partial', started_at: '2026-12-16T12:00:00Z' }
  const detail = {
    summary: { found: 5, previewed: 3, entered_gate3: 2, passed: 0, skipped_or_rejected: 5 },
    candidates: [
      { candidate_ref: 'C03', drive_type: 'quark', season_source: 'unconfirmed', preview_video_count: 8,
        reason_code: 'season_unconfirmed', reason_text: '内容不匹配' },
      { candidate_ref: 'https://example.com/secret', season_source: 'root_dir_inherited',
        reason_code: 'identity_mismatch' },
      { reason_text: 'secret_field', season_source: 'ambiguous' },
      { reason_code: 'not_previewed', season_source: 'unconfirmed', preview_video_count: 0 },
      { reason_code: 'season_mismatch', season_source: 'explicit_file' },
      { reason_code: 'season_mismatch', season_source: 'file_explicit' },
    ],
  }
  tasks.fetchTaskExecutions.mockResolvedValue([
    { ...base, id: -1, adapter_snapshot: detail, run_log: '候选链接 https://example.com/secret' },
    { ...base, id: -2, detail_json: JSON.stringify(detail) },
    { ...base, id: -4, event_kind: 'auto_search', detail },
    { ...base, id: -5, adapter_snapshot: { summary: detail.summary, detail: { candidates: detail.candidates } } },
    { ...base, id: -3, adapter_snapshot: { fetched_total: 4, detail_json: '{' } },
  ])
  const { state, html } = await mount(TaskExecutionLogDialog, { open: true, task })
  for (const id of [-1, -2, -4, -5]) {
    state.handleSelectExec(id)
    const output = await html()
    expect(output).toContain('搜到 5 条 · 实际预览 3 条 · 进入核验 2 条 · 通过 0 条')
    expect(output).toContain('候选 03 · 夸克 · 预览到 8 个视频 · 季号未确认')
    expect(output).toContain('预览成功但季号未确认，未自动切换')
    expect(output).toContain('目录季号继承')
    expect(output.match(/文件名明确季号/g)).toHaveLength(2)
    expect(output).toContain('已核验，内容不匹配')
    expect(output).toContain('季号冲突')
    expect(output).toContain('季号与要追的季不符')
    expect(output).toContain('未安排预览')
    expect(output).not.toContain('预览到 0 个视频')
    expect(output).not.toMatch(/secret|identity_mismatch|season_unconfirmed|分享内容与剧集不符|abcd|https:/)
  }
  state.handleSelectExec(-3)
  expect(await html()).toContain('搜到 4 条候选')
})

it.each(['auto_search', 'share_repair'])('执行记录缺失候选时按负 ID 读取 %s 运行日志，核对所属任务', async kind => {
  const row = { task_id: task.id, event_kind: kind, status: 'skipped', started_at: '2026-12-16T12:00:00Z',
    adapter_snapshot: { action: 'skip_content_mismatch' }, message: '分享内容与剧集不符，已跳过' }
  tasks.fetchTaskExecutions.mockResolvedValue([{ ...row, id: -42 }, { ...row, id: -43 }])
  const detail = { summary: { found: 2 }, candidates: [{ reason_code: 'season_unconfirmed',
    drive_type: '115', season_source: 'unconfirmed', shareurl: 'https://115.com/s/secret' }] }
  const log = { module: 'drama_' + kind, target_type: 'task', detail }
  http.get.mockResolvedValueOnce({ data: { ...log, id: 42, target_id: '8' } })
    .mockResolvedValueOnce({ data: { ...log, id: 43, target_id: '9' } })
  const { state, html } = await mount(TaskExecutionLogDialog, { open: true, task })
  expect(http.get).toHaveBeenCalledTimes(1)
  expect(http.get).toHaveBeenCalledWith('/operation-logs/42')
  const output = await html()
  expect(output).toContain('搜到 2 条')
  expect(output.match(/预览成功但季号未确认/g)).toHaveLength(3)
  expect(output).not.toMatch(/分享内容与剧集不符|secret|season_unconfirmed/)
  state.handleSelectExec(-43)
  await nextTick()
  expect(await html()).not.toContain('搜到 2 条')
  state.handleSelectExec(-42)
  expect(await html()).toContain('搜到 2 条')
  expect(http.get).toHaveBeenCalledTimes(2)
})

it.each(['auto_search', 'share_repair'] as const)('旧版 %s 无回执时正文、过程、标题仅保留安全信息', async event_kind => {
  const message = '找到 https://pan.quark.cn/s/secret?pwd=abcd 提取码：abcd gate3_identity'
  const row: TaskExecutionItem = {
    id: -1, task_id: task.id, plugins_snapshot: [], event_kind, status: 'partial', started_at: '2026-12-16T12:00:00Z', message,
    run_log: '原链接：https://115.com/s/secret 访问码 xy99 8 个文件 1080p reason=identity_mismatch',
    adapter_snapshot: { keywords: [message], diff: {
      old: { shareurl: 'https://pan.quark.cn/s/secret', files: 3, resolution: '4K' },
      new: { shareurl: 'https://115.com/s/secret?pwd=abcd', files: 6, resolution: '2K' },
    } },
  }
  tasks.fetchTaskExecutions.mockResolvedValue([row])
  const { html } = await mount(TaskExecutionLogDialog, { open: true, task })
  const output = await html()
  for (const text of ['夸克', '115', '文件数：3 个', '文件数：6 个', '4K', '2K', '8 个文件', '1080p']) expect(output).toContain(text)
  const list = await renderToString(createSSRApp(TaskListRow, { task: { ...task, executions: [row] } }))
  expect(output + list).not.toMatch(/secret|abcd|xy99|提取码|访问码|gate3_identity|identity_mismatch|https?:\/\/(?!www\.w3\.org\/)/)
  expect(eventSummary({ ...row, detail: { summary: { reason_code: 'season_unconfirmed' } } })).toContain('季号未确认')
})

it.each(['原账号', '__AUTO__'])('跨盘自动备链允许保存和立即执行，账号 %s', async account => {
  const backup = 'https://115.com/s/backup'
  const editTask = { ...task, shareurls: [{ url: task.shareurl, is_active: true }, { url: backup, source: 'auto_search' }] }
  http.get.mockResolvedValue({ data: {} })
  const emit = vi.fn()
  const { state: form } = await mount({ setup: () => useCreateTaskForm({ open: true, editTask: editTask as TaskItem }, emit) })
  form.state.account_choice = account
  expect(form.shareMismatch).toBeNull()
  form.handleRunOnce()
  const expected = expect.objectContaining({ shareurl: task.shareurl, shareurls: [task.shareurl, backup] })
  expect(emit).toHaveBeenCalledWith('run-once', expected)
  await form.handleSubmit()
  expect(http.patch).toHaveBeenCalledWith(expect.objectContaining({ payload: expected }))
})

it('主链为空时只按首条生效备链检查账号，切号后可以保存', async () => {
  http.get.mockResolvedValue({ data: {} })
  const emit = vi.fn()
  const { state: form } = await mount({ setup: () => useCreateTaskForm({ open: true, editTask: task }, emit) })
  const backup = 'https://115.com/s/backup'
  form.backupInput = backup
  form.addBackupFromInput()
  expect(form.backupLinks[0].url).toBe(backup)
  form.state.shareurl = ''
  expect(form.shareMismatch.account).toBe('新账号')
  form.handleRunOnce()
  await form.handleSubmit()
  expect(emit).not.toHaveBeenCalled()
  expect(http.patch).not.toHaveBeenCalled()
  form.switchShareAccount()
  await form.handleSubmit()
  expect(http.patch).toHaveBeenCalledWith(expect.objectContaining({
    payload: expect.objectContaining({ account_name: '新账号', shareurl: backup }),
  }))
})

it('仅从规范化 HTTP 主机识别网盘，离线下载及域名伪装不误报', async () => {
  http.get.mockResolvedValue({ data: {} })
  const { state: form } = await mount({ setup: () => useCreateTaskForm({ open: true, editTask: task }, vi.fn()) })
  for (const url of ['magnet:?dn=115.com', 'ed2k://|file|115.com|', 'ftp://115.com/s/id',
    'magnet:?dn=https://115.com', 'https://example.com/115.com', 'https://115.com.evil.test',
    'https://not115.com', 'https://115.com@example.com/?next=https://115.com']) {
    expect(detectDriveTypeByUrl(url)).toBeNull()
    form.state.shareurl = url
    expect(form.shareMismatch).toBeNull()
  }
  expect(detectDriveTypeByUrl('HTTPS://V.ANXIA.COM.:443/s/abc')).toBe('115')
})

it('编辑时阻止异盘保存和执行，只推荐可用同盘账号', async () => {
  http.get.mockResolvedValue({ data: {} })
  const emit = vi.fn()
  const { state: form } = await mount({ setup: () => useCreateTaskForm({ open: true, editTask: task }, emit) })
  form.state.shareurl = '分享给你 https://115.com/s/abc 提取码：abcd'
  await nextTick()
  expect(form.shareMismatch.message).toContain('当前分享链接属于115网盘，与所选账号（夸克网盘）不一致')
  await form.handleSubmit()
  form.handleRunOnce()
  expect(http.patch).not.toHaveBeenCalled()
  expect(emit).not.toHaveBeenCalled()
  form.switchShareAccount()
  expect(form.state.account_choice).toBe('新账号')
  expect(form.shareMismatch).toBeNull()
  await form.handleSubmit()
  expect(http.patch).toHaveBeenCalledWith(expect.objectContaining({
    payload: expect.objectContaining({ account_name: '新账号', shareurl: expect.stringContaining('115.com') }),
  }))
  form.switchSourceMode('manual')
  form.state.account_choice = '新账号'
  form.state.shareurl = 'https://pan.baidu.com/s/demo'
  expect(form.shareMismatch.account).toBeUndefined()
  form.state.account_choice = '__AUTO__'
  expect(form.shareMismatch).toBeNull()
})

it('求片页的两种手动刷新都在成功后提示，自动加载和失败时不提示成功', async () => {
  http.get.mockResolvedValue({ data: [] })
  const { state } = await mount(SubreqSection)
  expect(toast.success).not.toHaveBeenCalled()
  await state.loadAll(true)
  await state.loadRequests(true)
  http.get.mockRejectedValueOnce(new Error('加载失败'))
  await state.loadRequests(true)
  expect(toast.success.mock.calls).toEqual([['已刷新'], ['已刷新']])
})

it.each([['0', 0], ['  ', null], ['2', 2]])('订阅请求季号 %s', async (input, season) => {
  http.get.mockResolvedValue({ data: [] })
  http.post.mockResolvedValue({ data: { title: '山海' } })
  const { state } = await mount(SubreqSection)
  Object.assign(state.createForm, { title: '山海', season: input })
  await state.handleCreateSubmit()
  expect(http.post).toHaveBeenCalledWith('/subreq/requests', expect.objectContaining({ season }), expect.anything())
})

it('解释内存档位仅限制后续增长与重启后的变化', async () => {
  http.get.mockResolvedValue({ data: { memory_limit_source: 'host', memory_usage_pct: 25, db_driver: 'sqlite3' } })
  const { html } = await mount(RuntimeMemoryProfileCard)
  const output = await html()
  for (const phrase of ['数据库页缓存上限', '内存峰值', '留着复用', '不会当场归零', '重启后', '智能自适应']) {
    expect(output).toContain(phrase)
  }
})

it.each(['sqlite3', 'mysql', ''])('仅 SQLite 展示大库建议，当前为 %s', async driver => {
  db.driver = driver
  const output = await renderToString(createSSRApp(StrmControlCard, { expanded: true }))
  expect(output.includes('外置 MySQL 8.0')).toBe(driver === 'sqlite3')
})
