<script setup lang="ts">
/**
 * 302 播放遥测看板（KPI + 趋势图 + 热点榜 + 明细）。
 * 原挂在「订阅与播放」页，现收敛到「播放与 302 → 播放统计」Tab，订阅中心只保留订阅类能力。
 */
import { computed, onMounted, ref } from 'vue'
import { BarChart3, Flame, RefreshCw } from 'lucide-vue-next'

import {
  fetchPlaybackRecords,
  fetchPlaybackStats,
  purgePlaybackRecords,
  triggerPlaybackLogIngest,
  type PlaybackRecord,
  type PlaybackStats,
} from '@/api/extensionsHub'
import { Button } from '@/components/ui/button'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { useToast } from '@/composables/useToast'
import { TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'
import { useAuthStore } from '@/stores/auth'

const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const { toast } = useToast()
const { confirm: confirmDialog } = useConfirmDialog()

const loading = ref(false)
const playbackWindowHours = ref<number>(24)
const playbackRecords = ref<PlaybackRecord[]>([])
const playbackStats = ref<PlaybackStats | null>(null)
const playbackPage = ref(1)
const playbackPageSize = ref(50)
const playbackTotal = ref(0)

const WINDOW_OPTIONS = [
  { h: 24, t: '24小时' },
  { h: 168, t: '7天' },
  { h: 720, t: '30天' },
]

const trendPoints = computed(() => playbackStats.value?.trend || [])
const trendMax = computed(() => Math.max(1, ...trendPoints.value.map((p) => p.total)))
const hotItems = computed(() => playbackStats.value?.hot_items || [])
const hotMaxPlays = computed(() => Math.max(1, ...hotItems.value.map((h) => h.plays)))
const clientEntries = computed(() => Object.entries(playbackStats.value?.by_client || {}))
const driveEntries = computed(() => Object.entries(playbackStats.value?.by_drive || {}))

async function load() {
  loading.value = true
  try {
    const [rec, st] = await Promise.all([
      fetchPlaybackRecords({ page: playbackPage.value, pageSize: playbackPageSize.value }),
      fetchPlaybackStats(playbackWindowHours.value, 10),
    ])
    playbackRecords.value = rec.items
    playbackTotal.value = rec.total
    playbackStats.value = st
  } catch (error) {
    toast.error(extractErrorMessage(error, '加载播放遥测失败'))
  } finally {
    loading.value = false
  }
}

function changePlaybackWindow(hours: number) {
  playbackWindowHours.value = hours
  playbackPage.value = 1
  void load()
}

function goPlaybackPage(nextPage: number) {
  const maxPage = Math.max(1, Math.ceil(playbackTotal.value / playbackPageSize.value))
  playbackPage.value = Math.max(1, Math.min(maxPage, nextPage))
  void load()
}

async function handleIngestPlaybackLogs() {
  try {
    const res = await triggerPlaybackLogIngest()
    toast.success(`采集完成：新增 ${res.ingested} 条播放记录`)
    await load()
  } catch (e) {
    toast.error(extractErrorMessage(e, '采集 302 日志失败'))
  }
}

async function handlePurgePlaybackRecords() {
  const ok = await confirmDialog({
    title: '确认清理 30 天前的播放遥测记录？',
    description: '将删除超过 30 天的历史 302 播放遥测记录，不影响近 30 天统计。',
    confirmText: '确认清理',
    variant: 'destructive',
  })
  if (!ok) return
  try {
    const res = await purgePlaybackRecords(30)
    toast.success(`已清理 ${res.deleted} 条历史播放记录`)
    playbackPage.value = 1
    await load()
  } catch (error) {
    toast.error(extractErrorMessage(error, '清理失败'))
  }
}

onMounted(load)
</script>

<template>
  <div class="space-y-4">
    <p class="text-xs text-[hsl(var(--muted-foreground))]">
      汇总指定时间窗内通过本站 302 直链/反代播放的总次数、趋势与热门影片；点击「采集 302 日志」可立即补采最新播放记录，详细首帧延迟请切至「播放质量」。
    </p>
    <!-- 工具条：时间窗口 + 采集 / 清理 / 刷新 -->
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="inline-flex rounded-full border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--card)/0.7)] p-0.5 text-xs">
        <button
          v-for="opt in WINDOW_OPTIONS"
          :key="opt.h"
          type="button"
          class="rounded-full px-2.5 py-1 transition-all cursor-pointer"
          :class="playbackWindowHours === opt.h ? 'mp-gradient-btn text-[hsl(var(--primary-foreground))] font-semibold' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
          @click="changePlaybackWindow(opt.h)"
        >
          {{ opt.t }}
        </button>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <Button v-if="canWrite" variant="outline" size="sm" :disabled="loading" @click="handleIngestPlaybackLogs">
          采集 302 日志
        </Button>
        <Button v-if="canWrite" variant="outline" size="sm" :disabled="loading" @click="handlePurgePlaybackRecords">
          清理 30 天前
        </Button>
        <Button variant="outline" size="sm" :disabled="loading" @click="load">
          <RefreshCw class="mr-1.5 h-4 w-4" :class="loading ? 'animate-spin' : ''" />
          刷新
        </Button>
      </div>
    </div>

    <div v-if="playbackStats" class="grid grid-cols-2 gap-2 sm:grid-cols-5">
      <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 py-2">
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">窗口播放次数</div>
        <div class="mt-0.5 text-base font-semibold">{{ playbackStats.total }}</div>
      </div>
      <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 py-2">
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">缓存命中率</div>
        <div class="mt-0.5 text-base font-semibold">{{ Math.round((playbackStats.cache_hit_rate || 0) * 100) }}%</div>
      </div>
      <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 py-2">
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">错误数</div>
        <div class="mt-0.5 text-base font-semibold text-rose-600">{{ playbackStats.errors }}</div>
      </div>
      <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 py-2">
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">平均解析耗时</div>
        <div class="mt-0.5 text-base font-semibold">{{ playbackStats.avg_ms?.resolve ?? 0 }} ms</div>
      </div>
      <div class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3 py-2">
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">平均总耗时</div>
        <div class="mt-0.5 text-base font-semibold">{{ playbackStats.avg_ms?.total ?? 0 }} ms</div>
      </div>
    </div>

    <!-- 播放趋势 + 热点排行榜 -->
    <div v-if="playbackStats" class="grid gap-4 lg:grid-cols-5">
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 lg:col-span-3">
        <div class="mb-3 flex items-center justify-between">
          <div class="flex items-center gap-1.5 text-sm font-semibold">
            <BarChart3 class="h-4 w-4 text-[hsl(var(--primary))]" />
            <span>播放趋势（按{{ playbackStats.trend_granularity === 'day' ? '天' : '小时' }}）</span>
          </div>
          <div class="flex items-center gap-3 text-[11px] text-[hsl(var(--muted-foreground))]">
            <span class="inline-flex items-center gap-1"><i class="h-2 w-2 rounded-xs bg-emerald-500" />命中</span>
            <span class="inline-flex items-center gap-1"><i class="h-2 w-2 rounded-xs bg-sky-500/70" />回源</span>
            <span class="inline-flex items-center gap-1"><i class="h-2 w-2 rounded-xs bg-rose-500" />异常</span>
          </div>
        </div>
        <div v-if="!trendPoints.length" class="py-10 text-center text-xs text-[hsl(var(--muted-foreground))]">暂无趋势数据</div>
        <div v-else class="space-y-2">
          <div class="flex h-36 items-end gap-1 overflow-x-auto pb-1">
            <div
              v-for="pt in trendPoints"
              :key="pt.bucket"
              class="group relative flex h-full min-w-[10px] flex-1 flex-col justify-end"
              :title="`${pt.bucket} · 总计 ${pt.total} 次（命中 ${pt.cache_hits} / 异常 ${pt.errors} / 均耗时 ${pt.avg_total_ms}ms）`"
            >
              <div
                class="flex w-full flex-col justify-end overflow-hidden rounded-t-xs bg-[hsl(var(--muted))]/40 transition-all group-hover:opacity-90"
                :style="{ height: `${Math.max(pt.total ? 8 : 2, Math.round((pt.total / trendMax) * 100))}%` }"
              >
                <div
                  v-if="pt.errors"
                  class="w-full bg-rose-500"
                  :style="{ height: `${Math.round((pt.errors / Math.max(1, pt.total)) * 100)}%` }"
                />
                <div
                  v-if="pt.total - pt.cache_hits - pt.errors > 0"
                  class="w-full bg-sky-500/75"
                  :style="{ height: `${Math.round(((pt.total - pt.cache_hits - pt.errors) / Math.max(1, pt.total)) * 100)}%` }"
                />
                <div
                  v-if="pt.cache_hits"
                  class="w-full bg-emerald-500"
                  :style="{ height: `${Math.round((pt.cache_hits / Math.max(1, pt.total)) * 100)}%` }"
                />
              </div>
            </div>
          </div>
          <div class="flex justify-between text-[10px] text-[hsl(var(--muted-foreground))]">
            <span>{{ trendPoints[0]?.bucket }}</span>
            <span>{{ trendPoints[Math.floor(trendPoints.length / 2)]?.bucket }}</span>
            <span>{{ trendPoints[trendPoints.length - 1]?.bucket }}</span>
          </div>
          <div v-if="driveEntries.length || clientEntries.length" class="flex flex-wrap gap-1.5 border-t border-[hsl(var(--border))] pt-2 text-[11px]">
            <span v-for="[k, v] in driveEntries" :key="`d-${k}`" class="rounded bg-[hsl(var(--muted))]/70 px-2 py-0.5">
              网盘 {{ k }}: <b>{{ v }}</b>
            </span>
            <span v-for="[k, v] in clientEntries" :key="`c-${k}`" class="rounded bg-[hsl(var(--primary))]/10 px-2 py-0.5 text-[hsl(var(--primary))]">
              端 {{ k }}: <b>{{ v }}</b>
            </span>
          </div>
        </div>
      </div>

      <!-- 热点影片 Top 10 -->
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 lg:col-span-2">
        <div class="mb-3 flex items-center gap-1.5 text-sm font-semibold">
          <Flame class="h-4 w-4 text-amber-500" />
          <span>热点影片 Top {{ hotItems.length || 10 }}</span>
        </div>
        <div v-if="!hotItems.length" class="py-10 text-center text-xs text-[hsl(var(--muted-foreground))]">窗口内暂无热点播放影片</div>
        <div v-else class="space-y-2">
          <div v-for="(item, idx) in hotItems" :key="item.title" class="space-y-1 text-xs">
            <div class="flex items-center justify-between gap-2">
              <div class="flex min-w-0 items-center gap-1.5">
                <span
                  class="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded-full text-[10px] font-bold"
                  :class="idx < 3 ? 'bg-amber-500/20 text-amber-600' : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'"
                >
                  {{ idx + 1 }}
                </span>
                <span class="truncate font-medium" :title="item.file_path || item.title">{{ item.title }}</span>
              </div>
              <span class="shrink-0 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
                <b>{{ item.plays }}</b> 次 · {{ item.avg_ms }}ms
              </span>
            </div>
            <div class="h-1.5 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]/60">
              <div
                class="h-full rounded-full bg-[hsl(var(--primary))]"
                :style="{ width: `${Math.max(6, Math.round((item.plays / hotMaxPlays) * 100))}%` }"
              />
            </div>
          </div>
        </div>
      </div>
    </div>

    <div class="overflow-x-auto overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
      <div v-if="!playbackRecords.length" class="py-12 text-center text-xs text-[hsl(var(--muted-foreground))]">暂无 302 播放记录</div>
      <table v-else class="mp-table w-full text-xs">
        <thead class="bg-[hsl(var(--muted))]/60 text-left text-[hsl(var(--muted-foreground))]">
          <tr>
            <th class="px-3 py-2">时间</th>
            <th class="px-3 py-2">路由 / 影片</th>
            <th class="px-3 py-2">模式 / 网盘</th>
            <th class="px-3 py-2">命中</th>
            <th class="px-3 py-2">总耗时</th>
            <th class="px-3 py-2">状态 / 错误</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="r in playbackRecords" :key="r.id" class="border-t border-[hsl(var(--border))]">
            <td class="px-3 py-2">{{ formatTime(r.created_at) }}</td>
            <td class="max-w-[260px] truncate px-3 py-2 font-mono">{{ r.media_title || r.file_path || r.route }}</td>
            <td class="px-3 py-2">{{ r.proxy_mode }} / {{ r.seed_source_drive || '—' }}</td>
            <td class="px-3 py-2"><span class="pill" :class="r.cache_hit ? 'pill--success' : 'pill--muted'">{{ r.cache_hit ? 'HIT' : 'MISS' }}</span></td>
            <td class="px-3 py-2">{{ r.total_ms }} ms</td>
            <td class="px-3 py-2">{{ r.error_stage ? `${r.error_stage}: ${r.error_reason || ''}` : r.status_code }}</td>
          </tr>
        </tbody>
      </table>
      <div
        v-if="playbackTotal > playbackPageSize"
        class="flex items-center justify-between border-t border-[hsl(var(--border))] px-3 py-2 text-xs text-[hsl(var(--muted-foreground))]"
      >
        <span>共 {{ playbackTotal }} 条 · 第 {{ playbackPage }} / {{ Math.max(1, Math.ceil(playbackTotal / playbackPageSize)) }} 页</span>
        <div class="flex items-center gap-2">
          <Button variant="outline" size="sm" :disabled="playbackPage <= 1 || loading" @click="goPlaybackPage(playbackPage - 1)">上一页</Button>
          <Button variant="outline" size="sm" :disabled="playbackPage * playbackPageSize >= playbackTotal || loading" @click="goPlaybackPage(playbackPage + 1)">下一页</Button>
        </div>
      </div>
    </div>
  </div>
</template>
