import axios, { type AxiosError } from 'axios'
import type { DriveAccountAuthChallenge } from '@/types/extensions'

type ApiErrorBody = {
  code?: string
  message?: string
  detail?: string
}

/** 支持 TV 扫码登录的驱动（仅保存 TV 凭据，整理/容量/302 仍需网页 Cookie；夸克/UC 已全部升级为网页扫码直接获取 Cookie） */
export const TV_QRCODE_DRIVES: string[] = []
/** 支持完整扫码登录（直接获取并写入网页 Cookie / Refresh Token）的驱动 */
export const FULL_QRCODE_DRIVES = ['quark', 'uc', 'aliyun', '115', 'cloud189']
/** 全部支持扫码的驱动 */
export const QRCODE_DRIVES = [...FULL_QRCODE_DRIVES, ...TV_QRCODE_DRIVES]
/** 支持「手机号 + 短信验证码」一键登录的驱动（123 云盘官方短信受滑块风控限制，请使用账号密码登录） */
export const SMS_LOGIN_DRIVES = ['cloud189', 'cloud139', 'guangya']
/** 支持每日签到的驱动兜底列表（以服务端 /api/drive-accounts/types 返回的 supports_sign_in 为准） */
export const SIGN_IN_SUPPORTED_DRIVES = ['quark', 'cloud189', 'cloud139', 'baidu']

/** 115 网盘扫码可选客户端端型（不同端型互不踢下线） */
export const CLOUD115_CLIENT_OPTIONS: Array<{ value: string; label: string }> = [
  { value: 'web', label: '网页端 (Web)' },
  { value: 'android', label: '安卓端 (Android)' },
  { value: 'ios', label: '苹果端 (iOS)' },
  { value: 'tv', label: '电视端 (TV)' },
  { value: 'alipaymini', label: '支付宝小程序' },
  { value: 'wechatmini', label: '微信小程序' },
  { value: 'qandroid', label: '115 管理 Android' },
  { value: 'harmony', label: '鸿蒙端 (Harmony)' },
]

export function normalizeDriveType(driveType?: string | null) {
  return String(driveType || '').trim().toLowerCase()
}

export function supportsTvQrcodeAuth(driveType?: string | null) {
  return TV_QRCODE_DRIVES.includes(normalizeDriveType(driveType))
}

export function supportsFullQrcodeAuth(driveType?: string | null) {
  return FULL_QRCODE_DRIVES.includes(normalizeDriveType(driveType))
}

export function supportsQrcodeAuth(driveType?: string | null) {
  return QRCODE_DRIVES.includes(normalizeDriveType(driveType))
}

export function supportsSmsLoginAuth(driveType?: string | null) {
  return SMS_LOGIN_DRIVES.includes(normalizeDriveType(driveType))
}

export function supportsDriveSignIn(driveType?: string | null) {
  const key = normalizeDriveType(driveType)
  return SIGN_IN_SUPPORTED_DRIVES.includes(key === '189' ? 'cloud189' : key)
}

export function supportsQrcodeClientType(driveType?: string | null) {
  return normalizeDriveType(driveType) === '115'
}

export function qrcodeGuideText(driveType?: string | null): string {
  switch (normalizeDriveType(driveType)) {
    case '115':
      return '请使用手机 115 App 扫描二维码（可按需选择登录端型，避免踢出其他终端）。'
    case 'cloud189':
      return '请使用手机天翼云盘 App 扫描二维码，确认后将自动填入 SSO Cookie。'
    case 'aliyun':
      return '请使用手机阿里云盘 App 扫描二维码，确认后将自动填入 Refresh Token。'
    case 'quark':
      return '请使用手机夸克 App 扫描二维码，确认后将自动获取并填入网页 Cookie（支持容量查询、目录整理与 302/STRM）。'
    case 'uc':
      return '请使用手机 UC 浏览器 / UC 网盘 App 扫描二维码，确认后将自动获取并填入网页 Cookie（支持容量查询、目录整理与 302/STRM）。'
    default:
      return '请使用手机扫描二维码完成登录。'
  }
}

/**
 * 从接口错误（409）中解析二次认证挑战。
 * 后端会在 detail 字段中返回 JSON 字符串，包含 session_id / method 等。
 */
export function parseAuthChallenge(error: unknown): DriveAccountAuthChallenge | null {
  if (!axios.isAxiosError(error)) return null
  const err = error as AxiosError<ApiErrorBody>
  if (err.response?.status !== 409) return null
  const code = err.response?.data?.code
  if (code !== 'DRIVE_ACCOUNT_AUTH_REQUIRED' && code !== 'DRIVE_ACCOUNT_AUTH_PENDING') return null
  const detail = err.response?.data?.detail
  if (!detail || typeof detail !== 'string') return null
  try {
    const parsed = JSON.parse(detail)
    if (!parsed?.session_id || !parsed?.method) return null
    return parsed as DriveAccountAuthChallenge
  } catch {
    return null
  }
}

/** 判断是否为前端网络抖动/超时类英文底层错误（避免直接展示 raw "Network Error"） */
export function isRawNetworkError(error: unknown): boolean {
  if (axios.isAxiosError(error)) {
    const err = error as AxiosError<ApiErrorBody>
    if (!err.response) return true
    const code = String(err.code || '').toUpperCase()
    if (code === 'ERR_NETWORK' || code === 'ECONNABORTED' || code === 'ETIMEDOUT') return true
    const msg = String(err.message || '').trim()
    if (/^(network error|timeout of \d+ms exceeded)$/i.test(msg)) return true
    return false
  }
  if (error instanceof Error) {
    return /^(network error|failed to fetch|load failed|timeout of \d+ms exceeded)$/i.test(error.message.trim())
  }
  return false
}

/** 从任意接口错误中提取可读的错误信息（屏蔽 axios 原始英文 Network Error / timeout） */
export function extractErrorMessage(error: unknown, fallback = '操作失败'): string {
  if (axios.isAxiosError(error)) {
    const err = error as AxiosError<ApiErrorBody>
    const serverMsg = String(err.response?.data?.message || '').trim()
    if (serverMsg) return serverMsg
    if (isRawNetworkError(err)) return fallback || '网络连接异常，请稍后重试'
    const rawMsg = String(err.message || '').trim()
    return rawMsg || fallback
  }
  if (error instanceof Error) {
    if (isRawNetworkError(error)) return fallback || '网络连接异常，请稍后重试'
    return error.message || fallback
  }
  return fallback
}
