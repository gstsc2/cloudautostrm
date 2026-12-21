<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { AlertCircle, CheckCircle2, Clapperboard, Eye, EyeOff, Loader2, PlugZap, Save } from 'lucide-vue-next'
import { testTMDBConnectivity } from '@/api/tmdb'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Badge } from '@/components/ui/badge'
import { SettingCard } from '@/components/ui/setting-card'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { useToast } from '@/composables/useToast'
import { TASK_WRITE } from '@/constants/permissions'
import { useAuthStore } from '@/stores/auth'
import { useTMDBConfigQuery } from '@/hooks/queries/settings'
import { usePatchTMDBConfigMutation } from '@/hooks/mutations/settings'

const { toast } = useToast()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))

const { data: tmdbData } = useTMDBConfigQuery()
const mutation = usePatchTMDBConfigMutation()

const form = reactive({
  apiKeyInput: '',
  language: 'zh-CN',
  posterLanguage: 'zh-CN',
  enableGuessitFallbackRename: true,
})

const showApiKey = ref(false)
const testing = ref(false)
const testResult = ref<{ ok: boolean; message: string; latencyMs: number } | null>(null)

async function handleTestConnectivity() {
  if (testing.value) return
  const draft = form.apiKeyInput.trim()
  if (!draft && !tmdbData.value?.has_api_key) {
    testResult.value = { ok: false, message: '请先输入 TMDB v3 API Key（32 位字符）', latencyMs: 0 }
    return
  }
  testing.value = true
  testResult.value = null
  try {
    const res = await testTMDBConnectivity(draft ? { api_key: draft } : {})
    testResult.value = {
      ok: Boolean(res.ok),
      message: res.message || (res.ok ? '连接正常' : '连接失败'),
      latencyMs: Number(res.latency_ms || 0),
    }
    if (res.ok) {
      toast.success(`TMDB 连通性测试通过（${res.latency_ms}ms）`)
    } else {
      toast.error(res.message || 'TMDB 连通性测试失败')
    }
  } catch (err: any) {
    const msg = err?.response?.data?.message || err?.message || 'TMDB 连通性测试失败'
    testResult.value = { ok: false, message: msg, latencyMs: 0 }
    toast.error(msg)
  } finally {
    testing.value = false
  }
}

watch(
  tmdbData,
  (d) => {
    if (!d) return
    form.language = d.language || 'zh-CN'
    form.posterLanguage = d.poster_language || 'zh-CN'
    form.enableGuessitFallbackRename = !d.disable_guessit_tmdb_fallback_rename
  },
  { immediate: true },
)

const LANGS = [
  { value: 'zh-CN', label: '中文 (zh-CN)' },
  { value: 'en-US', label: 'English (en-US)' },
  { value: 'ja-JP', label: '日本語 (ja-JP)' },
  { value: 'ko-KR', label: '한국어 (ko-KR)' },
]

function save() {
  if (!canWrite.value || !tmdbData.value) return
  // M-28: 彻底移除模板字段提交（后端 PATCH 按 exclude_unset 保留原模板），绝不覆写自定义模板
  const payload: Parameters<typeof mutation.mutate>[0] = {
    language: form.language.trim() || null,
    poster_language: form.posterLanguage.trim() || null,
    disable_guessit_tmdb_fallback_rename: !form.enableGuessitFallbackRename,
  }
  const apiKey = form.apiKeyInput.trim()
  if (apiKey) payload.api_key = apiKey
  mutation.mutate(payload, {
    onSuccess: () => {
      form.apiKeyInput = ''
      toast.success('TMDB 配置已保存')
    },
    onError: (err: any) => toast.error(err?.response?.data?.message || '保存失败'),
  })
}
</script>

