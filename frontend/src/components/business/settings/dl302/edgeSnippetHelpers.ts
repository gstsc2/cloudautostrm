/**
 * EDGE-INV-1：strmedge 边缘节点一键开箱脚本生成与防呆校验纯函数（100% Shell/YAML 安全转义 + 回环拦截）。
 */

export type StrmEdgeSnippetKind = 'compose' | 'docker' | 'binary'

const ADMIN_TOKEN_PLACEHOLDER = '请改成你自己的16位强密码'

export interface StrmEdgeSnippetOptions {
  kind: StrmEdgeSnippetKind
  pairingToken: string
  nodeName: string
  image: string
  proxyPort: number
  adminPort: number
  edgeHost: string
  edgeScheme?: 'http' | 'https'
}

export interface EdgeWebhookBuildResult {
  webhookUrl: string
  adminUrl: string
  error: string | null
}

/** 剥离控制字符（NUL/CR/LF），再做严格 POSIX 单引号转义，杜绝命令注入或脚本折行破坏。 */
export function shellQuote(val: string): string {
  const sanitized = String(val ?? '').replace(/[\r\n\0]/g, '')
  return `'${sanitized.replace(/'/g, `'\\''`)}'`
}

/** 剥离控制字符并生成双引号 JSON/YAML 安全标量。 */
export function yamlDoubleQuote(val: string): string {
  const sanitized = String(val ?? '').replace(/[\r\n\0]/g, '')
  return JSON.stringify(sanitized)
}

/** 判断主机名或 URL 是否指向本机回环（127.0.0.0/8、localhost、::1、0.0.0.0）。 */
export function isLoopbackHostOrUrl(raw: string): boolean {
  const text = String(raw || '').trim().toLowerCase()
  if (!text) return false
  if (text === '::1' || text === '[::1]') return true
  let host = text
  try {
    const hasScheme = text.includes('://')
    const urlInput = hasScheme ? text : text.includes(':') && !text.startsWith('[') && (text.match(/:/g) || []).length > 1 ? `http://[${text}]` : `http://${text}`
    const parsed = new URL(urlInput)
    host = parsed.hostname.toLowerCase()
  } catch {
    host = text.replace(/^\[|\]$/g, '').split('/')[0]
    if ((host.match(/:/g) || []).length === 1) {
      host = host.split(':')[0]
    }
  }
  host = host.replace(/^\[|\]$/g, '')
  if (!host) return false
  if (host === 'localhost' || host.endsWith('.localhost') || host === '::1' || host === '0.0.0.0') {
    return true
  }
  if (/^127\.\d{1,3}\.\d{1,3}\.\d{1,3}$/.test(host)) {
    return true
  }
  return false
}

export function clampPort(raw: number, fallback: number): number {
  const n = Math.floor(Number(raw))
  if (!Number.isFinite(n) || n < 1 || n > 65535) return fallback
  return n
}

/**
 * 依据边缘机可达主机/IP 与管理端口（默认 8098）构建真实 strmedge 失效 Webhook 与管理基址。
 * 严格使用 `${scheme}://${host}:${adminPort}/api/edge/invalidate`（绝不用 :8097/internal/cache/invalidate），
 * 并拦截 127.0.0.1 / localhost / ::1 误填。
 */
export function buildEdgeInvalidateWebhookUrl(
  rawHostOrUrl: string,
  adminPort = 8098,
  defaultScheme: 'http' | 'https' = 'http',
): EdgeWebhookBuildResult {
  const trimmed = String(rawHostOrUrl || '').trim()
  if (!trimmed) {
    return { webhookUrl: '', adminUrl: '', error: null }
  }
  if (isLoopbackHostOrUrl(trimmed)) {
    return {
      webhookUrl: '',
      adminUrl: '',
      error: '请勿填写 127.0.0.1 / localhost 本机回环地址，主控端无法通过回环回调边缘节点，请填边缘机的公网域名、Tailscale 或局域网 IP。',
    }
  }

  let scheme: 'http' | 'https' = defaultScheme
  let host = ''
  let port = clampPort(adminPort, 8098)

  try {
    const hasScheme = /^https?:\/\//i.test(trimmed)
    const parsed = new URL(hasScheme ? trimmed : `${defaultScheme}://${trimmed}`)
    scheme = parsed.protocol === 'https:' ? 'https' : 'http'
    host = parsed.hostname
    if (parsed.port) {
      port = clampPort(Number(parsed.port), port)
    }
  } catch {
    return {
      webhookUrl: '',
      adminUrl: '',
      error: '边缘节点地址格式无效，请填写 IP 或域名（例如 100.64.0.8 或 edge.example.com）。',
    }
  }

  if (!host) {
    return {
      webhookUrl: '',
      adminUrl: '',
      error: '边缘节点主机名不能为空。',
    }
  }

  const hostFmt = host.includes(':') && !host.startsWith('[') ? `[${host}]` : host
  const adminUrl = `${scheme}://${hostFmt}:${port}`
  const webhookUrl = `${adminUrl}/api/edge/invalidate`
  return { webhookUrl, adminUrl, error: null }
}

