import { reactive } from 'vue'

export interface ConfirmDialogOptions {
  title: string
  description?: string
  confirmText?: string
  cancelText?: string
  variant?: 'default' | 'destructive'
}

export interface PromptDialogOptions extends ConfirmDialogOptions {
  defaultValue?: string
  placeholder?: string
  required?: boolean
}

type DialogState = {
  open: boolean
  openSeq: number
  mode: 'confirm' | 'prompt'
  title: string
  description: string
  confirmText: string
  cancelText: string
  variant: 'default' | 'destructive'
  value: string
  placeholder: string
  required: boolean
}

type PendingDialogRequest =
  | {
      mode: 'confirm'
      options: ConfirmDialogOptions
      resolve: (result: boolean) => void
    }
  | {
      mode: 'prompt'
      options: PromptDialogOptions
      resolve: (result: string | null) => void
    }

const state = reactive<DialogState>({
  open: false,
  openSeq: 0,
  mode: 'confirm',
  title: '',
  description: '',
  confirmText: '确认',
  cancelText: '取消',
  variant: 'default',
  value: '',
  placeholder: '',
  required: true,
})

let resolver: ((result: boolean | string | null) => void) | null = null
const pendingQueue: PendingDialogRequest[] = []

function openRequest(req: PendingDialogRequest) {
  if (req.mode === 'confirm') {
    state.mode = 'confirm'
    state.title = req.options.title
    state.description = req.options.description || ''
    state.confirmText = req.options.confirmText || '确认'
    state.cancelText = req.options.cancelText || '取消'
    state.variant = req.options.variant || 'default'
    state.value = ''
    state.placeholder = ''
    state.required = false
    resolver = (res) => req.resolve(Boolean(res))
  } else {
    state.mode = 'prompt'
    state.title = req.options.title
    state.description = req.options.description || ''
    state.confirmText = req.options.confirmText || '确认'
    state.cancelText = req.options.cancelText || '取消'
    state.variant = req.options.variant || 'default'
    state.value = req.options.defaultValue ?? ''
    state.placeholder = req.options.placeholder || ''
    state.required = req.options.required !== false
    resolver = (res) => req.resolve(typeof res === 'string' ? res : null)
  }
  state.open = true
  state.openSeq += 1
}

function flushNextQueued() {
  if (resolver) return
  const next = pendingQueue.shift()
  if (next) {
    openRequest(next)
  }
}

function settle(result: boolean | string | null) {
  const fn = resolver
  resolver = null
  state.open = false
  if (fn) fn(result)
  // 若已有排队弹窗，立刻接续展示，避免并发调用丢 resolver
  if (pendingQueue.length > 0) {
    flushNextQueued()
  }
}

export function useConfirmDialogState() {
  return {
    state,
    confirmAction() {
      if (state.mode === 'prompt') {
        const trimmed = state.value.trim()
        if (state.required && !trimmed) return
        settle(trimmed)
      } else {
        settle(true)
      }
    },
    cancelAction() {
      settle(state.mode === 'prompt' ? null : false)
    },
  }
}

export function useConfirmDialog() {
  function confirm(options: ConfirmDialogOptions): Promise<boolean> {
    return new Promise<boolean>((resolve) => {
      const req: PendingDialogRequest = { mode: 'confirm', options, resolve }
      if (resolver) {
        pendingQueue.push(req)
      } else {
        openRequest(req)
      }
    })
  }

  function prompt(options: PromptDialogOptions): Promise<string | null> {
    return new Promise<string | null>((resolve) => {
      const req: PendingDialogRequest = { mode: 'prompt', options, resolve }
      if (resolver) {
        pendingQueue.push(req)
      } else {
        openRequest(req)
      }
    })
  }

  return { confirm, prompt }
}
