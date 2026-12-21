import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { describe, expect, it, vi } from 'vitest'
import * as realVue from 'vue'
import { createSSRApp, defineComponent, h, nextTick } from 'vue'
import { renderToString } from 'vue/server-renderer'
import * as taskActivity from '../taskActivity'
import * as dramaProgressDisplay from '../dramaProgressDisplay'

const SFC_PATH = path.resolve(__dirname, '..', 'TaskCard.vue')
const LIST_ROW_SFC_PATH = path.resolve(__dirname, '..', 'TaskListRow.vue')

function loadTaskCard() {
  const source = fs.readFileSync(SFC_PATH, 'utf8')
  const { descriptor } = parse(source, { filename: SFC_PATH })
  const compiled = compileScript(descriptor, { id: 'task-card-test', inlineTemplate: true })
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
      get: (_t, prop) => {
        if (prop === '__esModule') return true
        return defineComponent({ name: String(prop), render: () => h('svg', { 'data-icon': String(prop) }) })
      },
    },
  )
  const mocks: Record<string, unknown> = {
    vue: realVue,
    './taskActivity': taskActivity,
    './dramaProgressDisplay': dramaProgressDisplay,
    'lucide-vue-next': iconProxy,
    '@/components/ui/BaseModal.vue': defineComponent({
      name: 'BaseModalStub',
      props: { open: Boolean },
      render() {
        return this.open ? h('div', { class: 'base-modal-stub' }, this.$slots.default?.()) : null
      },
    }),
    '@/utils/driveType': { getDriveTypeLabel: (t: string) => t || '115' },
    '@/api/opsCenter': { previewTaskTransferPlan: vi.fn(), triggerTaskAutoSearch: vi.fn() },
    '@/api/tasks': { flushTaskPendingQualityWait: vi.fn() },
    '@/lib/capacity': { formatBytes: (n: number) => `${n} B` },
    '@/lib/datetime': { parseServerDate: () => null },
    '@/composables/useToast': { useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) },
    '@/constants/permissions': { TASK_RUN: 'task:run', TASK_WRITE: 'task:write' },
    '@/stores/auth': { useAuthStore: () => ({ permissions: ['task:run', 'task:write'] }) },
    '@tanstack/vue-query': { useQueryClient: () => ({ invalidateQueries: vi.fn() }) },
  }
  const mod: { exports: any } = { exports: {} }
  const fn = new Function('require', 'exports', 'module', outputText)
  fn((id: string) => {
    if (id in mocks) return mocks[id]
    throw new Error(`Unmocked import in TaskCard test: ${id}`)
  }, mod.exports, mod)
  return mod.exports.default
}

