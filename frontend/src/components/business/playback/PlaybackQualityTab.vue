<script setup lang="ts">
import { playbackMessage } from '@/lib/playbackDiagnosis'
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { copyToClipboard } from '@/lib/clipboard'
import { AlertTriangle, Gauge, RefreshCw, Search } from 'lucide-vue-next'
import {
  fetchPlaybackQualitySummary,
  type PlaybackQualitySummary,
  type PlaybackQualityWorkItem,
} from '@/api/v218Ops'
import ResourceSearchDialog from '@/components/business/drama/ResourceSearchDialog.vue'
import { Button } from '@/components/ui/button'
import { useToast } from '@/composables/useToast'
import { formatTime } from '@/lib/monitorOrganize'

const { toast } = useToast()
const hours = ref<'24' | '7d'>('24')
const topKind = ref<'error' | 'slow'>('error')
const loading = ref(false)
const summary = ref<PlaybackQualitySummary | null>(null)

const searchOpen = ref(false)
const searchQuery = ref('')

let reqSeq = 0
let activeAbort: AbortController | null = null

function abortInFlight() {
  if (activeAbort) {
    activeAbort.abort()
    activeAbort = null
  }
}

function isCanceledError(error: unknown): boolean {
  const err = error as any
  return Boolean(err?.code === 'ERR_CANCELED' || err?.name === 'AbortError' || err?.name === 'CanceledError')
}

const topItems = computed<PlaybackQualityWorkItem[]>(() => {
  const works = summary.value?.works || []
  if (!works.length) return []
  if (topKind.value === 'slow') {
    return [...works]
      .sort((a, b) => (b.avg_ttfb_ms - a.avg_ttfb_ms) || (b.plays - a.plays))
      .slice(0, 20)
  }
  return works
    .filter((w) => w.errors > 0)
    .sort((a, b) => (b.errors - a.errors) || (b.error_rate - a.error_rate) || (b.plays - a.plays))
    .slice(0, 20)
})

async function loadQuality() {
  abortInFlight()
  const seq = ++reqSeq
  const controller = new AbortController()
  activeAbort = controller
  loading.value = true
  try {
    const sumRes = await fetchPlaybackQualitySummary(hours.value, { signal: controller.signal })
    if (seq !== reqSeq || controller.signal.aborted) return
    summary.value = sumRes
  } catch (error) {
    if (seq !== reqSeq || controller.signal.aborted || isCanceledError(error)) return
    toast.error('加载播放质量汇总失败')
  } finally {
    if (activeAbort === controller) activeAbort = null
    if (seq === reqSeq) loading.value = false
  }
}

function switchHours(next: '24' | '7d') {
  if (hours.value === next) return
  hours.value = next
  void loadQuality()
}

function openReplaceLink(item: PlaybackQualityWorkItem) {
  searchQuery.value = item.work_title
  searchOpen.value = true
}

async function handlePickedLink(picked: any) {
  const url = String(picked?.shareurl || picked?.url || '').trim()
  if (url) {
    const ok = await copyToClipboard(url)
    if (ok) {
      toast.success('已复制新分享链接，可粘贴至对应追剧任务主链', { description: url.slice(0, 72) })
    } else {
      toast.info('已选中新分享链接，请手动复制', { description: url.slice(0, 72) })
    }
  }
  searchOpen.value = false
}

function pct(val: number | undefined | null) {
  return `${((Number(val) || 0) * 100).toFixed(1)}%`
}

onMounted(() => void loadQuality())

onBeforeUnmount(() => {
  reqSeq += 1
  abortInFlight()
})
</script>

