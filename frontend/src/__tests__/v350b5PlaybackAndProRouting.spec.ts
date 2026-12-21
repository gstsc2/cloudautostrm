import { createSSRApp, h, ref } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { describe, expect, it, vi } from 'vitest'
import DeploymentStep from '@/components/business/settings/dl302/Dl302DeploymentStep.vue'
import CasTopologyGcCard from '@/components/business/settings/dl302/Dl302CasTopologyGcCard.vue'
import CasAutoCard from '@/components/business/settings/dl302/Dl302CasAutoCard.vue'
import { CAS_ZERO_TRAFFIC_SUMMARY, WORKBENCH_DRIVE_SEEDING_HINTS } from '@/components/business/settings/dl302/dl302Guides'
import { DL302_CTX_KEY, type Dl302Context } from '@/components/business/settings/dl302/useDl302State'
import RoutingAdvanced from '@/components/business/settings/dl302/Dl302RoutingAdvanced.vue'
import type { RoutingWorkbenchGlobalPolicy } from '@/api/dl302'
import type { RoutingDeployment, RoutingWorkbenchV2 } from '@/types/dl302'
import fs from 'node:fs'
import path from 'node:path'

const license = vi.hoisted(() => ({ isPro: false }))
vi.mock('@/composables/useLicensePolicy', () => ({ useLicensePolicy: () => ({ isPro: ref(license.isPro) }) }))
vi.mock('vue-router', async (original) => ({
  ...(await original<typeof import('vue-router')>()),
  useRouter: () => ({ push: vi.fn() }),
}))
vi.mock('@/api/http', () => ({ http: { get: vi.fn() } }))

