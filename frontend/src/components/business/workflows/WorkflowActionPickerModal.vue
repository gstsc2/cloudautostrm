<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import {
  Bell,
  Download,
  ExternalLink,
  FolderSync,
  GitBranch,
  HardDrive,
  Search,
  ShieldCheck,
  Sparkles,
  Wrench,
} from 'lucide-vue-next'
import { fetchBuiltinExtensionModules } from '@/api/extensions'
import type { StepType } from '@/api/workflows'
import BaseModal from '@/components/ui/BaseModal.vue'
import { Button } from '@/components/ui/button'
import {
  WORKFLOW_CATEGORIES,
  WORKFLOW_CATEGORY_MAP,
  getActionsByCategory,
  searchWorkflowActions,
  type WorkflowActionSpec,
  type WorkflowCategoryId,
} from './workflowCatalogZh'

const props = withDefaults(
  defineProps<{
    open: boolean
    ptPluginEnabled?: boolean | null
  }>(),
  { ptPluginEnabled: null },
)

const emit = defineEmits<{
  close: []
  select: [type: StepType]
}>()

const router = useRouter()
const activeCategory = ref<WorkflowCategoryId>('drama_download')
const searchQuery = ref('')
const fetchedPtEnabled = ref<boolean | null>(null)

const resolvedPtEnabled = computed(() => {
  if (typeof props.ptPluginEnabled === 'boolean') return props.ptPluginEnabled
  return fetchedPtEnabled.value ?? true
})

const isSearching = computed(() => searchQuery.value.trim().length > 0)

const displayedActions = computed<WorkflowActionSpec[]>(() => {
  if (isSearching.value) {
    return searchWorkflowActions(searchQuery.value)
  }
  return getActionsByCategory(activeCategory.value)
})

const categoryCounts = computed<Record<WorkflowCategoryId, number>>(() => ({
  drama_download: getActionsByCategory('drama_download').length,
  organize_library: getActionsByCategory('organize_library').length,
  space_resilience: getActionsByCategory('space_resilience').length,
  patrol_ops: getActionsByCategory('patrol_ops').length,
  logic_notify: getActionsByCategory('logic_notify').length,
}))

const CATEGORY_ICONS: Record<WorkflowCategoryId, unknown> = {
  drama_download: Download,
  organize_library: Sparkles,
  space_resilience: HardDrive,
  patrol_ops: ShieldCheck,
  logic_notify: Bell,
}

function getActionIcon(action: WorkflowActionSpec) {
  if (action.type === 'condition_gate') return GitBranch
  if (action.type === 'cross_drive_sync_migrate') return FolderSync
  if (action.category === 'patrol_ops') return Wrench
  return CATEGORY_ICONS[action.category]
}

function isActionDisabled(action: WorkflowActionSpec): boolean {
  return Boolean(action.requiresPtPlugin && !resolvedPtEnabled.value)
}

function handleSelect(action: WorkflowActionSpec) {
  if (isActionDisabled(action)) return
  emit('select', action.type)
}

function goEnablePtExtension() {
  emit('close')
  if (typeof router?.push === 'function') {
    void router.push('/settings?section=plugins&builtin=pt_qb')
  }
}

async function detectPtPluginStatus() {
  if (typeof props.ptPluginEnabled === 'boolean') return
  try {
    const modules = await fetchBuiltinExtensionModules()
    const ptMod = modules.find((m) => m.module_key === 'pt_qb')
    fetchedPtEnabled.value = ptMod ? Boolean(ptMod.enabled) : false
  } catch {
    // 权限受限或网络抖动时不阻塞其它动作选择
  }
}

watch(
  () => props.open,
  (val) => {
    if (val) {
      searchQuery.value = ''
      void detectPtPluginStatus()
    }
  },
)

onMounted(() => {
  if (props.open) {
    void detectPtPluginStatus()
  }
})
</script>

