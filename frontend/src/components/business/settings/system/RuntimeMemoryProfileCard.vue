<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { MemoryStick, RefreshCw } from 'lucide-vue-next'
import {
  fetchRuntimeMemoryProfile, updateRuntimeMemoryProfile,
  type RuntimeMemoryMode, type RuntimeMemoryProfile,
} from '@/api/systemSettings'
import { TASK_READ, TASK_WRITE } from '@/constants/permissions'
import { useAuthStore } from '@/stores/auth'
import { useToast } from '@/composables/useToast'

const auth = useAuthStore()
const { toast } = useToast()
const canRead = computed(() => auth.permissions.includes(TASK_READ))
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const modes = {
  auto: '智能自适应（推荐）',
  eco: '省内存档',
  balanced: '均衡档',
  performance: '高性能档',
}
const hints = { auto: '按内存上限选择', eco: '2 MiB', balanced: '4 MiB', performance: '8 MiB' }
const profile = ref<RuntimeMemoryProfile>()
const saving = ref(false)
const loading = ref(false)
const failed = ref(false)
const lastUpdatedAt = ref('')
let reqSeq = 0
let timer: ReturnType<typeof setInterval> | undefined

function formatUpdatedClock(date: Date): string {
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}

async function refresh(mode?: RuntimeMemoryMode, manual = false) {
  if (!canRead.value || saving.value || (mode && (!canWrite.value || mode === profile.value?.mode))) return
  const seq = ++reqSeq
  saving.value = Boolean(mode)
  loading.value = true
  try {
    const next = mode ? await updateRuntimeMemoryProfile(mode) : await fetchRuntimeMemoryProfile()
    if (seq !== reqSeq) return
    profile.value = next
    failed.value = false
    lastUpdatedAt.value = formatUpdatedClock(new Date())
    if (mode) {
      toast.success?.('内存档位已生效')
    } else if (manual) {
      const mb = (next.process_rss_bytes / 1024 ** 2).toFixed(1)
      toast.info?.(`已刷新读数（控制面实占 ${mb} MB）`)
    }
  } catch {
    if (seq === reqSeq) {
      failed.value = true
      if (manual) {
        toast.error?.('未能更新内存读数，请稍后重试')
      }
    }
  } finally {
    if (seq === reqSeq) saving.value = loading.value = false
  }
}

onMounted(() => {
  if (!canRead.value) return
  void refresh()
  timer = setInterval(() => {
    if (!document.hidden && !loading.value && !failed.value) void refresh()
  }, 15000)
})
onBeforeUnmount(() => {
  ++reqSeq
  clearInterval(timer)
})
</script>

<template>
  <section v-if="canRead" class="space-y-4 rounded-2xl border bg-[hsl(var(--card))] p-4 text-xs sm:p-5">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <h3 class="flex items-center gap-2 text-sm font-semibold"><MemoryStick class="size-4 text-[#E5B869]" />内存与缓存档位</h3>
      <div class="flex flex-wrap items-center gap-2">
        <span
          v-if="lastUpdatedAt"
          data-testid="memory-last-updated"
          class="text-[11px] text-[hsl(var(--muted-foreground))]"
        >
          更新于 {{ lastUpdatedAt }}
        </span>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-full border px-3 py-1.5 cursor-pointer disabled:opacity-60"
          :disabled="loading"
          @click="refresh(undefined, true)"
        >
          <RefreshCw class="size-3" :class="{ 'animate-spin': loading }" />刷新读数
        </button>
      </div>
    </div>
    <p v-if="failed" role="alert">未能更新内存信息，请刷新读数。</p>
    <template v-if="profile">
      <div class="flex flex-wrap gap-2">
        <span class="rounded-xl bg-[hsl(var(--muted))] px-3 py-2">
          内存上限 {{ profile.memory_limit_bytes ? (profile.memory_limit_bytes / 1024 ** 3).toFixed(2) + ' GB' : '未知' }}
          · {{ profile.memory_limit_source.startsWith('cgroup') ? '容器限额' : '宿主机内存' }}
        </span>
        <span class="rounded-xl bg-[hsl(var(--muted))] px-3 py-2">控制面实占 {{ (profile.process_rss_bytes / 1024 ** 2).toFixed(1) }} MB</span>
        <span class="rounded-xl bg-[hsl(var(--muted))] px-3 py-2">{{ profile.memory_limit_source.startsWith('cgroup') ? '容器已用' : '宿主机已用' }} {{ profile.memory_usage_pct.toFixed(1) }}%</span>
        <span v-if="/mysql/i.test(profile.db_driver)" class="self-center">当前为 MySQL 外部库模式，Python 垃圾回收优化已启用</span>
        <span v-else class="rounded-xl bg-[#E5B869]/15 px-3 py-2">
          生效缓存 {{ profile.effective_cache_kib_per_conn / 1024 }} MiB/连接 · {{ modes[profile.resolved_tier] }}
        </span>
      </div>
      <div role="radiogroup" aria-label="内存档位" class="grid gap-2 sm:grid-cols-2 xl:grid-cols-4">
        <button
          v-for="(label, key) in modes" :key="key" type="button" role="radio"
          :aria-checked="profile.mode === key" :disabled="!canWrite || saving"
          class="rounded-xl border px-4 py-3 text-left transition enabled:hover:border-[#E5B869]"
          :class="profile.mode === key ? 'border-[#E5B869] bg-[#E5B869]/10' : 'border-[hsl(var(--border))]'"
          @click="refresh(key)"
        >
          <span class="block font-semibold">{{ label }}</span>
          <span class="mt-1 block text-[hsl(var(--muted-foreground))]">{{ hints[key] }}</span>
        </button>
      </div>
      <p v-if="profile.pressure_clamped" role="status" class="font-medium text-amber-700 dark:text-amber-300">当前内存占用较高，已临时切换为省内存档。</p>
      <p class="text-[hsl(var(--muted-foreground))]">档位控制数据库页缓存上限，也限制扫描大型媒体库时的内存峰值。调低档位后，内存增长会受到限制。程序已占用的内存会留着复用，不会当场归零，重启后会从更低的起点运行。内存充足的主机保持「智能自适应」即可。</p>
    </template>
  </section>
</template>
