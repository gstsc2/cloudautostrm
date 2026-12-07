<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import {
  Activity,
  ArrowRight,
  Clock,
  Command,
  Database,
  FolderCog,
  LayoutGrid,
  Loader2,
  RefreshCw,
  ScrollText,
  Search,
  Wand2,
  X,
} from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { fetchMediaTargets, refreshMediaTarget } from '@/api/mediaTargets'
import { testIdentify } from '@/api/monitorOrganize'
import { useToast } from '@/composables/useToast'
import { extractErrorMessage } from '@/lib/driveAuth'

const router = useRouter()
const { toast } = useToast()

const anchorRef = ref<HTMLElement | null>(null)
const open = ref(false)
const refreshingLib = ref(false)

// 片名试认轻量弹窗
const testModalOpen = ref(false)
const testDir = ref('/宝珠(2026)/Season1')
const testName = ref('25一老猎.iso')
const testing = ref(false)
const testRes = ref<Record<string, any> | null>(null)

async function handleQuickRefreshLibrary() {
  if (refreshingLib.value) return
  refreshingLib.value = true
  try {
    const targets = await fetchMediaTargets()
    const enabled = targets.filter((t) => t.enabled)
    if (!enabled.length) {
      toast.info('尚未配置启用的媒体服务器，已为您跳转配置')
      open.value = false
      void router.push('/settings?section=media_library')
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

const shortcuts = [
  {
    key: 'refresh',
    label: '一键刷库',
    sub: '通知 Emby / 飞牛',
    icon: RefreshCw,
    tone: 'bg-emerald-500/12 text-emerald-600 dark:text-emerald-400',
    action: () => void handleQuickRefreshLibrary(),
  },
  {
    key: 'sandbox',
    label: '片名试认',
    sub: '弹窗即时测识别',
    icon: Search,
    tone: 'bg-amber-500/12 text-amber-600 dark:text-amber-400',
    action: () => {
      open.value = false
      testModalOpen.value = true
    },
  },
  {
    key: 'monitor',
    label: '监控与整理目录',
    sub: '存储与监控目录卡',
    icon: FolderCog,
    tone: 'bg-sky-500/12 text-sky-600 dark:text-sky-400',
    action: () => go('/organize/directories'),
  },
  {
    key: 'words',
    label: '片名纠正',
    sub: '谐音/屏蔽/偏置词',
    icon: Wand2,
    tone: 'bg-violet-500/12 text-violet-600 dark:text-violet-400',
    action: () => go('/settings?section=magic_regex'),
  },
  {
    key: 'cache',
    label: '缓存与维护',
    sub: '缓存 / 数据库维护',
    icon: Database,
    tone: 'bg-indigo-500/12 text-indigo-600 dark:text-indigo-400',
    action: () => go('/logs?tab=cache'),
  },
  {
    key: 'logs',
    label: '运行日志',
    sub: '排错与任务明细',
    icon: ScrollText,
    tone: 'bg-rose-500/12 text-rose-600 dark:text-rose-400',
    action: () => go('/logs'),
  },
  {
    key: 'scheduler',
    label: '定时调度',
    sub: '任务周期与编排',
    icon: Clock,
    tone: 'bg-teal-500/12 text-teal-600 dark:text-teal-400',
    action: () => go('/logs?tab=scheduler'),
  },
  {
    key: 'probes',
    label: '探针与诊断',
    sub: '健康检查 / 诊断包',
    icon: Activity,
    tone: 'bg-orange-500/12 text-orange-600 dark:text-orange-400',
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
      title="快捷捷径（刷库 / 试认 / 监控 / 日志）"
      aria-label="快捷捷径"
      @click.stop="open = !open"
    >
      <LayoutGrid :size="17" class="pointer-events-none" />
    </button>

    <Transition name="shortcut-pop">
      <div
        v-if="open"
        class="modal-surface cinema-dropdown fixed inset-x-3 top-[72px] z-50 rounded-[22px] p-3 shadow-2xl sm:absolute sm:inset-x-auto sm:right-0 sm:top-[calc(100%+12px)] sm:w-[328px]"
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

        <button
          type="button"
          class="mt-2.5 flex w-full items-center justify-between rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.45)] px-3 py-2 text-xs text-[hsl(var(--muted-foreground))] transition hover:border-[hsl(var(--primary)/0.4)] hover:bg-[hsl(var(--accent)/0.7)] hover:text-[hsl(var(--foreground))] cursor-pointer"
          @click="openCommandPalette"
        >
          <span class="inline-flex items-center gap-1.5 font-medium">
            <Command class="h-3.5 w-3.5 text-[var(--apple-gold)]" />
            <kbd class="rounded bg-[hsl(var(--card))] px-1.5 py-0.5 font-mono text-[10px] text-[hsl(var(--foreground))] shadow-xs">⌘K</kbd>
            <span>搜索全部功能与设置</span>
          </span>
          <ArrowRight class="h-3.5 w-3.5 opacity-70" />
        </button>
      </div>
    </Transition>

    <!-- 轻量弹窗：片名试认沙盒 -->
    <Teleport to="body">
      <div
        v-if="testModalOpen"
        role="dialog"
        aria-modal="true"
        aria-label="片名试认沙盒"
        class="fixed inset-0 z-[70] flex items-end justify-center modal-backdrop p-2  sm:items-center sm:p-5"
        @click.self="testModalOpen = false"
      >
        <div class="modal-surface w-full max-w-lg overflow-hidden rounded-[24px] p-5 shadow-2xl sm:rounded-[28px]">
          <div class="mb-3 flex items-center justify-between gap-3">
            <div>
              <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">片名试认沙盒</h3>
              <p class="text-[11px] text-[hsl(var(--muted-foreground))]">输入任意目录与文件名，实时查看规则 + TMDB + AI 识别结果</p>
            </div>
            <button
              type="button"
              aria-label="关闭弹窗"
              class="shrink-0 rounded-full border border-[hsl(var(--border)/0.45)] bg-[hsl(var(--background)/0.45)] p-1.5 text-[hsl(var(--muted-foreground))] backdrop-blur-md transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] active:scale-95 cursor-pointer"
              @click="testModalOpen = false"
            >
              <X class="h-4 w-4" />
            </button>
          </div>
          <div class="space-y-2.5 text-xs">
            <div>
              <label class="mb-1 block text-[hsl(var(--muted-foreground))]">所在目录</label>
              <input
                v-model="testDir"
                type="text"
                class="h-9 w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-xs text-[hsl(var(--foreground))]"
                placeholder="/剧名(2026)/Season 1"
              />
            </div>
            <div>
              <label class="mb-1 block text-[hsl(var(--muted-foreground))]">文件名</label>
              <input
                v-model="testName"
                type="text"
                class="h-9 w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-xs text-[hsl(var(--foreground))]"
                placeholder="例如 S01E01.mkv 或 25一老猎.iso"
                @keydown.enter="runQuickIdentifyTest"
              />
            </div>
            <div class="flex justify-end gap-2 pt-1">
              <Button variant="outline" size="sm" @click="testModalOpen = false">关闭</Button>
              <Button size="sm" :disabled="testing || !testName.trim()" @click="runQuickIdentifyTest">
                <Loader2 v-if="testing" class="mr-1 h-3.5 w-3.5 animate-spin" />
                立即试认
              </Button>
            </div>
            <div
              v-if="testRes"
              class="mt-2 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] p-3 font-mono text-[11px] space-y-1"
            >
              <div><span class="text-[hsl(var(--muted-foreground))]">标题：</span>{{ testRes.title || '-' }} {{ testRes.year ? `(${testRes.year})` : '' }}</div>
              <div><span class="text-[hsl(var(--muted-foreground))]">类型/季集：</span>{{ testRes.media_type || '-' }} · S{{ testRes.season ?? '-' }}E{{ testRes.episode ?? '-' }}</div>
              <div><span class="text-[hsl(var(--muted-foreground))]">TMDB ID：</span>{{ testRes.tmdb_id || '未命中' }} · 阶段：{{ testRes.stage || '-' }}</div>
              <div v-if="testRes.target_path"><span class="text-[hsl(var(--muted-foreground))]">目标路径：</span>{{ testRes.target_path }}</div>
            </div>
          </div>
        </div>
      </div>
    </Teleport>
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
