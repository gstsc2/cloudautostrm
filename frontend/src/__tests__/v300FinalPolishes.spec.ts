import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { describe, expect, it, vi } from 'vitest'
import * as realVue from 'vue'
import { createSSRApp, defineComponent, h, reactive, ref } from 'vue'
import { renderToString } from 'vue/server-renderer'

import { buildNewDriveAccountConfig } from '@/lib/driveAuth'
import {
  buildUpgradeAlignPayload,
  findMismatchedWashOrganizeTasks,
  findUpgradeTasksWithQualityTokens,
  isDramaWashActive,
} from '@/lib/washLinkage'
import { checkStrmPreSyncGuard, normalizeOriginUrl } from '@/components/business/settings/dl302/strmSyncGuard'
import * as realStrategyMeta from '@/components/business/settings/dl302/strmStrategyMeta'
import * as realStrmSyncGuard from '@/components/business/settings/dl302/strmSyncGuard'
import type { OrganizeTaskItem } from '@/types/monitorOrganize'
import type { DramaQualityPolicyConfig } from '@/types/systemSettings'

function makeDramaPolicy(overrides: Partial<DramaQualityPolicyConfig> = {}): DramaQualityPolicyConfig {
  return {
    enabled: true,
    scope: 'all',
    defaults: {
      mode: 'wait_then_upgrade',
      target_quality: '4k',
      wait_max_hours: 10,
      wait_cutoff_time: '19:30',
      cutoff_quality: '4k',
      hdr_preference: 'any',
      block_cam_ts: true,
      upgrade_recent_days: 7,
      upgrade_min_size_ratio: 1.25,
      upgrade_min_bytes_mb: { '4k_tv': 800, '4k_movie': 4096, '1080p_tv': 250, '1080p_movie': 1200 },
      max_file_size_gb: { tv: 0, movie: 0 },
      upgrade_cooldown_hours: 24,
      old_file_action: 'recycle',
    },
    profiles: {
      tv: { enabled: true, mode: 'wait_then_upgrade', target_quality: '4k', wait_max_hours: 10, wait_cutoff_time: '19:30', cutoff_quality: '4k' },
      movie: { enabled: true, mode: 'upgrade', target_quality: '4k', wait_max_hours: 0, wait_cutoff_time: '', cutoff_quality: '4k' },
      anime: { enabled: false, mode: 'fast', target_quality: '1080p', wait_max_hours: 0, wait_cutoff_time: '', cutoff_quality: '1080p' },
      variety: { enabled: false, mode: 'fast', target_quality: '1080p', wait_max_hours: 6, wait_cutoff_time: '19:30', cutoff_quality: '1080p' },
    },
    ...overrides,
  }
}

function makeTask(overrides: Partial<OrganizeTaskItem> = {}): OrganizeTaskItem {
  return {
    id: 1,
    name: '追剧入库',
    source_id: 1,
    target_root: '/媒体库',
    mode: 'apply',
    conflict_policy: 'redundant',
    action_type: 'move',
    media_type: 'auto',
    dir_layout: 'auto',
    clean_empty_dirs: true,
    dedupe_policy: 'off',
    move_sidecars: false,
    sidecar_exts: null,
    post_actions: ['strm', 'refresh'],
    redundant_config: { root: '/冗余', layout: 'month', keep_days: 30 },
    wash_rules: null,
    no_new_dirs: false,
    use_tmdb: true,
    max_works_per_run: 0,
    movie_dir_template: null,
    tv_dir_template: null,
    season_folder_template: null,
    movie_rename_template: null,
    tv_rename_template: null,
    ai_enabled: true,
    period_tag: true,
    words_replace: null,
    refresh_config: null,
    enabled: true,
    last_run_at: null,
    last_error: null,
    created_at: null,
    updated_at: null,
    ...overrides,
  }
}

