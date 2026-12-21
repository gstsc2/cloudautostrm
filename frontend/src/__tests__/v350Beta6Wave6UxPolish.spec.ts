import fs from 'node:fs'
import path from 'node:path'
import { describe, expect, it } from 'vitest'

const read = (rel: string) => fs.readFileSync(path.resolve(__dirname, '..', rel), 'utf8')

describe('v3.5.0-beta.6 wave 6 UX polish', () => {
  it('ResourceSearchDialog 兼容 merged_sources 筛选/计数/徽章并修复手机端徽章换行排版', () => {
    const src = read('components/business/drama/ResourceSearchDialog.vue')
    expect(src).toContain('itemSources')
    expect(src).toContain('merged_sources')
    expect(src).toContain('SOURCE_KEY_BY_LABEL')
    expect(src).toContain('itemDisplaySources')
    expect(src).toContain('flex-col gap-1.5 sm:flex-row sm:items-center sm:justify-between sm:gap-2')
    expect(src).toContain('flex min-w-0 flex-wrap items-center gap-1')
  })

  it('Dl302WorkbenchDriveCockpit 对 last_error 翻译具体大白话原因', () => {
    const src = read('components/business/settings/dl302/Dl302WorkbenchDriveCockpit.vue')
    expect(src).toContain('function humanizeLastError')
    expect(src).toContain('humanizeLastError(stats.last_error)')
    expect(src).toContain('今日播放流量已用完')
    expect(src).toContain('网盘接口请求过频（限流）')
    expect(src).toContain('账号登录状态已失效')
    expect(src).toContain('123 网盘节点拦截直链')
    expect(src).toContain('网盘响应超时')
  })

  it('HomePage 在豆瓣接口 HTTP 200 但 success=false 时如实展示失败原因', () => {
    const src = read('pages/HomePage.vue')
    expect(src).toContain('hotData.value?.success === false')
    expect(src).toContain('hotFailed ? hotFailMessage')
  })

  it('LicenseAndVersionSection 移除旧版离线保底文案且零永久/免费字眼', () => {
    const src = read('components/business/settings/system/LicenseAndVersionSection.vue')
    expect(src).not.toContain('保底范围内的版本可继续离线使用')
    expect(src).toContain('14 天断网宽限')
    expect(src).not.toContain('永久')
    expect(src).not.toContain('免费')
  })
})