describe('v3.5.0-beta.5 Pro routing separation, auto-assigned deployment, and legacy openlist hiding', () => {
  it('renders the zero-traffic summary and covers each seeding direction', async () => {
    const app = createSSRApp(CasAutoCard)
    app.provide(DL302_CTX_KEY, {
      canWrite: ref(false),
      drivers: ref([{ accounts: [{ id: 1, drive_type: '123pan', account_name: '123 主库' }] }]),
      casEngine: ref({ native_enabled: true, supported_rapid_drives: ['123pan'] }),
    } as unknown as Dl302Context)
    const html = await renderToString(app)
    expect(html).toContain('data-testid="cas-zero-traffic-summary"')
    expect(html).toContain(CAS_ZERO_TRAFFIC_SUMMARY)
    for (const [drive, targets] of Object.entries({
      '123pan': [], '115': ['aliyun'], cloud189: ['123pan'], quark: ['123pan'], uc: ['123pan'],
      baidu: ['123pan'], guangya: ['123pan'], aliyun: ['115'], cloud139: [], xunlei: [], openlist: [],
    })) {
      expect(WORKBENCH_DRIVE_SEEDING_HINTS[drive].crossTargetDrives).toEqual(targets)
    }
  })

  it('keeps manual CAS, assets, topology and history available independently of Pro', () => {
    const dir = path.resolve(__dirname, '../components/business/settings/dl302')
    const read = (name: string) => fs.readFileSync(path.join(dir, name + '.vue'), 'utf8')
    const panel = read('Dl302CasPanel')
    expect(panel).toContain('@click="handleGenerateCas(account)"')
    expect(panel).toContain('@click="handleLegacyCasMigrate(true)"')
    expect(panel).toContain('<Dl302CasAssetsCard :can-write="canWrite"')
    expect(panel + read('Dl302CasAssetsCard')).not.toMatch(/isPro\b|canEditCas(?:Auto|Gc)/)
    const auto = read('Dl302CasAutoCard')
    const gc = read('Dl302CasTopologyGcCard')
    for (const card of [auto, gc]) {
      expect(card).toContain('useLicensePolicy()')
      expect(card).toContain("router.push({ path: '/settings', query: { section: 'license' } })")
      expect(card).toContain('#E5B869')
    }
    expect(auto).toContain('canWrite.value && isPro.value')
    expect(gc).toContain('props.canWrite && isPro.value')
    expect(auto).toContain(':disabled="!canEditCasAuto || saving || !statusLoaded"')
    expect(gc.match(/:disabled="!canEditCasGc \|\| runningGc/g)).toHaveLength(2)
    for (const [card, permission] of [[auto, 'canEditCasAuto'], [gc, 'canEditCasGc']] as const) {
      for (const field of card.match(/<(?:Input|ToggleSwitch)\b[^>]*>/g) ?? []) {
        expect(field).toContain(`:disabled="!${permission}`)
      }
    }
    expect(gc).toContain('v-if="topology"')
    expect(gc).toContain('v-if="historyOpen"')
    expect(gc).toContain(':disabled="loading" @click="loadAll({ keepSelection: true })"')
  })

  it.each([false, true])('renders CAS controls for a writer with Pro = %s', async (pro) => {
    license.isPro = pro
    const app = createSSRApp(CasAutoCard)
    app.provide(DL302_CTX_KEY, {
      canWrite: ref(true), drivers: ref([]), casEngine: ref(null),
    } as unknown as Dl302Context)
    const auto = await renderToString(app)
    const gc = await renderToString(createSSRApp(CasTopologyGcCard, { canWrite: true }))
    for (const card of [auto, gc]) {
      expect(card).toContain('>Pro</span>')
      expect(card.includes('前往激活 Pro')).toBe(!pro)
    }
    const disabled = (html: string, label: string) => {
      const button = html.match(/<button\b[^>]*>[\s\S]*?<\/button>/g)?.find(item => item.includes(label))
      expect(button, label).toBeDefined()
      return /\sdisabled(?:\s|=|>)/.test(button!)
    }
    expect(disabled(auto, '刷新')).toBe(false)
    expect(disabled(gc, '刷新拓扑')).toBe(false)
    expect(disabled(gc, '最近瘦身与预演记录')).toBe(false)
    expect(disabled(auto, '立即增量补漏')).toBe(!pro)
    for (const label of ['保存瘦身策略', '预演瘦身计划', '一键执行瘦身']) {
      // SSR has no selected disks, so execution also stays disabled on Pro.
      expect(disabled(gc, label)).toBe(!pro || label !== '保存瘦身策略')
    }
  })

  it('uses global TMDB settings for both organize preview directories and placeholders', () => {
    const source = fs.readFileSync(
      path.resolve(__dirname, '../components/business/monitor/OrganizeTasksSection.vue'),
      'utf8',
    )
    expect(source).toContain('await fetchTMDBConfig()')
    expect(source).toContain('tmdbConfig.value?.append_folder_tmdb_id === true')
    expect(source.match(/:placeholder="dirPlaceholder"/g)).toHaveLength(2)
    expect(source).toContain('appendFolderTmdbId.value && !/tmdbid\\s*=|tmdb_id\\s*=/i.test(dir)')
    expect(source).toContain('`${dir} [tmdbid=${vars.tmdb_id}]`')
    const preview = source.slice(source.indexOf('const sampleTreePreview = computed'))
    expect(preview).toMatch(/movieDir = renderSampleDirectory\(taskDialog.form.movie_dir_template, \{[^}]*tmdb_id: '693134'/)
    expect(preview).toMatch(/tvDir = renderSampleDirectory\(taskDialog.form.tv_dir_template, \{[^}]*tmdb_id: '108545'/)
  })

  it('keeps relay controls in the relay dialog and exposes the four policy cards', async () => {
    const deployment: RoutingDeployment = {
      environment: 'home_nas',
      expected_viewers: 3,
      verified_home_egress: true,
      trusted_proxy_cidrs: [],
      proxy: { enabled_drives: ['quark', 'uc', 'guangya', 'xunlei', 'baidu'], max_streams: 8, max_mbps: 300 },
    }
    const state = {
      policy_v2: { deployment, account_topology: [] },
      provider_capabilities: { '115': {}, quark: {}, uc: {}, guangya: {}, xunlei: {}, baidu: {} },
      proxy_detection: { requires_confirmation: false, egress_trust: 'direct_verified', suggested_cidr: '' },
      go_snapshot_synced: true,
      saved_revision: 1,
      applied_go_revision: 1,
    } as unknown as RoutingWorkbenchV2

    const html = await renderToString(
      createSSRApp({
        render: () => h(DeploymentStep, { modelValue: deployment, state, trusted: [] }),
      }),
    )
    expect(html).toContain('限制反向代理转发视频的带宽（端口 8097）')
    expect(html).toContain('115 将内网设备算作一个观看地址')
    expect(html).toContain('可信反向代理服务器地址（IP 或网段）')
    expect(html).toContain('proxy-drive-115')
    expect(html).not.toContain('environment-')
    expect(html).not.toContain('一键填入家里 NAS 推荐中转')
    expect(html).not.toMatch(/\u6c38\u4e45|\u514d\u8d39|\u5907\u80ce/)

    const srcRoot = path.resolve(__dirname, '..')
    const strip = fs.readFileSync(path.join(srcRoot, 'components/business/settings/dl302/Dl302WorkbenchPolicyStrip.vue'), 'utf8')
    expect(strip).toContain('grid-cols-1 md:grid-cols-2 xl:grid-cols-4')
    expect(strip).toMatch(/workbench-jobs-toggle[\s\S]*workbench-cleanup-toggle[\s\S]*workbench-risk-toggle[\s\S]*workbench-simulate-open-btn[\s\S]*workbench-advanced-engine-toggle[\s\S]*workbench-save-bar/)
    expect(strip).toMatch(/本机中转流量[\s\S]*多号分流方式[\s\S]*换其他网盘播放[\s\S]*子号之间互传影片/)

    const organizeSection = fs.readFileSync(
      path.join(srcRoot, 'components/business/monitor/OrganizeTasksSection.vue'),
      'utf8',
    )
    expect(organizeSection).toContain(".replace(/\\{tmdb_id\\}/g, vars.tmdb_id || '')")
    expect(organizeSection).toContain('当前整理方式为「原地重命名」，仅修改文件名不改动文件夹')
  })

  it('offers editable trusted proxies on both deployment surfaces without blanket trust claims', () => {
    const dir = path.resolve(__dirname, '../components/business/settings/dl302')
    const panel = fs.readFileSync(path.join(dir, 'Dl302ReverseProxyPanel.vue'), 'utf8')
    const basic = fs.readFileSync(path.join(dir, 'Dl302BasicDeploymentCard.vue'), 'utf8')
    expect(panel).toContain('data-testid="reverse-proxy-trusted-cidrs-card"')
    expect(panel).toContain('data-testid="reverse-proxy-trusted-input"')
    expect(panel).toContain('data-testid="reverse-proxy-trusted-add-btn"')
    expect(panel).not.toContain('reverse-proxy-trusted-preset-lan-btn')
    expect(panel).not.toContain('填入常见内网段')
    expect(panel).not.toContain('已内置全部标准局域网段')
    expect(basic).toContain('data-testid="basic-trusted-proxy-input"')
    expect(basic).toContain('data-testid="basic-trusted-proxy-add-btn"')
    for (const source of [panel, basic]) {
      expect(source).not.toMatch(/\u6c38\u4e45|\u514d\u8d39|\u5907\u80ce|\u7269\u5316|302\u6743\u91cd|Single[F]light|E[g]ress|J[I]T|\u7eaa\u5143|\u8d26\u672c|\u51c6\u5165\u5f15\u64ce|Go \u6570\u636e\u9762|toast\.warning/)
    }
  })

  it('enforces Pro gate on DrivesRoutingRiskPage, Pro badge in nav, basic deployment card in RoutingPanel, and hides disabled legacy openlist plugin', () => {
    const srcRoot = path.resolve(__dirname, '..')
    const routingPage = fs.readFileSync(path.join(srcRoot, 'pages/DrivesRoutingRiskPage.vue'), 'utf8')
    expect(routingPage).toContain('routing-workbench-pro-gate')
    expect(routingPage).toContain('allow_multi_account_pool === false')
    expect(routingPage).toContain('/settings?section=dl302&sub=routes')

    const navSrc = fs.readFileSync(path.join(srcRoot, 'constants/navigation.ts'), 'utf8')
    expect(navSrc).toMatch(/id:\s*'drives-routing'[\s\S]*?proOnly:\s*true/)

    const basicCard = fs.readFileSync(
      path.join(srcRoot, 'components/business/settings/dl302/Dl302BasicDeploymentCard.vue'),
      'utf8',
    )
    expect(basicCard).toContain('dl302-basic-deployment-card')
    expect(basicCard).toContain('家里 NAS · 默认播放（个人推荐）')
    expect(basicCard).toContain('云服务器 · 只直连网盘（适合小带宽）')
    expect(basicCard).toContain('一键信任并生效')
    expect(basicCard).not.toContain('前往分流与风控')
    expect(basicCard).not.toMatch(/\u6c38\u4e45|\u514d\u8d39|\u5907\u80ce/)

    const routingPanel = fs.readFileSync(
      path.join(srcRoot, 'components/business/settings/dl302/Dl302RoutingPanel.vue'),
      'utf8',
    )
    expect(routingPanel).toContain('Dl302BasicDeploymentCard')
    expect(routingPanel).toContain('data-testid="dl302-routing-main-grid"')
    expect(routingPanel).toContain('xl:col-span-6')

    const pluginsSection = fs.readFileSync(
      path.join(srcRoot, 'components/business/settings/PluginsSection.vue'),
      'utf8',
    )
    expect(pluginsSection).toContain("if (p.plugin_key !== 'openlist') return true")

    const embyCard = fs.readFileSync(
      path.join(srcRoot, 'components/business/mediaTargets/EmbySyncAndDriftCard.vue'),
      'utf8',
    )
    expect(embyCard).toContain('emby-webhook-status-box')
    expect(embyCard).toContain('emby-webhook-refresh-status')
    expect(embyCard).toContain('刷新接收状态')
    expect(embyCard).toContain('测试通知验证通过')

    const healthSection = fs.readFileSync(
      path.join(srcRoot, 'components/business/mediaTargets/LibraryHealthSection.vue'),
      'utf8',
    )
    expect(healthSection).toContain('title="MediaInfo 补齐设置" z-class="z-[90]"')
  })

  it('shows multi-stream and shared block metrics and explains when disk caching applies', () => {
    const panel = fs.readFileSync(
      path.resolve(__dirname, '../components/business/settings/dl302/Dl302RoutingPanel.vue'),
      'utf8',
    )
    const row = panel.split('data-testid="accel-block-cache-stats"')[1]?.split('</div>')[0]
    expect(row).toContain('多路并发与共享热块')
    expect(row).toContain('并发流 {{ accelStats.multichunk_streams ?? 0 }}')
    expect(row).toContain('拉块 {{ accelStats.multichunk_chunks_fetched ?? 0 }}')
    expect(row).toContain('v-if="(accelStats.multichunk_downgrades ?? 0) > 0"')
    expect(row).toContain('热块磁盘 {{ formatBytes(accelStats.block_cache_disk_bytes ?? 0) }}')
    expect(row).toContain('内存命中 {{ accelStats.block_cache_mem_hits ?? 0 }}')
    expect(row).toContain('磁盘命中 {{ accelStats.block_cache_disk_hits ?? 0 }}')
    expect(row).toContain('并发合并 {{ accelStats.block_cache_coalesced ?? 0 }}')
    expect(row).toContain('回源 {{ accelStats.block_cache_misses ?? 0 }}')
    expect(panel).toContain('需配合上方「多路并发分片」生效')
    expect(panel).toContain('纯 302 直连不触发、不写盘')
  })

  it('blocks duplicate native accounts only for new accounts on a known Standard license', () => {
    const sheet = fs.readFileSync(
      path.resolve(__dirname, '../components/business/settings/DriveAccountSheet.vue'),
      'utf8',
    )
    expect(sheet).toContain('!isEditing.value && licenseStatus.value !== null && !isPro.value')
    expect(sheet).toContain("drive !== 'openlist' && existingDriveTypes.value.has(drive)")
    expect(sheet).toContain('v-if="isStandardDuplicateDrive(item.code)"')
    expect(sheet).toContain('已有账号 · 多号需 Pro')
    expect(sheet).toMatch(/v-if="standardDriveLimitBlocked"\s+data-testid="drive-account-standard-limit-banner"/)
    expect(sheet).toContain(':disabled="submitting || standardDriveLimitBlocked')
    expect(sheet).toMatch(/function handleSubmit[^]*?if \(standardDriveLimitBlocked.value\) \{\s+toast.info/)
  })

  it('explains which tasks exclude playback sub-accounts', () => {
    const sheet = fs.readFileSync(
      path.resolve(__dirname, '../components/business/settings/DriveAccountSheet.vue'),
      'utf8',
    )
    expect(sheet).toMatch(/value: 'sub_player',\s*label: '播放子号',\s*desc: '[^']*不参与订阅追剧、离线下载与监控整理，也不生成 STRM'/)
    expect(sheet).toContain('并退出订阅追剧选号、离线下载、监控整理与 STRM 生成')
  })

  it('renders 115 daily share cap and per-account seeding guardrails in plain Chinese', async () => {
    const policy = {
      route_strategy: 'priority',
      prefer_cached_account: true,
      sticky_scope: 'auto',
      default_master_policy: 'master_fallback_only',
      trusted_proxy_cidrs: [],
      entry_rate_limit_mode: 'observe',
      entry_cold_rpm: 120,
      entry_hot_rpm: 600,
      entry_proxy_concurrency: 32,
      entry_metadata_rpm: 300,
      strict_lease_max_ips: 0,
      strict_lease_hold_sec: 1800,
      playback_write_max_per_min: 30,
      playback_write_max_per_hour: 240,
      dl2_jit_timeout_sec: 10,
      cross_drive_offload_mode: 'wan_only',
      replica_disk_trigger_pct: 80,
      replica_hot_play_threshold: 5,
      strict_lease_proxy_fallback: false,
      peer_sub_relay_enabled: true,
      cloud115_daily_share_limit: 60,
    } as RoutingWorkbenchGlobalPolicy

    const html = await renderToString(
      createSSRApp({
        render: () => h(RoutingAdvanced, { modelValue: policy, trusted: '', allowProxy: true }),
      }),
    )
    expect(html).toContain('115 账号每日最多开几次分享（0 = 不限）')
    expect(html).toContain('workbench-cloud115-daily-share-limit')
    expect(html).not.toMatch(/\u6c38\u4e45|\u514d\u8d39|\u5907\u80ce/)

    const srcRoot = path.resolve(__dirname, '..')
    const workbenchPanel = fs.readFileSync(
      path.join(srcRoot, 'components/business/settings/dl302/Dl302AccountTuningModal.vue'),
      'utf8',
    )
    expect(workbenchPanel).toContain('workbench-seed-max-file-')
    expect(workbenchPanel).toContain('workbench-seed-min-free-')
    expect(workbenchPanel).toContain('workbench-daily-share-limit-')
    expect(workbenchPanel).toContain('复制单个文件的大小上限（GB，留空不限）')
    expect(workbenchPanel).toContain('复制前预留空间（GB，留空默认 1 GB）')
    const cockpit = fs.readFileSync(path.join(srcRoot, 'components/business/settings/dl302/Dl302WorkbenchDriveCockpit.vue'), 'utf8')
    expect(cockpit).toContain('今日分享 ${used}/${lim}')
  })
})
