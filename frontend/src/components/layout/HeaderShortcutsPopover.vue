<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import {
  Activity,
  ArrowRight,
  Check,
  ClipboardCopy,
  Command,
  FolderSync,
  LayoutGrid,
  Loader2,
  Play,
  RefreshCw,
  ScrollText,
  Search,
  Stethoscope,
  Undo2,
  X,
} from 'lucide-vue-next'
import FirstPlayWizardModal from '@/components/business/home/FirstPlayWizardModal.vue'
import BaseModal from '@/components/ui/BaseModal.vue'
import { Button } from '@/components/ui/button'
import { fetchMediaTargets, refreshMediaTarget } from '@/api/mediaTargets'
import { testIdentify } from '@/api/monitorOrganize'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'
import {
  copyTroubleshootingSummary,
  recentFailureCount,
} from '@/lib/troubleshootingSnapshot'

const router = useRouter()
const { toast } = useToast()

const anchorRef = ref<HTMLElement | null>(null)
const open = ref(false)
const firstPlayWizardOpen = ref(false)
const refreshingLib = ref(false)
const copiedSnapshot = ref(false)

// 片名试认轻量弹窗
const testModalOpen = ref(false)
const testDir = ref('')
const testName = ref('')
const testing = ref(false)
const testRes = ref<Record<string, any> | null>(null)
const isMac = typeof navigator !== 'undefined' && /Mac|iPhone|iPad|iPod/i.test(navigator.platform || navigator.userAgent || '')
const shortcutHintKey = isMac ? '⌘K' : 'Ctrl+K'

async function handleQuickRefreshLibrary() {
  if (refreshingLib.value) return
  refreshingLib.value = true
  try {
    const targets = await fetchMediaTargets()
    const enabled = targets.filter((t) => t.enabled)
    if (!enabled.length) {
      toast.info('尚未配置启用的媒体服务器，已为您跳转配置')
      open.value = false
      void router.push('/settings?section=media_library&sub=targets')
      return
    }
    const results = await Promise.allSettled(enabled.map((t) => refreshMediaTarget(t.id)))
    const okCount = results.filter((r) => r.status === 'fulfilled' && r.value?.ok !== false).length
    toast.success(`已触发媒体库刷新：成功 ${okCount}/${enabled.length}`)
    open.value = false
  } catch (e) {
    toast.error(extractErrorMessage(e, '触发媒体库刷新失败'))
  } finally {
    refreshingLib.value = false
  }
}

async function runQuickIdentifyTest() {
  if (!testName.value.trim() || testing.value) return
  testing.value = true
  try {
    testRes.value = await testIdentify({
      filename: testName.value.trim(),
      parent_dir: testDir.value.trim(),
      use_tmdb: true,
      ai_enabled: true,
    })
  } catch (e) {
    toast.error(extractErrorMessage(e, '片名试认失败'))
  } finally {
    testing.value = false
  }
}

function go(path: string) {
  open.value = false
  void router.push(path)
}

function openCommandPalette() {
  open.value = false
  window.dispatchEvent(new CustomEvent('cloudautostrm:open-command-palette'))
}

async function handleCopyTroubleshootingSnapshot() {
  const ok = await copyTroubleshootingSummary({ maxRecent: 10 })
  if (ok) {
    copiedSnapshot.value = true
    toast.success('已复制脱敏排障摘要（不含账号、令牌或文件名）')
    window.setTimeout(() => {
      copiedSnapshot.value = false
    }, 1800)
  } else {
    toast.error('复制失败，请检查浏览器剪贴板权限')
  }
}

const NEUTRAL_ICON_TONE =
  'bg-[var(--apple-recessed)] text-[hsl(var(--foreground)/0.82)] group-hover:bg-[var(--apple-gold-soft)] group-hover:text-[var(--apple-gold)]'

const shortcuts = [
  {
    key: 'first_play',
    testId: 'shortcut-first-play',
    label: '首次播通检测',
    sub: '4 步验播与排错',
    icon: Play,
    tone: 'bg-[var(--apple-gold-soft)] text-[var(--apple-gold)]',
    action: () => {
      open.value = false
      firstPlayWizardOpen.value = true
    },
  },
  {
    key: 'refresh',
    testId: 'shortcut-refresh-library',
    label: '一键刷库',
    sub: '通知 Emby / 飞牛',
    icon: RefreshCw,
    tone: NEUTRAL_ICON_TONE,
    action: () => void handleQuickRefreshLibrary(),
  },
  {
    key: 'playback_logs',
    testId: 'shortcut-playback-logs',
    label: '播不了查原因',
    sub: '播放明细与链路状态',
    icon: Stethoscope,
    tone: NEUTRAL_ICON_TONE,
    action: () => go('/logs?tab=playback'),
  },
  {
    key: 'strm_reconcile',
    testId: 'shortcut-strm-reconcile',
    label: '扫不到查对账',
    sub: '网盘·STRM·媒体库',
    icon: FolderSync,
    tone: NEUTRAL_ICON_TONE,
    action: () => go('/drives/strm?sub=reconcile'),
  },
  {
    key: 'organize_rollback',
    testId: 'shortcut-organize-rollback',
    label: '撤销手动整理',
    sub: '整理历史按批回滚',
    icon: Undo2,
    tone: NEUTRAL_ICON_TONE,
    action: () => go('/organize/files?history=1'),
  },
  {
    key: 'sandbox',
    testId: 'shortcut-identify-sandbox',
    label: '片名试认',
    sub: '弹窗即时测识别',
    icon: Search,
    tone: NEUTRAL_ICON_TONE,
    action: () => {
      open.value = false
      testModalOpen.value = true
    },
  },
  {
    key: 'logs',
    testId: 'shortcut-operation-logs',
    label: '运行日志',
    sub: '排错与任务明细',
    icon: ScrollText,
    tone: NEUTRAL_ICON_TONE,
    action: () => go('/logs'),
  },
  {
    key: 'probes',
    testId: 'shortcut-health-probes',
    label: '探针与诊断',
    sub: '健康检查 / 诊断包',
    icon: Activity,
    tone: NEUTRAL_ICON_TONE,
    action: () => go('/logs?tab=probes'),
  },
]

