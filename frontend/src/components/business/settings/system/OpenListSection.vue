<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Badge } from '@/components/ui/badge'
import { SettingCard } from '@/components/ui/setting-card'
import { Save, Loader2, RefreshCw, FolderTree } from 'lucide-vue-next'
import { useToast } from '@/composables/useToast'
import { TASK_WRITE } from '@/constants/permissions'
import { useAuthStore } from '@/stores/auth'
import { useOpenListConfigQuery } from '@/hooks/queries/settings'
import { usePatchOpenListConfigMutation } from '@/hooks/mutations/settings'

const { toast } = useToast()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))

const { data: olData, isLoading, isFetching, refetch } = useOpenListConfigQuery()
const mutation = usePatchOpenListConfigMutation()
const refreshing = ref(false)

const form = reactive({ url: '', tokenInput: '' })

watch(olData, (d) => {
  if (d) form.url = d.url || ''
}, { immediate: true })

async function handleRefresh() {
  if (refreshing.value) return
  refreshing.value = true
  try {
    const res = await refetch()
    if (res.error) toast.error((res.error as any)?.message || '刷新失败')
    else {
      if (res.data) form.url = res.data.url || ''
      toast.success('已刷新 OpenList 配置')
    }
  } finally {
    refreshing.value = false
  }
}

function save() {
  if (!canWrite.value) return
  const payload: any = { url: form.url.trim() || null }
  const token = form.tokenInput.trim()
  if (token) payload.token = token
  mutation.mutate(payload, {
    onSuccess: () => { form.tokenInput = ''; toast.success('OpenList 配置已保存') },
    onError: (err: any) => toast.error(err?.response?.data?.message || '保存失败'),
  })
}
</script>

<template>
  <div class="mx-auto max-w-3xl space-y-6">
    <SettingCard title="🗂️ OpenList 配置" description="配置 OpenList 服务地址和认证信息" :icon="FolderTree">
      <template #actions>
        <Button variant="outline" size="sm" title="刷新 OpenList 配置" :disabled="refreshing || isFetching" @click="handleRefresh">
          <RefreshCw class="h-4 w-4" :class="{ 'animate-spin': refreshing || isFetching }" />
        </Button>
      </template>

      <div v-if="isLoading" class="flex items-center gap-2 text-sm text-[hsl(var(--muted-foreground))]">
        <Loader2 class="h-4 w-4 animate-spin" /> 加载中...
      </div>

      <template v-else>
        <div>
          <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">OpenList URL</label>
          <Input v-model="form.url" placeholder="http://localhost:5245" />
        </div>
        <div>
          <label class="mb-1.5 flex items-center gap-2 text-sm font-medium text-[hsl(var(--foreground))]">
            Token
            <Badge v-if="olData?.has_token" variant="outline" class="text-[10px]">已设置</Badge>
          </label>
          <Input v-model="form.tokenInput" type="password" :placeholder="olData?.has_token ? '已设置（留空不修改）' : '输入 Token'" />
        </div>
      </template>

      <template #footer>
        <Button :disabled="!canWrite || mutation.isPending.value" @click="save">
          <Loader2 v-if="mutation.isPending.value" class="mr-2 h-4 w-4 animate-spin" />
          <Save v-else class="mr-2 h-4 w-4" />
          保存 OpenList 配置
        </Button>
      </template>
    </SettingCard>
  </div>
</template>
