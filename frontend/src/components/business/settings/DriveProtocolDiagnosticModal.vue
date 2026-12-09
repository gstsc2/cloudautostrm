<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import {
  AlertTriangle,
  CheckCircle2,
  Copy,
  Download,
  FileCode2,
  Loader2,
  RefreshCw,
  ShieldCheck,
  X,
} from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { useToast } from '@/composables/useToast'
import { runDriveProtocolDiagnostic, type DriveProtocolDiagnosticResult } from '@/api/extensions'
import { extractErrorMessage } from '@/lib/driveAuth'

const props = defineProps<{
  open: boolean
  accountId: number | null
  accountName: string
  driveType: string
}>()

const emit = defineEmits<{
  (e: 'close'): void
}>()

const { toast } = useToast()
const loading = ref(false)
const errorText = ref('')
const snapshot = ref<DriveProtocolDiagnosticResult | null>(null)
const includeDownloadProbe = ref(true)
let reqSeq = 0
let reqAbort: AbortController | null = null

function abortInFlight() {
  if (reqAbort) {
    reqAbort.abort()
    reqAbort = null
  }
}

function isAbortError(err: unknown): boolean {
  const e = err as { code?: string; name?: string } | null | undefined
  return Boolean(e && (e.code === 'ERR_CANCELED' || e.name === 'CanceledError' || e.name === 'AbortError'))
}

const formattedJson = computed(() =>
  snapshot.value ? JSON.stringify(snapshot.value, null, 2) : '',
)

const statusBadge = computed(() => {
  const st = snapshot.value?.diagnosis?.status
  if (st === 'ok') {
    return {
      label: '协议结构正常',
      cls: 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400 border-emerald-500/30',
      ok: true,
    }
  }
  if (st === 'protocol_drift') {
    return {
      label: '疑似网盘接口改版',
      cls: 'bg-amber-500/15 text-amber-600 dark:text-amber-400 border-amber-500/30',
      ok: false,
    }
  }
  if (st === 'auth_expired') {
    return {
      label: '凭据可能已失效',
      cls: 'bg-rose-500/15 text-rose-600 dark:text-rose-400 border-rose-500/30',
      ok: false,
    }
  }
  return {
    label: '检测到协议或调用异常',
    cls: 'bg-amber-500/15 text-amber-600 dark:text-amber-400 border-amber-500/30',
    ok: false,
  }
})

async function executeDiagnostic() {
  const targetId = props.accountId
  if (!targetId) return
  abortInFlight()
  const seq = ++reqSeq
  const ctrl = new AbortController()
  reqAbort = ctrl
  loading.value = true
  errorText.value = ''
  try {
    const res = await runDriveProtocolDiagnostic(
      targetId,
      { include_download_probe: includeDownloadProbe.value },
      ctrl.signal,
    )
    if (seq !== reqSeq || !props.open || props.accountId !== targetId) return
    snapshot.value = res
  } catch (err) {
    if (seq !== reqSeq || !props.open || props.accountId !== targetId || isAbortError(err)) return
    snapshot.value = null
    errorText.value = extractErrorMessage(err, '执行协议诊断失败')
  } finally {
    if (reqAbort === ctrl) reqAbort = null
    if (seq === reqSeq) loading.value = false
  }
}

async function copyJson() {
  const text = formattedJson.value
  if (!text) return
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      toast.success('已复制脱敏协议诊断快照 JSON')
      return
    }
  } catch {
    // 非 HTTPS 局域网 NAS 回退至 execCommand('copy')
  }
  try {
    const ta = document.createElement('textarea')
    ta.value = text
    ta.setAttribute('readonly', '')
    ta.style.position = 'fixed'
    ta.style.top = '-9999px'
    ta.style.left = '-9999px'
    document.body.appendChild(ta)
    ta.select()
    const ok = document.execCommand('copy')
    document.body.removeChild(ta)
    if (ok) {
      toast.success('已复制脱敏协议诊断快照 JSON')
      return
    }
  } catch {
    // ignore and fall through
  }
  toast.error('剪贴板写入失败，请手动选中复制或点击下载')
}

