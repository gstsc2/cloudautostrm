import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { nextTick, ref } from 'vue'
import { renderer, root } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import { useCreateTaskForm } from '@/components/business/drama/createTask/useCreateTaskForm'
import type { SharePreviewBatchItem, SharePreviewBatchResponse, TaskItem } from '@/types/tasks'

const { batch, preview, create, check, detail, post, error } = vi.hoisted(() => ({
  batch: vi.fn(), preview: vi.fn(), create: vi.fn(), check: vi.fn(),
  detail: vi.fn(), post: vi.fn(), error: vi.fn(),
}))
vi.mock('@/api/http', () => ({
  http: { post, get: async (url: string) => ({ data: url === '/tmdb/config' ? { append_folder_tmdb_id: true } : [] }) },
}))
vi.mock('@/api/media', () => ({ fetchTMDBDetail: detail }))
vi.mock('@/api/tasks', () => ({ previewShareBatch: batch, previewShare: preview }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast: { success: vi.fn(), info: vi.fn(), error } }) }))
vi.mock('@/composables/useUiPreferences', () => ({ useUiPreferences: () => ({ prefs: {}, patchPrefs: vi.fn() }) }))
vi.mock('@/hooks/queries/extensions', () => ({
  usePluginsQuery: () => ({ data: ref([]) }),
  useDriveAccountsQuery: () => ({ data: ref(['first', 'second'].map(name => ({
    name, drive_type: 'quark', enabled: true, runtime_status: 'active', config: { default_transfer_dir: '/target' },
  }))) }),
}))
vi.mock('@/hooks/queries/sync', () => ({ useSyncTasksQuery: () => ({ data: ref([]) }) }))
vi.mock('@/hooks/queries/tasks', () => ({ useMagicRegexQuery: () => ({ data: ref({}) }) }))
vi.mock('@/hooks/queries/settings', () => ({ useNamingCenterAdvancedQuery: () => ({ data: ref({}) }) }))
vi.mock('@/hooks/mutations/tasks', () => ({
  useCreateTaskMutation: () => ({ mutateAsync: create }),
  useCheckTaskShareUrlsMutation: () => ({ mutateAsync: check }),
  useUpdateTaskMutation: () => ({}),
  useActivateTaskShareUrlMutation: () => ({}),
}))

const a = 'https://pan.quark.cn/s/A123456789'
const b = 'https://pan.quark.cn/s/B123456789'
const folder11 = a + '#/list/share/1234'
const folder22 = a + '#/list/share/5678'
const movie: SharePreviewBatchItem = {
  shareurl: a, ok: true, preview_complete: true, preview_state: 'complete', video_count: 1,
  identified_title: 'Show11', identified_tmdb_id: 11, identified_media_type: 'movie', identified_year: 2021,
}
const show = { ...movie, identified_media_type: 'tv' } as const
const existing = { id: 8, taskname: 'Existing', shareurl: a, savepath: '/existing', extra: {} } as TaskItem

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason: Error) => void
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail })
  return { promise, resolve, reject }
}

let app: ReturnType<typeof renderer.createApp> | undefined
async function mount(editTask?: TaskItem) {
  let form!: ReturnType<typeof useCreateTaskForm>
  app = renderer.createApp({
    setup() {
      form = useCreateTaskForm({ open: true, editTask }, vi.fn())
      return () => null
    },
  })
  app.mount(root)
  await nextTick()
  form.switchSourceMode('manual')
  form.state.shareurl = a
  await nextTick()
  return form
}

beforeEach(() => {
  vi.useFakeTimers()
  batch.mockResolvedValue({ items: [movie] })
  detail.mockResolvedValue({ release_date: '2021-01-01', episode_weekdays: [5, 2, 5] })
  preview.mockResolvedValue({ items: [{ name: 'fallback.mkv', fid: 'video', is_dir: false }] })
})
afterEach(() => {
  app?.unmount()
  app = undefined
  vi.useRealTimers()
  vi.resetAllMocks()
})

