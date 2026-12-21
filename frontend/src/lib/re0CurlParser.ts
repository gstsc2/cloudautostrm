export interface Re0CurlFields {
  cookie?: string
  nextAction?: string
  baseUrl?: string
  apiKey?: string
}

const curlStart = /^curl(?:\.exe)?(?:\s|$)/i
const webRequest = /^[ \t]*Invoke-WebRequest\b/im

export function isRe0Curl(input: string): boolean {
  const text = input.trimStart()
  return curlStart.test(text) || webRequest.test(text)
}

function setOrigin(fields: Re0CurlFields, value: string) {
  if (!/^https?:\/\//i.test(value) || fields.baseUrl) return
  try {
    fields.baseUrl = new URL(value).origin
  } catch {
    // 地址不完整时仍可识别请求头。
  }
}

function setHeader(fields: Re0CurlFields, name: string, raw: string) {
  const value = raw.trim()
  if (!value || /[\r\n]/.test(value)) return
  switch (name.trim().toLowerCase()) {
    case 'cookie':
      fields.cookie = value
      break
    case 'next-action':
      fields.nextAction = value
      break
    case 'x-api-key':
      fields.apiKey = value
      break
    case 'authorization': {
      const bearer = /^Bearer\s+(\S+)$/i.exec(value)
      if (bearer) fields.apiKey ??= bearer[1]
      break
    }
  }
}

// 只拆分浏览器复制的参数，不执行命令，也不展开变量。
function curlArgs(text: string): string[] {
  if (/\^"/.test(text)) text = text.replace(/\^([\\"^&|<>%()])/g, '$1')
  const args: string[] = []
  let quote = ''
  let arg = ''
  for (let i = 0; i < text.length; i++) {
    const char = text[i]
    if (char === quote) {
      quote = ''
    } else if (char === '\\' && quote !== "'" && /["'\\\s]/.test(text[i + 1])) {
      arg += text[++i]
    } else if (quote) {
      arg += char
    } else if (char === '"' || char === "'") {
      quote = char
    } else if (char === '$' && text[i + 1] === "'") {
      // Bash 的 $'…' 引号。
      continue
    } else if (/\s/.test(char) || char === '^') {
      if (arg) args.push(arg)
      arg = ''
    } else {
      arg += char
    }
  }
  if (quote) return []
  if (arg) args.push(arg)
  return args
}

function parseWebRequest(text: string, start: number): Re0CurlFields {
  const fields: Re0CurlFields = {}
  const request = text.slice(start)
  const uri = /(?:-Uri|Invoke-WebRequest)\s+["']?(https?:\/\/[^\s"']+)/i.exec(request)
  if (uri) setOrigin(fields, uri[1])

  // 浏览器导出的 PowerShell 脚本通常把 Cookie 放在请求前的会话里。
  const cookies = text.slice(0, start).matchAll(/System\.Net\.Cookie\(\s*["']([^"']+)["']\s*,\s*["']([^"']*)["']/gi)
  const pairs = Array.from(cookies, match => `${match[1]}=${match[2]}`)
  if (pairs.length) setHeader(fields, 'cookie', pairs.join('; '))

  const headers = /-Headers\s+@\{([\s\S]*?)\}/i.exec(request)?.[1] ?? ''
  const entries = /(?:^|[;\r\n])\s*["']?([\w-]+)["']?\s*=\s*(?:"((?:`.|[^`"])*)"|'([^']*)')/g
  for (const match of headers.matchAll(entries)) {
    setHeader(fields, match[1], (match[2] ?? match[3]).replace(/`"/g, '"'))
  }
  return fields
}

export function parseRe0Curl(input: string): Re0CurlFields {
  const text = input.trim().replace(/[\\^`]\r?\n/g, ' ')
  // 一次只接收一条请求，避免把不同站点的地址和登录信息混在一起。
  const commands = text.match(/(?:^|[\r\n;&|])[ \t]*(?:curl(?:\.exe)?|Invoke-WebRequest)\s/gi)
  if (commands && commands.length > 1) return {}
  if (!curlStart.test(text)) {
    const start = text.search(webRequest)
    return start < 0 ? {} : parseWebRequest(text, start)
  }

  const fields: Re0CurlFields = {}
  const args = curlArgs(text)
  for (let i = 1; i < args.length; i++) {
    const arg = args[i]
    if (arg === '-H' || arg === '--header') {
      const header = args[++i] ?? ''
      const colon = header.indexOf(':')
      if (colon > 0) setHeader(fields, header.slice(0, colon), header.slice(colon + 1))
    } else if (arg === '-b' || arg === '--cookie') {
      const cookie = args[++i] ?? ''
      if (cookie.includes('=')) setHeader(fields, 'cookie', cookie)
    } else if (arg === '-d' || arg.startsWith('--data') || arg === '--referer' || arg === '-e') {
      i++
    } else {
      setOrigin(fields, arg)
    }
  }
  return fields
}
