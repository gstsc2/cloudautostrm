<script setup lang="ts">
import { ref } from 'vue'
import { ChevronDown, HardDriveDownload } from 'lucide-vue-next'
import ProxyImageCachePanel from '@/components/business/settings/cache/ProxyImageCachePanel.vue'
import ShareLinkCachePanel from '@/components/business/settings/cache/ShareLinkCachePanel.vue'
import TmdbCachePanel from '@/components/business/settings/cache/TmdbCachePanel.vue'
import DbMaintenancePanel from '@/components/business/settings/cache/DbMaintenancePanel.vue'

const dbMaintExpanded = ref(false)
</script>

<template>
  <div class="space-y-5">
    <div>
      <h2 class="text-base font-semibold text-[hsl(var(--foreground))]">缓存与数据库维护</h2>
      <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
        统一管理代理图片、分享链接与 TMDB 缓存，并在下方按需展开数据库维护工具。
      </p>
    </div>

    <div class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
      <ProxyImageCachePanel />
    </div>
    <div class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
      <ShareLinkCachePanel />
    </div>
    <div class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
      <TmdbCachePanel />
    </div>

    <!-- 数据库维护（低频工具默认折叠，消除三层 Tab 嵌套） -->
    <div class="overflow-hidden rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] shadow-sm">
      <div
        class="flex items-center justify-between gap-3 px-5 py-3.5 cursor-pointer select-none transition hover:bg-[hsl(var(--muted)/0.25)]"
        @click="dbMaintExpanded = !dbMaintExpanded"
      >
        <div class="flex items-center gap-2.5">
          <HardDriveDownload class="h-4 w-4 text-[hsl(var(--primary))]" />
          <div>
            <div class="text-sm font-semibold text-[hsl(var(--foreground))]">数据库维护与空间清理</div>
            <p class="text-xs text-[hsl(var(--muted-foreground))]">查看各数据表占用行数、按保留期清理历史日志并压缩 SQLite 空间</p>
          </div>
        </div>
        <ChevronDown class="h-4 w-4 text-[hsl(var(--muted-foreground))] transition-transform duration-200" :class="dbMaintExpanded ? 'rotate-180' : ''" />
      </div>
      <div v-if="dbMaintExpanded" class="border-t border-[hsl(var(--border)/0.65)] p-5">
        <DbMaintenancePanel />
      </div>
    </div>
  </div>
</template>
