<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import {
  ChevronRight,
  Film,
  Image as ImageIcon,
  Link2,
  Loader2,
  Palette,
  RefreshCw,
  RotateCcw,
  Save,
} from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { SettingCard } from '@/components/ui/setting-card'
import { useToast } from '@/composables/useToast'
import { TASK_WRITE } from '@/constants/permissions'
import { useAuthStore } from '@/stores/auth'
import {
  fetchLoginBackgroundConfig,
  previewLoginBackground,
  updateLoginBackgroundConfig,
  type LoginBackgroundConfig,
  type LoginBackgroundItem,
} from '@/api/systemSettings'

const { toast } = useToast()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))

const loading = ref(false)
const saving = ref(false)
const refreshingPreview = ref(false)
const previewItems = ref<LoginBackgroundItem[]>([])
const previewNotice = ref<string | null>(null)
const previewIndex = ref(0)

const form = reactive<{
  mode: LoginBackgroundConfig['mode']
  douban_category: LoginBackgroundConfig['douban_category']
  customUrlsText: string
  blur_px: number
  overlay_opacity: number
  rotate_seconds: number
}>({
  mode: 'douban',
  douban_category: 'movie_hot',
  customUrlsText: '',
  blur_px: 0,
  overlay_opacity: 0.32,
  rotate_seconds: 12,
})

const MODE_OPTIONS: Array<{
  key: LoginBackgroundConfig['mode']
  title: string
  desc: string
  icon: any
}> = [
  { key: 'douban', title: '豆瓣影视海报（默认）', desc: '自动拉取豆瓣榜单海报并经站内缓存代理展示', icon: Film },
  { key: 'custom_url', title: '自定义图片 URL', desc: '填写 1~10 条外链或站内图片路径，支持轮播', icon: Link2 },
  { key: 'solid', title: '纯色光晕（无图）', desc: '使用经典暖石 / 暗房渐变光晕背景', icon: Palette },
]

const DOUBAN_CATEGORIES: Array<{ key: LoginBackgroundConfig['douban_category']; label: string }> = [
  { key: 'movie_hot', label: '热门电影' },
  { key: 'movie_top', label: '豆瓣高分' },
  { key: 'movie_latest', label: '最新电影' },
  { key: 'tv_drama', label: '热门剧集' },
]

function parseCustomUrls(): string[] {
  return form.customUrlsText
    .split(/\r?\n/)
    .map((s) => s.trim())
    .filter(Boolean)
    .slice(0, 10)
}

const activePreviewItem = computed<LoginBackgroundItem | null>(() => {
  if (form.mode === 'solid') return null
  if (form.mode === 'custom_url') {
    const urls = parseCustomUrls()
    if (!urls.length) return null
    const url = urls[previewIndex.value % urls.length]
    return { url, title: '', year: '', rating: null, source: `自定义背景 #${(previewIndex.value % urls.length) + 1}` }
  }
  if (!previewItems.value.length) return null
  return previewItems.value[previewIndex.value % previewItems.value.length] || null
})

const previewImageStyle = computed(() => ({
  filter: form.blur_px > 0 ? `blur(${Math.min(12, Math.round(form.blur_px * 0.65))}px)` : undefined,
  transform: form.blur_px > 0 ? 'scale(1.06)' : 'scale(1.01)',
}))

async function loadAll() {
  loading.value = true
  try {
    const [cfg, pub] = await Promise.all([
      fetchLoginBackgroundConfig(),
      previewLoginBackground(false),
    ])
    form.mode = cfg.mode
    form.douban_category = cfg.douban_category
    form.customUrlsText = (cfg.custom_urls || []).join('\n')
    form.blur_px = cfg.blur_px
    form.overlay_opacity = cfg.overlay_opacity
    form.rotate_seconds = cfg.rotate_seconds
    previewItems.value = pub.items || []
    previewNotice.value = pub.notice || null
    previewIndex.value = 0
  } catch (err: any) {
    toast.error(err?.response?.data?.message || err?.message || '加载登录页背景配置失败')
  } finally {
    loading.value = false
  }
}

async function refreshPreview(force = true) {
  refreshingPreview.value = true
  try {
    const pub = await previewLoginBackground(force)
    previewItems.value = pub.items || []
    previewNotice.value = pub.notice || null
    previewIndex.value = 0
    if (force) toast.success(`已刷新预览（共 ${previewItems.value.length} 张）`)
  } catch (err: any) {
    toast.error(err?.response?.data?.message || err?.message || '刷新预览失败')
  } finally {
    refreshingPreview.value = false
  }
}

function nextPreview() {
  const count = form.mode === 'custom_url' ? parseCustomUrls().length : previewItems.value.length
  if (count <= 1) return
  previewIndex.value = (previewIndex.value + 1) % count
}

function resetDefaults() {
  form.mode = 'douban'
  form.douban_category = 'movie_hot'
  form.customUrlsText = ''
  form.blur_px = 0
  form.overlay_opacity = 0.32
  form.rotate_seconds = 12
}

