<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import {
  Bot,
  CheckCircle2,
  ListFilter,
  Loader2,
  PlugZap,
  Save,
  ShieldCheck,
  Trash2,
  XCircle,
} from 'lucide-vue-next'

import { fetchAIConfig, fetchAIModels, testAIConfig, updateAIConfig } from '@/api/monitorOrganize'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { useToast } from '@/composables/useToast'
import { TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { useAuthStore } from '@/stores/auth'
import type { AIConfigItem, AIConfigTestResult } from '@/types/monitorOrganize'

type ProviderPreset = {
  key: string
  label: string
  baseUrl: string
  model: string
  hint: string
}

const PRESETS: ProviderPreset[] = [
  {
    key: 'openai',
    label: 'OpenAI',
    baseUrl: 'https://api.openai.com/v1',
    model: 'gpt-4o-mini',
    hint: '官方 OpenAI 接口，推荐使用 gpt-4o-mini',
  },
  {
    key: 'deepseek',
    label: 'DeepSeek',
    baseUrl: 'https://api.deepseek.com/v1',
    model: 'deepseek-chat',
    hint: '性价比高、中文影视名理解准确',
  },
  {
    key: 'qwen',
    label: '通义千问',
    baseUrl: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
    model: 'qwen-plus',
    hint: '阿里云百炼 OpenAI 兼容端点',
  },
  {
    key: 'zhipu',
    label: '智谱 GLM',
    baseUrl: 'https://open.bigmodel.cn/api/paas/v4',
    model: 'glm-4-flash',
    hint: '智谱开放平台 OpenAI 兼容接口',
  },
  {
    key: 'moonshot',
    label: 'Kimi',
    baseUrl: 'https://api.moonshot.cn/v1',
    model: 'moonshot-v1-8k',
    hint: '月之暗面 OpenAI 兼容接口',
  },
  {
    key: 'siliconflow',
    label: '硅基流动',
    baseUrl: 'https://api.siliconflow.cn/v1',
    model: 'Qwen/Qwen2.5-7B-Instruct',
    hint: '支持多种开源大模型聚合调用',
  },
  {
    key: 'opencode_zen',
    label: 'OpenCode Zen',
    baseUrl: 'https://opencode.ai/zen/v1',
    model: 'kimi-k2.5-free',
    hint: 'OpenCode Zen 按量网关（自动适配 /chat/completions、/responses 与 max_completion_tokens）',
  },
  {
    key: 'opencode_go',
    label: 'OpenCode Go',
    baseUrl: 'https://opencode.ai/zen/go/v1',
    model: 'deepseek-v4-flash',
    hint: 'OpenCode Go 订阅网关（已自动注入稳定 x-opencode-session 会话头并兼容 /chat/completions、/responses 与 /messages）',
  },
  {
    key: 'openrouter',
    label: 'OpenRouter',
    baseUrl: 'https://openrouter.ai/api/v1',
    model: 'google/gemini-2.0-flash-001',
    hint: '海外多模型统一中转网关',
  },
  {
    key: 'ollama',
    label: 'Ollama 本地',
    baseUrl: 'http://127.0.0.1:11434/v1',
    model: 'qwen2.5:7b',
    hint: '本地部署 Ollama，API Key 填任意非空字符（如 ollama）即可',
  },
  {
    key: 'custom',
    label: '自定义网关',
    baseUrl: '',
    model: '',
    hint: '任意 OpenAI 兼容接口（OneAPI / NewAPI / 自建中转等）',
  },
]

const { toast } = useToast()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))

const loading = ref(false)
const saving = ref(false)
const testing = ref(false)
const fetchingModels = ref(false)
const clearingKey = ref(false)

const config = ref<AIConfigItem | null>(null)
const fetchedModels = ref<string[]>([])
const testResult = ref<AIConfigTestResult | null>(null)

const form = reactive({
  enabled: false,
  providerPreset: 'custom',
  baseUrl: 'https://api.openai.com/v1',
  model: 'gpt-4o-mini',
  visionModel: '',
  apiKeyInput: '',
  timeout: 60,
  minConfidence: 0.6,
  maxCandidates: 5,
  extraPrompt: '',
})

