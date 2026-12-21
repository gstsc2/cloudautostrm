import { createSSRApp } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { expect, it } from 'vitest'
import { computeEffectiveDriveOrderPills } from '@/components/business/drama/createTask/createTaskHelpers'
import telemetry from '@/components/business/playback/PlaybackTelemetryTab.vue?raw'
import ReconcileLimitBanner from '@/components/business/settings/ReconcileLimitBanner.vue'
import strm from '@/components/business/settings/dl302/Dl302StrmOpsPanel.vue?raw'
import diagnostics from '@/components/business/settings/system/DiagnosticsSection.vue?raw'
import LongJobProgressBar from '@/components/common/LongJobProgressBar.vue'
import { actionLabel, moduleLabelFor } from '@/lib/operationLogLabels'
import { dirLayoutText } from '@/lib/monitorOrganize'
import { driveTypeLabel, getDriveTypeLabel } from '@/utils/driveType'

it.each([undefined, 0, 3])('shows all three gateway counts with %s rate limits', async (count) => {
  const template = diagnostics.match(/获取直链 \/ 失败 \/ 限流<\/div>\s*(<div[^>]*>[\s\S]*?<\/div>)/)?.[1]
  expect(template).toBeDefined()
  const edgeGateway = { resolves_total: 8, resolves_failed: 1, rate_limited_total: count }
  const html = await renderToString(createSSRApp({ template, setup: () => ({ edgeGateway }) }))
  expect(html.replace(/<[^>]+>/g, '').replace(/\s+/g, '')).toBe('8/1/' + (count ?? 0))
  expect(html.includes('text-amber')).toBe(Boolean(count))
})

it('localizes both STRM account selectors and all playback drive labels', async () => {
  const options = strm.match(/<option v-for="acc in strmSyncAccounts"[^>]*>[\s\S]*?<\/option>/g)
  expect(options).toHaveLength(2)
  const drives = telemetry.match(/{{[^{}]*(?:lease\.drive_type|row\.drive|r\.seed_source_drive)[^{}]*}}/g)
  expect(drives).toHaveLength(3)
  const html = await renderToString(createSSRApp({
    template: '<div>' + options?.join('') + drives?.join(' ') + '</div>',
    setup: () => ({
      driveTypeLabel, getDriveTypeLabel, strmSyncAccounts: [{ id: 1, name: '主盘', drive_type: 'quark' }],
      lease: { drive_type: 'quark' }, row: { drive: '123pan' }, r: { seed_source_drive: 'guangya' },
    }),
  }))
  expect(html.match(/主盘 \(夸克\)/g)).toHaveLength(2)
  expect(html).toContain('夸克 123 盘 光鸭云盘')
  expect(html).not.toMatch(/quark|123pan|guangya/)
})

it('offers scoped checks when the library exceeds the limit', async () => {
  const html = await renderToString(createSSRApp(ReconcileLimitBanner, {
    driveAccounts: [{ id: 8, name: '主盘' }], budgetLimitHint: '文件超过 50,000 条',
  }))
  expect(html).toContain('请按单个网盘账号分批核对')
  expect(html).toContain('核对「主盘」')
  expect(html).toContain('amber')
  expect(html).not.toContain('#8')
})

it('localizes module, action, layout and drive names', () => {
  for (const [key, label] of Object.entries({
    drama_share_repair: '追剧链接修复', library_migrate: '媒体库迁移', system: '系统运行',
    selfcheck: '系统体检', drive_account: '网盘账号', drama: '追剧转存',
    telegram: 'Telegram 通知', monitor_organize: '监控整理',
  })) expect(moduleLabelFor(key, key)).toBe(label)
  for (const [key, label] of Object.entries({
    set_status: '变更状态', skip_content_mismatch: '跳过：内容不匹配',
    no_better_candidate: '未发现更优资源', auto_disable: '异常自动停用',
  })) expect(actionLabel(key)).toBe(label)
  expect(actionLabel('task.shareurl_switch')).toBe('切换分享链接')
  expect(actionLabel('new_action')).toBe('其他操作')
  expect(moduleLabelFor('new_module')).toBe('其他模块')
  expect(['auto', 'tv', 'movie', 'anime', 'custom'].map(dirLayoutText))
    .toEqual(['自动', '电视剧', '电影', '动漫', '自定义'])
  const [pill] = computeEffectiveDriveOrderPills([{ drive_type: 'openlist' }], false)
  expect(pill.label).toBe('OpenList 边缘网盘')
})

it.each([
  ['static.f823', '程序运行检查'], ['static.swallow', '异常处理检查'],
  ['api.openapi_get_smoke', '服务可用性检查'], ['data.accounts_health', '账号状态检查'],
  ['data.webdav', 'WebDAV 文件访问检查'], ['data.strm_prefix', '播放链接检查'],
  ['data.naming_conflicts', '命名冲突巡检'], ['data.three_way_reconcile', '三方对账'],
  ['data.library_health', '媒体库健康巡检'], ['data.emby_drift', 'Emby 反向对账'],
  ['resources.db_integrity', '数据库完整性检查'], ['resources.backups', '备份检查'],
  ['resources.future_step', '处理中'],
])('renders the selfcheck stage %s in Chinese', async (stage, label) => {
  const html = await renderToString(createSSRApp(LongJobProgressBar, {
    running: true, label: '体检', stage, message: '正在检查 ' + stage + ' severe',
  }))
  expect(html).toContain(label)
  expect(html).toContain('严重问题')
  expect(html).not.toContain(stage)
  expect(html).not.toContain('severe')
})