async function save() {
  saving.value = true
  try {
    const custom_urls = parseCustomUrls()
    const saved = await updateLoginBackgroundConfig({
      mode: form.mode,
      douban_category: form.douban_category,
      custom_urls,
      blur_px: Number(form.blur_px),
      overlay_opacity: Number(form.overlay_opacity),
      rotate_seconds: Number(form.rotate_seconds),
    })
    form.mode = saved.mode
    form.douban_category = saved.douban_category
    form.customUrlsText = (saved.custom_urls || []).join('\n')
    form.blur_px = saved.blur_px
    form.overlay_opacity = saved.overlay_opacity
    form.rotate_seconds = saved.rotate_seconds
    toast.success('登录页全局背景设置已保存')
    const pub = await previewLoginBackground(false)
    previewItems.value = pub.items || []
    previewNotice.value = pub.notice || null
    previewIndex.value = 0
  } catch (err: any) {
    toast.error(err?.response?.data?.message || err?.message || '保存登录页背景设置失败')
  } finally {
    saving.value = false
  }
}

onMounted(() => {
  void loadAll()
})
</script>

<template>
  <div class="w-full space-y-5">
    <SettingCard
      title="🖼️ 登录页外观与全局背景"
      description="自定义登录页全屏背景图；默认自动展示豆瓣热门影视海报（经站内缓存代理加载，离线时自动回退纯色光晕）"
      :icon="ImageIcon"
    >
      <div v-if="loading" class="flex items-center gap-2 text-sm text-[hsl(var(--muted-foreground))]">
        <Loader2 class="h-4 w-4 animate-spin" /> 加载中...
      </div>

      <template v-else>
        <div class="grid grid-cols-1 items-start gap-6 xl:grid-cols-12">
        <div class="space-y-4 xl:col-span-7">
        <!-- 模式选择 -->
        <div class="space-y-2">
          <div class="text-xs font-semibold text-[hsl(var(--foreground))]">背景来源模式</div>
          <div class="grid gap-2.5 sm:grid-cols-3">
            <button
              v-for="opt in MODE_OPTIONS"
              :key="opt.key"
              type="button"
              class="rounded-xl border p-3 text-left transition-all cursor-pointer"
              :class="
                form.mode === opt.key
                  ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary))]/8 shadow-xs'
                  : 'border-[hsl(var(--border))] bg-[hsl(var(--muted))]/25 hover:border-[hsl(var(--primary))]/40'
              "
              @click="form.mode = opt.key"
            >
              <div class="flex items-center gap-2 text-xs font-semibold text-[hsl(var(--foreground))]">
                <component :is="opt.icon" class="h-4 w-4 shrink-0 text-[hsl(var(--primary))]" />
                <span>{{ opt.title }}</span>
              </div>
              <p class="mt-1 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                {{ opt.desc }}
              </p>
            </button>
          </div>
        </div>

        <!-- 豆瓣分类 -->
        <div v-if="form.mode === 'douban'" class="space-y-2 rounded-xl bg-[hsl(var(--muted))]/35 p-3.5">
          <div class="flex items-center justify-between gap-2">
            <div class="text-xs font-semibold text-[hsl(var(--foreground))]">豆瓣海报榜单分类</div>
            <Button size="sm" variant="outline" class="h-7 text-xs" :disabled="refreshingPreview" @click="refreshPreview(true)">
              <RefreshCw class="mr-1.5 h-3 w-3" :class="refreshingPreview ? 'animate-spin' : ''" />
              刷新海报缓存
            </Button>
          </div>
          <div class="flex flex-wrap gap-2">
            <button
              v-for="cat in DOUBAN_CATEGORIES"
              :key="cat.key"
              type="button"
              class="rounded-full border px-3 py-1 text-xs font-medium transition-colors cursor-pointer"
              :class="
                form.douban_category === cat.key
                  ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]'
                  : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
              "
              @click="form.douban_category = cat.key"
            >
              {{ cat.label }}
            </button>
          </div>
          <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
            切换榜单分类后请点击底部「保存登录页外观」立即生效；海报通过站内 <code>/api/media/proxy-image</code> 代理并自动缓存 6 小时。
          </p>
        </div>

        <!-- 自定义图片 URL -->
        <div v-if="form.mode === 'custom_url'" class="space-y-2 rounded-xl bg-[hsl(var(--muted))]/35 p-3.5">
          <div class="text-xs font-semibold text-[hsl(var(--foreground))]">自定义背景图片 URL（每行 1 条，最多 10 张）</div>
          <textarea
            v-model="form.customUrlsText"
            rows="4"
            placeholder="https://example.com/wallpaper-1.jpg&#10;https://example.com/wallpaper-2.webp"
            class="w-full rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-2.5 font-mono text-xs text-[hsl(var(--foreground))] focus:border-[hsl(var(--primary))] focus:outline-none"
          />
          <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
            支持公开 <code>http(s)://</code> 图片直链或站内相对路径（如 <code>/icon-512x512.png</code>）；填写多张时将按轮播间隔自动淡入切换。
          </p>
        </div>

        <!-- 视觉参数微调 -->
        <div v-if="form.mode !== 'solid'" class="grid gap-4 rounded-xl bg-[hsl(var(--muted))]/35 p-3.5 sm:grid-cols-3">
          <div class="space-y-1.5">
            <div class="flex items-center justify-between text-xs">
              <span class="font-medium text-[hsl(var(--foreground))]">背景模糊度</span>
              <span class="font-mono text-[11px] text-[hsl(var(--muted-foreground))]">{{ form.blur_px }} px</span>
            </div>
            <input v-model.number="form.blur_px" type="range" min="0" max="24" step="1" class="w-full accent-[hsl(var(--primary))]" />
          </div>
          <div class="space-y-1.5">
            <div class="flex items-center justify-between text-xs">
              <span class="font-medium text-[hsl(var(--foreground))]">暗色遮罩浓度</span>
              <span class="font-mono text-[11px] text-[hsl(var(--muted-foreground))]">{{ Math.round(form.overlay_opacity * 100) }}%</span>
            </div>
            <input v-model.number="form.overlay_opacity" type="range" min="0.1" max="0.85" step="0.02" class="w-full accent-[hsl(var(--primary))]" />
          </div>
          <div class="space-y-1.5">
            <div class="flex items-center justify-between text-xs">
              <span class="font-medium text-[hsl(var(--foreground))]">自动轮播间隔</span>
              <span class="font-mono text-[11px] text-[hsl(var(--muted-foreground))]">{{ form.rotate_seconds === 0 ? '关闭' : `${form.rotate_seconds}s` }}</span>
            </div>
            <input v-model.number="form.rotate_seconds" type="range" min="0" max="120" step="2" class="w-full accent-[hsl(var(--primary))]" />
          </div>
        </div>

        </div>

        <!-- 实时缩略预览（右侧常驻并排预览） -->
        <div class="space-y-2 xl:col-span-5">
          <div class="flex items-center justify-between">
            <span class="text-xs font-semibold text-[hsl(var(--foreground))]">登录页实时效果预览</span>
            <Button
              v-if="form.mode !== 'solid'"
              size="sm"
              variant="outline"
              class="h-7 text-xs"
              @click="nextPreview"
            >
              换一张预览
              <ChevronRight class="ml-1 h-3.5 w-3.5" />
            </Button>
          </div>
          <div class="relative flex h-64 items-center justify-center overflow-hidden rounded-xl border border-[hsl(var(--border))] bg-gradient-to-br from-slate-900 via-slate-800 to-zinc-900">
            <img
              v-if="activePreviewItem"
              :src="activePreviewItem.url"
              :alt="activePreviewItem.title || '背景预览'"
              class="absolute inset-0 h-full w-full object-cover transition-all duration-300"
              :style="previewImageStyle"
              referrerpolicy="no-referrer"
            />
            <div
              v-if="activePreviewItem"
              class="absolute inset-0"
              :style="{ background: `rgba(12, 15, 22, ${form.overlay_opacity})` }"
            />
            <div class="relative z-10 w-44 rounded-xl border border-white/20 bg-white/88 p-3 text-center shadow-lg backdrop-blur-md dark:bg-slate-900/85">
              <div class="text-xs font-bold text-[hsl(var(--foreground))]">cloudautostrm</div>
              <div class="mt-2 h-5 rounded bg-[hsl(var(--muted))]" />
              <div class="mt-1.5 h-5 rounded bg-[hsl(var(--muted))]" />
              <div class="mt-2 h-5 rounded bg-[hsl(var(--primary))]" />
            </div>
            <div
              v-if="activePreviewItem"
              class="absolute bottom-2 left-2 z-10 rounded-full bg-black/50 px-2.5 py-0.5 text-[10px] text-white/90 backdrop-blur-sm"
            >
              <template v-if="activePreviewItem.title">
                {{ activePreviewItem.source }} · 《{{ activePreviewItem.title }}》
              </template>
              <template v-else>
                {{ activePreviewItem.source }}
              </template>
            </div>
            <div
              v-else-if="form.mode === 'solid'"
              class="absolute bottom-2 left-2 z-10 rounded-full bg-black/40 px-2.5 py-0.5 text-[10px] text-white/85"
            >
              纯色光晕模式（不加载外部背景图）
            </div>
          </div>
          <p v-if="previewNotice && form.mode === 'douban'" class="text-[11px] text-amber-600 dark:text-amber-400">
            {{ previewNotice }}
          </p>
        </div>
        </div>
      </template>

      <template #footer>
        <div class="flex flex-wrap items-center gap-2">
          <Button :disabled="!canWrite || saving || loading" @click="save">
            <Loader2 v-if="saving" class="mr-2 h-4 w-4 animate-spin" />
            <Save v-else class="mr-2 h-4 w-4" />
            保存登录页外观
          </Button>
          <Button variant="outline" :disabled="!canWrite || saving || loading" @click="resetDefaults">
            <RotateCcw class="mr-1.5 h-3.5 w-3.5" />
            恢复默认（豆瓣热门电影）
          </Button>
        </div>
      </template>
    </SettingCard>
  </div>
</template>
