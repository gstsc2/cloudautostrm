import { watch, type Ref } from 'vue'
import { onBeforeRouteLeave } from 'vue-router'
import { useConfirmDialog } from '@/composables/useConfirmDialog'

// 在持有表单的组件注册，让所有打开该弹窗的页面都能保护草稿。
export function useModalLeaveGuard(dirty: Readonly<Ref<boolean>>, close: () => void) {
  const { confirm } = useConfirmDialog()
  let pending: Promise<boolean> | undefined

  watch(dirty, (changed, _, onCleanup) => {
    if (!changed || typeof window === 'undefined') return
    const beforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault()
      event.returnValue = ''
    }
    window.addEventListener('beforeunload', beforeUnload)
    onCleanup(() => window.removeEventListener('beforeunload', beforeUnload))
  }, { immediate: true, flush: 'sync' })

  function discard(leaving: boolean) {
    if (!pending) {
      pending = confirm({
        title: '放弃未保存的修改？',
        description: leaving ? '离开后，这次填写的内容会丢失。' : '关闭后，这次填写的内容会丢失。',
        confirmText: leaving ? '放弃并离开' : '放弃并关闭',
        cancelText: '继续编辑',
        variant: 'destructive',
      }).then(accepted => {
        if (accepted) close()
        return accepted
      }).finally(() => { pending = undefined })
    }
    return pending
  }

  // 让路由继续原来的跳转，取消时由路由恢复浏览器的历史位置。
  onBeforeRouteLeave(() => !dirty.value || discard(true))

  return function requestClose() {
    if (dirty.value) return discard(false)
    close()
  }
}