/**
 * 生成可一键复制运行的 strmedge 启动脚本（docker-compose.yml / docker run / 二进制直接启动）。
 */
export function buildStrmEdgeBootstrapSnippet(opts: StrmEdgeSnippetOptions): string {
  const token = String(opts.pairingToken || '').replace(/[\r\n\0]/g, '')
  if (!token) return ''

  const nodeName = String(opts.nodeName || '').replace(/[\r\n\0]/g, '').trim() || 'strmedge-edge-01'
  const image = String(opts.image || '').replace(/[\r\n\0]/g, '').trim() || 'strmedge:latest'
  const proxyPort = clampPort(opts.proxyPort, 8097)
  const adminPort = clampPort(opts.adminPort, 8098)
  const webhookInfo = buildEdgeInvalidateWebhookUrl(opts.edgeHost, adminPort, opts.edgeScheme || 'http')
  const webhookUrl = webhookInfo.error ? '' : webhookInfo.webhookUrl
  const adminUrl = webhookInfo.error ? '' : webhookInfo.adminUrl

  // 容器内默认只允许本机访问管理页，即使用 8098 也要明确指定地址和密码。
  if (opts.kind === 'compose') {
    const lines = [
      'services:',
      '  strmedge:',
      `    image: ${yamlDoubleQuote(image)}`,
      '    container_name: strmedge',
      '    restart: unless-stopped',
      '    ports:',
      `      - "${proxyPort}:${proxyPort}"`,
      `      - "${adminPort}:${adminPort}"`,
      '    volumes:',
      '      - ./strmedge-data:/data',
      '    environment:',
      '      TZ: "Asia/Shanghai"',
      '      STRMEDGE_DB: "/data/strmedge.db"',
      `      STRMEDGE_PROXY_ADDR: ":${proxyPort}"`,
      `      STRMEDGE_ADMIN_ADDR: ":${adminPort}"`,
      `      STRMEDGE_ADMIN_TOKEN: ${yamlDoubleQuote(ADMIN_TOKEN_PLACEHOLDER)}`,
      `      STRMEDGE_NODE_NAME: ${yamlDoubleQuote(nodeName)}`,
      `      STRMEDGE_PAIR_TOKEN: ${yamlDoubleQuote(token)}`,
    ]
    if (webhookUrl) {
      lines.push(`      STRMEDGE_WEBHOOK_URL: ${yamlDoubleQuote(webhookUrl)}`)
      lines.push(`      STRMEDGE_ADMIN_URL: ${yamlDoubleQuote(adminUrl)}`)
    }
    return lines.join('\n')
  }

  if (opts.kind === 'docker') {
    const lines = [
      'docker run -d --name strmedge --restart unless-stopped \\',
      `  -p ${proxyPort}:${proxyPort} -p ${adminPort}:${adminPort} \\`,
      '  -v ./strmedge-data:/data \\',
      '  -e TZ=Asia/Shanghai \\',
      '  -e STRMEDGE_DB=/data/strmedge.db \\',
      `  -e STRMEDGE_PROXY_ADDR=:${proxyPort} \\`,
      `  -e STRMEDGE_ADMIN_ADDR=:${adminPort} \\`,
      `  -e STRMEDGE_ADMIN_TOKEN=${shellQuote(ADMIN_TOKEN_PLACEHOLDER)} \\`,
      `  -e STRMEDGE_NODE_NAME=${shellQuote(nodeName)} \\`,
      `  -e STRMEDGE_PAIR_TOKEN=${shellQuote(token)} \\`,
    ]
    if (webhookUrl) {
      lines.push(`  -e STRMEDGE_WEBHOOK_URL=${shellQuote(webhookUrl)} \\`)
      lines.push(`  -e STRMEDGE_ADMIN_URL=${shellQuote(adminUrl)} \\`)
    }
    lines.push(`  ${shellQuote(image)}`)
    return lines.join('\n')
  }

  // binary
  const envParts = [
    `STRMEDGE_NODE_NAME=${shellQuote(nodeName)}`,
    `STRMEDGE_PAIR_TOKEN=${shellQuote(token)}`,
  ]
  if (proxyPort !== 8097) {
    envParts.push(`STRMEDGE_PROXY_ADDR=${shellQuote(`:${proxyPort}`)}`)
  }
  if (adminPort !== 8098) {
    envParts.push(`STRMEDGE_ADMIN_ADDR=${shellQuote(`:${adminPort}`)}`)
  }
  if (webhookUrl) {
    envParts.push(`STRMEDGE_WEBHOOK_URL=${shellQuote(webhookUrl)}`)
    envParts.push(`STRMEDGE_ADMIN_URL=${shellQuote(adminUrl)}`)
  }
  return `${envParts.join(' ')} \\\n  ./strmedge -db ./data/strmedge.db`
}
