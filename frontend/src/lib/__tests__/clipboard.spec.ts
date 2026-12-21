import { afterEach, describe, expect, it, vi } from 'vitest'
import { copyToClipboard } from '@/lib/clipboard'

describe('copyToClipboard (v3.2.0 WP-3 LAN HTTP fallback)', () => {
  const origNav = (globalThis as any).navigator
  const origDoc = (globalThis as any).document

  afterEach(() => {
    if (origNav === undefined) delete (globalThis as any).navigator
    else Object.defineProperty(globalThis, 'navigator', { value: origNav, configurable: true })
    if (origDoc === undefined) delete (globalThis as any).document
    else (globalThis as any).document = origDoc
    vi.restoreAllMocks()
  })

  it('uses navigator.clipboard.writeText when available', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(globalThis, 'navigator', {
      value: { clipboard: { writeText } },
      configurable: true,
    })
    const ok = await copyToClipboard('http://192.168.1.50:5115/dav/')
    expect(ok).toBe(true)
    expect(writeText).toHaveBeenCalledWith('http://192.168.1.50:5115/dav/')
  })

  it('falls back to textarea + execCommand(copy) on LAN HTTP without clipboard API', async () => {
    Object.defineProperty(globalThis, 'navigator', {
      value: {},
      configurable: true,
    })
    const fakeTextarea: any = {
      value: '',
      style: {},
      parentNode: null,
      setAttribute: vi.fn(),
      focus: vi.fn(),
      select: vi.fn(),
      setSelectionRange: vi.fn(),
    }
    const appendChild = vi.fn((el: any) => {
      el.parentNode = { removeChild }
    })
    const removeChild = vi.fn()
    const execCommand = vi.fn().mockReturnValue(true)
    ;(globalThis as any).document = {
      createElement: vi.fn(() => fakeTextarea),
      body: { appendChild },
      execCommand,
    }

    const ok = await copyToClipboard('emby_secret_token_123')
    expect(ok).toBe(true)
    expect(fakeTextarea.value).toBe('emby_secret_token_123')
    expect(execCommand).toHaveBeenCalledWith('copy')
    expect(removeChild).toHaveBeenCalledWith(fakeTextarea)
  })

  it('局域网复制授权链接时只写入剪贴板，复制结束后移除监听', async () => {
    Object.defineProperty(globalThis, 'navigator', { value: {}, configurable: true })
    const doc = new EventTarget()
    const setData = vi.fn()
    const copy = () => doc.dispatchEvent(Object.assign(new Event('copy'), { clipboardData: { setData } }))
    ;(globalThis as any).document = Object.assign(doc, { execCommand: vi.fn(copy) })
    expect(await copyToClipboard('private-link', { sensitive: true })).toBe(true)
    expect(document.execCommand).toHaveBeenCalledWith('copy')
    copy()
    expect(setData).toHaveBeenCalledExactlyOnceWith('text/plain', 'private-link')
  })

  it('falls back when navigator.clipboard.writeText rejects', async () => {
    const writeText = vi.fn().mockRejectedValue(new Error('NotAllowedError'))
    Object.defineProperty(globalThis, 'navigator', {
      value: { clipboard: { writeText } },
      configurable: true,
    })
    const fakeTextarea: any = {
      value: '',
      style: {},
      parentNode: null,
      setAttribute: vi.fn(),
      focus: vi.fn(),
      select: vi.fn(),
      setSelectionRange: vi.fn(),
    }
    const removeChild = vi.fn()
    ;(globalThis as any).document = {
      createElement: vi.fn(() => fakeTextarea),
      body: {
        appendChild: vi.fn((el: any) => {
          el.parentNode = { removeChild }
        }),
      },
      execCommand: vi.fn().mockReturnValue(true),
    }

    const ok = await copyToClipboard('fallback-text')
    expect(ok).toBe(true)
    expect(writeText).toHaveBeenCalledOnce()
  })
})
