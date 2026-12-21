import { describe, expect, it, vi } from 'vitest'
import { isDynamicImportError, normalizeSameOriginPath, trySingleChunkReload } from '@/utils/chunkReload'

function makeMemoryStorage(): Storage {
  const map = new Map<string, string>()
  return {
    get length() {
      return map.size
    },
    clear: () => map.clear(),
    getItem: (k: string) => map.get(k) ?? null,
    key: (i: number) => Array.from(map.keys())[i] ?? null,
    removeItem: (k: string) => {
      map.delete(k)
    },
    setItem: (k: string, v: string) => {
      map.set(k, v)
    },
  }
}

describe('chunkReload guard', () => {
  it('detects dynamic import errors', () => {
    expect(isDynamicImportError(new Error('Failed to fetch dynamically imported module: /assets/DrivesPage.js'))).toBe(true)
    expect(isDynamicImportError(new Error('Normal app error'))).toBe(false)
  })

  it('reloads once and suppresses repeated reloads within 60s cooldown', () => {
    const storage = makeMemoryStorage()
    const nav = vi.fn()
    expect(trySingleChunkReload('/drives', { now: 1_000, storage, navigate: nav })).toBe(true)
    expect(trySingleChunkReload('/drives', { now: 2_000, storage, navigate: nav })).toBe(false)
    expect(trySingleChunkReload('/tasks', { now: 59_000, storage, navigate: nav })).toBe(false)
    expect(nav).toHaveBeenCalledTimes(1)
    expect(nav).toHaveBeenCalledWith('/drives')

    expect(trySingleChunkReload('/tasks', { now: 62_000, storage, navigate: nav })).toBe(true)
    expect(nav).toHaveBeenCalledTimes(2)
    expect(nav).toHaveBeenLastCalledWith('/tasks')
  })

  it('fails closed without reloading when sessionStorage throws', () => {
    const broken = {
      getItem: () => {
        throw new Error('SecurityError')
      },
      setItem: () => {
        throw new Error('SecurityError')
      },
    } as unknown as Storage
    const nav = vi.fn()
    expect(trySingleChunkReload('/drives', { now: 1_000, storage: broken, navigate: nav })).toBe(false)
    expect(nav).not.toHaveBeenCalled()
  })

  it('fails closed when window.sessionStorage getter itself throws SecurityError', () => {
    const nav = vi.fn()
    const fakeWindow = {
      location: { pathname: '/drives', search: '', hash: '', assign: nav },
    }
    Object.defineProperty(fakeWindow, 'sessionStorage', {
      configurable: true,
      get() {
        throw new Error('SecurityError')
      },
    })
    vi.stubGlobal('window', fakeWindow)
    try {
      expect(trySingleChunkReload('/drives', { now: 1_000, navigate: nav })).toBe(false)
      expect(nav).not.toHaveBeenCalled()
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('blocks external or protocol-relative redirects', () => {
    expect(normalizeSameOriginPath('//evil.example/phish', '/drives')).toBe('/drives')
    expect(normalizeSameOriginPath('https://evil.example/phish', '/tasks')).toBe('/tasks')
    expect(normalizeSameOriginPath('/\\evil.example', '/')).toBe('/')
    expect(normalizeSameOriginPath('/drives?tab=1', '/')).toBe('/drives?tab=1')
  })
})