const visionBadge = computed(() => {
  const cap = testResult.value?.vision_capable || config.value?.vision_capable || 'unknown'
  if (cap === 'supported') return { text: '支持看图', cls: 'border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300' }
  if (cap === 'unsupported') return { text: '仅文本（不支持看图）', cls: 'border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-300' }
  return { text: '视觉未探测', cls: 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.4)] text-[hsl(var(--muted-foreground))]' }
})

const currentPresetHint = computed(
  () => PRESETS.find((p) => p.key === form.providerPreset)?.hint || '兼容标准 /v1/chat/completions 接口',
)

const statusBadge = computed(() => {
  const c = config.value
  if (!c) return { text: '加载中', variant: 'secondary' as const }
  if (c.available) return { text: '可用', variant: 'default' as const }
  if (c.enabled && !c.has_api_key) return { text: '缺密钥', variant: 'destructive' as const }
  if (c.enabled) return { text: '已启用（缺少必填项）', variant: 'destructive' as const }
  return { text: '未启用', variant: 'outline' as const }
})

const sourceText = computed(() => {
  const src = config.value?.source
  if (src === 'db' || src === 'database') return '数据库（API Key 已静态加密存储）'
  if (src === 'env') return '环境变量（保存后将由数据库配置接管）'
  return '默认值（尚未在 Web 保存）'
})

const apiKeySourceText = computed(() => {
  const src = config.value?.api_key_source
  if (src === 'db' || src === 'database') return `已加密保存（${config.value?.api_key_masked || '****'}）`
  if (src === 'env') return `来自环境变量（${config.value?.api_key_masked || '****'}）`
  return '未配置'
})

function applyFromServer(data: AIConfigItem) {
  config.value = data
  form.enabled = Boolean(data.enabled)
  form.providerPreset = data.provider_preset || 'custom'
  form.baseUrl = data.base_url || 'https://api.openai.com/v1'
  form.model = data.model || 'gpt-4o-mini'
  form.visionModel = data.vision_model || ''
  form.timeout = Number(data.timeout || 60)
  form.minConfidence = Math.round(Number(data.min_confidence ?? 0.6) * 100) / 100
  form.maxCandidates = Number(data.max_candidates || 5)
  form.extraPrompt = data.extra_prompt || ''
}

async function loadConfig() {
  loading.value = true
  try {
    const data = await fetchAIConfig()
    applyFromServer(data)
  } catch (error) {
    toast.error(extractErrorMessage(error, '加载 AI 配置失败'))
  } finally {
    loading.value = false
  }
}

function selectPreset(preset: ProviderPreset) {
  form.providerPreset = preset.key
  if (preset.baseUrl) form.baseUrl = preset.baseUrl
  if (preset.model) form.model = preset.model
  fetchedModels.value = []
  testResult.value = null
}

async function save() {
  if (!form.baseUrl.trim()) {
    toast.error('请填写接口地址（Base URL）')
    return
  }
  if (!form.model.trim()) {
    toast.error('请填写模型名称（Model）')
    return
  }
  saving.value = true
  try {
    const payload = {
      enabled: form.enabled,
      provider_preset: form.providerPreset,
      base_url: form.baseUrl.trim(),
      model: form.model.trim(),
      vision_model: form.visionModel.trim(),
      timeout: Number(form.timeout) || 60,
      min_confidence: Number(form.minConfidence ?? 0.6),
      max_candidates: Number(form.maxCandidates) || 5,
      extra_prompt: form.extraPrompt.trim(),
      ...(form.apiKeyInput.trim() ? { api_key: form.apiKeyInput.trim() } : {}),
    }
    const saved = await updateAIConfig(payload)
    applyFromServer(saved)
    form.apiKeyInput = ''
    toast.success(saved.available ? 'AI 兜底识别配置已保存并生效' : 'AI 配置已保存')
  } catch (error) {
    toast.error(extractErrorMessage(error, '保存 AI 配置失败'))
  } finally {
    saving.value = false
  }
}

