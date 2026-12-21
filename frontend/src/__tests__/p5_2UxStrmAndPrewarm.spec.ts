import fs from 'node:fs'
import path from 'node:path'
import { describe, expect, it } from 'vitest'

const readSrc = (rel: string) => fs.readFileSync(path.resolve(__dirname, '..', rel), 'utf8')

describe('Phase 5-2 UX: STRM unified reconcile & preprobe/prewarm toggles', () => {
  it('consolidates STRM page into a single 3-step reconcile tool without jargon or bottom duplicates', () => {
    const panel = readSrc('components/business/settings/dl302/Dl302StrmOpsPanel.vue')
    expect(panel).toContain('媒体库对账与修复')
    expect(panel).toContain('路径映射快速抽检（只读）')
    expect(panel).toContain('全库对账与补漏修复')
    expect(panel).toContain('失效死链复核清理')
    expect(panel).not.toContain('路径三坐标对照与抽检')
    expect(panel).not.toContain('疑似幽灵死链复核与安全清理')
    // Three steps appear in order inside the unified maintenance workspace
    const i1 = panel.lastIndexOf('路径映射快速抽检（只读）')
    const i2 = panel.lastIndexOf('全库对账与补漏修复')
    const i3 = panel.lastIndexOf('失效死链复核清理')
    expect(i1).toBeGreaterThan(0)
    expect(i2).toBeGreaterThan(i1)
    expect(i3).toBeGreaterThan(i2)
  })

  it('exposes independent mediainfo preprobe and dl2 prewarm switches with 115 risk guidance', () => {
    const routing = readSrc('components/business/settings/dl302/Dl302RoutingPanel.vue')
    expect(routing).toContain('firstPlayForm.mediainfo_preprobe_enabled')
    expect(routing).toContain('firstPlayForm.dl2_prewarm_enabled')
    expect(routing).toContain('toggle-mediainfo-preprobe')
    expect(routing).toContain('toggle-dl2-prewarm')
    expect(routing).toContain('对 115 等风控较严的网盘存在触发限流或异常提醒的风险')
    expect(routing).toContain('115 主号、多子号分流或追求长期稳态的用户建议保持关闭')

    const state = readSrc('components/business/settings/dl302/useDl302State.ts')
    expect(state).toContain('mediainfo_preprobe_enabled: false')
    expect(state).toContain('dl2_prewarm_enabled: false')
  })

  it('adds plain-Chinese hint next to scan speed and concurrency in Dl302AccountTuningModal', () => {
    const modal = readSrc('components/business/settings/dl302/Dl302AccountTuningModal.vue')
    expect(modal).toContain('扫库或核对缓存目录时的请求速率，不影响播放，一般留空即可')
  })
})
