import { describe, expect, it } from 'vitest'
import { renderAgentMarkdown as render } from './agentMarkdown'

describe('助手消息排版', () => {
  it('区分标题、段落、换行和分隔线', () => {
    expect(render('# 一\r\n## 二\n### 三\n**重点**\n`内容`\n---\n结尾')).toBe(
      '<h1>一</h1><h2>二</h2><h3>三</h3><p><strong>重点</strong><br><code>内容</code></p><hr><p>结尾</p>',
    )
  })

  it('分开有序与无序列表', () => {
    expect(render('- 甲\n* 乙\n1. 一\n2. 二')).toBe('<ul><li>甲</li><li>乙</li></ul><ol><li>一</li><li>二</li></ol>')
  })

  it('支持对齐标记、转义竖线与单元格内排版', () => {
    const html = render('| 名称 | 结果 |\n| :--- | ---: |\n| 甲\\|乙 | **正常** |\n结束')
    expect(html).toContain('<thead><tr><th>名称</th><th>结果</th></tr></thead>')
    expect(html).toContain('<td>甲|乙</td><td><strong>正常</strong></td>')
    expect(html).toMatch(/<p>结束<\/p>$/)
    expect(render('甲 | 乙\n----')).not.toContain('<table>')
  })

  it('代码块保留缩进和符号，忽略语言标记', () => {
    expect(render('```html onclick="x"\n  # 标题\n**原文**\n</code><svg>\n```')).toBe(
      '<pre><code>  # 标题\n**原文**\n&lt;/code&gt;&lt;svg&gt;</code></pre>',
    )
    expect(render('`**原文**`')).toBe('<p><code>**原文**</code></p>')
  })

  it('原始标签、引号、实体和链接都不能生成交互元素', () => {
    const html = render('# <img src=x onerror="x"> & \'单引号\'\n**</strong><script>**\n`<svg/onload=x>`\n[链接](javascript:x)\n&lt;')
    expect(html).toContain('&lt;img src=x onerror=&quot;x&quot;&gt; &amp; &#39;单引号&#39;')
    expect(html).toContain('&lt;/strong&gt;&lt;script&gt;')
    expect(html).toContain('&amp;lt;')
    expect(html).not.toMatch(/<(?:img|svg|script|a)\b/)
    expect(render('| <img> |\n| --- |\n| </td><svg> |')).toContain('<td>&lt;/td&gt;&lt;svg&gt;</td>')
  })
})
