<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { Activity, AlertTriangle, CheckCircle2, Info, Loader2, Play, RefreshCw, ShieldCheck, XCircle } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import {
  fetchDl2DiagnosticHints,
  fetchDl2ExtendedStats,
  runDl2PlaybackProbe,
  type Dl2DiagnosticHint,
  type Dl2ExtendedStats,
  type Dl2PlaybackProbeResult,
} from '@/api/dl2Probe'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'

const router = useRouter()
const { toast } = useToast()

const inputMode = ref<'url' | 'strm' | 'drive'>('url')
const targetUrl = ref('')
const strmRelPath = ref('')
const driveKey = ref('115')
const drivePath = ref('')
const userAgent = ref('Infuse/8.0 (iOS; cloudautostrm-probe)')
const probeUpstream = ref(true)
const nocache = ref(true)

const probing = ref(false)
const loadingMeta = ref(false)
const probeResult = ref<Dl2PlaybackProbeResult | null>(null)
const stats = ref<Dl2ExtendedStats | null>(null)
const hints = ref<Dl2DiagnosticHint[]>([])

const mergedHints = computed(() => {
  if (probeResult.value?.hints?.length) return probeResult.value.hints
  return hints.value
})

const hitRateText = computed(() => {
  const r = Number(stats.value?.hit_rate ?? 0)
  return `${(r * 100).toFixed(1)}%`
})

const proxyErrorsTotal = computed(() => {
  const pc = stats.value?.proxy_cache
  if (!pc) return 0
  return (pc.upstream_connect_errors || 0) + (pc.upstream_4xx || 0) + (pc.upstream_5xx || 0)
})

async function loadObservability() {
  loadingMeta.value = true
  try {
    const [s, h] = await Promise.all([
      fetchDl2ExtendedStats().catch(() => null),
      fetchDl2DiagnosticHints().catch(() => null),
    ])
    if (s) stats.value = s
    if (h?.hints) hints.value = h.hints
  } finally {
    loadingMeta.value = false
  }
}

async function handleRunProbe() {
  if (probing.value) return
  const payload: Record<string, any> = {
    user_agent: userAgent.value.trim() || 'cloudautostrm-probe/1.0',
    nocache: nocache.value,
    probe_upstream: probeUpstream.value,
  }
  if (inputMode.value === 'url') {
    if (!targetUrl.value.trim()) {
      toast.info('请输入完整的 /dl2/{drive}/{path} 播放地址')
      return
    }
    payload.url = targetUrl.value.trim()
  } else if (inputMode.value === 'strm') {
    if (!strmRelPath.value.trim()) {
      toast.info('请输入本地 STRM 相对路径（如 电影/xxx.strm）')
      return
    }
    payload.strm_rel_path = strmRelPath.value.trim()
  } else {
    if (!drivePath.value.trim()) {
      toast.info('请输入网盘内文件相对路径')
      return
    }
    payload.drive = driveKey.value
    payload.path = drivePath.value.trim()
  }

  probing.value = true
  try {
    const res = await runDl2PlaybackProbe(payload)
    probeResult.value = res
    if (res.ok) {
      toast.success(`播放链路探针通过（总耗时 ${res.elapsed_ms} ms）`)
    } else {
      toast.error('播放链路探针检测到异常，请查看下方分阶段诊断与修复建议')
    }
    void loadObservability()
  } catch (err) {
    toast.error(extractErrorMessage(err, '执行播放链路探针失败'))
  } finally {
    probing.value = false
  }
}

onMounted(() => {
  void loadObservability()
})
</script>

