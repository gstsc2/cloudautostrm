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

const state = reactive<DialogState>({
  open: false,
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

function settle(result: boolean | string | null) {
  const fn = resolver
  resolver = null
  state.open = false
  if (fn) fn(result)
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
    if (resolver) settle(state.mode === 'prompt' ? null : false)
    state.mode = 'confirm'
    state.title = options.title
    state.description = options.description || ''
    state.confirmText = options.confirmText || '确认'
    state.cancelText = options.cancelText || '取消'
    state.variant = options.variant || 'default'
    state.value = ''
    state.placeholder = ''
    state.required = false
    state.open = true
    return new Promise<boolean>((resolve) => {
      resolver = (res) => resolve(Boolean(res))
    })
  }

  function prompt(options: PromptDialogOptions): Promise<string | null> {
    if (resolver) settle(state.mode === 'prompt' ? null : false)
    state.mode = 'prompt'
    state.title = options.title
    state.description = options.description || ''
    state.confirmText = options.confirmText || '确认'
    state.cancelText = options.cancelText || '取消'
    state.variant = options.variant || 'default'
    state.value = options.defaultValue ?? ''
    state.placeholder = options.placeholder || ''
    state.required = options.required !== false
    state.open = true
    return new Promise<string | null>((resolve) => {
      resolver = (res) => resolve(typeof res === 'string' ? res : null)
    })
  }

  return { confirm, prompt }
}
