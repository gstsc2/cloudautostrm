import fs from 'node:fs'
import path from 'node:path'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { createSSRApp, nextTick, ref, ssrContextKey, type Component } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { renderer, root } from '@/components/business/settings/dl302/__tests__/workbenchHost'
import { http } from '@/api/http'
import {
  isCompliantManualAuthDrive,
  isVerificationRequiredStatus,
  qrcodeGuideText,
  supportsQrcodeAuth,
} from '@/lib/driveAuth'
import { resolveQrcodeImageSrc } from '@/lib/qrcodeSvg'
import { DRIVE_UI_META, driveLoginHint } from '@/components/business/drive/driveUiMeta'
import Dl302CasTopologyGcCard from '@/components/business/settings/dl302/Dl302CasTopologyGcCard.vue'
import StrmGhostDeadlinksCard from '@/components/business/settings/dl302/StrmGhostDeadlinksCard.vue'
import TmdbSection from '@/components/business/settings/system/TmdbSection.vue'
import TransferAndRenameSection from '@/components/business/settings/system/TransferAndRenameSection.vue'
import { TASK_READ, TASK_WRITE } from '@/constants/permissions'

const {
  auth,
  toast,
  confirmDialog,
  routerReplace,
  tmdbQueryData,
  tmdbMutateSpy,
} = vi.hoisted(() => ({
  auth: { permissions: ['task:read', 'task:write'] as string[] },
  toast: { info: vi.fn(), success: vi.fn(), error: vi.fn() },
  confirmDialog: vi.fn(async () => true),
  routerReplace: vi.fn(),
  tmdbQueryData: {
    value: {
      has_api_key: true,
      language: 'zh-CN',
      poster_language: 'zh-CN',
      disable_guessit_tmdb_fallback_rename: false,
      append_folder_tmdb_id: false,
      guessit_tmdb_tv_rename_template: '{title}.S{season}E{episode}{ext}',
      guessit_tmdb_movie_rename_template: '{title_dot}.{year}{ext}',
    },
  },
  tmdbMutateSpy: vi.fn((_payload: unknown, opts?: { onSuccess?: () => void }) => {
    opts?.onSuccess?.()
  }),
}))

vi.mock('@/api/http', () => ({
  http: { get: vi.fn(), put: vi.fn(), post: vi.fn(), patch: vi.fn(), delete: vi.fn() },
}))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => auth }))
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast }) }))
vi.mock('@/composables/useConfirmDialog', () => ({ useConfirmDialog: () => ({ confirm: confirmDialog }) }))
vi.mock('vue-router', async (importOriginal) => ({
  ...(await importOriginal<typeof import('vue-router')>()),
  useRoute: () => ({ path: '/settings', query: { section: 'magic_regex', sub: 'naming_style' } }),
  useRouter: () => ({ push: vi.fn(), replace: routerReplace }),
}))
vi.mock('@tanstack/vue-query', () => ({
  useQueryClient: () => ({ invalidateQueries: vi.fn() }),
}))
vi.mock('@/hooks/queries/settings', () => ({
  useMagicRegexRulesQuery: () => ({ data: ref({ rules: [] }) }),
  useTMDBConfigQuery: () => ({ data: ref(tmdbQueryData.value) }),
}))
vi.mock('@/hooks/mutations/settings', () => ({
  usePatchTMDBConfigMutation: () => ({ mutate: tmdbMutateSpy, isPending: ref(false) }),
}))

let app: ReturnType<typeof renderer.createApp> | undefined

async function settle() {
  await Promise.resolve()
  await Promise.resolve()
  await nextTick()
}

async function mountComponent(component: Component, props = {}) {
  app = renderer.createApp({ ...component, render: () => null }, props)
  app.provide(ssrContextKey, {})
  const vm = app.mount(root)
  await settle()
  const state = vm.$.setupState as Record<string, any>
  const html = async () => {
    const ctx: { teleports?: Record<string, string> } = {}
    const out = await renderToString(createSSRApp({ ...component, setup: () => state }, props), ctx)
    return out + Object.values(ctx.teleports || {}).join('')
  }
  return { state, html }
}

const SRC_ROOT = path.resolve(__dirname, '..')
const readSrc = (rel: string) => fs.readFileSync(path.resolve(SRC_ROOT, rel), 'utf8')

afterEach(() => {
  app?.unmount()
  app = undefined
  auth.permissions = [TASK_READ, TASK_WRITE]
  vi.resetAllMocks()
})

