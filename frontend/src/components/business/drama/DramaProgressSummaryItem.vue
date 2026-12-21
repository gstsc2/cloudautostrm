<script setup lang="ts">
import { computed } from 'vue'
import type { DramaProgressItem } from '@/api/opsCenter'

const props = defineProps<{ item: DramaProgressItem }>()
const needsVerification = computed(() => {
  const { item } = props
  return item.needs_verify === true
    || item.progress_state === 'conflict'
    || item.progress_evidence?.state === 'conflict'
    || item.progress_evidence?.state === 'unknown'
    || (item.slots_verified === false && (item.saved_files_count ?? 0) > 0 && item.saved_episodes === 0)
    || (item.missing_episodes?.length ?? 0) > item.total_episodes
})
</script>

<template>
  <template v-if="needsVerification">
    <div class="flex items-center justify-between text-[11px]">
      <span class="rounded-full bg-amber-500/15 px-2 py-0.5 font-medium text-amber-700 dark:text-amber-300">进度待核验</span>
      <span class="text-[hsl(var(--muted-foreground))]">{{ item.account_name || '未绑定账号' }}</span>
    </div>
    <p class="text-[11px] text-amber-700 dark:text-amber-300">
      <template v-if="item.saved_files_count != null">已有 {{ item.saved_files_count }} 个文件，</template>需先核验分集记录后再统计缺集
    </p>
  </template>
  <template v-else>
    <div v-if="item.savepath_empty_state !== 'scan_unavailable' && item.media_type !== 'movie' && item.progress_percent != null" class="h-1.5 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]">
      <div
        class="h-full rounded-full bg-gradient-to-r from-[hsl(var(--primary))] to-[hsl(var(--primary-end))]"
        :style="{ width: `${item.progress_percent}%` }"
      />
    </div>
    <div class="flex items-center justify-between text-[11px] text-[hsl(var(--muted-foreground))]">
      <span v-if="item.savepath_empty_state === 'scan_unavailable'" class="text-amber-600">扫描未完成</span>
      <span v-else-if="item.media_type === 'movie'">
        单片 · {{ item.saved_files_count ?? 0 }} 个文件
      </span>
      <span v-else>
        已入库 {{ item.saved_episodes }} 集
        <template v-if="item.total_episodes > 0">
          / {{ item.total_episodes }} 集（{{ item.progress_percent ?? 0 }}%）
        </template>
        <template v-else>· 总集数未知</template>
      </span>
      <span>{{ item.account_name || '未绑定账号' }}</span>
    </div>
    <div
      v-if="item.missing_episodes && item.missing_episodes.length > 0"
      class="text-[11px] text-amber-600 dark:text-amber-400"
    >
      缺 {{ item.missing_episodes.slice(0, 8).map((n) => `E${String(n).padStart(2, '0')}`).join(' / ') }}
      <span v-if="item.missing_episodes.length > 8">等 {{ item.missing_episodes.length }} 集</span>
    </div>
  </template>
</template>
