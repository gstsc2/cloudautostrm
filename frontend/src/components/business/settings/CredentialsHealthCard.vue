<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { AlertTriangle, KeyRound, Lock, RefreshCw, RotateCcw, ShieldCheck, Trash2 } from 'lucide-vue-next'
import {
  cleanupUndecryptableCredentials,
  encryptPlaintextCredentials,
  fetchCredentialsHealth,
  rotateCredentialKey,
  type CredentialsHealthResult,
} from '@/api/v218Ops'
import { Button } from '@/components/ui/button'
import { SettingCard } from '@/components/ui/setting-card'
import { useToast } from '@/composables/useToast'
import { formatTime } from '@/lib/monitorOrganize'

const props = defineProps<{
  canWrite?: boolean
}>()

const { toast } = useToast()
const loading = ref(false)
const encryptingPlaintext = ref(false)
const cleaningCorrupted = ref(false)
const rotatingKey = ref<string | null>(null)
const data = ref<CredentialsHealthResult | null>(null)

async function handleCleanupUndecryptable() {
  const count = data.value?.encryption_audit?.corrupted_count ?? 0
  const confirmed = window.confirm(
    `确定安全重置数据库中 ${count} 个无法使用当前主密钥解密的历史异常密文字段吗？\n\n系统会先强制自动创建一份含 secrets.json 的完整备份，再仅重置坏密文字段（绝不影响正常加密凭据与网盘账号），彻底消除后端「凭据解密失败」报错日志。`,
  )
  if (!confirmed) return
  cleaningCorrupted.value = true
  try {
    const res = await cleanupUndecryptableCredentials({ dry_run: false, create_backup: true })
    toast.success(res.message)
    await loadHealth()
  } catch {
    // 统一错误拦截器已提示
  } finally {
    cleaningCorrupted.value = false
  }
}

async function handleEncryptPlaintext() {
  const count = data.value?.encryption_audit?.plaintext_count ?? 0
  const confirmed = window.confirm(
    `确定将数据库中 ${count} 个存量明文凭据字段升级为 Fernet 密文吗？\n\n系统会先强制自动创建一份含 secrets.json 的安全备份，再执行幂等加密，绝不影响现有账号正常使用。`,
  )
  if (!confirmed) return
  encryptingPlaintext.value = true
  try {
    const res = await encryptPlaintextCredentials({ dry_run: false, create_backup: true })
    toast.success(res.message)
    await loadHealth()
  } catch {
    // 统一错误拦截器已提示
  } finally {
    encryptingPlaintext.value = false
  }
}

async function loadHealth() {
  loading.value = true
  try {
    data.value = await fetchCredentialsHealth()
  } catch {
    toast.error('获取凭据健康状态失败')
  } finally {
    loading.value = false
  }
}

async function handleRotate(key: string, label: string) {
  const confirmed = window.confirm(
    `确定轮换「${label}」（${key}）吗？\n\n系统会先强制创建包含 secrets.json 的完整安全备份，备份成功后再执行轮换。` +
      (key === 'jwt_secret_key' ? '\n注意：轮换 jwt_secret_key 后所有在线会话将立即失效并需重新登录。' : ''),
  )
  if (!confirmed) return
  rotatingKey.value = key
  try {
    const res = await rotateCredentialKey(key, true)
    toast.success(res.message)
    await loadHealth()
  } catch {
    // 统一错误拦截器已弹窗
  } finally {
    rotatingKey.value = null
  }
}

onMounted(() => void loadHealth())
</script>

