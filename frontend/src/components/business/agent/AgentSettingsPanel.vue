<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { Bot, CheckCircle2, Loader2, MessageSquare, Save, Send, ShieldAlert, XCircle, Zap } from 'lucide-vue-next'
import {
  fetchAgentSettings,
  fetchWecomAgentConfig,
  testAgentSettings,
  testWecomAgentSend,
  updateAgentSettings,
  updateWecomAgentConfig,
  type AgentProviderPreset,
  type AgentSettings,
  type AgentTestResult,
  type WecomAgentConfig,
} from '@/api/aiAgent'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { useToast } from '@/composables/useToast'
import { TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { useAuthStore } from '@/stores/auth'

const emit = defineEmits<{
  (e: 'saved', cfg: AgentSettings): void
}>()

const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const { toast } = useToast()

const loading = ref(false)
const saving = ref(false)
const testing = ref(false)
const settingsData = ref<AgentSettings | null>(null)
const testResult = ref<AgentTestResult | null>(null)

const savingWecom = ref(false)
const testingWecom = ref(false)
const wecomData = ref<WecomAgentConfig | null>(null)
const wecomForm = reactive({
  enabled: false,
  corp_id: '',
  corp_secret: '',
  agent_id: '',
  token: '',
  encoding_aes_key: '',
  api_origin: 'https://qyapi.weixin.qq.com',
  allowed_users_text: '',
  allow_all_users: false,
  default_touser: '',
  auto_save_links: true,
})

const wecomCallbackUrl = computed(() => {
  const origin = typeof window !== 'undefined' ? window.location.origin : ''
  return `${origin}${wecomData.value?.callback_path || '/api/inbound/wecom'}`
})

function syncWecomForm(d: WecomAgentConfig) {
  wecomData.value = d
  wecomForm.enabled = Boolean(d.enabled)
  wecomForm.corp_id = d.corp_id || ''
  wecomForm.corp_secret = d.has_corp_secret ? '***' : ''
  wecomForm.agent_id = d.agent_id || ''
  wecomForm.token = d.has_token ? '***' : ''
  wecomForm.encoding_aes_key = d.has_encoding_aes_key ? '***' : ''
  wecomForm.api_origin = d.api_origin || 'https://qyapi.weixin.qq.com'
  wecomForm.allowed_users_text = (d.allowed_users || []).join(', ')
  wecomForm.allow_all_users = Boolean(d.allow_all_users)
  wecomForm.default_touser = d.default_touser || ''
  wecomForm.auto_save_links = d.auto_save_links ?? true
}

const form = reactive({
  enabled: true,
  use_shared_ai_config: true,
  provider_preset: 'deepseek',
  base_url: '',
  model: '',
  model_override: '',
  api_key: '',
  timeout: 90,
  temperature: 0.2,
  max_tool_steps: 8,
  auto_execute_medium: false,
  system_prompt_extra: '',
})

function syncForm(data: AgentSettings) {
  settingsData.value = data
  form.enabled = data.enabled
  form.use_shared_ai_config = data.use_shared_ai_config
  form.provider_preset = data.provider_preset || 'custom'
  form.base_url = data.base_url || ''
  form.model = data.model || ''
  form.model_override = data.model_override || ''
  form.api_key = data.has_api_key ? data.api_key_masked || '****' : ''
  form.timeout = data.timeout || 90
  form.temperature = data.temperature ?? 0.2
  form.max_tool_steps = data.max_tool_steps || 8
  form.auto_execute_medium = Boolean(data.auto_execute_medium)
  form.system_prompt_extra = data.system_prompt_extra || ''
}

function applyPreset(preset: AgentProviderPreset) {
  form.provider_preset = preset.id
  if (preset.base_url) form.base_url = preset.base_url
  if (preset.model) form.model = preset.model
}

async function load() {
  loading.value = true
  try {
    const [data, wc] = await Promise.all([
      fetchAgentSettings(),
      fetchWecomAgentConfig().catch(() => null),
    ])
    syncForm(data)
    if (wc) syncWecomForm(wc)
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载智能体配置失败'))
  } finally {
    loading.value = false
  }
}

async function handleSaveWecom() {
  savingWecom.value = true
  try {
    const saved = await updateWecomAgentConfig({
      enabled: wecomForm.enabled,
      corp_id: wecomForm.corp_id.trim(),
      corp_secret: wecomForm.corp_secret.trim(),
      agent_id: wecomForm.agent_id.trim(),
      token: wecomForm.token.trim(),
      encoding_aes_key: wecomForm.encoding_aes_key.trim(),
      api_origin: wecomForm.api_origin.trim() || 'https://qyapi.weixin.qq.com',
      allowed_users: wecomForm.allowed_users_text,
      allow_all_users: wecomForm.allow_all_users,
      default_touser: wecomForm.default_touser.trim(),
      auto_save_links: wecomForm.auto_save_links,
    })
    syncWecomForm(saved)
    toast.success('企业微信智能体回调配置已保存')
  } catch (err) {
    toast.error(extractErrorMessage(err, '保存企业微信配置失败'))
  } finally {
    savingWecom.value = false
  }
}

async function handleTestWecom() {
  testingWecom.value = true
  try {
    const res = await testWecomAgentSend(wecomForm.default_touser.trim() || undefined)
    if (res.ok) toast.success(res.message)
    else toast.error(res.message)
  } catch (err) {
    toast.error(extractErrorMessage(err, '发送企业微信测试消息失败'))
  } finally {
    testingWecom.value = false
  }
}

async function handleSave() {
  saving.value = true
  try {
    const saved = await updateAgentSettings({
      enabled: form.enabled,
      use_shared_ai_config: form.use_shared_ai_config,
      provider_preset: form.provider_preset,
      base_url: form.base_url.trim(),
      model: form.model.trim(),
      model_override: form.model_override.trim(),
      api_key: form.api_key.trim(),
      timeout: Number(form.timeout) || 90,
      temperature: Number(form.temperature),
      max_tool_steps: Number(form.max_tool_steps) || 8,
      auto_execute_medium: form.auto_execute_medium,
      system_prompt_extra: form.system_prompt_extra.trim(),
    })
    syncForm(saved)
    toast.success('AI 智能体配置已保存并立即生效')
    emit('saved', saved)
  } catch (err) {
    toast.error(extractErrorMessage(err, '保存智能体配置失败'))
  } finally {
    saving.value = false
  }
}

async function handleTest() {
  testing.value = true
  testResult.value = null
  try {
    const res = await testAgentSettings({
      use_shared_ai_config: form.use_shared_ai_config,
      base_url: form.base_url.trim(),
      model: form.model.trim(),
      model_override: form.model_override.trim(),
      api_key: form.api_key.trim(),
    })
    testResult.value = res
    if (res.ok) toast.success(res.message)
    else toast.error(res.message)
  } catch (err) {
    toast.error(extractErrorMessage(err, '智能体连通性测试失败'))
  } finally {
    testing.value = false
  }
}

onMounted(() => void load())
</script>

<template>
  <div class="space-y-4 text-sm">
    <div v-if="loading" class="flex items-center gap-2 py-6 text-xs text-[hsl(var(--muted-foreground))]">
      <Loader2 :size="15" class="animate-spin" />
      <span>正在加载智能体配置...</span>
    </div>

    <template v-else>
      <!-- 总开关 -->
      <div class="flex items-center justify-between gap-3 rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.35)] p-3.5">
        <div class="min-w-0">
          <div class="flex items-center gap-1.5 font-medium text-[hsl(var(--foreground))]">
            <Bot :size="15" class="text-[var(--apple-gold)]" />
            <span>启用 AI 智能体助手</span>
          </div>
          <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
            接入大模型 API 后，可通过自然语言自动调用全站 30 项业务工具（刮削、重命名、STRM、搬运、通知与企微配置、排障等）。
          </p>
        </div>
        <ToggleSwitch v-model="form.enabled" :disabled="!canWrite" />
      </div>

      <!-- API 来源选择 -->
      <div class="space-y-3 rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--card)/0.7)] p-3.5">
        <div class="flex items-center justify-between gap-3">
          <div>
            <div class="font-medium text-[hsl(var(--foreground))]">复用「设置 → AI 识别配置」</div>
            <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
              <template v-if="settingsData?.shared_ai_available">
                当前共享网关就绪：{{ settingsData.shared_ai_model }}（{{ settingsData.shared_ai_base_url }}）
              </template>
              <template v-else>
                共享「AI 识别配置」尚未填写，可先去设置页填写，或关闭此开关直接填写独立 API。
              </template>
            </p>
          </div>
          <ToggleSwitch v-model="form.use_shared_ai_config" :disabled="!canWrite" />
        </div>

        <!-- 复用模式下的模型覆写 -->
        <div v-if="form.use_shared_ai_config" class="space-y-1.5 pt-1">
          <label class="text-xs font-medium text-[hsl(var(--foreground))]">
            智能体专用模型覆写（可选，留空沿用共享模型）
          </label>
          <Input
            v-model="form.model_override"
            :disabled="!canWrite"
            placeholder="例如 deepseek-chat / gpt-4o / qwen-plus"
          />
        </div>

        <!-- 独立 API 配置 -->
        <div v-else class="space-y-3 border-t border-[hsl(var(--border)/0.6)] pt-3">
          <div class="space-y-1.5">
            <label class="text-xs font-medium text-[hsl(var(--foreground))]">快速选择厂商预设</label>
            <div class="flex flex-wrap gap-1.5">
              <button
                v-for="p in settingsData?.presets || []"
                :key="p.id"
                type="button"
                class="rounded-lg border px-2.5 py-1 text-xs transition cursor-pointer"
                :class="
                  form.provider_preset === p.id
                    ? 'border-[var(--apple-gold)] bg-[var(--apple-gold-soft)] font-medium text-[var(--apple-gold)]'
                    : 'border-[hsl(var(--border))] bg-[hsl(var(--background)/0.6)] text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'
                "
                @click="applyPreset(p)"
              >
                {{ p.label }}
              </button>
            </div>
          </div>

          <div class="space-y-1.5">
            <label class="text-xs font-medium text-[hsl(var(--foreground))]">API Base URL（OpenAI 兼容）</label>
            <Input
              v-model="form.base_url"
              :disabled="!canWrite"
              placeholder="https://api.deepseek.com/v1"
            />
          </div>

          <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div class="space-y-1.5">
              <label class="text-xs font-medium text-[hsl(var(--foreground))]">模型名称（Model）</label>
              <Input
                v-model="form.model"
                :disabled="!canWrite"
                placeholder="deepseek-chat / gpt-4o"
              />
            </div>
            <div class="space-y-1.5">
              <label class="text-xs font-medium text-[hsl(var(--foreground))]">API Key（Fernet 加密保存）</label>
              <Input
                v-model="form.api_key"
                type="password"
                :disabled="!canWrite"
                placeholder="sk-...（留空或保持掩码不变）"
              />
            </div>
          </div>
        </div>
      </div>

      <!-- 三档安全分级确认策略 -->
      <div class="space-y-3 rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--card)/0.7)] p-3.5">
        <div class="flex items-center gap-1.5 font-medium text-[hsl(var(--foreground))]">
          <ShieldAlert :size="15" class="text-amber-500" />
          <span>三档操作安全确认策略</span>
        </div>
        <div class="grid grid-cols-1 gap-2 text-xs text-[hsl(var(--muted-foreground))]">
          <div class="rounded-lg bg-emerald-500/10 px-2.5 py-1.5 text-emerald-700 dark:text-emerald-300">
            <strong>只读 / 预演（自动执行）</strong>：查询概览、巡检对账、浏览网盘、搜源、重命名/删除 dry-run 预览。
          </div>
          <div class="rounded-lg bg-amber-500/10 px-2.5 py-1.5 text-amber-700 dark:text-amber-300">
            <strong>常规写入（可配自动或确认）</strong>：NFO 刮削、库内重命名应用、同步 STRM、刷缓存、刷 Emby、触发工作流、搬运（不删源）。
          </div>
          <div class="rounded-lg bg-rose-500/10 px-2.5 py-1.5 text-rose-700 dark:text-rose-300">
            <strong>高危操作（强制人工审批）</strong>：删除网盘作品/单集、搬运并删源——始终弹出确认卡片，点「批准执行」才动手。
          </div>
        </div>

        <div class="flex items-center justify-between gap-3 pt-1">
          <div>
            <div class="text-xs font-medium text-[hsl(var(--foreground))]">允许常规写入操作自动执行（免弹窗确认）</div>
            <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
              默认关闭（推荐先体验确认流程）；开启后刮削/重命名/刷库等中危操作将直接执行，高危删除仍强制审批。
            </p>
          </div>
          <ToggleSwitch v-model="form.auto_execute_medium" :disabled="!canWrite" />
        </div>
      </div>

      <!-- 高级参数 -->
      <div class="space-y-3 rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--card)/0.7)] p-3.5">
        <div class="grid grid-cols-2 gap-3">
          <div class="space-y-1">
            <label class="text-xs font-medium text-[hsl(var(--foreground))]">单轮最大工具步数</label>
            <Input v-model.number="form.max_tool_steps" type="number" min="1" max="15" :disabled="!canWrite" />
          </div>
          <div class="space-y-1">
            <label class="text-xs font-medium text-[hsl(var(--foreground))]">采样温度（Temperature）</label>
            <Input v-model.number="form.temperature" type="number" step="0.1" min="0" max="1.5" :disabled="!canWrite" />
          </div>
        </div>
        <div class="space-y-1">
          <label class="text-xs font-medium text-[hsl(var(--foreground))]">附加系统偏好提示（可选）</label>
          <textarea
            v-model="form.system_prompt_extra"
            rows="2"
            :disabled="!canWrite"
            placeholder="例如：默认优先把慢盘作品搬到「电信网盘」；执行整理前先给我看前 10 条命名变化。"
            class="w-full rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-3 py-2 text-xs text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground)/0.7)] focus:border-[var(--apple-gold)] focus:outline-none"
          />
        </div>
      </div>

      <!-- 测试结果 -->
      <div
        v-if="testResult"
        class="flex items-start gap-2 rounded-xl border px-3 py-2.5 text-xs"
        :class="
          testResult.ok
            ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
            : 'border-rose-500/30 bg-rose-500/10 text-rose-700 dark:text-rose-300'
        "
      >
        <CheckCircle2 v-if="testResult.ok" :size="15" class="mt-0.5 shrink-0" />
        <XCircle v-else :size="15" class="mt-0.5 shrink-0" />
        <div class="min-w-0 flex-1 break-words">{{ testResult.message }}</div>
      </div>

      <!-- 底部操作 -->
      <div class="flex flex-wrap items-center justify-end gap-2 pt-1">
        <Button variant="outline" size="sm" :disabled="!canWrite || testing" @click="handleTest">
          <Loader2 v-if="testing" :size="14" class="mr-1.5 animate-spin" />
          <Zap v-else :size="14" class="mr-1.5" />
          测试连通性
        </Button>
        <Button size="sm" :disabled="!canWrite || saving" @click="handleSave">
          <Loader2 v-if="saving" :size="14" class="mr-1.5 animate-spin" />
          <Save v-else :size="14" class="mr-1.5" />
          保存配置
        </Button>
      </div>

      <!-- IM 渠道接入：Telegram & 企业微信调用 AI 智能体 -->
      <div class="space-y-3 rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--card)/0.7)] p-3.5">
        <div class="flex items-center justify-between gap-2">
          <div class="flex items-center gap-1.5 text-xs font-semibold text-[hsl(var(--foreground))]">
            <MessageSquare :size="14" class="text-emerald-500" />
            <span>企业微信自建应用接入 AI 智能体（双向对话与审批）</span>
          </div>
          <ToggleSwitch v-model="wecomForm.enabled" :disabled="!canWrite" />
        </div>
        <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
          Telegram 机器人已自动内置 <code class="font-mono">/ai</code> 与「🤖 AI 智能体」菜单按钮；企业微信可配置下方自建应用「接收消息服务器」回调地址：
          <code class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 font-mono text-[10px] text-[hsl(var(--foreground))]">{{ wecomCallbackUrl }}</code>
          （若已在「通知设置」配置 <code class="font-mono">QYWX_AM</code>，CorpID/Secret/AgentID 会自动继承）。
        </p>

        <div class="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
          <div class="space-y-1">
            <label class="text-[11px] text-[hsl(var(--muted-foreground))]">企业 ID（CorpID）</label>
            <Input v-model="wecomForm.corp_id" placeholder="ww..." :disabled="!canWrite" class="text-xs" />
          </div>
          <div class="space-y-1">
            <label class="text-[11px] text-[hsl(var(--muted-foreground))]">应用 AgentID</label>
            <Input v-model="wecomForm.agent_id" placeholder="如 1000002" :disabled="!canWrite" class="text-xs" />
          </div>
          <div class="space-y-1">
            <label class="text-[11px] text-[hsl(var(--muted-foreground))]">应用 Secret（留空或 *** 不改）</label>
            <Input v-model="wecomForm.corp_secret" type="password" placeholder="自建应用 Secret" :disabled="!canWrite" class="text-xs" />
          </div>
          <div class="space-y-1">
            <label class="text-[11px] text-[hsl(var(--muted-foreground))]">测试/默认接收人 UserID</label>
            <Input v-model="wecomForm.default_touser" placeholder="如 ZhangSan 或 @all" :disabled="!canWrite" class="text-xs" />
          </div>
          <div class="space-y-1">
            <label class="text-[11px] text-[hsl(var(--muted-foreground))]">回调 Token（企微后台「接收消息」生成）</label>
            <Input v-model="wecomForm.token" type="password" placeholder="回调校验 Token" :disabled="!canWrite" class="text-xs" />
          </div>
          <div class="space-y-1">
            <label class="text-[11px] text-[hsl(var(--muted-foreground))]">EncodingAESKey（43 位）</label>
            <Input v-model="wecomForm.encoding_aes_key" type="password" placeholder="43 位加解密密钥" :disabled="!canWrite" class="text-xs" />
          </div>
          <div class="space-y-1">
            <label class="text-[11px] text-[hsl(var(--muted-foreground))]">允许对话的企微 UserID 白名单（留空默认拒绝，建议必填）</label>
            <Input v-model="wecomForm.allowed_users_text" placeholder="逗号分隔，如 user1, user2" :disabled="!canWrite" class="text-xs" />
          </div>
          <div class="space-y-1">
            <label class="text-[11px] text-[hsl(var(--muted-foreground))]">企业微信 API 反代地址（可选）</label>
            <Input v-model="wecomForm.api_origin" placeholder="https://qyapi.weixin.qq.com" :disabled="!canWrite" class="text-xs" />
          </div>
        </div>

        <div class="flex flex-wrap items-center justify-between gap-2 pt-1">
          <div class="flex flex-wrap items-center gap-4">
            <label class="inline-flex items-center gap-2 text-xs text-[hsl(var(--foreground))]">
              <ToggleSwitch v-model="wecomForm.auto_save_links" :disabled="!canWrite" />
              <span>企微直发磁力/网盘链接自动提交离线或转存</span>
            </label>
            <label
              class="inline-flex items-center gap-2 text-xs text-amber-700 dark:text-amber-300"
              title="安全防护：关闭时（默认）白名单为空将拒绝所有企微消息；仅在确认内网/私有企业微信环境时可开启"
            >
              <ToggleSwitch v-model="wecomForm.allow_all_users" :disabled="!canWrite" />
              <span>白名单为空时放行全部成员（不推荐）</span>
            </label>
          </div>
          <div class="flex items-center gap-2">
            <Button variant="outline" size="sm" :disabled="!canWrite || testingWecom" @click="handleTestWecom">
              <Loader2 v-if="testingWecom" :size="14" class="mr-1.5 animate-spin" />
              <Send v-else :size="14" class="mr-1.5" />
              发送测试消息
            </Button>
            <Button size="sm" :disabled="!canWrite || savingWecom" @click="handleSaveWecom">
              <Loader2 v-if="savingWecom" :size="14" class="mr-1.5 animate-spin" />
              <Save v-else :size="14" class="mr-1.5" />
              保存企微配置
            </Button>
          </div>
        </div>
      </div>
    </template>
  </div>
</template>