<template>
  <div class="space-y-5">
    <p class="text-xs text-[hsl(var(--muted-foreground))]">
      基于 302 直链与反代请求实时统计平均起播耗时（首包延迟）、错误率与转码播放占比；异常影片点击「去换链」可原地搜索替换链接并复制到剪贴板，再粘贴至对应追剧任务，不会删改现有媒体文件。
    </p>
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div class="flex items-center gap-2 text-xs">
        <button
          type="button"
          class="rounded-full px-3 py-1 font-medium transition"
          :class="hours === '24' ? 'bg-primary text-primary-foreground' : 'border border-border bg-card text-muted-foreground'"
          @click="switchHours('24')"
        >
          近 24 小时
        </button>
        <button
          type="button"
          class="rounded-full px-3 py-1 font-medium transition"
          :class="hours === '7d' ? 'bg-primary text-primary-foreground' : 'border border-border bg-card text-muted-foreground'"
          @click="switchHours('7d')"
        >
          近 7 天
        </button>
      </div>
      <Button size="sm" variant="outline" :disabled="loading" @click="loadQuality">
        <RefreshCw class="mr-1.5 h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
        刷新质量看板
      </Button>
    </div>

    <!-- 指标汇总 -->
    <div class="grid grid-cols-2 gap-3 lg:grid-cols-5">
      <div class="glass-tile">
        <div class="glass-tile__top"><span class="glass-tile__label">总播放请求</span></div>
        <div class="glass-tile__value">{{ summary?.total_plays ?? 0 }}</div>
      </div>
      <div class="glass-tile">
        <div class="glass-tile__top"><span class="glass-tile__label">异常失败（4xx/5xx）</span></div>
        <div class="glass-tile__value text-rose-500">
          {{ summary?.total_errors ?? 0 }}
          <span class="text-xs font-normal text-muted-foreground">({{ pct(summary?.error_rate) }})</span>
        </div>
      </div>
      <div class="glass-tile">
        <div class="glass-tile__top"><span class="glass-tile__label">平均起播耗时（首包延迟）</span></div>
        <div class="glass-tile__value">{{ summary?.avg_ttfb_ms ?? 0 }} ms</div>
      </div>
      <div class="glass-tile">
        <div class="glass-tile__top"><span class="glass-tile__label">直链缓存命中率</span></div>
        <div class="glass-tile__value text-emerald-500">{{ pct(summary?.cache_hit_rate) }}</div>
      </div>
      <div class="glass-tile">
        <div class="glass-tile__top"><span class="glass-tile__label">转码播放占比</span></div>
        <div class="glass-tile__value">{{ pct(summary?.transcode_ratio) }}</div>
      </div>
    </div>

    <!-- Top 榜单 -->
    <div class="glass-card overflow-hidden">
      <div class="flex flex-wrap items-center justify-between gap-2 border-b border-border/70 px-4 py-3">
        <div class="flex items-center gap-2 text-sm font-semibold">
          <AlertTriangle v-if="topKind === 'error'" class="h-4 w-4 text-rose-500" />
          <Gauge v-else class="h-4 w-4 text-amber-500" />
          <span>{{ topKind === 'error' ? '异常失败作品 Top 20' : '慢响应作品 Top 20' }}</span>
        </div>
        <div class="flex items-center gap-1.5 text-xs">
          <button
            type="button"
            class="rounded-lg px-2.5 py-1 transition"
            :class="topKind === 'error' ? 'bg-rose-500/15 text-rose-500 font-medium' : 'text-muted-foreground hover:bg-muted'"
            @click="topKind = 'error'"
          >
            按错误排序
          </button>
          <button
            type="button"
            class="rounded-lg px-2.5 py-1 transition"
            :class="topKind === 'slow' ? 'bg-amber-500/15 text-amber-500 font-medium' : 'text-muted-foreground hover:bg-muted'"
            @click="topKind = 'slow'"
          >
            按慢响应排序
          </button>
        </div>
      </div>

      <div v-if="topItems.length" class="overflow-x-auto">
        <table class="w-full min-w-[640px] text-left text-xs">
          <thead class="bg-muted/40 text-[11px] text-muted-foreground">
            <tr>
              <th class="px-4 py-2.5">作品</th>
              <th class="px-3 py-2.5">播放 / 错误</th>
              <th class="px-3 py-2.5">平均起播耗时（首包延迟）</th>
              <th class="px-3 py-2.5">缓存命中 / 转码播放占比</th>
              <th class="px-3 py-2.5">最近播放</th>
              <th class="px-3 py-2.5 text-right">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-border/50">
            <tr v-for="item in topItems" :key="item.work_title" class="hover:bg-muted/25">
              <td class="px-4 py-2.5">
                <div class="font-medium text-foreground">{{ item.work_title }}</div>
                <div v-if="item.last_error" class="truncate max-w-xs text-[10px] text-rose-500">
                  {{ playbackMessage(item.last_error) }}
                </div>
              </td>
              <td class="px-3 py-2.5 font-mono text-[11px]">
                {{ item.plays }} /
                <span :class="item.errors > 0 ? 'text-rose-500 font-semibold' : 'text-muted-foreground'">
                  {{ item.errors }}
                </span>
                <span v-if="item.errors_5xx > 0" class="ml-1 text-[10px] text-rose-500">(5xx:{{ item.errors_5xx }})</span>
              </td>
              <td class="px-3 py-2.5 font-mono text-[11px]">{{ item.avg_ttfb_ms }} ms</td>
              <td class="px-3 py-2.5 font-mono text-[11px]">
                {{ pct(item.cache_hit_rate) }} / {{ pct(item.transcode_ratio) }}
              </td>
              <td class="px-3 py-2.5 text-[11px] text-muted-foreground">
                {{ formatTime(item.last_played_at) }}
              </td>
              <td class="px-3 py-2.5 text-right">
                <Button size="sm" variant="outline" class="h-7 px-2.5 text-[11px]" @click="openReplaceLink(item)">
                  <Search class="mr-1 h-3 w-3" />
                  去换链
                </Button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <div v-else class="px-4 py-8 text-center text-xs text-muted-foreground">
        当前窗口内暂无{{ topKind === 'error' ? '播放失败' : '慢响应' }}记录
      </div>
    </div>

    <ResourceSearchDialog
      v-model:visible="searchOpen"
      :initial-query="searchQuery"
      @select="handlePickedLink"
    />
  </div>
</template>
