<script setup lang="ts">
import { AlertTriangle } from 'lucide-vue-next'

defineProps<{
  budgetLimitHint: string
  driveAccounts: { id: number; name: string }[]
}>()
const emit = defineEmits<{ select: [id: number] }>()
</script>

<template>
  <div
    class="rounded-xl border border-amber-500/35 bg-amber-500/10 p-3 text-xs text-amber-800 dark:text-amber-200 space-y-2"
  >
    <div class="flex items-start gap-2">
      <AlertTriangle class="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
      <div class="space-y-1">
        <div class="font-medium">{{ budgetLimitHint.includes('低内存') ? '当前内存设置不支持核对' : '文件较多，请按单个网盘账号分批核对' }}</div>
        <p class="text-[11px] opacity-90">{{ budgetLimitHint.replace('eco ', '') }}</p>
      </div>
    </div>
    <div v-if="driveAccounts.length > 0 && !budgetLimitHint.includes('低内存')" class="flex flex-wrap gap-1.5 pt-0.5">
      <button
        v-for="acc in driveAccounts"
        :key="acc.id"
        type="button"
        class="rounded-lg border border-amber-500/40 bg-[hsl(var(--background))] px-2.5 py-1 text-[11px] font-medium text-[hsl(var(--foreground))] hover:border-[hsl(var(--primary))] hover:text-[hsl(var(--primary))] cursor-pointer"
        @click="emit('select', acc.id)"
      >
        核对「{{ acc.name }}」
      </button>
    </div>
  </div>
</template>
