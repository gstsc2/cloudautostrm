export function validateStrmOrigin(value: string) {
  const raw = value.trim()
  if (!raw) return { error: '', warning: '' }
  if (!/^https?:\/\//i.test(raw)) {
    return { error: '前缀必须以 http:// 或 https:// 开头', warning: '' }
  }
  // URL 会折叠相对路径，也会把空的 ? 和 # 解析成空字符串。
  if (!/^https?:\/\/[^/?#@\\\s]+\/?$/i.test(raw)) {
    return { error: '前缀仅支持协议、域名/IP 与端口，不能包含用户信息、子路径、查询参数或片段', warning: '' }
  }
  try {
    const parsed = new URL(raw)
    if (parsed.port === '5226') {
      return {
        error: '',
        warning: '检测到端口 5226（常用于反代端口）；若直连 302 播放，请确认实际端口（常见 5115 / 9000 / 5116）。',
      }
    }
  } catch {
    return { error: '请输入合法的 URL（如 http://192.168.1.10:5115 或 https://media.example.com）', warning: '' }
  }
  return { error: '', warning: '' }
}
