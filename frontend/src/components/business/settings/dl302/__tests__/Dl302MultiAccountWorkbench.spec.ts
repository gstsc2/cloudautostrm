import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'

const THIS_DIR = path.dirname(fileURLToPath(import.meta.url))
const PANEL_PATH = path.resolve(THIS_DIR, '../Dl302MultiAccountWorkbenchPanel.vue')
const GUIDES_PATH = path.resolve(THIS_DIR, '../dl302Guides.ts')
const STATE_PATH = path.resolve(THIS_DIR, '../useDl302State.ts')
const SECTION_PATH = path.resolve(THIS_DIR, '../../Dl302Section.vue')
const API_PATH = path.resolve(THIS_DIR, '../../../../../api/dl302.ts')

describe('Dl302MultiAccountWorkbenchPanel (v3.3.0 Stage 2)', () => {
  it('keeps the workbench and shortcut jump card out of settings', () => {
    const stateSrc = fs.readFileSync(STATE_PATH, 'utf8')
    const sectionSrc = fs.readFileSync(SECTION_PATH, 'utf8')
    expect(stateSrc).not.toContain("{ key: 'routing'")
    expect(sectionSrc).not.toContain('Dl302MultiAccountWorkbenchPanel')
    expect(sectionSrc).not.toContain('/drives/routing')
  })

  it('implements progressive disclosure, account tree, centered role modal, dirty guard, and optimistic lock', () => {
    const panel = fs.readFileSync(PANEL_PATH, 'utf8')
    expect(panel.split('\n').length).toBeLessThanOrEqual(650)
    const src = ['../AccountPlaybackStatus.vue', 'Dl302MultiAccountWorkbenchPanel.vue', 'Dl302WorkbenchRadarBanner.vue',
      'Dl302WorkbenchPolicyStrip.vue', 'Dl302WorkbenchDriveCockpit.vue', 'Dl302AccountTuningModal.vue',
      'Dl302DeploymentStep.vue', 'Dl302ProxyDetection.vue', 'Dl302RoutingAdvanced.vue',
      'Dl302ReplicaCleanupCard.vue', 'Dl302DriveTuningCard.vue', 'useRoutingWorkbenchState.ts', 'routingAccountDrafts.ts'].map(file => fs.readFileSync(path.resolve(THIS_DIR, '..', file), 'utf8')).join('\n')
    const apiSrc = fs.readFileSync(API_PATH, 'utf8')
    const advanced = fs.readFileSync(path.resolve(THIS_DIR, '../Dl302RoutingAdvanced.vue'), 'utf8')
    expect(src).toContain('Dl302DeploymentStep')
    expect(panel).toMatch(/<Dl302WorkbenchRadarBanner[\s\S]*<Dl302WorkbenchPolicyStrip[\s\S]*<Dl302WorkbenchDriveCockpit/)
    expect(src).toContain('account-branch')
    for (const label of ['子号复制队列', '子号清理', '风控告警', '模拟预演', '更多设置', '全盘一键组队', '全部总览', '返回分盘视图']) {
      expect(src).toContain(label)
    }
    for (const id of ['workbench-radar-banner', 'workbench-top-cockpit', 'workbench-drive-rail', 'workbench-drive-seeding-hint-',
      'workbench-advanced-engine-toggle', 'workbench-sticky-save-bar', 'workbench-proxy-toggle', 'cold-miss-', 'guard-115']) {
      expect(src).toContain(id)
    }
    expect(src).not.toMatch(/scale-preset-|SCALE_PRESETS|applyScalePreset|const environments/)
    expect(src.match(/可信反向代理服务器地址（IP 或网段）/g)).toHaveLength(1)
    expect(advanced).not.toMatch(/cross_drive_offload_mode|route_strategy|<textarea/)
    expect(advanced).toContain('globalDraft.strict_lease_max_ips')
    expect(src).not.toContain('rev {{')
    // 全宽清爽 5 列表：overflow-x-auto 且不同容器无 overflow-hidden，主号策略仅对 master 显示
    expect(src).toContain('overflow-x-auto')
    expect(src).toContain('min-w-[640px]')
    expect(src).not.toMatch(/overflow-x-auto[^"]*overflow-hidden|overflow-hidden[^"]*overflow-x-auto/)
    expect(src).toContain("v-if=\"acc.account_role === 'master'\"")
    expect(panel).toContain('<BaseModal')
    expect(panel).toContain('z-[85]')
    expect(panel).toContain('z-[90]')
    expect(panel).toContain('max-h-[85dvh]')
    expect(panel).toContain('完成（回主栏保存）')
    // 观察模式默认 + 乐观锁 expected_revision + 脏态拦截
    expect(src).toContain("entry_rate_limit_mode: 'observe'")
    expect(src).toContain('expected_revision')
    expect(src).toContain('ROUTING_REVISION_CONFLICT')
    expect(src).toContain('registerSettingsDirtyChecker')
    // 无 toast.warning 非法调用与黑话
    expect(src).not.toContain('toast.warning')
    expect(src).not.toContain('Go 数据面')
    // API 契约齐备（含 beta.7 子号缓存清理与单号解冻）
    expect(apiSrc).toContain('/dl302/routing-workbench')
    expect(apiSrc).toContain('/dl302/routing-workbench/account-role')
    expect(apiSrc).toContain('/dl302/routing-workbench/replica-cleanup')
    expect(apiSrc).toContain('/dl302/routing-workbench/simulate')
    expect(apiSrc).toContain('/release-leases')
    const cleanup = fs.readFileSync(path.resolve(THIS_DIR, '../Dl302ReplicaCleanupCard.vue'), 'utf8')
    expect(cleanup).toContain('workbench-replica-gc-card')
    expect(cleanup).toContain('workbench-replica-cleanup-btn')
    expect(src).toContain('workbench-release-leases-')
    expect(src).not.toContain('v-model="globalDraft.strict_lease_proxy_fallback"')
    expect(panel).not.toContain("item.decision === 'proxy_fallback'")
    expect(src).toContain('workbench-write-budget-strip')
    for (const id of ['workbench-drive-builtin-policy-', 'tuning-builtin-policy-summary',
      'workbench-badge-share-restricted-', 'workbench-account-error-']) {
      expect(src).toContain(id)
    }
    const sheet = fs.readFileSync(path.resolve(THIS_DIR, '../../DriveAccountSheet.vue'), 'utf8')
    expect(sheet).toContain('drive-sheet-builtin-policy')
    expect(sheet).toContain('getDriveBuiltinPolicyInfo')
    expect(src).toContain('master_account_ids')
    expect(src).toContain('绑定同盘主号（可多选）')
    // v3.3.0-beta.10: 3 角色极简下拉、吸底悬浮保存栏、前置避坑提醒、在线 IP 明细与只读仿真预演
    expect(src).toContain('<option value="primary">主存号')
    expect(src).not.toMatch(/<option value="(cas_backup|standalone)"/)
    expect(cleanup).toContain('min-w-[540px]')
    expect(cleanup).toContain('overflow-x-auto')
    expect(cleanup).not.toContain('overflow-hidden')
    expect(cleanup).toContain('fetchRoutingReplicaCleanupHistory')
    expect(apiSrc).toContain('/dl302/routing-workbench/replica-cleanup/history')
    expect(src).toContain('workbench-save-bar')
    expect(src).toContain('workbench-discard-btn')
    expect(src).toContain('workbench-preflight-warnings')
    expect(src).toContain('workbench-lease-detail-btn-')
    expect(src).toContain('workbench-tune-more-')
    expect(src).toContain('workbench-simulate-open-btn')
    expect(src).toContain('workbench-simulate-modal')
    // v3.3.0-beta.13: 0 子号清晰标示、纯存储护栏显式指引同盘常规号 + 一键跳绑 + 禁用确认按钮 + 自动退回常规同步
    expect(src).toContain('主存号 · 未绑子号')
    expect(src).toContain('workbench-role-storage-only-guard')
    expect(src).toContain('workbench-role-jump-bind-sub')
    expect(src).toContain('roleStorageOnlyBlocked')
    expect(src).toContain('auto_demoted_master_ids')
    expect(apiSrc).toContain('auto_demoted_master_ids')
    // v3.3.0-beta.14: 工作台顶部默认折叠使用说明（谁能用 · 能力矩阵 · 3 步上手 · 子号互传）
    expect(src).toContain('workbench-guide-toggle')
    expect(src).toContain('workbench-guide-panel')
    expect(src).toContain('WORKBENCH_DRIVE_MATRIX')
    expect(src).toContain('已允许子号互传')

    expect(src).not.toMatch(/\u6c38\u4e45|\u514d\u8d39|\u5907\u80ce|C\x49DR/)
    const guidesSrc = fs.readFileSync(GUIDES_PATH, 'utf8')
    const workbenchForbiddenJargon = [
      '子号副本物化方式',
      '即时物化',
      '高风控盘跨盘卸载',
      '跨盘卸载',
      '冷解析每分钟上限',
      '热播放每分钟上限',
      '元数据查询每分钟上限 (RPM)',
      '会话粘性',
      '粘性识别方式',
      '占用保活时长',
      '播种写频控',
      '一次性原子保存',
      'JIT 命中',
      '兜底防 503',
      '超限返 429',
    ]
    for (const jargon of workbenchForbiddenJargon) {
      expect(src + advanced + guidesSrc, `Panel leaked jargon: ${jargon}`).not.toContain(jargon)
    }
    expect(guidesSrc).not.toContain('mirror_only')
    expect(guidesSrc).not.toContain('跨盘卸载')
    expect(guidesSrc).not.toContain('热路径')
    expect(src).toContain('何时复制到子号')
    expect(src).toContain('换其他网盘播放')
    expect(src).toContain('不凭文件名和大小猜测')
    expect(src).toContain('分流比例（0–100，0 表示最后使用）')
    expect(advanced).toContain('每个观看地址每分钟最多新开播几部片')
    expect(src).toContain('模拟预演')

    // v3.3.0-beta.16: 极简按盘卡片 + 子号互传开关 + 一键按盘自动组队 + 绝不把 123/光鸭/夸克一刀切锁死成 2 IP
    expect(src).toContain('workbench-peer-relay-toggle')
    expect(src).toContain('workbench-auto-assign-banner')
    expect(src).toContain('workbench-auto-assign-btn')
    expect(src).toContain('workbench-drive-cards')
    expect(src).toContain('workbench-inline-master-policy-')
    expect(apiSrc).toContain('/dl302/routing-workbench/auto-assign-roles')
    expect(src).not.toContain('globalDraft.strict_lease_max_ips = 2')
  })
})
