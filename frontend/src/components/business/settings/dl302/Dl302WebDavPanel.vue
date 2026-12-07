<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import {
  CheckCircle2,
  Copy,
  FolderLock,
  Globe,
  HardDrive,
  Pencil,
  Plus,
  RefreshCw,
  Save,
  Shield,
  Trash2,
  XCircle,
} from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import {
  createWebDavAccount,
  deleteWebDavAccount,
  fetchWebDavConfig,
  runWebDavSelfTest,
  updateWebDavAccount,
  updateWebDavConfig,
  type WebDavAccountItem,
  type WebDavConfigResponse,
  type WebDavSelfTestResult,
} from '@/api/webdav'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { useToast } from '@/composables/useToast'
import { parseServerDate } from '@/lib/datetime'
import { useDl302Context } from './useDl302State'

const { canWrite } = useDl302Context()
const { toast } = useToast()
const { confirm: confirmDialog } = useConfirmDialog()

function formatTs(raw: string | null | undefined): string {
  const dt = parseServerDate(raw)
  return dt ? dt.toLocaleString('zh-CN', { hour12: false }) : ''
}

function errMsg(err: any, fallback: string): string {
  return err?.response?.data?.message || err?.response?.data?.detail || err?.message || fallback
}

const loading = ref(false)
const savingGlobal = ref(false)
const testing = ref(false)
const configData = ref<WebDavConfigResponse | null>(null)
const selfTestResult = ref<WebDavSelfTestResult | null>(null)
const activeTemplateTab = ref<'lucky' | 'frp'>('lucky')

const globalForm = reactive({
  enabled: false,
  public_base_url: '',
  default_allow_proxy_fallback: false,
  max_auth_failures_per_minute: 12,
})

// Account Editor Modal
const modalOpen = ref(false)
const editingId = ref<string | null>(null)
const savingAccount = ref(false)
const accForm = reactive({
  username: '',
  password: '',
  enabled: true,
  allowed_roots: [] as string[],
  proxy_mode: 'inherit' as 'inherit' | '302_only' | 'allow_proxy',
  note: '',
})

async function loadConfig() {
  loading.value = true
  try {
    const res = await fetchWebDavConfig()
    configData.value = res
    globalForm.enabled = Boolean(res.enabled)
    globalForm.public_base_url = res.public_base_url || ''
    globalForm.default_allow_proxy_fallback = Boolean(res.default_allow_proxy_fallback)
    globalForm.max_auth_failures_per_minute = Number(res.max_auth_failures_per_minute || 12)
  } catch (err) {
    toast.error(errMsg(err, '加载 WebDAV 配置失败'))
  } finally {
    loading.value = false
  }
}

async function handleSaveGlobal() {
  savingGlobal.value = true
  try {
    const res = await updateWebDavConfig({
      enabled: globalForm.enabled,
      public_base_url: globalForm.public_base_url.trim(),
      default_allow_proxy_fallback: globalForm.default_allow_proxy_fallback,
      max_auth_failures_per_minute: Number(globalForm.max_auth_failures_per_minute) || 12,
    })
    configData.value = res
    toast.success('WebDAV 全局配置已保存')
  } catch (err) {
    toast.error(errMsg(err, '保存 WebDAV 配置失败'))
  } finally {
    savingGlobal.value = false
  }
}

function openCreateModal() {
  editingId.value = null
  accForm.username = ''
  accForm.password = ''
  accForm.enabled = true
  accForm.allowed_roots = []
  accForm.proxy_mode = 'inherit'
  accForm.note = ''
  modalOpen.value = true
}

function openEditModal(item: WebDavAccountItem) {
  editingId.value = item.id
  accForm.username = item.username
  accForm.password = ''
  accForm.enabled = item.enabled
  accForm.allowed_roots = [...(item.allowed_roots || [])]
  accForm.proxy_mode =
    item.allow_proxy_fallback === null
      ? 'inherit'
      : item.allow_proxy_fallback
        ? 'allow_proxy'
        : '302_only'
  accForm.note = item.note || ''
  modalOpen.value = true
}

