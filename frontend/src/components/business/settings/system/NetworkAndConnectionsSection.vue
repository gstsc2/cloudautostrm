<script setup lang="ts">
import { useRouter } from 'vue-router'
import { FolderTree, ArrowUpRight } from 'lucide-vue-next'
import OutboundProxySection from '@/components/business/settings/system/OutboundProxySection.vue'

const router = useRouter()
</script>

<template>
  <div class="space-y-4">
    <OutboundProxySection />
    <div class="flex w-full flex-wrap items-center justify-between gap-2 rounded-2xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--card)/0.7)] px-4 py-2.5 text-xs text-[hsl(var(--muted-foreground))]">
      <span class="inline-flex items-center gap-1.5">
        <FolderTree class="h-3.5 w-3.5 text-sky-500" />
        OpenList 服务地址与 Token 配置已收拢至「跨盘/本地同步」页右上角，随用随配无需切页。
      </span>
      <button
        type="button"
        class="inline-flex items-center gap-1 font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
        @click="router.push('/sync?openlist=1')"
      >
        前往配置 OpenList
        <ArrowUpRight class="h-3.5 w-3.5" />
      </button>
    </div>
  </div>
</template>
