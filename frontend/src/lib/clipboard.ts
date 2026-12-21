/**
 * 统一剪贴板复制工具（兼容 HTTPS Clipboard API 与局域网非 HTTPS HTTP 回退）。
 *
 * 在 NAS 局域网（如 http://192.168.x.x:5116）中 `navigator.clipboard` 通常未定义或
 * 因非安全上下文抛异常，因此自动回退到离屏 `<textarea>` + `document.execCommand('copy')`。
 */
export async function copyToClipboard(text: string, options: { sensitive?: boolean } = {}): Promise<boolean> {
  const value = String(text ?? '')
  if (!value) return false

  if (typeof navigator !== 'undefined' && navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
    try {
      await navigator.clipboard.writeText(value)
      return true
    } catch {
      // 非 HTTPS / 权限受限环境下自动降级到 execCommand 回退
    }
  }

  if (typeof document === 'undefined') return false
  // Write sensitive values directly to the copy event, never to a DOM element.
  if (options.sensitive) {
    let copied = false
    const onCopy = (event: ClipboardEvent) => {
      event.preventDefault()
      if (!event.clipboardData) return
      event.clipboardData.setData('text/plain', value)
      copied = true
    }
    document.addEventListener('copy', onCopy, { capture: true, once: true })
    try {
      return document.execCommand('copy') && copied
    } catch {
      return false
    } finally {
      document.removeEventListener('copy', onCopy, { capture: true })
    }
  }
  let textarea: HTMLTextAreaElement | null = null
  try {
    textarea = document.createElement('textarea')
    textarea.value = value
    textarea.setAttribute('readonly', '')
    textarea.style.position = 'fixed'
    textarea.style.top = '-9999px'
    textarea.style.left = '-9999px'
    textarea.style.opacity = '0'
    textarea.style.pointerEvents = 'none'
    document.body.appendChild(textarea)
    textarea.focus()
    textarea.select()
    textarea.setSelectionRange(0, value.length)
    const ok = typeof document.execCommand === 'function' ? document.execCommand('copy') : false
    return Boolean(ok)
  } catch {
    return false
  } finally {
    if (textarea && textarea.parentNode) {
      textarea.parentNode.removeChild(textarea)
    }
  }
}

export const copyText = copyToClipboard
