import fs from 'node:fs'
import path from 'node:path'
import { describe, expect, it } from 'vitest'

import { qrcodeGuideText, supportsDualWebTvQrcode } from '@/lib/driveAuth'

const FRONTEND_SRC = path.resolve(__dirname, '../../../..')

describe('v3.3.0 WP-7 & 4 real-device fixes', () => {
  it('SettingsSubRail wraps desktop nav and rail-footer inside ONE sticky container', () => {
    const src = fs.readFileSync(
      path.join(FRONTEND_SRC, 'components/business/settings/SettingsSubRail.vue'),
      'utf8',
    )
    expect(src).toContain('class="lg:sticky lg:top-4 lg:max-h-[calc(100dvh-6rem)] lg:overflow-y-auto"')
    expect(src).not.toContain('<nav class="flex flex-col gap-1.5 lg:sticky lg:top-4">')
    const stickyStart = src.indexOf('lg:sticky lg:top-4 lg:max-h-[calc(100dvh-6rem)]')
    const navIdx = src.indexOf('<nav class="flex flex-col gap-1.5">', stickyStart)
    const footerIdx = src.indexOf('$slots[\'rail-footer\']', navIdx)
    expect(stickyStart).toBeGreaterThan(-1)
    expect(navIdx).toBeGreaterThan(stickyStart)
    expect(footerIdx).toBeGreaterThan(navIdx)
  })

  it('Quark / UC support dual Web & TV QR channel guide texts', () => {
    expect(supportsDualWebTvQrcode('quark')).toBe(true)
    expect(supportsDualWebTvQrcode('uc')).toBe(true)
    expect(supportsDualWebTvQrcode('115')).toBe(false)
    expect(qrcodeGuideText('quark', 'web')).toContain('网页 Cookie')
    expect(qrcodeGuideText('quark', 'tv')).toContain('TV 刷新令牌')
    expect(qrcodeGuideText('uc', 'tv')).toContain('TV 刷新令牌')
  })

  it('DriveAccountSheet focuses on login + account role/status and routes tuning controls to the drive routing page', () => {
    const src = fs.readFileSync(
      path.join(FRONTEND_SRC, 'components/business/settings/DriveAccountSheet.vue'),
      'utf8',
    )
    const defaultDirsIdx = src.indexOf('默认业务目录（全部填云盘内路径')
    const advPathsIdx = src.indexOf('<span>高级：自定义扫盘与 STRM 路径</span>')
    expect(defaultDirsIdx).toBeGreaterThan(-1)
    expect(advPathsIdx).toBeGreaterThan(defaultDirsIdx)
    expect(src).toContain('③ 账号使用方向与状态')
    expect(src).toContain('账号角色定位（常规 / 主存号 · 播放子号 · 跨盘备份号）')
    expect(src).toContain("label: '常规 / 主存号'")
    expect(src).toContain('sub-player-master-picker')
    expect(src).not.toContain("label: '独立账号'")
    expect(src).not.toContain("label: '主库号 (Master)'")
    expect(src).toContain('/drives/routing')
    expect(src).toContain('TV 扫码（获取 TV 令牌）')
    expect(src).toContain('一键 TV 扫码')
    expect(src).not.toMatch(/\u5907\u80ce/)
    // v3.3.0-beta.2 账号页深度减法：移除冗余转存顺序/占位权重卡/容量预警/黄色示例/极客调优，移至分流与风控
    expect(src).toContain('sub-player-dirs-omitted-hint')
    expect(src).not.toContain('data-testid="weight-guide-toggle"')
    expect(src).not.toContain('data-testid="geek-tuning-toggle"')
    expect(src).not.toContain('同网盘多账号主 / 子号分流角色（v3.1.0）')
    expect(src).not.toContain('检测到已有同网盘账号，已自动展开')

    const batchSrc = fs.readFileSync(
      path.join(FRONTEND_SRC, 'components/business/settings/DriveBatchRoutingModal.vue'),
      'utf8',
    )
    expect(batchSrc).toContain('常规 / 主存号')
    expect(batchSrc).not.toContain('<option value="master">主库号 (Master)</option>')
  })

  it('PlaybackTelemetryTab splits proxy latency into 首包 + 传流 and keeps 302 as single ms', () => {
    const src = fs.readFileSync(
      path.join(FRONTEND_SRC, 'components/business/playback/PlaybackTelemetryTab.vue'),
      'utf8',
    )
    expect(src).toContain('formatPlaybackLatency(r)')
    expect(src).toContain('首包 ${rawTtfb} ms · 传流 ${(streamMs / 1000).toFixed(1)}s')
    expect(src).toContain('起播 / 传流耗时')
  })
})
