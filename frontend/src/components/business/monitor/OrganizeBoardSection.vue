<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { Check, CheckSquare, LayoutGrid, Loader2, RefreshCw, SkipForward, Sparkles } from 'lucide-vue-next'
import IdentifyOverrideDrawer from './IdentifyOverrideDrawer.vue'
import {
  batchOverridePlanItems,
  fetchOrganizeRunBoard,
  fetchOrganizeTaskRuns,
  fetchOrganizeTasks,
  overridePlanItem,
} from '@/api/monitorOrganize'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useToast } from '@/composables/useToast'
import { TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'
import { useAuthStore } from '@/stores/auth'
import type { OrganizePlanItem, OrganizeRunItem, OrganizeTaskItem, RunBoardResult } from '@/types/monitorOrganize'

const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.length === 0 || auth.permissions.includes(TASK_WRITE))
const { toast } = useToast()

const tasks = ref<OrganizeTaskItem[]>([])
const runs = ref<OrganizeRunItem[]>([])
const selectedTaskId = ref<number | null>(null)
const selectedRunId = ref<number | null>(null)
const board = ref<RunBoardResult | null>(null)
const loading = ref(false)
const onlyNeedsConfirm = ref(false)
const selectedIds = ref<number[]>([])

const editingItem = ref<OrganizePlanItem | null>(null)
const editForm = reactive({
  title: '',
  year: '' as string | number,
  season: '' as string | number,
  episode: '' as string | number,
  tmdb_id: '' as string | number,
  category: '',
  note: '',
  skip: false,
})
const savingEdit = ref(false)
const identifyDrawer = reactive({
  open: false,
  item: null as OrganizePlanItem | null,
})

function openIdentifyDrawer(item: OrganizePlanItem) {
  identifyDrawer.item = item
  identifyDrawer.open = true
}