describe('v3.5.0-beta.4 #1 播放加速（多路并发分片 + 共享热块磁盘缓存）契约', () => {
  it('wires all 6 multichunk & shared_block_cache fields in state, dirty check and panel UI', () => {
    const stateSrc = readSrc('components/business/settings/dl302/useDl302State.ts')
    const panelSrc = readSrc('components/business/settings/dl302/Dl302RoutingPanel.vue')
    for (const key of [
      'multichunk_enabled',
      'multichunk_lanes',
      'multichunk_chunk_mb',
      'shared_block_cache_enabled',
      'shared_block_cache_dir',
      'shared_block_cache_max_gb',
    ]) {
      expect(stateSrc).toContain(key)
      expect(panelSrc).toContain(key)
    }
    expect(panelSrc).toContain('启用多路并发分片流式加速')
    expect(panelSrc).toContain('启用共享热块磁盘缓存（默认关闭，0 写盘）')
    expect(panelSrc).toContain('遇上游限流自动零断播退回单路')
    expect(panelSrc).toContain('纯 302 直连不触发、不写盘')
    expect(panelSrc).toContain('多人同看或常拖进度条')
    expect(panelSrc).toContain('并发合并 {{ accelStats.block_cache_coalesced ?? 0 }}')
  })
})

describe('v3.5.0-beta.4 #2 CAS 2.0 容灾拓扑与定时/自定义副本瘦身', () => {
  it('loads topology/config/history, validates watermark, runs dry_run preview & saves config', async () => {
    vi.mocked(http.get).mockImplementation(async (url: string) => {
      if (url === '/license/status') return { data: { tier: 'pro' } }
      if (url === '/dl302/cas/topology') {
        return {
          data: {
            summary: {
              total_manifests: 120,
              active_multi_source_count: 88,
              single_source_count: 20,
              dormant_resurrectable_count: 12,
              total_managed_replicas: 140,
              total_managed_bytes: 500 * 1024 ** 3,
              legacy_casx_replicas: 15,
              legacy_casx_bytes: 40 * 1024 ** 3,
            },
            nodes: [
              {
                account_id: 11,
                account_name: '天翼灾备盘',
                drive_type: 'cloud189',
                enabled: true,
                account_role: 'cas_backup',
                supports_rapid_upload: true,
                safe_trash_supported: true,
                blocked_delete_reason: '',
                cas_replica_count: 100,
                cas_bytes: 380 * 1024 ** 3,
                legacy_casx_count: 15,
                legacy_casx_bytes: 40 * 1024 ** 3,
                drive_used_bytes: 800 * 1024 ** 3,
                drive_total_bytes: 1000 * 1024 ** 3,
                drive_usage_pct: 80,
                cold_reclaimable_count: 22,
                cold_reclaimable_bytes: 60 * 1024 ** 3,
                effective_gc_policy: {
                  enabled: true,
                  cold_unplayed_days: 30,
                  max_cas_space_gb: 200,
                  max_drive_usage_pct: 85,
                  protect_recent_play_hours: 6,
                  protect_hot_play_7d_min_count: 3,
                },
              },
              {
                account_id: 12,
                account_name: '光鸭只读盘',
                drive_type: 'guangya',
                enabled: true,
                account_role: 'standalone',
                supports_rapid_upload: false,
                safe_trash_supported: false,
                blocked_delete_reason: '该网盘不支持安全回收站',
                cas_replica_count: 0,
                cas_bytes: 0,
                legacy_casx_count: 0,
                legacy_casx_bytes: 0,
                drive_used_bytes: null,
                drive_total_bytes: null,
                drive_usage_pct: null,
                cold_reclaimable_count: 0,
                cold_reclaimable_bytes: 0,
                effective_gc_policy: {
                  enabled: true,
                  cold_unplayed_days: 30,
                  max_cas_space_gb: 0,
                  max_drive_usage_pct: 0,
                  protect_recent_play_hours: 6,
                  protect_hot_play_7d_min_count: 3,
                },
              },
            ],
          },
        }
      }
      if (url === '/dl302/cas/replica-gc/config') {
        return {
          data: {
            enabled: true,
            schedule_interval_hours: 6,
            cold_unplayed_days: 30,
            max_cas_space_gb: 200,
            max_drive_usage_pct: 85,
            protect_recent_play_hours: 6,
            protect_hot_play_7d_min_count: 3,
            per_account_policies: { '11': { enabled: true } },
          },
        }
      }
      if (url === '/dl302/cas/replica-gc/history') {
        return { data: { items: [], total: 0 } }
      }
      return { data: null }
    })

    const { state, html } = await mountComponent(Dl302CasTopologyGcCard, { canWrite: true })
    const rendered = await html()
    expect(rendered).toContain('CAS 2.0 容灾拓扑与自动瘦身')
    expect(rendered).toContain('保留 <code>.cas</code> 清单随时零流量复活')
    expect(rendered).toContain('/cas/_legacy_casx')
    expect(rendered).toContain('天翼灾备盘')
    expect(rendered).toContain('天翼云盘')
    expect(rendered).toContain('该网盘不支持安全回收站')
    expect(state.effectiveSelectedIds).toEqual([11])

    // Invalid drive usage pct (1..49) blocked client-side before PUT
    state.form.max_drive_usage_pct = 30
    await state.handleSaveConfig()
    expect(http.put).not.toHaveBeenCalled()
    expect(toast.error).toHaveBeenCalled()

    // Valid config PUT
    state.form.max_drive_usage_pct = 88
    vi.mocked(http.put).mockResolvedValueOnce({
      data: {
        enabled: true,
        schedule_interval_hours: 6,
        cold_unplayed_days: 30,
        max_cas_space_gb: 200,
        max_drive_usage_pct: 88,
        protect_recent_play_hours: 6,
        protect_hot_play_7d_min_count: 3,
        per_account_policies: { '11': { enabled: true } },
      },
    })
    await state.handleSaveConfig()
    expect(http.put).toHaveBeenCalledWith(
      '/dl302/cas/replica-gc/config',
      expect.objectContaining({
        enabled: true,
        cold_unplayed_days: 30,
        max_cas_space_gb: 200,
        max_drive_usage_pct: 88,
      }),
    )

    // Dry-run preview POST
    vi.mocked(http.post).mockResolvedValueOnce({
      data: {
        ok: true,
        ts: '2026-12-15T18:00:00Z',
        trigger: 'manual',
        dry_run: true,
        candidate_count: 5,
        reclaimable_bytes: 12 * 1024 ** 3,
        deleted_count: 0,
        freed_bytes: 0,
        dormant_count: 2,
        failed_count: 0,
        skipped_protected: 1,
        skipped_hot: 2,
        blocked_unsafe_drives: 0,
        skipped_unresurrectable: 0,
        skipped_unmanaged: 0,
        skipped_disabled: 0,
        skipped_lease: 0,
        by_account: [],
      },
    })
    await state.handleRunGc(true)
    expect(http.post).toHaveBeenCalledWith(
      '/dl302/cas/replica-gc/run',
      expect.objectContaining({
        dry_run: true,
        target_account_ids: [11],
        override_cold_days: 30,
      }),
      expect.any(Object),
    )
    expect(await html()).toContain('瘦身预演结果（未执行真实删除）')
  })
})

