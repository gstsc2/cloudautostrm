import fs from 'node:fs'
import path from 'node:path'
import { describe, expect, it } from 'vitest'

const SRC_ROOT = path.resolve(__dirname, '..')

const SWEPT_FILES = [
  'pages/OperationLogsPage.vue',
  'components/business/ops/SelfcheckCard.vue',
  'components/business/ops/BackupScheduleCard.vue',
  'components/business/settings/cache/ShareLinkCachePanel.vue',
  'components/business/settings/cache/DbMaintenancePanel.vue',
  'components/business/settings/cache/TmdbCachePanel.vue',
  'components/business/settings/system/DiagnosticsSection.vue',
  'components/business/settings/system/MagicRegexSection.vue',
  'components/business/settings/OpenListDriveForm.vue',
  'components/business/settings/system/DramaQualityPolicyPanel.vue',
  'components/business/settings/dl302/EdgeNodeDialog.vue',
  'components/business/settings/system/OpenListSection.vue',
] as const

function readSrc(rel: string): string {
  return fs.readFileSync(path.resolve(SRC_ROOT, rel), 'utf8')
}

function extractTemplate(vueSrc: string): string {
  const m = vueSrc.match(/<template[^>]*>([\s\S]*)<\/template>/)
  return m ? m[1] : ''
}

