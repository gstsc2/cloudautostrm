<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { Copy, LoaderCircle, Play } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { useToast } from '@/composables/useToast'
import { copyToClipboard } from '@/lib/clipboard'
import {
  fetchCoordinateMappings, fetchCoordinateRecommendation, probeCoordinates,
  type CoordinateMappings, type CoordinateProbeReport, type CoordinateRecommendation,
} from '@/api/coordinateBroker'

const { toast } = useToast()
const targets = ref<CoordinateMappings['targets']>([])
const targetId = ref<number | null>(null)
const sampleSize = ref(5)
const loading = ref(true)
const loadingError = ref(false)
const running = ref(false)
const result = ref<CoordinateProbeReport>()
const recommendation = ref<CoordinateRecommendation>()
const anchorLabel = { verified: '签名有效', invalid: '签名无效', skipped_drive: '路径寻址', missing: '无锚点' }
const verdictLabel = { ok: '正常', warn: '待核对', fail: '异常' }
const mediaLabel = { exists: '已收录', confirmed_not_found: '未收录', transient_error: '查询失败', unknown: '未验证' }
const mappingText = computed(() => recommendation.value?.recommended_strm_path_map
  .map(rule => rule.from_prefix + ' => ' + rule.to_prefix).join('\n') ?? '')
const validCount = computed(() => Number.isInteger(sampleSize.value) && sampleSize.value >= 1 && sampleSize.value <= 20)
let reqSeq = 0
let controller: AbortController | undefined

function cancel() {
  reqSeq++
  controller?.abort()
  controller = undefined
  running.value = false
}

async function loadTargets() {
  cancel()
  const seq = reqSeq
  controller = new AbortController()
  loading.value = true
  loadingError.value = false
  try {
    const data = await fetchCoordinateMappings(controller.signal)
    if (seq !== reqSeq) return
    targets.value = data.targets
    targetId.value = data.targets.find(t => ['emby', 'jellyfin'].includes(t.kind))?.target_id
      ?? data.targets[0]?.target_id ?? null
  } catch {
    if (seq === reqSeq) loadingError.value = true
  } finally {
    if (seq === reqSeq) loading.value = false
  }
}

async function run() {
  if (loading.value || loadingError.value || !validCount.value) return
  cancel()
  const seq = reqSeq
  controller = new AbortController()
  const { signal } = controller
  const id = targetId.value
  running.value = true
  result.value = undefined
  recommendation.value = undefined
  try {
    const data = await probeCoordinates({
      target_id: id,
      sample_size: sampleSize.value,
      strm_rel_paths: [],
      check_media_server: id !== null,
      check_reverse_proxy: true,
    }, signal)
    if (seq !== reqSeq) return
    result.value = data
    if (data.budget_exhausted) toast.info('已达到抽检时限，仅显示已完成的结果')
    if (id !== null && !data.budget_exhausted) {
      const advice = await fetchCoordinateRecommendation(id, signal)
      if (seq === reqSeq) recommendation.value = advice
    }
  } catch {
    if (seq === reqSeq) toast.error(result.value ? '获取推荐映射失败' : '抽检失败，请检查连接和权限')
  } finally {
    if (seq === reqSeq) running.value = false
  }
}

async function copyMapping() {
  const text = mappingText.value
  if (!text) return
  if (await copyToClipboard(text)) {
    toast.success('已复制推荐映射')
  } else {
    toast.error('复制失败，请手动选中映射内容复制')
  }
}

watch([targetId, sampleSize], () => {
  cancel()
  result.value = undefined
  recommendation.value = undefined
})
onMounted(loadTargets)
onBeforeUnmount(cancel)
</script>

