import { afterEach, expect, it, vi } from 'vitest'
import { nextTick } from 'vue'
import { renderer, root } from '../dl302/__tests__/workbenchHost'
import DriveAccountAuthDialog from '../DriveAccountAuthDialog.vue'
import { pollDriveAccountQrcodeAuth, startDriveAccountQrcodeAuth } from '@/api/extensions'

vi.mock('@/components/ui/BaseModal.vue', () => ({
  default: { inheritAttrs: false, setup: (_, { slots }) => () => slots.default() },
}))
vi.mock('@/api/extensions', () => ({
  startDriveAccountQrcodeAuth: vi.fn(),
  pollDriveAccountQrcodeAuth: vi.fn(),
}))
const success = vi.hoisted(() => vi.fn())
vi.mock('@/composables/useToast', () => ({ useToast: () => ({ toast: { success, error: vi.fn() } }) }))

let app: ReturnType<typeof renderer.createApp>
const button = (label: string) => root.all().find(n => n.tag === 'button' && n.content.trim() === label)!

afterEach(() => {
  app?.unmount()
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.resetAllMocks()
})

it.each([
  { reason: '倒计时结束', payload: { expires_in: 1 } },
  { reason: '二维码已过期', payload: { status: 'EXPIRED' } },
  { reason: '扫码已取消', payload: { status: 'CANCELED' } },
  { reason: '登录已失效', payload: { message: '扫码会话已失效，请重新生成二维码' } },
  { reason: '缺少扫码记录', payload: {}, sessionId: '' },
])('$reason 后，点击刷新二维码会换新码并继续检查扫码结果', async ({ payload, sessionId = 'old' }) => {
  vi.useFakeTimers()
  vi.stubGlobal('window', globalThis)
  vi.mocked(startDriveAccountQrcodeAuth).mockResolvedValue({
    session_id: 'new', payload: { expires_in: 60, qrcode_image: 'https://example.com/new.png' },
  })
  vi.mocked(pollDriveAccountQrcodeAuth).mockResolvedValue({ confirmed: false, status: 'WAITING' })
  app = renderer.createApp(DriveAccountAuthDialog, {
    open: true, accountId: 7, driveType: '115',
    initialChallenge: { method: 'qrcode', session_id: sessionId, drive_type: '115', payload },
  })
  app.mount(root)
  await vi.advanceTimersByTimeAsync(2000)
  expect(pollDriveAccountQrcodeAuth).not.toHaveBeenCalled()
  const refresh = button('刷新二维码')
  expect(refresh.props.disabled).toBeFalsy()
  await refresh.props.onClick()
  await nextTick()
  expect(startDriveAccountQrcodeAuth).toHaveBeenCalledExactlyOnceWith(7, { client_type: 'web' })
  expect(success).toHaveBeenCalledWith('已获取新二维码，请使用 App 扫码')
  expect(root.content).toContain('剩余 01:00')
  expect(root.all().find(n => n.tag === 'img')?.props.src).toBe('https://example.com/new.png')
  await vi.advanceTimersByTimeAsync(2000)
  expect(root.content).toContain('剩余 00:58')
  expect(pollDriveAccountQrcodeAuth).toHaveBeenCalledExactlyOnceWith('new', { wait: 0 })
  await button('刷新状态').props.onClick()
  expect(pollDriveAccountQrcodeAuth).toHaveBeenCalledTimes(2)
  expect(startDriveAccountQrcodeAuth).toHaveBeenCalledTimes(1)
})