describe('v3.5.0-beta.4 #3 STRM 外挂字幕档位 + 幽灵死链复核 + 账号多目录分库', () => {
  it('renders ghost deadlinks review list, supports preview cleanup and dismiss', async () => {
    vi.mocked(http.get).mockResolvedValue({
      data: {
        confirmed_count: 2,
        observing_count: 1,
        cleanable_owned_count: 1,
        entries: [
          {
            entry_key: 'k1',
            drive_key: '189',
            rel_path: '电影/失效片.mkv',
            status: 'confirmed_dead',
            strike_count: 2,
            first_404_at: 1765800000,
            last_404_at: 1765801000,
            last_seen_at: 1765801000,
            strm_rel_path: '天翼主号/电影/失效片.strm',
            owned_by_cloudautostrm: true,
            review_status: 'cleanable',
          },
          {
            entry_key: 'k2',
            drive_key: 'quark',
            rel_path: '剧集/外部片.mkv',
            status: 'confirmed_dead',
            strike_count: 3,
            first_404_at: 1765800000,
            last_404_at: 1765802000,
            last_seen_at: 1765802000,
            strm_rel_path: 'external/外部片.strm',
            owned_by_cloudautostrm: false,
            review_status: 'blocked_unowned',
          },
        ],
      },
    })
    const { state, html } = await mountComponent(StrmGhostDeadlinksCard, { canWrite: true })
    const rendered = await html()
    expect(rendered).toContain('电影/失效片.mkv')
    expect(rendered).toContain('可安全清理（自有 .strm）')
    expect(rendered).toContain('非本系统生成（已保护）')

    vi.mocked(http.post).mockResolvedValueOnce({
      data: { dry_run: true, deleted_count: 0, cleanable_count: 1, blocked_count: 0, entries: [{ entry_key: 'k1', status: 'cleanable' }] },
    })
    await state.handleCleanup(true)
    expect(http.post).toHaveBeenCalledWith('/dl302/strm/ghost-deadlinks/cleanup', {
      dry_run: true,
      entry_keys: ['k1'],
    })

    vi.mocked(http.post).mockResolvedValueOnce({ data: { dismissed_count: 1 } })
    await state.handleDismiss(['k2'])
    expect(http.post).toHaveBeenCalledWith('/dl302/strm/ghost-deadlinks/dismiss', {
      entry_keys: ['k2'],
    })
  })

  it('wires 3-mode strm_sidecar_mode and account strm_preserve_scan_root toggle', () => {
    const strmOpsSrc = readSrc('components/business/settings/dl302/Dl302StrmOpsPanel.vue')
    expect(strmOpsSrc).toContain('仅新入库增量拉外挂字幕（推荐，不扫老库不拉海报）')
    expect(strmOpsSrc).toContain('手动全量补扫')
    expect(strmOpsSrc).toContain('媒体库对账与修复')
    expect(strmOpsSrc).toContain('路径映射快速抽检（只读）')
    expect(strmOpsSrc).toContain('失效死链复核清理')
    expect(strmOpsSrc).not.toContain('路径三坐标对照与抽检')

    const sheetSrc = readSrc('components/business/settings/DriveAccountSheet.vue')
    expect(sheetSrc).toContain('strm_preserve_scan_root')
    expect(sheetSrc).toContain('多扫描目录保留顶层目录名（分库隔离）')
    expect(sheetSrc).toContain('/strm/账号/更新中')
  })
})

