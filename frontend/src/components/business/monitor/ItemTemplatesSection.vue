<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import {
  BookmarkPlus,
  CheckCircle2,
  CopyPlus,
  Eye,
  RefreshCw,
  Trash2,
  TriangleAlert,
  X,
} from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Skeleton } from '@/components/ui/skeleton'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import {
  deleteItemTemplate,
  fetchItemTemplateDetail,
  fetchItemTemplates,
  instantiateItemTemplate,
  type ItemTemplateDetail,
  type ItemTemplateInstantiateResult,
  type ItemTemplateSummary,
} from '@/api/opsCenter'
import { useToast } from '@/composables/useToast'
import { useAuthStore } from '@/stores/auth'
import { TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'

const { toast } = useToast()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))

const loading = ref(false)
const templates = ref<ItemTemplateSummary[]>([])
const detailModal = ref<ItemTemplateDetail | null>(null)

const instantiateModal = reactive<{
  open: boolean
  tpl: ItemTemplateSummary | null
  count: number
  name_pattern: string
  dir_path_override: string
  target_root_override: string
  enable: boolean
  submitting: boolean
  result: ItemTemplateInstantiateResult | null
}>({
  open: false,
  tpl: null,
  count: 3,
  name_pattern: '{template} - {idx}',
  dir_path_override: '',
  target_root_override: '',
  enable: false,
  submitting: false,
  result: null,
})

const SECTION_LABELS: Record<string, string> = {
  drama_task: '追剧任务',
  monitor_source: '监控源',
  organize_task: '整理任务',
  workflow: '工作流',
}

async function loadTemplates() {
  if (!canWrite.value) return
  loading.value = true
  try {
    templates.value = await fetchItemTemplates()
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载任务模板列表失败'))
  } finally {
    loading.value = false
  }
}

async function openDetail(row: ItemTemplateSummary) {
  try {
    detailModal.value = await fetchItemTemplateDetail(row.id)
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载模板详情失败'))
  }
}

function openInstantiate(row: ItemTemplateSummary) {
  instantiateModal.tpl = row
  instantiateModal.count = 3
  instantiateModal.name_pattern = '{template} - {idx}'
  instantiateModal.dir_path_override = ''
  instantiateModal.target_root_override = ''
  instantiateModal.enable = false
  instantiateModal.result = null
  instantiateModal.open = true
}

async function submitInstantiate() {
  if (!instantiateModal.tpl) return
  const cnt = Math.max(1, Math.min(20, Number(instantiateModal.count) || 1))
  instantiateModal.submitting = true
  try {
    const res = await instantiateItemTemplate(instantiateModal.tpl.id, {
      count: cnt,
      name_pattern: instantiateModal.name_pattern.trim() || '{template} - {idx}',
      dir_path_override: instantiateModal.dir_path_override.trim() || null,
      target_root_override: instantiateModal.target_root_override.trim() || null,
      enable: Boolean(instantiateModal.enable),
    })
    instantiateModal.result = res
    toast.success(`批量实例化完成：成功 ${res.created.length} 组，跳过 ${res.skipped.length} 项`)
  } catch (err) {
    toast.error(extractErrorMessage(err, '批量实例化模板失败'))
  } finally {
    instantiateModal.submitting = false
  }
}

async function handleDelete(row: ItemTemplateSummary) {
  try {
    await deleteItemTemplate(row.id)
    toast.success(`已删除模板「${row.name}」（不影响已实例化对象）`)
    await loadTemplates()
  } catch (err) {
    toast.error(extractErrorMessage(err, '删除模板失败'))
  }
}

onMounted(() => {
  void loadTemplates()
})
</script>