<template>
  <BaseModal
    :open="open"
    z-class="z-[85]"
    size="xl"
    title="选择工作流动作"
    subtitle="按业务场景挑选积木，支持中文关键词即时筛选"
    @close="emit('close')"
  >
    <div class="space-y-4">
      <div class="relative">
        <Search
          class="pointer-events-none absolute left-3.5 top-1/2 size-4 -translate-y-1/2 text-[hsl(var(--muted-foreground))]"
        />
        <input
          v-model="searchQuery"
          type="search"
          aria-label="搜索中文动作"
          placeholder="搜索中文动作，如：瘦身、死链、海报、退种、备份、通知"
          class="h-10 w-full rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] pl-10 pr-4 text-sm text-[hsl(var(--foreground))] outline-none transition focus:border-[#E5B869] focus:ring-2 focus:ring-[#E5B869]/25"
        />
      </div>

      <div class="grid gap-4 md:grid-cols-[13.5rem_1fr]">
        <nav aria-label="动作分类" class="flex flex-col gap-1.5">
          <button
            v-for="cat in WORKFLOW_CATEGORIES"
            :key="cat.id"
            type="button"
            class="flex items-center justify-between gap-2 rounded-xl border px-3.5 py-2.5 text-left transition cursor-pointer"
            :class="
              !isSearching && activeCategory === cat.id
                ? 'border-[#E5B869]/70 bg-[#E5B869]/12 text-[hsl(var(--foreground))] shadow-xs'
                : 'border-transparent bg-[hsl(var(--muted)/0.35)] text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--muted)/0.7)] hover:text-[hsl(var(--foreground))]'
            "
            :aria-pressed="!isSearching && activeCategory === cat.id"
            @click="searchQuery = ''; activeCategory = cat.id"
          >
            <span class="flex min-w-0 items-center gap-2">
              <component :is="CATEGORY_ICONS[cat.id]" class="size-4 shrink-0 text-[#E5B869]" />
              <span class="truncate text-sm font-medium">{{ cat.order }}. {{ cat.label }}</span>
            </span>
            <span
              class="shrink-0 rounded-full bg-[hsl(var(--background)/0.75)] px-2 py-0.5 text-[11px] tabular-nums"
            >
              {{ categoryCounts[cat.id] }}
            </span>
          </button>
        </nav>

        <div class="min-w-0 space-y-3">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <p class="text-xs text-[hsl(var(--muted-foreground))]">
              <template v-if="isSearching">
                已匹配 {{ displayedActions.length }} 个相关动作
              </template>
              <template v-else>
                {{ WORKFLOW_CATEGORY_MAP[activeCategory].label }} ·
                {{ WORKFLOW_CATEGORY_MAP[activeCategory].shortDesc }}
              </template>
            </p>
          </div>

          <div
            v-if="displayedActions.length === 0"
            class="rounded-2xl border border-dashed border-[hsl(var(--border))] py-12 text-center text-sm text-[hsl(var(--muted-foreground))]"
          >
            未找到匹配的动作，请尝试其他中文关键词。
          </div>

          <div v-else class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div
              v-for="action in displayedActions"
              :key="action.type"
              class="flex flex-col justify-between gap-3 rounded-2xl border p-4 transition"
              :class="
                isActionDisabled(action)
                  ? 'border-dashed border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] opacity-65'
                  : 'border-[hsl(var(--border)/0.85)] bg-[hsl(var(--card))] hover:border-[#E5B869] hover:shadow-xs'
              "
            >
              <button
                type="button"
                class="flex flex-1 flex-col gap-2 text-left"
                :class="isActionDisabled(action) ? 'cursor-not-allowed' : 'cursor-pointer'"
                :disabled="isActionDisabled(action)"
                @click="handleSelect(action)"
              >
                <div class="flex items-start justify-between gap-2">
                  <span
                    class="inline-flex size-8 shrink-0 items-center justify-center rounded-xl"
                    :class="WORKFLOW_CATEGORY_MAP[action.category].accentClass"
                  >
                    <component :is="getActionIcon(action)" class="size-4" />
                  </span>
                  <span
                    v-if="isSearching"
                    class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]"
                  >
                    {{ WORKFLOW_CATEGORY_MAP[action.category].label }}
                  </span>
                </div>
                <strong class="text-sm font-semibold text-[hsl(var(--foreground))]">
                  {{ action.name }}
                </strong>
                <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                  {{ action.description }}
                </p>
              </button>

              <div
                v-if="isActionDisabled(action)"
                class="flex flex-wrap items-center justify-between gap-2 border-t border-[hsl(var(--border)/0.6)] pt-2.5 text-[11px]"
              >
                <span class="text-amber-700 dark:text-[#E5B869]">
                  需先在插件扩展中开启 PT 下载与保种扩展
                </span>
                <a
                  href="/settings?section=plugins&builtin=pt_qb"
                  class="inline-flex items-center gap-1 rounded-full border border-[#E5B869]/55 bg-[#E5B869]/12 px-2.5 py-1 font-medium text-amber-800 transition hover:bg-[#E5B869]/22 dark:text-[#E5B869]"
                  @click.prevent="goEnablePtExtension"
                >
                  前往开启扩展
                  <ExternalLink class="size-3" />
                </a>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <template #footer>
      <Button type="button" variant="outline" @click="emit('close')">关闭</Button>
    </template>
  </BaseModal>
</template>
