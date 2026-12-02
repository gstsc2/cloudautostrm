<script setup lang="ts">
import { ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ArrowLeftRight, Clapperboard, FolderTree, ScanSearch, Wand2 } from 'lucide-vue-next'
import TransferSection from '@/components/business/settings/system/TransferSection.vue'
import MagicRegexSection from '@/components/business/settings/system/MagicRegexSection.vue'

type SubTab = 'transfer' | 'regex'

const route = useRoute()
const router = useRouter()

function resolveSub(): SubTab {
  if (String(route.query.section || '') === 'magic_regex' || String(route.query.sub || '') === 'regex') {
    return 'regex'
  }
  return 'transfer'
}

const subTab = ref<SubTab>(resolveSub())

watch(
  () => [route.query.section, route.query.sub],
  () => {
    subTab.value = resolveSub()
  },
)

function selectSub(next: SubTab) {
  subTab.value = next
  void router.replace({
    path: route.path,
    query: { ...route.query, section: 'transfer', sub: next === 'regex' ? 'regex' : undefined },
  })
}

function goTmdbTemplates() {
  void router.replace({ path: '/settings', query: { section: 'tmdb' } })
}
</script>

<template>
  <div class="space-y-4">
    <div class="flex flex-wrap items-center justify-between gap-2.5 rounded-2xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--card)/0.7)] px-3.5 py-2.5">
      <div class="inline-flex items-center gap-1 rounded-full bg-[hsl(var(--muted)/0.75)] p-1 text-xs">
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-full px-3.5 py-1.5 font-medium transition cursor-pointer"
          :class="
            subTab === 'transfer'
              ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs'
              : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
          "
          @click="selectSub('transfer')"
        >
          <ArrowLeftRight class="h-3.5 w-3.5" />
          转存策略与过滤
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-full px-3.5 py-1.5 font-medium transition cursor-pointer"
          :class="
            subTab === 'regex'
              ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs'
              : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
          "
          @click="selectSub('regex')"
        >
          <Wand2 class="h-3.5 w-3.5" />
          重命名正则规则
        </button>
      </div>

      <div class="flex flex-wrap items-center gap-3 text-xs">
        <button
          type="button"
          class="inline-flex items-center gap-1 font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
          @click="goTmdbTemplates"
        >
          <Clapperboard class="h-3.5 w-3.5" />
          <span>TMDB 命名模板</span>
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1 font-medium text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] hover:underline cursor-pointer"
          @click="router.push('/tasks/monitor-organize?tab=rules')"
        >
          <FolderTree class="h-3.5 w-3.5" />
          <span>二级分类规则</span>
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1 font-medium text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] hover:underline cursor-pointer"
          @click="router.push('/tasks/monitor-organize?tab=identify')"
        >
          <ScanSearch class="h-3.5 w-3.5" />
          <span>文件名识别测试</span>
        </button>
      </div>
    </div>

    <TransferSection v-if="subTab === 'transfer'" />
    <MagicRegexSection v-else />
  </div>
</template>
