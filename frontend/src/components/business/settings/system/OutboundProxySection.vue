<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { Globe, Loader2, Network, Save, ShieldCheck, Zap } from 'lucide-vue-next'
import {
  fetchOutboundProxy,
  saveOutboundProxy,
  testOutboundProxy,
  type OutboundProxyTestResult,
} from '@/api/opsCenter'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import { useToast } from '@/composables/useToast'
import { TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { useAuthStore } from '@/stores/auth'

const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const { toast } = useToast()

const loading = ref(false)
const saving = ref(false)
const testing = ref(false)
const testResult = ref<OutboundProxyTestResult | null>(null)

const SCOPE_META: Array<{ key: string; label: string; desc: string }> = [
  { key: 'drive_api', label: '网盘 API', desc: '夸克/115/天翼等网盘接口' },
  { key: 'tmdb', label: 'TMDB', desc: '影视元数据与海报搜索' },
  { key: 'ai', label: 'AI 识别', desc: '外部大模型兜底接口' },
  { key: 'notify', label: '通知推送', desc: 'Webhook / Web Push 等通知' },
  { key: 'subreq', label: '订阅与求片', desc: '豆瓣 / MoviePilot / 订阅求片' },
  { key: 'juying', label: '聚影 (jying.top)', desc: '聚影 115 资源搜索与每日签到' },
  { key: 're0', label: 'RE0 / 影巢 (re0.me)', desc: 'RE0 资源搜索与每日签到' },
]

const form = reactive({
  enabled: false,
  url: '',
  username: '',
  password: '',
  scope: ['drive_api', 'tmdb', 'subreq'] as string[],
  no_proxy_text: '',
  timeout_s: 15,
})

function toggleScope(key: string) {
  const idx = form.scope.indexOf(key)
  if (idx >= 0) form.scope.splice(idx, 1)
  else form.scope.push(key)
}

function parseNoProxy(): string[] {
  return form.no_proxy_text
    .split(/[\r\n,]+/)
    .map((s) => s.trim())
    .filter(Boolean)
}

async function loadConfig() {
  loading.value = true
  try {
    const data = await fetchOutboundProxy()
    form.enabled = Boolean(data.enabled)
    form.url = data.url || ''
    form.username = data.username || ''
    form.password = data.has_password ? '***' : ''
    form.scope = Array.isArray(data.scope) ? [...data.scope] : []
    form.no_proxy_text = (data.no_proxy || []).join('\n')
    form.timeout_s = Number(data.timeout_s || 15)
  } catch (err) {
    toast.error(extractErrorMessage(err, '加载出站代理配置失败'))
  } finally {
    loading.value = false
  }
}

async function handleSave() {
  saving.value = true
  try {
    const saved = await saveOutboundProxy({
      enabled: form.enabled,
      url: form.url.trim(),
      username: form.username.trim(),
      password: form.password,
      scope: [...form.scope],
      no_proxy: parseNoProxy(),
      timeout_s: Number(form.timeout_s) || 15,
    })
    form.password = saved.has_password ? '***' : ''
    toast.success('出站代理配置已保存并立即生效')
  } catch (err) {
    toast.error(extractErrorMessage(err, '保存出站代理配置失败'))
  } finally {
    saving.value = false
  }
}

async function handleTest() {
  testing.value = true
  testResult.value = null
  try {
    const res = await testOutboundProxy({
      enabled: form.enabled,
      url: form.url.trim(),
      username: form.username.trim(),
      password: form.password,
      timeout_s: Math.min(Number(form.timeout_s) || 10, 15),
    })
    testResult.value = res
    if (res.ok) toast.success(res.message)
    else toast.error(res.message)
  } catch (err) {
    toast.error(extractErrorMessage(err, '代理连通性测试失败'))
  } finally {
    testing.value = false
  }
}

onMounted(() => void loadConfig())
</script>

<template>
  <div class="space-y-5">
    <SettingCard
      title="出站代理（F-055）"
      description="支持 HTTP / SOCKS5 代理、按业务作用域生效，并自动对内网网段（Emby / AI 网关 / 本机）直连放行"
      :icon="Network"
    >
      <div class="grid grid-cols-1 items-start gap-5 xl:grid-cols-12">
        <div class="space-y-4 xl:col-span-6">
          <div class="flex items-start justify-between gap-4 rounded-xl bg-[hsl(var(--muted)/0.45)] p-3.5">
            <div>
              <div class="text-sm font-medium text-[hsl(var(--foreground))]">启用出站代理</div>
              <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
                仅用于解决外网连通性、地域限制与多账号风控隔离；302 视频流代理转发由自研 /dl2/ 独立处理。
              </p>
            </div>
            <ToggleSwitch v-model="form.enabled" :disabled="!canWrite" />
          </div>

          <div class="grid gap-4 sm:grid-cols-2">
            <div class="sm:col-span-2">
              <label class="mb-1.5 block text-xs font-medium text-[hsl(var(--foreground))]">代理地址（HTTP / SOCKS5 / SOCKS5H）</label>
              <Input
                v-model="form.url"
                placeholder="例如：http://192.168.9.123:7890 或 socks5h://192.168.9.123:7891"
                :disabled="!canWrite"
              />
              <p class="mt-1 text-[11px] text-[hsl(var(--muted-foreground))]">
                填写 <code class="font-mono">socks5://</code> 时系统会自动以 <code class="font-mono">socks5h://</code> 走代理远端 DNS 解析，防止 Telegram / TMDB 遭遇本地 DNS 污染。
              </p>
            </div>
            <div>
              <label class="mb-1.5 block text-xs font-medium text-[hsl(var(--foreground))]">用户名（可选）</label>
              <Input v-model="form.username" placeholder="无认证留空" :disabled="!canWrite" />
            </div>
            <div>
              <label class="mb-1.5 block text-xs font-medium text-[hsl(var(--foreground))]">密码（可选，保存后脱敏为 ***）</label>
              <Input v-model="form.password" type="password" placeholder="保持 *** 不修改原密码" :disabled="!canWrite" />
            </div>
          </div>

          <div class="grid gap-3 sm:grid-cols-2">
            <div>
              <label class="mb-1.5 block text-xs font-medium text-[hsl(var(--foreground))]">请求超时（秒）</label>
              <Input v-model.number="form.timeout_s" type="number" min="2" max="60" :disabled="!canWrite" />
            </div>
            <div class="rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.35)] p-2.5 text-[11px] text-[hsl(var(--muted-foreground))]">
              <div class="flex items-center gap-1 font-medium text-[hsl(var(--foreground))]">
                <ShieldCheck class="h-3.5 w-3.5 text-emerald-500" />
                安全校验
              </div>
              <p class="mt-1">自动拦截云元数据 IP 与 Docker 敏感端口，密码加密落库且日志脱敏。</p>
            </div>
          </div>

          <div
            v-if="testResult"
            class="rounded-xl border p-3 text-xs"
            :class="testResult.ok
              ? 'border-emerald-500/35 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
              : 'border-rose-500/35 bg-rose-500/10 text-rose-700 dark:text-rose-300'"
          >
            <div class="flex flex-wrap items-center gap-2 font-semibold">
              <Globe class="h-3.5 w-3.5" />
              <span>{{ testResult.message }}</span>
              <span v-if="testResult.error_code" class="rounded bg-black/10 px-1.5 py-0.5 font-mono text-[10px]">
                {{ testResult.error_code }}
              </span>
            </div>
          </div>
        </div>

        <div class="space-y-4 xl:col-span-6">
          <div>
            <div class="mb-2 text-xs font-medium text-[hsl(var(--foreground))]">代理作用域（仅勾选的模块走代理）</div>
            <div class="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
              <button
                v-for="item in SCOPE_META"
                :key="item.key"
                type="button"
                class="flex flex-col items-start rounded-xl border p-2.5 text-left transition cursor-pointer"
                :class="form.scope.includes(item.key)
                  ? 'border-[hsl(var(--primary)/0.6)] bg-[hsl(var(--primary)/0.1)] text-[hsl(var(--foreground))]'
                  : 'border-[hsl(var(--border)/0.8)] bg-[hsl(var(--card)/0.5)] text-[hsl(var(--muted-foreground))]'"
                :disabled="!canWrite"
                @click="toggleScope(item.key)"
              >
                <span class="text-xs font-semibold">{{ item.label }}</span>
                <span class="mt-0.5 text-[11px] opacity-80">{{ item.desc }}</span>
              </button>
            </div>
            <p class="mt-2 text-[11px] text-[hsl(var(--muted-foreground))]">
              Telegram 机器人、个人号 MTProto 监控与 Telegram 通知在开启「启用出站代理」后会自动复用此出口（支持下方直连白名单排除自建反代域名）。
            </p>
          </div>

          <div>
            <label class="mb-1.5 block text-xs font-medium text-[hsl(var(--foreground))]">
              直连白名单（NO_PROXY，每行或逗号分隔，自动保护内网 Emby / AI 网关）
            </label>
            <textarea
              v-model="form.no_proxy_text"
              rows="4"
              :disabled="!canWrite"
              class="w-full rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 py-2 font-mono text-xs text-[hsl(var(--foreground))] focus:outline-none focus:ring-2 focus:ring-[hsl(var(--ring))]"
            />
          </div>
        </div>
      </div>

      <template #footer>
        <Button size="sm" :disabled="!canWrite || saving || loading" @click="handleSave">
          <Loader2 v-if="saving" class="mr-1 h-4 w-4 animate-spin" />
          <Save v-else class="mr-1 h-4 w-4" />
          保存代理配置
        </Button>
        <Button size="sm" variant="outline" :disabled="!canWrite || testing" @click="handleTest">
          <Loader2 v-if="testing" class="mr-1 h-4 w-4 animate-spin" />
          <Zap v-else class="mr-1 h-4 w-4" />
          测试出口 IP 与延迟
        </Button>
      </template>
    </SettingCard>
  </div>
</template>
