<script setup lang="ts">
import { ref } from 'vue'
import { useRouter } from 'vue-router'
import {
  Database,
  FolderCog,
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
import type { HomeWidgetSize } from '@/composables/useHomeLayout'

withDefaults(defineProps<{ size?: HomeWidgetSize }>(), { size: 'M' })

const router = useRouter()
const { toast } = useToast()

const refreshingLib = ref(false)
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
      void router.push('/settings?section=media_library')
      return
    }
    const results = await Promise.allSettled(enabled.map((t) => refreshMediaTarget(t.id)))
    const okCount = results.filter((r) => r.status === 'fulfilled' && r.value?.ok !== false).length
    toast.success(`已触发媒体库刷新：成功 ${okCount}/${enabled.length}`)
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

const tiles = [
  {
    key: 'refresh',
    label: '一键刷库',
    sub: '通知 Emby / 飞牛',
    icon: RefreshCw,
    tone: 'bg-emerald-500/12 text-emerald-600 dark:text-emerald-400',
    action: () => void handleQuickRefreshLibrary(),
  },
  {
    key: 'monitor',
    label: '目录监控',
    sub: '监控目录与分类',
    icon: FolderCog,
    tone: 'bg-sky-500/12 text-sky-600 dark:text-sky-400',
    action: () => void router.push('/settings?section=monitor_tasks'),
  },
  {
    key: 'words',
    label: '片名纠正',
    sub: '谐音/屏蔽/偏置词',
    icon: Wand2,
    tone: 'bg-violet-500/12 text-violet-600 dark:text-violet-400',
    action: () => void router.push('/settings?section=magic_regex'),
  },
  {
    key: 'sandbox',
    label: '片名试认',
    sub: '弹窗即时测识别',
    icon: Search,
    tone: 'bg-amber-500/12 text-amber-600 dark:text-amber-400',
    action: () => {
      testModalOpen.value = true
    },
  },
  {
    key: 'cache',
    label: '目录缓存',
    sub: '缓存与系统维护',
    icon: Database,
    tone: 'bg-indigo-500/12 text-indigo-600 dark:text-indigo-400',
    action: () => void router.push('/settings?section=system'),
  },
  {
    key: 'logs',
    label: '运行日志',
    sub: '探针 / 播放 / 排错',
    icon: ScrollText,
    tone: 'bg-rose-500/12 text-rose-600 dark:text-rose-400',
    action: () => void router.push('/logs'),
  },
]
</script>

<template>
  <div class="satin-panel rounded-[22px] border border-[var(--apple-hairline)] bg-[var(--apple-surface)] p-4 shadow-[var(--apple-shadow-card)]">
    <div class="mb-3 flex items-center justify-between gap-2">
      <div>
        <div class="text-[14.5px] font-semibold tracking-[-0.02em] text-[hsl(var(--foreground))]">高频快捷工具箱</div>
        <div class="text-[11px] text-[hsl(var(--muted-foreground))]">常用排障与核心配置一步直达，用完即走</div>
      </div>
    </div>

    <div class="grid grid-cols-2 gap-2.5 sm:grid-cols-3 lg:grid-cols-6">
      <button
        v-for="tile in tiles"
        :key="tile.key"
        type="button"
        class="group flex items-center gap-2.5 rounded-2xl border border-[var(--apple-hairline)] bg-[hsl(var(--card)/0.75)] px-3 py-2.5 text-left transition hover:border-[hsl(var(--primary)/0.4)] hover:bg-[hsl(var(--card))] hover:shadow-sm cursor-pointer"
        :disabled="tile.key === 'refresh' && refreshingLib"
        @click="tile.action()"
      >
        <span class="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl transition-transform group-hover:scale-105" :class="tile.tone">
          <Loader2 v-if="tile.key === 'refresh' && refreshingLib" class="h-4 w-4 animate-spin" />
          <component v-else :is="tile.icon" class="h-4 w-4" />
        </span>
        <div class="min-w-0">
          <div class="truncate text-xs font-semibold text-[hsl(var(--foreground))]">{{ tile.label }}</div>
          <div class="truncate text-[10.5px] text-[hsl(var(--muted-foreground))]">{{ tile.sub }}</div>
        </div>
      </button>
    </div>

    <!-- 轻量弹窗：片名试认沙盒（不离开首页） -->
    <Teleport to="body">
      <div
        v-if="testModalOpen"
        class="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4 backdrop-blur-xs"
        @click.self="testModalOpen = false"
      >
        <div class="w-full max-w-lg rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-2xl space-y-3 text-xs">
          <div class="flex items-center justify-between">
            <div>
              <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">片名试认（即时沙盒）</h3>
              <p class="text-[11px] text-[hsl(var(--muted-foreground))]">快速验证目录 + 文件名的识别与命名输出，不影响网盘文件</p>
            </div>
            <button type="button" class="rounded-lg p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer" @click="testModalOpen = false">
              <X class="h-4 w-4" />
            </button>
          </div>
          <div class="space-y-2">
            <input
              v-model="testDir"
              type="text"
              placeholder="父目录路径，如 /宝珠(2026)/Season1"
              class="h-9 w-full rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-3 text-xs"
            />
            <input
              v-model="testName"
              type="text"
              placeholder="文件名，如 25一老猎.iso"
              class="h-9 w-full rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-3 text-xs"
              @keydown.enter="runQuickIdentifyTest"
            />
          </div>
          <div class="flex justify-end gap-2">
            <Button variant="outline" size="sm" @click="router.push('/settings?section=magic_regex'); testModalOpen = false">
              去改纠正词
            </Button>
            <Button size="sm" :disabled="testing" @click="runQuickIdentifyTest">
              <Loader2 v-if="testing" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
              立即试认
            </Button>
          </div>
          <div v-if="testRes" class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] p-3 space-y-1">
            <div class="flex flex-wrap items-center gap-1.5">
              <span
                class="rounded-full px-2 py-0.5 text-[10.5px] font-semibold"
                :class="testRes.needs_confirm ? 'bg-rose-500/15 text-rose-600' : 'bg-emerald-500/15 text-emerald-600'"
              >
                {{ testRes.needs_confirm ? '需人工确认' : '可直接入库' }}
              </span>
              <span class="font-semibold text-[hsl(var(--foreground))]">{{ testRes.title || '未识别' }}</span>
              <span v-if="testRes.year" class="text-[hsl(var(--muted-foreground))]">({{ testRes.year }})</span>
              <span v-if="testRes.tmdb_id" class="font-mono text-[hsl(var(--primary))]">TMDB #{{ testRes.tmdb_id }}</span>
              <span v-if="testRes.season != null && testRes.episode != null" class="font-mono">
                S{{ String(testRes.season).padStart(2, '0') }}E{{ String(testRes.episode).padStart(2, '0') }}
              </span>
            </div>
            <div v-if="testRes.preview_path || testRes.file_name" class="font-mono text-[11px] text-emerald-600 dark:text-emerald-400">
              输出预览：{{ testRes.preview_path || testRes.file_name }}
            </div>
            <div v-if="testRes.reason" class="text-[11px] text-[hsl(var(--muted-foreground))]">{{ testRes.reason }}</div>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>
