<script setup lang="ts">
import { AlertTriangle, Bell, ListChecks, Play, Save, SlidersHorizontal, Trash2 } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { isRoutingSynced, isRoutingOffline, offlineSaveMessage, proxyBudgetError } from './routingPolicy'
import { routingMessage } from './dl302Guides'
import Dl302ProxyDetection from './Dl302ProxyDetection.vue'
import { modalTitles, jobsSubtitle, type WorkbenchState } from './useRoutingWorkbenchState'

const props = defineProps<{ state: WorkbenchState }>()
const {
  workbench, deployment, globalDraft, CROSS_DRIVE_LABELS, allowProxy, setProxyAllowed, drawer, pendingJobs,
  stale, busy, isDirty, saveStatus, saveLabel, saveDisabled, handleSaveAll, handleDiscardDraft,
  availableSimDrives, openSimModal, syncWarnings, preflightWarnings, parseTrustedCidrsInput, confirmProxy,
} = props.state

const offloadHints = {
  off: '原盘无法播放时，才换其他网盘。',
  wan_only: '在内网用原盘，外网优先用其他网盘。',
  always: '无论内网还是外网，都优先用其他网盘。',
}

const strategies = {
  priority: ['按顺序', '按顺序使用账号，账号忙或无法播放时换下一个。'],
  weighted_rr: ['按比例', '按「单号设置」里的分流比例轮流播放。'],
  smart: ['自动选', '根据响应速度和错误率挑选账号。'],
  sticky_ip: ['固定账号', '同一观众尽量固定使用同一个账号。'],
  least_used: ['按流量均衡', '优先把新播放分给今日流量用得最少的账号，适合 123 等多子号平摊流量。'],
}
</script>