async function clearSavedKey() {
  clearingKey.value = true
  try {
    const saved = await updateAIConfig({ clear_api_key: true })
    applyFromServer(saved)
    form.apiKeyInput = ''
    toast.success('已清空数据库中保存的 API Key')
  } catch (error) {
    toast.error(extractErrorMessage(error, '清空 API Key 失败'))
  } finally {
    clearingKey.value = false
  }
}

async function runConnectionTest() {
  testing.value = true
  testResult.value = null
  try {
    const res = await testAIConfig({
      base_url: form.baseUrl.trim() || undefined,
      model: form.model.trim() || undefined,
      vision_model: form.visionModel.trim() || undefined,
      api_key: form.apiKeyInput.trim() || undefined,
      timeout: Number(form.timeout) || 60,
      extra_prompt: form.extraPrompt.trim(),
      probe_vision: true,
    })
    testResult.value = res
    if (res.ok) {
      if (config.value && res.vision_capable) {
        config.value.vision_capable = res.vision_capable
      }
      toast.success(res.message)
    } else {
      // 完整报错已在右侧测试结果卡片内联展示，Toast 仅给简短提示避免双份长文案堆叠
      toast.error('AI 连通性测试失败，请查看右侧详情')
    }
  } catch (error) {
    toast.error(extractErrorMessage(error, 'AI 连通性测试失败'))
  } finally {
    testing.value = false
  }
}

async function loadModelsList() {
  fetchingModels.value = true
  try {
    const res = await fetchAIModels({
      base_url: form.baseUrl.trim() || undefined,
      api_key: form.apiKeyInput.trim() || undefined,
      timeout: 15,
    })
    if (res.ok) {
      fetchedModels.value = res.models
      toast.success(res.message)
    } else {
      toast.info(res.message)
    }
  } catch (error) {
    toast.error(extractErrorMessage(error, '拉取模型列表失败'))
  } finally {
    fetchingModels.value = false
  }
}

onMounted(() => {
  loadConfig()
})
</script>

