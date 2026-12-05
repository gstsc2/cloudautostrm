/**
 * T11: 长请求可见 composable（阶段 + done/total + 已用秒数 + 预计剩余 + 超 30s 提示可切走 + 切页恢复）
 */
import { computed, onUnmounted, ref } from 'vue'
import { fetchRunningOperations, type RunningOperationItem, type RunningOperationProgress } from '@/api/opsCenter'
import { useToast } from '@/composables/useToast'
import { resolveCatalogEntry } from '@/lib/errorCatalog'

export interface LongJobOptions<TResult> {
  /** 用于 sessionStorage 持久化和跨页恢复的唯一键 */
  storageKey: string
  /** 显示名称（用于提示文案） */
  label: string
  /** 用于匹配 /api/operation-logs/running 的模块过滤 */
  module?: string
  /** 可选动作过滤 */
  action?: string
  /** 轮询间隔（ms），默认 1200 */
  pollIntervalMs?: number
  /** 超过多少秒弹出「仍在运行，可切走，完成后通知」，默认 30 */
  slowNoticeSeconds?: number
  /** 自定义 202 job_id 轮询函数（返回 { finished, status, stage, done, total, currentFile, message, result, error }） */
  pollJob?: (jobId: string) => Promise<{
    finished: boolean
    status?: string
    stage?: string
    done?: number
    total?: number
    currentFile?: string
    message?: string
    result?: TResult
    error?: string | null
    cancelRequested?: boolean
  }>
  /** 异步 job 轮询完成时的回调（兼容刷新/切页恢复后自动更新界面） */
  onFinish?: (result: TResult, status?: string) => Promise<void> | void
  /** 异步 job 轮询失败时的回调 */
  onError?: (errorMessage: string) => Promise<void> | void
  /** 切页恢复的同步长任务发现后端已结束时的回调（便于自动刷新列表） */
  onRecoveredFinish?: () => Promise<void> | void
  /** 可选取消回调 */
  onCancel?: (jobId: string | null) => Promise<void> | void
}

interface PersistedJobSnapshot {
  running: boolean
  startedAtMs: number
  jobId: string | null
  stage: string
  done: number
  total: number
  currentFile?: string
  message: string
}