describe('v3.5.0-beta.3 B3: Chinese Copy Hygiene & Raw-Enum Localization Sweep', () => {
  it('enforces zero forbidden copy words across all swept files', () => {
    const bannedRe = new RegExp('(\\u6c38\\u4e45|\\u514d\\u8d39|\\u5907\\u80ce)')
    const hits: string[] = []
    for (const rel of SWEPT_FILES) {
      const content = readSrc(rel)
      content.split('\n').forEach((line, idx) => {
        if (bannedRe.test(line)) {
          hits.push(`${rel}:${idx + 1}`)
        }
      })
    }
    expect(hits).toEqual([])
  })

  it('localizes OperationLogsPage running sources, actions/stages, statuses, and log entry levels', () => {
    const src = readSrc('pages/OperationLogsPage.vue')
    const tpl = extractTemplate(src)

    // Raw English running source/action/level interpolations are replaced with Chinese formatters
    expect(tpl).not.toContain('来源：{{ item.source }}')
    expect(tpl).not.toContain('>{{ item.source }}<')
    expect(tpl).not.toContain('· {{ item.action }}<')
    expect(tpl).not.toContain('>{{ item.action }}<')
    expect(tpl).not.toContain('{{ item.stage || item.action }}')
    expect(tpl).not.toContain('{{ e.level.toUpperCase() }}')

    // Localized helpers are wired into templates
    expect(tpl).toContain('runningSourceLabel(item.source)')
    expect(tpl).toContain('actionLabel(item.stage || item.action)')
    expect(tpl).toContain('actionLabel(item.action)')
    expect(tpl).toContain('actionLabel(selectedLogDetail.action)')
    expect(tpl).toContain('logEntryLevelLabel(e.level)')

    // Covers common raw enum mappings
    for (const key of ['heartbeat', 'monitor_organize_runs', 'library_repair', 'apscheduler']) {
      expect(src).toContain(key)
    }
    for (const statusText of ["'等待中'", "'排队中'", "'降级'", "'健康'"]) {
      expect(src).toContain(statusText)
    }
  })

  it('removes raw English PASS/WARN/FAIL badges in SelfcheckCard and maps BackupScheduleCard status', () => {
    const selfcheckTpl = extractTemplate(readSrc('components/business/ops/SelfcheckCard.vue'))
    expect(selfcheckTpl).not.toMatch(/>\s*PASS\s+\{\{/)
    expect(selfcheckTpl).not.toMatch(/>\s*WARN\s+\{\{/)
    expect(selfcheckTpl).not.toMatch(/>\s*FAIL\s+\{\{/)
    expect(selfcheckTpl).toContain('通过 {{ latestJob.summary.pass }}')
    expect(selfcheckTpl).toContain('告警 {{ latestJob.summary.warn }}')
    expect(selfcheckTpl).toContain('失败 {{ latestJob.summary.fail }}')

    const backupSrc = readSrc('components/business/ops/BackupScheduleCard.vue')
    const backupTpl = extractTemplate(backupSrc)
    expect(backupTpl).not.toContain('status.last_run.status ||')
    expect(backupTpl).toContain('formatLastRunStatus(status.last_run.status)')
  })

  it('replaces raw DB table headers and English badges across cache maintenance panels', () => {
    const shareTpl = extractTemplate(readSrc('components/business/settings/cache/ShareLinkCachePanel.vue'))
    for (const rawCol of ['>shareurl<', '>drive_type<', '>message<', '>hit<', '>updated_at<']) {
      expect(shareTpl).not.toContain(rawCol)
    }
    expect(shareTpl).not.toContain("'OK' : 'FAIL'")
    expect(shareTpl).toContain("'成功' : '失败'")
    expect(shareTpl).toContain('getDriveTypeLabel(row.drive_type)')

    const dbSrc = readSrc('components/business/settings/cache/DbMaintenancePanel.vue')
    const dbTpl = extractTemplate(dbSrc)
    expect(dbTpl).not.toContain('（operation_logs）')
    expect(dbTpl).not.toContain('（monitor_file_records）')
    expect(dbTpl).not.toContain('planned')
    expect(dbSrc).not.toContain('保护 planned')

    const tmdbSrc = readSrc('components/business/settings/cache/TmdbCachePanel.vue')
    const tmdbTpl = extractTemplate(tmdbSrc)
    expect(tmdbTpl).not.toContain("{{ row.status || '-' }}")
    expect(tmdbTpl).toContain('tmdbStatusLabel(row.status)')
    expect(tmdbTpl).not.toContain('按 Crontab 定期')
  })

  it('cleans internal dataplane/UDS/P50/debounce jargon in DiagnosticsSection', () => {
    const diagTpl = extractTemplate(readSrc('components/business/settings/system/DiagnosticsSection.vue'))
    expect(diagTpl).not.toContain('Go 原生播放数据面')
    expect(diagTpl).not.toContain('dataplane.sock')
    expect(diagTpl).not.toContain('UDS 探测超时')
    expect(diagTpl).not.toContain('延迟 P50')
    expect(diagTpl).not.toContain('自动防抖')
    expect(diagTpl).not.toContain('防抖合并事件')
    expect(diagTpl).not.toContain("lease.owner || 'unknown'")
    expect(diagTpl).not.toContain('命名空间队列配额')
    expect(diagTpl).not.toContain('短期负缓存')
    expect(diagTpl).not.toContain('防重放缓存')
    expect(diagTpl).not.toContain('运行时遥测')
    expect(diagTpl).toContain('播放响应中位耗时')
    expect(diagTpl).toContain('后台任务与入库收尾')
    expect(diagTpl).toContain('外部接口连接与暂避状态')
  })

  it('localizes pure English table headers and snake_case field labels in settings panels', () => {
    const regexTpl = extractTemplate(readSrc('components/business/settings/system/MagicRegexSection.vue'))
    expect(regexTpl).not.toContain('>Key<')
    expect(regexTpl).not.toContain('>Pattern<')
    expect(regexTpl).not.toContain('>Replace<')
    expect(regexTpl).not.toContain('Pattern (正则)')
    expect(regexTpl).not.toContain('Replace (替换)')
    expect(regexTpl).toContain('>变量名<')
    expect(regexTpl).toContain('>匹配正则<')
    expect(regexTpl).toContain('>替换模板<')

    const openlistFormTpl = extractTemplate(readSrc('components/business/settings/OpenListDriveForm.vue'))
    expect(openlistFormTpl).not.toContain('（transport_mode）')
    expect(openlistFormTpl).not.toContain('（link_ttl_sec）')

    const qualityTpl = extractTemplate(readSrc('components/business/settings/system/DramaQualityPolicyPanel.vue'))
    expect(qualityTpl).not.toContain('（scope）')
    expect(qualityTpl).not.toContain('（target）')
    expect(qualityTpl).not.toContain('（cutoff）')

    const openlistSectionTpl = extractTemplate(readSrc('components/business/settings/system/OpenListSection.vue'))
    expect(openlistSectionTpl).not.toContain('（fallback_mappings）')

    const edgeDialogTpl = extractTemplate(readSrc('components/business/settings/dl302/EdgeNodeDialog.vue'))
    for (const rawJargon of [
      '授权范围（Scope）',
      '（allowed_cidrs，可选）',
      '多个 CIDR 用英文逗号分隔',
      '（origin_url，可选）',
      '(origin_url)',
      '(pair_code)',
      '（pairing_token · 推荐直接复制）',
      '（invalidate_webhook_url，可选）',
      '（admin_url，可选）',
      '（group_name，可选）',
      '（allowed_drives，留空 = 全部放行）',
      '（max_resolve_qps，0 = 不限）',
      '单节点 QPS 限流',
      '（grace_seconds）',
      '（node_secret）',
      '（node_id / X-Edge-Node）',
      "? 'stream_headers' : 'redirect_only'",
    ]) {
      expect(edgeDialogTpl).not.toContain(rawJargon)
    }
  })
})