<template>
  <SettingCard
    title="凭据与密钥健康（T8）"
    description="监控各网盘账号 Cookie/Token 年龄与失效告警，以及 secrets.json 四把核心密钥状态（轮换前强制生成含密钥备份）"
    :icon="KeyRound"
  >
    <div class="space-y-5">
      <div class="flex items-center justify-between">
        <div class="flex flex-wrap items-center gap-3 text-xs text-muted-foreground">
          <span>网盘账号：{{ data?.summary?.accounts_total ?? 0 }}</span>
          <span :class="(data?.summary?.accounts_warning ?? 0) > 0 ? 'text-amber-500 font-medium' : 'text-emerald-500'">
            需关注：{{ data?.summary?.accounts_warning ?? 0 }}
          </span>
          <span>核心密钥：{{ data?.summary?.secrets_present ?? 0 }}/{{ data?.summary?.secrets_total ?? 4 }}</span>
        </div>
        <Button size="sm" variant="outline" :disabled="loading" @click="loadHealth">
          <RefreshCw class="mr-1.5 h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
          刷新
        </Button>
      </div>

      <!-- v2.34.0: 数据库凭据静态加密审计与一键加密存量明文 -->
      <div
        v-if="data?.encryption_audit"
        class="rounded-xl border p-3.5 text-xs space-y-2.5"
        :class="
          data.encryption_audit.corrupted_count > 0
            ? 'border-amber-500/40 bg-amber-500/5'
            : data.encryption_audit.plaintext_count > 0
              ? 'border-primary/30 bg-primary/5'
              : 'border-emerald-500/30 bg-emerald-500/5'
        "
      >
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex flex-wrap items-center gap-3">
            <span class="inline-flex items-center gap-1.5 font-semibold text-foreground">
              <Lock class="h-3.5 w-3.5 text-primary" />
              静态加密体检（{{ data.encryption_audit.scanned_tables }} 张表）
            </span>
            <span class="text-emerald-600 dark:text-emerald-400">
              已加密：{{ data.encryption_audit.encrypted_ok }}
            </span>
            <span
              :class="
                data.encryption_audit.plaintext_count > 0
                  ? 'text-amber-600 dark:text-amber-400 font-medium'
                  : 'text-muted-foreground'
              "
            >
              存量明文：{{ data.encryption_audit.plaintext_count }}
            </span>
            <span
              :class="
                data.encryption_audit.corrupted_count > 0
                  ? 'text-destructive font-medium'
                  : 'text-muted-foreground'
              "
            >
              异常密文：{{ data.encryption_audit.corrupted_count }}
            </span>
          </div>
          <Button
            v-if="data.encryption_audit.plaintext_count > 0"
            size="sm"
            :disabled="props.canWrite === false || encryptingPlaintext"
            @click="handleEncryptPlaintext"
          >
            <Lock class="mr-1.5 h-3.5 w-3.5" :class="encryptingPlaintext ? 'animate-pulse' : ''" />
            {{ encryptingPlaintext ? '备份并加密中...' : '一键加密存量明文' }}
          </Button>
          <span
            v-else-if="data.encryption_audit.corrupted_count === 0"
            class="inline-flex items-center gap-1 text-[11px] font-medium text-emerald-600 dark:text-emerald-400"
          >
            <ShieldCheck class="h-3.5 w-3.5" />
            全站凭据均已 Fernet 加密
          </span>
        </div>

        <div
          v-if="data.encryption_audit.corrupted_items.length > 0"
          class="rounded-lg border border-destructive/25 bg-background/70 p-2.5 space-y-2"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="text-[11px] font-medium text-destructive">
              检测到以下历史密文无法使用当前主密钥解密（可一键安全清理重置，或在对应设置页重新保存）：
            </div>
            <Button
              size="sm"
              variant="destructive"
              :disabled="props.canWrite === false || cleaningCorrupted"
              @click="handleCleanupUndecryptable"
            >
              <Trash2 class="mr-1.5 h-3.5 w-3.5" :class="cleaningCorrupted ? 'animate-pulse' : ''" />
              {{ cleaningCorrupted ? '备份并清理中...' : '一键清理异常密文' }}
            </Button>
          </div>
          <ul class="space-y-0.5 font-mono text-[11px] text-muted-foreground">
            <li
              v-for="item in data.encryption_audit.corrupted_items"
              :key="`${item.table}-${item.row_id}-${item.column}`"
            >
              {{ item.table_label }}（{{ item.table }} #{{ item.row_id }} · {{ item.label }}）→ 字段 {{ item.column }}
            </li>
          </ul>
        </div>
      </div>

      <!-- 网盘账号凭据列表 -->
      <div class="space-y-2">
        <div class="text-xs font-semibold text-foreground">网盘账号凭据健康</div>
        <div v-if="data?.accounts?.length" class="overflow-x-auto rounded-xl border border-border/70">
          <table class="w-full text-left text-xs">
            <thead class="bg-muted/40 text-[11px] text-muted-foreground">
              <tr>
                <th class="px-3 py-2">账号</th>
                <th class="px-3 py-2">凭据年龄</th>
                <th class="px-3 py-2">最近验证</th>
                <th class="px-3 py-2">失败次数</th>
                <th class="px-3 py-2">健康提示</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-border/50">
              <tr v-for="acc in data.accounts" :key="acc.id">
                <td class="px-3 py-2">
                  <div class="font-medium">{{ acc.name }}</div>
                  <div class="text-[10px] text-muted-foreground">{{ acc.drive_type }} · {{ acc.runtime_status }}</div>
                </td>
                <td class="px-3 py-2 font-mono text-[11px]">
                  {{ acc.credential_age_days != null ? `${acc.credential_age_days} 天` : '-' }}
                </td>
                <td class="px-3 py-2 text-[11px] text-muted-foreground">
                  {{ acc.last_verified_at ? formatTime(acc.last_verified_at) : '未验证' }}
                </td>
                <td class="px-3 py-2 font-mono text-[11px]">{{ acc.probe_fail_count }}</td>
                <td class="px-3 py-2 text-[11px]">
                  <span
                    class="inline-flex items-center gap-1"
                    :class="
                      acc.expires_hint === '正常'
                        ? 'text-emerald-500'
                        : acc.expires_hint === '账号已停用'
                          ? 'text-muted-foreground'
                          : 'text-amber-500 font-medium'
                    "
                  >
                    <ShieldCheck v-if="acc.expires_hint === '正常'" class="h-3.5 w-3.5" />
                    <AlertTriangle v-else-if="acc.expires_hint !== '账号已停用'" class="h-3.5 w-3.5" />
                    {{ acc.expires_hint }}
                  </span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-else class="rounded-xl border border-dashed border-border px-3 py-4 text-center text-xs text-muted-foreground">
          暂无网盘账号
        </div>
      </div>

      <!-- secrets.json 四密钥 -->
      <div class="space-y-2">
        <div class="text-xs font-semibold text-foreground">系统核心密钥（data/secrets.json）</div>
        <div class="grid gap-2.5 md:grid-cols-2">
          <div
            v-for="sec in data?.secrets || []"
            :key="sec.key"
            class="rounded-xl border border-border/70 bg-card/60 p-3 text-xs space-y-2"
          >
            <div class="flex items-start justify-between gap-2">
              <div class="min-w-0">
                <div class="font-medium text-foreground">{{ sec.label }}</div>
                <div class="font-mono text-[10px] text-muted-foreground">
                  {{ sec.key }} · {{ sec.length }} 字符 · {{ sec.age_days != null ? `${sec.age_days} 天` : '未知年龄' }}
                </div>
              </div>
              <Button
                v-if="sec.rotatable"
                size="sm"
                variant="outline"
                :disabled="props.canWrite === false || rotatingKey === sec.key"
                @click="handleRotate(sec.key, sec.label)"
              >
                <RotateCcw class="mr-1 h-3 w-3" :class="rotatingKey === sec.key ? 'animate-spin' : ''" />
                轮换
              </Button>
              <span
                v-else
                class="inline-flex items-center gap-1 rounded-full bg-muted px-2 py-0.5 text-[10px] text-muted-foreground"
              >
                <Lock class="h-3 w-3" />
                锁定不可轮换
              </span>
            </div>
            <p v-if="sec.warning" class="text-[11px] text-amber-600 dark:text-amber-400">
              {{ sec.warning }}
            </p>
          </div>
        </div>
      </div>
    </div>
  </SettingCard>
</template>