<template>
  <div class="w-full space-y-5">
    <SettingCard title="TMDB 元数据配置" description="用于影视元数据刮削、海报获取与智能兜底重命名" :icon="Clapperboard">
      <template #actions>
        <Badge v-if="tmdbData?.has_api_key" variant="outline" class="text-[10px]">API Key 已设置</Badge>
        <Badge v-else variant="destructive" class="text-[10px]">未设置</Badge>
      </template>

      <div class="grid grid-cols-1 items-start gap-5 xl:grid-cols-12">
        <div class="min-w-0 space-y-4 xl:col-span-7">
          <div data-tour="tmdb-api-key" class="space-y-1.5">
            <label class="block text-sm font-medium text-[hsl(var(--foreground))]">API Key（v3，32 位字符）</label>
            <div class="relative">
              <Input
                v-model="form.apiKeyInput"
                :type="showApiKey ? 'text' : 'password'"
                class="pr-10 font-mono text-xs"
                :placeholder="tmdbData?.has_api_key ? '已设置（留空不修改，直接测试将使用已保存密钥）' : '输入 32 位 TMDB v3 API Key'"
              />
              <button
                type="button"
                class="absolute right-3 top-1/2 -translate-y-1/2 text-[hsl(var(--muted-foreground))] transition-colors hover:text-[hsl(var(--foreground))] cursor-pointer"
                :aria-label="showApiKey ? '隐藏 API Key' : '显示 API Key'"
                @click="showApiKey = !showApiKey"
              >
                <EyeOff v-if="showApiKey" class="h-4 w-4" />
                <Eye v-else class="h-4 w-4" />
              </button>
            </div>
            <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
              格式提示：请填写 TMDB 后台「设置 → API」中的 <strong>v3 API 密钥（32 位字母数字）</strong>，请勿粘贴以 <code>eyJ</code> 开头的超长 v4 读取令牌。
            </p>
            <div class="flex flex-wrap items-center gap-2 pt-0.5">
              <Button
                type="button"
                size="sm"
                variant="outline"
                :disabled="!canWrite || testing || (!form.apiKeyInput.trim() && !tmdbData?.has_api_key)"
                @click="handleTestConnectivity"
              >
                <Loader2 v-if="testing" class="mr-1.5 h-3.5 w-3.5 animate-spin" />
                <PlugZap v-else class="mr-1.5 h-3.5 w-3.5" />
                {{ testing ? '测试中...' : '测试 TMDB 连通性' }}
              </Button>
              <span
                v-if="testResult"
                class="inline-flex items-center gap-1 text-xs font-medium"
                :class="testResult.ok ? 'text-emerald-600 dark:text-emerald-400' : 'text-rose-600 dark:text-rose-400'"
              >
                <CheckCircle2 v-if="testResult.ok" class="h-3.5 w-3.5 shrink-0" />
                <AlertCircle v-else class="h-3.5 w-3.5 shrink-0" />
                <span>{{ testResult.message }}{{ testResult.ok && testResult.latencyMs ? `（${testResult.latencyMs}ms）` : '' }}</span>
              </span>
            </div>
          </div>

          <div class="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <div>
              <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">刮削语言</label>
              <select
                v-model="form.language"
                class="h-10 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-sm text-[hsl(var(--foreground))] focus:outline-none focus:ring-2 focus:ring-[hsl(var(--ring))]"
              >
                <option v-for="l in LANGS" :key="l.value" :value="l.value">{{ l.label }}</option>
              </select>
            </div>
            <div>
              <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">海报语言</label>
              <select
                v-model="form.posterLanguage"
                class="h-10 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-sm text-[hsl(var(--foreground))] focus:outline-none focus:ring-2 focus:ring-[hsl(var(--ring))]"
              >
                <option v-for="l in LANGS" :key="l.value" :value="l.value">{{ l.label }}</option>
              </select>
            </div>
          </div>
        </div>

        <div class="flex min-w-0 items-start justify-between gap-4 rounded-xl bg-[hsl(var(--muted))]/40 p-3.5 xl:col-span-5">
          <div class="min-w-0">
            <div class="text-sm font-medium text-[hsl(var(--foreground))]">启用 TMDB 智能兜底重命名</div>
            <p class="mt-0.5 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
              当追剧任务已关联 TMDB 且未配置自定义正则时生效：常规剧集自动解析季集；<strong>综艺优先按播出日期与期数映射真实季集</strong>，并对上/下/加更/纯享自动附加 Emby 多版本后缀防止同集覆盖。
            </p>
          </div>
          <ToggleSwitch v-model="form.enableGuessitFallbackRename" :disabled="!canWrite" />
        </div>
      </div>

      <template #footer>
        <Button :disabled="!canWrite || !tmdbData || mutation.isPending.value" @click="save">
          <Loader2 v-if="mutation.isPending.value" class="mr-2 h-4 w-4 animate-spin" />
          <Save v-else class="mr-2 h-4 w-4" />
          保存 TMDB 配置
        </Button>
      </template>
    </SettingCard>
  </div>
</template>
