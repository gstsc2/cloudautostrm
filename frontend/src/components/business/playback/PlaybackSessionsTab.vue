<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { History, RefreshCw } from 'lucide-vue-next'
import { fetchPlaybackSessions, type PlaybackSessionItem } from '@/api/opsCenter'
import { Button } from '@/components/ui/button'
import { SettingCard } from '@/components/ui/setting-card'
import { useToast } from '@/composables/useToast'
import { formatBytes } from '@/lib/capacity'
import { formatTime } from '@/lib/monitorOrganize'

const { toast } = useToast()
const loading = ref(false)
const onlyErrors = ref(false)
const sessions = ref<PlaybackSessionItem[]>([])

async function loadPlaybackSessions() {
  loading.value = true
  try {
    const res = await fetchPlaybackSessions({
      hours: 168,
      only_errors: onlyErrors.value || undefined,
      page: 1,
      page_size: 50,
    })
    sessions.value = res.items || []
  } catch {
    toast.error('加载播放会话日志失败')
  } finally {
    loading.value = false
  }
}

onMounted(() => {
  void loadPlaybackSessions()
})
</script>

<template>
  <SettingCard
    title="STRM 播放申请日志（按播放会话聚合）"
    description="同一客户端 10 分钟内对同一影片的多段播放/探针请求自动折叠为 1 条会话"
    :icon="History"
  >
    <div class="flex flex-wrap items-center gap-3">
      <label class="inline-flex items-center gap-2 text-xs cursor-pointer">
        <input v-model="onlyErrors" type="checkbox" class="rounded" @change="loadPlaybackSessions" />
        仅看异常播放
      </label>
      <Button size="sm" variant="outline" :disabled="loading" @click="loadPlaybackSessions">
        <RefreshCw class="mr-1 h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
        刷新会话
      </Button>
    </div>

    <div v-if="!sessions.length && !loading" class="py-8 text-center text-xs text-[hsl(var(--muted-foreground))]">
      近 7 天暂无播放会话记录
    </div>
    <div v-else class="overflow-x-auto">
      <table class="mp-table-lg w-full text-left text-xs">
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
            <td class="whitespace-nowrap py-2 pr-3">{{ s.drive || '-' }} / {{ s.proxy_mode }}</td>
            <td class="whitespace-nowrap py-2 pr-3 text-right">{{ s.request_count }} 次 · {{ formatBytes(s.bytes_sent) }}</td>
            <td class="whitespace-nowrap py-2 pr-3 text-right">{{ s.avg_link_ms }} ms</td>
            <td class="whitespace-nowrap py-2 text-right">
              <span
                class="inline-flex rounded-full px-2 py-0.5 text-[11px]"
                :class="s.resolve_ok ? 'bg-emerald-500/15 text-emerald-500' : 'bg-rose-500/15 text-rose-500'"
              >
                {{ s.resolve_ok ? '成功' : (s.resolve_reason || '失败') }}
              </span>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </SettingCard>
</template>
