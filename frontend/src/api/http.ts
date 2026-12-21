import axios, { type AxiosError, type AxiosInstance, type AxiosRequestConfig } from 'axios'

import { isSearchCanceled } from '@/lib/searchRequest'
import { useAuthStore } from '@/stores/auth'
import router from '@/router'
import { useToast } from '@/composables/useToast'
import { ensureErrorCatalogLoaded, resolveCatalogEntry } from '@/lib/errorCatalog'
import {
  buildTroubleshootingSummary,
  recordFailure,
  type FailureStatus,
} from '@/lib/troubleshootingSnapshot'

const { toast } = useToast()

type ApiErrorBody = {
  code?: string
  message?: string
  hint?: string
  retryable?: boolean
  rid?: string | null
  detail?: string
}

const DEFAULT_TIMEOUT_MS = 50000
const AUTH_EXCLUDED_PATHS = ['/auth/login', '/auth/refresh']

function shouldRetry(config: AxiosRequestConfig) {
  const method = (config.method || 'get').toLowerCase()
  return method === 'get' || (config.headers && (config.headers as any)['X-Retryable'] === '1')
}

function getRequestPath(config?: AxiosRequestConfig) {
  return config?.url || ''
}

function shouldAttemptRefresh(config?: AxiosRequestConfig, hasAccessToken?: boolean) {
  const path = getRequestPath(config)
  if (!hasAccessToken) return false
  return !AUTH_EXCLUDED_PATHS.some((item) => path.includes(item))
}

async function sleep(ms: number) {
  await new Promise((r) => setTimeout(r, ms))
}

const MAX_NETWORK_RETRIES = 2

// 超时与主动取消绝不自动重发：超时说明后端仍在执行，重试只会叠加负载引发连接池雪崩。
function isRequestCanceled(error: AxiosError): boolean {
  return axios.isCancel(error) || isSearchCanceled(error, error.config?.signal)
}

function isRequestTimeout(error: AxiosError): boolean {
  if (error.code === 'ECONNABORTED' || error.code === 'ETIMEDOUT') return true
  return /timeout/i.test(String(error.message || ''))
}

let refreshPromise: Promise<string> | null = null
let lastAuthExpiredToastAt = 0

function notifySessionExpired(silentToast: boolean) {
  if (silentToast) return
  const now = Date.now()
  if (now - lastAuthExpiredToastAt < 5000) return
  lastAuthExpiredToastAt = now
  toast.error('登录已失效，请重新登录', {
    description: '当前访问令牌已过期且刷新失败，已跳转至登录页',
  })
}

