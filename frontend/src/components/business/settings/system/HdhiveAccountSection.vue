<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { KeyRound, Plus, RefreshCw, Trash2 } from 'lucide-vue-next'
import {
  checkinHDHiveAccount,
  createHDHiveAccount,
  deleteHDHiveAccount,
  fetchHDHiveAccounts,
  type HDHiveAccount,
} from '@/api/extensionsHub'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import { useToast } from '@/composables/useToast'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { formatTime } from '@/lib/monitorOrganize'
import { useAuthStore } from '@/stores/auth'
import Re0CredentialFields from './Re0CredentialFields.vue'

const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const { toast } = useToast()
const { confirm: confirmDialog } = useConfirmDialog()

const loading = ref(false)
const hdhiveAccounts = ref<HDHiveAccount[]>([])
const newHDHive = reactive({
  name: '',
  base_url: 'https://re0.me',
  access_token: '',
  client_id: '',
  auto_unlock_max_points: 50,
  checkin_enabled: true,
  checkin_is_gambler: false,
})

async function loadAccounts() {
  loading.value = true
  try {
    hdhiveAccounts.value = await fetchHDHiveAccounts()
  } catch (error) {
    toast.error(extractErrorMessage(error, '加载 HDHive 账号失败'))
  } finally {
    loading.value = false
  }
}

async function handleCreateHDHive() {
  if (!newHDHive.name.trim()) return toast.error('请填写账号名称')
  try {
    await createHDHiveAccount({
      name: newHDHive.name.trim(),
      base_url: newHDHive.base_url.trim() || 'https://re0.me',
      access_token: newHDHive.access_token.trim() || undefined,
      client_id: newHDHive.client_id.trim() || undefined,
      auto_unlock_max_points: Number(newHDHive.auto_unlock_max_points) || 0,
      checkin_enabled: newHDHive.checkin_enabled,
      checkin_is_gambler: newHDHive.checkin_is_gambler,
    })
    newHDHive.name = ''
    newHDHive.access_token = ''
    newHDHive.client_id = ''
    toast.success('已添加 RE0 / HDHive 账号')
    await loadAccounts()
  } catch (e) {
    toast.error(extractErrorMessage(e, '添加账号失败'))
  }
}

async function handleCheckinHDHive(id: number) {
  try {
    const res = await checkinHDHiveAccount(id)
    toast.success(res.message || '签到完成')
    await loadAccounts()
  } catch (e) {
    toast.error(extractErrorMessage(e, '签到失败'))
  }
}

async function handleDeleteHDHive(acc: { id: number; name: string }) {
  const ok = await confirmDialog({
    title: `确认删除 HDHive 账号「${acc.name}」`,
    description: '删除后该账号的自动签到与资源解锁配置将被清除，且不可撤销。',
    confirmText: '确认删除',
    variant: 'destructive',
  })
  if (!ok) return
  try {
    await deleteHDHiveAccount(acc.id)
    toast.success('已删除账号')
    await loadAccounts()
  } catch (e) {
    toast.error(extractErrorMessage(e, '删除失败'))
  }
}

onMounted(loadAccounts)
</script>

<template>
  <SettingCard
    title="RE0 / 影巢（HDHive）多账号与自动签到"
    description="添加影巢账号，设置自动签到和解锁资源时可用的积分上限。"
    :icon="KeyRound"
  >
    <template #header-extra>
      <Button variant="outline" size="sm" :disabled="loading" @click="loadAccounts">
        <RefreshCw class="mr-1.5 h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
        刷新
      </Button>
    </template>

    <div class="space-y-4">
      <div
        v-if="canWrite"
        class="space-y-3 rounded-xl border border-[hsl(var(--border))] p-3"
      >
        <div class="grid gap-3 text-xs sm:grid-cols-2">
          <label class="flex flex-col gap-1">
            账号名称
            <Input v-model="newHDHive.name" placeholder="填写便于区分的名称" />
          </label>
          <label class="flex flex-col gap-1">
            解锁积分上限
            <Input v-model.number="newHDHive.auto_unlock_max_points" type="number" placeholder="解锁上限" />
          </label>
        </div>
        <Re0CredentialFields
          v-model:token="newHDHive.access_token"
          v-model:next-action="newHDHive.client_id"
          v-model:base-url="newHDHive.base_url"
        />
        <label
          class="flex cursor-pointer items-center gap-1 text-xs text-[hsl(var(--muted-foreground))]"
          title="启用站点的随机高倍率签到玩法（可能获得更高积分或扣分，请按需开启）"
        >
          <input v-model="newHDHive.checkin_is_gambler" type="checkbox" class="rounded" />
          随机高倍率签到（有风险）
        </label>
        <Button size="sm" @click="handleCreateHDHive">
          <Plus class="mr-1 h-3.5 w-3.5" />
          添加账号
        </Button>
      </div>

      <div class="overflow-x-auto rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))]">
        <div v-if="!hdhiveAccounts.length" class="py-10 text-center text-xs text-[hsl(var(--muted-foreground))]">
          暂无 HDHive 账号
        </div>
        <table v-else class="mp-table w-full text-xs">
          <thead class="bg-[hsl(var(--muted))]/60 text-left text-[hsl(var(--muted-foreground))]">
            <tr>
              <th class="px-3 py-2">名称</th>
              <th class="px-3 py-2">积分 / 解锁上限</th>
              <th class="px-3 py-2">上次签到</th>
              <th class="px-3 py-2 text-right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="acc in hdhiveAccounts" :key="acc.id" class="border-t border-[hsl(var(--border))]">
              <td class="px-3 py-2 font-medium">{{ acc.name }}</td>
              <td class="px-3 py-2">{{ acc.points }} / 上限 {{ acc.auto_unlock_max_points }}</td>
              <td class="px-3 py-2">{{ formatTime(acc.last_checkin_at) }} {{ acc.last_checkin_result || '' }}</td>
              <td class="px-3 py-2 text-right">
                <Button variant="ghost" size="sm" @click="handleCheckinHDHive(acc.id)">签到</Button>
                <Button
                  v-if="canWrite"
                  variant="ghost"
                  size="sm"
                  class="text-[hsl(var(--destructive))]"
                  @click="handleDeleteHDHive(acc)"
                >
                  <Trash2 class="h-3.5 w-3.5" />
                </Button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </SettingCard>
</template>
