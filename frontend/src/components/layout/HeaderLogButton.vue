<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ScrollText } from 'lucide-vue-next'
import { fetchOperationLogsSummary } from '@/api/opsCenter'

const router = useRouter()
const failed = ref(0)
let timer: number | undefined
let disposed = false

async function load() {
  if (disposed || document.hidden) return
  try {
    const res = await fetchOperationLogsSummary(24)
    if (!disposed) {
      // F-074: 徽标优先使用服务端未读新增失败数 failed_new，已读清零后不再亮红点
      const rawNew = res?.failed_new
      failed.value = rawNew != null ? Number(rawNew) : Number(res?.by_status?.failed ?? 0)
    }
  } catch {
    // 徽标不是关键路径，静默忽略偶发错误
  }
}

function handleVisibility() {
  if (!document.hidden) void load()
}

function handleAcked() {
  failed.value = 0
  void load()
}

function handleClick() {
  if (failed.value > 0) {
    failed.value = 0
    void router.push({ path: '/logs', query: { status: 'failed', ack: '1' } })
  } else {
    void router.push('/logs')
  }
}

onMounted(() => {
  void load()
  timer = window.setInterval(() => void load(), 60_000)
  document.addEventListener('visibilitychange', handleVisibility)
  window.addEventListener('cloudautostrm:oplogs-acked', handleAcked)
})

onBeforeUnmount(() => {
  disposed = true
  if (timer) window.clearInterval(timer)
  document.removeEventListener('visibilitychange', handleVisibility)
  window.removeEventListener('cloudautostrm:oplogs-acked', handleAcked)
})
</script>

<template>
  <button
    type="button"
    class="cinema-ghost-ico"
    :title="failed > 0 ? `运行日志（最近 24 小时新增 ${failed} 条未读失败）` : '运行日志（最近 24 小时）'"
    @click="handleClick"
  >
    <ScrollText :size="18" />
    <span
      v-if="failed > 0"
      class="absolute right-1.5 top-1.5 inline-flex min-w-[16px] items-center justify-center rounded-full bg-rose-500 px-1 text-[9.5px] font-semibold leading-[16px] text-white shadow-sm"
    >
      {{ failed > 9 ? '9+' : failed }}
    </span>
  </button>
</template>
