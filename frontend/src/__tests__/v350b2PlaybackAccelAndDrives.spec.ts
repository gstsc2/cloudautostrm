import { createSSRApp, h, reactive, ref, type SetupContext } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { describe, expect, it, vi } from 'vitest'
import { DRIVE_UI_META } from '@/components/business/drive/driveUiMeta'
import Panel from '@/components/business/settings/dl302/Dl302RoutingPanel.vue'

const native = ['cloud189', '115', 'cloud139', '123pan', 'aliyun', 'quark', 'uc', 'guangya']
const optional = ['xunlei', 'baidu']
const form = reactive({ dl2_strm_drives: [] as string[], dl2_url_token: '' })
const save = vi.fn()
const toggle = vi.fn()
const switches = new Map<string, Record<string, unknown>>()
let restore: () => Promise<void>

vi.mock('@/components/business/settings/dl302/useDl302State', () => ({
  useDl302Context: () => ({
    props: { mode: 'full' }, canWrite: ref(true), configLoaded: ref(true), savingDl302: ref(false),
    form, saveDl302: save, toggleDl2StrmDrive: toggle, accelForm: {}, firstPlayForm: {},
    accelLoaded: ref(true), firstPlayLoaded: ref(true),
    DL2_DRIVE_OPTIONS: [...native, ...optional].map(driveType => ({ driveType, label: driveType, mode: '中转' })),
  }),
}))
vi.mock('@/composables/useDriveTopologyMode', () => ({
  useDriveTopologyMode: () => ({ enabledDriveTypes: ref([...native, ...optional]) }),
}))
vi.mock('@/composables/useUiPreferences', () => ({ useUiPreferences: () => ({ prefs: {} }) }))
vi.mock('@/components/business/playback/Dl2PlaybackProbeCard.vue', () => ({ default: () => null }))
vi.mock('@/components/business/settings/dl302/Dl302BasicDeploymentCard.vue', () => ({ default: () => null }))
vi.mock('@/components/ui/button', () => ({
  Button: (_: unknown, { attrs, slots }: SetupContext) => {
    const content = slots.default?.()
    if (content?.some(node => String(node.children).includes('一键恢复'))) {
      restore = attrs.onClick as typeof restore
    }
    return h('button', content)
  },
}))
vi.mock('@/components/ui/toggle-switch', () => ({
  ToggleSwitch: (_: unknown, { attrs }: SetupContext) => {
    if (attrs['aria-label']) switches.set(String(attrs['aria-label']), attrs)
    return null
  },
}))

async function render(drives: string[]) {
  form.dl2_strm_drives = drives
  switches.clear()
  vi.clearAllMocks()
  return renderToString(createSSRApp(Panel))
}

describe('playback acceleration and drive selection', () => {
  it('keeps the default eight separate from proxy opt-ins', async () => {
    const html = await render([...native])
    expect(html).not.toContain('legacy-partial-dl2-drives-banner')
    expect(html).toContain('默认支持 8 个网盘，可直连播放或由本机中转')
    expect(html).toContain('10 个已启用网盘')
    expect(html).toContain('迅雷和百度网盘（仅支持本机中转，会占用上传带宽）')
    expect(html).toContain('分流与风控 → 中转与反向代理')
    expect(html).toContain('按网盘、文件和版本')
    expect(html).toContain('适用于夸克、UC、光鸭、迅雷、百度和 123 云盘的中转播放。直连网盘时不使用片头缓存')
    expect(html).toContain('文件大小变化时仍可复用相同的片头。空间不足时先清理最久没用的缓存')
    expect(html).toContain('优先复用已保存的影片参数；未命中时由后台逐个通知 Emby / Jellyfin 提前读取画质和音轨信息')
    expect(html).not.toMatch(/下集预取|\u6c38\u4e45|\u514d\u8d39|\u5907\u80ce/)
  })

  it.each([[], ['xunlei'], ['baidu'], optional].map(enabled => ({ enabled })))(
    'restores missing native drives while preserving $enabled', async ({ enabled }) => {
      const html = await render([...native.slice(1), ...enabled])
      expect(html).toContain('legacy-partial-dl2-drives-banner')
      expect(restore).toBeTypeOf('function')
      await restore()
      expect(form.dl2_strm_drives).toEqual([...native, ...enabled])
      expect(save).toHaveBeenCalledOnce()
    },
  )

  it.each([['xunlei', '迅雷网盘'], ['baidu', '百度网盘']])('binds %s independently', async (drive, label) => {
    expect(DRIVE_UI_META[drive].capabilities).toEqual(['转存', '流式播放', 'STRM', '同步'])
    for (const checked of [false, true]) {
      await render(checked ? [...native, drive] : [...native])
      const attrs = switches.get(label)!
      expect(attrs.modelValue ?? attrs['model-value']).toBe(checked)
      expect(attrs.disabled).toBe(false)
      const update = attrs['onUpdate:modelValue'] as (value: boolean) => void
      update(!checked)
      expect(toggle).toHaveBeenCalledWith(drive)
    }
  })
})