<template>
  <div v-if="workbench && deployment" class="space-y-3 text-xs">
    <section data-testid="workbench-top-cockpit" class="rounded-[22px] border bg-[var(--panel)] shadow-sm">
      <div class="flex flex-wrap items-center justify-between gap-3 border-b px-3.5 py-3">
        <div class="flex flex-wrap items-center gap-1.5" role="toolbar" aria-label="分流工具">
          <Button size="sm" variant="outline" data-testid="workbench-jobs-toggle" :title="jobsSubtitle" @click="drawer = 'jobs'">
            <ListChecks class="size-3.5" />{{ modalTitles.jobs }}
            <span class="rounded-full bg-[#E5B869]/20 px-1.5 text-[var(--ink-gold)]">({{ pendingJobs ?? '—' }})</span>
          </Button>
          <Button size="sm" variant="outline" data-testid="workbench-cleanup-toggle" @click="drawer = 'cleanup'">
            <Trash2 class="size-3.5" />子号清理
          </Button>
          <Button size="sm" variant="outline" data-testid="workbench-risk-toggle" @click="drawer = 'risk'">
            <Bell class="size-3.5" />风控告警
          </Button>
          <Button size="sm" variant="outline" data-testid="workbench-simulate-open-btn"
            :disabled="!availableSimDrives.length" @click="openSimModal"><Play class="size-3.5" />模拟预演</Button>
          <span class="mx-0.5 h-4 w-px bg-border" aria-hidden="true" />
          <Button size="sm" variant="outline" data-testid="workbench-advanced-engine-toggle" @click="drawer = 'advanced-engine'">
            <SlidersHorizontal class="size-3.5" />更多设置
          </Button>
        </div>
        <div data-testid="workbench-save-bar" class="flex flex-wrap items-center gap-2">
          <span role="status" :class="isDirty || stale ? 'text-[var(--ink-gold)]' : 'text-muted-foreground'">{{ saveStatus }}</span>
          <Button size="sm" variant="ghost" data-testid="workbench-discard-btn" :disabled="busy || (!isDirty && !stale)"
            @click="handleDiscardDraft">{{ stale ? '放弃修改并刷新' : '放弃' }}</Button>
          <Button size="sm" class="gold-save" :disabled="saveDisabled" @click="handleSaveAll"><Save class="size-3.5" />{{ saveLabel }}</Button>
        </div>
      </div>
      <div class="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-3 p-3.5">
        <section class="policy">
          <h4>本机中转流量
            <button type="button" data-testid="workbench-proxy-toggle" class="text-[var(--ink-gold)] underline underline-offset-4"
              @click="drawer = 'proxy'">中转与反向代理 ⚙</button>
          </h4>
          <div class="segments grid-cols-2">
            <button type="button" data-testid="proxy-allow" :aria-pressed="allowProxy" @click="setProxyAllowed(true)">允许中转</button>
            <button type="button" data-testid="environment-cloud_vps" :aria-pressed="!allowProxy" @click="setProxyAllowed(false)">只直连网盘</button>
          </div>
          <p v-if="!allowProxy">本机不转发视频，传到其他网盘时只用零流量秒传。</p>
          <button v-else-if="proxyBudgetError(deployment)" type="button" class="text-left text-[var(--ink-gold)]"
            @click="drawer = 'proxy'">{{ proxyBudgetError(deployment) }} 去调整 →</button>
          <p v-else-if="deployment.proxy.max_streams === 0 && deployment.proxy.max_mbps === 0">本机零中转（仅 302 跳转，由边缘云负责中转）</p>
          <p v-else>已选 {{ deployment.proxy.enabled_drives.length }} 个网盘 · {{ deployment.proxy.max_streams }} 路 / {{ deployment.proxy.max_mbps }} Mbps</p>
        </section>
        <section class="policy">
          <h4>多号分流方式<span>同盘多号生效</span></h4>
          <div class="segments route-options">
            <button v-for="([label], mode) in strategies" :key="mode" type="button" :data-testid="'route-' + mode"
              :aria-pressed="globalDraft.route_strategy === mode" @click="globalDraft.route_strategy = mode">{{ label }}</button>
          </div>
          <p>{{ strategies[globalDraft.route_strategy]?.[1] ?? strategies.priority[1] }}</p>
        </section>
        <section class="policy">
          <h4>换其他网盘播放<span>有其他网盘同片时生效</span></h4>
          <div class="segments grid-cols-3">
            <button v-for="(label, mode) in CROSS_DRIVE_LABELS" :key="mode" type="button" :data-testid="'offload-' + mode" :title="offloadHints[mode]"
              :aria-pressed="globalDraft.cross_drive_offload_mode === mode" @click="globalDraft.cross_drive_offload_mode = mode">{{ label }}</button>
          </div>
          <p>别的网盘里也有同一部片时，看片自动换过去放，替原盘减压。</p>
        </section>
        <section class="policy">
          <label class="flex items-center justify-between gap-2 font-semibold">子号之间互传影片
            <input v-model="globalDraft.peer_sub_relay_enabled" type="checkbox" role="switch"
              data-testid="workbench-peer-relay-toggle" class="relay-switch shrink-0" />
          </label>
          <p>给新子号复制影片时，优先让已经有片的老子号分享过去，少占用主号分享次数（仅 115 / 夸克 / UC 生效）。</p>
        </section>
      </div>
    </section>
    <Dl302ProxyDetection v-if="drawer !== 'proxy'" :state="workbench" :trusted="parseTrustedCidrsInput()" @trust="confirmProxy" />
    <p v-if="!allowProxy && workbench.accounts.some(a => ['xunlei', 'baidu'].includes(a.drive_type))"
      role="alert" class="rounded-xl bg-amber-500/10 p-3">当前模式下迅雷/百度无法播放。请选择允许中转，并勾选对应网盘。</p>
    <div v-if="!stale && !isRoutingSynced(workbench)" role="alert" class="rounded-xl bg-amber-500/10 p-2 text-[11px] text-amber-800 dark:text-amber-200">
      <template v-if="isRoutingOffline(workbench)">
        <span class="bg-amber-500/10">{{ offlineSaveMessage }}</span>
        <p>播放服务尚未就绪，观看地址和冷却记录可能有延迟。</p>
      </template>
      <p v-else>规则已保存，播放服务尚未确认生效。</p>
      <p v-if="workbench.go_snapshot_error" class="break-all">{{ routingMessage(workbench.go_snapshot_error, '同步失败，请稍后重新检查同步。') }}</p>
    </div>
    <p v-for="warning in (!stale ? syncWarnings : [])" :key="warning" class="rounded-xl bg-amber-500/10 p-2 text-[11px] text-amber-800 dark:text-amber-200">{{ warning }}</p>
    <div
      v-if="preflightWarnings.length"
      data-testid="workbench-preflight-warnings"
      class="space-y-2"
    >
      <div
        v-for="warn in preflightWarnings"
        :key="warn.id"
        class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/40 bg-amber-500/10 px-3.5 py-2 text-[11.5px] leading-relaxed text-amber-800 dark:text-amber-200"
      >
        <div class="flex items-start gap-2 min-w-0 flex-1">
          <AlertTriangle class="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-500" />
          <span>{{ warn.text }}</span>
        </div>
        <Button
          v-if="warn.action === 'trusted_proxy'"
          variant="outline"
          size="sm"
          class="h-7 shrink-0 px-2.5 text-[11px]"
          @click="drawer = 'proxy'"
        >
          设置可信反向代理
        </Button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.policy { display: flex; flex-direction: column; gap: 10px; border: 1px solid hsl(var(--border)); background: hsl(var(--muted) / .28); border-radius: 14px; padding: 12px; }
.policy h4 { display: flex; justify-content: space-between; flex-wrap: wrap; gap: 4px; font-weight: 600; }
.policy h4 span, .policy p { color: hsl(var(--muted-foreground)); font-weight: 400; line-height: 1.55; }
.segments { display: grid; gap: 2px; background: hsl(var(--card)); border-radius: 10px; padding: 3px; border: 1px solid hsl(var(--border)); }
.segments.route-options { display: flex; flex-wrap: wrap; }
.route-options button { flex: 1 1 5rem; }
.segments button { cursor: pointer; border-radius: 7px; padding: 6px 0; border: 1px solid transparent; }
.segments button:hover { background: var(--wash); }
.segments button[aria-pressed=true] { border-color: var(--gold); background: var(--wash); font-weight: 600; }
.gold-save, .relay-switch:checked {
  background: linear-gradient(130deg, var(--gold), #cd983e);
  color: #1c1914;
}
.relay-switch {
  cursor: pointer;
  appearance: none;
  width: 34px;
  height: 19px;
  padding: 3px;
  background: hsl(var(--muted-foreground) / .45);
  border-radius: 99px;
}
.relay-switch::before {
  display: block;
  content: '';
  width: 13px;
  height: 13px;
  background: white;
  border-radius: 50%;
  transition: transform .2s;
}
.relay-switch:checked::before { transform: translateX(15px); }
</style>
