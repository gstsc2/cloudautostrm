import { describe, expect, it } from 'vitest'
import { isRe0Curl, parseRe0Curl } from '../re0CurlParser'

describe('影巢浏览器请求识别', () => {
  it('从多行 Bash 命令中提取 Cookie、签到动作标识和站点地址', () => {
    const command = [
      "curl 'https://re0.me:8443/checkin?from=home' \\",
      "  -H 'Cookie: sid=abc==; pref=a:b' \\",
      "  -H 'next-action: sign-in' \\",
      "  --data-raw '[]'",
    ].join('\n')
    expect(parseRe0Curl(command)).toEqual({
      baseUrl: 'https://re0.me:8443',
      cookie: 'sid=abc==; pref=a:b',
      nextAction: 'sign-in',
    })
  })

  it.each(['-b', '--cookie'])('支持 %s 和大小写混合的请求头', flag => {
    expect(parseRe0Curl(`curl ${flag} 'a=1; b=2' --header "NeXt-AcTiOn:  check  "`)).toEqual({
      cookie: 'a=1; b=2',
      nextAction: 'check',
    })
  })

  it('处理 Windows CMD 的引号、换行和特殊字符', () => {
    const command = [
      'curl ^"https://re0.me/home?a=1^&b=2^" ^',
      '  -H ^"sec-ch-ua: ^\\^"Browser^\\^";v=^\\^"1^\\^"^" ^',
      '  -b ^"sid=abc; pref=1^&2^" ^',
      '  -H ^"Next-Action: check^"',
    ].join('\r\n')
    expect(parseRe0Curl(command)).toEqual({
      baseUrl: 'https://re0.me',
      cookie: 'sid=abc; pref=1&2',
      nextAction: 'check',
    })
    expect(parseRe0Curl('curl.exe ^"https://re0.me/"^ -H ^"COOKIE: a=1"^'))
      .toEqual({ baseUrl: 'https://re0.me', cookie: 'a=1' })
  })

  it.each(['AUTHORIZATION: bearer sample-key', 'X-Api-Key: sample-key'])('识别 %s', header => {
    expect(parseRe0Curl(`curl "https://re0.me/api" -H "${header}" -H "cookie: a=1"`))
      .toEqual({ baseUrl: 'https://re0.me', cookie: 'a=1', apiKey: 'sample-key' })
  })

  it('识别 PowerShell 的请求头表', () => {
    const command = `Invoke-WebRequest -Uri "https://re0.me/checkin" -Headers @{
      'Cookie' = 'a=1; b=2'; "NEXT-action"="check"
      Authorization = "Bearer sample-key"
    }`
    expect(parseRe0Curl(command)).toEqual({
      baseUrl: 'https://re0.me', cookie: 'a=1; b=2', nextAction: 'check', apiKey: 'sample-key',
    })
  })

  it('读取浏览器导出的 PowerShell 会话中的多个 Cookie', () => {
    const command = [
      '$session = New-Object Microsoft.PowerShell.Commands.WebRequestSession',
      '$session.Cookies.Add((New-Object System.Net.Cookie("sid", "abc", "/", "re0.me")))',
      '$session.Cookies.Add((New-Object System.Net.Cookie("pref", "123", "/", "re0.me")))',
      'Invoke-WebRequest -UseBasicParsing -Uri "https://re0.me/home" `',
      '  -WebSession $session -Headers @{"next-action"="check"}',
    ].join('\r\n')
    expect(isRe0Curl(command)).toBe(true)
    expect(parseRe0Curl(command)).toEqual({
      baseUrl: 'https://re0.me', cookie: 'sid=abc; pref=123', nextAction: 'check',
    })
  })

  it('直接粘贴时只拦截浏览器命令', () => {
    expect(isRe0Curl('  curl -b "a=1"')).toBe(true)
    expect(isRe0Curl('curl_key123')).toBe(false)
    expect(isRe0Curl('sid=abc; lang=zh')).toBe(false)
  })

  it('拒绝混合多条请求的输入，避免将登录信息填到另一个站点', () => {
    expect(parseRe0Curl("curl https://other.example/\ncurl https://re0.me/ -b 'sid=1'")).toEqual({})
  })

  it('识别未写 -Uri 的 PowerShell 地址', () => {
    expect(parseRe0Curl("Invoke-WebRequest 'https://re0.me/check' -Headers @{'X-API-Key'='key'}"))
      .toEqual({ baseUrl: 'https://re0.me', apiKey: 'key' })
  })

  it.each([
    '', '复制失败', "echo -H 'cookie: a=1'", 'curl https://', "curl -H 'Cookie: a=1",
    "curl -H 'Cookie: ' -H 'Authorization: Basic abc' -b cookies.txt",
    `curl --data-raw "-H 'cookie: ignore'" -H 'Referer: https://other.example/'`,
    "Invoke-WebRequest -Body 'Cookie: ignore'",
  ])('忽略无效输入或无关字段 %s', input => {
    expect(parseRe0Curl(input)).toEqual({})
  })
})
