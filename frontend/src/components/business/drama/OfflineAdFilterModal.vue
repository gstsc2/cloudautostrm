<script setup lang="ts">
import { onBeforeUnmount, reactive, ref, watch } from 'vue'
import { AlertTriangle, Filter, FolderOpen, Loader2, Save, ShieldAlert, X } from 'lucide-vue-next'
import { fetchOfflineTasks, type OfflineCapableAccount } from '@/api/opsCenter'
import {
  fetchOfflineAdFilterConfig,
  runOfflineAdFilter,
  saveOfflineAdFilterConfig,
  type OfflineAdFilterRunResult,
} from '@/api/magnetTelegram'
import Cloud115DirPickerDialog from '@/components/business/drive/Cloud115DirPickerDialog.vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { useToast } from '@/composables/useToast'

const props = defineProps<{
  open: boolean
  canWrite: boolean
}>()

const emit = defineEmits<{
  (e: 'close'): void
}>()

const { toast } = useToast()
const loading = ref(false)
const saving = ref(false)
const running = ref(false)
const confirmCleanArmed = ref(false)
const runResult = ref<OfflineAdFilterRunResult | null>(null)
const offlineAccounts = ref<OfflineCapableAccount[]>([])

const adForm = reactive({
  enabled: true,
  blockedExtensionsText: '',
  blockedKeywordsText: '',
  customRegexesText: '',
  min_video_size_mb: 50,
  delete_small_txt: true,
  small_txt_max_kb: 256,
  remove_empty_dirs: true,
  testDir: '/离线下载',
  testAccount: '',
})

const dirPicker = reactive<{
  open: boolean
  accountId: number | null
  accountName: string
}>({
  open: false,
  accountId: null,
  accountName: '',
})

async function loadConfig() {
  loading.value = true
  confirmCleanArmed.value = false
  try {
    const [cfg, offlineResp] = await Promise.all([
      fetchOfflineAdFilterConfig(),
      fetchOfflineTasks().catch(() => ({ items: [], accounts: [] })),
    ])
    offlineAccounts.value = offlineResp.accounts || []
    adForm.enabled = cfg.enabled
    adForm.blockedExtensionsText = (cfg.blocked_extensions || []).join(', ')
    adForm.blockedKeywordsText = (cfg.blocked_keywords || []).join(', ')
    adForm.customRegexesText = (cfg.custom_regexes || []).join('\n')
    adForm.min_video_size_mb = cfg.min_video_size_mb
    adForm.delete_small_txt = cfg.delete_small_txt
    adForm.small_txt_max_kb = cfg.small_txt_max_kb
    adForm.remove_empty_dirs = cfg.remove_empty_dirs
  } catch {
    toast.error('加载 115 离线广告过滤规则失败')
  } finally {
    loading.value = false
  }
}

function openDirPicker() {
  const preferredName = adForm.testAccount.trim()
  const enabled115 = offlineAccounts.value.filter((a) => String(a.drive_type || '').toLowerCase() === '115')
  let chosen: OfflineCapableAccount | undefined
  if (preferredName) {
    chosen = offlineAccounts.value.find((a) => a.name === preferredName)
    if (!chosen) {
      toast.error(`未找到已启用的账号「${preferredName}」`, {
        description: '请先在「网盘 → 网盘账号」启用并登录该 115 网盘账号后再选择目录',
      })
      return
    }
  } else {
    chosen = enabled115[0] || offlineAccounts.value[0]
  }
  if (!chosen) {
    toast.error('请先启用并登录 115 网盘账号后再选择云盘目录')
    return
  }
  dirPicker.accountId = chosen.id
  dirPicker.accountName = chosen.name
  dirPicker.open = true
}

async function handleSave() {
  saving.value = true
  try {
    await saveOfflineAdFilterConfig({
      enabled: adForm.enabled,
      blocked_extensions: adForm.blockedExtensionsText
        .split(/[\r\n,;，；]+/)
        .map((s) => s.trim())
        .filter(Boolean),
      blocked_keywords: adForm.blockedKeywordsText
        .split(/[\r\n,;，；]+/)
        .map((s) => s.trim())
        .filter(Boolean),
      custom_regexes: adForm.customRegexesText
        .split(/\r?\n/)
        .map((s) => s.trim())
        .filter(Boolean),
      min_video_size_mb: Number(adForm.min_video_size_mb) || 0,
      delete_small_txt: adForm.delete_small_txt,
      small_txt_max_kb: Number(adForm.small_txt_max_kb) || 256,
      remove_empty_dirs: adForm.remove_empty_dirs,
    })
    toast.success('115 离线广告过滤规则已保存（离线完成后自动生效）')
  } catch {
    // 全局拦截器提示
  } finally {
    saving.value = false
  }
}

