import fs from 'node:fs'
import path from 'node:path'
import { describe, expect, it } from 'vitest'
import {
  computeEffectiveDriveOrderPills,
  extractShareUrlFromPastedText,
  mergeShareurlPasscode,
  stripShareurlSubdir,
} from '../createTask/createTaskHelpers'
import { detectDriveTypeByUrl } from '@/utils/driveType'
import { isCloud139HashShareurl } from '@/utils/shareUrl'

describe('v3.3.1 WP-D CreateTaskSheet & SourceModeAndQualitySection contracts', () => {
  it('computes effective drive order pills with 115 magnet immediately after 115 share (ROI-1 / INV-54)', () => {
    const accounts = [
      { id: 3, name: '夸克主号', drive_type: 'quark', enabled: true, priority: 20, is_default: false },
      { id: 1, name: '115主号', drive_type: '115', enabled: true, priority: 10, is_default: true },
      { id: 2, name: '子播115', drive_type: '115', enabled: true, priority: 1, is_default: true, account_role: 'sub_player' },
      { id: 4, name: '停用天翼', drive_type: 'cloud189', enabled: false, priority: 5, is_default: false },
      { id: 5, name: '百度号', drive_type: 'baidu', enabled: true, priority: 30, is_default: false },
    ]

    const withMagnet = computeEffectiveDriveOrderPills(accounts, true)
    expect(withMagnet.map((p) => p.label)).toEqual(['115 分享', '115 磁力离线', '夸克', '百度网盘'])
    expect(withMagnet[0]?.accountName).toBe('115主号')

    const withoutMagnet = computeEffectiveDriveOrderPills(accounts, false)
    expect(withoutMagnet.map((p) => p.label)).toEqual(['115 分享', '夸克', '百度网盘'])
  })

  it('places SourceModeAndQualitySection between TMDB and Naming with auto/manual modes and self-service backups', () => {
    const sheetSrc = fs.readFileSync(path.resolve(__dirname, '../CreateTaskSheet.vue'), 'utf8')
    const tmdbSrc = fs.readFileSync(path.resolve(__dirname, '../createTask/TmdbAndNamingSection.vue'), 'utf8')
    const modeSrc = fs.readFileSync(path.resolve(__dirname, '../createTask/SourceModeAndQualitySection.vue'), 'utf8')
    const shareSrc = fs.readFileSync(path.resolve(__dirname, '../createTask/ShareAndAccountSection.vue'), 'utf8')
    const formSrc = fs.readFileSync(path.resolve(__dirname, '../createTask/useCreateTaskForm.ts'), 'utf8')
    const cardSrc = fs.readFileSync(path.resolve(__dirname, '../TaskCard.vue'), 'utf8')

    expect(sheetSrc.indexOf('<TmdbAndNamingSection />')).toBeLessThan(sheetSrc.indexOf('<ShareAndAccountSection />'))
    expect(tmdbSrc.indexOf('作品信息与 TMDB 关联')).toBeLessThan(tmdbSrc.indexOf('<SourceModeAndQualitySection />'))
    expect(tmdbSrc.indexOf('<SourceModeAndQualitySection />')).toBeLessThan(tmdbSrc.indexOf('命名与识别'))

    expect(modeSrc).toContain('搜源方式与画质策略')
    expect(modeSrc).toContain('全自动托管')
    expect(modeSrc).toContain('自定义链接（按序转存）')
    expect(modeSrc).toContain('根据缺集和画质要求自动查找资源，无需填写链接')
    expect(modeSrc).toContain('使用 115 离线下载')
    expect(modeSrc).toContain('检测全部状态')
    expect(modeSrc).toContain('addBackupFromInput')
    expect(shareSrc).toContain('账号选择与保存路径')

    expect(formSrc).toContain("dynamic_search_each_run: sourceMode.value === 'auto'")
    expect(formSrc).toContain('magnet_fallback_enabled: Boolean(state.magnet_fallback_enabled)')
    expect(formSrc).toContain('switchSourceMode')

    expect(cardSrc).toContain('全自动无主链追更')
    expect(cardSrc).not.toContain('v-if="!isZeroLinkPending"')

    for (const src of [sheetSrc, tmdbSrc, modeSrc, shareSrc, cardSrc]) {
      expect(src).not.toContain('\u6c38\u4e45')
      expect(src).not.toContain('\u514d\u8d39')
      expect(src).not.toContain('\u5907\u80ce')
    }
  })

  it('extracts clean share URLs + passcodes from full copy-paste text and preserves 189/139 hash routes', () => {
    expect(
      extractShareUrlFromPastedText('我用夸克网盘分享了「庆余年」，链接：https://pan.quark.cn/s/abc123456789 提取码：abcd'),
    ).toBe('https://pan.quark.cn/s/abc123456789?pwd=abcd')

    expect(
      extractShareUrlFromPastedText('https://www.123865.com/s/Oqtgvd-Q543h 提取码:JZMM'),
    ).toBe('https://www.123865.com/s/Oqtgvd-Q543h?pwd=JZMM')

    // Cloud189 ?code= is share_code, MUST NOT be overwritten by mergeShareurlPasscode
    expect(
      mergeShareurlPasscode('https://cloud.189.cn/web/share?code=v6N7BjmuymQb', '4ab1'),
    ).toBe('https://cloud.189.cn/web/share?code=v6N7BjmuymQb&pwd=4ab1')

    // Preserve #/s/ and #/w/i/ hash routes when stripping fid
    expect(
      stripShareurlSubdir('https://h5.cloud.189.cn/share.html#/s/RzUNre7nq2Uf?fid=999'),
    ).toBe('https://h5.cloud.189.cn/share.html#/s/RzUNre7nq2Uf')
    expect(
      stripShareurlSubdir('https://yun.139.com/shareweb/#/w/i/035Cgf2N6FFR6?fid=888'),
    ).toBe('https://yun.139.com/shareweb/#/w/i/035Cgf2N6FFR6')
    expect(isCloud139HashShareurl('https://h5.cloud.189.cn/share.html#/s/RzUNre7nq2Uf')).toBe(true)

    expect(detectDriveTypeByUrl('https://1845263.share.123865.com/123pan/Oqtgvd-Q543h')).toBe('123pan')
    expect(detectDriveTypeByUrl('https://www.alipan.cn/s/abc_123-xyz')).toBe('aliyun')
    expect(detectDriveTypeByUrl('https://v.anxia.com/s/sw3abcd1234')).toBe('115')
  })
})