function toggleRoot(rootPath: string) {
  const idx = accForm.allowed_roots.indexOf(rootPath)
  if (idx >= 0) accForm.allowed_roots.splice(idx, 1)
  else accForm.allowed_roots.push(rootPath)
}

async function handleSaveAccount() {
  if (!accForm.username.trim()) {
    toast.error('请输入子账号用户名')
    return
  }
  if (!editingId.value && accForm.password.length < 6) {
    toast.error('新子账号密码至少 6 位')
    return
  }
  savingAccount.value = true
  try {
    const allowProxyVal =
      accForm.proxy_mode === 'inherit' ? null : accForm.proxy_mode === 'allow_proxy'
    if (!editingId.value) {
      await createWebDavAccount({
        username: accForm.username.trim(),
        password: accForm.password,
        enabled: accForm.enabled,
        allowed_roots: accForm.allowed_roots,
        allow_proxy_fallback: allowProxyVal,
        note: accForm.note.trim(),
      })
      toast.success(`已创建只读子账号「${accForm.username.trim()}」`)
    } else {
      await updateWebDavAccount(editingId.value, {
        username: accForm.username.trim(),
        password: accForm.password || undefined,
        enabled: accForm.enabled,
        allowed_roots: accForm.allowed_roots,
        allow_proxy_fallback: allowProxyVal,
        clear_proxy_fallback_override: accForm.proxy_mode === 'inherit',
        note: accForm.note.trim(),
      })
      toast.success(`已更新只读子账号「${accForm.username.trim()}」`)
    }
    modalOpen.value = false
    await loadConfig()
  } catch (err) {
    toast.error(errMsg(err, '保存 WebDAV 子账号失败'))
  } finally {
    savingAccount.value = false
  }
}

async function handleDeleteAccount(item: WebDavAccountItem) {
  const ok = await confirmDialog({
    title: `确认删除 WebDAV 子账号「${item.username}」？`,
    description: '删除后使用该子账号的 Infuse / VidHub / Kodi 客户端将立即失去访问权限。',
    confirmText: '确认删除',
    variant: 'destructive',
  })
  if (!ok) return
  try {
    await deleteWebDavAccount(item.id)
    toast.success(`已删除子账号「${item.username}」`)
    await loadConfig()
  } catch (err) {
    toast.error(errMsg(err, '删除子账号失败'))
  }
}

async function handleSelfTest() {
  testing.value = true
  try {
    selfTestResult.value = await runWebDavSelfTest()
    if (selfTestResult.value.ok) {
      toast.success('WebDAV 自检全部通过')
    } else {
      toast.info('自检完成，请查看下方未就绪检查项')
    }
  } catch (err) {
    toast.error(errMsg(err, '执行自检失败'))
  } finally {
    testing.value = false
  }
}

async function copyText(text: string, label: string) {
  try {
    await navigator.clipboard.writeText(text)
    toast.success(`已复制${label}`)
  } catch {
    toast.error('复制失败，请手动选中复制')
  }
}

onMounted(() => {
  void loadConfig()
})
</script>