async function handleRun(dryRun: boolean) {
  if (!dryRun && !confirmCleanArmed.value) {
    confirmCleanArmed.value = true
    return
  }
  confirmCleanArmed.value = false
  running.value = true
  try {
    const res = await runOfflineAdFilter({
      account_name: adForm.testAccount.trim() || undefined,
      save_dir: adForm.testDir.trim() || '/离线下载',
      dry_run: dryRun,
    })
    runResult.value = res
    toast.success(res.message)
  } catch {
    // 全局拦截器提示
  } finally {
    running.value = false
  }
}

function handleKeydown(ev: KeyboardEvent) {
  if (ev.key === 'Escape' && props.open && !dirPicker.open) {
    emit('close')
  }
}

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      window.addEventListener('keydown', handleKeydown)
      void loadConfig()
    } else {
      window.removeEventListener('keydown', handleKeydown)
      confirmCleanArmed.value = false
    }
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleKeydown)
})
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="modal-backdrop fixed inset-0 z-50 flex items-center justify-center p-3 sm:p-5"
      role="dialog"
      aria-modal="true"
      aria-label="115 离线广告文件智能过滤"
      @click.self="emit('close')"
    >
      <div class="modal-surface flex max-h-[90dvh] w-full max-w-2xl flex-col overflow-hidden rounded-[24px] sm:rounded-[28px]">
        <!-- 顶栏 -->
        <div class="modal-header flex items-center justify-between gap-3 px-5 py-4 sm:px-6">
          <div class="flex min-w-0 items-center gap-3">
            <span class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-amber-500/15 text-amber-600 dark:text-amber-400">
              <Filter class="h-4.5 w-4.5" />
            </span>
            <div class="min-w-0">
              <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">115 离线广告文件智能过滤</h3>
              <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
                离线完成后、监控整理前自动清理博彩宣传片、网址快捷方式与过小样本（绝不误删正常字幕/NFO）
              </p>
            </div>
          </div>
          <button
            type="button"
            class="flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] cursor-pointer"
            aria-label="关闭"
            @click="emit('close')"
          >
            <X class="h-4 w-4" />
          </button>
        </div>

        <!-- 内容区 -->
        <div class="flex-1 overflow-y-auto px-5 py-4 sm:px-6 space-y-4">
          <div v-if="loading" class="flex items-center justify-center gap-2 py-10 text-xs text-[hsl(var(--muted-foreground))]">
            <Loader2 class="h-4 w-4 animate-spin" />
            加载规则配置中...
          </div>

          <template v-else>
            <div class="modal-inset rounded-2xl p-4 space-y-3.5">
              <div class="flex items-center justify-between gap-3">
                <div>
                  <div class="text-sm font-medium text-[hsl(var(--foreground))]">离线完成后自动清洗</div>
                  <p class="text-xs text-[hsl(var(--muted-foreground))]">仅作用于离线下载任务目录，清理后再唤醒监控整理</p>
                </div>
                <ToggleSwitch v-model="adForm.enabled" :disabled="!canWrite" />
              </div>

              <div class="grid gap-3 md:grid-cols-2 text-xs">
                <div class="space-y-1">
                  <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">拦截扩展名（逗号分隔）</label>
                  <Input v-model="adForm.blockedExtensionsText" :disabled="!canWrite" class="font-mono text-xs" />
                </div>
                <div class="space-y-1">
                  <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">小体积广告视频阈值（MB）</label>
                  <Input v-model.number="adForm.min_video_size_mb" :disabled="!canWrite" type="number" class="text-xs" />
                </div>
                <div class="space-y-1 md:col-span-2">
                  <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">广告文件名关键词黑名单（逗号分隔）</label>
                  <textarea
                    v-model="adForm.blockedKeywordsText"
                    :disabled="!canWrite"
                    rows="2"
                    class="w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 py-2 text-xs"
                  />
                </div>
                <div class="space-y-1 md:col-span-2">
                  <label class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">自定义正则黑名单（每行一条）</label>
                  <textarea
                    v-model="adForm.customRegexesText"
                    :disabled="!canWrite"
                    rows="2"
                    placeholder="例如：^\[?最新地址.*$"
                    class="w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 py-2 font-mono text-xs"
                  />
                </div>
              </div>

              <div class="flex flex-wrap items-center gap-4 text-xs">
                <label class="inline-flex items-center gap-2 cursor-pointer">
                  <ToggleSwitch v-model="adForm.delete_small_txt" :disabled="!canWrite" />
                  <span>清理小型 .txt 推广文本（≤ {{ adForm.small_txt_max_kb }} KB）</span>
                </label>
                <label class="inline-flex items-center gap-2 cursor-pointer">
                  <ToggleSwitch v-model="adForm.remove_empty_dirs" :disabled="!canWrite" />
                  <span>顺手清理删光后的空广告子目录</span>
                </label>
              </div>
            </div>

            <!-- 手动定向试跑 / 清理 -->
            <div class="modal-inset rounded-2xl p-4 space-y-3">
              <div class="text-xs font-semibold text-[hsl(var(--foreground))]">手动扫描目录验证与清理</div>
              <div class="grid gap-2 sm:grid-cols-3">
                <div class="sm:col-span-2 flex items-center gap-1.5">
                  <Input
                    v-model="adForm.testDir"
                    placeholder="要扫描的 115 目录，如 /离线下载"
                    class="min-w-0 flex-1 text-xs"
                  />
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    class="h-9 shrink-0 px-2.5 text-xs"
                    @click="openDirPicker"
                  >
                    <FolderOpen class="mr-1 h-3.5 w-3.5" />
                    选目录
                  </Button>
                </div>
                <Input
                  v-model="adForm.testAccount"
                  placeholder="115 账号名（留空自动）"
                  class="text-xs"
                />
              </div>

              <div class="flex flex-wrap items-center gap-2">
                <Button
                  size="sm"
                  variant="outline"
                  class="rounded-full"
                  :disabled="!canWrite || running"
                  @click="handleRun(true)"
                >
                  <ShieldAlert class="mr-1 h-3.5 w-3.5" />
                  试运行预览（不删文件）
                </Button>
                <Button
                  v-if="!confirmCleanArmed"
                  size="sm"
                  variant="destructive"
                  class="rounded-full"
                  :disabled="!canWrite || running"
                  @click="handleRun(false)"
                >
                  立即执行清理
                </Button>
                <div
                  v-else
                  class="inline-flex flex-wrap items-center gap-2 rounded-full border border-rose-500/40 bg-rose-500/10 px-3 py-1 text-xs text-rose-700 dark:text-rose-300"
                >
                  <AlertTriangle class="h-3.5 w-3.5 shrink-0" />
                  <span>确认清理「{{ adForm.testDir || '/离线下载' }}」命中项？</span>
                  <Button size="sm" variant="destructive" class="h-6 rounded-full px-2.5 text-[11px]" :disabled="running" @click="handleRun(false)">
                    确认清理
                  </Button>
                  <button
                    type="button"
                    class="text-[11px] underline underline-offset-2 cursor-pointer"
                    @click="confirmCleanArmed = false"
                  >
                    取消
                  </button>
                </div>
              </div>

              <div
                v-if="runResult"
                class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] p-3 text-xs space-y-1.5"
              >
                <div class="font-medium text-[hsl(var(--foreground))]">{{ runResult.message }}</div>
                <ul
                  v-if="runResult.items?.length"
                  class="max-h-40 overflow-y-auto space-y-0.5 font-mono text-[11px] text-[hsl(var(--muted-foreground))]"
                >
                  <li v-for="it in runResult.items" :key="it.fid">
                    {{ it.path }} — <span class="text-amber-600 dark:text-amber-400">{{ it.reason }}</span>
                  </li>
                </ul>
              </div>
            </div>
          </template>
        </div>

        <!-- 底栏 -->
        <div class="modal-footer flex items-center justify-end gap-2 px-5 py-3.5 sm:px-6">
          <Button variant="outline" size="sm" class="rounded-full" @click="emit('close')">关闭</Button>
          <Button
            size="sm"
            class="rounded-full"
            :disabled="!canWrite || loading || saving"
            @click="handleSave"
          >
            <Save class="mr-1.5 h-3.5 w-3.5" />
            {{ saving ? '保存中...' : '保存过滤规则' }}
          </Button>
        </div>
      </div>
    </div>

    <Cloud115DirPickerDialog
      :open="dirPicker.open"
      :account-id="dirPicker.accountId"
      :account-name="dirPicker.accountName"
      :initial-path="adForm.testDir || '/'"
      title="选择 115 广告过滤扫描目录"
      @update:open="(v: boolean) => { dirPicker.open = v }"
      @select="(p: string) => { adForm.testDir = p }"
    />
  </Teleport>
</template>
