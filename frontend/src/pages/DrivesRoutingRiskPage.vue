<script setup lang="ts">
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import { ArrowRight, CheckCircle2, LockKeyhole, ShieldCheck, SlidersHorizontal } from 'lucide-vue-next'
import { onBeforeRouteLeave } from 'vue-router'
import Dl302MultiAccountWorkbenchPanel from '@/components/business/settings/dl302/Dl302MultiAccountWorkbenchPanel.vue'
import { Button } from '@/components/ui/button'
import PageHeader from '@/components/ui/page-header/PageHeader.vue'
import PageFrame from '@/components/ui/page-frame/PageFrame.vue'
import ProFeatureBadge from '@/components/ui/pro-badge/ProFeatureBadge.vue'
import { useLicensePolicy } from '@/composables/useLicensePolicy'
import { useSettingsDirtyGuard } from '@/composables/useSettingsDirtyGuard'

const router = useRouter()
const { status: licenseStatus, isPro, loading: licenseLoading } = useLicensePolicy()
const isStandardLocked = computed(() =>
  !licenseLoading.value && Boolean(licenseStatus.value) && !isPro.value
  && licenseStatus.value?.effective_policy?.allow_multi_account_pool === false,
)

const { confirmLeaveIfDirty } = useSettingsDirtyGuard()
onBeforeRouteLeave(() => (isStandardLocked.value ? true : confirmLeaveIfDirty()))
</script>

<template>
  <div class="min-h-full">
    <PageHeader
      title="分流与风控"
      subtitle="选择用哪个账号播放，设置何时复制到子号、何时换其他网盘播放，并查看网盘限制。"
      :icon="ShieldCheck"
    >
      <template #actions>
        <ProFeatureBadge hint="多账号分流与防风控工作台" />
      </template>
    </PageHeader>
    <div class="px-4 py-6 sm:px-6">
      <div class="mx-auto max-w-[1680px]">
        <PageFrame>
          <section
            v-if="isStandardLocked"
            data-testid="routing-workbench-pro-gate"
            class="mx-auto my-6 max-w-2xl rounded-[24px] border border-[#E5B869]/40 bg-[hsl(var(--card))] p-6 sm:p-8 shadow-sm space-y-5"
          >
            <div class="flex items-start gap-3.5">
              <div class="flex h-11 w-11 shrink-0 items-center justify-center rounded-2xl border border-[#E5B869]/40 bg-[#E5B869]/15 text-[#795018] dark:text-[#E5B869]">
                <LockKeyhole class="h-5 w-5" />
              </div>
              <div class="space-y-1.5">
                <div class="flex flex-wrap items-center gap-2">
                  <h2 class="text-lg font-bold text-[hsl(var(--foreground))]">分流与风控工作台（Pro 专属）</h2>
                  <ProFeatureBadge hint="多账号分流、115 观看地址保护与自动复制到子号" />
                </div>
                <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                  标准版可直接使用默认播放设置。如需选择直连网盘或本机中转，或添加可信的反向代理服务器，请前往「播放与 302 策略」。
                </p>
              </div>
            </div>

            <div class="grid gap-2.5 sm:grid-cols-2 text-xs">
              <div class="flex items-start gap-2 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] p-3">
                <CheckCircle2 class="mt-0.5 h-4 w-4 shrink-0 text-[#C6933A] dark:text-[#E5B869]" />
                <div>
                  <div class="font-semibold text-[hsl(var(--foreground))]">让多个账号分担播放</div>
                  <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">主号专心存片、子号轮换分摊播放压力，支持一键自动分配。</p>
                </div>
              </div>
              <div class="flex items-start gap-2 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] p-3">
                <CheckCircle2 class="mt-0.5 h-4 w-4 shrink-0 text-[#C6933A] dark:text-[#E5B869]" />
                <div>
                  <div class="font-semibold text-[hsl(var(--foreground))]">115 观看地址保护</div>
                  <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">限制同时观看的地址数，设置更换地址的等待时间，查看或清除观看地址记录。</p>
                </div>
              </div>
              <div class="flex items-start gap-2 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] p-3">
                <CheckCircle2 class="mt-0.5 h-4 w-4 shrink-0 text-[#C6933A] dark:text-[#E5B869]" />
                <div>
                  <div class="font-semibold text-[hsl(var(--foreground))]">自动复制到子号与清理缓存</div>
                  <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">在后台把影片复制到子号。空间不足时优先清理不常看的影片，保留热门影片。</p>
                </div>
              </div>
              <div class="flex items-start gap-2 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] p-3">
                <CheckCircle2 class="mt-0.5 h-4 w-4 shrink-0 text-[#C6933A] dark:text-[#E5B869]" />
                <div>
                  <div class="font-semibold text-[hsl(var(--foreground))]">模拟预演与网盘设置</div>
                  <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">无需访问网盘，即可预览多人观看时各用哪个账号，还能根据最近的播放记录调整设置。</p>
                </div>
              </div>
            </div>

            <div class="flex flex-wrap items-center gap-2.5 pt-1">
              <Button @click="router.push('/settings?section=dl302&sub=routes')">
                <SlidersHorizontal class="mr-1.5 h-4 w-4" />
                前往播放与 302 策略（标准版默认播放）
              </Button>
              <Button variant="outline" @click="router.push('/settings?section=license')">
                查看 / 激活 Pro 授权
                <ArrowRight class="ml-1.5 h-4 w-4" />
              </Button>
            </div>
          </section>
          <Dl302MultiAccountWorkbenchPanel v-else />
        </PageFrame>
      </div>
    </div>
  </div>
</template>
