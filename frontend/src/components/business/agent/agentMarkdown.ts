// All message text is escaped before parsing. Only fixed tags are emitted,
// with no message-controlled attributes, URLs or language classes.
function escapeHtml(text: string) {
  return text.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;').replaceAll("'", '&#39;')
}

function inline(text: string) {
  return text.replace(/`([^`]+)`|\*\*([^*]+)\*\*/g, (_, code, bold) =>
    code !== undefined ? `<code>${code}</code>` : `<strong>${bold.replace(/`([^`]+)`/g, '<code>$1</code>')}</strong>`,
  )
}

function cells(line: string) {
  return line.trim().replace(/^\||\|$/g, '').split(/(?<!\\)\|/).map(cell => cell.trim().replaceAll('\\|', '|'))
}

export function renderAgentMarkdown(text: string): string {
  const lines = escapeHtml(text).split(/\r\n?|\n/)
  const blocks: string[] = []
  const paragraph: string[] = []
  function flush() {
    if (paragraph.length) blocks.push(`<p>${paragraph.splice(0).join('<br>')}</p>`)
  }

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i].trim()
    const heading = /^(#{1,3})\s+(.+)$/.exec(line)
    const list = /^([-*+]|\d+[.)])\s+(.+)$/.exec(line)
    const divider = lines[i + 1] || ''
    if (!line) {
      flush()
    } else if (line.startsWith('```')) {
      flush()
      const code: string[] = []
      while (++i < lines.length && lines[i].trim() !== '```') code.push(lines[i])
      blocks.push(`<pre><code>${code.join('\n')}</code></pre>`)
    } else if (heading) {
      flush()
      const tag = 'h' + heading[1].length
      blocks.push(`<${tag}>${inline(heading[2])}</${tag}>`)
    } else if (/^-{3,}$/.test(line)) {
      flush()
      blocks.push('<hr>')
    } else if (line.includes('|') && divider.includes('|') && cells(divider).every(c => /^:?-{3,}:?$/.test(c))
      && cells(line).length === cells(divider).length) {
      flush()
      const row = (value: string, tag: 'th' | 'td') =>
        '<tr>' + cells(value).map(c => `<${tag}>${inline(c)}</${tag}>`).join('') + '</tr>'
      const rows: string[] = []
      i++
      while (lines[i + 1]?.includes('|') && !lines[i + 1].trimStart().startsWith('```')) {
        rows.push(row(lines[++i], 'td'))
      }
      blocks.push(`<div class="overflow-x-auto"><table><thead>${row(line, 'th')}</thead><tbody>${rows.join('')}</tbody></table></div>`)
    } else if (list) {
      flush()
      const ordered = /^\d/.test(list[1])
      const tag = ordered ? 'ol' : 'ul'
      const pattern = ordered ? /^\d+[.)]\s+(.+)$/ : /^[-*+]\s+(.+)$/
      const items = [list[2]]
      while (pattern.test(lines[i + 1]?.trim() || '')) items.push(lines[++i].trim().replace(pattern, '$1'))
      blocks.push(`<${tag}>${items.map(item => `<li>${inline(item)}</li>`).join('')}</${tag}>`)
    } else {
      paragraph.push(inline(line))
    }
  }
  flush()
  return blocks.join('')
}
