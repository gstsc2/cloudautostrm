<script setup lang="ts">
import { ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Activity, Database, FileSearch } from 'lucide-vue-next'
import StrmScrapeSection from '@/components/business/scrape/StrmScrapeSection.vue'
import LibraryHealthSection from '@/components/business/mediaTargets/LibraryHealthSection.vue'
import MediaTargetsSection from '@/components/business/mediaTargets/MediaTargetsSection.vue'

type SubKey = 'scrape' | 'health' | 'targets'
const SUB_TABS: { key: SubKey; label: string; icon: any }[] = [
  { key: 'scrape', label: 'NFO 与海报刮削', icon: FileSearch },
  { key: 'health', label: '库健康周报', icon: Activity },
  { key: 'targets', label: 'Emby / Plex / 飞牛目标', icon: Database },
]
const validSubs = new Set<SubKey>(['scrape', 'health', 'targets'])

const route = useRoute()
const router = useRouter()
const activeSub = ref<SubKey>(validSubs.has(String(route.query.sub || '') as SubKey) ? (String(route.query.sub) as SubKey) : 'scrape')

watch(
  () => route.query.sub,
  (val) => {
    const s = String(val || '') as SubKey
    if (validSubs.has(s)) activeSub.value = s
  },
)

function selectSub(key: SubKey) {
  activeSub.value = key
  void router.replace({ path: route.path, query: { ...route.query, section: 'media_library', sub: key } })
}
</script>

<template>
  <div class="space-y-4">
    <div>
      <h2 class="text-base font-semibold text-[hsl(var(--foreground))]">媒体库与刮削补全</h2>
      <p class="text-xs text-[hsl(var(--muted-foreground))]">
        统一管理本地 STRM 的 NFO 与海报刮削、库健康巡检周报，以及 Emby / Plex / 飞牛影视自动刷库连接
      </p>
    </div>

    <div class="flex flex-wrap gap-1.5 rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.4)] p-1">
      <button
        v-for="tab in SUB_TABS"
        :key="tab.key"
        type="button"
        class="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition cursor-pointer"
        :class="
          activeSub === tab.key
            ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] font-semibold shadow-xs'
            : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
        "
        @click="selectSub(tab.key)"
      >
        <component :is="tab.icon" class="h-3.5 w-3.5" />
        <span>{{ tab.label }}</span>
      </button>
    </div>

    <StrmScrapeSection v-if="activeSub === 'scrape'" />
    <LibraryHealthSection v-else-if="activeSub === 'health'" />
    <MediaTargetsSection v-else />
  </div>
</template>