function loadSfc(sfcPath: string, mocks: Record<string, unknown>) {
  const source = fs.readFileSync(sfcPath, 'utf8')
  const { descriptor } = parse(source, { filename: sfcPath })
  const compiled = compileScript(descriptor, {
    id: path.basename(sfcPath, '.vue') + '_v300',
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

describe('v3.0.0 washLinkage helper', () => {
  it('detects active wash-version policy accurately across scopes and modes', () => {
    expect(isDramaWashActive(null)).toBe(false)
    expect(isDramaWashActive(makeDramaPolicy({ enabled: false }))).toBe(false)
    expect(isDramaWashActive(makeDramaPolicy())).toBe(true)

    const fastOnly = makeDramaPolicy()
    fastOnly.profiles.tv.mode = 'fast'
    fastOnly.profiles.movie.mode = 'wait_quality'
    expect(isDramaWashActive(fastOnly)).toBe(false)

    // movie_only excludes tv even when tv is wait_then_upgrade
    const movieOnlyFast = makeDramaPolicy({ scope: 'movie_only' })
    movieOnlyFast.profiles.movie.mode = 'fast'
    expect(isDramaWashActive(movieOnlyFast)).toBe(false)

    // custom scope respects per-profile enabled flag
    const customDisabled = makeDramaPolicy({ scope: 'custom' })
    customDisabled.profiles.tv.enabled = false
    customDisabled.profiles.movie.enabled = false
    expect(isDramaWashActive(customDisabled)).toBe(false)
  })

  it('flags ONLY enabled skip/redundant tasks and strictly preserves coexist/replace/upgrade/disabled', () => {
    const tasks = [
      makeTask({ id: 1, name: '跳过任务', conflict_policy: 'skip', enabled: true }),
      makeTask({ id: 2, name: '冗余任务', conflict_policy: 'redundant', enabled: true }),
      makeTask({ id: 3, name: '多版本共存', conflict_policy: 'coexist', enabled: true }),
      makeTask({ id: 4, name: '直接覆盖', conflict_policy: 'replace', enabled: true }),
      makeTask({ id: 5, name: '已是洗版', conflict_policy: 'upgrade', enabled: true }),
      makeTask({ id: 6, name: '停用任务', conflict_policy: 'skip', enabled: false }),
    ]
    const mismatched = findMismatchedWashOrganizeTasks(tasks)
    expect(mismatched.map((t) => t.id)).toEqual([1, 2])
  })

  it('detects enabled upgrade tasks embedding quality/codec tokens in naming templates', () => {
    const tasks = [
      makeTask({ id: 1, conflict_policy: 'upgrade', tv_rename_template: '{title}.S{season}E{episode}.{resolution}{ext}' }),
      makeTask({ id: 2, conflict_policy: 'upgrade', movie_rename_template: '{title}.{year}.{video_codec}{ext}' }),
      makeTask({ id: 3, conflict_policy: 'upgrade', tv_rename_template: '{title}.S{season}E{episode}{ext}' }),
      makeTask({ id: 4, conflict_policy: 'coexist', tv_rename_template: '{title}.{quality}{ext}' }),
    ]
    const hits = findUpgradeTasksWithQualityTokens(tasks)
    expect(hits.map((t) => t.id)).toEqual([1, 2])
  })

  it('builds one-click upgrade payload preserving existing redundant_config and guaranteeing non-empty root', () => {
    const tEmpty = makeTask({ redundant_config: { root: '   ', dedupe_by: ['target_name'] } })
    const p1 = buildUpgradeAlignPayload(tEmpty)
    expect(p1.conflict_policy).toBe('upgrade')
    expect(p1.dedupe_policy).toBe('keep_best')
    expect(p1.redundant_config).toEqual({
      root: '/冗余',
      layout: 'month',
      keep_days: 30,
      dedupe_by: ['target_name'],
      redundant_on_dedupe: true,
    })

    const tCustom = makeTask({ redundant_config: { root: '/我的冗余', layout: 'task', keep_days: 7 } })
    const p2 = buildUpgradeAlignPayload(tCustom)
    expect(p2.redundant_config?.root).toBe('/我的冗余')
    expect(p2.redundant_config?.layout).toBe('task')
    expect(p2.redundant_config?.keep_days).toBe(7)
    expect(p2.redundant_config?.redundant_on_dedupe).toBe(true)
  })
})

describe('v3.0.0 STRM pre-sync guard & StrmControlCard polish', () => {
  it('blocks sync on empty or unsaved root/prefix and warns on localhost mismatch', () => {
    expect(normalizeOriginUrl('http://192.168.1.10:5116///')).toBe('http://192.168.1.10:5116')

    const missingPrefix = checkStrmPreSyncGuard({
      rootDir: '/strm',
      prefixUrl: '',
      savedRootDir: '/strm',
      savedPrefixUrl: '',
      windowHostname: '192.168.1.10',
    })
    expect(missingPrefix.ok).toBe(false)
    if (!missingPrefix.ok) {
      expect(missingPrefix.focusField).toBe('prefix')
      expect(missingPrefix.errorMessage).toContain('STRM 生成目录')
    }

    const dirtyPrefix = checkStrmPreSyncGuard({
      rootDir: '/strm',
      prefixUrl: 'http://192.168.1.10:5116',
      savedRootDir: '/strm',
      savedPrefixUrl: '',
      windowHostname: '192.168.1.10',
    })
    expect(dirtyPrefix.ok).toBe(false)

    const missingRoot = checkStrmPreSyncGuard({
      rootDir: '  ',
      prefixUrl: 'http://192.168.1.10:5116',
      savedRootDir: '/strm',
      savedPrefixUrl: 'http://192.168.1.10:5116',
      windowHostname: '192.168.1.10',
    })
    expect(missingRoot.ok).toBe(false)
    if (!missingRoot.ok) expect(missingRoot.focusField).toBe('root')

    const localhostWarn = checkStrmPreSyncGuard({
      rootDir: '/strm',
      prefixUrl: 'http://127.0.0.1:5116',
      savedRootDir: '/strm',
      savedPrefixUrl: 'http://127.0.0.1:5116',
      windowHostname: '192.168.1.10',
    })
    expect(localhostWarn.ok).toBe(true)
    if (localhostWarn.ok) expect(localhostWarn.localhostWarning).toContain('localhost')

    const cleanLan = checkStrmPreSyncGuard({
      rootDir: '/strm',
      prefixUrl: 'http://192.168.1.10:5116',
      savedRootDir: '/strm',
      savedPrefixUrl: 'http://192.168.1.10:5116',
      windowHostname: '192.168.1.10',
    })
    expect(cleanLan).toEqual({ ok: true })
  })

  it('removes 局部刷库 & 包含 CAS 文件目录 toggles, auto-expands on missing prefix, and renders 填入当前地址', async () => {
    const sfcPath = path.resolve(
      __dirname,
      '../components/business/settings/dl302/StrmControlCard.vue',
    )
    const src = fs.readFileSync(sfcPath, 'utf8')
    expect(src).not.toContain('STRM 变动后自动精准局部刷新 Emby / Jellyfin')
    expect(src).not.toContain('包含 CAS 文件目录')
    expect(src).toContain('CAS 源优先级')
    expect(src).not.toContain('进阶联动选项（CAS 源优先级）')
    expect(src).toContain('填入当前地址')

    const emitted: boolean[] = []
    const Comp = loadSfc(sfcPath, {
      '@/components/ui/button': {
        Button: defineComponent({
          render() {
            return h('button', {}, this.$slots.default?.())
          },
        }),
      },
      '@/components/ui/input': {
        Input: defineComponent({
          props: { id: String, modelValue: String },
          render() {
            return h('input', { id: this.id, value: this.modelValue })
          },
        }),
      },
      '@/hooks/queries/extensions': {
        useDriveAccountsQuery: () => ({ data: ref([]) }),
      },
      '@tanstack/vue-query': { useQuery: () => ({ data: ref(undefined) }) },
      '@/api/systemSettings': { fetchRuntimeMemoryProfile: vi.fn() },
      '@/stores/auth': { useAuthStore: () => ({ permissions: [] }) },
      '@/constants/permissions': { TASK_READ: 'task:read' },
      './strmStrategyMeta': realStrategyMeta,
      './strmSyncGuard': realStrmSyncGuard,
      './useDl302State': {
        useDl302Context: () => ({
          router: { push: vi.fn() },
          canWrite: ref(true),
          configLoaded: ref(true),
          form: reactive({
            strm_mode: 'independent',
            strm_layout: 'account',
            strm_root_dir: '/strm',
            strm_prefix_url: '',
            strm_include_cas_root_dir: false,
            strm_auto_refresh_media: true,
            strm_source_priority: 'video_first',
          }),
          strmSummary: reactive({
            prefix_ready: false,
            root_exists: true,
            source_account_count: 1,
            path_ready_account_count: 1,
            path_missing_account_count: 0,
            generated_file_count: 0,
            generated_dir_count: 0,
          }),
          savedStrmSnapshot: reactive({
            strm_mode: 'independent',
            strm_layout: 'account',
            strm_root_dir: '/strm',
            strm_prefix_url: '',
            strm_include_cas_root_dir: false,
            strm_auto_refresh_media: true,
            strm_source_priority: 'video_first',
          }),
          savingStrm: ref(false),
          generatingStrm: ref(false),
          enabledEmbyTargetCount: ref(0),
          strmSyncJob: ref(null),
          strmFocusTarget: ref(null),
          saveStrm: vi.fn(),
          handleGenerateStrm: vi.fn(),
        }),
      },
    })

    const html = await renderToString(
      createSSRApp(
        defineComponent({
          render() {
            return h(Comp, {
              expanded: true,
              'onUpdate:expanded': (v: boolean) => emitted.push(v),
            })
          },
        }),
      ),
    )
    expect(emitted).toEqual([true])
    expect(html).toContain('已内置自动局部刷库 · 目录级（仅变动目录）')
    expect(html).toContain('填入当前地址')
    expect(html).toContain('CAS 源优先级')
    expect(html).not.toContain('进阶联动选项（CAS 源优先级）')
    expect(html).not.toContain('均内置文件 ID 防伪锚点秒开')
    expect(html).not.toContain('局部刷库 开')
  })
})

describe('v3.0.0 OrganizeRecordsPage direct confirm button', () => {
  it('mounts OrganizeRunDrawer and exposes 去校对确认 on work cards and record rows (desktop + mobile)', () => {
    const pageSrc = fs.readFileSync(
      path.resolve(__dirname, '../pages/OrganizeRecordsPage.vue'),
      'utf8',
    )
    expect(pageSrc).toContain('<OrganizeRunDrawer')
    expect(pageSrc).toContain('data-testid="work-direct-confirm-btn"')
    expect(pageSrc).toContain('data-testid="record-direct-confirm-btn"')
    expect(pageSrc).toContain('data-testid="record-mobile-direct-confirm-btn"')
    expect(pageSrc).toContain('去校对确认')
    expect(pageSrc).toContain('@close="closeConfirmDrawer"')
    expect(pageSrc).toContain('@changed="loadRecords()"')
    // Button placed before 整部重整 on work card
    expect(pageSrc.indexOf('work-direct-confirm-btn')).toBeLessThan(pageSrc.indexOf('整部重整'))
  })
})

describe('v3.0.0 OrganizeTasksSection unified conflict & wash dropdown', () => {
  it('merges conflict_policy and dedupe_policy into one single 冲突与洗版策略 selector without standalone 洗版去重 dropdown', () => {
    const src = fs.readFileSync(
      path.resolve(__dirname, '../components/business/monitor/OrganizeTasksSection.vue'),
      'utf8',
    )
    expect(src).toContain('冲突与洗版策略')
    expect(src).toContain('智能洗版（同批择优 + 高优替换，旧版移入冗余区）')
    expect(src).not.toContain('v-model="taskDialog.form.dedupe_policy"')
    expect(src).not.toContain('<span class="field-label">洗版去重</span>')
  })
})

describe('v3.0.0 DocsPage multi-account × CAS priority & stale-copy cleanup', () => {
  it('documents optional cross-drive playback before the three fallback levels and strips stale copy', () => {
    const src = fs.readFileSync(
      path.resolve(__dirname, '../pages/DocsPage.vue'),
      'utf8',
    )
    expect(src).toContain('同时启用「同盘主/子号分流」与「跨盘分流 / CAS 灾备」时的播放优先级')
    expect(src).toContain('第 0 层 · 主动跨盘分流')
    expect(src).toContain('第 1 层')
    expect(src).toContain('第 2 层')
    expect(src).toContain('第 3 层')
    expect(src).toContain('防穿透保护')
    expect(src).toMatch(/（同步至 v3\.\d+\.\d+(?:-(?:beta|rc)\.\d+)?）/)
    expect(src).not.toContain('包含 CAS 文件目录')
    expect(src).not.toContain('（v3.1.0）')
    expect(src).not.toContain('（同步至 v3.2.2）')
    expect(src).not.toContain('（v3.3.0）')
    expect(src).not.toContain('v3.2.0 只读播放逃生舱')
  })
})

describe('v3.0.0 SetupPage first-boot onboarding closure', () => {
  it('keeps 4-step indicator single-line, configures library + transfer dirs, empty-vs-existing choice, STRM prefix, and Step 4 full-sync CTA', () => {
    const src = fs.readFileSync(
      path.resolve(__dirname, '../pages/SetupPage.vue'),
      'utf8',
    )
    expect(src).toContain('whitespace-nowrap')
    expect(src).toContain('default_library_root')
    expect(src).toContain('default_transfer_dir')
    expect(src).toContain('默认转存目录')
    expect(src).toContain('已有整理好的影视大库')
    expect(src).toContain('全新空媒体库（从零开始）')
    expect(src).toContain('STRM 播放前缀地址')
    expect(src).toContain('patchDL302Config')
    expect(src).toContain('submitStrmSyncJob')
    expect(src).toContain('立即执行首次 STRM 全量同步')
  })

  it('clarifies ResourceSearchSection net source subtitle and warns about latency & noisy results when enabled', () => {
    const src = fs.readFileSync(
      path.resolve(__dirname, '../components/business/settings/system/ResourceSearchSection.vue'),
      'utf8',
    )
    expect(src).toContain('公共聚合接口（第三方站点可能波动，推荐优先使用 PanSou / CloudSaver / TG / HDHive）')
    expect(src).not.toContain('内置聚合网络资源搜索')
    expect(src).toContain('net: { enabled: false,')
    expect(src).toContain('data-testid="net-source-latency-warning"')
    expect(src).toContain('3–5 秒延迟')
    expect(src).toContain('返回结果容易偏杂')
  })

  it('adds one-click settings CTA when zero search sources are enabled in ResourceSearchDialog and MediaDiscover', () => {
    const dialogSrc = fs.readFileSync(
      path.resolve(__dirname, '../components/business/drama/ResourceSearchDialog.vue'),
      'utf8',
    )
    expect(dialogSrc).toContain('去配置搜索源 →')
    expect(dialogSrc).toContain("router.push('/settings?section=engines&sub=search')")
    expect(dialogSrc).toContain('openSearchSourceSettings')

    const discoverSrc = fs.readFileSync(
      path.resolve(__dirname, '../components/business/drama/MediaDiscover.vue'),
      'utf8',
    )
    expect(discoverSrc).toContain('fetchResourceSearchHealth')
    expect(discoverSrc).toContain('cloudNoSourceAvailable')
    expect(discoverSrc).toContain('去配置搜索源 →')
    expect(discoverSrc).toContain("router.push('/settings?section=engines&sub=search')")
  })

  it('defaults newly created primary 115 accounts to standard delta life-event mode without altering sub_player or existing accounts', () => {
    const base115 = {
      cookie: '',
      life_delta_enabled: false,
      life_delta_interval_minutes: '5',
      life_realtime_enabled: false,
      life_realtime_interval_seconds: '20',
      life_delete_sync_strm: false,
    }
    const primary = buildNewDriveAccountConfig('115', base115)
    expect(primary.life_delta_enabled).toBe(true)
    expect(primary.life_delta_interval_minutes).toBe('5')
    expect(primary.life_realtime_enabled).toBe(false)
    // does not mutate caller default object
    expect(base115.life_delta_enabled).toBe(false)

    const subPlayer = buildNewDriveAccountConfig('115', base115, { accountRole: 'sub_player' })
    expect(subPlayer.life_delta_enabled).toBe(false)
    expect(subPlayer.life_realtime_enabled).toBe(false)

    const quark = buildNewDriveAccountConfig('quark', { cookie: '' })
    expect(quark.life_delta_enabled).toBeUndefined()

    const setupSrc = fs.readFileSync(path.resolve(__dirname, '../pages/SetupPage.vue'), 'utf8')
    expect(setupSrc).toContain('buildNewDriveAccountConfig(value, target?.default_config)')
    expect(setupSrc).toContain('setup-115-life-delta-badge')

    const sheetSrc = fs.readFileSync(
      path.resolve(__dirname, '../components/business/settings/DriveAccountSheet.vue'),
      'utf8',
    )
    expect(sheetSrc).toContain('buildNewDriveAccountConfig(')
    expect(sheetSrc).toContain('cloud115AccelBadgeLabel')
    expect(sheetSrc).toContain('站内追剧/整理/删改已内置 0 秒同步 STRM')
    expect(sheetSrc).toContain('userEdited115LifeMode')
  })
})
