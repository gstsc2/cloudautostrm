<script setup lang="ts">
import { ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Clapperboard, FolderTree, ScanSearch, Sparkles, Wand2 } from 'lucide-vue-next'
import MagicRegexSection from '@/components/business/settings/system/MagicRegexSection.vue'
import IdentifyWordsSection from '@/components/business/settings/system/IdentifyWordsSection.vue'

const route = useRoute()
const router = useRouter()

type SubTab = 'magic_regex' | 'identify_words'
const activeSub = ref<SubTab>(route.query.sub === 'identify_words' ? 'identify_words' : 'magic_regex')

watch(
  () => route.query.sub,
  (val) => {
    if (val === 'identify_words') activeSub.value = 'identify_words'
    else if (val === 'magic_regex') activeSub.value = 'magic_regex'
  },
)

function switchSub(tab: SubTab) {
  activeSub.value = tab
  void router.replace({
    path: '/settings',
    query: { ...route.query, section: 'magic_regex', sub: tab },
  })
}

function goTmdbTemplates() {
  void router.replace({ path: '/settings', query: { section: 'tmdb' } })
}
</script>

<template>
  <div class="space-y-4">
    <div class="flex flex-wrap items-center justify-between gap-2.5 rounded-2xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--card)/0.7)] px-4 py-2.5 text-xs">
      <div class="inline-flex items-center gap-1 rounded-full bg-[hsl(var(--muted)/0.7)] p-1">
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-full px-3 py-1 font-medium transition cursor-pointer"
          :class="activeSub === 'magic_regex' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
          @click="switchSub('magic_regex')"
        >
          <Wand2 class="h-3.5 w-3.5" />
          <span>重命名正则规则</span>
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-full px-3 py-1 font-medium transition cursor-pointer"
          :class="activeSub === 'identify_words' ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
          @click="switchSub('identify_words')"
        >
          <Sparkles class="h-3.5 w-3.5" />
          <span>自定义识别词</span>
        </button>
      </div>

      <div class="flex flex-wrap items-center gap-3">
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

    <MagicRegexSection v-if="activeSub === 'magic_regex'" />
    <IdentifyWordsSection v-else />
  </div>
</template>