<template>
  <SettingCard
    title="302 播放链路一键探针与运行可观测"
    description="模拟播放器发起全链路诊断（STRM 锚点验签 → 目录缓存路由 → 直链解析耗时 → SSRF 安全 Range 上游探活），同步观测命中率、负缓存与反代上游错误。"
    :icon="Activity"
  >
    <template #actions>
      <Button variant="ghost" size="sm" class="h-7 px-2 text-xs" :disabled="loadingMeta" @click="loadObservability">
        <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': loadingMeta }" />
        刷新观测
      </Button>
    </template>

    <div class="space-y-4 text-xs">
      <!-- 实时可观测指标条 -->
      <div v-if="stats" class="grid grid-cols-2 gap-2 sm:grid-cols-4">
        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">直链总命中率</div>
          <div class="mt-0.5 font-mono text-sm font-semibold text-emerald-600 dark:text-emerald-400">
            {{ hitRateText }}
          </div>
          <div class="text-[10px] text-[hsl(var(--muted-foreground))]">
            命中 {{ stats.hits ?? 0 }} / 未中 {{ stats.misses ?? 0 }}
          </div>
        </div>
        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">短期负缓存</div>
          <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
            {{ stats.negative_cache?.size ?? 0 }} 条
          </div>
          <div class="text-[10px] text-[hsl(var(--muted-foreground))]">
            拦截 {{ stats.negative_cache?.hits ?? 0 }} 次重复 404
          </div>
        </div>
        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">解析 / 跳链 p95</div>
          <div class="mt-0.5 font-mono text-sm font-semibold text-[hsl(var(--foreground))]">
            {{ stats.by_stage?.resolve_p95_ms ?? '—' }} / {{ stats.by_stage?.hop_p95_ms ?? '—' }} ms
          </div>
          <div class="text-[10px] text-[hsl(var(--muted-foreground))]">
            总异常 {{ stats.errors_total ?? 0 }} 次
          </div>
        </div>
        <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] px-3 py-2">
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">反代上游错误 / 刷链</div>
          <div
            class="mt-0.5 font-mono text-sm font-semibold"
            :class="proxyErrorsTotal > 0 ? 'text-amber-600 dark:text-amber-400' : 'text-[hsl(var(--foreground))]'"
          >
            {{ proxyErrorsTotal }} / {{ stats.proxy_cache?.refresh_retries ?? 0 }}
          </div>
          <div class="text-[10px] text-[hsl(var(--muted-foreground))]">
            HEAD 回退 {{ stats.proxy_cache?.head_fallbacks ?? 0 }} 次
          </div>
        </div>
      </div>

      <!-- 探针输入区 -->
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.2)] p-3 space-y-2.5">
        <div class="flex flex-wrap items-center gap-1.5">
          <button
            v-for="tab in [
              { k: 'url', l: '/dl2/ 播放 URL' },
              { k: 'strm', l: '本地 .strm 相对路径' },
              { k: 'drive', l: '网盘 + 路径' },
            ]"
            :key="tab.k"
            type="button"
            class="rounded-lg px-2.5 py-1 text-[11px] font-medium transition cursor-pointer"
            :class="
              inputMode === tab.k
                ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]'
                : 'bg-[hsl(var(--background))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
            "
            @click="inputMode = tab.k as any"
          >
            {{ tab.l }}
          </button>
        </div>

        <div v-if="inputMode === 'url'">
          <Input
            v-model="targetUrl"
            placeholder="粘贴 .strm 里的完整地址，如 http://192.168.x.x:5115/dl2/115/电影/xxx.mkv?fid=...&sig=..."
            class="h-9 text-xs font-mono"
          />
        </div>
        <div v-else-if="inputMode === 'strm'">
          <Input
            v-model="strmRelPath"
            placeholder="相对 STRM 根目录的路径，如 电影/流浪地球2.strm"
            class="h-9 text-xs font-mono"
          />
        </div>
        <div v-else class="grid grid-cols-1 gap-2 sm:grid-cols-4">
          <select
            v-model="driveKey"
            class="h-9 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 text-xs"
          >
            <option value="115">115</option>
            <option value="189">189 (天翼)</option>
            <option value="139">139 (移动)</option>
            <option value="123">123</option>
            <option value="aliyun">aliyun (阿里)</option>
            <option value="quark">quark (夸克)</option>
            <option value="uc">uc</option>
            <option value="guangya">guangya (光鸭)</option>
            <option value="cas">cas (多源)</option>
          </select>
          <Input
            v-model="drivePath"
            placeholder="网盘相对路径，如 电影/测试.mkv"
            class="h-9 text-xs font-mono sm:col-span-3"
          />
        </div>

        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex flex-wrap items-center gap-3 text-[11px] text-[hsl(var(--muted-foreground))]">
            <label class="inline-flex items-center gap-1.5 cursor-pointer">
              <input v-model="probeUpstream" type="checkbox" class="h-3.5 w-3.5 accent-[hsl(var(--primary))]" />
              安全探活上游 CDN（Range 0-1023）
            </label>
            <label class="inline-flex items-center gap-1.5 cursor-pointer">
              <input v-model="nocache" type="checkbox" class="h-3.5 w-3.5 accent-[hsl(var(--primary))]" />
              绕过直链缓存实时解析
            </label>
          </div>
          <Button size="sm" class="h-8 text-xs" :disabled="probing" @click="handleRunProbe">
            <Loader2 v-if="probing" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
            <Play v-else class="mr-1.5 h-3.5 w-3.5" />
            {{ probing ? '探针运行中...' : '一键探测全链路' }}
          </Button>
        </div>
      </div>

      <!-- 探针分阶段结果 -->
      <div
        v-if="probeResult"
        class="rounded-xl border p-3 space-y-2.5"
        :class="
          probeResult.ok
            ? 'border-emerald-500/35 bg-emerald-500/5'
            : 'border-rose-500/35 bg-rose-500/5'
        "
      >
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-1.5 font-semibold text-[hsl(var(--foreground))]">
            <CheckCircle2 v-if="probeResult.ok" class="h-4 w-4 text-emerald-500" />
            <XCircle v-else class="h-4 w-4 text-rose-500" />
            <span>{{ probeResult.ok ? '全链路探测通过' : '探测发现链路异常' }}</span>
          </div>
          <span class="font-mono text-[11px] text-[hsl(var(--muted-foreground))]">
            总耗时 {{ probeResult.elapsed_ms }} ms
          </span>
        </div>

        <div class="grid gap-2 sm:grid-cols-3 text-[11px]">
          <div class="rounded-lg bg-[hsl(var(--background)/0.85)] p-2 border border-[hsl(var(--border)/0.7)]">
            <div class="font-semibold text-[hsl(var(--foreground))]">1. 输入与防盗链校验</div>
            <div class="mt-1 space-y-0.5 text-[hsl(var(--muted-foreground))]">
              <div>驱动：<code class="text-[hsl(var(--foreground))]">{{ probeResult.stage1_input?.drive || '—' }}</code></div>
              <div>Token：<b>{{ probeResult.stage1_input?.token_status }}</b> · 锚点：<b>{{ probeResult.stage1_input?.anchor_status }}</b></div>
              <div v-if="probeResult.stage1_input?.error" class="text-rose-500">{{ probeResult.stage1_input.error }}</div>
            </div>
          </div>
          <div class="rounded-lg bg-[hsl(var(--background)/0.85)] p-2 border border-[hsl(var(--border)/0.7)]">
            <div class="font-semibold text-[hsl(var(--foreground))]">2. 直链解析与策略</div>
            <div class="mt-1 space-y-0.5 text-[hsl(var(--muted-foreground))]">
              <template v-if="probeResult.stage3_resolve?.ok">
                <div>模式：<b>{{ probeResult.stage3_resolve.effective_transport }}</b>（{{ probeResult.stage3_resolve.transport_reason }}）</div>
                <div>耗时：<b>{{ probeResult.stage3_resolve.resolve_ms }} ms</b> / 跳链 {{ probeResult.stage3_resolve.hop_ms }} ms</div>
                <div class="truncate">CDN：<code>{{ probeResult.stage3_resolve.upstream_host || '—' }}</code></div>
              </template>
              <div v-else class="text-rose-500">
                {{ probeResult.stage3_resolve?.error_code }}：{{ probeResult.stage3_resolve?.error || '未执行' }}
              </div>
            </div>
          </div>
          <div class="rounded-lg bg-[hsl(var(--background)/0.85)] p-2 border border-[hsl(var(--border)/0.7)]">
            <div class="font-semibold text-[hsl(var(--foreground))]">3. 上游 CDN 安全探活</div>
            <div class="mt-1 space-y-0.5 text-[hsl(var(--muted-foreground))]">
              <div v-if="probeResult.stage4_upstream?.skipped">已跳过上游网络探测</div>
              <template v-else>
                <div>
                  状态：<b :class="probeResult.stage4_upstream?.ok ? 'text-emerald-600 dark:text-emerald-400' : 'text-rose-500'">
                    HTTP {{ probeResult.stage4_upstream?.http_status ?? 'ERR' }}
                  </b>
                  （{{ probeResult.stage4_upstream?.probe_method }} · {{ probeResult.stage4_upstream?.latency_ms }} ms）
                </div>
                <div class="truncate">
                  类型：{{ probeResult.stage4_upstream?.content_type || '—' }} · Range：{{ probeResult.stage4_upstream?.accept_ranges || '—' }}
                </div>
                <div v-if="probeResult.stage4_upstream?.error" class="text-rose-500">{{ probeResult.stage4_upstream.error }}</div>
              </template>
            </div>
          </div>
        </div>
      </div>

      <!-- 自诊断建议列表 -->
      <div v-if="mergedHints.length" class="space-y-1.5">
        <div class="flex items-center gap-1.5 font-medium text-[hsl(var(--foreground))]">
          <ShieldCheck class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
          <span>自诊断建议（{{ mergedHints.length }}）</span>
        </div>
        <div
          v-for="h in mergedHints"
          :key="h.code"
          class="flex flex-wrap items-start justify-between gap-2 rounded-xl border px-3 py-2 text-[11.5px]"
          :class="
            h.severity === 'error'
              ? 'border-rose-500/35 bg-rose-500/8 text-rose-700 dark:text-rose-300'
              : h.severity === 'warn'
                ? 'border-amber-500/35 bg-amber-500/8 text-amber-800 dark:text-amber-200'
                : 'border-sky-500/30 bg-sky-500/8 text-sky-800 dark:text-sky-200'
          "
        >
          <div class="flex min-w-0 flex-1 items-start gap-1.5">
            <AlertTriangle v-if="h.severity !== 'info'" class="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <Info v-else class="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <div class="min-w-0">
              <div class="font-semibold">{{ h.title }}</div>
              <div class="mt-0.5 opacity-90 leading-relaxed">{{ h.detail }}</div>
            </div>
          </div>
          <Button
            v-if="h.fix_route"
            size="sm"
            variant="outline"
            class="h-7 shrink-0 px-2.5 text-[11px]"
            @click="router.push(h.fix_route)"
          >
            {{ h.fix_label || '去修复' }} →
          </Button>
        </div>
      </div>

      <!-- 近期脱敏错误环形记录 -->
      <div v-if="stats?.recent_errors?.length" class="space-y-1">
        <div class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">近期直链异常记录（最新 {{ stats.recent_errors.length }} 条，已自动脱敏）</div>
        <div class="max-h-32 overflow-y-auto rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.2)] p-2 font-mono text-[10.5px] space-y-1">
          <div v-for="(err, idx) in stats.recent_errors.slice().reverse().slice(0, 8)" :key="idx" class="flex items-start justify-between gap-2">
            <span class="truncate text-rose-600 dark:text-rose-400">[{{ err.drive || '-' }}] {{ err.code }} {{ err.detail }}</span>
            <span class="shrink-0 text-[hsl(var(--muted-foreground))]">{{ err.at?.slice(11, 19) }}</span>
          </div>
        </div>
      </div>
    </div>
  </SettingCard>
</template>