describe('v3.5.0-beta.4 #4 社区规则包状态与全局文件夹 [tmdbid=ID] 开关', () => {
  it('keeps the TMDB fallback switch without a second template summary or jump button', async () => {
    const { html } = await mountComponent(TmdbSection)
    const rendered = await html()
    expect(rendered).toContain('启用 TMDB 智能兜底重命名')
    expect(rendered).not.toContain('当前全局输出命名模板')
    expect(rendered).not.toContain('前往修改命名风格')
  })

  it('inserts the TMDB chip before both extensions and previews IDs independently of folders', async () => {
    vi.mocked(http.get).mockResolvedValue({ data: {} })
    const { state, html } = await mountComponent(TransferAndRenameSection)
    expect((await html()).match(/\+ TMDB 编号\s*<\/button>/g)).toHaveLength(2)
    const chip = state.TEMPLATE_CHIPS.find((c: { label: string }) => c.label === 'TMDB 编号')
    expect(chip.token).toBe('[tmdbid={tmdb_id}]')
    state.appendChip('tvTemplate', chip.token)
    state.appendChip('movieTemplate', chip.token)
    const rendered = await html()
    expect(rendered).toContain('沙丘2 (2024)/沙丘2.2024.[tmdbid=693134].mkv')
    expect(rendered).toContain('庆余年 (2019)/Season 02/庆余年.S02E03.[tmdbid=95594].mkv')
    expect(rendered).toContain('后会友期 (2026)/Season 01/后会友期.S01E04.[tmdbid=258001] - 上 抢鲜版.mp4')
    expect(state.renderSample('片名. [tmdbid={tmdb_id}]{ext}', { tmdb_id: '', ext: '.mkv' })).toBe('片名.mkv')
    expect(state.renderSample('片名 - {tmdbid-{tmdb_id}}{ext}', { ext: '.mp4' })).toBe('片名.mp4')

    vi.mocked(http.put).mockResolvedValue({ data: {} })
    await state.saveNamingStyle()
    expect(tmdbMutateSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        guessit_tmdb_tv_rename_template: '{title}.S{season}E{episode}.[tmdbid={tmdb_id}]{ext}',
        guessit_tmdb_movie_rename_template: '{title_dot}.{year}.[tmdbid={tmdb_id}]{ext}',
        append_folder_tmdb_id: false,
      }),
      expect.any(Object),
    )
  })

  it('toggles append_folder_tmdb_id with immediate live preview update and submits in PATCH', async () => {
    vi.mocked(http.get).mockImplementation(async (url: string) => {
      if (url === '/monitor-organize/episode-mode') {
        return { data: { mode: 'per_period', extra_policy: 'same_season', extra_keywords: [] } }
      }
      if (url === '/monitor-organize/naming-center/advanced') {
        return {
          data: {
            tv_special_policy: 'season00',
            allow_hdr_variants_coexist: false,
            restore_disguised_iso: false,
            naming_style_preset: 'standard',
            custom_naming_templates: [],
            active_custom_template_id: null,
          },
        }
      }
      return { data: {} }
    })
    vi.mocked(http.put).mockResolvedValue({
      data: { custom_naming_templates: [], active_custom_template_id: null },
    })

    const { state, html } = await mountComponent(TransferAndRenameSection)
    const beforeHtml = await html()
    expect(beforeHtml).toContain('作品文件夹自动追加')
    expect(beforeHtml).toContain('电影/华语与外语/沙丘2 (2024)/沙丘2.2024.mkv')
    expect(beforeHtml).not.toContain('电影/华语与外语/沙丘2 (2024) [tmdbid=693134]/')

    state.namingForm.appendFolderTmdbId = true
    await nextTick()
    const afterHtml = await html()
    expect(afterHtml).toContain('电影/华语与外语/沙丘2 (2024) [tmdbid=693134]/沙丘2.2024.mkv')
    expect(afterHtml).toContain('剧集/国产剧/庆余年 (2019) [tmdbid=95594]/Season 02/')

    await state.saveNamingStyle()
    expect(tmdbMutateSpy).toHaveBeenCalledWith(
      expect.objectContaining({ append_folder_tmdb_id: true }),
      expect.any(Object),
    )
  })

  it('wires community rules bundle detail (version, counts, source, refresh) in LicenseAndVersionSection.vue', () => {
    const licSrc = readSrc('components/business/settings/system/LicenseAndVersionSection.vue')
    const licApiSrc = readSrc('api/license.ts')
    expect(licApiSrc).toContain("'/license/rules-bundle'")
    expect(licApiSrc).toContain('fetchRulesBundleStatus')
    expect(licSrc).toContain('社区签名规则包')
    expect(licSrc).toContain('fetchRulesBundleStatus')
    expect(licSrc).toContain('GitHub 在线签名同步')
    expect(licSrc).toContain('番剧别名')
    expect(licSrc).toContain('立即检查更新')
  })
})

