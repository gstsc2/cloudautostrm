<script setup lang="ts">
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { Activity, Save, RefreshCw, Zap, Trash2, KeyRound, Eye, EyeOff, Copy, Sparkles, Pause, X } from 'lucide-vue-next'
import Dl2PlaybackProbeCard from '@/components/business/playback/Dl2PlaybackProbeCard.vue'
import { useDl302Context } from './useDl302State'

const {
  props,
  router,
  canWrite,
  configLoaded,
  policySubTab,
  accelStats,
  accelForm,
  savingAccel,
  loadAccelStats,
  handleSaveAccel,
  handleClearHeadCache,
  form,
  showDl2UrlToken,
  generateDl2UrlToken,
  copyDl2UrlToken,
  DL2_ROUTE_STRATEGY_OPTIONS,
  DL2_DRIVE_OPTIONS,
  dl2Stats,
  dl2Warming,
  loadDl2Stats,
  handleWarmupDl2,
  toggleDl2StrmDrive,
  savingDl302,
  saveDl302,
  pendingStrmRewriteHint,
  dismissStrmRewriteHint,
  handleQuickRewriteExistingStrm,
  strmSyncing,
  strmSyncJob,
  strmPausing,
  handlePauseStrmSync,
  formatBytes,
} = useDl302Context()
</script>

