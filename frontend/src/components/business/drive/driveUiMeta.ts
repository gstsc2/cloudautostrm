export type DriveUiMeta = {
  loginHint: string
  capabilities: string[]
}

export const DRIVE_UI_META: Record<string, DriveUiMeta> = {
  quark: { loginHint: '扫码 / Cookie 登录', capabilities: ['转存', '302', 'CAS', 'STRM', '同步'] },
  '115': { loginHint: '扫码 / Token 登录', capabilities: ['转存', '302', 'CAS', 'STRM', '同步', '离线'] },
  baidu: { loginHint: '扫码 / Cookie 登录', capabilities: ['转存', '流式播放', 'STRM', '同步'] },
  xunlei: { loginHint: '官方认证 / Token 登录', capabilities: ['转存', '流式播放', 'STRM', '同步'] },
  aliyun: { loginHint: '扫码 / Token 登录', capabilities: ['转存', '同步'] },
  uc: { loginHint: '扫码 / Cookie 登录', capabilities: ['转存', '302', 'CAS', 'STRM', '同步'] },
  '123pan': { loginHint: '账号密码登录', capabilities: ['转存', '302', 'CAS', 'STRM', '同步'] },
  cloud189: { loginHint: '扫码 / 账号密码登录', capabilities: ['转存', '302', 'CAS', 'STRM', '同步'] },
  cloud139: { loginHint: '账号密码登录', capabilities: ['转存', '302', 'CAS', 'STRM', '同步'] },
  guangya: { loginHint: '手机号短信登录', capabilities: ['转存', '302', 'CAS', 'STRM', '同步'] },
}

export function driveLoginHint(code: string): string {
  return DRIVE_UI_META[String(code || '').toLowerCase()]?.loginHint || '凭据登录'
}

export function driveCaps(code: string): string[] {
  return DRIVE_UI_META[String(code || '').toLowerCase()]?.capabilities || ['转存']
}
