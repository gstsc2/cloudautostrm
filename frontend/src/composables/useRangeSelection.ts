import { computed, shallowRef } from 'vue'

export function useRangeSelection<Id extends string | number>(visibleIds: () => Id[]) {
  const selected = shallowRef(new Set<Id>())
  const ids = computed(() => Array.from(selected.value))
  let anchor: Id | undefined

  function replace(values: Id[] = []) {
    selected.value = new Set(values)
    anchor = undefined
  }

  function toggle(id: Id, event: MouseEvent) {
    const next = new Set(selected.value)
    const order = event.shiftKey && anchor !== undefined ? visibleIds() : []
    const from = anchor === undefined ? -1 : order.indexOf(anchor)
    const to = order.indexOf(id)
    if (from >= 0 && to >= 0) {
      for (let i = Math.min(from, to); i <= Math.max(from, to); i++) next.add(order[i])
    } else {
      if (next.has(id)) next.delete(id)
      else next.add(id)
      anchor = id
    }
    selected.value = next
    // 浏览器先翻转勾选框。区间内已选项的状态没变时，Vue 不会再写入 checked。
    const input = event.target as HTMLInputElement
    input.checked = next.has(id)
  }

  return { selected, ids, toggle, replace }
}