<template>
  <div class="w-full space-y-5">
    <SettingCard
      title="🤖 AI 兜底识别配置"
      description="当规则解析与 TMDB 搜索置信度不足或无法命中时，自动调用 OpenAI 兼容大模型进行影视名称、季集与 TMDB 候选裁决"
      :icon="Bot"
    >
      <template #actions>
        <div class="flex flex-wrap items-center gap-1.5">
          <span class="inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-medium" :class="visionBadge.cls">
            {{ visionBadge.text }}
          </span>
          <Badge :variant="statusBadge.variant" class="text-[11px]">{{ statusBadge.text }}</Badge>
        </div>
      </template>

      <!-- 状态与配置来源 -->
      <div class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/30 px-3.5 py-2.5 text-xs">
        <div class="flex items-center gap-2 text-[hsl(var(--muted-foreground))]">
          <ShieldCheck class="h-4 w-4 text-[hsl(var(--primary))]" />
          <span>配置来源：<strong class="text-[hsl(var(--foreground))]">{{ sourceText }}</strong></span>
        </div>
        <div class="text-[hsl(var(--muted-foreground))]">
          API Key：<strong class="text-[hsl(var(--foreground))]">{{ apiKeySourceText }}</strong>
        </div>
      </div>

      <!-- 启用总开关 -->
      <div class="flex items-start justify-between gap-4 rounded-lg bg-[hsl(var(--muted))]/40 p-3.5">
        <div class="min-w-0">
          <div class="text-sm font-medium text-[hsl(var(--foreground))]">启用 AI 兜底识别</div>
          <p class="mt-0.5 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
            开启后，监控整理任务（及识别测试）在规则阶与 TMDB 未能确定作品时，会自动请求下方配置的大模型做最后裁决；接口异常时静默降级，不影响既有整理流程。
          </p>
        </div>
        <ToggleSwitch v-model="form.enabled" :disabled="loading" />
      </div>

      <!-- 服务商快捷预设 -->
      <div>
        <div class="mb-1.5 flex items-center justify-between">
          <span class="text-sm font-medium text-[hsl(var(--foreground))]">快捷预设（OpenAI 兼容接口）</span>
          <span class="text-xs text-[hsl(var(--muted-foreground))]">点击自动填充地址与推荐模型</span>
        </div>
        <div class="flex flex-wrap gap-1.5">
          <button
            v-for="preset in PRESETS"
            :key="preset.key"
            type="button"
            class="rounded-md border px-2.5 py-1 text-xs font-medium transition-colors"
            :class="
              form.providerPreset === preset.key
                ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary))]/10 text-[hsl(var(--primary))]'
                : 'border-[hsl(var(--border))] bg-[hsl(var(--background))] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
            "
            @click="selectPreset(preset)"
          >
            {{ preset.label }}
          </button>
        </div>
        <p class="mt-1.5 text-xs text-[hsl(var(--muted-foreground))]">{{ currentPresetHint }}</p>
      </div>

      <!-- 接口与模型（左 7 列）+ 策略参数与附加提示词（右 5 列） -->
      <div class="grid grid-cols-1 items-start gap-5 xl:grid-cols-12">
      <div class="space-y-4 xl:col-span-7">
        <div>
          <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">接口地址（Base URL）</label>
          <Input
            v-model="form.baseUrl"
            placeholder="https://api.openai.com/v1"
            :disabled="loading"
          />
          <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
            填写 OpenAI 兼容根地址（通常以 <code class="rounded bg-[hsl(var(--muted))] px-1">/v1</code> 结尾，无需附带 <code class="rounded bg-[hsl(var(--muted))] px-1">/chat/completions</code>）。
          </p>
        </div>

        <div>
          <div class="mb-1.5 flex items-center justify-between gap-2">
            <label class="text-sm font-medium text-[hsl(var(--foreground))]">API Key</label>
            <button
              v-if="canWrite && (config?.api_key_source === 'db' || config?.api_key_source === 'database')"
              type="button"
              class="inline-flex items-center gap-1 text-xs text-[hsl(var(--destructive))] hover:underline disabled:opacity-50"
              :disabled="clearingKey"
              @click="clearSavedKey"
            >
              <Trash2 class="h-3 w-3" />
              清空已保存 Key
            </button>
          </div>
          <Input
            v-model="form.apiKeyInput"
            type="password"
            autocomplete="new-password"
            :placeholder="config?.has_api_key ? `已保存（${config.api_key_masked}），留空则不修改` : '输入 sk-... API Key'"
            :disabled="loading"
          />
          <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
            保存时使用系统主密钥进行高强度静态加密落库，页面仅展示脱敏掩码。
          </p>
        </div>

        <!-- 模型名称 + 拉取列表 -->
        <div>
          <div class="mb-1.5 flex items-center justify-between gap-2">
            <label class="text-sm font-medium text-[hsl(var(--foreground))]">模型名称（Model）</label>
            <button
              type="button"
              class="inline-flex items-center gap-1 text-xs font-medium text-[hsl(var(--primary))] hover:underline disabled:opacity-50"
              :disabled="fetchingModels || loading"
              @click="loadModelsList"
            >
              <Loader2 v-if="fetchingModels" class="h-3 w-3 animate-spin" />
              <ListFilter v-else class="h-3 w-3" />
              从网关拉取模型列表
            </button>
          </div>
          <Input
            v-model="form.model"
            placeholder="例如：gpt-4o-mini / deepseek-chat / qwen-plus"
            :disabled="loading"
          />
          <div v-if="fetchedModels.length" class="mt-2">
            <select
              class="h-9 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 text-xs text-[hsl(var(--foreground))] focus:outline-none focus:ring-2 focus:ring-[hsl(var(--ring))]"
              :value="form.model"
              @change="form.model = ($event.target as HTMLSelectElement).value"
            >
              <option value="" disabled>从已拉取的 {{ fetchedModels.length }} 个模型中选择...</option>
              <option v-if="form.model && !fetchedModels.includes(form.model)" :value="form.model">
                当前填写：{{ form.model }}
              </option>
              <option v-for="m in fetchedModels" :key="m" :value="m">{{ m }}</option>
            </select>
          </div>
        </div>

        <!-- 视觉模型（可选独立指定，用于「按需 AI 看图识片」） -->
        <div>
          <div class="mb-1.5 flex items-center justify-between gap-2">
            <label class="text-sm font-medium text-[hsl(var(--foreground))]">视觉模型名称（看图识片专用，可选）</label>
            <span class="text-[11px] text-[hsl(var(--muted-foreground))]">留空则复用上方主模型</span>
          </div>
          <Input
            v-model="form.visionModel"
            placeholder="如主模型为 deepseek-chat，可在此单填：gpt-4o-mini / qwen-vl-plus / gemini-2.5-flash"
            :disabled="loading"
          />
          <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
            仅在待确认页面手动点击「AI 看图识片」时调用；点击「测试连通性」会自动探测视觉能力并更新上方徽章。
          </p>
        </div>
      </div>

      <!-- 识别策略参数 + 附加提示词 + 测试结果（右 5 列） -->
      <div class="space-y-4 xl:col-span-5">
      <div class="grid grid-cols-1 gap-3 sm:grid-cols-3">
        <div>
          <label class="mb-1.5 block text-xs font-medium text-[hsl(var(--foreground))]">请求超时（秒）</label>
          <Input v-model.number="form.timeout" type="number" min="5" max="300" step="1" :disabled="loading" />
        </div>
        <div>
          <label class="mb-1.5 block text-xs font-medium text-[hsl(var(--foreground))]">最低采信置信度（0.0~1.0）</label>
          <Input v-model.number="form.minConfidence" type="number" min="0" max="1" step="0.05" :disabled="loading" />
        </div>
        <div>
          <label class="mb-1.5 block text-xs font-medium text-[hsl(var(--foreground))]">最大 TMDB 候选数（1~20）</label>
          <Input v-model.number="form.maxCandidates" type="number" min="1" max="20" step="1" :disabled="loading" />
        </div>
      </div>

      <!-- 附加提示词 -->
      <div>
        <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">附加识别规则提示词（可选）</label>
        <textarea
          v-model="form.extraPrompt"
          rows="5"
          :disabled="loading"
          placeholder="例如：遇到日漫剧场版优先判定为 movie；国内综艺日期期号保持 8 位数字原样输出..."
          class="w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 py-2 text-sm text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground))] focus:outline-none focus:ring-2 focus:ring-[hsl(var(--ring))]"
        />
      </div>

      <!-- 连通性测试结果 -->
      <div
        v-if="testResult"
        class="rounded-lg border p-3.5 text-xs"
        :class="
          testResult.ok
            ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
            : 'border-destructive/40 bg-destructive/10 text-destructive'
        "
      >
        <div class="flex items-center gap-2 font-medium">
          <CheckCircle2 v-if="testResult.ok" class="h-4 w-4 shrink-0" />
          <XCircle v-else class="h-4 w-4 shrink-0" />
          <span>{{ testResult.message }}</span>
        </div>
        <div v-if="testResult.model || testResult.latency_ms" class="mt-1 opacity-80">
          延迟 {{ (testResult.latency_ms / 1000).toFixed(2) }}s · 模型 {{ testResult.model || form.model }}
          <span v-if="testResult.sample"> · 返回 {{ testResult.sample }}</span>
        </div>
        <pre
          v-if="testResult.parsed"
          class="mt-2 max-h-36 overflow-auto rounded bg-black/10 p-2 font-mono text-[11px] dark:bg-black/30"
        >{{ JSON.stringify(testResult.parsed, null, 2) }}</pre>
      </div>
      </div>
      </div>

      <template #footer>
        <div class="flex flex-wrap items-center gap-2">
          <Button :disabled="!canWrite || saving || loading" @click="save">
            <Loader2 v-if="saving" class="mr-2 h-4 w-4 animate-spin" />
            <Save v-else class="mr-2 h-4 w-4" />
            保存 AI 配置
          </Button>
          <Button variant="outline" :disabled="!canWrite || testing || loading" @click="runConnectionTest">
            <Loader2 v-if="testing" class="mr-2 h-4 w-4 animate-spin" />
            <PlugZap v-else class="mr-2 h-4 w-4" />
            测试连通性
          </Button>
        </div>
      </template>
    </SettingCard>
  </div>
</template>
