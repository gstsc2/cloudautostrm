<script setup lang="ts">
import type { RoutingWorkbenchState } from '@/api/dl302'
import type { PlaybackSeedingTargetItem } from '@/api/extensionsHub'
import { parseServerDate } from '@/lib/datetime'

defineProps<{
  budget?: RoutingWorkbenchState['write_budget_snapshot']['accounts'][string]
  seedStat?: PlaybackSeedingTargetItem
  isPlayer: boolean
}>()
</script>

<template>
  <span v-if="(budget?.last_minute_attempts ?? 0) > 0"
    class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[11px] font-medium text-emerald-700 dark:text-emerald-300"
    :title="`近 1 小时播种 ${budget?.last_hour_attempts ?? '—'} 次 · 已存副本 ${budget?.replicas_created_total ?? '—'} 部`">
    刚刚参与播种（近 1 分钟 {{ budget?.last_minute_attempts }} 次）
  </span>
  <span v-else-if="(budget?.last_hour_attempts ?? 0) > 0"
    class="rounded-full bg-sky-500/15 px-2 py-0.5 text-[11px] font-medium text-sky-700 dark:text-sky-300">
    近 1 小时播种 {{ budget?.last_hour_attempts }} 次
  </span>
  <span v-else-if="seedStat && seedStat.total > 0"
    class="rounded-full bg-sky-500/10 px-2 py-0.5 text-[11px] text-sky-700 dark:text-sky-300"
    :title="`上次播种时间：${parseServerDate(seedStat.last_at)?.toLocaleString('zh-CN') ?? '未知'}`">
    近 24 小时播种 {{ seedStat.success }}/{{ seedStat.total }}
  </span>
  <span v-else-if="isPlayer && !seedStat && !budget?.replicas_created_total"
    class="rounded-full bg-muted px-2 py-0.5 text-[11px] text-muted-foreground">暂未参与播种</span>
  <span v-if="(budget?.replicas_created_total ?? 0) > 0"
    class="rounded-full bg-muted px-2 py-0.5 text-[11px] text-muted-foreground">
    已存副本 {{ budget?.replicas_created_total }} 部
  </span>
</template>