<template>
  <div class="mt-4 min-w-0 space-y-4 border-t pt-4 text-sm">
    <p class="text-xs text-muted-foreground">只读检查本地文件、云盘缓存和媒体库收录情况。反向代理仅读取 :8097 状态，不发起播放。</p>
    <p v-if="loading" role="status">正在读取路径配置…</p>
    <div v-else-if="loadingError" role="alert">
      无法读取路径配置。
      <Button size="sm" variant="outline" @click="loadTargets">重试</Button>
    </div>
    <div v-else class="flex flex-wrap items-end gap-3">
      <label class="grid min-w-0 flex-1 gap-1.5">
        <span class="text-xs text-muted-foreground">媒体库目标</span>
        <select
          class="h-9 min-w-0 rounded-md border bg-background px-2"
          :value="targetId" :disabled="!targets.length"
          @change="targetId = Number(($event.target as HTMLSelectElement).value)"
        >
          <option v-if="!targets.length">未配置，仅检查本地和代理</option>
          <option v-for="t in targets" :key="t.target_id" :value="t.target_id">{{ t.name }} · {{ t.kind }}</option>
        </select>
      </label>
      <label class="grid gap-1.5">
        <span class="text-xs text-muted-foreground">样本数（1–20）</span>
        <input v-model.number="sampleSize" type="number" min="1" max="20" step="1" class="h-9 w-24 rounded-md border bg-background px-3" />
      </label>
      <Button type="button" :disabled="running || !validCount" @click="run">
        <LoaderCircle v-if="running" class="mr-2 h-4 w-4 animate-spin" />
        <Play v-else class="mr-2 h-4 w-4" />
        {{ running ? '抽检中…' : '开始抽检' }}
      </Button>
    </div>
    <div v-if="result" class="space-y-2">
      <p role="status" class="text-xs text-muted-foreground">
        <strong v-if="result.budget_exhausted">已达时限，以下为部分结果。 </strong>
        正常 {{ result.summary.ok }} · 待核对 {{ result.summary.warn }} · 异常 {{ result.summary.fail }} · {{ (result.duration_ms / 1000).toFixed(1) }} 秒
      </p>
      <p v-if="!result.items.length && !result.budget_exhausted">未找到可抽检的 STRM 文件，请检查生成目录。</p>
      <div v-if="result.items.length" class="overflow-x-auto rounded-lg border">
        <table class="w-full min-w-[640px] table-fixed text-left text-xs">
          <thead class="bg-muted/50"><tr><th class="p-3">STRM</th><th class="p-3">云盘</th><th class="p-3">媒体服与反向代理</th></tr></thead>
          <tbody>
            <tr v-for="item in result.items" :key="item.strm_rel_path" class="border-t align-top">
              <td class="space-y-1 break-all p-3">
                <span class="font-semibold" :class="{ 'text-destructive': item.verdict === 'fail' }">{{ verdictLabel[item.verdict] }}</span>
                · {{ anchorLabel[item.strm.anchor] }}
                <p>{{ item.strm_rel_path }}</p>
              </td>
              <td class="break-all p-3">
                <template v-if="item.cloud">{{ item.cloud.account_name }} · {{ item.cloud.drive_type }}<p>{{ item.cloud.full_path }}</p></template>
                <span v-else>未能唯一定位</span>
              </td>
              <td class="space-y-1 break-all p-3">
                <span class="inline-block rounded bg-muted px-1.5 py-0.5">:8097 {{ item.reverse_proxy.enabled === null ? '未知' : item.reverse_proxy.enabled ? '已启用' : '未启用' }}</span>
                {{ mediaLabel[item.media.state] }}
                <p>{{ item.media.path || item.media.matched_location || '—' }}</p>
                <p v-for="hint in item.hints" :key="hint" class="text-muted-foreground">{{ hint }}</p>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
    <div v-if="recommendation" class="space-y-2 rounded-lg bg-muted/40 p-3 text-xs">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <span>推荐映射 · {{ recommendation.reason }}</span>
        <Button v-if="mappingText" size="sm" variant="outline" type="button" @click="copyMapping">
          <Copy class="mr-1 h-3.5 w-3.5" />复制
        </Button>
      </div>
      <pre v-if="mappingText" class="whitespace-pre-wrap break-all">{{ mappingText }}</pre>
    </div>
  </div>
</template>
