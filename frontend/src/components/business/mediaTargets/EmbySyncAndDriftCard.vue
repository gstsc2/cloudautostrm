<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import {
  Check,
  Copy,
  GitCompare,
  Loader2,
  RefreshCw,
  ShieldCheck,
  Sparkles,
  Trash2,
  Webhook,
} from 'lucide-vue-next'
import {
  fetchEmbyDriftReport,
  fetchEmbyWebhookConfig,
  reconcileEmbyDrift,
  updateEmbyWebhookConfig,
  type EmbyDriftReport,
  type EmbyWebhookConfig,
} from '@/api/mediaTargets'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useToast } from '@/composables/useToast'
import { TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { useAuthStore } from '@/stores/auth'

const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const { toast } = useToast()

const webhookLoading = ref(false)
const webhookSaving = ref(false)
const webhookData = ref<EmbyWebhookConfig | null>(null)
const generatedPlainToken = ref('')

const form = reactive({
  enabled: false,
  mode: 'clean_cache_only' as 'clean_cache_only' | 'trash_drive',
  token: '',
  dry_run: true,
  debounce_seconds: 600,
  library_ids_text: '',
})

const driftLoading = ref(false)
const driftActing = ref<'' | 'refresh_emby' | 'prune_stale_cache'>('')
const driftReport = ref<EmbyDriftReport | null>(null)

const callbackUrl = computed(() => {
  const origin = typeof window !== 'undefined' ? window.location.origin : ''
  const tok = generatedPlainToken.value || form.token.trim() || '<请先生成并保存Token>'
  return `${origin}/api/inbound/emby/${tok}`
})

async function loadWebhook() {
  webhookLoading.value = true
  try {
    const cfg = await fetchEmbyWebhookConfig()
    webhookData.value = cfg
    form.enabled = Boolean(cfg.enabled)
    form.mode = cfg.mode === 'trash_drive' ? 'trash_drive' : 'clean_cache_only'
    form.token = ''
    form.dry_run = cfg.dry_run ?? true
    form.debounce_seconds = Number(cfg.debounce_seconds ?? 600)
    form.library_ids_text = (cfg.library_ids || []).join(', ')
  } catch {
    // 非阻断
  } finally {
    webhookLoading.value = false
  }
}

function generateRandomToken() {
  const chars = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789'
  let out = 'emby_'
  for (let i = 0; i < 24; i++) {
    out += chars[Math.floor(Math.random() * chars.length)]
  }
  form.token = out
  generatedPlainToken.value = out
  toast.info('已生成新 Token，请点击「保存 Webhook 配置」后复制到 Emby 后台')
}

async function copyCallbackUrl() {
  try {
    await navigator.clipboard.writeText(callbackUrl.value)
    toast.success('已复制 Emby Webhook 回调地址')
  } catch {
    toast.error('复制失败，请手动复制')
  }
}

async function saveWebhook() {
  if (!canWrite.value || webhookSaving.value) return
  webhookSaving.value = true
  try {
    const payload: Record<string, any> = {
      enabled: form.enabled,
      mode: form.mode,
      dry_run: form.dry_run,
      debounce_seconds: Math.max(0, Number(form.debounce_seconds) || 0),
      library_ids: form.library_ids_text
        .split(/[\r\n,;，；]+/)
        .map((s) => s.trim())
        .filter(Boolean),
    }
    if (form.token.trim()) {
      payload.token = form.token.trim()
      generatedPlainToken.value = form.token.trim()
    }
    const res = await updateEmbyWebhookConfig(payload)
    webhookData.value = res.config
    form.token = ''
    toast.success('Emby 删除联动 Webhook 配置已保存')
  } catch (err) {
    toast.error(extractErrorMessage(err, '保存 Emby Webhook 配置失败'))
  } finally {
    webhookSaving.value = false
  }
}

async function runDriftCheck() {
  if (driftLoading.value) return
  driftLoading.value = true
  try {
    driftReport.value = await fetchEmbyDriftReport(20)
    if (driftReport.value.ok) {
      toast.success(driftReport.value.message || 'Emby 漂移对账完成')
    } else {
      toast.info(driftReport.value.message || 'Emby 漂移对账存在部分异常')
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, 'Emby 漂移检测失败'))
  } finally {
    driftLoading.value = false
  }
}

async function runReconcile(action: 'refresh_emby' | 'prune_stale_cache') {
  if (!canWrite.value || driftActing.value) return
  driftActing.value = action
  try {
    const res = await reconcileEmbyDrift(action)
    if (res.ok) {
      toast.success(res.message)
      if (driftReport.value) {
        void runDriftCheck()
      }
    } else {
      toast.error(res.message || '对齐操作失败')
    }
  } catch (err) {
    toast.error(extractErrorMessage(err, '执行对齐操作失败'))
  } finally {
    driftActing.value = ''
  }
}

onMounted(() => {
  void loadWebhook()
})
</script>