describe('main share identification', () => {
  it.each(['paste', 'picker'])('resets a sibling folder synchronously before submit via %s', async method => {
    const form = await mount()
    form.state.shareurl = folder11
    batch.mockResolvedValueOnce({ items: [{ ...movie, shareurl: folder11 }] })
    await vi.advanceTimersByTimeAsync(900)
    expect(form.state).toMatchObject({
      taskname: 'Show11', tmdb_id: 11, tmdb_media_type: 'movie', savepath: '/target/Show11(2021) [tmdbid=11]',
    })
    form.state.startfid = 'old-file'
    if (method === 'picker') form.onPickShareFolder({ shareurl: folder22, root: false, pdir_fid: '5678' })
    else form.state.shareurl = '分享链接 ' + folder22
    const submitted = form.handleSubmit()
    expect(form.state).toMatchObject({
      shareurl: folder22, taskname: '', tmdb_id: null, tmdb_media_type: 'tv', savepath: '', startfid: '',
    })
    await submitted
    expect(create).not.toHaveBeenCalled()
    batch.mockResolvedValueOnce({ items: [{ ...movie, shareurl: folder22, identified_title: 'Show22', identified_tmdb_id: 22 }] })
    await vi.advanceTimersByTimeAsync(900)
    expect(batch).toHaveBeenLastCalledWith(expect.objectContaining({ shareurls: [folder22], identify: true }))
    await form.handleSubmit()
    expect(create).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      shareurl: folder22, taskname: 'Show22', tmdb_id: 22, savepath: '/target/Show22(2021) [tmdbid=22]', startfid: null,
    }))
  })

  it('submits manual fields without the auto-drilled folder’s identity on a same-tick switch', async () => {
    const form = await mount()
    batch.mockResolvedValueOnce({ items: [{ ...movie, resolved_pdir_fid: '1234' }] })
    await vi.advanceTimersByTimeAsync(900)
    expect(form.state).toMatchObject({ shareurl: folder11, tmdb_id: 11 })
    Object.assign(form.state, { taskname: 'Custom', savepath: '/custom', startfid: 'old-file' })
    form.onPickShareFolder({ root: false, pdir_fid: '5678' })
    await form.handleSubmit()
    expect(create).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      shareurl: folder22, taskname: 'Custom', savepath: '/custom', tmdb_id: null, startfid: null,
    }))
  })

  it('clears the start file on same-drive share replacement even with a custom path', async () => {
    const form = await mount()
    Object.assign(form.state, { startfid: 'old-file', savepath: '/custom' })
    form.state.shareurl = b
    expect(form.state.startfid).toBe('')
    await form.handleSubmit()
    expect(create).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ shareurl: b, startfid: null }))
  })

  it('discards a late start-file picker listing when the folder changes', async () => {
    const form = await mount()
    form.state.shareurl = folder11
    const listing = deferred<{ items: { fid: string; name: string; is_dir: boolean }[] }>()
    preview.mockReturnValueOnce(listing.promise)
    const first = form.openStartfidPicker()
    form.state.shareurl = folder22
    expect(form.showStartfidPicker.value).toBe(false)
    await form.openStartfidPicker()
    listing.resolve({ items: [{ fid: 'old-file', name: 'Show11.mkv', is_dir: false }] })
    await first
    expect(form.startfidItems.value.map(item => item.fid)).toEqual(['video'])
  })

  it('rejects late results from a sibling even after switching back to its URL', async () => {
    const form = await mount()
    const pending = deferred<SharePreviewBatchResponse>()
    form.state.shareurl = folder11
    batch.mockReturnValueOnce(pending.promise)
    await vi.advanceTimersByTimeAsync(900)
    form.state.shareurl = folder22
    form.state.shareurl = folder11
    pending.resolve({ items: [{ ...movie, shareurl: folder11 }] })
    await vi.advanceTimersByTimeAsync(0)
    expect(form.state).toMatchObject({ tmdb_id: null, taskname: '', savepath: '' })
    await vi.advanceTimersByTimeAsync(900)
    expect(batch).toHaveBeenCalledTimes(2)
  })

  it('does not transfer a root identification to a child discovered by a separate listing', async () => {
    const form = await mount()
    preview.mockResolvedValueOnce({ items: [{ fid: '5678', is_dir: true, name: 'Show22' }] })
    await vi.advanceTimersByTimeAsync(900)
    expect(form.state).toMatchObject({ shareurl: folder22, taskname: '', tmdb_id: null, savepath: '' })
    await vi.advanceTimersByTimeAsync(900)
    expect(batch).toHaveBeenLastCalledWith(expect.objectContaining({ shareurls: [folder22], identify: true }))
  })

  it('does not inherit a prior check’s identification when a later batch supplies the folder', async () => {
    const form = await mount()
    await form.checkAllShareLinks()
    expect(form.state.tmdb_id).toBe(11)
    batch.mockResolvedValueOnce({ items: [{ ...movie, resolved_pdir_fid: '5678' }] })
    await vi.advanceTimersByTimeAsync(900)
    expect(form.state).toMatchObject({ shareurl: folder22, taskname: '', tmdb_id: null, savepath: '' })
    await vi.advanceTimersByTimeAsync(900)
    expect(batch).toHaveBeenLastCalledWith(expect.objectContaining({ shareurls: [folder22], identify: true }))
  })

  it('drops A’s automatic fields, identifies B and submits only B’s identity', async () => {
    const form = await mount()
    batch.mockResolvedValueOnce({ items: [{ ...movie, resolved_pdir_fid: 'folder' }] })
    await vi.advanceTimersByTimeAsync(900)
    expect(form.state).toMatchObject({
      shareurl: a + '#/list/share/folder', taskname: 'Show11', tmdb_id: 11, tmdb_media_type: 'movie',
      savepath: '/target/Show11(2021) [tmdbid=11]',
    })
    form.state.shareurl = b
    await nextTick()
    expect(form.state).toMatchObject({ taskname: '', tmdb_id: null, tmdb_media_type: 'tv', savepath: '' })
    batch.mockResolvedValueOnce({ items: [{ ...movie, shareurl: b, identified_title: 'Show22', identified_tmdb_id: 22 }] })
    await vi.advanceTimersByTimeAsync(900)
    expect(batch).toHaveBeenLastCalledWith(expect.objectContaining({ shareurls: [b], identify: true }))
    await form.handleSubmit()
    expect(create).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      shareurl: b, taskname: 'Show22', tmdb_id: 22, savepath: '/target/Show22(2021) [tmdbid=22]',
    }))
  })

  it('checks provenance even when submitting before Vue flushes the link change', async () => {
    const form = await mount()
    await vi.advanceTimersByTimeAsync(900)
    expect(form.state.tmdb_id).toBe(11)
    form.state.taskname = 'Custom'
    form.state.savepath = '/custom'
    form.state.shareurl = '分享链接 ' + b
    await form.handleSubmit()
    expect(create).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      shareurl: b, tmdb_id: null, taskname: 'Custom', savepath: '/custom',
    }))
  })

  it('honors unlink during preview and on rechecks of the same location, then re-enables it for a new folder', async () => {
    const form = await mount()
    const pending = deferred<SharePreviewBatchResponse>()
    batch.mockReturnValueOnce(pending.promise)
    await vi.advanceTimersByTimeAsync(900)
    form.clearTmdbSelection()
    pending.resolve({ items: [movie] })
    await vi.advanceTimersByTimeAsync(0)
    expect(form.state.tmdb_id).toBeNull()
    form.state.shareurl = '分享链接 ' + a
    await nextTick()
    await form.checkAllShareLinks()
    expect(batch).toHaveBeenLastCalledWith(expect.objectContaining({ identify: false }))
    expect(form.state.tmdb_id).toBeNull()
    form.state.shareurl = folder22
    await vi.advanceTimersByTimeAsync(900)
    expect(batch).toHaveBeenLastCalledWith(expect.objectContaining({ shareurls: [folder22], identify: true }))
  })

  it('ignores a late invalid A badge and reason after B has been verified', async () => {
    const form = await mount()
    const pending = deferred<SharePreviewBatchResponse>()
    batch.mockReturnValueOnce(pending.promise)
    const first = form.checkAllShareLinks()
    form.state.shareurl = b
    await nextTick()
    batch.mockResolvedValueOnce({ items: [{ shareurl: b, ok: true }] })
    await form.checkAllShareLinks()
    pending.resolve({ items: [{ shareurl: a, ok: false, message: 'invalid A' }] })
    await first
    expect(form.mainLinkStatus.value).toBe('ok')
    expect(form.mainLinkReason.value).toBeNull()
  })

  it('ignores stale account results even when both accounts use the same drive', async () => {
    const form = await mount()
    form.state.account_choice = 'first'
    await nextTick()
    const pending = deferred<SharePreviewBatchResponse>()
    batch.mockReturnValueOnce(pending.promise)
    const first = form.checkAllShareLinks()
    form.state.account_choice = 'second'
    pending.resolve({ items: [movie] })
    await first
    expect(form.mainLinkStatus.value).toBe('unknown')
    expect(form.state.tmdb_id).toBeNull()
    await vi.advanceTimersByTimeAsync(900)
    expect(batch).toHaveBeenLastCalledWith(expect.objectContaining({ account_name: 'second', identify: true }))
  })

  it('keeps typed fields through identification and link replacement', async () => {
    const form = await mount()
    const pending = deferred<SharePreviewBatchResponse>()
    batch.mockReturnValueOnce(pending.promise)
    await vi.advanceTimersByTimeAsync(900)
    Object.assign(form.state, { taskname: 'Show11', savepath: '/custom' })
    pending.resolve({ items: [movie] })
    await vi.advanceTimersByTimeAsync(0)
    expect(form.state).toMatchObject({ taskname: 'Show11', savepath: '/custom', tmdb_id: 11 })
    form.state.shareurl = b
    await nextTick()
    expect(form.state).toMatchObject({ taskname: 'Show11', savepath: '/custom', tmdb_id: null })
  })

  it('keeps a manual TMDB choice made while A is pending', async () => {
    const form = await mount()
    const pending = deferred<SharePreviewBatchResponse>()
    batch.mockReturnValueOnce(pending.promise)
    await vi.advanceTimersByTimeAsync(900)
    await form.selectTmdb({ id: 77, title: 'Chosen', media_type: 'movie' })
    pending.resolve({ items: [show] })
    await vi.advanceTimersByTimeAsync(0)
    form.state.shareurl = b
    await nextTick()
    expect(form.state).toMatchObject({ taskname: 'Chosen', tmdb_id: 77, tmdb_media_type: 'movie' })
    expect(form.state.savepath).toContain('[tmdbid=77]')
  })

  it('treats explicit selection of the same movie as a manual choice', async () => {
    const form = await mount()
    await vi.advanceTimersByTimeAsync(900)
    await form.selectTmdb({ id: 11, media_type: 'movie', title: 'Show11' })
    form.state.shareurl = b
    await vi.advanceTimersByTimeAsync(900)
    expect(batch).toHaveBeenLastCalledWith(expect.objectContaining({ shareurls: [b], identify: false }))
    expect(form.state).toMatchObject({ taskname: 'Show11', tmdb_id: 11, tmdb_media_type: 'movie' })
  })

  it('removes a completed automatic association and its tagged path on unlink', async () => {
    const form = await mount()
    await vi.advanceTimersByTimeAsync(900)
    expect(form.state.savepath).toContain('[tmdbid=11]')
    form.clearTmdbSelection()
    await form.checkAllShareLinks()
    expect(form.state).toMatchObject({ tmdb_id: null, tmdb_media_type: 'tv', savepath: '' })
    form.state.shareurl = b
    expect(form.state.taskname).toBe('')
  })

  it('ignores a late file listing after the main link changes', async () => {
    const form = await mount()
    const listing = deferred<{ items: { name: string }[] }>()
    preview.mockReturnValueOnce(listing.promise)
    await vi.advanceTimersByTimeAsync(900)
    expect(preview).toHaveBeenCalledOnce()
    form.state.shareurl = b
    listing.resolve({ items: [{ name: 'old.mkv' }] })
    await vi.advanceTimersByTimeAsync(0)
    expect(form.previewItems.value).toEqual([])
    expect(form.previewTotal.value).toBe(0)
    expect(form.previewHint.value).toBe('')
    expect(form.state.taskname).toBe('')
  })

  it.each([
    { preview_complete: false, preview_state: 'incomplete' },
    { preview_complete: undefined },
    { preview_state: 'incomplete' },
    { preview_state: null },
    { preview_state: undefined },
    { video_count: 0 },
    { video_count: undefined },
    { ok: false },
  ])('rejects unusable evidence %j even with an ID and a file listing', async flags => {
    const form = await mount()
    batch.mockResolvedValue({ items: [{ ...movie, identified_tmdb_id: 99, ...flags }] })
    await form.checkAllShareLinks()
    await vi.advanceTimersByTimeAsync(900)
    expect(form.state).toMatchObject({ tmdb_id: null, taskname: '', savepath: '', tmdb_media_type: 'tv' })
    expect(detail).not.toHaveBeenCalled()
  })

  it.each([true, false])('blocks both forms of automatic drill-down on incomplete evidence (resolved FID %s)', async resolved => {
    const form = await mount()
    batch.mockResolvedValue({ items: [{
      ...movie, preview_state: 'incomplete', resolved_pdir_fid: resolved ? 'partial' : null,
    }] })
    preview.mockResolvedValue({ items: [{ fid: 'partial', name: 'partial', is_dir: true }] })
    await vi.advanceTimersByTimeAsync(1800)
    expect(form.state).toMatchObject({ shareurl: a, tmdb_id: null, taskname: '', savepath: '' })
    expect(batch).toHaveBeenCalledOnce()
  })

  it.each(['resource', 'replace_main', 'preview'])('upgrades an untouched %s title after identification', async origin => {
    const form = await mount()
    const taskname = 'Y隐.瞒.之.事 S01E10 4K'
    const item = { shareurl: origin === 'resource' ? a : b, taskname }
    if (origin === 'resource') form.onResourceSelected(item)
    else if (origin === 'replace_main') form.onResourceAction('replace_main', [item])
    else form.onMainPreviewLoaded([{ fid: 'file', is_dir: false, name: taskname }])
    expect(form.state.taskname).toBe(taskname)
    batch.mockResolvedValueOnce({ items: [{ ...movie, shareurl: form.state.shareurl, identified_title: '隐瞒之事' }] })
    await vi.advanceTimersByTimeAsync(900)
    expect(form.state).toMatchObject({ taskname: '隐瞒之事', tmdb_id: 11, savepath: '/target/隐瞒之事(2021) [tmdbid=11]' })
    form.state.shareurl = folder22
    expect(form.state.taskname).toBe('')
  })

  it('preserves a manual edit to the prefilled title during identification and a subsequent folder change', async () => {
    const form = await mount()
    form.onMainPreviewLoaded([{ fid: 'file', is_dir: false, name: 'Y隐.瞒.之.事 S01E10 4K' }])
    const pending = deferred<SharePreviewBatchResponse>()
    batch.mockReturnValueOnce(pending.promise)
    const checkLinks = form.checkAllShareLinks()
    form.state.taskname = '我的片名'
    pending.resolve({ items: [{ ...movie, identified_title: '隐瞒之事' }] })
    await checkLinks
    expect(form.state).toMatchObject({ taskname: '我的片名', tmdb_id: 11 })
    form.state.shareurl = folder22
    expect(form.state).toMatchObject({ taskname: '我的片名', tmdb_id: null })
  })

  it('uses the manual TV scheduling rules for an identified show', async () => {
    const form = await mount()
    batch.mockResolvedValueOnce({ items: [{ ...show, preview_state: 'complete' }] })
    await vi.advanceTimersByTimeAsync(900)
    expect(form.state).toMatchObject({ tmdb_id: 11, runweek_mode: 'auto', runweek: [2, 5] })
    const schedule = [...form.state.runweek]
    form.clearTmdbSelection()
    await form.selectTmdb({ id: 77, name: 'Manual', media_type: 'tv' })
    expect(form.state).toMatchObject({ runweek_mode: 'auto', runweek: schedule })
  })

  it('discards pending TV weekdays and path recommendations after switching links', async () => {
    const form = await mount()
    const pending = deferred<{ episode_weekdays: number[] }>()
    detail.mockReturnValue(pending.promise)
    batch.mockResolvedValueOnce({ items: [show] })
    await vi.advanceTimersByTimeAsync(900)
    expect(form.state.runweek_mode).toBe('auto')
    form.state.shareurl = b
    pending.resolve({ episode_weekdays: [4] })
    await vi.advanceTimersByTimeAsync(0)
    expect(form.state).toMatchObject({ tmdb_id: null, runweek_mode: 'manual', runweek: [], savepath: '' })
  })

  it('previews an existing task without identification and ignores stale edit check failures', async () => {
    const form = await mount(existing)
    const pending = deferred<never>()
    check.mockReturnValueOnce(pending.promise)
    const first = form.checkAllShareLinks()
    form.state.shareurl = b
    await nextTick()
    pending.reject(new Error('invalid A'))
    await first
    expect(error).not.toHaveBeenCalled()
    batch.mockResolvedValueOnce({ items: [{ ...movie, shareurl: b }] })
    await vi.advanceTimersByTimeAsync(900)
    expect(batch).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ shareurls: [b], identify: false }))
    expect(form.state).toMatchObject({ tmdb_id: null, taskname: 'Existing', savepath: '/existing' })
  })

  it('leaves AI off by default and passes an explicit opt-in to the batch API', async () => {
    const api = await vi.importActual<typeof import('@/api/tasks')>('@/api/tasks')
    post.mockResolvedValue({ data: { items: [movie] } })
    await api.previewShareBatch({ shareurls: [a], identify: true })
    expect(post.mock.calls[0][1].allow_ai).toBeUndefined()
    await api.previewShareBatch({ shareurls: [a], identify: true, allow_ai: true })
    expect(post.mock.calls[1][1]).toMatchObject({ identify: true, allow_ai: true })
  })
})
