const CHUNK_RELOAD_KEY = 'cloudautostrm:chunk-reload-guard'
const CHUNK_RELOAD_COOLDOWN_MS = 60_000

export function isDynamicImportError(err: unknown): boolean {
  const msg = String((err as { message?: unknown } | null)?.message || err || '')
  return (
    msg.includes('Failed to fetch dynamically imported module') ||
    msg.includes('Importing a module script failed') ||
    msg.includes('error loading dynamically imported module') ||
    msg.includes('Loading chunk') ||
    msg.includes('ChunkLoadError')
  )
}

export function normalizeSameOriginPath(targetPath: string | undefined, fallbackPath: string): string {
  const candidate = (targetPath || '').trim()
  if (candidate.startsWith('/') && !candidate.startsWith('//') && !candidate.includes('\\')) {
    return candidate
  }
  if (fallbackPath.startsWith('/') && !fallbackPath.startsWith('//') && !fallbackPath.includes('\\')) {
    return fallbackPath
  }
  return '/'
}

export function trySingleChunkReload(
  targetPath?: string,
  opts?: { now?: number; storage?: Storage; navigate?: (dest: string) => void; currentPath?: string },
): boolean {
  if (typeof window === 'undefined' && !opts?.storage) return false
  const now = opts?.now ?? Date.now()
  const fallback =
    opts?.currentPath ??
    (typeof window !== 'undefined'
      ? `${window.location.pathname}${window.location.search}${window.location.hash}`
      : '/')
  const dest = normalizeSameOriginPath(targetPath, fallback)

  // Fail closed when sessionStorage getter or methods throw so persistent chunk errors never loop.
  try {
    const storage = opts?.storage ?? window.sessionStorage
    if (!storage) return false
    const raw = storage.getItem(CHUNK_RELOAD_KEY)
    if (raw) {
      const parsed = JSON.parse(raw) as { dest?: string; ts?: number }
      if (parsed && typeof parsed.ts === 'number' && now - parsed.ts < CHUNK_RELOAD_COOLDOWN_MS) {
        return false
      }
    }
    storage.setItem(CHUNK_RELOAD_KEY, JSON.stringify({ dest, ts: now }))
  } catch {
    return false
  }

  const navigate = opts?.navigate ?? ((u: string) => window.location.assign(u))
  navigate(dest)
  return true
}