<template>
  <div class="grid gap-4 lg:grid-cols-2">
    <!-- 左卡：Emby 删除联动 Webhook（实时反向同步） -->
    <div class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-2xs space-y-4">
      <div class="flex flex-wrap items-start justify-between gap-2">
        <div class="flex items-start gap-2.5">
          <div class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-emerald-500/12 text-emerald-600 dark:text-emerald-400">
            <Webhook class="h-4.5 w-4.5" />
          </div>
          <div>
            <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">Emby 删剧实时反向同步（Webhook）</h3>
            <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
              在 Emby 手动删除剧集/电影时实时通知本系统清理缓存与台账，或联动移入网盘回收站（永不永久删除）
            </p>
          </div>
        </div>
        <label class="inline-flex items-center gap-2 text-xs font-medium cursor-pointer">
          <input v-model="form.enabled" type="checkbox" class="rounded" :disabled="!canWrite" />
          启用监听
        </label>
      </div>

      <div v-if="webhookLoading" class="py-6 text-center text-xs text-[hsl(var(--muted-foreground))]">
        加载配置中...
      </div>

      <template v-else>
        <div class="grid gap-3 sm:grid-cols-2 text-xs">
          <label class="space-y-1 sm:col-span-2">
            <span class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">联动动作模式</span>
            <select
              v-model="form.mode"
              :disabled="!canWrite"
              class="h-9 w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-xs text-[hsl(var(--foreground))]"
            >
              <option value="clean_cache_only">仅清理本地 STRM / 刮削索引 / 历史入库台账（安全推荐，不动网盘原文件）</option>
              <option value="trash_drive">联动移入网盘回收站 + 清理 STRM 与台账（需网盘支持回收站）</option>
            </select>
          </label>

          <div class="space-y-1 sm:col-span-2">
            <div class="flex items-center justify-between">
              <span class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
                安全 Token {{ webhookData?.token_configured ? `（已配置：${webhookData.token}，留空保持不变）` : '（未配置）' }}
              </span>
              <button
                type="button"
                class="inline-flex items-center gap-1 text-[11px] font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
                :disabled="!canWrite"
                @click="generateRandomToken"
              >
                <Sparkles class="h-3 w-3" />
                随机生成
              </button>
            </div>
            <Input
              v-model="form.token"
              :disabled="!canWrite"
              class="h-8 rounded-xl font-mono text-xs"
              placeholder="点击右上角随机生成，或输入自定义密钥"
            />
          </div>

          <div class="space-y-1 sm:col-span-2">
            <div class="flex items-center justify-between">
              <span class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">Emby 后台 Webhooks 回调地址</span>
              <button
                type="button"
                class="inline-flex items-center gap-1 text-[11px] text-[hsl(var(--primary))] hover:underline cursor-pointer"
                @click="copyCallbackUrl"
              >
                <Copy class="h-3 w-3" />
                复制 URL
              </button>
            </div>
            <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.3)] px-3 py-2 font-mono text-[11px] break-all text-[hsl(var(--foreground))]">
              {{ callbackUrl }}
            </div>
            <p class="text-[10.5px] text-[hsl(var(--muted-foreground))]">
              在 Emby 后台「插件 → Webhooks → 添加」填入上方地址，仅勾选 <code>项目已删除 / library.deleted</code> 即可。
            </p>
          </div>

          <label class="space-y-1">
            <span class="text-[11px] text-[hsl(var(--muted-foreground))]">同作品去抖窗口（秒）</span>
            <Input
              v-model.number="form.debounce_seconds"
              type="number"
              min="0"
              max="86400"
              :disabled="!canWrite"
              class="h-8 rounded-xl text-xs"
            />
          </label>

          <label class="space-y-1">
            <span class="text-[11px] text-[hsl(var(--muted-foreground))]">限定媒体库 ID（留空=全部）</span>
            <Input
              v-model="form.library_ids_text"
              :disabled="!canWrite"
              class="h-8 rounded-xl text-xs"
              placeholder="多个用逗号分隔"
            />
          </label>
        </div>

        <div class="flex flex-wrap items-center justify-between gap-2 pt-1">
          <label class="inline-flex items-center gap-2 text-xs text-[hsl(var(--muted-foreground))] cursor-pointer">
            <input v-model="form.dry_run" type="checkbox" class="rounded" :disabled="!canWrite" />
            <span>预演模式（dry_run，仅记录不真删）</span>
          </label>
          <Button size="sm" class="h-8 rounded-xl text-xs" :disabled="!canWrite || webhookSaving" @click="saveWebhook">
            <Loader2 v-if="webhookSaving" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
            <Check v-else class="mr-1.5 h-3.5 w-3.5" />
            保存 Webhook 配置
          </Button>
        </div>

        <div
          v-if="webhookData?.last_event"
          class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] px-3 py-2 text-[11px] text-[hsl(var(--muted-foreground))] space-y-0.5"
        >
          <div class="flex items-center justify-between gap-2">
            <span class="font-medium text-[hsl(var(--foreground))]">最近一次回调：{{ webhookData.last_event.action }}</span>
            <span>{{ webhookData.last_event.at }}</span>
          </div>
          <div class="break-words">{{ webhookData.last_event.detail }}</div>
        </div>
      </template>
    </div>

    <!-- 右卡：Emby 反向漂移对账（不配 Webhook 也能一键核对对齐） -->
    <div class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-2xs flex flex-col justify-between space-y-4">
      <div class="space-y-3">
        <div class="flex flex-wrap items-start justify-between gap-2">
          <div class="flex items-start gap-2.5">
            <div class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-sky-500/12 text-sky-600 dark:text-sky-400">
              <GitCompare class="h-4.5 w-4.5" />
            </div>
            <div>
              <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">Emby 反向漂移对账与一键对齐</h3>
              <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
                无需配置 Webhook 也可随时核对「本地 STRM ↔ Emby 条目」差集，一键刷库或清理过期入库台账
              </p>
            </div>
          </div>
          <Button size="sm" variant="outline" class="h-8 rounded-xl text-xs" :disabled="driftLoading" @click="runDriftCheck">
            <Loader2 v-if="driftLoading" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
            <RefreshCw v-else class="mr-1.5 h-3.5 w-3.5" />
            立即检测漂移
          </Button>
        </div>

        <div v-if="driftReport" class="space-y-3">
          <div class="grid grid-cols-3 gap-2 text-center">
            <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.28)] px-2.5 py-2">
              <div class="text-[11px] text-[hsl(var(--muted-foreground))]">本地 STRM</div>
              <div class="mt-0.5 text-base font-bold text-[hsl(var(--foreground))]">{{ driftReport.local_strm_count }}</div>
            </div>
            <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-amber-500/8 px-2.5 py-2">
              <div class="text-[11px] text-amber-700 dark:text-amber-300">Emby 缺失</div>
              <div class="mt-0.5 text-base font-bold text-amber-700 dark:text-amber-300">{{ driftReport.strm_only_total }}</div>
            </div>
            <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-rose-500/8 px-2.5 py-2">
              <div class="text-[11px] text-rose-700 dark:text-rose-300">Emby 死条目</div>
              <div class="mt-0.5 text-base font-bold text-rose-700 dark:text-rose-300">{{ driftReport.emby_only_total }}</div>
            </div>
          </div>

          <p class="text-xs text-[hsl(var(--muted-foreground))]">{{ driftReport.message }}</p>

          <div
            v-if="driftReport.strm_only_samples.length || driftReport.emby_only_samples.length"
            class="max-h-36 overflow-y-auto rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] p-2.5 font-mono text-[11px] space-y-1"
          >
            <div v-for="p in driftReport.strm_only_samples.slice(0, 6)" :key="`s-${p}`" class="truncate text-amber-700 dark:text-amber-300" :title="p">
              [仅本地] {{ p }}
            </div>
            <div v-for="p in driftReport.emby_only_samples.slice(0, 6)" :key="`e-${p}`" class="truncate text-rose-700 dark:text-rose-300" :title="p">
              [死条目] {{ p }}
            </div>
          </div>
        </div>

        <div v-else class="rounded-xl border border-dashed border-[hsl(var(--border))] px-4 py-6 text-center text-xs text-[hsl(var(--muted-foreground))]">
          点击右上角「立即检测漂移」，实时比对本地 STRM 与 Emby 媒体库是否存在漏扫或 404 死条目。
        </div>
      </div>

      <div class="flex flex-wrap items-center gap-2 border-t border-[hsl(var(--border)/0.65)] pt-3">
        <Button
          size="sm"
          variant="outline"
          class="h-8 rounded-xl text-xs"
          :disabled="!canWrite || Boolean(driftActing)"
          @click="runReconcile('refresh_emby')"
        >
          <Loader2 v-if="driftActing === 'refresh_emby'" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
          <RefreshCw v-else class="mr-1.5 h-3.5 w-3.5" />
          一键刷新 Emby 补齐/清死条
        </Button>
        <Button
          size="sm"
          variant="outline"
          class="h-8 rounded-xl text-xs"
          :disabled="!canWrite || Boolean(driftActing)"
          @click="runReconcile('prune_stale_cache')"
        >
          <Loader2 v-if="driftActing === 'prune_stale_cache'" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
          <Trash2 v-else class="mr-1.5 h-3.5 w-3.5" />
          清理过期台账与刮削索引
        </Button>
        <span class="ml-auto inline-flex items-center gap-1 text-[10.5px] text-[hsl(var(--muted-foreground))]">
          <ShieldCheck class="h-3.5 w-3.5 text-emerald-500" />
          安全只清本地，不动网盘
        </span>
      </div>
    </div>
  </div>
</template>