function handleOutside(e: MouseEvent) {
  if (!open.value) return
  if (anchorRef.value && !anchorRef.value.contains(e.target as Node)) {
    open.value = false
  }
}

function handleKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape') {
    if (open.value) open.value = false
    if (testModalOpen.value) testModalOpen.value = false
  }
}

onMounted(() => {
  document.addEventListener('mousedown', handleOutside)
  window.addEventListener('keydown', handleKeydown)
})

onBeforeUnmount(() => {
  document.removeEventListener('mousedown', handleOutside)
  window.removeEventListener('keydown', handleKeydown)
})
</script>

<template>
  <div ref="anchorRef" class="relative shrink-0">
    <button
      type="button"
      class="cinema-ghost-ico"
      :class="open ? 'bg-[var(--apple-pill-hover)] text-[var(--apple-gold)]' : ''"
      title="快捷捷径（验播 / 刷库 / 排障 / 日志）"
      aria-label="快捷捷径"
      @click.stop="open = !open"
    >
      <LayoutGrid :size="17" class="pointer-events-none" />
    </button>

    <Transition name="shortcut-pop">
      <div
        v-if="open"
        class="cinema-dropdown absolute right-0 top-[calc(100%+10px)] z-50 w-[min(328px,calc(100vw-1.5rem))] rounded-[22px] p-3 shadow-2xl"
      >
        <div class="mb-2.5 flex items-center justify-between px-1">
          <div>
            <div class="text-xs font-semibold text-[hsl(var(--foreground))]">快捷捷径</div>
            <div class="text-[10.5px] text-[hsl(var(--muted-foreground))]">常用排障与高频动作一步直达</div>
          </div>
          <button
            type="button"
            class="rounded-md p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] cursor-pointer"
            @click="open = false"
          >
            <X class="h-3.5 w-3.5" />
          </button>
        </div>

        <div class="grid grid-cols-2 gap-1.5">
          <button
            v-for="item in shortcuts"
            :key="item.key"
            :data-testid="item.testId"
            type="button"
            class="group flex items-center gap-2 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--background)/0.65)] px-2.5 py-2 text-left transition hover:border-[hsl(var(--primary)/0.45)] hover:bg-[hsl(var(--accent)/0.65)] cursor-pointer"
            :disabled="item.key === 'refresh' && refreshingLib"
            @click="item.action()"
          >
            <span class="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg transition-transform group-hover:scale-105" :class="item.tone">
              <Loader2 v-if="item.key === 'refresh' && refreshingLib" class="h-3.5 w-3.5 animate-spin" />
              <component :is="item.icon" v-else class="h-3.5 w-3.5" />
            </span>
            <div class="min-w-0">
              <div class="truncate text-xs font-semibold text-[hsl(var(--foreground))]">{{ item.label }}</div>
              <div class="truncate text-[10px] text-[hsl(var(--muted-foreground))]">{{ item.sub }}</div>
            </div>
          </button>
        </div>

        <div class="mt-2.5 flex flex-wrap items-center gap-1.5">
          <button
            type="button"
            class="flex min-w-0 flex-1 items-center justify-between rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.45)] px-3 py-2 text-xs text-[hsl(var(--muted-foreground))] transition hover:border-[hsl(var(--primary)/0.4)] hover:bg-[hsl(var(--accent)/0.7)] hover:text-[hsl(var(--foreground))] cursor-pointer"
            @click="openCommandPalette"
          >
            <span class="inline-flex min-w-0 items-center gap-1.5 font-medium">
              <Command class="h-3.5 w-3.5 shrink-0 text-[var(--apple-gold)]" />
              <kbd class="shrink-0 rounded bg-[hsl(var(--card))] px-1.5 py-0.5 font-mono text-[10px] text-[hsl(var(--foreground))] shadow-xs">{{ shortcutHintKey }}</kbd>
              <span class="truncate">搜索全部功能</span>
            </span>
            <ArrowRight class="h-3.5 w-3.5 shrink-0 opacity-70" />
          </button>

          <button
            type="button"
            class="inline-flex shrink-0 items-center gap-1.5 rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.45)] px-2.5 py-2 text-xs font-medium text-[hsl(var(--muted-foreground))] transition hover:border-[hsl(var(--primary)/0.4)] hover:bg-[hsl(var(--accent)/0.7)] hover:text-[hsl(var(--foreground))] cursor-pointer"
            title="复制已脱敏的排障摘要（含近期失败接口骨架）"
            @click="handleCopyTroubleshootingSnapshot"
          >
            <Check v-if="copiedSnapshot" class="h-3.5 w-3.5 text-emerald-500" />
            <ClipboardCopy v-else class="h-3.5 w-3.5 text-[var(--apple-gold)]" />
            <span>{{ copiedSnapshot ? '已复制' : '复制排障摘要' }}</span>
            <span
              v-if="recentFailureCount > 0"
              class="rounded-full bg-rose-500/15 px-1.5 py-0.2 font-mono text-[10px] font-semibold text-rose-600 dark:text-rose-400"
            >
              {{ recentFailureCount }}
            </span>
          </button>
        </div>
      </div>
    </Transition>

    <!-- 轻量弹窗：片名试认 -->
    <BaseModal
      v-model:open="testModalOpen"
      title="片名试认"
      subtitle="输入所在目录与文件名，实时查看规则、TMDB 与 AI 识别效果"
      size="sm"
    >
      <div class="space-y-3 text-xs">
        <div>
          <label class="mb-1 block text-[hsl(var(--muted-foreground))]">所在目录（可选）</label>
          <input
            v-model="testDir"
            type="text"
            class="h-9 w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-xs text-[hsl(var(--foreground))]"
            placeholder="例如 /剧名 (2026)/Season 01"
          />
        </div>
        <div>
          <label class="mb-1 block text-[hsl(var(--muted-foreground))]">文件名</label>
          <input
            v-model="testName"
            type="text"
            class="h-9 w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-xs text-[hsl(var(--foreground))]"
            placeholder="例如 庆余年.S01E01.2160p.mp4"
            @keydown.enter="runQuickIdentifyTest"
          />
        </div>
        <div
          v-if="testRes"
          class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] p-3 text-xs space-y-1.5"
        >
          <div>
            <span class="text-[hsl(var(--muted-foreground))]">识别结果：</span>
            <strong class="text-[hsl(var(--foreground))]">{{ testRes.title || '未识别' }}</strong>
            <span v-if="testRes.year" class="ml-1 text-[hsl(var(--muted-foreground))]">({{ testRes.year }})</span>
          </div>
          <div>
            <span class="text-[hsl(var(--muted-foreground))]">分类与季集：</span>
            {{ testRes.media_type === 'movie' ? '电影' : testRes.media_type === 'tv' ? '电视剧' : (testRes.media_type || '-') }}
            <span v-if="testRes.season != null || testRes.episode != null">
              · 第 {{ testRes.season ?? '-' }} 季 第 {{ testRes.episode ?? '-' }} 集
            </span>
          </div>
          <div>
            <span class="text-[hsl(var(--muted-foreground))]">影片库编号：</span>
            {{ testRes.tmdb_id ? `TMDB #${testRes.tmdb_id}` : '未命中' }}
          </div>
          <div v-if="testRes.target_path" class="break-all">
            <span class="text-[hsl(var(--muted-foreground))]">整理目标路径：</span>{{ testRes.target_path }}
          </div>
          <div class="pt-1.5 border-t border-[hsl(var(--border)/0.6)]">
            <button
              type="button"
              class="inline-flex items-center gap-1 text-[11.5px] font-medium text-[var(--apple-gold)] hover:underline cursor-pointer"
              @click="testModalOpen = false; go('/settings?section=magic_regex&sub=identify_words')"
            >
              <span>识别不对？去添加「片名纠正」规则</span>
              <ArrowRight class="h-3 w-3" />
            </button>
          </div>
        </div>
      </div>
      <template #footer>
        <div class="flex justify-end gap-2">
          <Button variant="outline" size="sm" @click="testModalOpen = false">关闭</Button>
          <Button size="sm" :disabled="testing || !testName.trim()" @click="runQuickIdentifyTest">
            <Loader2 v-if="testing" class="mr-1 h-3.5 w-3.5 animate-spin" />
            立即试认
          </Button>
        </div>
      </template>
    </BaseModal>

    <!-- 首次播通 4 步实测向导（全局任意页面从快捷捷径直达） -->
    <FirstPlayWizardModal v-model:open="firstPlayWizardOpen" />
  </div>
</template>

<style scoped>
.shortcut-pop-enter-active,
.shortcut-pop-leave-active {
  transition: opacity 0.16s ease, transform 0.16s ease;
}
.shortcut-pop-enter-from,
.shortcut-pop-leave-to {
  opacity: 0;
  transform: translateY(-6px) scale(0.97);
}
</style>
