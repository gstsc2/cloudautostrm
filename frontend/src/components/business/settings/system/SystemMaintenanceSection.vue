<script setup lang="ts">
import { nextTick, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import LicenseAndVersionSection from '@/components/business/settings/system/LicenseAndVersionSection.vue'
import OutboundProxySection from '@/components/business/settings/system/OutboundProxySection.vue'
import LoginBackgroundSection from '@/components/business/settings/system/LoginBackgroundSection.vue'

const route = useRoute()
const router = useRouter()
const licenseEl = ref<HTMLElement | null>(null)
const networkEl = ref<HTMLElement | null>(null)
const appearanceEl = ref<HTMLElement | null>(null)

function scrollIfTargeted() {
  const s = String(route.query.sub || route.query.section || '').toLowerCase()
  if (s === 'license' || s === 'version') {
    void nextTick(() => {
      licenseEl.value?.scrollIntoView({ behavior: 'smooth', block: 'start' })
    })
  } else if (s === 'network' || s === 'outbound_proxy') {
    void nextTick(() => {
      networkEl.value?.scrollIntoView({ behavior: 'smooth', block: 'start' })
    })
  } else if (s === 'memory') {
    // 兼容旧书签和设置搜索入口。
    void router.replace('/logs?tab=cache')
  } else if (s === 'appearance' || s === 'login_background') {
    void nextTick(() => {
      appearanceEl.value?.scrollIntoView({ behavior: 'smooth', block: 'start' })
    })
  }
}

watch(() => [route.query.sub, route.query.section], scrollIfTargeted)
onMounted(scrollIfTargeted)
</script>

<template>
  <div class="space-y-5">
    <div>
      <h2 class="text-base font-semibold text-[hsl(var(--foreground))]">授权、网络与外观</h2>
      <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
        管理授权版本与规则热更新、出站网络代理及登录页背景主题（内存与缓存档位、诊断模式、实时写锁与缓存维护位于「运维与日志」）
      </p>
    </div>

    <!-- 单页上下平铺：授权与版本 + 出站网络代理 + 登录页外观 -->
    <div ref="licenseEl">
      <LicenseAndVersionSection />
    </div>

    <div ref="networkEl" id="outbound-proxy">
      <OutboundProxySection />
    </div>

    <div ref="appearanceEl" id="login-appearance">
      <LoginBackgroundSection />
    </div>
  </div>
</template>