function downloadJson() {
  if (!formattedJson.value || !snapshot.value) return
  const blob = new Blob([formattedJson.value], { type: 'application/json;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  const safeDrive = (snapshot.value.drive_type || 'drive').replace(/[^a-zA-Z0-9_-]/g, '')
  a.href = url
  a.download = `protocol-diag-${safeDrive}-acc${snapshot.value.account_id}.json`
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
  URL.revokeObjectURL(url)
  toast.success('已下载脱敏协议诊断快照')
}

function handleKeydown(ev: KeyboardEvent) {
  if (ev.key === 'Escape' && props.open) {
    ev.stopPropagation()
    emit('close')
  }
}

watch(
  () => [props.open, props.accountId] as const,
  ([isOpen, aid]) => {
    abortInFlight()
    reqSeq += 1
    loading.value = false
    if (isOpen && aid) {
      snapshot.value = null
      errorText.value = ''
      window.addEventListener('keydown', handleKeydown, true)
      void executeDiagnostic()
    } else {
      window.removeEventListener('keydown', handleKeydown, true)
    }
  },
)

onBeforeUnmount(() => {
  abortInFlight()
  reqSeq += 1
  window.removeEventListener('keydown', handleKeydown, true)
})
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="modal-backdrop fixed inset-0 z-[80] flex items-center justify-center p-3 sm:p-5"
      @click.self="emit('close')"
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="脱敏协议诊断快照"
        class="modal-surface flex max-h-[88dvh] w-full max-w-2xl flex-col overflow-hidden rounded-[24px] sm:rounded-[28px]"
      >
        <!-- Header -->
        <div class="flex flex-wrap items-start justify-between gap-3 border-b border-[hsl(var(--border)/0.6)] px-5 py-4">
          <div class="min-w-[min(12.5rem,100%)] flex-1">
            <div class="flex flex-wrap items-center gap-2">
              <FileCode2 class="h-4.5 w-4.5 text-[hsl(var(--primary))]" />
              <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">
                脱敏协议诊断快照
              </h3>
              <span
                class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[11px] font-medium text-[hsl(var(--muted-foreground))]"
              >
                {{ driveType }} · {{ accountName }}
              </span>
            </div>
            <p class="mt-1 flex items-center gap-1.5 text-xs text-[hsl(var(--muted-foreground))]">
              <ShieldCheck class="h-3.5 w-3.5 shrink-0 text-emerald-500" />
              仅提取接口路径骨架、JSON 字段类型与白名单状态码，绝不包含 Cookie、Token、文件名或直链参数（单账号 60 秒冷却）。
            </p>
          </div>
          <Button variant="ghost" size="sm" class="h-8 w-8 p-0" aria-label="关闭" @click="emit('close')">
            <X class="h-4 w-4" />
          </Button>
        </div>

        <!-- Body -->
        <div class="flex-1 space-y-3 overflow-y-auto px-5 py-4">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <label class="inline-flex cursor-pointer items-center gap-2 text-xs text-[hsl(var(--muted-foreground))]">
              <input
                v-model="includeDownloadProbe"
                type="checkbox"
                class="h-3.5 w-3.5 rounded border-[hsl(var(--border))]"
              />
              同时抽样探测 1 个文件的下载直链域名骨架（不记录文件名与链接参数）
            </label>
            <Button
              size="sm"
              variant="outline"
              class="h-7 px-2.5 text-xs"
              :disabled="loading"
              @click="executeDiagnostic"
            >
              <RefreshCw class="mr-1 h-3 w-3" :class="{ 'animate-spin': loading }" />
              重新采集
            </Button>
          </div>

          <div
            v-if="loading"
            class="flex flex-col items-center justify-center gap-2 rounded-2xl border border-[hsl(var(--border)/0.6)] bg-[hsl(var(--muted)/0.25)] py-10 text-sm text-[hsl(var(--muted-foreground))]"
          >
            <Loader2 class="h-6 w-6 animate-spin text-[hsl(var(--primary))]" />
            <span>正在以低优先级采集白名单协议骨架（不干扰 302 播放）...</span>
          </div>

          <div
            v-else-if="errorText"
            class="rounded-2xl border border-rose-500/30 bg-rose-500/10 p-4 text-xs text-rose-600 dark:text-rose-400"
          >
            <div class="flex items-center gap-1.5 font-medium">
              <AlertTriangle class="h-4 w-4 shrink-0" />
              {{ errorText }}
            </div>
          </div>

          <template v-else-if="snapshot">
            <div
              class="rounded-2xl border p-3.5 text-xs"
              :class="statusBadge.cls"
            >
              <div class="flex flex-wrap items-center justify-between gap-2">
                <span class="inline-flex items-center gap-1.5 font-semibold">
                  <CheckCircle2 v-if="statusBadge.ok" class="h-4 w-4 shrink-0" />
                  <AlertTriangle v-else class="h-4 w-4 shrink-0" />
                  {{ statusBadge.label }}
                </span>
                <span class="text-[11px] opacity-80">
                  通道：{{ snapshot.channel }} · 采样请求：{{ snapshot.http_traces.length }} 条
                </span>
              </div>
              <p class="mt-1.5 leading-relaxed">{{ snapshot.diagnosis.summary }}</p>
              <p class="mt-1 opacity-85">{{ snapshot.diagnosis.recommendation }}</p>
            </div>

            <div class="rounded-2xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.3)] p-3">
              <div class="mb-2 flex items-center justify-between text-xs text-[hsl(var(--muted-foreground))]">
                <span class="font-medium">脱敏诊断 JSON（可直接贴给开发/社区排障）</span>
                <span>{{ snapshot.schema_version }}</span>
              </div>
              <pre
                class="max-h-[42dvh] overflow-auto rounded-xl bg-black/80 p-3 font-mono text-[11px] leading-relaxed text-emerald-200 dark:bg-black/60"
              >{{ formattedJson }}</pre>
            </div>
          </template>
        </div>

        <!-- Footer -->
        <div class="flex flex-wrap items-center justify-end gap-2 border-t border-[hsl(var(--border)/0.6)] px-5 py-3.5">
          <Button
            v-if="snapshot"
            size="sm"
            variant="outline"
            class="h-8 px-3 text-xs"
            @click="copyJson"
          >
            <Copy class="mr-1.5 h-3.5 w-3.5" />
            复制 JSON
          </Button>
          <Button
            v-if="snapshot"
            size="sm"
            variant="outline"
            class="h-8 px-3 text-xs"
            @click="downloadJson"
          >
            <Download class="mr-1.5 h-3.5 w-3.5" />
            下载快照
          </Button>
          <Button size="sm" class="h-8 px-4 text-xs" @click="emit('close')">
            关闭
          </Button>
        </div>
      </div>
    </div>
  </Teleport>
</template>