async function loadTasks() {
  loading.value = true
  try {
    tasks.value = await fetchOrganizeTasks()
    if (tasks.value.length && !selectedTaskId.value) {
      selectedTaskId.value = tasks.value[0].id
      await loadRuns()
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载整理任务失败'))
  } finally {
    loading.value = false
  }
}

async function loadRuns() {
  if (!selectedTaskId.value) return
  loading.value = true
  try {
    runs.value = await fetchOrganizeTaskRuns(selectedTaskId.value, 20)
    selectedRunId.value = runs.value[0]?.id ?? null
    if (selectedRunId.value) await loadBoard()
    else board.value = null
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载运行记录失败'))
  } finally {
    loading.value = false
  }
}

async function loadBoard() {
  if (!selectedTaskId.value || !selectedRunId.value) return
  loading.value = true
  selectedIds.value = []
  try {
    board.value = await fetchOrganizeRunBoard(selectedTaskId.value, selectedRunId.value)
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载计划校对列表失败'))
  } finally {
    loading.value = false
  }
}

const filteredWorks = computed(() => {
  const works = board.value?.works || []
  if (!onlyNeedsConfirm.value) return works
  return works.filter((w) => w.needs_confirm > 0 || w.quality_flags.length > 0)
})

function toggleSelect(id: number) {
  const idx = selectedIds.value.indexOf(id)
  if (idx >= 0) selectedIds.value.splice(idx, 1)
  else selectedIds.value.push(id)
}

function openEdit(item: OrganizePlanItem) {
  editingItem.value = item
  editForm.title = item.title || ''
  editForm.year = item.year ?? ''
  editForm.season = item.season ?? ''
  editForm.episode = item.episode ?? ''
  editForm.tmdb_id = item.tmdb_id ?? ''
  editForm.category = item.category || ''
  editForm.note = ''
  editForm.skip = item.status === 'skipped'
}

async function submitEdit() {
  if (!editingItem.value || !selectedTaskId.value || !selectedRunId.value) return
  savingEdit.value = true
  try {
    await overridePlanItem(selectedTaskId.value, selectedRunId.value, editingItem.value.id, {
      title: editForm.title.trim() || undefined,
      year: editForm.year !== '' ? Number(editForm.year) : undefined,
      season: editForm.season !== '' ? Number(editForm.season) : undefined,
      episode: editForm.episode !== '' ? Number(editForm.episode) : undefined,
      tmdb_id: editForm.tmdb_id !== '' ? Number(editForm.tmdb_id) : undefined,
      category: editForm.category.trim() || undefined,
      skip: editForm.skip,
      locked: true,
      note: editForm.note.trim() || undefined,
    })
    toast.success('人工复核修正已锁定保存')
    editingItem.value = null
    await loadBoard()
  } catch (err) {
    toast.error(extractErrorMessage(err, '保存人工修正失败'))
  } finally {
    savingEdit.value = false
  }
}

async function batchSkip(skip: boolean) {
  if (!selectedIds.value.length || !selectedTaskId.value || !selectedRunId.value) return
  try {
    const res = await batchOverridePlanItems(selectedTaskId.value, selectedRunId.value, {
      item_ids: [...selectedIds.value],
      skip,
      locked: true,
    })
    toast.success(`已批量更新 ${res.updated} 项`)
    await loadBoard()
  } catch (err) {
    toast.error(extractErrorMessage(err, '批量操作失败'))
  }
}

onMounted(() => void loadTasks())
</script>

<template>
  <div class="space-y-4">
    <!-- 计划校对使用说明卡 -->
    <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.22)] px-4 py-3 text-xs space-y-1.5">
      <div class="font-medium text-[hsl(var(--foreground))]">
        什么是「计划校对」？—— 按作品分组审单与人工纠偏工作台
      </div>
      <p class="text-[hsl(var(--muted-foreground))] leading-relaxed">
        用于检查整理任务生成的入库计划，集中处理识别存疑（<code class="rounded bg-[hsl(var(--muted))] px-1">needs_confirm</code>）或错配的文件。全自动识别准确时可不用理会；遇复杂目录或怕移错时按以下 3 步使用：
      </p>
      <div class="flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-[hsl(var(--muted-foreground))]">
        <span><strong class="text-[hsl(var(--foreground))]">① 生成计划</strong>：先在「整理任务」点一次「生成计划」</span>
        <span><strong class="text-[hsl(var(--foreground))]">② 筛出待确认并纠正</strong>：勾选下方「仅看人工复核队列」，点「纠正」重搜 TMDB 或点「人工复核」锁定季/集/跳过</span>
        <span><strong class="text-[hsl(var(--foreground))]">③ 正式执行</strong>：校对满意后回到「整理任务」点「执行」</span>
      </div>
    </div>

    <div class="flex flex-wrap items-center gap-2 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3.5">
      <select
        v-model="selectedTaskId"
        class="h-9 rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-xs"
        @change="loadRuns"
      >
        <option :value="null" disabled>选择整理任务</option>
        <option v-for="t in tasks" :key="t.id" :value="t.id">#{{ t.id }} {{ t.name }}</option>
      </select>
      <select
        v-model="selectedRunId"
        class="h-9 rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-xs"
        @change="loadBoard"
      >
        <option :value="null" disabled>选择运行记录</option>
        <option v-for="r in runs" :key="r.id" :value="r.id">
          Run #{{ r.id }} ({{ r.mode }} · {{ r.status }} · {{ formatTime(r.started_at) }})
        </option>
      </select>
      <label class="inline-flex items-center gap-1.5 text-xs cursor-pointer">
        <input v-model="onlyNeedsConfirm" type="checkbox" class="rounded" />
        仅看人工复核队列
      </label>
      <div class="ml-auto flex items-center gap-2">
        <Button v-if="selectedIds.length && canWrite" size="sm" variant="outline" @click="batchSkip(true)">
          <SkipForward class="mr-1 h-3.5 w-3.5" />
          批量跳过 ({{ selectedIds.length }})
        </Button>
        <Button v-if="selectedIds.length && canWrite" size="sm" variant="outline" @click="batchSkip(false)">
          <CheckSquare class="mr-1 h-3.5 w-3.5" />
          批量恢复
        </Button>
        <Button size="sm" variant="outline" :disabled="loading" @click="loadBoard">
          <RefreshCw class="mr-1 h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
          刷新列表
        </Button>
      </div>
    </div>

    <div v-if="board" class="grid grid-cols-2 gap-3 sm:grid-cols-4">
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3">
        <div class="text-xs text-[hsl(var(--muted-foreground))]">总文件 / 作品数</div>
        <div class="mt-1 text-base font-bold">{{ board.precheck.total }} / {{ board.works.length }}</div>
      </div>
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3">
        <div class="text-xs text-[hsl(var(--muted-foreground))]">待人工确认</div>
        <div class="mt-1 text-base font-bold text-amber-500">{{ board.precheck.needs_confirm }}</div>
      </div>
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3">
        <div class="text-xs text-[hsl(var(--muted-foreground))]">TMDB 未命中</div>
        <div class="mt-1 text-base font-bold text-rose-500">{{ (board.precheck as any).tmdb_unmatched ?? board.precheck.unmatched }}</div>
      </div>
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3">
        <div class="text-xs text-[hsl(var(--muted-foreground))]">已人工锁定</div>
        <div class="mt-1 text-base font-bold text-emerald-500">{{ board.precheck.override_count }}</div>
      </div>
    </div>

    <div v-if="!filteredWorks.length" class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-4 py-14 text-center text-sm text-[hsl(var(--muted-foreground))]">
      <LayoutGrid class="mx-auto mb-2 h-8 w-8 opacity-60" />
      {{ board ? '当前筛选条件下没有需要校对的作品' : '暂无计划数据：请先在「整理任务」点一次「生成计划」，即可在此按作品核对与纠正' }}
    </div>

    <div v-else class="space-y-3">
      <div
        v-for="work in filteredWorks"
        :key="work.work_key"
        class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 space-y-3"
      >
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-2">
            <span class="font-semibold text-sm text-[hsl(var(--foreground))]">{{ work.title }}</span>
            <span v-if="work.year" class="text-xs text-[hsl(var(--muted-foreground))]">({{ work.year }})</span>
            <span v-if="work.tmdb_id" class="rounded bg-[hsl(var(--primary)/0.14)] px-1.5 py-0.5 font-mono text-[11px] text-[hsl(var(--primary))]">
              TMDB {{ work.tmdb_id }}
            </span>
            <span v-if="work.category" class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[11px]">{{ work.category }}</span>
          </div>
          <div class="text-xs text-[hsl(var(--muted-foreground))]">
            {{ work.file_count }} 个文件 · 待确认 {{ work.needs_confirm }} · 已锁定 {{ work.override_count }}
          </div>
        </div>

        <div v-for="season in work.seasons" :key="season.season" class="space-y-1.5">
          <div class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
            {{ season.season >= 0 ? `Season ${String(season.season).padStart(2, '0')}` : '电影条目' }}
          </div>
          <div
            v-for="it in season.items"
            :key="it.id"
            class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.3)] px-3 py-2 text-xs"
          >
            <div class="flex min-w-0 items-center gap-2">
              <input
                type="checkbox"
                :checked="selectedIds.includes(it.id)"
                class="rounded"
                @change="toggleSelect(it.id)"
              />
              <div class="min-w-0">
                <div class="truncate font-medium text-[hsl(var(--foreground))]">{{ it.origin_name }}</div>
                <div class="truncate text-[11px] text-[hsl(var(--muted-foreground))]">
                  → {{ it.target_dir }}/{{ it.target_name }}
                  <span v-if="it.reason" class="ml-1 text-amber-500">· {{ it.reason }}</span>
                </div>
              </div>
            </div>
            <div class="flex shrink-0 items-center gap-2">
              <span
                class="rounded-full px-2 py-0.5 text-[11px]"
                :class="it.status === 'needs_confirm' ? 'bg-amber-500/15 text-amber-500' : it.status === 'skipped' ? 'bg-slate-500/15 text-slate-400' : 'bg-emerald-500/15 text-emerald-500'"
              >
                {{ it.status }}
              </span>
              <Button
                v-if="canWrite && it.status === 'needs_confirm'"
                size="sm"
                variant="outline"
                class="border-amber-500/45 text-amber-600 hover:bg-amber-500/10 dark:text-amber-300"
                @click="openIdentifyDrawer(it)"
              >
                <Sparkles class="mr-1 h-3 w-3" />
                纠正
              </Button>
              <Button v-if="canWrite" size="sm" variant="outline" @click="openEdit(it)">人工复核</Button>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- Inline Edit Modal -->
    <Teleport to="body">
      <div
        v-if="editingItem"
        role="dialog"
        aria-modal="true"
        class="fixed inset-0 z-[85] flex items-end justify-center bg-black/45 p-2 backdrop-blur-[4px] sm:items-center sm:p-5"
        @click.self="editingItem = null"
      >
        <div class="modal-surface w-full max-w-lg rounded-[24px] p-5 space-y-3 sm:rounded-[28px]">
          <div class="text-[15px] font-semibold text-[hsl(var(--foreground))]">人工复核并锁定：{{ editingItem.origin_name }}</div>
          <div class="grid gap-3 sm:grid-cols-2">
            <label class="block text-xs">
              <span class="text-[hsl(var(--muted-foreground))]">标题</span>
              <Input v-model="editForm.title" class="mt-1" />
            </label>
            <label class="block text-xs">
              <span class="text-[hsl(var(--muted-foreground))]">TMDB ID</span>
              <Input v-model="editForm.tmdb_id" type="number" class="mt-1" />
            </label>
            <label class="block text-xs">
              <span class="text-[hsl(var(--muted-foreground))]">年份</span>
              <Input v-model="editForm.year" type="number" class="mt-1" />
            </label>
            <label class="block text-xs">
              <span class="text-[hsl(var(--muted-foreground))]">分类名</span>
              <Input v-model="editForm.category" class="mt-1" />
            </label>
            <label class="block text-xs">
              <span class="text-[hsl(var(--muted-foreground))]">季（Season）</span>
              <Input v-model="editForm.season" type="number" class="mt-1" />
            </label>
            <label class="block text-xs">
              <span class="text-[hsl(var(--muted-foreground))]">集（Episode）</span>
              <Input v-model="editForm.episode" type="number" class="mt-1" />
            </label>
          </div>
          <label class="inline-flex items-center gap-2 text-xs cursor-pointer">
            <input v-model="editForm.skip" type="checkbox" class="rounded" />
            跳过此文件（不参与执行）
          </label>
          <div class="flex justify-end gap-2 pt-2">
            <Button size="sm" variant="outline" class="rounded-full" @click="editingItem = null">取消</Button>
            <Button size="sm" class="rounded-full" :disabled="savingEdit" @click="submitEdit">
              <Loader2 v-if="savingEdit" class="mr-1 h-3.5 w-3.5 animate-spin" />
              <Check v-else class="mr-1 h-3.5 w-3.5" />
              保存并锁定
            </Button>
          </div>
        </div>
      </div>
    </Teleport>

    <IdentifyOverrideDrawer
      :open="identifyDrawer.open"
      :item="identifyDrawer.item"
      @close="identifyDrawer.open = false"
      @saved="loadBoard"
    />
  </div>
</template>
