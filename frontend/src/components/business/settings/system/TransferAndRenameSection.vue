<script setup lang="ts">
import { useRouter } from 'vue-router'
import { Clapperboard, FolderTree, ScanSearch, Wand2 } from 'lucide-vue-next'
import MagicRegexSection from '@/components/business/settings/system/MagicRegexSection.vue'

const router = useRouter()

function goTmdbTemplates() {
  void router.replace({ path: '/settings', query: { section: 'tmdb' } })
}
</script>

<template>
  <div class="space-y-4">
    <div class="flex flex-wrap items-center justify-between gap-2.5 rounded-2xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--card)/0.7)] px-4 py-2.5 text-xs">
      <div class="inline-flex items-center gap-1.5 font-medium text-[hsl(var(--foreground))]">
        <Wand2 class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
        <span>重命名魔法正则与自定义规则</span>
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

    <MagicRegexSection />
  </div>
</template>
