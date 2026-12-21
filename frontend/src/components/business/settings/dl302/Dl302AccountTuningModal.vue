<script setup lang="ts">
import { computed, ref } from 'vue'
import { ChevronDown, ChevronRight } from 'lucide-vue-next'
import BaseModal from '@/components/ui/BaseModal.vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import type { WorkbenchState } from './useRoutingWorkbenchState'
import type { RoutingWorkbenchAccountRow } from '@/api/dl302'
import type { RoutingDrive } from '@/types/dl302'

const props = defineProps<{ state: WorkbenchState; acc: RoutingWorkbenchAccountRow }>()
const { accountDrafts, globalDraft, allowProxy, tuningId, presetAutoFilled115Ids, changeCount, openLeaseDetailModal } = props.state
const expanded = ref(false)
const builtin = computed(() => props.state.driveBuiltinPolicy(props.acc.drive_type))
const copyOptions = computed(() => {
  const drive = props.acc.drive_type as RoutingDrive
  const workbench = props.state.workbench.value
  const provider = workbench?.provider_capabilities?.[drive]
  const effective = workbench?.compiled_policy?.effective_drives?.[drive]
  const mode = effective?.seed_mode ?? provider?.seed_mode
  const existingOnly = provider?.seed_mode === 'existing_only' || mode === 'existing_only' || mode === 'mirror_required'
  // 入库后分批复制与点播时复制是两项独立能力，秒传也不需要创建分享。
  const share = effective?.supports_same_drive_share_jit ?? provider?.supports_same_drive_share_jit
  const rapid = effective?.supports_rapid_quick_prep ?? provider?.supports_rapid_quick_prep
  return {
    existingOnly,
    mirror: !existingOnly && mode === 'scheduled_mirror',
    jit: !existingOnly && (share || (mode === 'rapid_if_available' && rapid)),
  }
})
</script>

