<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ChevronDown, ChevronRight, RefreshCw, X } from 'lucide-vue-next'

import { fetchMediaRefreshLogs } from '@/api/mediaTargets'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'
import type { MediaRefreshLogItem, MediaTargetItem } from '@/types/mediaTargets'

const props = defineProps<{
  open: boolean
  target: MediaTargetItem | null
}>()

const emit = defineEmits<{ close: [] }>()

const LOG_LIMIT = 50

const logs = ref<MediaRefreshLogItem[]>([])
const loading = ref(false)
const loadError = ref('')
const expandedId = ref<number | null>(null)

const title = computed(() => (props.target ? `刷新日志 · ${props.target.name}` : '刷新日志'))

const successCount = computed(() => logs.value.filter((item) => item.success).length)

function triggerText(trigger?: string | null): string {
  if (trigger === 'post_process') return '整理后自动'
  if (trigger === 'manual') return '手动'
  if (trigger === 'strm_auto' || trigger === 'strm_sync') return 'STRM 增量自动'
  if (trigger === '115_life_delta') return '115 生活事件'
  return trigger || '—'
}

function parseDetailObj(detail?: unknown): Record<string, any> | null {
  if (!hasDetail(detail)) return null
  if (typeof detail === 'object' && !Array.isArray(detail)) return detail as Record<string, any>
  if (typeof detail === 'string') {
    try {
      const parsed = JSON.parse(detail)
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) return parsed
    } catch {
      return null
    }
  }
  return null
}

function hasDetail(detail?: unknown): boolean {
  if (detail === null || detail === undefined) return false
  if (typeof detail === 'string') return Boolean(detail.trim())
  return true
}

function prettyDetail(detail?: unknown): string {
  if (!hasDetail(detail)) return ''
  if (typeof detail === 'string') {
    try {
      return JSON.stringify(JSON.parse(detail), null, 2)
    } catch {
      return detail
    }
  }
  try {
    return JSON.stringify(detail, null, 2)
  } catch {
    return String(detail)
  }
}

async function loadLogs() {
  if (!props.target) return
  loading.value = true
  loadError.value = ''
  try {
    logs.value = await fetchMediaRefreshLogs(props.target.id, LOG_LIMIT)
  } catch (error) {
    loadError.value = extractErrorMessage(error, '加载刷新日志失败')
    logs.value = []
  } finally {
    loading.value = false
  }
}

function toggleDetail(row: MediaRefreshLogItem) {
  expandedId.value = expandedId.value === row.id ? null : row.id
}

watch(
  () => props.open,
  (open) => {
    if (!open) return
    expandedId.value = null
    void loadLogs()
  },
)
</script>

