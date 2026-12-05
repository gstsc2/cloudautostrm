<script setup lang="ts">
import { ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Database, Image as ImageIcon, Network, Stethoscope } from 'lucide-vue-next'
import NetworkAndConnectionsSection from '@/components/business/settings/system/NetworkAndConnectionsSection.vue'
import CacheSection from '@/components/business/settings/CacheSection.vue'
import LoginBackgroundSection from '@/components/business/settings/system/LoginBackgroundSection.vue'
import DiagnosticsSection from '@/components/business/settings/system/DiagnosticsSection.vue'

type SystemTab = 'network' | 'cache' | 'diagnostics' | 'appearance'

const route = useRoute()
const router = useRouter()

function resolveSub(): SystemTab {
  const s = String(route.query.sub || route.query.section || '').toLowerCase()
  if (s === 'cache') return 'cache'
  if (s === 'diagnostics') return 'diagnostics'
  if (s === 'appearance' || s === 'login_background') return 'appearance'
  return 'network'
}

const activeSub = ref<SystemTab>(resolveSub())

watch(
  () => [route.query.sub, route.query.section],
  () => {
    const s = String(route.query.sub || '').toLowerCase()
    if (s === 'network' || s === 'cache' || s === 'diagnostics' || s === 'appearance') {
      activeSub.value = s
    } else if (route.query.section === 'cache') {
      activeSub.value = 'cache'
    } else if (route.query.section === 'diagnostics') {
      activeSub.value = 'diagnostics'
    } else if (route.query.section === 'login_background') {
      activeSub.value = 'appearance'
    } else if (route.query.section === 'outbound_proxy' || route.query.section === 'openlist') {
      activeSub.value = 'network'
    }
  },
)

function selectSub(tab: SystemTab) {
  activeSub.value = tab
  void router.replace({ path: route.path, query: { ...route.query, section: 'system', sub: tab } })
}
</script>

<template>
  <div class="space-y-4">
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div>
        <h2 class="text-base font-semibold text-[hsl(var(--foreground))]">系统与维护</h2>
        <p class="text-xs text-[hsl(var(--muted-foreground))]">
          管理网络出站代理、目录缓存/数据库维护、诊断模式/一键诊断包及登录页外观主题
        </p>
      </div>

      <div class="inline-flex flex-wrap items-center gap-1 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.5)] p-1 text-xs">
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 font-medium transition cursor-pointer"
          :class="
            activeSub === 'network'
              ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] font-semibold shadow-xs'
              : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
          "
          @click="selectSub('network')"
        >
          <Network class="h-3.5 w-3.5" />
          网络代理与连接
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 font-medium transition cursor-pointer"
          :class="
            activeSub === 'cache'
              ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] font-semibold shadow-xs'
              : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
          "
          @click="selectSub('cache')"
        >
          <Database class="h-3.5 w-3.5" />
          缓存与维护
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 font-medium transition cursor-pointer"
          :class="
            activeSub === 'diagnostics'
              ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] font-semibold shadow-xs'
              : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
          "
          @click="selectSub('diagnostics')"
        >
          <Stethoscope class="h-3.5 w-3.5" />
          诊断模式
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 font-medium transition cursor-pointer"
          :class="
            activeSub === 'appearance'
              ? 'bg-[hsl(var(--card))] text-[hsl(var(--foreground))] font-semibold shadow-xs'
              : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
          "
          @click="selectSub('appearance')"
        >
          <ImageIcon class="h-3.5 w-3.5" />
          登录页外观
        </button>
      </div>
    </div>

    <NetworkAndConnectionsSection v-if="activeSub === 'network'" />
    <CacheSection v-else-if="activeSub === 'cache'" />
    <DiagnosticsSection v-else-if="activeSub === 'diagnostics'" />
    <LoginBackgroundSection v-else />
  </div>
</template>
