<script setup lang="ts">
import { ref } from 'vue'
import { useRouter } from 'vue-router'
import { Database, HardDriveDownload, ShieldCheck } from 'lucide-vue-next'
import ProxyImageCachePanel from '@/components/business/settings/cache/ProxyImageCachePanel.vue'
import ShareLinkCachePanel from '@/components/business/settings/cache/ShareLinkCachePanel.vue'
import TmdbCachePanel from '@/components/business/settings/cache/TmdbCachePanel.vue'
import DbMaintenancePanel from '@/components/business/settings/cache/DbMaintenancePanel.vue'

type CacheTabKey = 'caches' | 'db_maintenance'

const router = useRouter()
const activeKey = ref<CacheTabKey>('caches')
</script>

<template>
  <div class="space-y-5">
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div>
        <h2 class="text-lg font-semibold text-[hsl(var(--foreground))]">💾 缓存与数据库维护</h2>
        <p class="mt-0.5 text-sm text-[hsl(var(--muted-foreground))]">一屏管理代理图片、分享链接与 TMDB 缓存，或执行 SQLite 数据库维护。</p>
      </div>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 text-xs font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
        @click="router.push('/logs?tab=backup')"
      >
        <ShieldCheck class="h-3.5 w-3.5" />
        <span>安全凭据健康与备份快照 →</span>
      </button>
    </div>

    <!-- Compact 2-tab switcher (4 -> 2) -->
    <div class="inline-flex items-center gap-1 rounded-full bg-[hsl(var(--muted)/0.75)] p-1 text-xs">
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-full px-4 py-1.5 font-medium transition cursor-pointer"
        :class="
          activeKey === 'caches'
            ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs'
            : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
        "
        @click="activeKey = 'caches'"
      >
        <Database class="h-3.5 w-3.5" />
        缓存总览与清理
      </button>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-full px-4 py-1.5 font-medium transition cursor-pointer"
        :class="
          activeKey === 'db_maintenance'
            ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] shadow-xs'
            : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
        "
        @click="activeKey = 'db_maintenance'"
      >
        <HardDriveDownload class="h-3.5 w-3.5" />
        数据库维护
      </button>
    </div>

    <div v-if="activeKey === 'caches'" class="space-y-5">
      <div class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
        <ProxyImageCachePanel />
      </div>
      <div class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
        <ShareLinkCachePanel />
      </div>
      <div class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
        <TmdbCachePanel />
      </div>
    </div>
    <div v-else class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
      <DbMaintenancePanel />
    </div>
  </div>
</template>
