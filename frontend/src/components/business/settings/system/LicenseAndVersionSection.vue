<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  BookOpen, CalendarDays, ChevronDown, ExternalLink, FileKey2, KeyRound, MonitorSmartphone, RefreshCw,
  ShieldCheck, Sparkles, Unlink,
} from 'lucide-vue-next'
import {
  activateLicense, deactivateLicense, fetchRulesBundleStatus, refreshRulesBundle, triggerLicenseHeartbeat,
  type LicenseAndRulesStatus, type RulesBundleStatus,
} from '@/api/license'
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription,
  AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Skeleton } from '@/components/ui/skeleton'
import { useLicensePolicy } from '@/composables/useLicensePolicy'
import { copyToClipboard } from '@/lib/clipboard'
import { useToast } from '@/composables/useToast'
import LicenseSeatSwapModal from './LicenseSeatSwapModal.vue'
import {
  fallbackRange, formatLicenseKey, graceProgress, licenseTime, stateCopy, validLicenseKey,
} from './licensePresentation'

const PRO_SPONSOR_URL = 'https://www.hfchfc.top/#pro'

const { toast } = useToast()
const { isPro, state, status, loading, loadFailed, refreshLicensePolicy, applyLicenseStatus } = useLicensePolicy()

async function copyDeviceId() {
  const id = status.value?.device_id
  if (!id) return
  if (await copyToClipboard(id)) toast.success('已复制设备 ID')
  else toast.error('复制失败，请选中设备标识手动复制')
}

const copy = computed(() => stateCopy[state.value] ?? stateCopy.none)
const progress = computed(() => status.value && graceProgress(status.value))
const licenseKey = ref('')
const deviceLabel = ref('')
const serverUrl = ref('')
const offlineCert = ref('')
const swapOpen = ref(false)
const seatConflict = ref(0)
const confirmDeactivate = ref(false)
const pending = ref<'activate' | 'import' | 'deactivate' | 'rules' | 'heartbeat' | null>(null)
const busy = computed(() => pending.value !== null)
const server = computed(() => {
  const entered = serverUrl.value.trim()
  return entered && entered !== status.value?.server_url ? entered : undefined
})
const rulesDetail = ref<RulesBundleStatus | null>(null)
let rulesAbort: AbortController | null = null
let disposed = false
onBeforeUnmount(() => {
  disposed = true
  rulesAbort?.abort()
  rulesAbort = null
})

function applyRulesDetail(raw: unknown) {
  if (!raw || typeof raw !== 'object') return
  const obj = raw as Partial<RulesBundleStatus>
  if (!obj.counts || typeof obj.counts !== 'object') return
  rulesDetail.value = {
    version: String(obj.version || ''),
    updated_at: obj.updated_at ?? null,
    source: String(obj.source || 'builtin'),
    signature_verified: Boolean(obj.signature_verified),
    last_checked_at: obj.last_checked_at ?? null,
    counts: {
      anime_subgroups: Number(obj.counts.anime_subgroups || 0),
      pt_release_groups: Number(obj.counts.pt_release_groups || 0),
      anime_identify_rules: Number(obj.counts.anime_identify_rules || 0),
      noise_tokens: Number(obj.counts.noise_tokens || 0),
      title_prefixes: Number(obj.counts.title_prefixes || 0),
    },
    sample_titles: Array.isArray(obj.sample_titles) ? obj.sample_titles : [],
  }
}

async function loadRulesBundleDetail() {
  rulesAbort?.abort()
  const ctrl = new AbortController()
  rulesAbort = ctrl
  try {
    const res = await fetchRulesBundleStatus(ctrl.signal)
    if (disposed || ctrl.signal.aborted) return
    applyRulesDetail(res)
  } catch {
    // 非阻断辅助详情，静默回退至 status.rules_bundle
  } finally {
    if (rulesAbort === ctrl) rulesAbort = null
  }
}

onMounted(() => {
  void loadRulesBundleDetail()
})

const rulesSourceText = computed(() => {
  const src = rulesDetail.value?.source || status.value?.rules_bundle?.source || 'builtin'
  if (src === 'remote_signed' || src === 'signed_hot_update') return '来源：GitHub 在线签名同步'
  if (src === 'local_cached') return '来源：本地已验证规则包'
  return '来源：内置默认规则'
})

