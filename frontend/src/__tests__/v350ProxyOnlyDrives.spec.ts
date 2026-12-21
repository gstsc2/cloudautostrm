import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { createSSRApp, h } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { describe, expect, it } from 'vitest'
import DeploymentStep from '@/components/business/settings/dl302/Dl302DeploymentStep.vue'
import type { RoutingDeployment, RoutingWorkbenchV2 } from '@/types/dl302'

async function render(environment: string, accounts: string[], enabled: string[]) {
  const deployment = {
    environment, proxy: { enabled_drives: enabled, max_streams: 2, max_mbps: 10 },
  } as RoutingDeployment
  const state = {
    policy_v2: { deployment, account_topology: accounts.map(drive_type => ({ drive_type })) },
    provider_capabilities: { baidu: {}, xunlei: {}, '115': {} },
    proxy_detection: { requires_confirmation: false },
    go_snapshot_synced: true, saved_revision: 1, applied_go_revision: 1,
  } as unknown as RoutingWorkbenchV2
  return renderToString(createSSRApp({
    render: () => h(DeploymentStep, { modelValue: deployment, state, trusted: [] }),
  }))
}

describe('server proxy playback', () => {
  it.each(['xunlei', 'baidu'])('explains bandwidth only when %s is enabled', async drive => {
    for (const env of ['home_nas', 'cloud_vps_proxy']) {
      const before = await render(env, [drive], ['115'])
      expect(before).toContain(`proxy-drive-${drive}`)
      expect(before).not.toContain('每路持续占用上行带宽')
      const after = await render(env, [drive], [drive])
      expect(after).toContain('每路持续占用上行带宽')
      expect(after).not.toContain('当前模式下迅雷/百度无法播放')
    }
  })

  it('warns in pure redirect mode only for configured accounts', async () => {
    for (const drive of ['xunlei', 'baidu']) {
      const html = await render('cloud_vps', [drive], [])
      expect(html).toContain('当前模式下迅雷/百度无法播放')
      expect(html).not.toContain('proxy-drive-')
    }
    expect(await render('cloud_vps', ['115'], [])).not.toContain('迅雷/百度')
  })

  it('offers both routes without changing the initial STRM selection', () => {
    const src = readFileSync(resolve('src/components/business/settings/dl302/useDl302State.ts'), 'utf8')
    for (const drive of ['xunlei', 'baidu']) {
      expect(src).toContain(`driveType: '${drive}', route: '/dl2/${drive}', mode: '服务器中转'`)
    }
    const fallback = src.match(/form\.dl2_strm_drives = Array\.isArray[\s\S]*?: \[([^\]]+)\]/)?.[1]
    expect(fallback?.match(/\w+/g)).toEqual(['cloud189', '115', 'cloud139', '123pan', 'aliyun', 'quark', 'uc', 'guangya'])
  })
})
