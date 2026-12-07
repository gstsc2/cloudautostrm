<script setup lang="ts">
import { ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Activity, CopyCheck, Database, Disc3, FileSearch } from 'lucide-vue-next'
import SettingsSubRail, { type SettingsSubRailItem } from '@/components/business/settings/SettingsSubRail.vue'
import StrmScrapeSection from '@/components/business/scrape/StrmScrapeSection.vue'
import LibraryHealthSection from '@/components/business/mediaTargets/LibraryHealthSection.vue'
import LibraryDedupSection from '@/components/business/mediaTargets/LibraryDedupSection.vue'
import BlurayMigrateSection from '@/components/business/mediaTargets/BlurayMigrateSection.vue'
import MediaTargetsSection from '@/components/business/mediaTargets/MediaTargetsSection.vue'

type SubKey = 'scrape' | 'health' | 'dedup' | 'bluray' | 'targets'
const SUB_TABS: SettingsSubRailItem[] = [
  { key: 'scrape', label: 'NFO 与海报刮削', description: '本地 STRM 元数据与图片补全', icon: FileSearch },
  { key: 'health', label: '库健康周报', description: '缺集、孤立与异常巡检报告', icon: Activity },
  { key: 'dedup', label: '网盘重复去重', description: '同哈希/同体积精准去重并清 STRM', icon: CopyCheck },
  { key: 'bluray', label: '蓝光原盘归集', description: 'BDMV / .iso 识别与一键迁移原盘目录', icon: Disc3 },
  { key: 'targets', label: 'Emby / Plex / 飞牛目标', description: '媒体库连接与自动刷库目标', icon: Database },
]
const validSubs = new Set<SubKey>(['scrape', 'health', 'dedup', 'bluray', 'targets'])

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
  <div class="space-y-5">
    <div>
      <h2 class="text-base font-semibold text-[hsl(var(--foreground))]">媒体库与刮削补全</h2>
      <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
        统一管理本地 STRM 的 NFO 与海报刮削、库健康巡检周报、网盘重复媒体去重、蓝光原盘归集与 Emby / Plex / 飞牛自动刷库
      </p>
    </div>

    <SettingsSubRail
      :items="SUB_TABS"
      :model-value="activeSub"
      aria-label="媒体库与刮削子设置"
      @update:model-value="selectSub($event as SubKey)"
    >
      <StrmScrapeSection v-if="activeSub === 'scrape'" />
      <LibraryHealthSection v-else-if="activeSub === 'health'" />
      <LibraryDedupSection v-else-if="activeSub === 'dedup'" />
      <BlurayMigrateSection v-else-if="activeSub === 'bluray'" />
      <MediaTargetsSection v-else />
    </SettingsSubRail>
  </div>
</template>
