import fs from 'node:fs'
import path from 'node:path'
import { describe, expect, it } from 'vitest'

const ROOT = path.resolve(__dirname, '..')

describe('v3.2.1 FileManager source switch & 123pan ephemeral play guardrails', () => {
  it('clears stale entries, breadcrumbs, cache flags, and timers in handleSwitchSource', () => {
    const filePath = path.join(ROOT, 'pages', 'FileManagerPage.vue')
    const src = fs.readFileSync(filePath, 'utf-8')
    const fnMatch = src.match(/function handleSwitchSource\([\s\S]*?\n\}/)
    expect(fnMatch, 'handleSwitchSource should exist').toBeTruthy()
    const body = fnMatch![0]
    expect(body).toContain('stopWriteWatch()')
    expect(body).toContain('entries.value = []')
    expect(body).toContain('breadcrumbs.value = [')
    expect(body).toContain('fromCache.value = false')
    expect(body).toContain('cachedAt.value = null')
    expect(body).toContain('cacheAgeSeconds.value = null')
    expect(body).toContain('cacheStale.value = false')
    expect(body).toContain('activeWrites.value = []')
  })

  it('keeps 123pan 50006 self-heal automatic without exposing technical jargon cards in Dl302QuarkPanel', () => {
    const panelSrc = fs.readFileSync(
      path.join(ROOT, 'components', 'business', 'settings', 'dl302', 'Dl302QuarkPanel.vue'),
      'utf-8',
    )
    expect(panelSrc).toContain('PAN123_TRANSPORT_OPTIONS')
    expect(panelSrc).not.toContain('123 播放防 50006 临时副本策略')
    expect(panelSrc).not.toContain('始终使用临时副本')
  })
})