<template>
  <div class="space-y-4">
    <div class="flex flex-wrap items-start justify-between gap-3 rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.22)] px-4 py-3 text-xs">
      <div class="min-w-0 flex-1 space-y-1">
        <div class="font-medium text-[hsl(var(--foreground))]">
          什么是「任务模板」？—— 配置蓝图与批量复制器（本身不会自动运行）
        </div>
        <p class="text-[hsl(var(--muted-foreground))] leading-relaxed">
          与自动串联干活的<strong>「工作流」</strong>不同，「任务模板」只是一份可复用的配置蓝图，用来一键批量新建 1~20 份同类配置（默认停用并自动错峰防撞车）：
        </p>
        <div class="flex flex-wrap gap-x-4 gap-y-1 text-[11px] text-[hsl(var(--muted-foreground))]">
          <span><strong class="text-[hsl(var(--foreground))]">① 套用官方套装</strong>：对内置「电影 / 剧集 / 综艺 / 离线磁力 / 本地目录」点「新建 N 份（一般填 1）」，再去对应页面补填链接并启用</span>
          <span><strong class="text-[hsl(var(--foreground))]">② 沉淀自己的配置</strong>：在「追剧任务」「监控源」「整理任务」「工作流」点「另存为模板」即可收藏复用</span>
        </div>
      </div>
      <Button variant="outline" size="sm" class="shrink-0" :disabled="loading" @click="loadTemplates">
        <RefreshCw class="mr-1.5 h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
        刷新模板
      </Button>
    </div>

    <div class="overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
      <div v-if="loading && !templates.length" class="space-y-2 p-4">
        <Skeleton v-for="i in 3" :key="i" class="h-10 w-full" />
      </div>
      <div v-else-if="!templates.length" class="px-4 py-14 text-center">
        <BookmarkPlus class="mx-auto h-8 w-8 text-[hsl(var(--muted-foreground))]" />
        <p class="mt-3 text-sm text-[hsl(var(--muted-foreground))]">
          还没有任务套装模板。可在监控源、整理任务、追剧任务或工作流中点击「另存为模板」。
        </p>
      </div>
      <div v-else class="overflow-x-auto">
        <table class="mp-table-lg w-full text-sm">
          <thead class="bg-[hsl(var(--muted))]/60 text-xs uppercase tracking-wide text-[hsl(var(--muted-foreground))]">
            <tr>
              <th class="px-3 py-2.5 text-left font-medium">ID</th>
              <th class="px-3 py-2.5 text-left font-medium">模板名称</th>
              <th class="px-3 py-2.5 text-left font-medium">包含套装</th>
              <th class="px-3 py-2.5 text-left font-medium">说明</th>
              <th class="px-3 py-2.5 text-left font-medium">创建时间</th>
              <th class="px-3 py-2.5 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="row in templates"
              :key="row.id"
              class="border-t border-[hsl(var(--border))] transition-colors hover:bg-[hsl(var(--muted))]/30"
            >
              <td class="px-3 py-2.5 text-[hsl(var(--muted-foreground))]">{{ row.id }}</td>
              <td class="px-3 py-2.5 font-medium">{{ row.name }}</td>
              <td class="px-3 py-2.5">
                <div class="flex flex-wrap gap-1">
                  <span v-for="sec in row.sections" :key="sec" class="pill pill--accent text-[11px]">
                    {{ SECTION_LABELS[sec] || sec }}
                  </span>
                </div>
              </td>
              <td class="max-w-[260px] truncate px-3 py-2.5 text-xs text-[hsl(var(--muted-foreground))]">
                {{ row.description || '—' }}
              </td>
              <td class="px-3 py-2.5 text-xs text-[hsl(var(--muted-foreground))]">{{ formatTime(row.created_at) }}</td>
              <td class="px-3 py-2.5">
                <div class="flex items-center justify-end gap-1">
                  <Button variant="outline" size="sm" :disabled="!canWrite" @click="openInstantiate(row)">
                    <CopyPlus class="mr-1 h-3.5 w-3.5" />
                    新建 N 份
                  </Button>
                  <Button variant="ghost" size="sm" @click="openDetail(row)">
                    <Eye class="mr-1 h-3.5 w-3.5" />
                    详情
                  </Button>
                  <Button variant="ghost" size="sm" class="text-[hsl(var(--destructive))]" :disabled="!canWrite" @click="handleDelete(row)">
                    <Trash2 class="mr-1 h-3.5 w-3.5" />
                    删除
                  </Button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 模板详情弹窗 -->
    <Teleport to="body">
      <div
        v-if="detailModal"
        class="fixed inset-0 z-50 flex items-center justify-center bg-black/55 p-4"
        @click.self="detailModal = null"
      >
        <div class="max-h-[85vh] w-full max-w-2xl overflow-y-auto rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-2xl space-y-3">
          <div class="flex items-center justify-between">
            <h3 class="text-base font-semibold">模板配置：{{ detailModal.name }}</h3>
            <button type="button" class="rounded-lg p-1 hover:bg-[hsl(var(--muted))]" @click="detailModal = null">
              <X class="h-4 w-4" />
            </button>
          </div>
          <pre class="max-h-[60vh] overflow-auto rounded-xl bg-[hsl(var(--muted))]/50 p-3 font-mono text-xs">{{ JSON.stringify(detailModal.payload, null, 2) }}</pre>
        </div>
      </div>
    </Teleport>

    <!-- 批量实例化 N 份弹窗 -->
    <Teleport to="body">
      <div
        v-if="instantiateModal.open && instantiateModal.tpl"
        class="fixed inset-0 z-50 flex items-center justify-center bg-black/55 p-4"
        @click.self="instantiateModal.open = false"
      >
        <div class="max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-2xl space-y-4">
          <div class="flex items-center justify-between border-b border-[hsl(var(--border))] pb-3">
            <div>
              <h3 class="text-base font-semibold">一键新建 N 份：{{ instantiateModal.tpl.name }}</h3>
              <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
                支持变量 <code>{template}</code>、<code>{idx}</code>、<code>{date}</code>；每条独立提交，重名自动加后缀。
              </p>
            </div>
            <button type="button" class="rounded-lg p-1 hover:bg-[hsl(var(--muted))]" @click="instantiateModal.open = false">
              <X class="h-4 w-4" />
            </button>
          </div>

          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2 text-xs">
            <label class="space-y-1">
              <span class="font-medium">新建份数（1~20）</span>
              <Input v-model.number="instantiateModal.count" type="number" min="1" max="20" />
            </label>
            <label class="space-y-1">
              <span class="font-medium">名称模板</span>
              <Input v-model="instantiateModal.name_pattern" placeholder="{template} - {idx}" />
              <span class="block text-[11px] text-[hsl(var(--muted-foreground))]">
                可用变量：<code>{template}</code> 模板名、<code>{idx}</code> 序号、<code>{date}</code> 日期、<code>{src}</code> 来源名
              </span>
            </label>
            <label class="space-y-1">
              <span class="font-medium">覆盖源目录（可选）</span>
              <Input v-model="instantiateModal.dir_path_override" placeholder="留空沿用模板目录，如 /转存目录/批次{idx}" />
            </label>
            <label class="space-y-1">
              <span class="font-medium">覆盖目标根（可选）</span>
              <Input v-model="instantiateModal.target_root_override" placeholder="留空沿用模板目标根，如 /媒体库" />
            </label>
          </div>

          <div class="flex items-center justify-between rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/25 px-3 py-2 text-xs">
            <div>
              <div class="font-medium">实例化后立即启用</div>
              <div class="text-[11px] text-[hsl(var(--muted-foreground))]">默认停用便于先核对；开启后工作流 Cron 会自动错峰避开整点</div>
            </div>
            <ToggleSwitch v-model="instantiateModal.enable" />
          </div>

          <div class="flex justify-end gap-2">
            <Button variant="outline" size="sm" @click="instantiateModal.open = false">关闭</Button>
            <Button size="sm" :disabled="instantiateModal.submitting" @click="submitInstantiate">
              <CopyPlus class="mr-1.5 h-3.5 w-3.5" />
              {{ instantiateModal.submitting ? '创建中...' : `开始新建 ${instantiateModal.count} 份` }}
            </Button>
          </div>

          <!-- 结果表 -->
          <div v-if="instantiateModal.result" class="space-y-3 border-t border-[hsl(var(--border))] pt-3 text-xs">
            <div v-if="instantiateModal.result.warnings?.length" class="rounded-xl border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-amber-700 dark:text-amber-300">
              <div v-for="(w, wi) in instantiateModal.result.warnings" :key="wi">⚠ {{ w }}</div>
            </div>
            <div class="flex items-center gap-3 font-medium">
              <span class="inline-flex items-center gap-1 text-emerald-600 dark:text-emerald-400">
                <CheckCircle2 class="h-4 w-4" />
                成功 {{ instantiateModal.result.created.length }} 组
              </span>
              <span v-if="instantiateModal.result.skipped.length" class="inline-flex items-center gap-1 text-amber-600 dark:text-amber-400">
                <TriangleAlert class="h-4 w-4" />
                跳过 {{ instantiateModal.result.skipped.length }} 项
              </span>
            </div>

            <div v-if="instantiateModal.result.created.length" class="overflow-x-auto rounded-xl border border-[hsl(var(--border))]">
              <table class="w-full text-left text-xs">
                <thead class="bg-[hsl(var(--muted))]/50 text-[11px] text-[hsl(var(--muted-foreground))]">
                  <tr>
                    <th class="px-2.5 py-2">#</th>
                    <th class="px-2.5 py-2">名称</th>
                    <th class="px-2.5 py-2">追剧ID</th>
                    <th class="px-2.5 py-2">源ID</th>
                    <th class="px-2.5 py-2">整理ID</th>
                    <th class="px-2.5 py-2">工作流ID / Cron</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="c in instantiateModal.result.created" :key="c.index" class="border-t border-[hsl(var(--border))]">
                    <td class="px-2.5 py-1.5">{{ c.index }}</td>
                    <td class="px-2.5 py-1.5 font-medium">{{ c.name }}</td>
                    <td class="px-2.5 py-1.5 font-mono">{{ c.task_id ?? '—' }}</td>
                    <td class="px-2.5 py-1.5 font-mono">{{ c.source_id ?? '—' }}</td>
                    <td class="px-2.5 py-1.5 font-mono">{{ c.organize_task_id ?? '—' }}</td>
                    <td class="px-2.5 py-1.5 font-mono">
                      {{ c.workflow_id ?? '—' }}
                      <span v-if="c.crontab" class="ml-1 text-[hsl(var(--muted-foreground))]">({{ c.crontab }})</span>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>

            <div v-if="instantiateModal.result.skipped.length" class="space-y-1 rounded-xl border border-amber-500/30 bg-amber-500/10 p-2.5">
              <div class="font-medium text-amber-700 dark:text-amber-300">跳过明细</div>
              <div v-for="(s, i) in instantiateModal.result.skipped" :key="i" class="font-mono text-[11px]">
                #{{ s.index }} [{{ s.kind }}] {{ s.name }}：{{ s.reason }}
              </div>
            </div>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>