describe('TaskCard footer declutter (v3.2.0 WP-3)', () => {
  it('keeps logs available after a search without a transfer', async () => {
    const task = {
      id: 1, taskname: '山海', enabled: true, shareurl: '', savepath: '/追剧',
      extra: { auto_search: { last_search_reason: 'no_candidates' } },
    }
    const html = await renderToString(createSSRApp(loadTaskCard(), { task }))
    expect(html).toContain('已搜源，暂未找到')
    expect(html).not.toContain('尚未执行')
    expect(html).toMatch(/<button[^>]*drama-card__exec[^>]*>[^]*?日志[^]*?<\/button>/)
  })

  it('keeps high-frequency actions on footer and collapses clone/delete into more menu', async () => {
    const TaskCard = loadTaskCard()
    const props = {
      task: {
        id: 1,
        task_uid: 'uid-1',
        taskname: '庆余年第二季',
        enabled: true,
        shareurl: 'https://115cdn.com/s/test',
        savepath: '/剧集/庆余年',
        shareurl_ban: false,
        extra: {},
      },
    }
    const renderFn = TaskCard.setup(props, { expose: () => {}, emit: () => {}, attrs: {}, slots: {} })
    const renderHtml = () => renderToString(createSSRApp(defineComponent({ render: () => renderFn({}, []) })))

    const htmlClosed = await renderHtml()
    expect(htmlClosed).toContain('运行')
    expect(htmlClosed).toContain('转存预演')
    expect(htmlClosed).toContain('暂停')
    expect(htmlClosed).toContain('编辑')
    expect(htmlClosed).toContain('aria-label="更多操作"')
    // 默认收起状态不平铺克隆与删除菜单项
    expect(htmlClosed).not.toContain('role="menu"')
    expect(htmlClosed).not.toContain('克隆副本</span>')
    expect(htmlClosed).not.toContain('删除任务</span>')

    // 点击更多操作按钮后展开菜单
    const vtree = renderFn({}, [])
    let moreBtnOnClick: ((e: any) => void) | null = null
    const walk = (n: any) => {
      if (!n || typeof n !== 'object') return
      if (n.props?.['aria-label'] === '更多操作' && typeof n.props?.onClick === 'function') {
        moreBtnOnClick = n.props.onClick
      }
      if (Array.isArray(n.children)) n.children.forEach(walk)
    }
    walk(vtree)
    expect(moreBtnOnClick).not.toBeNull()
    moreBtnOnClick!({ stopPropagation: () => {} })
    await nextTick()

    const htmlOpen = await renderHtml()
    expect(htmlOpen).toContain('role="menu"')
    expect(htmlOpen).toContain('克隆副本')
    expect(htmlOpen).toContain('删除任务')
  })

  it('shows honest saved/missing ratio instead of 100% bar when latest episode exists but earlier episodes are missing', async () => {
    const task = {
      id: 3,
      taskname: '大王饶命',
      enabled: true,
      shareurl: 'https://www.123pan.com/s/test',
      savepath: '/转存目录/大王饶命(2021)',
      tmdb_id: 146339,
      tmdb_media_type: 'tv',
      drama_update_progress: {
        available: true,
        tmdb_season: 3,
        tmdb_episode: 13,
        saved_season: 3,
        saved_episode: 13,
        behind_episodes: 9,
        missing_episodes: [1, 2, 3, 4, 5, 6, 7, 8, 9],
        is_latest: false,
      },
      extra: {},
    }
    const html = await renderToString(createSSRApp(loadTaskCard(), { task }))
    expect(html).toContain('缺 9 集')
    expect(html).not.toContain('落后 9 集')
    expect(html).toContain('已存 4/13 集')
    expect(html).toContain('缺 E01–E09')
    expect(html).toContain('width:31%')
    expect(html).not.toContain('width:100%')
  })

  it('does not glow emerald on bottom bar when show is ended on TMDB but subscription is not completed', async () => {
    const task = {
      id: 4,
      taskname: '已完结但未追平',
      enabled: true,
      shareurl: 'https://115cdn.com/s/test',
      savepath: '/剧集/测试',
      tmdb_id: 99999,
      tmdb_media_type: 'tv',
      tmdb_is_ended: true,
      subscription_completed: false,
      drama_update_progress: {
        available: true,
        tmdb_season: 1,
        tmdb_episode: 12,
        saved_season: 1,
        saved_episode: 6,
        behind_episodes: 6,
        is_latest: false,
      },
      extra: {},
    }
    const html = await renderToString(createSSRApp(loadTaskCard(), { task }))
    expect(html).not.toMatch(/h-full transition-all duration-300 bg-emerald-500/)
  })

  it('TaskListRow shares earlier-hole percentage and maps partial execution status to Chinese', async () => {
    const source = fs.readFileSync(LIST_ROW_SFC_PATH, 'utf8')
    const { descriptor } = parse(source, { filename: LIST_ROW_SFC_PATH })
    const compiled = compileScript(descriptor, { id: 'task-list-row-test', inlineTemplate: true })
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
        get: (_t, prop) => {
          if (prop === '__esModule') return true
          return defineComponent({ name: String(prop), render: () => h('svg', { 'data-icon': String(prop) }) })
        },
      },
    )
    const mocks: Record<string, unknown> = {
      vue: realVue,
      './taskActivity': taskActivity,
      './dramaProgressDisplay': dramaProgressDisplay,
      'lucide-vue-next': iconProxy,
      '@/utils/driveType': { getDriveTypeLabel: (t: string) => t || '115' },
      '@/api/tasks': { flushTaskPendingQualityWait: vi.fn() },
      '@/composables/useToast': { useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) },
      '@/constants/permissions': { TASK_RUN: 'task:run', TASK_WRITE: 'task:write' },
      '@/stores/auth': { useAuthStore: () => ({ permissions: ['task:run', 'task:write'] }) },
      '@tanstack/vue-query': { useQueryClient: () => ({ invalidateQueries: vi.fn() }) },
    }
    const mod: { exports: any } = { exports: {} }
    new Function('require', 'exports', 'module', outputText)((id: string) => {
      if (id in mocks) return mocks[id]
      throw new Error(`Unmocked import in TaskListRow test: ${id}`)
    }, mod.exports, mod)
    const TaskListRow = mod.exports.default

    const task = {
      id: 5,
      taskname: '大王饶命',
      enabled: true,
      shareurl: 'https://www.123pan.com/s/test',
      savepath: '/转存目录/大王饶命(2021)',
      tmdb_id: 146339,
      tmdb_media_type: 'tv',
      drama_update_progress: {
        available: true,
        tmdb_season: 3,
        tmdb_episode: 13,
        saved_season: 3,
        saved_episode: 13,
        behind_episodes: 9,
        missing_episodes: [1, 2, 3, 4, 5, 6, 7, 8, 9],
        is_latest: false,
      },
      executions: [{ id: 10, status: 'partial', started_at: '2026-12-17T12:00:00Z', message: '部分转存成功' }],
      extra: {},
    }
    const html = await renderToString(createSSRApp(TaskListRow, { task }))
    expect(html).toContain('缺 9 集')
    expect(html).toContain('已存 4/13 集')
    expect(html).toContain('width:31%')
    expect(html).not.toContain('width:100%')
    expect(html).toContain('部分完成')
    expect(html).not.toContain('>partial')
  })
})