export function createHttpClient(): AxiosInstance {
  const instance = axios.create({
    baseURL: '/api',
    timeout: DEFAULT_TIMEOUT_MS,
    withCredentials: true,
  })

  instance.interceptors.request.use((config) => {
    const auth = useAuthStore()
    if (auth.accessToken) {
      config.headers = config.headers || {}
      ;(config.headers as any).Authorization = `Bearer ${auth.accessToken}`
    }
    return config
  })

  instance.interceptors.response.use(
    (res) => res,
    async (error: AxiosError<ApiErrorBody>) => {
      if (isRequestCanceled(error)) return Promise.reject(error)
      const auth = useAuthStore()
      const status = error.response?.status
      const data = error.response?.data

      const originalConfig = error.config as
        | (AxiosRequestConfig & { _retry?: boolean; _retryCount?: number })
        | undefined
      const silentToast = Boolean(originalConfig?.headers && (originalConfig.headers as any)['X-Silent-Toast'])

      if (
        status === 401 &&
        originalConfig &&
        !originalConfig._retry &&
        shouldAttemptRefresh(originalConfig, Boolean(auth.accessToken))
      ) {
        originalConfig._retry = true

        // P2-3 (M-32): 比对发出的 Authorization 与最新 auth.accessToken；若并发请求已完成轮换则直接带新 token 复放，避免重复 refresh 被踢登出
        const sentAuth = String(
          (originalConfig.headers as any)?.Authorization ||
            (originalConfig.headers as any)?.authorization ||
            '',
        ).trim()
        const latestAuth = auth.accessToken ? `Bearer ${auth.accessToken}` : ''
        if (latestAuth && sentAuth && sentAuth !== latestAuth) {
          originalConfig.headers = originalConfig.headers || {}
          ;(originalConfig.headers as any).Authorization = latestAuth
          return instance.request(originalConfig)
        }

        try {
          refreshPromise =
            refreshPromise ||
            axios
              .post(
                '/api/auth/refresh',
                {},
                {
                  withCredentials: true,
                  timeout: DEFAULT_TIMEOUT_MS,
                },
              )
              .then((r) => r.data.access_token as string)
              .finally(() => {
                refreshPromise = null
              })

          const newToken = await refreshPromise
          auth.setAccessToken(newToken)
          if (originalConfig.signal?.aborted) return Promise.reject(error)
          originalConfig.headers = originalConfig.headers || {}
          ;(originalConfig.headers as any).Authorization = `Bearer ${newToken}`
          return instance.request(originalConfig)
        } catch (e) {
          if (originalConfig.signal?.aborted) return Promise.reject(error)
          auth.clear()
          notifySessionExpired(silentToast)
          if (router.currentRoute.value.path !== '/login') {
            router.replace({ path: '/login', query: { redirect: router.currentRoute.value.fullPath } })
          }
          return Promise.reject(e)
        }
      }

      if (status === 401 && !AUTH_EXCLUDED_PATHS.some((item) => getRequestPath(originalConfig).includes(item))) {
        auth.clear()
        notifySessionExpired(silentToast)
        if (router.currentRoute.value.path !== '/login') {
          router.replace({ path: '/login', query: { redirect: router.currentRoute.value.fullPath } })
        }
        return Promise.reject(error)
      }

      ensureErrorCatalogLoaded()
      const catEntry = resolveCatalogEntry(data?.code)
      const hintText = data?.hint || catEntry?.hint || undefined
      const rid =
        data?.rid ||
        (error.response?.headers?.['x-request-id'] as string | undefined) ||
        null
      const reqBaseUrl = originalConfig?.baseURL ?? instance.defaults.baseURL
      const failureStatus: FailureStatus =
        typeof status === 'number'
          ? status
          : isRequestTimeout(error)
            ? 'TIMEOUT'
            : 'NETWORK_ERR'
      const shouldRecordFailure =
        !isRequestCanceled(error) && !(status === 401 && silentToast)
      if (shouldRecordFailure) {
        recordFailure({
          method: originalConfig?.method,
          url: originalConfig?.url,
          baseURL: reqBaseUrl,
          params: originalConfig?.params,
          status: failureStatus,
          code: data?.code,
          rid,
        })
      }
      const diagText = buildTroubleshootingSummary({
        code: data?.code,
        status: failureStatus,
        rid,
        method: originalConfig?.method,
        url: originalConfig?.url,
        baseURL: reqBaseUrl,
        params: originalConfig?.params,
        maxRecent: 5,
      })

      if (status === 403) {
        const reqPath = getRequestPath(originalConfig)
        const method = String(originalConfig?.method || 'get').toLowerCase()
        const isSetupFlow =
          router.currentRoute.value.path === '/setup' ||
          reqPath.includes('/setup/') ||
          data?.code === 'SETUP_TOKEN_INVALID'
        const isActionRequest = method !== 'get' && method !== 'head'
        const isOptionalRead =
          silentToast ||
          Boolean(originalConfig?.headers && (originalConfig.headers as any)['X-Optional-Read'])
        if (!silentToast) {
          toast.error(data?.message || catEntry?.message || '权限不足', {
            description: hintText,
            diagnostic: diagText,
          })
        }
        if (!isSetupFlow && !isActionRequest && !isOptionalRead && router.currentRoute.value.path !== '/403') {
          router.replace('/403')
        }
        return Promise.reject(error)
      }

      if (status === 503 && data?.code === 'DB_BUSY') {
        const method = String(originalConfig?.method || 'get').toLowerCase()
        const msg = data?.message || catEntry?.message || '系统正在整理/刷新，请稍后重试'
        if (!silentToast) {
          toast.error(method === 'get' ? msg : `未保存：${msg}`, {
            description: hintText,
            diagnostic: diagText,
          })
        }
        return Promise.reject(error)
      }

      if (status && status >= 500) {
        if (!silentToast) {
          toast.error(data?.message || catEntry?.message || '服务异常', {
            description: hintText,
            diagnostic: diagText,
          })
        }
        return Promise.reject(error)
      }

      if (!error.response) {
        if (isRequestCanceled(error)) {
          return Promise.reject(error)
        }
        if (isRequestTimeout(error)) {
          if (!silentToast) {
            toast.error('请求超时，请稍后重试', { diagnostic: diagText })
          }
          return Promise.reject(error)
        }
        const retried = Number(originalConfig?._retryCount ?? 0)
        if (originalConfig && shouldRetry(originalConfig) && retried < MAX_NETWORK_RETRIES) {
          originalConfig._retryCount = retried + 1
          await sleep(200 * Math.pow(2, retried))
          if (originalConfig.signal?.aborted) return Promise.reject(error)
          return instance.request(originalConfig)
        }
        if (!silentToast) toast.error('网络异常', { diagnostic: diagText })
        return Promise.reject(error)
      }

      if (data?.message || catEntry?.message) {
        if (!silentToast) {
          toast.error(data?.message || catEntry?.message || '操作失败', {
            description: hintText,
            diagnostic: diagText,
          })
        }
      }

      return Promise.reject(error)
    },
  )

  return instance
}

export const http = createHttpClient()
