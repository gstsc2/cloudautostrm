import { reactive } from 'vue'

/**
 * ElMessageBox.confirm 的替代：受控 AlertDialog 需要一个可复用的状态机。
 * 用法：const confirm = useConfirm(); confirm.ask({ title, description, onConfirm })
 */
export type ConfirmTone = 'default' | 'danger'

export type ConfirmOptions = {
  title: string
  description?: string
  confirmText?: string
  tone?: ConfirmTone
  onConfirm: () => void | Promise<void>
}

export type ConfirmState = {
  open: boolean
  title: string
  description: string
  confirmText: string
  tone: ConfirmTone
}

export function useConfirm() {
  const state = reactive<ConfirmState>({
    open: false,
    title: '',
    description: '',
    confirmText: '确认',
    tone: 'default',
  })

  let pending: (() => void | Promise<void>) | null = null

  function ask(options: ConfirmOptions) {
    state.title = options.title
    state.description = options.description || ''
    state.confirmText = options.confirmText || '确认'
    state.tone = options.tone || 'default'
    pending = options.onConfirm
    state.open = true
  }

  function cancel() {
    pending = null
    state.open = false
  }

  function accept() {
    const run = pending
    state.open = false
    pending = null
    if (run) void run()
  }

  return { state, ask, cancel, accept }
}