<template>
  <div class="space-y-4">
    <!-- 1. 全局开关与外网 FRP 流量保护 -->
    <SettingCard
      title="内置只读 WebDAV（/dav/ · 外网免 Emby 反代直连）"
      description="仅暴露已整理的 STRM 媒体库融合视图（隐藏 .strm 映射真实视频名与缓存体积 + 本地 NFO/海报/字幕直出，扫库 0 次网盘 API 请求），兼容 Infuse / VidHub / SenPlayer / Fileball / AfuseKt / Kodi / PotPlayer / RaiDrive。"
      :icon="Globe"
    >
      <template #actions>
        <div class="flex items-center gap-2">
          <Button variant="outline" size="sm" class="h-8 text-xs" :disabled="loading" @click="loadConfig">
            <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': loading }" />
            刷新
          </Button>
          <Button variant="outline" size="sm" class="h-8 text-xs" :disabled="testing" @click="handleSelfTest">
            <Shield class="mr-1 h-3.5 w-3.5" />
            {{ testing ? '自检中...' : '一键客户端自检' }}
          </Button>
          <Button v-if="canWrite" size="sm" class="h-8 text-xs" :disabled="savingGlobal" @click="handleSaveGlobal">
            <Save class="mr-1 h-3.5 w-3.5" />
            {{ savingGlobal ? '保存中...' : '保存配置' }}
          </Button>
        </div>
      </template>

      <div class="space-y-4">
        <div class="grid gap-3 md:grid-cols-2">
          <div class="flex items-center justify-between gap-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] px-3.5 py-3">
            <div>
              <div class="text-xs font-semibold text-[hsl(var(--foreground))]">启用内置只读 WebDAV 服务（/dav/）</div>
              <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                默认关闭；所有写操作统一 405 拒绝，绝不改动网盘文件
              </p>
            </div>
            <ToggleSwitch v-model="globalForm.enabled" :disabled="!canWrite" />
          </div>

          <div class="flex items-center justify-between gap-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] px-3.5 py-3">
            <div>
              <div class="text-xs font-semibold text-[hsl(var(--foreground))]">默认允许非 302 盘回退流式代理</div>
              <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                FRP 中转强烈建议保持关闭：仅放行真 302 直连（含 CAS 189/139 备源），防云服务器带宽跑爆
              </p>
            </div>
            <ToggleSwitch v-model="globalForm.default_allow_proxy_fallback" :disabled="!canWrite" />
          </div>
        </div>

        <div class="grid gap-3 md:grid-cols-3">
          <div class="space-y-1 md:col-span-2">
            <label class="field-label mb-0">外网访问基址（用于生成 Lucky / FRP 模板与客户端地址）</label>
            <Input
              v-model="globalForm.public_base_url"
              placeholder="例如：https://dav.yourdomain.com"
              :disabled="!canWrite"
            />
          </div>
          <div class="space-y-1">
            <label class="field-label mb-0">单 IP 鉴权失败限流（次/分）</label>
            <Input
              v-model.number="globalForm.max_auth_failures_per_minute"
              type="number"
              min="3"
              max="120"
              :disabled="!canWrite"
            />
          </div>
        </div>

        <!-- 一键自检结果 -->
        <div
          v-if="selfTestResult"
          class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] p-3 space-y-1.5"
        >
          <div class="text-xs font-semibold text-[hsl(var(--foreground))]">
            WebDAV 客户端协议与媒体融合自检结果
          </div>
          <div
            v-for="chk in selfTestResult.checks"
            :key="chk.name"
            class="flex items-start gap-2 text-xs"
          >
            <CheckCircle2 v-if="chk.ok" class="mt-0.5 h-3.5 w-3.5 shrink-0 text-emerald-500" />
            <XCircle v-else class="mt-0.5 h-3.5 w-3.5 shrink-0 text-rose-500" />
            <div>
              <span class="font-medium text-[hsl(var(--foreground))]">{{ chk.name }}：</span>
              <span class="text-[hsl(var(--muted-foreground))]">{{ chk.detail }}</span>
            </div>
          </div>
        </div>
      </div>
    </SettingCard>

    <!-- 2. 多套只读子账号 -->
    <SettingCard
      title="多套只读子账号（按目录隔离 · 独立密码）"
      description="与管理员密码完全隔离，支持按媒体库子目录白名单分配给家人或不同设备，并可单独控制是否允许流式反代回退。"
      :icon="FolderLock"
    >
      <template #actions>
        <Button v-if="canWrite" size="sm" class="h-8 text-xs" @click="openCreateModal">
          <Plus class="mr-1 h-3.5 w-3.5" />
          新建只读子账号
        </Button>
      </template>

      <div v-if="!configData?.accounts?.length" class="py-8 text-center text-xs text-[hsl(var(--muted-foreground))]">
        尚未创建 WebDAV 只读子账号，点击右上角「新建只读子账号」即可为 Infuse / VidHub / Kodi / PotPlayer 分配独立访问凭据。
      </div>

      <div v-else class="space-y-2.5">
        <div
          v-for="acc in configData.accounts"
          :key="acc.id"
          class="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-3.5 py-3"
        >
          <div class="min-w-0 space-y-1">
            <div class="flex flex-wrap items-center gap-2">
              <span class="text-sm font-semibold text-[hsl(var(--foreground))]">{{ acc.username }}</span>
              <span class="pill" :class="acc.enabled ? 'pill--success' : 'pill--muted'">
                {{ acc.enabled ? '已启用' : '已停用' }}
              </span>
              <span
                class="pill"
                :class="acc.effective_allow_proxy_fallback ? 'pill--warning' : 'pill--info'"
              >
                {{ acc.effective_allow_proxy_fallback ? '302 优先 + 允许流式回退' : '仅真 302 直连（护 FRP/上行）' }}
              </span>
            </div>
            <div class="text-xs text-[hsl(var(--muted-foreground))]">
              授权目录：{{ acc.allowed_roots.length ? acc.allowed_roots.join('、') : '全部媒体库目录' }}
              <template v-if="acc.note"> · 备注：{{ acc.note }}</template>
            </div>
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">
              累计请求 {{ acc.request_count }} 次
              <template v-if="acc.last_access_at">
                · 最近访问 {{ formatTs(acc.last_access_at) }}
              </template>
              <template v-if="acc.last_client_ua"> · 客户端：{{ acc.last_client_ua }}</template>
            </div>
          </div>

          <div v-if="canWrite" class="flex items-center gap-1.5">
            <Button variant="outline" size="sm" class="h-8 px-2.5 text-xs" @click="openEditModal(acc)">
              <Pencil class="mr-1 h-3.5 w-3.5" />
              编辑
            </Button>
            <Button
              variant="outline"
              size="sm"
              class="h-8 px-2.5 text-xs text-rose-600 hover:text-rose-700"
              @click="handleDeleteAccount(acc)"
            >
              <Trash2 class="mr-1 h-3.5 w-3.5" />
              删除
            </Button>
          </div>
        </div>
      </div>
    </SettingCard>

    <!-- 3. Lucky 公网反代 / 云服务器 FRP 中转最小权限配置模板 -->
    <SettingCard
      v-if="configData?.templates"
      title="Lucky 公网反代 & 云服务器 FRP 安全中转配置（严禁暴露管理台）"
      description="仅放行 /dav 路径、其余路径默认返回 404，彻底避免将系统后台与网盘凭据暴露至公网。"
      :icon="HardDrive"
    >
      <template #actions>
        <div class="flex items-center gap-1.5">
          <Button
            :variant="activeTemplateTab === 'lucky' ? 'default' : 'outline'"
            size="sm"
            class="h-7 text-xs"
            @click="activeTemplateTab = 'lucky'"
          >
            家里公网 Lucky 反代
          </Button>
          <Button
            :variant="activeTemplateTab === 'frp' ? 'default' : 'outline'"
            size="sm"
            class="h-7 text-xs"
            @click="activeTemplateTab = 'frp'"
          >
            云服务器 FRP + Nginx
          </Button>
          <Button
            variant="outline"
            size="sm"
            class="h-7 text-xs"
            @click="
              copyText(
                activeTemplateTab === 'lucky'
                  ? configData.templates.lucky_template
                  : configData.templates.frp_nginx_template,
                activeTemplateTab === 'lucky' ? 'Lucky 配置说明' : 'FRP + Nginx 模板',
              )
            "
          >
            <Copy class="mr-1 h-3.5 w-3.5" />
            一键复制
          </Button>
        </div>
      </template>

      <pre class="overflow-x-auto rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.45)] p-3.5 font-mono text-[11.5px] leading-relaxed text-[hsl(var(--foreground))]">{{
        activeTemplateTab === 'lucky'
          ? configData.templates.lucky_template
          : configData.templates.frp_nginx_template
      }}</pre>
    </SettingCard>

    <!-- 子账号新增/编辑弹窗（Teleport 至 body 避免被页面吸顶栏遮挡） -->
    <Teleport to="body">
      <div
        v-if="modalOpen"
        class="fixed inset-0 z-[90] flex items-center justify-center bg-black/50 p-4 backdrop-blur-[2px]"
        @click.self="modalOpen = false"
      >
        <div class="modal-surface max-h-[90dvh] w-full max-w-lg overflow-y-auto rounded-[24px] sm:rounded-[28px] p-5 space-y-4">
          <div class="flex items-center justify-between gap-2">
            <div class="text-base font-semibold text-[hsl(var(--foreground))]">
              {{ editingId ? '编辑 WebDAV 只读子账号' : '新建 WebDAV 只读子账号' }}
            </div>
            <button
              type="button"
              class="rounded-full p-1 text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
              aria-label="关闭"
              @click="modalOpen = false"
            >
              ✕
            </button>
          </div>

          <div class="space-y-3">
            <div class="grid gap-3 sm:grid-cols-2">
              <div class="space-y-1">
                <label class="field-label mb-0">用户名</label>
                <Input v-model="accForm.username" placeholder="如 infuse / family" />
              </div>
              <div class="space-y-1">
                <label class="field-label mb-0">{{ editingId ? '重置密码（留空则不变）' : '访问密码（至少 6 位）' }}</label>
                <Input v-model="accForm.password" type="password" placeholder="独立只读密码" />
              </div>
            </div>

            <div class="space-y-1.5">
              <label class="field-label mb-0">授权可见目录（不勾选表示允许访问全部媒体库）</label>
              <div v-if="configData?.available_roots?.length" class="flex flex-wrap gap-1.5">
                <button
                  v-for="rootDir in configData.available_roots"
                  :key="rootDir"
                  type="button"
                  class="rounded-lg border px-2.5 py-1 text-xs transition cursor-pointer"
                  :class="
                    accForm.allowed_roots.includes(rootDir)
                      ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.14)] font-semibold text-[hsl(var(--foreground))]'
                      : 'border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))]'
                  "
                  @click="toggleRoot(rootDir)"
                >
                  {{ rootDir }}
                </button>
              </div>
              <p v-else class="text-[11px] text-[hsl(var(--muted-foreground))]">
                当前媒体库根目录暂无一级子目录，将默认授权全部目录。
              </p>
            </div>

            <div class="space-y-1">
              <label class="field-label mb-0">非 302 盘流式反代回退策略</label>
              <select v-model="accForm.proxy_mode" class="field-input h-9 text-xs">
                <option value="inherit">跟随全局默认（推荐）</option>
                <option value="302_only">仅真 302 直连（拒绝流式代理，保护 FRP/家宽带宽）</option>
                <option value="allow_proxy">302 优先，无 302 时允许 8 MiB 流式反代</option>
              </select>
            </div>

            <div class="space-y-1">
              <label class="field-label mb-0">备注（可选）</label>
              <Input v-model="accForm.note" placeholder="如：客厅 Apple TV Infuse / 手机外网 FRP" />
            </div>

            <div class="flex items-center justify-between rounded-xl border border-[hsl(var(--border)/0.75)] px-3 py-2">
              <span class="text-xs font-medium text-[hsl(var(--foreground))]">启用该子账号</span>
              <ToggleSwitch v-model="accForm.enabled" />
            </div>
          </div>

          <div class="flex justify-end gap-2 pt-2">
            <Button variant="outline" size="sm" @click="modalOpen = false">取消</Button>
            <Button size="sm" :disabled="savingAccount" @click="handleSaveAccount">
              {{ savingAccount ? '保存中...' : '保存子账号' }}
            </Button>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>
