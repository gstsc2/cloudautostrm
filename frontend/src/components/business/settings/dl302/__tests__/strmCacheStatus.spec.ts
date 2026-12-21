import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'
import { isUnscannedStrmAccount } from '../strmSyncGuard'

const source = (name: string) => readFileSync(resolve(__dirname, name), 'utf8')

describe('STRM 账号缓存状态', () => {
  it('仅同步新账号只显示从未扫描且可同步的账号', () => {
    const accounts = ['empty_scan_dir', 'ready', 'refresh_failed', 'refreshing', 'empty_cache'].map(status => ({
      status, supports_302: true, scan_base_paths: ['/媒体库'], cache_total_entries: 0,
    }))
    expect(accounts.filter(isUnscannedStrmAccount).map(a => a.status)).toEqual(['empty_cache'])
    expect(isUnscannedStrmAccount({ status: 'empty_cache', supports_302: true, scan_base_paths: [] })).toBe(false)
    const panel = source('../Dl302StrmOpsPanel.vue')
    expect(panel).toContain('accountsCacheItems.value.filter(isUnscannedStrmAccount)')
    expect(panel).toContain('v-for="acc in emptyCacheSyncAccounts"')
    expect(panel).toContain('仅同步新账号')
    const card = source('../../StrmDirectoryPreviewCard.vue')
    expect(card).toMatch(/case 'empty_scan_dir':\s+return \{ label: '扫描目录为空'/)
    expect(card).toContain('刷新缓存')
  })

  it('账号说明用中文描述本地目录和当前菜单', () => {
    const sheet = source('../../DriveAccountSheet.vue')
    expect(sheet).not.toMatch(/StrmRootDir|设置 → 播放与 302|\blsdir\b/i)
    expect(sheet).toContain('网盘 → STRM 与文件')
    expect(sheet).toContain('本地 STRM 根目录')
    expect(sheet).toContain('/strm/账号/剧集专区/')
    expect(source('../../../../../pages/SetupPage.vue')).not.toContain('StrmRootDir')
  })
})