const rulesEntrySummary = computed(() => {
  const c = rulesDetail.value?.counts
  if (c) {
    const total =
      c.anime_identify_rules + c.anime_subgroups + c.pt_release_groups + c.noise_tokens + c.title_prefixes
    return `共 ${total} 条（番剧别名 ${c.anime_identify_rules} · 字幕组 ${c.anime_subgroups} · 发布组 ${c.pt_release_groups}）`
  }
  const extra = Number(status.value?.rules_bundle?.extra_audio_noise_count || 0)
  return extra > 0 ? `附加干扰词 ${extra} 条` : ''
})

watch(status, (data, previous) => {
  if (!data) return
  if (serverUrl.value === (previous?.server_url || '')) serverUrl.value = data.server_url || ''
  if (deviceLabel.value === (previous?.device_label || '')) deviceLabel.value = data.device_label || ''
}, { immediate: true })

function seatLimitReached(error: unknown) {
  const response = (error as { response?: { status: number; data?: {
    code?: string
    detail?: string | { code?: string }
    message?: string
  } } })?.response
  if (response?.status !== 409) return false
  const data = response.data
  const detail = typeof data?.detail === 'string' ? data.detail : data?.detail?.code
  return [data?.code, detail, data?.message].some(value => typeof value === 'string' && value.includes('SEAT_LIMIT_REACHED'))
}

function openDevices() {
  seatConflict.value = 0
  swapOpen.value = true
}

function handleSwapped(data: LicenseAndRulesStatus) {
  applyLicenseStatus(data)
  licenseKey.value = ''
  swapOpen.value = false
  if (data.tier === 'pro') toast.success('已完成换机并激活本机授权。')
  else toast.info(stateCopy[data.state]?.[1] || '请查看当前授权状态。')
}

async function handleActivate(offline = false) {
  if (busy.value) return
  if (offline ? !offlineCert.value.trim() : !validLicenseKey(licenseKey.value)) {
    toast.error(offline ? '请粘贴完整的离线证书。' : '请填写完整的 20 位授权码。')
    return
  }
  pending.value = offline ? 'import' : 'activate'
  try {
    const data = await activateLicense(offline
      ? { offline_cert_json: offlineCert.value.trim() }
      : { license_key: licenseKey.value, device_label: deviceLabel.value.trim() || undefined, server_url: server.value })
    if (disposed) return
    applyLicenseStatus(data)
    swapOpen.value = false
    if (offline) offlineCert.value = ''
    else licenseKey.value = ''
    if (data.tier === 'pro') toast.success(offline ? '离线证书已导入。' : '本机授权已激活。')
    else toast.info(stateCopy[data.state]?.[1] || '请查看当前授权状态。')
  } catch (error) {
    if (disposed) return
    if (!offline && seatLimitReached(error)) {
      seatConflict.value++
      swapOpen.value = true
    } else {
      toast.error(offline ? '证书无法导入，请核对证书内容和所属设备。' : '暂时无法激活，请核对授权码和授权站连接。')
    }
  } finally {
    pending.value = null
  }
}

async function handleDeactivate() {
  if (busy.value) return
  confirmDeactivate.value = false
  pending.value = 'deactivate'
  try {
    const data = await deactivateLicense({
      license_key: validLicenseKey(licenseKey.value) ? licenseKey.value : undefined, server_url: server.value,
    })
    if (disposed) return
    applyLicenseStatus(data)
    licenseKey.value = ''
    if (data.remote_unbound) toast.success('本机已解绑，席位已释放。')
    else toast.info('本机证书已移除。需要释放席位时，可联网输入授权码管理已绑设备。')
  } catch {
    if (!disposed) toast.error('暂时无法解绑本机，请刷新状态后重试。')
  } finally {
    pending.value = null
  }
}

async function handleHeartbeat() {
  if (busy.value) return
  pending.value = 'heartbeat'
  try {
    const data = await triggerLicenseHeartbeat({ server_url: server.value })
    if (disposed) return
    if (data && 'state' in data) applyLicenseStatus(data)
    else await refreshLicensePolicy()
    if (disposed) return
    if (loadFailed.value || (data && 'ok' in data && !data.ok)) toast.info('暂时无法确认续租结果，请刷新状态。')
    else if (state.value === 'pro_active') toast.success('已联网同步授权。')
    else toast.info(copy.value[1])
  } catch {
    if (!disposed) toast.error('暂时无法同步续租，请检查网络和本机时间。')
  } finally {
    pending.value = null
  }
}

