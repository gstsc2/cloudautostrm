<script setup lang="ts">
import { playbackMessage, proxyModeLabel } from '@/lib/playbackDiagnosis'
import { driveTypeLabel } from '@/utils/driveType'
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { History, RefreshCw } from 'lucide-vue-next'
import { fetchPlaybackSessions, type PlaybackSessionItem } from '@/api/opsCenter'
import { Button } from '@/components/ui/button'
import { SettingCard } from '@/components/ui/setting-card'
import { useToast } from '@/composables/useToast'
import { formatBytes } from '@/lib/capacity'
import { formatTime } from '@/lib/monitorOrganize'

const { toast } = useToast()
const loading = ref(false)
const loadFailed = ref(false)
const onlyErrors = ref(false)
const hours = ref(168)
const total = ref(0)
const page = ref(1)
const pageSize = 50
const totalPages = computed(() => Math.max(1, Math.ceil(total.value / pageSize)))
const sessions = ref<PlaybackSessionItem[]>([])
let reqSeq = 0
onBeforeUnmount(() => { reqSeq++ })

async function loadPlaybackSessions() {
  const seq = ++reqSeq
  loading.value = true
  loadFailed.value = false
  try {
    const res = await fetchPlaybackSessions({
      hours: hours.value,
      only_errors: onlyErrors.value || undefined,
      page: page.value,
      page_size: pageSize,
    })
    if (seq !== reqSeq) return
    total.value = res.total
    if (page.value > totalPages.value) {
      changePage(totalPages.value)
      return
    }
    sessions.value = res.items || []
  } catch {
    if (seq !== reqSeq) return
    sessions.value = []
    total.value = 0
    loadFailed.value = true
    toast.error('加载播放会话日志失败')
  } finally {
    if (seq === reqSeq) loading.value = false
  }
}

function changePage(next: number) {
  page.value = next
  void loadPlaybackSessions()
}

watch([onlyErrors, hours], () => changePage(1), { immediate: true })
</script>

<template>
  <SettingCard
    title="STRM 播放记录"
    description="同一客户端在 10 分钟内多次播放或检查同一影片，合并为一条会话。"
    :icon="History"
  >
    <div class="flex flex-wrap items-center gap-3">
      <select v-model.number="hours" aria-label="播放记录时间范围" class="h-8 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 text-xs">
        <option :value="24">近 24 小时</option>
        <option :value="72">近 3 天</option>
        <option :value="168">近 7 天</option>
      </select>
      <label class="inline-flex items-center gap-2 text-xs cursor-pointer">
        <input v-model="onlyErrors" type="checkbox" class="rounded" />
        仅看异常播放
      </label>
      <Button size="sm" variant="outline" :disabled="loading" @click="loadPlaybackSessions">
        <RefreshCw class="mr-1 h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
        刷新会话
      </Button>
    </div>

    <div v-if="loading || loadFailed || !sessions.length" class="py-8 text-center text-xs text-[hsl(var(--muted-foreground))]">
      {{ loading ? '正在加载播放记录…' : loadFailed ? '播放记录加载失败，请刷新重试' : '暂无符合条件的播放记录' }}
    </div>
    <div v-else class="overflow-x-auto">
      <table class="mp-table-lg w-full min-w-[640px] text-left text-xs">
        <thead class="border-b border-[hsl(var(--border)/0.7)] text-[hsl(var(--muted-foreground))]">
          <tr>
            <th class="py-2 pr-3">最近播放</th>
            <th class="py-2 pr-3">影片</th>
            <th class="py-2 pr-3">客户端 / IP</th>
            <th class="py-2 pr-3">网盘 / 模式</th>
            <th class="py-2 pr-3 text-right">请求数 / 流量</th>
            <th class="py-2 pr-3 text-right">平均换链</th>
            <th class="py-2 text-right">结果</th>
          </tr>
        </thead>
        <tbody class="divide-y divide-[hsl(var(--border)/0.45)]">
          <tr v-for="s in sessions" :key="s.session_id">
            <td class="whitespace-nowrap py-2 pr-3 text-[hsl(var(--muted-foreground))]">{{ formatTime(s.last_at) }}</td>
            <td class="max-w-xs truncate py-2 pr-3 font-medium" :title="s.file_path || s.media_title">{{ s.media_title }}</td>
            <td class="whitespace-nowrap py-2 pr-3">{{ s.client }} · {{ s.client_ip || '-' }}</td>
            <td class="whitespace-nowrap py-2 pr-3">{{ s.drive ? driveTypeLabel(s.drive) : '-' }} / {{ proxyModeLabel(s.proxy_mode) }}</td>
            <td class="whitespace-nowrap py-2 pr-3 text-right">{{ s.request_count }} 次 · {{ formatBytes(s.bytes_sent) }}</td>
            <td class="whitespace-nowrap py-2 pr-3 text-right">{{ s.avg_link_ms }} ms</td>
            <td class="whitespace-nowrap py-2 text-right">
              <span
                class="inline-flex rounded-full px-2 py-0.5 text-[11px]"
                :class="s.resolve_ok ? 'bg-emerald-500/15 text-emerald-500' : 'bg-rose-500/15 text-rose-500'"
              >
                {{ s.resolve_ok ? '成功' : (playbackMessage(s.resolve_reason) || '失败') }}
              </span>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <div v-if="total && !loading" class="flex flex-wrap items-center justify-between gap-2 text-xs text-[hsl(var(--muted-foreground))]">
      <span>共 {{ total }} 条会话 · 第 {{ page }} / {{ totalPages }} 页</span>
      <div class="flex gap-2">
        <Button size="sm" variant="outline" :disabled="page <= 1" @click="changePage(page - 1)">上一页</Button>
        <Button size="sm" variant="outline" :disabled="page >= totalPages" @click="changePage(page + 1)">下一页</Button>
      </div>
    </div>
  </SettingCard>
</template>
