<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import {
  Database,
  FlaskConical,
  Pencil,
  Plus,
  RefreshCw,
  ScrollText,
  Search,
  Trash2,
} from 'lucide-vue-next'

import {
  createMediaTarget,
  deleteMediaTarget,
  fetchMediaTargets,
  refreshMediaTarget,
  testMediaTarget,
  updateMediaTarget,
} from '@/api/mediaTargets'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Skeleton } from '@/components/ui/skeleton'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { useToast } from '@/composables/useToast'
import { TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'
import { useAuthStore } from '@/stores/auth'
import type {
  MediaTargetCreatePayload,
  MediaTargetFormPayload,
  MediaTargetItem,
  MediaTargetUpdatePayload,
} from '@/types/mediaTargets'

import EmbySyncAndDriftCard from './EmbySyncAndDriftCard.vue'
import MediaRefreshLogsDrawer from './MediaRefreshLogsDrawer.vue'
import MediaTargetDialog from './MediaTargetDialog.vue'

const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const { toast } = useToast()
const { confirm: confirmDialog } = useConfirmDialog()

const KIND_META: Record<string, { label: string; pill: string }> = {
  emby: { label: 'Emby / Jellyfin', pill: 'pill--accent' },
  plex: { label: 'Plex', pill: 'pill--warning' },
  fnv: { label: '飞牛影视', pill: 'pill--teal' },
}

const targets = ref<MediaTargetItem[]>([])
const loading = ref(false)
const keyword = ref('')
/** 行内动作：id -> 'test' | 'refresh' | 'toggle' */
const acting = reactive<Record<number, string>>({})

const targetDialog = reactive({
  visible: false,
  saving: false,
  target: null as MediaTargetItem | null,
})

const logsDrawer = reactive({
  visible: false,
  target: null as MediaTargetItem | null,
})

const filteredTargets = computed(() => {
  const text = keyword.value.trim().toLowerCase()
  if (!text) return targets.value
  return targets.value.filter((row) =>
    [row.name, row.kind, row.url, row.library_id_or_path].some((field) =>
      String(field || '').toLowerCase().includes(text),
    ),
  )
})

function kindMeta(kind?: string | null) {
  const key = String(kind || '')
  return KIND_META[key] || { label: key || '—', pill: 'pill--muted' }
}

async function loadTargets() {
  loading.value = true
  try {
    targets.value = await fetchMediaTargets()
  } catch (error) {
    toast.error(extractErrorMessage(error, '加载媒体库目标失败'))
    targets.value = []
  } finally {
    loading.value = false
  }
}

function openDialog(row?: MediaTargetItem) {
  targetDialog.target = row || null
  targetDialog.visible = true
}

async function handleSubmit(payload: MediaTargetFormPayload) {
  targetDialog.saving = true
  try {
    if (targetDialog.target) {
      const body: MediaTargetUpdatePayload = { ...payload }
      if (!payload.token) delete body.token
      await updateMediaTarget(targetDialog.target.id, body)
      toast.success('已保存媒体库目标')
    } else {
      const body: MediaTargetCreatePayload = { ...payload }
      if (!body.token) delete body.token
      await createMediaTarget(body)
      toast.success('已新建媒体库目标')
    }
    targetDialog.visible = false
    await loadTargets()
  } catch (error) {
    toast.error(extractErrorMessage(error, '保存媒体库目标失败'))
  } finally {
    targetDialog.saving = false
  }
}

async function handleToggle(row: MediaTargetItem, enabled: boolean) {
  acting[row.id] = 'toggle'
  try {
    await updateMediaTarget(row.id, { enabled })
    row.enabled = enabled
  } catch (error) {
    toast.error(extractErrorMessage(error, '切换启用状态失败'))
  } finally {
    delete acting[row.id]
  }
}

async function handleTest(row: MediaTargetItem) {
  acting[row.id] = 'test'
  try {
    const result = await testMediaTarget(row.id)
    if (result.ok) {
      if (result.mapping_warning) {
        toast.info('连接成功（路径映射提醒）', {
          description: `${result.message || ''}；${result.mapping_warning}`,
        })
      } else {
        toast.success('连接成功', { description: result.message || '' })
      }
    } else {
      toast.error('连接失败', { description: result.message || '' })
    }
    await loadTargets()
  } catch (error) {
    toast.error(extractErrorMessage(error, '测试连接失败'))
  } finally {
    delete acting[row.id]
  }
}

async function handleRefresh(row: MediaTargetItem) {
  const ok = await confirmDialog({
    title: '刷新媒体库？',
    description: `将通知「${row.name}」扫描一次媒体库，库大的话会慢一会儿。`,
    confirmText: '刷新',
  })
  if (!ok) return
  acting[row.id] = 'refresh'
  try {
    const result = await refreshMediaTarget(row.id, {})
    if (result.ok) {
      toast.success('已触发刷新', { description: result.message || '' })
    } else {
      toast.error('刷新失败', { description: result.message || '' })
    }
    await loadTargets()
  } catch (error) {
    toast.error(extractErrorMessage(error, '刷新媒体库失败'))
  } finally {
    delete acting[row.id]
  }
}

function openLogs(row: MediaTargetItem) {
  logsDrawer.target = row
  logsDrawer.visible = true
}

async function handleDelete(row: MediaTargetItem) {
  const ok = await confirmDialog({
    title: '删除媒体库目标？',
    description: `删除「${row.name}」后，整理/洗版的自动刷新不会再指向它。`,
    confirmText: '删除',
    variant: 'destructive',
  })
  if (!ok) return
  try {
    await deleteMediaTarget(row.id)
    toast.success('已删除媒体库目标')
    await loadTargets()
  } catch (error) {
    toast.error(extractErrorMessage(error, '删除媒体库目标失败'))
  }
}

onMounted(loadTargets)
</script>

<template>
  <div class="space-y-4">
    <p class="text-xs text-[hsl(var(--muted-foreground))]">
      配置外部媒体服务器（Emby / Jellyfin / Plex / 飞牛影视）的接口地址与密钥，供监控整理、手动整理与 STRM 同步完成后自动触发精准局部刷库。
    </p>
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div class="relative w-full sm:w-72">
        <Search
          class="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[hsl(var(--muted-foreground))]"
        />
        <Input v-model="keyword" class="pl-9" placeholder="搜索名称 / 类型 / 地址" />
      </div>
      <div class="flex items-center gap-2">
        <Button variant="outline" size="sm" :disabled="loading" @click="loadTargets">
          <RefreshCw class="mr-1 h-4 w-4" :class="loading ? 'animate-spin' : ''" />
          刷新
        </Button>
        <Button size="sm" :disabled="!canWrite" @click="openDialog()">
          <Plus class="mr-1 h-4 w-4" />
          新建媒体库目标
        </Button>
      </div>
    </div>

    <div class="overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
      <div v-if="loading && !targets.length" class="space-y-2 p-4">
        <Skeleton v-for="index in 4" :key="index" class="h-9 w-full" />
      </div>
      <div v-else-if="!filteredTargets.length" class="px-4 py-14 text-center">
        <Database class="mx-auto h-8 w-8 text-[hsl(var(--muted-foreground))]" />
        <p class="mt-3 text-sm text-[hsl(var(--muted-foreground))]">
          {{ targets.length ? '没有匹配的媒体库目标' : '还没有媒体库目标，点「新建媒体库目标」开始' }}
        </p>
      </div>
      <div v-else class="overflow-x-auto">
        <table class="mp-table w-full text-xs">
          <thead class="bg-[hsl(var(--muted))]/60 text-[11px] uppercase tracking-wide text-[hsl(var(--muted-foreground))]">
            <tr>
              <th class="px-2.5 py-2 text-left font-medium">名称</th>
              <th class="px-2.5 py-2 text-left font-medium">类型</th>
              <th class="px-2.5 py-2 text-left font-medium">地址</th>
              <th class="px-2.5 py-2 text-left font-medium">库 / 路径</th>
              <th class="px-2.5 py-2 text-left font-medium">启用</th>
              <th class="px-2.5 py-2 text-left font-medium">最近测试</th>
              <th class="px-2.5 py-2 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="row in filteredTargets"
              :key="row.id"
              class="border-t border-[hsl(var(--border))] transition-colors hover:bg-[hsl(var(--muted))]/30"
            >
              <td class="max-w-[140px] truncate px-2.5 py-2 font-medium" :title="row.name">{{ row.name }}</td>
              <td class="whitespace-nowrap px-2.5 py-2">
                <span class="pill" :class="kindMeta(row.kind).pill">{{ kindMeta(row.kind).label }}</span>
              </td>
              <td
                class="max-w-[165px] truncate px-2.5 py-2 font-mono text-[11px] text-[hsl(var(--muted-foreground))]"
                :title="row.url"
              >
                {{ row.url }}
              </td>
              <td
                class="max-w-[145px] truncate px-2.5 py-2 font-mono text-[11px] text-[hsl(var(--muted-foreground))]"
                :title="row.library_id_or_path || ''"
              >
                {{ row.library_id_or_path || '—' }}
                <span v-if="row.path_prefix" class="ml-1 text-[hsl(var(--muted-foreground))]/70">
                  （前缀 {{ row.path_prefix }}）
                </span>
              </td>
              <td class="px-2.5 py-2">
                <ToggleSwitch
                  :model-value="row.enabled"
                  :disabled="!canWrite || acting[row.id] === 'toggle'"
                  @update:model-value="(value: boolean) => handleToggle(row, value)"
                />
              </td>
              <td class="whitespace-nowrap px-2.5 py-2">
                <div class="text-[11px]">{{ formatTime(row.last_test_at) }}</div>
                <span v-if="row.last_test_ok && row.last_error?.trim()" class="pill pill--warning mt-0.5" :title="row.last_error">
                  成功（有提醒）
                </span>
                <span v-else-if="row.last_test_ok" class="pill pill--success mt-0.5">成功</span>
                <span v-else-if="row.last_test_ok === false" class="pill pill--danger mt-0.5">失败</span>
                <span v-else class="pill pill--muted mt-0.5">未测试</span>
                <p
                  v-if="row.last_error?.trim()"
                  class="mt-1 max-w-64 whitespace-normal break-words text-[11px]"
                  :class="row.last_test_ok ? 'text-amber-700 dark:text-amber-300' : 'text-rose-600 dark:text-rose-400'"
                >{{ row.last_error }}</p>
              </td>
              <td class="whitespace-nowrap px-2.5 py-2">
                <div class="flex items-center justify-end gap-0.5">
                  <Button
                    variant="ghost"
                    size="sm"
                    class="h-7 px-2 text-xs"
                    :disabled="!canWrite || Boolean(acting[row.id])"
                    @click="handleTest(row)"
                  >
                    <FlaskConical class="mr-0.5 h-3 w-3" />
                    {{ acting[row.id] === 'test' ? '测试中…' : '测试' }}
                  </Button>
                  <Button
                    variant="ghost"
                    size="sm"
                    class="h-7 px-2 text-xs"
                    :disabled="!canWrite || Boolean(acting[row.id])"
                    @click="handleRefresh(row)"
                  >
                    <RefreshCw class="mr-0.5 h-3 w-3" :class="acting[row.id] === 'refresh' ? 'animate-spin' : ''" />
                    刷新
                  </Button>
                  <Button variant="ghost" size="sm" class="h-7 px-2 text-xs" @click="openLogs(row)">
                    <ScrollText class="mr-0.5 h-3 w-3" />
                    日志
                  </Button>
                  <Button variant="ghost" size="sm" class="h-7 px-2 text-xs" :disabled="!canWrite" @click="openDialog(row)">
                    <Pencil class="mr-0.5 h-3 w-3" />
                    编辑
                  </Button>
                  <Button
                    variant="ghost"
                    size="sm"
                    class="h-7 px-2 text-xs text-[hsl(var(--destructive))]"
                    :disabled="!canWrite"
                    @click="handleDelete(row)"
                  >
                    <Trash2 class="mr-0.5 h-3 w-3" />
                    删除
                  </Button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <p class="text-xs text-[hsl(var(--muted-foreground))]">
      媒体库目标用于整理 / 洗版完成后自动刷新外部媒体库。Token 只保存在后端，列表里始终显示「***」。
    </p>

    <!-- v2.40.0: Emby 双向同步（Webhook + 反向漂移一键对齐） -->
    <EmbySyncAndDriftCard />

    <MediaTargetDialog
      :open="targetDialog.visible"
      :target="targetDialog.target"
      :saving="targetDialog.saving"
      @close="targetDialog.visible = false"
      @submit="handleSubmit"
    />

    <MediaRefreshLogsDrawer
      :open="logsDrawer.visible"
      :target="logsDrawer.target"
      @close="logsDrawer.visible = false"
    />
  </div>
</template>