<template>
  <BaseModal open z-class="z-[85]" size="xl" content-class="!max-h-[85dvh]" body-class="p-4 sm:p-5 space-y-4"
    :title="'单号设置 · ' + acc.name" @close="tuningId = undefined">
    <div data-testid="tuning-builtin-policy-summary" class="rounded-lg bg-sky-500/10 p-3 text-xs">
      <p class="font-medium">网盘默认设置（标明跟随默认的项目可留空）</p>
      <div class="mt-1.5 flex flex-wrap gap-1 text-muted-foreground">
        <span v-for="chip in builtin.chips" :key="chip" class="rounded bg-background/75 px-2 py-1">{{ chip }}</span>
      </div>
      <p class="mt-2 leading-relaxed text-muted-foreground">{{ builtin.summary }}</p>
    </div>
    <div class="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4 text-xs">
      <label class="space-y-1">
        <span class="font-medium text-[hsl(var(--foreground))]">同时观看的地址数（留空跟随默认）</span>
        <Input
          v-model="accountDrafts[acc.id].strict_lease_max_ips"
          @update:model-value="presetAutoFilled115Ids.delete(acc.id)"
          type="number"
          min="0"
          max="100"
          :placeholder="builtin.defaultMaxIpsPlaceholder"
          class="h-8 text-xs"
        />
      </label>
      <label class="space-y-1">
        <span class="font-medium text-[hsl(var(--foreground))]">更换地址后等待几分钟（0 表示不另设限制）</span>
        <Input
          v-model="accountDrafts[acc.id].ip_switch_cooldown_min"
          @update:model-value="presetAutoFilled115Ids.delete(acc.id)"
          type="number"
          min="0"
          max="1440"
          :placeholder="builtin.defaultCooldownPlaceholder"
          class="h-8 text-xs"
        />
      </label>
      <label class="space-y-1">
        <span class="font-medium text-[hsl(var(--foreground))]">分流比例（0–100，0 表示最后使用）</span>
        <Input v-model.number="accountDrafts[acc.id].dl2_weight" type="number" min="0" max="100" class="h-8 text-xs" />
      </label>
      <label v-if="acc.account_role === 'master'" class="space-y-1">
        <span class="font-medium text-[hsl(var(--foreground))]">主号保护策略</span>
        <select
          v-model="accountDrafts[acc.id].master_playback_policy"
          class="h-8 w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs"
        >
          <option value="inherit">继承全局默认</option>
          <option value="master_fallback_only">优先子号，主号接手</option>
          <option value="master_storage_only" :disabled="acc.can_master_storage_only === false">
            {{ acc.can_master_storage_only === false ? '只存片，不播放（需先绑定子号或在其他网盘备份）' : '只存片，不播放' }}
          </option>
          <option value="master_active">主号正常参与播放</option>
        </select>
      </label>
      <label v-else-if="acc.account_role === 'sub_player'" class="space-y-1">
        <span class="font-medium text-[hsl(var(--foreground))]">何时复制到子号</span>
        <span v-if="copyOptions.existingOnly" class="block text-muted-foreground">
          该网盘暂不支持自动跨号复制，仅使用子号已有影片
        </span>
        <select
          v-else
          v-model="accountDrafts[acc.id].offload_mode"
          class="h-8 w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs"
        >
          <option value="auto">按网盘自动选择（推荐）</option>
          <option v-if="copyOptions.mirror" value="post_ingest_mirror">影片入库后分批复制（115 推荐）</option>
          <option v-if="copyOptions.jit" value="jit">有人点播时再复制（节省子号空间）</option>
          <option value="existing_only">只播放子号已有的影片，不自动复制</option>
        </select>
      </label>
      <label v-else class="space-y-1">
        <span class="font-medium text-[hsl(var(--foreground))]">主备优先顺序（越小越先）</span>
        <Input v-model.number="accountDrafts[acc.id].priority" type="number" min="0" max="9999" class="h-8 text-xs" />
      </label>
      <label v-if="allowProxy" class="space-y-1 sm:col-span-2 lg:col-span-4">
        <div class="flex items-center justify-between gap-2">
          <span class="font-medium text-[hsl(var(--foreground))]">账号专用代理地址（留空不改）</span>
          <button
            v-if="acc.proxy_url_masked && !accountDrafts[acc.id].clear_proxy"
            type="button"
            class="text-[11px] text-rose-500 hover:underline cursor-pointer"
            @click="accountDrafts[acc.id].clear_proxy = true; accountDrafts[acc.id].proxy_url = ''"
          >
            清除代理
          </button>
        </div>
        <Input
          v-model="accountDrafts[acc.id].proxy_url"
          :disabled="accountDrafts[acc.id].clear_proxy"
          :placeholder="acc.proxy_url_masked ? `已绑定 ${acc.proxy_url_masked}（留空保持）` : '填写代理地址'"
          class="h-8 font-mono text-xs"
        />
      </label>
      <label class="flex cursor-pointer items-start gap-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] p-3 sm:col-span-2 lg:col-span-4">
        <input
          v-model="accountDrafts[acc.id].always_proxy"
          :data-testid="`workbench-always-proxy-${acc.id}`"
          type="checkbox"
          role="switch"
          class="mt-0.5 size-4 shrink-0 accent-amber-500"
        />
        <span class="space-y-1">
          <strong class="block font-medium text-[hsl(var(--foreground))]">始终走服务器中转</strong>
          <span class="block leading-relaxed text-[hsl(var(--muted-foreground))]">
            将该账号播放收敛到当前服务器单一固定出口 IP，避免 115 等网盘异地多 IP 冲突。开启后不再下发直连 302；若中转未开启、该网盘未加入中转白名单或预算耗尽，将直接拒绝播放。
          </span>
        </span>
      </label>
    </div>

    <!-- 折叠的进阶参数（获取链接频率 / 日上限 / 扫盘速度 / 缓存目录与配额） -->
    <div class="border-t border-[hsl(var(--border)/0.5)] pt-2">
      <button
        type="button"
        :data-testid="`workbench-tune-more-${acc.id}`"
        class="inline-flex items-center gap-1 text-[11px] font-medium text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
        @click="expanded = !expanded"
      >
        <ChevronDown v-if="expanded" class="h-3.5 w-3.5" />
        <ChevronRight v-else class="h-3.5 w-3.5" />
        {{ expanded ? '收起进阶参数' : '展开更多进阶参数（获取链接频率 · 日上限 · 扫盘速度 · 分组 · 缓存目录）' }}
      </button>
      <div v-if="expanded" class="mt-2.5 grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4 text-xs">
        <label v-if="acc.account_role === 'master' || acc.account_role === 'sub_player'" class="space-y-1">
          <span class="font-medium text-[hsl(var(--foreground))]">主备优先顺序（越小越先）</span>
          <Input v-model.number="accountDrafts[acc.id].priority" type="number" min="0" max="9999" class="h-8 text-xs" />
        </label>
        <label class="space-y-1">
          <span class="font-medium text-[hsl(var(--foreground))]">每秒最多获取链接几次（留空不限）</span>
          <Input v-model="accountDrafts[acc.id].dl2_max_qps" type="number" step="0.5" min="0" max="50" placeholder="不限" class="h-8 text-xs" />
        </label>
        <label class="space-y-1">
          <span class="font-medium text-[hsl(var(--foreground))]">每日最多获取链接几次（留空不限）</span>
          <Input v-model="accountDrafts[acc.id].dl2_daily_redirect_limit" type="number" step="10" min="0" max="1000000" placeholder="不限" class="h-8 text-xs" />
        </label>
        <label class="space-y-1">
          <span class="font-medium text-[hsl(var(--foreground))]">空间用量提醒 (%)</span>
          <Input v-model.number="accountDrafts[acc.id].capacity_warning_threshold" type="number" min="1" max="100" class="h-8 text-xs" />
        </label>
        <label class="space-y-1">
          <span class="font-medium text-[hsl(var(--foreground))]">扫盘速度（次/秒，留空自动）</span>
          <Input v-model="accountDrafts[acc.id].scan_rps" type="number" step="0.1" min="0" max="20" :placeholder="builtin.defaultScanRpsPlaceholder" class="h-8 text-xs" />
          <p class="text-[11px] leading-snug text-muted-foreground">扫库或核对缓存目录时的请求速率，不影响播放，一般留空即可</p>
        </label>
        <label class="space-y-1">
          <span class="font-medium text-[hsl(var(--foreground))]">同时扫描的任务数 / 分组</span>
          <div class="flex items-center gap-1.5">
            <Input v-model="accountDrafts[acc.id].scan_concurrency" type="number" min="0" max="16" :placeholder="builtin.defaultScanConcurrencyPlaceholder" class="h-8 w-20 text-xs" />
            <Input v-model="accountDrafts[acc.id].account_group" type="text" maxlength="48" placeholder="分组标签" class="h-8 flex-1 text-xs" />
          </div>
          <p class="text-[11px] leading-snug text-muted-foreground">扫库或核对缓存目录时的请求速率，不影响播放，一般留空即可</p>
        </label>
        <label v-if="acc.account_role === 'sub_player' || acc.account_role === 'cas_backup'" class="space-y-1">
          <span class="font-medium text-[hsl(var(--foreground))]">缓存目录（不可为 /）</span>
          <Input
            v-model="accountDrafts[acc.id].replica_cache_dir"
            placeholder="/_cloudautostrm_play_cache"
            class="h-8 font-mono text-xs"
          />
        </label>
        <label v-if="acc.account_role === 'sub_player'" class="space-y-1">
          <span class="font-medium text-[hsl(var(--foreground))]">单号缓存配额上限 (GB，0 = 不限)</span>
          <Input
            v-model.number="accountDrafts[acc.id].replica_quota_gb"
            type="number"
            min="0"
            max="1000000"
            placeholder="200"
            class="h-8 text-xs"
          />
        </label>
        <label v-if="acc.drive_type !== 'openlist'" class="space-y-1">
          <span class="font-medium text-[hsl(var(--foreground))]">复制单个文件的大小上限（GB，留空不限）</span>
          <Input
            v-model="accountDrafts[acc.id].seed_max_file_size_gb"
            :data-testid="`workbench-seed-max-file-${acc.id}`"
            type="number"
            min="0"
            max="10000"
            placeholder="不限"
            class="h-8 text-xs"
          />
        </label>
        <label v-if="acc.drive_type !== 'openlist'" class="space-y-1">
          <span class="font-medium text-[hsl(var(--foreground))]">复制前预留空间（GB，留空默认 1 GB）</span>
          <Input
            v-model="accountDrafts[acc.id].seed_min_free_gb"
            :data-testid="`workbench-seed-min-free-${acc.id}`"
            type="number"
            min="0"
            max="100000"
            placeholder="默认 1 GB"
            class="h-8 text-xs"
          />
        </label>
        <label v-if="acc.drive_type === '115'" class="space-y-1">
          <span class="font-medium text-[hsl(var(--foreground))]">每日最多开几次分享（留空按全局，0 = 不限）</span>
          <Input
            v-model="accountDrafts[acc.id].daily_share_limit"
            :data-testid="`workbench-daily-share-limit-${acc.id}`"
            type="number"
            min="0"
            max="2000"
            :placeholder="`按全局 (${globalDraft.cloud115_daily_share_limit ?? 60})`"
            class="h-8 text-xs"
          />
        </label>
      </div>
    </div>
    <p v-if="acc.drive_type === '115'" class="text-xs text-muted-foreground">
      115 推荐同时使用 1 个观看地址，换地址等待 120 分钟。可在「中转与反向代理」中将内网设备按一个观看地址计算。
    </p>
    <template #footer>
      <Button variant="outline" size="sm" class="mr-auto" :data-testid="'workbench-release-leases-' + acc.id"
        @click="openLeaseDetailModal(acc)">观看地址与冷却明细</Button>
      <span v-if="changeCount" class="text-xs text-muted-foreground">{{ changeCount }} 项未保存</span>
      <Button size="sm" @click="tuningId = undefined">完成（回主栏保存）</Button>
    </template>
  </BaseModal>
</template>
