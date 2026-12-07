<script setup lang="ts">
import { nextTick, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import OutboundProxySection from '@/components/business/settings/system/OutboundProxySection.vue'
import LoginBackgroundSection from '@/components/business/settings/system/LoginBackgroundSection.vue'

const route = useRoute()
const appearanceEl = ref<HTMLElement | null>(null)

function scrollIfAppearance() {
  const s = String(route.query.sub || route.query.section || '').toLowerCase()
  if (s === 'appearance' || s === 'login_background') {
    void nextTick(() => {
      appearanceEl.value?.scrollIntoView({ behavior: 'smooth', block: 'start' })
    })
  }
}

watch(() => [route.query.sub, route.query.section], scrollIfAppearance)
onMounted(scrollIfAppearance)
</script>

<template>
  <div class="space-y-5">
    <div>
      <h2 class="text-base font-semibold text-[hsl(var(--foreground))]">网络与外观</h2>
      <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
        集中配置出站网络代理与登录页背景主题（诊断模式、实时写锁与缓存维护位于「运维与日志」）
      </p>
    </div>

    <!-- 单页上下平铺：去掉冗余 2 项左侧栏，全宽呈现 -->
    <OutboundProxySection />

    <div ref="appearanceEl" id="login-appearance">
      <LoginBackgroundSection />
    </div>
  </div>
</template>