describe('v3.5.0-beta.4 #5 百度扫码登录 + 迅雷合规认证引导 + 纯中文卫生检查', () => {
  it('enables QR auth for baidu and compliant guidance for xunlei without external QR dependencies', () => {
    expect(supportsQrcodeAuth('baidu')).toBe(true)
    expect(supportsQrcodeAuth('xunlei')).toBe(true)
    expect(isCompliantManualAuthDrive('xunlei')).toBe(true)
    expect(isCompliantManualAuthDrive('baidu')).toBe(false)
    expect(isVerificationRequiredStatus('VERIFICATION_REQUIRED')).toBe(true)
    expect(qrcodeGuideText('baidu')).toContain('百度')
    expect(qrcodeGuideText('xunlei')).toContain('refresh_token')
    expect(driveLoginHint('baidu')).toContain('扫码')
    expect(driveLoginHint('xunlei')).toContain('Token')
    expect(DRIVE_UI_META.baidu.capabilities).toEqual(['转存', '流式播放', 'STRM', '同步'])
    expect(DRIVE_UI_META.xunlei.capabilities).toEqual(['转存', '流式播放', 'STRM', '同步'])

    // Client-side QR SVG fallback encodes raw HTTPS login URL offline and preserves data:image/* URIs
    const encoded = resolveQrcodeImageSrc('https://wappass.baidu.com/wp/?qrlogin&sign=abc123')
    expect(encoded.startsWith('data:image/svg+xml;charset=utf-8,')).toBe(true)
    expect(resolveQrcodeImageSrc('data:image/png;base64,AAAA')).toBe('data:image/png;base64,AAAA')
  })

  it('enforces zero banned words, zero toast.warning, and zero raw jargon in all new/edited v3.5.0-beta.4 files', () => {
    const files = [
      'components/business/settings/dl302/Dl302RoutingPanel.vue',
      'components/business/settings/dl302/Dl302CasTopologyGcCard.vue',
      'components/business/settings/dl302/StrmGhostDeadlinksCard.vue',
      'components/business/settings/dl302/Dl302StrmOpsPanel.vue',
      'components/business/settings/system/LicenseAndVersionSection.vue',
      'components/business/settings/system/TransferAndRenameSection.vue',
      'components/business/settings/DriveAccountSheet.vue',
      'lib/driveAuth.ts',
      'lib/qrcodeSvg.ts',
    ]
    const bannedRe = /\u6c38\u4e45|\u514d\u8d39|\u5907\u80ce|toast\.warning|Go\s*(?:原生|播放)?数据面/
    for (const rel of files) {
      const content = readSrc(rel)
      expect(content, `${rel} matched banned pattern`).not.toMatch(bannedRe)
    }
  })
})