<template>
  <Teleport to="body">
    <div v-if="open" role="dialog" aria-modal="true" class="fixed inset-0 z-[82] flex items-end justify-center p-2 sm:items-center sm:p-5">
      <div class="absolute inset-0 modal-backdrop" @click="emit('close')" />
      <aside
        class="modal-surface relative z-10 flex max-h-[91dvh] w-full max-w-4xl flex-col overflow-hidden rounded-[24px] sm:max-h-[88dvh] sm:rounded-[28px]"
      >
        <header class="flex items-start justify-between gap-3 border-b border-[hsl(var(--border)/0.45)] px-5 py-4">
          <div class="min-w-0">
            <h2 class="truncate text-[15px] font-semibold tracking-tight sm:text-base">{{ title }}</h2>
            <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
              最近 {{ LOG_LIMIT }} 条，成功 {{ successCount }} / {{ logs.length }}
            </p>
          </div>
          <div class="flex shrink-0 items-center gap-1.5">
            <Button variant="outline" size="sm" class="rounded-full" :disabled="loading" @click="loadLogs">
              <RefreshCw class="mr-1 h-4 w-4" :class="loading ? 'animate-spin' : ''" />
              刷新
            </Button>
            <button
              type="button"
              class="shrink-0 rounded-full border border-[hsl(var(--border)/0.45)] bg-[hsl(var(--background)/0.45)] p-1.5 text-[hsl(var(--muted-foreground))] backdrop-blur-md transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] active:scale-95 cursor-pointer"
              aria-label="关闭"
              @click="emit('close')"
            >
              <X class="h-4 w-4" />
            </button>
          </div>
        </header>

        <div class="flex-1 space-y-4 overflow-y-auto px-5 py-4">
          <p v-if="loadError" class="rounded-lg border border-[hsl(var(--destructive))]/40 bg-[hsl(var(--destructive))]/10 px-3 py-2 text-sm text-[hsl(var(--destructive))]">
            {{ loadError }}
          </p>

          <div v-if="loading && !logs.length" class="space-y-2">
            <Skeleton v-for="index in 6" :key="index" class="h-9 w-full" />
          </div>

          <div v-else-if="!logs.length" class="rounded-xl border border-[hsl(var(--border))] px-4 py-14 text-center">
            <p class="text-sm text-[hsl(var(--muted-foreground))]">还没有刷新记录</p>
          </div>

          <div v-else class="overflow-x-auto overflow-hidden rounded-xl border border-[hsl(var(--border))]">
            <table class="mp-table w-full text-sm">
              <thead class="bg-[hsl(var(--muted))]/60 text-xs uppercase tracking-wide text-[hsl(var(--muted-foreground))]">
                <tr>
                  <th class="w-8 px-2 py-2.5" />
                  <th class="px-3 py-2.5 text-left font-medium">时间</th>
                  <th class="px-3 py-2.5 text-left font-medium">触发器</th>
                  <th class="px-3 py-2.5 text-left font-medium">结果</th>
                  <th class="px-3 py-2.5 text-left font-medium">消息</th>
                </tr>
              </thead>
              <tbody>
                <template v-for="row in logs" :key="row.id">
                  <tr
                    class="cursor-pointer border-t border-[hsl(var(--border))] transition-colors hover:bg-[hsl(var(--muted))]/30"
                    @click="toggleDetail(row)"
                  >
                    <td class="px-2 py-2.5 text-[hsl(var(--muted-foreground))]">
                      <component :is="expandedId === row.id ? ChevronDown : ChevronRight" class="h-3.5 w-3.5" />
                    </td>
                    <td class="whitespace-nowrap px-3 py-2.5 text-xs">{{ formatTime(row.created_at) }}</td>
                    <td class="px-3 py-2.5 text-xs">{{ triggerText(row.trigger) }}</td>
                    <td class="px-3 py-2.5">
                      <span class="pill" :class="row.success ? 'pill--success' : 'pill--danger'">
                        {{ row.success ? '成功' : '失败' }}
                      </span>
                    </td>
                    <td class="max-w-[360px] truncate px-3 py-2.5 text-xs" :title="row.message || ''">
                      {{ row.message || '—' }}
                    </td>
                  </tr>
                  <tr v-if="expandedId === row.id" class="border-t border-[hsl(var(--border))] bg-[hsl(var(--muted))]/20">
                    <td colspan="5" class="px-3 py-3 space-y-2.5">
                      <template v-if="parseDetailObj(row.detail)">
                        <div class="flex flex-wrap items-center gap-2 text-[11px]">
                          <span v-if="parseDetailObj(row.detail)?.source_trigger" class="rounded-full bg-sky-500/15 px-2 py-0.5 text-sky-700 dark:text-sky-300">
                            来源：{{ parseDetailObj(row.detail)?.source_trigger }}
                          </span>
                          <span v-if="parseDetailObj(row.detail)?.endpoint_used" class="rounded-full bg-violet-500/15 px-2 py-0.5 font-mono text-violet-700 dark:text-violet-300">
                            接口：{{ parseDetailObj(row.detail)?.endpoint_used }}
                          </span>
                          <span v-if="parseDetailObj(row.detail)?.http_status" class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 font-mono text-[hsl(var(--foreground))]">
                            HTTP {{ parseDetailObj(row.detail)?.http_status }}
                          </span>
                          <span v-if="parseDetailObj(row.detail)?.strm_root_dir" class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 font-mono text-[hsl(var(--muted-foreground))]">
                            STRM 根：{{ parseDetailObj(row.detail)?.strm_root_dir }}
                          </span>
                        </div>
                        <div
                          v-if="(parseDetailObj(row.detail)?.created_paths || []).length || (parseDetailObj(row.detail)?.deleted_paths || []).length"
                          class="grid gap-2 sm:grid-cols-2 text-[11px]"
                        >
                          <div v-if="(parseDetailObj(row.detail)?.created_paths || []).length" class="rounded-lg border border-emerald-500/25 bg-emerald-500/5 p-2">
                            <div class="mb-1 font-medium text-emerald-700 dark:text-emerald-300">
                              新增 / 变更目录（{{ (parseDetailObj(row.detail)?.created_paths || []).length }}）
                            </div>
                            <div
                              v-for="(cp, cIdx) in (parseDetailObj(row.detail)?.created_paths || []).slice(0, 12)"
                              :key="cIdx"
                              class="truncate font-mono text-[10px]"
                              :title="String(cp)"
                            >
                              + {{ cp }}
                            </div>
                          </div>
                          <div v-if="(parseDetailObj(row.detail)?.deleted_paths || []).length" class="rounded-lg border border-amber-500/25 bg-amber-500/5 p-2">
                            <div class="mb-1 font-medium text-amber-700 dark:text-amber-300">
                              清理 / 删除目录（{{ (parseDetailObj(row.detail)?.deleted_paths || []).length }}）
                            </div>
                            <div
                              v-for="(dp, dIdx) in (parseDetailObj(row.detail)?.deleted_paths || []).slice(0, 12)"
                              :key="dIdx"
                              class="truncate font-mono text-[10px]"
                              :title="String(dp)"
                            >
                              - {{ dp }}
                            </div>
                          </div>
                        </div>
                      </template>
                      <pre
                        v-if="hasDetail(row.detail)"
                        class="max-h-64 overflow-auto rounded-lg bg-[hsl(var(--background))] p-3 font-mono text-xs whitespace-pre-wrap"
                        >{{ prettyDetail(row.detail) }}</pre
                      >
                      <p v-else class="text-xs text-[hsl(var(--muted-foreground))]">无详情</p>
                    </td>
                  </tr>
                </template>
              </tbody>
            </table>
          </div>
        </div>
      </aside>
    </div>
  </Teleport>
</template>
