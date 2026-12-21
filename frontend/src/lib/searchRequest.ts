import { onBeforeUnmount } from 'vue'

export function isSearchCanceled(error: unknown, signal?: { aborted?: boolean }) {
  const err = error as { code?: string; name?: string } | null
  return Boolean(signal?.aborted || err?.code === 'ERR_CANCELED' ||
    err?.name === 'AbortError' || err?.name === 'CanceledError')
}

/** Independent lifetimes for keyword search, health checks and source changes. */
export function useSearchRequest(reset: () => void) {
  let reqSeq = 0
  let controller: AbortController | undefined
  let disposed = false

  function cancel() {
    ++reqSeq
    controller?.abort()
    controller = undefined
    reset()
  }

  function start() {
    cancel()
    const mySeq = reqSeq
    controller = new AbortController()
    const signal = controller.signal
    if (disposed) controller.abort()
    const current = () => mySeq === reqSeq && !signal.aborted
    return { signal, current, ignore: (err: unknown) => !current() || isSearchCanceled(err, signal) }
  }

  if (typeof window !== 'undefined') window.addEventListener('pagehide', cancel)
  onBeforeUnmount(() => {
    disposed = true
    if (typeof window !== 'undefined') window.removeEventListener('pagehide', cancel)
    cancel()
  })
  return { start, cancel }
}