<template>
  <!-- 子区 1：302 路由与加速（全宽 12 栅格左右两栏：左 7 列网盘开关+播放加速，右 5 列多账号选路+Token+健康表） -->
  <div v-show="props.mode !== 'policy' || policySubTab === 'routes'" class="grid grid-cols-1 items-start gap-5 xl:grid-cols-12">
    <div class="space-y-5 xl:col-span-7">
  <!-- v2.31.0: 自研 /dl2/ 全网盘 302 / 流式反代引擎面板 -->
  <SettingCard
    title="自研 /dl2/ 全网盘 302 与流式反代引擎"
    description="8 大网盘全原生支持（5 盘真 302 直连 + 夸克/UC/光鸭 Range 流式反代与片头片尾内存快缓 + 下一集自动预热）；外部反代可对接 POST /api/dl2/resolve"
    :icon="Zap"
  >
    <div class="space-y-3">
      <div class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-sky-500/30 bg-sky-500/10 px-3 py-2 text-xs text-sky-700 dark:text-sky-300">
        <span>
          通道状态：{{ dl2Stats?.enabled !== false ? '已启用' : '已关闭' }} · 已接入 {{ dl2Stats?.supported_drives?.length ?? 8 }} 大网盘
        </span>
        <span v-if="dl2Stats" class="tabular-nums">
          直链缓存 {{ dl2Stats.cache_size }} 条 · 命中 {{ dl2Stats.hits }} / 未中 {{ dl2Stats.misses }}
          <template v-if="dl2Stats.proxy_cache">
            · 片头片尾快缓 {{ dl2Stats.proxy_cache.hits }} 命中 / {{ formatBytes(dl2Stats.proxy_cache.used_bytes) }}
          </template>
          <template v-if="dl2Stats.p95_ms !== null"> · p95 {{ dl2Stats.p95_ms }} ms</template>
        </span>
      </div>

      <div>
        <div class="mb-2 text-xs font-medium text-[hsl(var(--foreground))]">
          勾选以下网盘生成 `.strm` 时直接写入自研 `/dl2/` 地址（新装默认全选 8 大网盘；变更保存后支持一键后台更新存量 `.strm`）：
        </div>
        <div class="grid gap-2 sm:grid-cols-2">
          <button
            v-for="opt in DL2_DRIVE_OPTIONS"
            :key="opt.driveType"
            type="button"
            :disabled="!canWrite"
            class="flex items-start gap-2.5 rounded-lg border p-2.5 text-left transition-colors"
            :class="
              form.dl2_strm_drives.includes(opt.driveType)
                ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary))]/10'
                : 'border-[hsl(var(--border))] bg-[hsl(var(--muted))]/30 hover:bg-[hsl(var(--muted))]/60'
            "
            @click="toggleDl2StrmDrive(opt.driveType)"
          >
            <input
              type="checkbox"
              class="mt-0.5 h-4 w-4 accent-[hsl(var(--primary))]"
              :checked="form.dl2_strm_drives.includes(opt.driveType)"
              :disabled="!canWrite"
              tabindex="-1"
            />
            <div class="min-w-0 flex-1">
              <div class="flex items-center justify-between gap-1 text-xs font-semibold text-[hsl(var(--foreground))]">
                <span>{{ opt.label }}</span>
                <div class="flex items-center gap-1">
                  <span
                    class="rounded px-1.5 py-0.5 text-[10px] font-medium"
                    :class="opt.mode === '302 直连' ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300' : 'bg-amber-500/15 text-amber-700 dark:text-amber-300'"
                  >
                    {{ opt.mode }}
                  </span>
                  <code class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">{{ opt.route }}</code>
                </div>
              </div>
              <p class="mt-0.5 text-[11px] leading-snug text-[hsl(var(--muted-foreground))]">{{ opt.note }}</p>
            </div>
          </button>
        </div>
      </div>
    </div>
    <template #footer>
      <div class="space-y-3 w-full">
        <div class="flex flex-wrap items-center gap-2">
          <Button size="sm" :disabled="!canWrite || !configLoaded || savingDl302" @click="saveDl302">
            <Save class="mr-1 h-4 w-4" />
            {{ savingDl302 ? '保存中...' : '保存 302 路由设置' }}
          </Button>
          <Button variant="outline" size="sm" :disabled="dl2Warming" @click="handleWarmupDl2">
            <RefreshCw class="mr-1 h-4 w-4" :class="{ 'animate-spin': dl2Warming }" />
            {{ dl2Warming ? '预热中...' : '预热 /dl2 适配器' }}
          </Button>
        </div>

        <!-- 第十区 D-9 / D-10：保存变更后一键后台零风控更新存量 .strm 提示卡 -->
        <div
          v-if="pendingStrmRewriteHint"
          class="flex flex-wrap items-center justify-between gap-2.5 rounded-xl border border-amber-500/40 bg-amber-500/10 px-3.5 py-2.5 text-xs text-amber-800 dark:text-amber-200"
        >
          <div class="min-w-0 flex-1 leading-relaxed">
            <Sparkles class="mr-1 inline h-3.5 w-3.5 text-amber-500" />
            {{ pendingStrmRewriteHint.reason }}
          </div>
          <div class="flex shrink-0 items-center gap-1.5">
            <Button
              size="sm"
              class="h-7.5 text-xs"
              :disabled="!canWrite || strmSyncing"
              @click="handleQuickRewriteExistingStrm"
            >
              <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': strmSyncing }" />
              立即更新存量 .strm
            </Button>
            <Button size="sm" variant="ghost" class="h-7.5 px-2 text-xs" @click="dismissStrmRewriteHint">
              <X class="h-3.5 w-3.5" />
            </Button>
          </div>
        </div>

        <!-- 实时后台 STRM 更新进度与完成摘要（刷新页面自动续接） -->
        <div
          v-if="strmSyncJob && (!strmSyncJob.finished || strmSyncJob.result)"
          class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] px-3.5 py-2.5 text-xs space-y-1.5"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="font-medium text-[hsl(var(--foreground))]">
              {{
                !strmSyncJob.finished
                  ? `后台更新存量 .strm 进行中（${strmSyncJob.stage || '同步中'}）`
                  : strmSyncJob.status === 'success'
                    ? '存量 .strm 更新已完成'
                    : `存量 .strm 任务状态：${strmSyncJob.status}`
              }}
            </span>
            <div class="flex items-center gap-2">
              <span v-if="!strmSyncJob.finished" class="tabular-nums text-[hsl(var(--muted-foreground))]">
                <template v-if="strmSyncJob.write_total > 0">
                  {{ strmSyncJob.write_done }} / {{ strmSyncJob.write_total }} ·
                </template>
                {{ Math.max(0, Math.min(100, Math.round(strmSyncJob.percent || 0))) }}%
              </span>
              <Button
                v-if="!strmSyncJob.finished && canWrite"
                size="sm"
                variant="outline"
                class="h-6.5 px-2 text-[11px]"
                :disabled="strmPausing"
                @click="handlePauseStrmSync"
              >
                <Pause class="mr-1 h-3 w-3" />
                {{ strmPausing ? '暂停中...' : '安全暂停' }}
              </Button>
            </div>
          </div>
          <div v-if="!strmSyncJob.finished" class="h-1.5 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]">
            <div
              class="h-full rounded-full bg-[hsl(var(--primary))] transition-all duration-300"
              :style="{ width: `${Math.max(4, Math.min(100, Math.round(strmSyncJob.percent || 0)))}%` }"
            />
          </div>
          <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
            <template v-if="strmSyncJob.finished && strmSyncJob.result">
              新增 {{ strmSyncJob.result.added ?? 0 }} · 更新 {{ strmSyncJob.result.updated ?? 0 }} · 未变 {{ strmSyncJob.result.unchanged ?? 0 }}（未删除 NFO/海报与播放记录）
            </template>
            <template v-else>
              {{ strmSyncJob.message || '正在后台原地覆写 .strm 链接，可随时切页或关闭浏览器，返回自动续接进度。' }}
            </template>
          </p>
        </div>
      </div>
    </template>
  </SettingCard>

  <!-- 播放加速（Nginx 零缓冲直通 + 片头首段 LRU 缓存） -->
  <SettingCard
    title="播放加速（片头首段 LRU 缓存）"
    description="预缓每部影片前几 MB，让 Emby / Infuse 探测与起播首帧快至秒开；容量满后按 LRU 自动淘汰旧片"
    :icon="Zap"
  >
    <div class="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-emerald-500/10 border border-emerald-500/30 px-3 py-2 text-xs text-emerald-600 dark:text-emerald-300">
      <span>Nginx /dl/ 零缓冲直通 + upstream keepalive 32 已激活</span>
      <span v-if="accelStats">
        片头缓存：{{ accelStats.files }} 个文件 / {{ formatBytes(accelStats.total_bytes) }} · 命中率 {{ (accelStats.hit_rate * 100).toFixed(1) }}%
      </span>
    </div>
    <div class="flex items-start justify-between gap-4 rounded-lg bg-[hsl(var(--muted))]/40 p-3">
      <div class="min-w-0">
        <div class="text-sm font-medium">启用片头首段缓存</div>
        <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">缓存每部影片开头片段加速 Emby/Infuse 探测与起播首帧，容量按 LRU 自动淘汰。</p>
      </div>
      <ToggleSwitch v-model="accelForm.head_cache_enabled" :disabled="!canWrite" />
    </div>
    <div class="grid grid-cols-1 gap-4 sm:grid-cols-3">
      <div>
        <label class="mb-1.5 block text-xs font-medium">单文件片头大小 (MB, 2-64)</label>
        <Input v-model.number="accelForm.head_cache_mb_per_file" type="number" min="2" max="64" :disabled="!canWrite" />
      </div>
      <div>
        <label class="mb-1.5 block text-xs font-medium">总缓存上限 (MB, 64-8192)</label>
        <Input v-model.number="accelForm.head_cache_max_total_mb" type="number" min="64" max="8192" :disabled="!canWrite" />
      </div>
      <div>
        <label class="mb-1.5 block text-xs font-medium">预读并发分片数 (1-4)</label>
        <Input v-model.number="accelForm.prefetch_chunks" type="number" min="1" max="4" :disabled="!canWrite" />
      </div>
    </div>
    <template #footer>
      <Button size="sm" :disabled="!canWrite || savingAccel" @click="handleSaveAccel">
        <Save class="mr-1 h-4 w-4" />
        {{ savingAccel ? '保存中...' : '保存加速参数' }}
      </Button>
      <Button size="sm" variant="outline" @click="loadAccelStats">刷新统计</Button>
      <Button v-if="canWrite" size="sm" variant="outline" @click="handleClearHeadCache">清空片头缓存</Button>
    </template>
  </SettingCard>
    </div>

    <div class="xl:col-span-5">
  <SettingCard
    title="多账号播放选路与负载均衡"
    description="同一网盘配置多个账号时控制 /dl2/ 播放解析的账号分配、缓存命中优先与自动故障切换（各账号播放权重可在「网盘账号 → 编辑」调整）"
    :icon="Activity"
  >
    <div class="space-y-4">
      <div class="grid gap-2.5 sm:grid-cols-2">
        <button
          v-for="opt in DL2_ROUTE_STRATEGY_OPTIONS"
          :key="opt.value"
          type="button"
          :disabled="!canWrite"
          class="flex flex-col items-start gap-1.5 rounded-xl border p-3 text-left transition-colors cursor-pointer disabled:cursor-not-allowed"
          :class="
            form.dl2_route_strategy === opt.value
              ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary))]/10 ring-1 ring-[hsl(var(--primary))]/40'
              : 'border-[hsl(var(--border))] bg-[hsl(var(--muted))]/25 hover:bg-[hsl(var(--muted))]/55'
          "
          @click="form.dl2_route_strategy = opt.value"
        >
          <div class="flex w-full items-center justify-between gap-1.5">
            <span class="text-xs font-semibold text-[hsl(var(--foreground))]">{{ opt.label }}</span>
            <span
              class="rounded px-1.5 py-0.5 text-[10px] font-medium"
              :class="
                form.dl2_route_strategy === opt.value
                  ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]'
                  : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'
              "
            >
              {{ opt.badge }}
            </span>
          </div>
          <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">{{ opt.desc }}</p>
        </button>
      </div>

      <div class="flex items-start justify-between gap-4 rounded-lg bg-[hsl(var(--muted))]/40 p-3">
        <div class="min-w-0">
          <div class="text-sm font-medium text-[hsl(var(--foreground))]">lsdir 缓存精准命中优先</div>
          <p class="mt-1 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
            开启后：若同网盘仅部分账号的目录缓存里存在该文件，直接锁定命中账号组选路，避免对无该文件的账号无效探盘；当多个账号目录结构一致（均命中）时，再按上方选路策略分配。
          </p>
        </div>
        <ToggleSwitch v-model="form.dl2_prefer_cached_account" :disabled="!canWrite" />
      </div>

      <div class="flex items-start justify-between gap-4 rounded-lg bg-[hsl(var(--muted))]/40 p-3">
        <div class="min-w-0">
          <div class="text-sm font-medium text-[hsl(var(--foreground))]">自动均衡（历史兼容开关）</div>
          <p class="mt-1 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
            开启后保留全局多账号自动故障切换与复用语义；单账号故障时将自动无缝切至其余可用候选账号。
          </p>
        </div>
        <ToggleSwitch v-model="form.auto_balance" :disabled="!canWrite" />
      </div>

      <!-- 播放直链访问 Token（可选安全锁 + 开与不开使用说明） -->
      <div class="space-y-2.5 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/25 px-3 py-3">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-1.5 text-xs font-medium text-[hsl(var(--foreground))]">
            <KeyRound class="h-3.5 w-3.5 text-amber-500" />
            <span>播放直链访问 Token（可选防盗链安全锁）</span>
          </div>
          <span
            class="rounded-full px-2 py-0.5 text-[10px] font-medium"
            :class="
              form.dl2_url_token.trim()
                ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'
            "
          >
            {{ form.dl2_url_token.trim() ? '已配置（保存后对 /dl2/ 与 /dl/ 生效）' : '未启用（留空不鉴权）' }}
          </span>
        </div>

        <div class="flex flex-wrap items-center gap-2">
          <div class="relative min-w-[220px] flex-1">
            <Input
              v-model="form.dl2_url_token"
              :type="showDl2UrlToken ? 'text' : 'password'"
              autocomplete="off"
              placeholder="留空 = 关闭鉴权；填写 4–128 位字母/数字/-/_/. 即可开启"
              :disabled="!canWrite"
              class="pr-9 font-mono text-xs"
            />
            <button
              type="button"
              class="absolute right-2 top-1/2 -translate-y-1/2 text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]"
              :title="showDl2UrlToken ? '隐藏 Token' : '显示 Token'"
              @click="showDl2UrlToken = !showDl2UrlToken"
            >
              <EyeOff v-if="showDl2UrlToken" class="h-3.5 w-3.5" />
              <Eye v-else class="h-3.5 w-3.5" />
            </button>
          </div>
          <Button
            type="button"
            variant="outline"
            size="sm"
            :disabled="!canWrite"
            @click="generateDl2UrlToken"
          >
            <RefreshCw class="mr-1 h-3.5 w-3.5" />
            一键生成
          </Button>
          <Button
            v-if="form.dl2_url_token.trim()"
            type="button"
            variant="outline"
            size="sm"
            @click="copyDl2UrlToken"
          >
            <Copy class="mr-1 h-3.5 w-3.5" />
            复制
          </Button>
          <Button
            v-if="form.dl2_url_token.trim()"
            type="button"
            variant="outline"
            size="sm"
            :disabled="!canWrite"
            @click="form.dl2_url_token = ''"
          >
            <Trash2 class="mr-1 h-3.5 w-3.5" />
            清空关闭
          </Button>
        </div>

        <div class="grid gap-2 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))] sm:grid-cols-2">
          <div class="rounded-md border border-amber-500/30 bg-amber-500/5 p-2">
            <div class="mb-0.5 font-medium text-[hsl(var(--foreground))]">开启（全新安装默认自动生成，公网推荐）</div>
            <p>
              保护暴露到公网 / DDNS / 反代的 <code>/dl2/</code> 与 <code>/dl/</code>，防止路径猜测盗刷网盘流量；Token 自动写入 <code>.strm</code>，内/外网播放均全自动无感（老用户升级不强开）。
            </p>
          </div>
          <div class="rounded-md border border-[hsl(var(--border))]/70 bg-[hsl(var(--background))]/70 p-2">
            <div class="mb-0.5 font-medium text-[hsl(var(--foreground))]">关闭（点「清空关闭」并保存）</div>
            <p>
              适合仅在<strong>局域网</strong>或 <strong>Tailscale / WireGuard</strong> 组网使用、且需手拼裸链的场景；清空保存后可一键更新存量 <code>.strm</code> 移除 <code>?token=</code>。
            </p>
          </div>
        </div>
        <p class="text-[11px] text-amber-700 dark:text-amber-300">
          提示：开启、更换或清空 Token 点击保存后，左侧卡片将直接提供一键<strong>「立即更新存量 .strm（0 风控后台）」</strong>按钮，无需切页即可原地刷新全部 <code>.strm</code> 中的 <code>?token=</code>（保留 NFO/海报与 Emby 播放记录）。
        </p>
      </div>

      <!-- 实时账号路由健康遥测 -->
      <div v-if="dl2Stats?.routing?.accounts?.length" class="space-y-2">
        <div class="flex items-center justify-between gap-2 text-xs">
          <span class="font-medium text-[hsl(var(--foreground))]">
            实时账号路由状态（{{ dl2Stats.routing.accounts.length }} 个已启用账号 · 故障切换 {{ dl2Stats.failover_switches ?? 0 }} 次）
          </span>
          <button
            type="button"
            class="inline-flex items-center gap-1 text-[11px] font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
            @click="router.push('/drives')"
          >
            去调整账号权重
          </button>
        </div>
        <div class="max-h-[380px] overflow-auto rounded-lg border border-[hsl(var(--border))]">
          <table class="w-full text-left text-xs">
            <thead class="sticky top-0 z-10 border-b border-[hsl(var(--border))] bg-[hsl(var(--muted))] text-[11px] text-[hsl(var(--muted-foreground))]">
              <tr>
                <th class="px-2.5 py-2 font-medium">账号 / 网盘</th>
                <th class="px-2 py-2 font-medium text-right">权重</th>
                <th class="px-2 py-2 font-medium text-right">健康分</th>
                <th class="px-2 py-2 font-medium text-right">选中 / 成功</th>
                <th class="px-2 py-2 font-medium text-right">均耗时</th>
                <th class="px-2.5 py-2 font-medium">状态</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-[hsl(var(--border))]">
              <tr v-for="acc in dl2Stats.routing.accounts" :key="acc.account_id" class="hover:bg-[hsl(var(--muted))]/25">
                <td class="px-2.5 py-1.5">
                  <div class="flex items-center gap-1.5">
                    <span class="font-medium text-[hsl(var(--foreground))]">{{ acc.account_name || `#${acc.account_id}` }}</span>
                    <code class="rounded bg-[hsl(var(--muted))] px-1 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">{{ acc.drive_key }}</code>
                  </div>
                </td>
                <td class="px-2 py-1.5 text-right tabular-nums">
                  <span
                    v-if="acc.weight === 0"
                    class="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300"
                  >
                    备胎 (0)
                  </span>
                  <span v-else class="font-medium text-[hsl(var(--foreground))]">{{ acc.weight }}</span>
                </td>
                <td class="px-2 py-1.5 text-right tabular-nums">
                  <span
                    class="font-semibold"
                    :class="
                      acc.health_score >= 80
                        ? 'text-emerald-600 dark:text-emerald-400'
                        : acc.health_score >= 50
                          ? 'text-amber-600 dark:text-amber-400'
                          : 'text-red-500'
                    "
                  >
                    {{ acc.health_score }}
                  </span>
                </td>
                <td class="px-2 py-1.5 text-right tabular-nums text-[hsl(var(--muted-foreground))]">
                  {{ acc.selected_count }} / {{ acc.success_count }}
                  <span v-if="acc.failover_in_count > 0" class="text-[10px] text-sky-600 dark:text-sky-400">(接管 {{ acc.failover_in_count }})</span>
                </td>
                <td class="px-2 py-1.5 text-right tabular-nums text-[hsl(var(--muted-foreground))]">
                  {{ acc.avg_resolve_ms !== null ? `${acc.avg_resolve_ms} ms` : '-' }}
                </td>
                <td class="px-2.5 py-1.5">
                  <div class="flex flex-wrap items-center gap-1">
                    <span
                      v-if="acc.in_cooldown"
                      class="rounded bg-red-500/15 px-1.5 py-0.5 text-[10px] font-medium text-red-600 dark:text-red-400"
                      :title="acc.last_error || ''"
                    >
                      冷却 {{ acc.cooldown_remaining_s }}s
                    </span>
                    <span
                      v-if="acc.vip_limited"
                      class="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300"
                      :title="acc.last_error || ''"
                    >
                      非会员大文件降权 {{ acc.vip_limited_remaining_s }}s
                    </span>
                    <span
                      v-if="!acc.in_cooldown && !acc.vip_limited"
                      class="rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-300"
                    >
                      正常
                    </span>
                    <span
                      v-if="acc.error_rate > 0"
                      class="text-[10px] text-amber-600 dark:text-amber-400"
                      :title="acc.last_error || ''"
                    >
                      错误率 {{ Math.round(acc.error_rate * 100) }}%
                    </span>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>
    <template #footer>
      <div class="flex flex-wrap items-center gap-2">
        <Button size="sm" :disabled="!canWrite || !configLoaded || savingDl302" @click="saveDl302">
          <Save class="mr-1 h-4 w-4" />
          {{ savingDl302 ? '保存中...' : '保存 302 路由设置' }}
        </Button>
        <Button size="sm" variant="outline" @click="loadDl2Stats">
          <RefreshCw class="mr-1 h-3.5 w-3.5" />
          刷新路由指标
        </Button>
      </div>
    </template>
  </SettingCard>

  <Dl2PlaybackProbeCard />
    </div>
  </div>
</template>
