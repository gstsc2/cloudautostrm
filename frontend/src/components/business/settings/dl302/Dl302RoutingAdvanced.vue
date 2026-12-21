<script setup lang="ts">
import { Input } from '@/components/ui/input'
import type { RoutingWorkbenchGlobalPolicy } from '@/api/dl302'

const globalDraft = defineModel<RoutingWorkbenchGlobalPolicy>({ required: true })
defineModel<string>('trusted', { default: '' })
defineProps<{ allowProxy: boolean }>()
</script>

<template>
  <div class="space-y-5">
    <div class="max-w-sm text-xs">
      <label class="space-y-1.5">
        <span class="font-medium text-[hsl(var(--foreground))]">全局默认每个账号可同时使用的地址数（0 表示不另设限制）</span>
        <Input v-model.number="globalDraft.strict_lease_max_ips" type="number" min="0" max="100" class="h-9 text-xs" />
      </label>
    </div>

    <!-- 专家分区 2：分流细节 + 防刷限速 -->
    <div class="grid grid-cols-1 gap-5 border-t border-[hsl(var(--border)/0.65)] pt-4 lg:grid-cols-2">
      <div class="space-y-3.5">
        <h4 class="text-xs font-semibold text-[hsl(var(--foreground))]">账号分配与复制次数</h4>
        <div class="grid grid-cols-1 gap-3 sm:grid-cols-2 text-xs">
          <label class="space-y-1">
            <span class="text-[hsl(var(--foreground))]">默认主号保护策略</span>
            <select
              v-model="globalDraft.default_master_policy"
              class="h-8 w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs"
            >
              <option value="master_fallback_only">优先子号，主号接手</option>
              <option value="master_storage_only">只存片，不播放</option>
              <option value="master_active">主号正常参与播放</option>
            </select>
          </label>
          <label class="space-y-1">
            <span class="text-[hsl(var(--foreground))]">如何为同一观众固定账号</span>
            <select
              v-model="globalDraft.sticky_scope"
              class="h-8 w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs"
            >
              <option value="auto">自动按网盘特性（推荐）</option>
              <option value="device_id">按播放设备</option>
              <option value="client_ip">按观看地址（IP）</option>
              <option value="client_ip_path">按观看地址（IP）和影片</option>
            </select>
          </label>
          <label class="space-y-1">
            <span class="text-[hsl(var(--foreground))]">停播后保留名额的时间（秒）</span>
            <Input v-model.number="globalDraft.strict_lease_hold_sec" type="number" min="120" max="21600" class="h-8 text-xs" />
          </label>
          <label class="space-y-1">
            <span class="text-[hsl(var(--foreground))]">点播时复制到子号最多等几秒（3–30 秒）</span>
            <Input v-model.number="globalDraft.dl2_jit_timeout_sec" type="number" min="3" max="30" class="h-8 text-xs" />
          </label>
          <label class="space-y-1">
            <span class="text-[hsl(var(--foreground))]">单个子号每分钟最多复制几部影片</span>
            <Input v-model.number="globalDraft.playback_write_max_per_min" type="number" min="1" max="5000" class="h-8 text-xs" />
          </label>
          <label class="space-y-1">
            <span class="text-[hsl(var(--foreground))]">单个子号每小时最多复制几部影片</span>
            <Input v-model.number="globalDraft.playback_write_max_per_hour" type="number" min="5" max="50000" class="h-8 text-xs" />
          </label>
          <label class="space-y-1 sm:col-span-2">
            <span class="text-[hsl(var(--foreground))]">115 账号每日最多开几次分享（0 = 不限）</span>
            <Input
              v-model.number="globalDraft.cloud115_daily_share_limit"
              data-testid="workbench-cloud115-daily-share-limit"
              type="number"
              min="0"
              max="2000"
              class="h-8 text-xs"
            />
            <span class="block text-[11px] text-[hsl(var(--muted-foreground))]">同一 115 账号的多个登录共用次数，每天北京时间零点重置。达到上限后暂停新建分享，已有分享仍可使用。可在账号进阶参数中单独调整。</span>
          </label>
          <label class="flex items-center gap-2 sm:col-span-2 pt-1 text-xs">
            <input v-model="globalDraft.prefer_cached_account" type="checkbox" class="h-4 w-4 accent-amber-500" />
            <span class="text-[hsl(var(--foreground))]">优先用刚取过链接的账号（减少等待时间）</span>
          </label>
        </div>
      </div>

      <div class="space-y-3.5">
        <h4 class="text-xs font-semibold text-[hsl(var(--foreground))]">防盗刷限速</h4>
        <div class="grid grid-cols-1 gap-3 sm:grid-cols-2 text-xs">
          <label class="space-y-1">
            <span class="text-[hsl(var(--foreground))]">防刷限速模式</span>
            <select
              v-model="globalDraft.entry_rate_limit_mode"
              class="h-8 w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs"
            >
              <option value="observe">仅统计不拦截（默认 · 不误伤正常看片）</option>
              <option value="off">关闭</option>
              <option value="enforce">严格拦截（超限直接拒绝访问）</option>
            </select>
          </label>
          <label v-if="allowProxy" class="space-y-1">
            <span class="text-[hsl(var(--foreground))]">每个观看地址最多同时经本机中转几路视频</span>
            <Input v-model.number="globalDraft.entry_proxy_concurrency" type="number" min="1" max="2000" class="h-8 text-xs" />
          </label>
          <p
            v-if="globalDraft.entry_rate_limit_mode === 'observe'"
            class="sm:col-span-2 rounded-lg bg-[hsl(var(--muted)/0.45)] px-2.5 py-1.5 text-[11px] text-[hsl(var(--muted-foreground))]"
          >
            当前为「仅统计不拦截」模式，下方限速数字只做记录不会拦人；需要真正限速防刷时再切换为「严格拦截」。
          </p>
          <label class="space-y-1">
            <span class="text-[hsl(var(--foreground))]">每个观看地址每分钟最多新开播几部片</span>
            <Input v-model.number="globalDraft.entry_cold_rpm" type="number" min="10" max="10000" class="h-8 text-xs" />
          </label>
          <label class="space-y-1">
            <span class="text-[hsl(var(--foreground))]">每个观看地址每分钟最多拖动 / 续播几次</span>
            <Input v-model.number="globalDraft.entry_hot_rpm" type="number" min="20" max="50000" class="h-8 text-xs" />
          </label>
          <label class="space-y-1 sm:col-span-2">
            <span class="text-[hsl(var(--foreground))]">每个观看地址每分钟最多查几次目录 / 片源信息</span>
            <Input v-model.number="globalDraft.entry_metadata_rpm" type="number" min="10" max="20000" class="h-8 text-xs" />
          </label>
        </div>
      </div>
    </div>
  </div>
</template>