export function useLongJob<TResult = any>(options: LongJobOptions<TResult>) {
  const { toast } = useToast()
  const running = ref(false)
  const jobId = ref<string | null>(null)
  const stage = ref('')
  const done = ref(0)
  const total = ref(0)
  const currentFile = ref('')
  const message = ref('')
  const cancelRequested = ref(false)
  const elapsedSec = ref(0)
  const errorMessage = ref<string | null>(null)
  const result = ref<TResult | null>(null)
  const slowNotified = ref(false)

  let startedAtMs = 0
  let tickTimer: number | null = null
  let pollTimer: number | null = null
  let pollGeneration = 0
  let pollFailureCount = 0
  let missingRunningCount = 0
  let restoredWithoutActiveRequest = false
  let cancelled = false

  const percent = computed(() => {
    if (total.value <= 0) return running.value ? null : 0
    return Math.min(100, Math.max(0, Math.round((done.value / total.value) * 100)))
  })

  const etaSec = computed<number | null>(() => {
    if (!running.value || total.value <= 0 || done.value <= 0 || done.value >= total.value) {
      return null
    }
    const rate = elapsedSec.value / done.value
    if (!Number.isFinite(rate) || rate <= 0) return null
    return Math.max(1, Math.round(rate * (total.value - done.value)))
  })

  function _saveSnapshot() {
    if (typeof window === 'undefined') return
    try {
      const snap: PersistedJobSnapshot = {
        running: running.value,
        startedAtMs,
        jobId: jobId.value,
        stage: stage.value,
        done: done.value,
        total: total.value,
        currentFile: currentFile.value,
        message: message.value,
      }
      window.sessionStorage.setItem(`cloudautostrm.longjob.${options.storageKey}`, JSON.stringify(snap))
    } catch {
      // sessionStorage 不可用时静默忽略
    }
  }

  function _clearSnapshot() {
    if (typeof window === 'undefined') return
    try {
      window.sessionStorage.removeItem(`cloudautostrm.longjob.${options.storageKey}`)
    } catch {
      // ignore
    }
  }

  function _stopTimers() {
    pollGeneration += 1
    if (tickTimer !== null) {
      window.clearInterval(tickTimer)
      tickTimer = null
    }
    if (pollTimer !== null) {
      window.clearTimeout(pollTimer)
      pollTimer = null
    }
  }

  function _scheduleNextPoll(gen: number, delayMs?: number) {
    if (gen !== pollGeneration || !running.value || cancelled) return
    if (pollTimer !== null) {
      window.clearTimeout(pollTimer)
      pollTimer = null
    }
    const baseMs = options.pollIntervalMs ?? 900
    const nextDelay = Math.max(300, delayMs ?? baseMs)
    pollTimer = window.setTimeout(() => {
      pollTimer = null
      void _pollOnce(gen)
    }, nextDelay)
  }

  function _applyRunningItem(item: RunningOperationItem) {
    stage.value = item.stage || stage.value
    const p = item.progress
    if (p && typeof p === 'object') {
      const po = p as RunningOperationProgress
      if (po.stage) stage.value = po.stage
      if (typeof po.done === 'number') done.value = po.done
      if (typeof po.total === 'number') total.value = po.total
      if (po.message) message.value = po.message
    } else if (typeof p === 'string' && p.trim()) {
      message.value = p.trim()
    } else if (item.progress_text) {
      message.value = item.progress_text
    }
    _saveSnapshot()
  }

  async function _pollOnce(gen: number) {
    if (gen !== pollGeneration || !running.value || cancelled) return
    try {
      if (jobId.value && options.pollJob) {
        const res = await options.pollJob(jobId.value)
        if (gen !== pollGeneration) return
        pollFailureCount = 0
        if (res.stage) stage.value = res.stage
        if (typeof res.done === 'number') done.value = res.done
        if (typeof res.total === 'number') total.value = res.total
        if (typeof res.currentFile === 'string') currentFile.value = res.currentFile
        if (res.message) message.value = res.message
        if (typeof res.cancelRequested === 'boolean') cancelRequested.value = res.cancelRequested
        _saveSnapshot()
        if (res.finished) {
          running.value = false
          cancelRequested.value = false
          _stopTimers()
          _clearSnapshot()
          if (res.error) {
            errorMessage.value = res.error
            if (options.onError) {
              await options.onError(res.error)
            }
          } else if (res.result !== undefined && res.result !== null) {
            result.value = res.result as any
            if (options.onFinish) {
              await options.onFinish(res.result, res.status)
            }
          } else if (options.onRecoveredFinish) {
            await options.onRecoveredFinish()
          }
          return
        }
        _scheduleNextPoll(gen)
        return
      }

      const runningRes = await fetchRunningOperations()
      if (gen !== pollGeneration) return
      pollFailureCount = 0
      const items = runningRes?.items || []
      const match = items.find((it) => {
        if (options.module && it.module !== options.module) return false
        if (options.action && it.action !== options.action) return false
        return true
      })
      if (match) {
        missingRunningCount = 0
        _applyRunningItem(match)
      } else if (restoredWithoutActiveRequest) {
        // 修复切页恢复后的僵尸轮询：后端已不再运行该任务时连续 2 次确认即自动收敛并通知刷新
        missingRunningCount += 1
        if (missingRunningCount >= 2) {
          running.value = false
          restoredWithoutActiveRequest = false
          _stopTimers()
          _clearSnapshot()
          if (options.onRecoveredFinish) {
            await options.onRecoveredFinish()
          }
          return
        }
      }
      _scheduleNextPoll(gen)
    } catch (err: any) {
      if (gen !== pollGeneration) return
      const httpStatus = Number(err?.response?.status || 0)
      // 404 说明后端重启或任务记录已过期，直接收敛避免死循环
      if (httpStatus === 404 && jobId.value) {
        running.value = false
        cancelRequested.value = false
        _stopTimers()
        _clearSnapshot()
        if (options.onRecoveredFinish) {
          await options.onRecoveredFinish()
        }
        return
      }
      // 瞬态网络抖动指数退避继续轮询，绝不中断
      pollFailureCount += 1
      const baseMs = options.pollIntervalMs ?? 900
      const backoffMs = Math.min(5000, baseMs * Math.pow(2, Math.min(3, pollFailureCount)))
      _scheduleNextPoll(gen, backoffMs)
    }
  }

  function _startTimers(immediatePoll = false) {
    _stopTimers()
    const gen = pollGeneration
    const slowLimit = options.slowNoticeSeconds ?? 30
    tickTimer = window.setInterval(() => {
      if (!running.value) return
      elapsedSec.value = Math.max(0, Math.floor((Date.now() - startedAtMs) / 1000))
      if (!slowNotified.value && elapsedSec.value >= slowLimit) {
        slowNotified.value = true
        toast.info(`${options.label}仍在后台运行`, {
          description: '可切走处理其他页面，返回后自动续接进度并渲染结果。',
        })
      }
    }, 1000)

    if (immediatePoll) {
      void _pollOnce(gen)
    } else {
      _scheduleNextPoll(gen)
    }
  }

  async function run(executor: () => Promise<TResult & { job_id?: string }>): Promise<TResult | null> {
    cancelled = false
    restoredWithoutActiveRequest = false
    missingRunningCount = 0
    pollFailureCount = 0
    running.value = true
    cancelRequested.value = false
    jobId.value = null
    errorMessage.value = null
    slowNotified.value = false
    stage.value = 'init'
    done.value = 0
    total.value = 0
    currentFile.value = ''
    message.value = `正在启动${options.label}...`
    startedAtMs = Date.now()
    elapsedSec.value = 0
    _saveSnapshot()
    _startTimers(false)

    try {
      const resp = await executor()
      if (cancelled) return null
      // 若后端返回 job_id 且调用方提供 pollJob，则切入异步 job 串行轮询直至终态
      if (resp && typeof resp === 'object' && 'job_id' in resp && resp.job_id && options.pollJob) {
        jobId.value = String(resp.job_id)
        _saveSnapshot()
        _startTimers(true)
        return resp
      }
      result.value = resp as any
      running.value = false
      _stopTimers()
      _clearSnapshot()
      if (options.onFinish) {
        await options.onFinish(resp, 'success')
      }
      return resp
    } catch (err: any) {
      running.value = false
      cancelRequested.value = false
      _stopTimers()
      _clearSnapshot()
      const errObj = err?.response?.data?.error || err?.response?.data
      const catalogEntry = resolveCatalogEntry(errObj?.code)
      const title = errObj?.message || catalogEntry?.message || err?.message || `${options.label}执行失败`
      const hint = errObj?.hint || catalogEntry?.hint || ''
      errorMessage.value = hint ? `${title}（${hint}）` : title
      throw err
    }
  }

  function attachJob(
    id: string,
    meta?: { startedAtMs?: number; stage?: string; done?: number; total?: number; message?: string },
  ) {
    if (!id || !options.pollJob) return
    if (running.value && jobId.value === id) return
    cancelled = false
    restoredWithoutActiveRequest = false
    missingRunningCount = 0
    pollFailureCount = 0
    jobId.value = id
    startedAtMs = meta?.startedAtMs || Date.now()
    stage.value = meta?.stage || ''
    done.value = meta?.done || 0
    total.value = meta?.total || 0
    message.value = meta?.message || `正在同步${options.label}进度...`
    elapsedSec.value = Math.max(0, Math.floor((Date.now() - startedAtMs) / 1000))
    errorMessage.value = null
    running.value = true
    _saveSnapshot()
    _startTimers(true)
  }

  function restoreIfActive() {
    if (typeof window === 'undefined') return false
    try {
      const raw = window.sessionStorage.getItem(`cloudautostrm.longjob.${options.storageKey}`)
      if (!raw) return false
      const snap = JSON.parse(raw) as PersistedJobSnapshot
      if (!snap || !snap.running) return false
      // 超过 15 分钟视为陈旧快照自动清理
      if (Date.now() - (snap.startedAtMs || 0) > 15 * 60 * 1000) {
        _clearSnapshot()
        return false
      }
      cancelled = false
      missingRunningCount = 0
      pollFailureCount = 0
      startedAtMs = snap.startedAtMs || Date.now()
      jobId.value = snap.jobId || null
      restoredWithoutActiveRequest = !jobId.value
      stage.value = snap.stage || ''
      done.value = snap.done || 0
      total.value = snap.total || 0
      currentFile.value = snap.currentFile || ''
      message.value = snap.message || `正在恢复 ${options.label} 进度...`
      elapsedSec.value = Math.max(0, Math.floor((Date.now() - startedAtMs) / 1000))
      running.value = true
      _startTimers(true)
      return true
    } catch {
      return false
    }
  }

  async function cancel() {
    if (options.onCancel && jobId.value) {
      // 后台可安全停止任务：向后端发送停止信号并继续轮询直至安全收尾落台账
      cancelRequested.value = true
      message.value = '正在安全停止（当前文件处理完成后保留已完成台账）...'
      await options.onCancel(jobId.value)
      return
    }
    cancelled = true
    running.value = false
    cancelRequested.value = false
    _stopTimers()
    _clearSnapshot()
    if (options.onCancel) {
      await options.onCancel(jobId.value)
    }
  }

  onUnmounted(() => {
    _stopTimers()
  })

  return {
    running,
    jobId,
    stage,
    done,
    total,
    currentFile,
    percent,
    message,
    cancelRequested,
    elapsedSec,
    etaSec,
    errorMessage,
    result,
    run,
    attachJob,
    restoreIfActive,
    cancel,
  }
}
