<script setup lang="ts">
import { ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Image as ImageIcon, Network } from 'lucide-vue-next'
import SettingsSubRail, { type SettingsSubRailItem } from '@/components/business/settings/SettingsSubRail.vue'
import NetworkAndConnectionsSection from '@/components/business/settings/system/NetworkAndConnectionsSection.vue'
import LoginBackgroundSection from '@/components/business/settings/system/LoginBackgroundSection.vue'

type SystemTab = 'network' | 'appearance'

const SYSTEM_TABS: SettingsSubRailItem[] = [
  { key: 'network', label: '网络代理与连接', description: '出站代理、OpenList 与网络出口', icon: Network },
  { key: 'appearance', label: '登录页外观', description: '动态海报轮播、模糊与遮罩配置', icon: ImageIcon },
]

const route = useRoute()
const router = useRouter()

function resolveSub(): SystemTab {
  const s = String(route.query.sub || route.query.section || '').toLowerCase()
  if (s === 'appearance' || s === 'login_background') return 'appearance'
  return 'network'
}

const activeSub = ref<SystemTab>(resolveSub())

watch(
  () => [route.query.sub, route.query.section],
  () => {
    const s = String(route.query.sub || '').toLowerCase()
    if (s === 'network' || s === 'appearance') {
      activeSub.value = s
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
  <div class="space-y-5">
    <div>
      <h2 class="text-base font-semibold text-[hsl(var(--foreground))]">网络与外观</h2>
      <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
        管理出站网络代理与登录页外观主题（诊断模式、实时写锁与缓存维护已统一归入「运维与日志」）
      </p>
    </div>

    <SettingsSubRail
      :items="SYSTEM_TABS"
      :model-value="activeSub"
      aria-label="网络与外观子设置"
      @update:model-value="selectSub($event as SystemTab)"
    >
      <NetworkAndConnectionsSection v-if="activeSub === 'network'" />
      <LoginBackgroundSection v-else />
    </SettingsSubRail>
  </div>
</template>