async function handleRefreshRules() {
  if (busy.value) return
  pending.value = 'rules'
  try {
    rulesAbort?.abort()
    const result = await refreshRulesBundle({ force: false })
    if (disposed) return
    applyRulesDetail(result)
    if (result.updated) toast.success('社区签名规则包已更新。')
    else if (result.gated_by_policy) toast.info('当前使用内置词典，标准整理可以照常使用。')
    else if (result.not_modified) toast.info('社区签名规则包已是最新版本。')
    else if (result.offline_fallback) toast.info('暂时无法获取新规则，继续使用当前规则。')
    else toast.info('已检查社区签名规则包。')
    await refreshLicensePolicy()
  } catch {
    if (!disposed) toast.error('暂时无法检查更新，现有词典仍可使用。')
  } finally {
    pending.value = null
  }
}

const comparison = [
  [
    '账号与设备',
    '不限时；10 大网盘每种限绑 1 个账号；基础 OpenList 独立连接',
    '包含基础版全部能力；支持同网盘多账号与主子号分工；限绑 1 台自用设备与自助换机（¥25/季 · ¥68/年 · ¥168/v3.x 系列研究赞赏）',
  ],
  [
    '离线使用',
    '本地运行，无需联网核验',
    '联网核验后有 14 天断网宽限，到期后将自动回落基础版',
  ],
  [
    '播放与 CAS',
    '单账号 302 直连、Emby / Jellyfin 反代、WebDAV、8 路流式代理；支持手动创建与播放已有 .cas 清单',
    '多账号轮换与主子号分工、子号自动复制影片、CAS 跨盘自动切换与 404 自动补救、64 路流式代理（最高 1000 Mbps）、多节点边缘分流',
  ],
  [
    '风控与插件',
    '115 单出口与 120 分钟安全保护常驻、内置写入限速保护、音乐流 STRM 内测插件',
    '分流与风控工作台、115 按地区分配与极速全量扫描、123 子号自动清理恢复、PT 下载与保种（内测）、OpenList 海外网盘托管',
  ],
  [
    '追剧整理与 AI',
    '固定链接轻量追剧、规则与 TMDB 识别、AI 运维助手 35 项全工具、生成 .strm、NFO 刮削、媒体库健康扫描',
    '无限任务与无主链动态搜源、跨盘切备链、智能自动洗版、全自动订阅与监控整理、三方对账一键自愈、媒体信息云端缓存与社区规则包热更新',
  ],
]
</script>

<template>
  <section
    id="license-version"
    aria-labelledby="license-heading"
    class="@container space-y-5 rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 text-[hsl(var(--foreground))] sm:p-5"
  >
    <header class="flex flex-wrap items-center justify-between gap-3">
      <div class="flex flex-wrap items-center gap-2">
        <ShieldCheck class="size-5 text-[#95651b] dark:text-[#E5B869]" />
        <h3 id="license-heading" class="text-base font-semibold">授权与版本</h3>
        <span v-if="status" class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 font-mono text-xs">{{ status.app_version }}</span>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <a
          :href="PRO_SPONSOR_URL"
          target="_blank"
          rel="noopener noreferrer"
          data-testid="license-get-pro-link"
          class="inline-flex items-center gap-1.5 rounded-lg border border-[#E5B869]/55 bg-[#E5B869]/15 px-3 py-1.5 text-xs font-semibold text-[#795018] transition-colors hover:bg-[#E5B869]/25 dark:text-[#E5B869]"
        >
          <Sparkles class="size-3.5" />
          <span>获取 Pro 授权码</span>
          <ExternalLink class="size-3 opacity-75" />
        </a>
        <Button size="sm" variant="outline" :disabled="loading || busy" @click="refreshLicensePolicy()">
          <RefreshCw class="mr-1.5 size-3.5" :class="{ 'animate-spin': loading }" />
          刷新状态
        </Button>
      </div>
    </header>
    <p v-if="loadFailed" role="alert" class="text-xs">
      暂时无法读取授权状态，请稍后刷新。{{ status ? '下方为上次读取的结果。' : '' }}
    </p>
    <Skeleton v-if="!status && !loadFailed" class="h-44 w-full rounded-2xl" />
    <div v-if="status" class="grid gap-3 text-xs leading-relaxed text-[hsl(var(--muted-foreground))] @xl:grid-cols-2 @5xl:grid-cols-4">
      <article class="license-cell" :class="{ 'is-pro': isPro }">
        <h4>
          <ShieldCheck />当前授权
          <span v-if="state !== 'none' && state !== 'pro_active'"> · {{ isPro ? 'Pro' : '公益基础版' }}</span>
        </h4>
        <strong
          class="w-fit rounded-full px-2.5 py-1"
          :class="isPro ? 'bg-[#E5B869]/25 text-[#795018] dark:text-[#E5B869]' : 'bg-[hsl(var(--muted))] text-[hsl(var(--foreground))]'"
        >
          {{ copy[0] }}
        </strong>
        <p v-if="state === 'revoked' && status.revoke_reason === 'seat_unbound'">本机席位已释放。可在「管理已绑设备 / 换机」中查看其他设备。</p>
        <p v-else>{{ copy[1] }}</p>
        <p v-if="status.clock_rolled_back && state !== 'time_untrusted'">请校准本机时间，再联网同步续租。</p>
        <p v-if="status.masked_key" class="break-all font-mono">{{ status.masked_key }}</p>
      </article>

      <article class="license-cell">
        <h4><CalendarDays />有效期与离线使用</h4>
        <strong v-if="state === 'none'">基础版不限时</strong>
        <strong v-else-if="state === 'legacy_grace'">
          {{ status.legacy_grace_until ? '过渡至 ' + licenseTime(status.legacy_grace_until) : '过渡期内可用 Pro' }}
        </strong>
        <strong v-else-if="status.expires_at">授权至 {{ licenseTime(status.expires_at) }}</strong>
        <strong v-else-if="status.days_remaining != null">授权剩余 {{ status.days_remaining }} 天</strong>
        <strong v-else>{{ isPro ? '当前版本可用 Pro' : '基础版不限时' }}</strong>
        <p v-if="state === 'grace' && status.grace_until">续租宽限至 {{ licenseTime(status.grace_until) }}</p>
        <template v-if="progress">
          <div class="flex flex-wrap justify-between gap-1">
            <span>{{ progress.total }} 天{{ progress.title }}</span>
            <span class="font-medium tabular-nums text-[hsl(var(--foreground))]">剩余 {{ progress.days }} 天</span>
          </div>
          <div
            role="progressbar"
            :aria-label="progress.title"
            aria-valuemin="0"
            :aria-valuemax="progress.total"
            :aria-valuenow="progress.days"
            :aria-valuetext="`剩余 ${progress.days} 天`"
            class="h-1.5 overflow-hidden rounded-full bg-[hsl(var(--border))]"
          >
            <div class="h-full rounded-full bg-[#E5B869] transition-[width]" :style="{ width: `${progress.days / progress.total * 100}%` }" />
          </div>
          <p v-if="state !== 'legacy_grace' && progress.until">离线至 {{ licenseTime(progress.until) }}</p>
        </template>
        <p v-else-if="state === 'none'">无需联网续租。</p>
        <p v-else-if="state === 'pro_active' || state === 'grace'">暂无离线宽限记录，可联网同步续租。</p>
        <p v-if="status.last_verified_at || (progress && state !== 'legacy_grace')">
          上次联网核验 {{ licenseTime(status.last_verified_at) }}
        </p>
      </article>

      <article class="license-cell">
        <h4><MonitorSmartphone />设备席位</h4>
        <strong class="tabular-nums">{{ status.seats_used }} / {{ status.max_seats || 1 }} 台</strong>
        <p>{{ fallbackRange(status.fallback_max_version) }}</p>
        <Button variant="outline" size="sm" class="mt-auto self-start" :disabled="busy" @click="openDevices">
          管理已绑设备 / 换机
        </Button>
      </article>

      <article data-testid="community-rules-bundle-card" class="license-cell">
        <h4><BookOpen />社区签名规则包</h4>
        <p>自动同步番剧字幕组识别与各网盘防风控参数（默认每日通过 GitHub 自动检查更新）</p>
        <div class="flex flex-wrap items-center gap-1.5">
          <strong>{{ (rulesDetail?.version || status.rules_bundle.version || '内置规则').replace(/^builtin-/, '') }}</strong>
          <span
            v-if="rulesDetail?.signature_verified || status.rules_bundle.source === 'signed_hot_update'"
            class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-300"
          >
            已验证
          </span>
        </div>
        <p>{{ rulesSourceText }}</p>
        <p v-if="rulesEntrySummary" class="tabular-nums">{{ rulesEntrySummary }}</p>
        <p v-if="rulesDetail?.updated_at || status.rules_bundle.updated_at">
          更新于 {{ licenseTime(rulesDetail?.updated_at || status.rules_bundle.updated_at) }}
        </p>
        <div class="mt-auto flex flex-wrap gap-x-4 gap-y-1">
          <button type="button" class="license-action" :disabled="busy" @click="handleRefreshRules">
            {{ pending === 'rules' ? '检查中…' : '立即检查更新' }}
          </button>
          <button type="button" class="license-action" :disabled="busy" @click="handleHeartbeat">
            {{ pending === 'heartbeat' ? '同步中…' : '立即同步续租' }}
          </button>
        </div>
      </article>
    </div>

    <form class="space-y-3 border-t border-[hsl(var(--border))] pt-4" @submit.prevent="handleActivate()">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <h4 class="text-sm font-semibold">激活与换机</h4>
        <a
          :href="PRO_SPONSOR_URL"
          target="_blank"
          rel="noopener noreferrer"
          class="inline-flex items-center gap-1 text-xs font-medium text-[#95651b] hover:underline dark:text-[#E5B869]"
        >
          <span>还没有授权码？前往官网了解赞助支持与自助获取</span>
          <ExternalLink class="size-3" />
        </a>
      </div>
      <div class="grid gap-3 text-xs @xl:grid-cols-2 @4xl:grid-cols-[1.4fr_1fr_1fr]">
        <label class="space-y-1.5 @xl:col-span-2 @4xl:col-auto">
          <span>授权码（20 位）</span>
          <Input
            :model-value="licenseKey"
            :disabled="busy"
            placeholder="CAS-PRO-XXXXX-XXXXX-XXXXX-XXXXX"
            autocomplete="off"
            spellcheck="false"
            class="font-mono text-xs"
            @update:model-value="licenseKey = formatLicenseKey($event)"
          />
        </label>
        <label class="space-y-1.5">
          <span>本机备注名（可选）</span>
          <Input v-model="deviceLabel" :disabled="busy" placeholder="客厅群晖 NAS" class="text-xs" />
        </label>
        <label class="space-y-1.5">
          <span>授权站地址（可选）</span>
          <Input v-model="serverUrl" :disabled="busy" type="url" placeholder="默认使用系统配置" class="text-xs" />
        </label>
      </div>
      <div class="flex flex-wrap items-center justify-end gap-2">
        <Button
          type="button"
          size="sm"
          variant="outline"
          :disabled="!status || state === 'none' || state === 'legacy_grace' || busy"
          @click="confirmDeactivate = true"
        >
          <Unlink class="mr-1.5 size-3.5" />{{ pending === 'deactivate' ? '解绑中…' : '解绑本机' }}
        </Button>
        <Button type="submit" size="sm" :disabled="busy">
          <KeyRound class="mr-1.5 size-3.5" />{{ pending === 'activate' ? '激活中…' : '激活授权' }}
        </Button>
      </div>
    </form>

    <details class="group rounded-xl border border-[hsl(var(--border))]">
      <summary class="flex cursor-pointer list-none items-center gap-2 p-3 text-sm font-medium">
        <FileKey2 class="size-4" />断网离线导入证书
        <ChevronDown class="ml-auto size-4 transition-transform group-open:rotate-180" />
      </summary>
      <div class="space-y-2 px-3 pb-3 text-xs">
        <div v-if="status?.device_id" class="flex flex-wrap items-center gap-2 rounded-lg bg-muted/50 p-2">
          <div class="min-w-0 flex-1 basis-48">
            <span>本机设备标识（64 位）</span>
            <code class="mt-1 block select-all break-all text-[11px]">{{ status.device_id }}</code>
          </div>
          <Button type="button" size="sm" variant="outline" @click="copyDeviceId">复制设备 ID</Button>
        </div>
        <label class="block space-y-2">
          <span>请粘贴为本机签发的完整证书，无需填写授权码。</span>
          <textarea
            v-model="offlineCert"
            rows="4"
            spellcheck="false"
            autocomplete="off"
            :disabled="busy"
            placeholder="粘贴离线证书内容"
            class="w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] p-3 font-mono focus-visible:outline-[#E5B869]"
          />
        </label>
        <Button type="button" variant="outline" size="sm" :disabled="busy" @click="handleActivate(true)">
          {{ pending === 'import' ? '导入中…' : '导入证书' }}
        </Button>
      </div>
    </details>

    <div class="space-y-2.5 text-xs leading-relaxed">
      <h4 class="text-sm font-semibold">公益基础版与 Pro 赞助进阶能力</h4>
      <p>基础版面向个人自建。Pro 为愿意赞助项目持续开发与维护的用户提供额外的进阶能力。</p>
      <div class="overflow-hidden rounded-xl border border-[hsl(var(--border))]">
        <table class="w-full table-fixed text-left">
          <thead class="bg-[hsl(var(--muted)/0.5)]">
            <tr>
              <th scope="col" class="w-14 sm:w-24">项目</th>
              <th scope="col">公益基础版</th>
              <th scope="col" class="bg-[#E5B869]/10 text-[#795018] dark:text-[#E5B869]">Pro 赞助支持版</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="[name, base, pro] in comparison" :key="name" class="border-t border-[hsl(var(--border))]">
              <th scope="row">{{ name }}</th>
              <td>{{ base }}</td>
              <td>{{ pro }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p class="flex items-start gap-2">
        <ShieldCheck class="mt-0.5 size-4 shrink-0 text-[#95651b] dark:text-[#E5B869]" />
        Pro 到期后保留已保存的设置，不删除 .strm 文件，不锁媒体库，不限制备份与恢复，不中断单号播放。
      </p>
    </div>

    <LicenseSeatSwapModal
      v-model:open="swapOpen"
      v-model:license-key="licenseKey"
      :server-url="server"
      :device-id="status?.device_id"
      :device-label="deviceLabel"
      :local-bound="state !== 'none' && state !== 'legacy_grace'"
      :conflict-count="seatConflict"
      :activating="pending === 'activate'"
      @swapped="handleSwapped"
      @released="refreshLicensePolicy()"
      @activate="handleActivate()"
    />

    <AlertDialog v-model:open="confirmDeactivate">
      <AlertDialogContent class="z-[95]">
        <AlertDialogHeader>
          <AlertDialogTitle>确认解绑本机？</AlertDialogTitle>
          <AlertDialogDescription>
            本机证书将移除，已保存的设置和媒体库会保留。如已连接授权站，将自动尝试同步释放本机席位。
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel>取消</AlertDialogCancel>
          <AlertDialogAction :disabled="busy" @click="handleDeactivate">确认解绑</AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  </section>
</template>

<style scoped>
.license-cell {
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
  min-width: 0;
  padding: 1rem;
  border: 1px solid hsl(var(--border));
  border-radius: 1rem;
  background: hsl(var(--muted) / 0.22);
  overflow-wrap: anywhere;
}
.license-cell.is-pro {
  border-color: rgb(229 184 105 / 0.45);
  background: rgb(229 184 105 / 0.1);
}
.license-cell h4 {
  display: flex;
  gap: 0.4rem;
  align-items: center;
}
.license-cell svg {
  width: 0.95rem;
  height: 0.95rem;
}
.license-cell strong {
  font-size: 0.875rem;
  font-weight: 600;
}
.license-cell strong:not(.rounded-full), .license-action {
  color: hsl(var(--foreground));
}
.license-action {
  min-height: 2rem;
  cursor: pointer;
  font-weight: 500;
  text-decoration: underline;
  text-decoration-color: #e5b869;
  text-underline-offset: 4px;
}
.license-action:disabled {
  opacity: 0.55;
  cursor: default;
}
th, td {
  padding: 0.625rem;
  vertical-align: top;
  overflow-wrap: anywhere;
}
</style>
