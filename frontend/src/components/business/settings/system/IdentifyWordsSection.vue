<script setup lang="ts">
import BaseModal from '@/components/ui/BaseModal.vue'
import { computed, nextTick, onMounted, reactive, ref } from 'vue'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import {
  ArrowDown,
  ArrowRight,
  ArrowUp,
  ChevronDown,
  Copy,
  Download,
  Loader2,
  Play,
  Plus,
  RefreshCw,
  Save,
  ScanSearch,
  Search,
  Sparkles,
  Trash2,
  X,
} from 'lucide-vue-next'
import {
  clearLearnedAliases,
  deleteLearnedAlias,
  exportGlobalIdentifyWords,
  fetchGlobalIdentifyWords,
  fetchLearnedAliases,
  fetchTmdbTvEpisodeGroups,
  importGlobalIdentifyWords,
  promoteLearnedAlias,
  testIdentify,
  unblockLearnedAliasKey,
  updateGlobalIdentifyWords,
  updateLearnedAliasesSettings,
} from '@/api/monitorOrganize'
import { searchTMDB } from '@/api/media'
import { confirmSettingsReload, registerSettingsDirtyChecker } from '@/composables/useSettingsDirtyGuard'
import { useToast } from '@/composables/useToast'
import { TASK_WRITE } from '@/constants/permissions'
import { extractErrorMessage } from '@/lib/driveAuth'
import { copyToClipboard } from '@/lib/clipboard'
import {
  exportIdentifyWordsPortable,
  mergeIdentifyRules,
  parseIdentifyWordsImport,
} from './identifyWordsCodec'
import { useAuthStore } from '@/stores/auth'
import type { TMDBBrief } from '@/types/media'
import type {
  GlobalIdentifyWordRule,
  GlobalIdentifyWordRuleType,
  IdentifyTestResult,
  LearnedAliasesSnapshot,
  TmdbEpisodeGroupItem,
} from '@/types/monitorOrganize'

const { toast } = useToast()
const auth = useAuthStore()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))

const loading = ref(false)
const saving = ref(false)
const rules = ref<GlobalIdentifyWordRule[]>([])
const savedSnapshot = ref(JSON.stringify(rules.value))
const activeCategory = ref<'all' | GlobalIdentifyWordRuleType>('all')
const showSyntaxHelp = ref(false)

// 共享词表复制与导入弹窗
const importModalOpen = ref(false)
const importRawText = ref('')
const importMode = ref<'merge' | 'replace'>('merge')
const importing = ref(false)
const copyingShareList = ref(false)

const importPreview = computed(() => parseIdentifyWordsImport(importRawText.value))
const importTypeSummary = computed(() => {
  const counts: Record<GlobalIdentifyWordRuleType, number> = {
    ignore: 0,
    replace: 0,
    regex_replace: 0,
    tmdb_bind: 0,
    ep_offset: 0,
  }
  for (const r of importPreview.value.rules) {
    counts[r.rule_type] = (counts[r.rule_type] || 0) + 1
  }
  const labels: Array<[GlobalIdentifyWordRuleType, string]> = [
    ['ignore', '屏蔽词'],
    ['replace', '片名替换'],
    ['regex_replace', '格式替换'],
    ['tmdb_bind', '直绑 TMDB'],
    ['ep_offset', '集号偏移'],
  ]
  return labels
    .filter(([k]) => counts[k] > 0)
    .map(([k, label]) => `${label} ${counts[k]} 条`)
})

const importMergePreview = computed(() => {
  if (!importPreview.value.rules.length) {
    return { addedCount: 0, duplicateCount: 0 }
  }
  const res = mergeIdentifyRules(rules.value, importPreview.value.rules, importMode.value)
  return { addedCount: res.addedCount, duplicateCount: res.duplicateCount }
})

async function handleCopyShareList() {
  if (copyingShareList.value) return
  copyingShareList.value = true
  try {
    let text = ''
    let exportedCount = 0
    if (!isDirty.value) {
      const res = await exportGlobalIdentifyWords()
      text = String(res?.text || '')
      exportedCount = Number(res?.count ?? res?.items?.length ?? 0)
    } else {
      const local = exportIdentifyWordsPortable(rules.value)
      text = local.text
      exportedCount = local.exportedCount
    }
    if (!text || exportedCount === 0) {
      toast.info('当前暂无可分享的已启用识别词')
      return
    }
    const ok = await copyToClipboard(text)
    if (ok) {
      toast.success(
        isDirty.value
          ? `已复制当前未保存的 ${exportedCount} 条识别词，可直接分享或粘贴到其他设备`
          : `已复制 ${exportedCount} 条识别词，可直接分享或粘贴到其他设备`,
      )
    } else {
      toast.error('当前环境无法自动复制，请检查浏览器剪贴板权限')
    }
  } catch (e: any) {
    toast.error(extractErrorMessage(e, '导出分享词表失败'))
  } finally {
    copyingShareList.value = false
  }
}

function openImportModal() {
  if (!canWrite.value || saving.value || loading.value || importing.value) return
  importRawText.value = ''
  importMode.value = 'merge'
  importModalOpen.value = true
}

function closeImportModal() {
  if (importing.value) return
  importModalOpen.value = false
}

async function handleConfirmImport() {
  if (!canWrite.value || importing.value || saving.value || loading.value) return
  const parsed = importPreview.value
  if (parsed.error) {
    toast.error(parsed.error)
    return
  }
  if (!parsed.rules.length) {
    toast.info(
      importMode.value === 'replace'
        ? '覆盖导入至少需要 1 条有效规则，不会清空现有词表'
        : '请先粘贴至少一条有效的识别词规则',
    )
    return
  }
  importing.value = true
  try {
    const res = await importGlobalIdentifyWords({
      text: importRawText.value,
      mode: importMode.value,
    })
    rules.value = (res.items || []).map((item) => ({
      ...item,
      media_type: item.media_type || 'auto',
      episode_group_id: item.episode_group_id ?? null,
      episode_offset: Number(item.episode_offset || 0),
    }))
    savedSnapshot.value = JSON.stringify(rules.value)
    importModalOpen.value = false
    const skippedCount = Number(res.skipped || 0)
    const skipTip = skippedCount > 0 ? `（已跳过重复或无效 ${skippedCount} 条）` : ''
    toast.success(
      importMode.value === 'replace'
        ? `已覆盖导入 ${Number(res.total || 0)} 条识别词${skipTip}`
        : `已合并导入 ${Number(res.added || 0)} 条新识别词，共 ${Number(res.total || 0)} 条${skipTip}`,
    )
  } catch (e: any) {
    toast.error(extractErrorMessage(e, '导入识别词失败，请检查规则内容后重试'))
  } finally {
    importing.value = false
  }
}

// 内嵌「片名试认」实时沙盒
const sandbox = reactive({
  parent_dir: '厚毁/油期-',
  filename: '11.26上 抢鲜版.mp4',
  use_tmdb: true,
  ai_enabled: false,
})
const testingSandbox = ref(false)
const sandboxResult = ref<IdentifyTestResult | null>(null)

// v3.1.0: AI 自动沉淀本地别名词典（平铺/折叠卡片，零二级横向 Tab）
const learnedCollapsed = ref(false)
const learnedLoading = ref(false)
const learnedBusyId = ref<string | null>(null)
const learnedSearch = ref('')
const learnedData = ref<LearnedAliasesSnapshot>({
  auto_learn_enabled: true,
  total_saved_ai_calls: 0,
  total_items: 0,
  max_items: 1000,
  max_blocked: 200,
  items: [],
  blocked_keys: [],
})

const filteredLearnedItems = computed(() => {
  const q = learnedSearch.value.trim().toLowerCase()
  const items = learnedData.value.items || []
  if (!q) return items
  return items.filter(
    (it) =>
      it.raw_alias.toLowerCase().includes(q) ||
      it.title.toLowerCase().includes(q) ||
      String(it.tmdb_id).includes(q),
  )
})

async function loadLearnedAliases() {
  learnedLoading.value = true
  try {
    learnedData.value = await fetchLearnedAliases()
  } catch (e: any) {
    toast.error(extractErrorMessage(e, '加载自动学习别名词典失败'))
  } finally {
    learnedLoading.value = false
  }
}

async function handleToggleAutoLearn(nextVal: boolean) {
  if (!canWrite.value) return
  try {
    learnedData.value = await updateLearnedAliasesSettings(nextVal)
    toast.success(nextVal ? '已开启 AI 实证自动沉淀别名' : '已暂停 AI 自动沉淀别名')
  } catch (e: any) {
    toast.error(extractErrorMessage(e, '更新自动沉淀开关失败'))
  }
}

async function handlePromoteAlias(aliasId: string) {
  if (!canWrite.value) return
  learnedBusyId.value = aliasId
  try {
    const res = await promoteLearnedAlias(aliasId)
    learnedData.value = res.snapshot
    await loadRules()
    toast.success('已升格为手动直绑 TMDB 规则并立即生效')
  } catch (e: any) {
    toast.error(extractErrorMessage(e, '转为手动规则失败'))
  } finally {
    learnedBusyId.value = null
  }
}

async function handleDeleteAlias(aliasId: string) {
  if (!canWrite.value) return
  learnedBusyId.value = aliasId
  try {
    const res = await deleteLearnedAlias(aliasId, true)
    learnedData.value = res.snapshot
    toast.success('已移除该自动别名，后续不再自动学习此词')
  } catch (e: any) {
    toast.error(extractErrorMessage(e, '删除并禁学失败'))
  } finally {
    learnedBusyId.value = null
  }
}

async function handleUnblockAliasKey(aliasKey: string) {
  if (!canWrite.value) return
  try {
    learnedData.value = await unblockLearnedAliasKey(aliasKey)
    toast.success(`已恢复允许学习「${aliasKey}」`)
  } catch (e: any) {
    toast.error(extractErrorMessage(e, '恢复学习失败'))
  }
}

async function handleClearLearnedAliases() {
  if (!canWrite.value) return
  try {
    learnedData.value = await clearLearnedAliases(false)
    toast.success('已清空全部自动学习记录')
  } catch (e: any) {
    toast.error(extractErrorMessage(e, '清空自动学习记录失败'))
  }
}

const RULE_TYPE_OPTIONS: { value: GlobalIdentifyWordRuleType; label: string; short: string; hint: string }[] = [
  { value: 'ignore', label: '屏蔽词', short: '去广告/干扰词', hint: '删除文件名或目录中的广告、推广、压制组字样（支持正则）' },
  { value: 'replace', label: '片名替换', short: '简称/谐音→正名', hint: '把防和谐谐音（如 厚毁/油期-）或简称替换为标准中文片名' },
  { value: 'regex_replace', label: '正则替换', short: '复杂前缀清洗', hint: '使用正则表达式批量清洗或改写复杂片段' },
  { value: 'tmdb_bind', label: '直绑 TMDB', short: '固定片名→TMDB ID', hint: '命中关键词直接锁定 TMDB ID 与季号，跳过搜索与 AI，0 Token' },
  { value: 'ep_offset', label: '集号偏移', short: '绝对集号±校正', hint: '命中关键词后自动为集号加/减固定偏移量' },
]

function patternFieldMeta(t: GlobalIdentifyWordRuleType): { label: string; placeholder: string } {
  if (t === 'replace') {
    return { label: '原错词 / 谐音（被替换）', placeholder: '例：厚毁/油期- 或 花少6（左边填错词）' }
  }
  if (t === 'regex_replace') {
    return { label: '匹配正则表达式（被替换）', placeholder: '例：【[^】]{1,40}】 或 ^\\[[^\\]]+\\]' }
  }
  if (t === 'ignore') {
    return { label: '待屏蔽的广告 / 干扰词（命中直接删除）', placeholder: '例：无水印、抢鲜版、关注公众号' }
  }
  if (t === 'tmdb_bind') {
    return { label: '命中关键词（目录或文件名包含即锁定 TMDB）', placeholder: '例：厚毁/油期- 或 特殊错配片名' }
  }
  return { label: '命中片名关键词（触发集号偏移）', placeholder: '例：某长篇番剧（同时匹配父目录与文件名）' }
}

// v2.41.3: 内嵌 TMDB 搜片弹窗（直绑 TMDB 规则免手查 ID）
const tmdbPicker = reactive({
  open: false,
  ruleIdx: -1,
  query: '',
  mediaType: 'multi' as 'multi' | 'tv' | 'movie',
  loading: false,
  items: [] as TMDBBrief[],
  searched: false,
})

function openTmdbPicker(idx: number) {
  const r = rules.value[idx]
  tmdbPicker.open = true
  tmdbPicker.ruleIdx = idx
  tmdbPicker.query = String(r?.note || r?.pattern || '').trim()
  tmdbPicker.mediaType = r?.media_type === 'movie' ? 'movie' : r?.media_type === 'tv' ? 'tv' : 'multi'
  tmdbPicker.items = []
  tmdbPicker.searched = false
  if (tmdbPicker.query) {
    void runTmdbPickerSearch()
  }
}

async function runTmdbPickerSearch() {
  const q = tmdbPicker.query.trim()
  if (!q) {
    toast.info('请输入影片或剧集名称')
    return
  }
  tmdbPicker.loading = true
  tmdbPicker.searched = true
  try {
    const res = await searchTMDB({ q, type: tmdbPicker.mediaType, page: 1 })
    tmdbPicker.items = (res.items || []).filter((it) => Boolean(it.id))
  } catch (e) {
    toast.error(extractErrorMessage(e, 'TMDB 搜索失败'))
    tmdbPicker.items = []
  } finally {
    tmdbPicker.loading = false
  }
}

function pickTmdbForRule(item: TMDBBrief) {
  const r = rules.value[tmdbPicker.ruleIdx]
  if (!r || !item.id) return
  r.tmdb_id = Number(item.id)
  if (item.media_type === 'movie' || item.media_type === 'tv') {
    r.media_type = item.media_type
  }
  const title = String(item.name || item.title || '').trim()
  const year = String(item.first_air_date || item.release_date || '').slice(0, 4)
  if (!r.note.trim() && title) {
    r.note = year ? `直绑：${title} (${year})` : `直绑：${title}`
  }
  tmdbPicker.open = false
  toast.success(`已绑定 TMDB #${r.tmdb_id}${title ? `（${title}）` : ''}`)
}

const isDirty = computed(() => JSON.stringify(rules.value) !== savedSnapshot.value)
registerSettingsDirtyChecker(() => isDirty.value, () => {
  rules.value = JSON.parse(savedSnapshot.value)
})

// v3.3.0 WP-2.1: 按 tmdb_id 缓存已加载的 TMDB 剧集组列表
const episodeGroupsByTmdb = reactive<Record<number, TmdbEpisodeGroupItem[]>>({})
const loadingEpisodeGroups = reactive<Record<number, boolean>>({})

async function loadEpisodeGroupsForRule(rule: GlobalIdentifyWordRule) {
  const tid = Number(rule.tmdb_id || 0)
  if (!tid || tid <= 0) {
    toast.info('请先填写或搜索选择有效的 TMDB ID')
    return
  }
  if (loadingEpisodeGroups[tid]) return
  loadingEpisodeGroups[tid] = true
  try {
    const res = await fetchTmdbTvEpisodeGroups(tid)
    episodeGroupsByTmdb[tid] = res.groups || []
    if (!episodeGroupsByTmdb[tid].length) {
      toast.info(`TMDB #${tid} 暂无额外剧集组（继续使用默认标准季即可）`)
    } else {
      toast.success(`已加载 ${episodeGroupsByTmdb[tid].length} 个 TMDB 剧集组`)
    }
  } catch (e) {
    toast.error(extractErrorMessage(e, '加载 TMDB 剧集组失败'))
  } finally {
    loadingEpisodeGroups[tid] = false
  }
}

function countByType(t: 'all' | GlobalIdentifyWordRuleType): number {
  if (t === 'all') return rules.value.length
  return rules.value.filter((r) => r.rule_type === t).length
}

const filteredRuleEntries = computed(() =>
  rules.value
    .map((rule, idx) => ({ rule, idx }))
    .filter((entry) => activeCategory.value === 'all' || entry.rule.rule_type === activeCategory.value),
)

function makeId() {
  return `iw_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`
}

async function loadRules() {
  if (loading.value || saving.value) return
  if (isDirty.value && !(await confirmSettingsReload('识别词', '刷新'))) return
  const beforeRefresh = JSON.stringify(rules.value)
  loading.value = true
  try {
    const res = await fetchGlobalIdentifyWords()
    if (JSON.stringify(rules.value) !== beforeRefresh) {
      toast.info('刷新时识别词有新的修改，已保留你的修改。')
      return
    }
    rules.value = (res.rules || []).map((item) => ({
      id: item.id || makeId(),
      enabled: item.enabled !== false,
      rule_type: item.rule_type || 'replace',
      pattern: item.pattern || '',
      replacement: item.replacement || '',
      tmdb_id: item.tmdb_id ?? null,
      media_type: item.media_type || 'auto',
      season: item.season ?? null,
      episode_group_id: item.episode_group_id ?? null,
      episode_offset: Number(item.episode_offset || 0),
      note: item.note || '',
    }))
    savedSnapshot.value = JSON.stringify(rules.value)
  } catch (e: any) {
    toast.error(extractErrorMessage(e, '加载片名纠正规则失败'))
  } finally {
    loading.value = false
  }
}

function addRule(preset?: Partial<GlobalIdentifyWordRule>) {
  const targetType: GlobalIdentifyWordRuleType =
    preset?.rule_type || (activeCategory.value === 'all' ? 'replace' : activeCategory.value)
  const newId = makeId()
  rules.value.push({
    id: newId,
    enabled: true,
    rule_type: targetType,
    pattern: preset?.pattern || '',
    replacement: preset?.replacement || '',
    tmdb_id: preset?.tmdb_id ?? null,
    media_type: preset?.media_type || 'tv',
    season: preset?.season ?? null,
    episode_group_id: preset?.episode_group_id ?? null,
    episode_offset: preset?.episode_offset ?? 0,
    note: preset?.note || '',
  })
  nextTick(() => {
    const el = document.getElementById(`iw-rule-${newId}`)
    if (el) {
      el.scrollIntoView({ behavior: 'smooth', block: 'center' })
    }
  })
}

function addPreset(type: 'ad_brackets' | 'variety_bind' | 'alias_replace' | 'ep_offset') {
  if (type === 'ad_brackets') {
    activeCategory.value = 'regex_replace'
    addRule({
      rule_type: 'regex_replace',
      pattern: '【[^】]{1,40}】',
      replacement: '',
      note: '屏蔽【无水印】【加群】等中文方括号推广前缀',
    })
  } else if (type === 'variety_bind') {
    activeCategory.value = 'tmdb_bind'
    addRule({
      rule_type: 'tmdb_bind',
      pattern: '厚毁/油期-',
      tmdb_id: null,
      media_type: 'tv',
      season: 1,
      note: '谐音目录直绑 TMDB ID（填入真实 ID 后命中即秒认）',
    })
  } else if (type === 'alias_replace') {
    activeCategory.value = 'replace'
    addRule({
      rule_type: 'replace',
      pattern: '花少6',
      replacement: '花儿与少年 S06',
      note: '将简称替换为标准片名 + 季号',
    })
  } else if (type === 'ep_offset') {
    activeCategory.value = 'ep_offset'
    addRule({
      rule_type: 'ep_offset',
      pattern: '某长篇番剧',
      episode_offset: -12,
      note: '命中后将绝对集号统一减去 12',
    })
  }
}

function removeRule(idx: number) {
  rules.value.splice(idx, 1)
}

function moveRule(idx: number, delta: -1 | 1) {
  const target = idx + delta
  if (target < 0 || target >= rules.value.length) return
  const arr = [...rules.value]
  const [item] = arr.splice(idx, 1)
  arr.splice(target, 0, item)
  rules.value = arr
}

async function handleSave() {
  for (let i = 0; i < rules.value.length; i++) {
    const r = rules.value[i]
    if (!String(r.pattern || '').trim()) {
      toast.error(`第 ${i + 1} 条规则缺少「匹配词/正则」`)
      return
    }
    if (r.rule_type === 'tmdb_bind' && (!r.tmdb_id || Number(r.tmdb_id) <= 0)) {
      toast.error(`第 ${i + 1} 条「直绑 TMDB」规则必须填写大于 0 的 TMDB ID`)
      return
    }
    const isMpv2OffsetRule = r.rule_type === 'ep_offset' && String(r.pattern || '').includes('>>')
    if (r.rule_type === 'ep_offset' && Number(r.episode_offset || 0) === 0 && !isMpv2OffsetRule) {
      toast.error(`第 ${i + 1} 条「集号偏移」规则请填写非 0 整数偏移量`)
      return
    }
  }
  saving.value = true
  try {
    const payload: GlobalIdentifyWordRule[] = rules.value.map((r) => ({
      id: r.id || makeId(),
      enabled: Boolean(r.enabled),
      rule_type: r.rule_type,
      pattern: String(r.pattern || '').trim(),
      replacement: r.rule_type === 'replace' || r.rule_type === 'regex_replace' ? String(r.replacement || '') : '',
      tmdb_id: r.rule_type === 'tmdb_bind' && r.tmdb_id ? Number(r.tmdb_id) : null,
      media_type: r.rule_type === 'tmdb_bind' ? (r.media_type || 'tv') : 'auto',
      season: r.rule_type === 'tmdb_bind' && r.season != null && String(r.season) !== '' ? Number(r.season) : null,
      episode_group_id: r.rule_type === 'tmdb_bind' && r.episode_group_id ? String(r.episode_group_id).trim() : null,
      episode_offset: r.rule_type === 'ep_offset' ? Number(r.episode_offset || 0) : 0,
      note: String(r.note || '').trim(),
    }))
    const res = await updateGlobalIdentifyWords(payload)
    rules.value = (res.rules || []).map((item) => ({
      ...item,
      media_type: item.media_type || 'auto',
      episode_group_id: item.episode_group_id ?? null,
      episode_offset: Number(item.episode_offset || 0),
    }))
    savedSnapshot.value = JSON.stringify(rules.value)
    toast.success(`已保存 ${rules.value.length} 条片名纠正规则（追剧转存与监控整理已同步生效）`)
  } catch (e: any) {
    toast.error(extractErrorMessage(e, '保存失败，请检查正则语法或字段值'))
  } finally {
    saving.value = false
  }
}

async function runSandboxTest() {
  if (!sandbox.filename.trim()) {
    toast.info('请输入测试文件名')
    return
  }
  if (isDirty.value) {
    toast.info('提示：您有未保存的规则修改，建议先点击「保存规则」再试认以验证最新效果')
  }
  testingSandbox.value = true
  try {
    sandboxResult.value = await testIdentify({
      filename: sandbox.filename.trim(),
      parent_dir: sandbox.parent_dir.trim(),
      media_type: 'auto',
      use_tmdb: sandbox.use_tmdb,
      ai_enabled: sandbox.ai_enabled,
    })
  } catch (error) {
    toast.error(extractErrorMessage(error, '片名试认失败'))
  } finally {
    testingSandbox.value = false
  }
}

onMounted(() => {
  void loadRules()
  void loadLearnedAliases()
})
</script>

<template>
  <div class="space-y-4">
    <!-- 顶部操作栏 -->
    <div class="glass-panel p-4 space-y-3">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div class="flex items-center gap-2">
            <Sparkles class="h-4 w-4 text-[hsl(var(--primary))]" />
            <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">全站片名纠正（追剧转存 · 监控整理 · 媒体库修复共享）</h3>
            <Badge variant="outline" class="text-[10px]">共 {{ rules.length }} 条</Badge>
            <span
              v-if="isDirty"
              class="inline-flex items-center gap-1 rounded-full bg-amber-500/15 px-2 py-0.5 text-[10px] font-medium text-amber-600 dark:text-amber-400"
            >
              <span class="h-1.5 w-1.5 rounded-full bg-amber-500" />
              有未保存修改
            </span>
          </div>
          <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
            在匹配 TMDB 之前自动清洗广告词、替换谐音/简称或把目录直绑到指定 TMDB ID，修改后可直接在最下方「片名试认」即时验证效果。
          </p>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            class="h-8 gap-1 text-xs"
            data-testid="copy-identify-words-btn"
            :disabled="loading || copyingShareList || !rules.length"
            @click="handleCopyShareList"
          >
            <Loader2 v-if="copyingShareList" class="h-3.5 w-3.5 animate-spin" />
            <Copy v-else class="h-3.5 w-3.5" />
            复制分享词表
          </Button>
          <Button
            v-if="canWrite"
            variant="outline"
            size="sm"
            class="h-8 gap-1 text-xs"
            data-testid="import-identify-words-btn"
            :disabled="loading || saving || importing"
            @click="openImportModal"
          >
            <Download class="h-3.5 w-3.5" />
            导入共享词表
          </Button>
          <Button variant="outline" size="sm" class="h-8 gap-1 text-xs" :disabled="loading || saving || importing" @click="loadRules">
            <RefreshCw class="h-3.5 w-3.5" :class="loading ? 'animate-spin' : ''" />
            刷新
          </Button>
          <Button size="sm" class="h-8 gap-1 text-xs" :disabled="!canWrite || saving || loading || importing" @click="handleSave">
            <Loader2 v-if="saving" class="h-3.5 w-3.5 animate-spin" />
            <Save v-else class="h-3.5 w-3.5" />
            保存规则
          </Button>
        </div>
      </div>

      <!-- 快捷模板 + 可折叠语法速查 -->
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div v-if="canWrite" class="flex flex-wrap items-center gap-1.5">
          <span class="text-xs text-[hsl(var(--muted-foreground))]">一键新增：</span>
          <Button variant="outline" size="sm" class="h-7 text-xs" @click="addRule({ rule_type: 'ignore' })">
            <Plus class="mr-1 h-3 w-3" /> 屏蔽广告词
          </Button>
          <Button variant="outline" size="sm" class="h-7 text-xs" @click="addPreset('alias_replace')">
            <Plus class="mr-1 h-3 w-3" /> 简称/谐音替换
          </Button>
          <Button variant="outline" size="sm" class="h-7 text-xs" @click="addPreset('ad_brackets')">
            <Plus class="mr-1 h-3 w-3" /> 去【广告】正则
          </Button>
          <Button variant="outline" size="sm" class="h-7 text-xs" @click="addPreset('variety_bind')">
            <Plus class="mr-1 h-3 w-3" /> 目录直绑 TMDB
          </Button>
          <Button variant="outline" size="sm" class="h-7 text-xs" @click="addPreset('ep_offset')">
            <Plus class="mr-1 h-3 w-3" /> 集号偏移
          </Button>
        </div>
        <button
          type="button"
          class="inline-flex items-center gap-1 text-xs text-[hsl(var(--primary))] hover:underline cursor-pointer"
          @click="showSyntaxHelp = !showSyntaxHelp"
        >
          <span>5 种规则怎么选 & 识别顺序速查</span>
          <ChevronDown class="h-3.5 w-3.5 transition-transform" :class="showSyntaxHelp ? 'rotate-180' : ''" />
        </button>
      </div>

      <div
        v-if="showSyntaxHelp"
        class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.3)] p-3.5 text-xs leading-relaxed text-[hsl(var(--muted-foreground))] space-y-2.5"
      >
        <div>
          <strong class="text-[hsl(var(--foreground))]">全站 5 层识别流水线（前层命中即跳过后续，省 AI Token）：</strong>
          ① 既有 <code class="rounded bg-[hsl(var(--muted))] px-1">tvshow.nfo</code> 或 <code class="rounded bg-[hsl(var(--muted))] px-1">{tmdb-12345}</code> 目录硬锁 →
          ② <strong>本页片名纠正规则</strong>（同时作用于父目录与文件名，追剧与整理共享） →
          ③ 智能解析 + 繁简/别名/中文季/跨季折算 + TMDB 90 天缓存 →
          ④ 同目录 ≥2/3 多数投票继承（自动跳过合集/杂盘目录） →
          ⑤ AI 兜底（含中文谐音反推与单轮熔断）。
        </div>
        <div class="overflow-x-auto rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--background)/0.7)]">
          <table class="w-full min-w-[540px] border-collapse text-left text-[11px]">
            <thead>
              <tr class="border-b border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.4)] text-[hsl(var(--foreground))]">
                <th class="px-2.5 py-1.5 font-medium">规则类型</th>
                <th class="px-2.5 py-1.5 font-medium">适用场景</th>
                <th class="px-2.5 py-1.5 font-medium">怎么填（防填反示例）</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-[hsl(var(--border)/0.5)]">
              <tr>
                <td class="px-2.5 py-1.5 font-medium text-[hsl(var(--foreground))]">屏蔽词</td>
                <td class="px-2.5 py-1.5">去广告、水印、压制组字样</td>
                <td class="px-2.5 py-1.5">填要删掉的词：<code class="rounded bg-[hsl(var(--muted))] px-1">抢鲜版</code> / <code class="rounded bg-[hsl(var(--muted))] px-1">无水印</code></td>
              </tr>
              <tr>
                <td class="px-2.5 py-1.5 font-medium text-[hsl(var(--foreground))]">片名替换</td>
                <td class="px-2.5 py-1.5">谐音防和谐目录、俗称简称</td>
                <td class="px-2.5 py-1.5">左栏填错词 <code class="rounded bg-[hsl(var(--muted))] px-1">QYN第二季</code> → 右栏填正名 <code class="rounded bg-[hsl(var(--muted))] px-1">庆余年</code></td>
              </tr>
              <tr>
                <td class="px-2.5 py-1.5 font-medium text-[hsl(var(--foreground))]">正则替换</td>
                <td class="px-2.5 py-1.5">批量清【推广】、[压制组] 前缀</td>
                <td class="px-2.5 py-1.5">左栏 <code class="rounded bg-[hsl(var(--muted))] px-1">【[^】]{1,40}】</code> → 右栏留空即删除</td>
              </tr>
              <tr>
                <td class="px-2.5 py-1.5 font-medium text-[hsl(var(--foreground))]">直绑 TMDB</td>
                <td class="px-2.5 py-1.5">同名撞车、顽固错配、谐音秒认</td>
                <td class="px-2.5 py-1.5">填关键词 + 点「搜片」回填 TMDB ID（可选锁季号），0 Token 秒命中</td>
              </tr>
              <tr>
                <td class="px-2.5 py-1.5 font-medium text-[hsl(var(--foreground))]">集号偏移</td>
                <td class="px-2.5 py-1.5">长篇番剧绝对集号跨季校正</td>
                <td class="px-2.5 py-1.5">填片名关键词 + 偏移量如 <code class="rounded bg-[hsl(var(--muted))] px-1">-12</code>（把第 13 集折算为 S02E01）</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- Master-Detail 两栏规则管理器（手机端顶部横向胶囊防遮挡，桌面端左侧分组） -->
    <div class="grid grid-cols-1 gap-4 lg:grid-cols-12">
      <!-- 分类切换 + 计数 -->
      <aside class="glass-panel lg:col-span-3 self-start p-2.5 flex gap-1.5 overflow-x-auto lg:flex-col lg:overflow-visible">
        <div class="hidden px-2 pb-1 text-[11px] font-semibold tracking-wide text-[hsl(var(--muted-foreground))] lg:block">
          规则分类
        </div>
        <button
          type="button"
          class="flex shrink-0 items-center justify-between gap-2 rounded-xl border px-3 py-2 text-left text-xs transition cursor-pointer lg:w-full lg:py-2.5"
          :class="
            activeCategory === 'all'
              ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.1)] font-semibold text-[hsl(var(--foreground))] shadow-xs'
              : 'border-[hsl(var(--border)/0.75)] bg-[hsl(var(--background)/0.7)] text-[hsl(var(--muted-foreground))] hover:border-[hsl(var(--primary)/0.45)] hover:bg-[hsl(var(--accent)/0.55)] hover:text-[hsl(var(--foreground))]'
          "
          @click="activeCategory = 'all'"
        >
          <span class="whitespace-nowrap">全部</span>
          <Badge variant="outline" class="text-[10px]">{{ countByType('all') }}</Badge>
        </button>

        <button
          v-for="opt in RULE_TYPE_OPTIONS"
          :key="opt.value"
          type="button"
          class="flex shrink-0 items-center justify-between gap-2 rounded-xl border px-3 py-2 text-left text-xs transition cursor-pointer lg:w-full lg:py-2.5"
          :class="
            activeCategory === opt.value
              ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.1)] text-[hsl(var(--foreground))] shadow-xs'
              : 'border-[hsl(var(--border)/0.75)] bg-[hsl(var(--background)/0.7)] text-[hsl(var(--muted-foreground))] hover:border-[hsl(var(--primary)/0.45)] hover:bg-[hsl(var(--accent)/0.55)] hover:text-[hsl(var(--foreground))]'
          "
          @click="activeCategory = opt.value"
        >
          <div class="min-w-0">
            <div class="whitespace-nowrap font-medium">{{ opt.label }}</div>
            <div class="hidden truncate text-[10px] opacity-75 lg:block">{{ opt.short }}</div>
          </div>
          <Badge variant="outline" class="shrink-0 text-[10px]">{{ countByType(opt.value) }}</Badge>
        </button>
      </aside>

      <!-- 右栏：当前分类规则卡片 -->
      <section class="lg:col-span-9 space-y-2.5">
        <div
          v-if="loading && !rules.length"
          class="glass-panel flex items-center justify-center py-12 text-xs text-[hsl(var(--muted-foreground))]"
        >
          <Loader2 class="mr-2 h-4 w-4 animate-spin" />
          加载片名纠正规则中...
        </div>

        <div
          v-else-if="!filteredRuleEntries.length"
          class="glass-panel flex flex-col items-center justify-center gap-2 py-10 text-center"
        >
          <p class="text-sm font-medium text-[hsl(var(--foreground))]">
            {{ activeCategory === 'all' ? '还没有配置片名纠正规则' : '当前分类暂无规则' }}
          </p>
          <p class="max-w-md text-xs text-[hsl(var(--muted-foreground))]">
            遇到防和谐谐音目录（如「QYN第二季」）、综艺简称、固定错配或番剧绝对集号偏移时，添加一条规则全站自动生效。
          </p>
          <Button size="sm" class="mt-1 h-8 gap-1 text-xs" @click="addRule()">
            <Plus class="h-3.5 w-3.5" />
            在此分类新增规则
          </Button>
        </div>

        <template v-else>
          <div
            v-for="{ rule, idx } in filteredRuleEntries"
            :id="`iw-rule-${rule.id}`"
            :key="rule.id"
            class="glass-panel p-3.5 space-y-2.5 transition-opacity"
            :class="rule.enabled ? '' : 'opacity-60'"
          >
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex items-center gap-2">
                <label class="inline-flex items-center gap-1.5 text-xs text-[hsl(var(--muted-foreground))] cursor-pointer">
                  <input v-model="rule.enabled" type="checkbox" class="h-3.5 w-3.5 rounded border-[hsl(var(--border))]" />
                  <span>#{{ idx + 1 }}</span>
                </label>

                <select
                  v-model="rule.rule_type"
                  class="h-8 rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))] focus:outline-none focus:ring-1 focus:ring-[hsl(var(--ring))]"
                >
                  <option v-for="opt in RULE_TYPE_OPTIONS" :key="opt.value" :value="opt.value">
                    {{ opt.label }}
                  </option>
                </select>
              </div>

              <div class="flex items-center gap-1">
                <button
                  type="button"
                  class="icon-action h-7 w-7"
                  title="上移"
                  :disabled="idx === 0"
                  @click="moveRule(idx, -1)"
                >
                  <ArrowUp class="h-3.5 w-3.5" />
                </button>
                <button
                  type="button"
                  class="icon-action h-7 w-7"
                  title="下移"
                  :disabled="idx === rules.length - 1"
                  @click="moveRule(idx, 1)"
                >
                  <ArrowDown class="h-3.5 w-3.5" />
                </button>
                <button
                  type="button"
                  class="icon-action h-7 w-7 text-red-500 hover:bg-red-500/10"
                  title="删除规则"
                  @click="removeRule(idx)"
                >
                  <Trash2 class="h-3.5 w-3.5" />
                </button>
              </div>
            </div>

            <!-- v2.41.3: 明确双栏中文小标题 + 箭头流向 + 防填反提醒 -->
            <div v-if="rule.rule_type === 'replace' || rule.rule_type === 'regex_replace'" class="space-y-2">
              <div class="grid grid-cols-1 gap-2 sm:grid-cols-12 sm:items-end">
                <div class="sm:col-span-5 space-y-1">
                  <label class="block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
                    {{ patternFieldMeta(rule.rule_type).label }}
                  </label>
                  <Input
                    v-model="rule.pattern"
                    class="h-8 text-xs font-mono"
                    :placeholder="patternFieldMeta(rule.rule_type).placeholder"
                  />
                </div>
                <div class="hidden sm:col-span-1 sm:flex sm:h-8 sm:items-center sm:justify-center text-[hsl(var(--muted-foreground))]">
                  <ArrowRight class="h-4 w-4" />
                </div>
                <div class="sm:col-span-6 space-y-1">
                  <label class="block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
                    {{ rule.rule_type === 'replace' ? '官方正确片名（替换为）' : '替换为（留空=直接删除命中片段）' }}
                  </label>
                  <Input
                    v-model="rule.replacement"
                    class="h-8 text-xs font-mono"
                    :placeholder="rule.rule_type === 'replace' ? '例：后会友期 或 花儿与少年 S06（右边填正名）' : '留空表示删除命中片段'"
                  />
                </div>
              </div>
              <p
                v-if="rule.rule_type === 'replace' && rule.pattern.trim() && !rule.replacement.trim()"
                class="rounded-lg border border-amber-500/35 bg-amber-500/10 px-2.5 py-1.5 text-[11px] text-amber-700 dark:text-amber-300"
              >
                提示：右侧「官方正确片名」当前留空，保存后会直接删除左侧原词；若要替换为正名，请将正确片名填在右栏（勿与左栏填反）。
              </p>
              <Input v-model="rule.note" class="h-8 text-xs" placeholder="备注（可选，如：谐音目录纠偏）" />
            </div>

            <div v-else-if="rule.rule_type === 'tmdb_bind'" class="space-y-2">
              <div class="space-y-1">
                <label class="block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
                  {{ patternFieldMeta('tmdb_bind').label }}
                </label>
                <Input
                  v-model="rule.pattern"
                  class="h-8 text-xs font-mono"
                  :placeholder="patternFieldMeta('tmdb_bind').placeholder"
                />
              </div>
              <div class="grid grid-cols-1 gap-2 sm:grid-cols-12">
                <div class="sm:col-span-4 space-y-1">
                  <label class="block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">目标 TMDB ID（必填）</label>
                  <div class="flex items-center gap-1.5">
                    <Input
                      :model-value="rule.tmdb_id ?? ''"
                      type="number"
                      min="1"
                      class="h-8 text-xs font-mono"
                      placeholder="如 231620"
                      @update:model-value="rule.tmdb_id = $event ? Number($event) : null"
                    />
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      class="h-8 shrink-0 px-2 text-xs"
                      title="直接搜索 TMDB 回填 ID"
                      @click="openTmdbPicker(idx)"
                    >
                      <Search class="mr-1 h-3 w-3" />
                      搜片
                    </Button>
                  </div>
                </div>
                <div class="sm:col-span-2 space-y-1">
                  <label class="block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">媒体类型</label>
                  <select
                    v-model="rule.media_type"
                    class="h-8 w-full rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                  >
                    <option value="tv">剧集 / 综艺</option>
                    <option value="movie">电影</option>
                    <option value="auto">自动</option>
                  </select>
                </div>
                <div class="sm:col-span-2 space-y-1">
                  <label class="block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">锁定季号（选填）</label>
                  <Input
                    :model-value="rule.season ?? ''"
                    type="number"
                    min="0"
                    class="h-8 text-xs font-mono"
                    placeholder="如 1"
                    @update:model-value="rule.season = $event !== '' && $event != null ? Number($event) : null"
                  />
                </div>
                <div class="sm:col-span-4 space-y-1">
                  <label class="block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">备注</label>
                  <Input v-model="rule.note" class="h-8 text-xs" placeholder="如：谐音目录直绑" />
                </div>
              </div>
              <div
                v-if="rule.tmdb_id && Number(rule.tmdb_id) > 0 && rule.media_type !== 'movie'"
                class="flex flex-wrap items-center gap-2 rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.22)] px-2.5 py-2"
              >
                <span class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">TMDB 剧集组（可选）</span>
                <select
                  :value="rule.episode_group_id || ''"
                  class="h-7 min-w-[180px] flex-1 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                  @change="rule.episode_group_id = ($event.target as HTMLSelectElement).value || null"
                >
                  <option value="">默认标准季（不指定剧集组）</option>
                  <option
                    v-if="rule.episode_group_id && !(episodeGroupsByTmdb[Number(rule.tmdb_id)] || []).some((g) => g.id === rule.episode_group_id)"
                    :value="rule.episode_group_id"
                  >
                    已绑定剧集组：{{ rule.episode_group_id }}
                  </option>
                  <option
                    v-for="grp in (episodeGroupsByTmdb[Number(rule.tmdb_id)] || [])"
                    :key="grp.id"
                    :value="grp.id"
                  >
                    {{ grp.name }}（{{ grp.group_count }} 组 · {{ grp.episode_count }} 集）
                  </option>
                </select>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  class="h-7 shrink-0 px-2 text-xs"
                  :disabled="Boolean(loadingEpisodeGroups[Number(rule.tmdb_id)])"
                  @click="loadEpisodeGroupsForRule(rule)"
                >
                  <Loader2 v-if="loadingEpisodeGroups[Number(rule.tmdb_id)]" class="mr-1 h-3 w-3 animate-spin" />
                  加载 TMDB 剧集组
                </Button>
              </div>
            </div>

            <div v-else-if="rule.rule_type === 'ep_offset'" class="grid grid-cols-1 gap-2 sm:grid-cols-12">
              <div class="sm:col-span-5 space-y-1">
                <label class="block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
                  {{ patternFieldMeta('ep_offset').label }}
                </label>
                <Input
                  v-model="rule.pattern"
                  class="h-8 text-xs font-mono"
                  :placeholder="patternFieldMeta('ep_offset').placeholder"
                />
              </div>
              <div class="sm:col-span-3 space-y-1">
                <label class="block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">偏移量（非 0 整数）</label>
                <Input
                  :model-value="rule.episode_offset || ''"
                  type="number"
                  class="h-8 text-xs font-mono"
                  placeholder="如 -12 或 +24"
                  @update:model-value="rule.episode_offset = $event !== '' && $event != null ? Number($event) : 0"
                />
              </div>
              <div class="sm:col-span-4 space-y-1">
                <label class="block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">备注</label>
                <Input v-model="rule.note" class="h-8 text-xs" placeholder="备注（可选）" />
              </div>
            </div>

            <div v-else class="grid grid-cols-1 gap-2 sm:grid-cols-12">
              <div class="sm:col-span-7 space-y-1">
                <label class="block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
                  {{ patternFieldMeta('ignore').label }}
                </label>
                <Input
                  v-model="rule.pattern"
                  class="h-8 text-xs font-mono"
                  :placeholder="patternFieldMeta('ignore').placeholder"
                />
              </div>
              <div class="sm:col-span-5 space-y-1">
                <label class="block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">备注</label>
                <Input v-model="rule.note" class="h-8 text-xs" placeholder="备注（如：去除推广字样）" />
              </div>
            </div>
          </div>

          <div class="flex items-center justify-between pt-1">
            <Button variant="outline" size="sm" class="h-8 gap-1 text-xs" @click="addRule()">
              <Plus class="h-3.5 w-3.5" />
              新增一条规则
            </Button>
            <Button size="sm" class="h-8 gap-1 text-xs" :disabled="saving || loading" @click="handleSave">
              <Loader2 v-if="saving" class="h-3.5 w-3.5 animate-spin" />
              <Save v-else class="h-3.5 w-3.5" />
              保存全部更改
            </Button>
          </div>
        </template>
      </section>
    </div>

    <!-- 内嵌「片名试认」实时沙盒 -->
    <div class="glass-panel p-4 space-y-3">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div class="flex items-center gap-2">
            <ScanSearch class="h-4 w-4 text-[hsl(var(--primary))]" />
            <h4 class="text-sm font-semibold text-[hsl(var(--foreground))]">片名试认（改完规则直接在这里测）</h4>
          </div>
          <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
            只读模拟真实识别流水线（不改任何网盘文件），勾选「查 TMDB / 允许 AI 兜底」可查看最终命中的 TMDB 条目、季集号与分类结果。
          </p>
        </div>
        <div class="flex items-center gap-3 text-xs text-[hsl(var(--muted-foreground))]">
          <label class="inline-flex items-center gap-1.5 cursor-pointer">
            <input v-model="sandbox.use_tmdb" type="checkbox" class="h-3.5 w-3.5 accent-[hsl(var(--primary))]" />
            <span>查 TMDB</span>
          </label>
          <label class="inline-flex items-center gap-1.5 cursor-pointer">
            <input v-model="sandbox.ai_enabled" type="checkbox" class="h-3.5 w-3.5 accent-[hsl(var(--primary))]" />
            <span>允许 AI 兜底</span>
          </label>
        </div>
      </div>

      <div class="grid grid-cols-1 gap-2 sm:grid-cols-12">
        <div class="sm:col-span-4">
          <Input v-model="sandbox.parent_dir" class="h-9 text-xs font-mono" placeholder="所在目录（可选，如 庆余年 第二季）" />
        </div>
        <div class="sm:col-span-6">
          <Input
            v-model="sandbox.filename"
            class="h-9 text-xs font-mono"
            placeholder="测试文件名（如 05.mkv / 11.26上 抢鲜版.mp4）"
            @keyup.enter="runSandboxTest"
          />
        </div>
        <div class="sm:col-span-2">
          <Button size="sm" class="h-9 w-full gap-1 text-xs" :disabled="testingSandbox" @click="runSandboxTest">
            <Loader2 v-if="testingSandbox" class="h-3.5 w-3.5 animate-spin" />
            <Play v-else class="h-3.5 w-3.5" />
            立即试认
          </Button>
        </div>
      </div>

      <div
        v-if="sandboxResult"
        class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] p-3 text-xs space-y-1.5"
      >
        <div class="flex flex-wrap items-center gap-2">
          <Badge :variant="sandboxResult.needs_confirm ? 'destructive' : 'default'" class="text-[10px]">
            {{ sandboxResult.needs_confirm ? '需人工确认' : '可直接入库' }}
          </Badge>
          <span
            v-if="sandboxResult.learned_alias_hit"
            class="inline-flex items-center gap-1 rounded-full border border-amber-500/35 bg-amber-500/15 px-2 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300"
          >
            <Sparkles class="h-3 w-3" />
            本地学习别名直中 · 省去 AI 调用
          </span>
          <span class="font-semibold text-[hsl(var(--foreground))]">
            {{ sandboxResult.title || '未识别片名' }}
            <span v-if="sandboxResult.year" class="font-normal text-[hsl(var(--muted-foreground))]">({{ sandboxResult.year }})</span>
          </span>
          <span v-if="sandboxResult.tmdb_id" class="font-mono text-[11px] text-[hsl(var(--primary))]">
            TMDB #{{ sandboxResult.tmdb_id }}
          </span>
          <span v-if="sandboxResult.season !== null || sandboxResult.episode !== null" class="font-mono text-[11px]">
            S{{ String(sandboxResult.season ?? 0).padStart(2, '0') }}E{{ String(sandboxResult.episode ?? 0).padStart(2, '0') }}
          </span>
          <span class="text-[11px] text-[hsl(var(--muted-foreground))]">
            阶段：{{ sandboxResult.stage || 'rule' }} · 置信度 {{ Math.round((sandboxResult.confidence || 0) * 100) }}%
          </span>
        </div>
        <div v-if="sandboxResult.folder_name || sandboxResult.file_name" class="font-mono text-[11px] text-emerald-700 dark:text-emerald-300">
          输出预览：{{ [sandboxResult.folder_name, sandboxResult.file_name].filter(Boolean).join(' / ') }}
        </div>
        <div v-if="sandboxResult.reason" class="text-[11px] text-[hsl(var(--muted-foreground))]">
          说明：{{ sandboxResult.reason }}
        </div>
      </div>
    </div>

    <!-- v3.1.0: 底层平铺折叠卡 · AI 自动沉淀别名词典（严禁二级横向 Tab） -->
    <div class="glass-panel p-4 space-y-3" data-testid="learned-aliases-card">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <button
          type="button"
          class="flex items-center gap-2 text-left cursor-pointer"
          @click="learnedCollapsed = !learnedCollapsed"
        >
          <Sparkles class="h-4 w-4 text-amber-500" />
          <h4 class="text-sm font-semibold text-[hsl(var(--foreground))]">AI 自动沉淀别名词典</h4>
          <Badge variant="outline" class="text-[10px]">
            已自动学习 {{ learnedData.total_items }} 条 · 累计省去 {{ learnedData.total_saved_ai_calls }} 次 AI 识别
          </Badge>
          <ChevronDown
            class="h-4 w-4 text-[hsl(var(--muted-foreground))] transition-transform"
            :class="learnedCollapsed ? '-rotate-90' : ''"
          />
        </button>

        <div class="flex flex-wrap items-center gap-2">
          <label class="inline-flex items-center gap-1.5 text-xs text-[hsl(var(--muted-foreground))] cursor-pointer">
            <input
              type="checkbox"
              class="h-3.5 w-3.5 accent-[hsl(var(--primary))]"
              :checked="learnedData.auto_learn_enabled"
              :disabled="!canWrite"
              @change="handleToggleAutoLearn(($event.target as HTMLInputElement).checked)"
            />
            <span>自动沉淀开关</span>
          </label>
          <Button variant="outline" size="sm" class="h-7 gap-1 text-xs" :disabled="learnedLoading" @click="loadLearnedAliases">
            <RefreshCw class="h-3 w-3" :class="learnedLoading ? 'animate-spin' : ''" />
            刷新
          </Button>
          <Button
            v-if="canWrite && learnedData.total_items > 0"
            variant="outline"
            size="sm"
            class="h-7 text-xs text-red-500 hover:bg-red-500/10"
            @click="handleClearLearnedAliases"
          >
            清空全部学习记录
          </Button>
        </div>
      </div>

      <template v-if="!learnedCollapsed">
        <p class="text-xs text-[hsl(var(--muted-foreground))]">
          仅在 AI 兜底且通过 TMDB 二次实证后自动记录防和谐异名与正名映射，后续集数直接 0 Token 本地命中；优先级低于上方手动规则，可随时升格或删除并禁学。
        </p>

        <div class="flex flex-wrap items-center gap-2">
          <Input
            v-model="learnedSearch"
            class="h-8 max-w-xs text-xs"
            placeholder="搜索原网盘异名、TMDB 片名或 ID..."
          />
        </div>

        <div
          v-if="learnedLoading && !learnedData.items.length"
          class="flex items-center justify-center py-6 text-xs text-[hsl(var(--muted-foreground))]"
        >
          <Loader2 class="mr-2 h-4 w-4 animate-spin" />
          加载自动学习别名中...
        </div>

        <div
          v-else-if="!filteredLearnedItems.length"
          class="rounded-xl border border-dashed border-[hsl(var(--border))] py-6 text-center text-xs text-[hsl(var(--muted-foreground))]"
        >
          {{ learnedSearch.trim() ? '没有匹配搜索条件的自动学习别名' : '暂无自动沉淀的本地别名（当 AI 兜底并通过 TMDB 二次核验后将自动记录在此）' }}
        </div>

        <div v-else class="space-y-2">
          <div
            v-for="item in filteredLearnedItems"
            :key="item.id"
            class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--background)/0.6)] px-3 py-2.5 text-xs"
          >
            <div class="min-w-0 flex-1 space-y-1">
              <div class="flex flex-wrap items-center gap-1.5">
                <code class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 font-mono text-[11px] text-[hsl(var(--foreground))]">
                  {{ item.raw_alias }}
                </code>
                <ArrowRight class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
                <span class="font-semibold text-[hsl(var(--foreground))]">
                  {{ item.title || '未命名作品' }}
                  <span v-if="item.year" class="font-normal text-[hsl(var(--muted-foreground))]">({{ item.year }})</span>
                </span>
                <Badge variant="outline" class="text-[10px]">
                  {{ item.media_type === 'movie' ? '电影' : '剧集' }} #{{ item.tmdb_id }}
                </Badge>
                <Badge v-if="item.ambiguous" variant="outline" class="border-amber-500/40 text-[10px] text-amber-600 dark:text-amber-400">
                  同名需年份消歧
                </Badge>
              </div>
              <div class="text-[11px] text-[hsl(var(--muted-foreground))]">
                命中 {{ item.hit_count }} 次
                <span v-if="item.last_hit_at"> · 最近命中 {{ item.last_hit_at }}</span>
              </div>
            </div>

            <div v-if="canWrite" class="flex shrink-0 items-center gap-1.5">
              <Button
                variant="outline"
                size="sm"
                class="h-7 text-xs"
                :disabled="learnedBusyId === item.id"
                @click="handlePromoteAlias(item.id)"
              >
                转为手动规则
              </Button>
              <Button
                variant="outline"
                size="sm"
                class="h-7 text-xs text-red-500 hover:bg-red-500/10"
                :disabled="learnedBusyId === item.id"
                @click="handleDeleteAlias(item.id)"
              >
                删除并禁学
              </Button>
            </div>
          </div>
        </div>

        <div
          v-if="learnedData.blocked_keys.length"
          class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.25)] p-3 space-y-2"
        >
          <div class="text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
            禁学名单（{{ learnedData.blocked_keys.length }} 条，AI 后续识别到这些词干将不再自动沉淀）
          </div>
          <div class="flex flex-wrap gap-1.5">
            <span
              v-for="bk in learnedData.blocked_keys"
              :key="bk"
              class="inline-flex items-center gap-1.5 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 py-0.5 text-[11px]"
            >
              <span class="font-mono">{{ bk }}</span>
              <button
                v-if="canWrite"
                type="button"
                class="text-[hsl(var(--primary))] hover:underline cursor-pointer"
                @click="handleUnblockAliasKey(bk)"
              >
                恢复允许学习
              </button>
            </span>
          </div>
        </div>
      </template>
    </div>

    <!-- v2.41.3: 内嵌 TMDB 搜片弹窗（直绑 TMDB 规则一键选片回填 ID） -->
    <BaseModal
      :open="Boolean(tmdbPicker.open)"
      hide-header
      width="max-w-lg"
      z-class="z-[85]"
      content-class="max-h-[82dvh]"
      @close="tmdbPicker.open = false"
    >
          <div class="flex items-center justify-between border-b border-[hsl(var(--border))] px-4 py-3">
            <h4 class="text-sm font-semibold text-[hsl(var(--foreground))]">搜索 TMDB 并绑定到当前规则</h4>
            <button type="button" class="icon-action h-7 w-7" @click="tmdbPicker.open = false">
              <X class="h-4 w-4" />
            </button>
          </div>
          <div class="flex items-center gap-2 border-b border-[hsl(var(--border))] px-4 py-3">
            <select
              v-model="tmdbPicker.mediaType"
              class="h-8 rounded-lg border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
            >
              <option value="multi">全部</option>
              <option value="tv">剧集 / 综艺</option>
              <option value="movie">电影</option>
            </select>
            <Input
              v-model="tmdbPicker.query"
              class="h-8 flex-1 text-xs"
              placeholder="输入标准片名搜索 TMDB..."
              @keyup.enter="runTmdbPickerSearch"
            />
            <Button size="sm" class="h-8 text-xs" :disabled="tmdbPicker.loading" @click="runTmdbPickerSearch">
              <Loader2 v-if="tmdbPicker.loading" class="mr-1 h-3.5 w-3.5 animate-spin" />
              <Search v-else class="mr-1 h-3.5 w-3.5" />
              搜索
            </Button>
          </div>
          <div class="flex-1 overflow-y-auto px-4 py-3 space-y-2">
            <div v-if="tmdbPicker.loading" class="flex items-center justify-center py-8 text-xs text-[hsl(var(--muted-foreground))]">
              <Loader2 class="mr-2 h-4 w-4 animate-spin" />
              正在搜索 TMDB…
            </div>
            <div v-else-if="!tmdbPicker.items.length" class="py-8 text-center text-xs text-[hsl(var(--muted-foreground))]">
              {{ tmdbPicker.searched ? '未找到匹配作品，请尝试更换关键词' : '输入片名后点击搜索' }}
            </div>
            <button
              v-for="item in tmdbPicker.items"
              :key="`${item.media_type}:${item.id}`"
              type="button"
              class="flex w-full items-start justify-between gap-3 rounded-xl border border-[hsl(var(--border))] p-2.5 text-left transition hover:border-[hsl(var(--primary))] hover:bg-[hsl(var(--muted)/0.4)] cursor-pointer"
              @click="pickTmdbForRule(item)"
            >
              <div class="min-w-0 flex-1 space-y-0.5">
                <div class="flex flex-wrap items-center gap-1.5">
                  <span class="text-xs font-semibold text-[hsl(var(--foreground))]">
                    {{ item.name || item.title || '未命名' }}
                  </span>
                  <Badge variant="outline" class="text-[10px]">
                    {{ item.media_type === 'movie' ? '电影' : '剧集/综艺' }}
                  </Badge>
                  <span class="font-mono text-[11px] text-[hsl(var(--primary))]">#{{ item.id }}</span>
                  <span v-if="item.first_air_date || item.release_date" class="text-[11px] text-[hsl(var(--muted-foreground))]">
                    {{ String(item.first_air_date || item.release_date).slice(0, 4) }}
                  </span>
                </div>
                <p v-if="item.overview" class="line-clamp-2 text-[11px] text-[hsl(var(--muted-foreground))]">
                  {{ item.overview }}
                </p>
              </div>
              <span class="shrink-0 rounded-md bg-[hsl(var(--primary)/0.1)] px-2 py-1 text-[11px] font-medium text-[hsl(var(--primary))]">
                选用
              </span>
            </button>
          </div>
        </BaseModal>

    <!-- 共享词表导入弹窗（居中毛玻璃弹窗） -->
    <BaseModal
      :open="importModalOpen"
      title="导入共享词表"
      subtitle="粘贴分享的识别词文本或备份内容，导入前会自动预览条数并去重"
      size="md"
      z-class="z-[80]"
      :close-on-backdrop="!importing"
      :close-on-esc="!importing"
      @close="closeImportModal"
    >
      <div class="space-y-3.5">
        <div class="space-y-1.5">
          <div class="text-xs font-medium text-[hsl(var(--foreground))]">导入方式</div>
          <div class="grid grid-cols-1 gap-2 sm:grid-cols-2">
            <button
              type="button"
              data-testid="import-mode-merge"
              class="rounded-xl border px-3 py-2 text-left text-xs transition cursor-pointer"
              :class="
                importMode === 'merge'
                  ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.1)] text-[hsl(var(--foreground))]'
                  : 'border-[hsl(var(--border))] bg-[hsl(var(--background)/0.65)] text-[hsl(var(--muted-foreground))] hover:border-[hsl(var(--primary)/0.45)]'
              "
              @click="importMode = 'merge'"
            >
              <div class="font-semibold">合并追加（推荐）</div>
              <div class="mt-0.5 text-[11px] opacity-80">保留现有规则，仅补充不重复的新词条</div>
            </button>
            <button
              type="button"
              data-testid="import-mode-replace"
              class="rounded-xl border px-3 py-2 text-left text-xs transition cursor-pointer"
              :class="
                importMode === 'replace'
                  ? 'border-amber-500/70 bg-amber-500/10 text-[hsl(var(--foreground))]'
                  : 'border-[hsl(var(--border))] bg-[hsl(var(--background)/0.65)] text-[hsl(var(--muted-foreground))] hover:border-amber-500/45'
              "
              @click="importMode = 'replace'"
            >
              <div class="font-semibold">覆盖导入</div>
              <div class="mt-0.5 text-[11px] opacity-80">用本次粘贴的词表整体替换现有规则</div>
            </button>
          </div>
          <p
            v-if="importMode === 'replace'"
            class="rounded-lg border border-amber-500/35 bg-amber-500/10 px-2.5 py-1.5 text-[11px] text-amber-800 dark:text-amber-300"
          >
            注意：选择「覆盖导入」后，原有 {{ rules.length }} 条规则将被替换，建议先点右上角「复制分享词表」留存备份。
          </p>
          <p
            v-if="isDirty"
            class="rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] px-2.5 py-1.5 text-[11px] text-[hsl(var(--muted-foreground))]"
          >
            提示：导入将基于已保存的词表执行，建议先保存当前未提交的修改以免丢失。
          </p>
        </div>

        <div class="space-y-1.5">
          <label class="block text-xs font-medium text-[hsl(var(--foreground))]" for="import-identify-words-textarea">
            粘贴词表内容
          </label>
          <textarea
            id="import-identify-words-textarea"
            v-model="importRawText"
            rows="7"
            class="w-full resize-y rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background)/0.85)] px-3 py-2 font-mono text-xs leading-relaxed text-[hsl(var(--foreground))] focus:border-[hsl(var(--primary))] focus:outline-none focus:ring-1 focus:ring-[hsl(var(--primary))]"
            placeholder="每行一条规则，示例：&#10;抢鲜版（屏蔽词）&#10;花少6 => 花儿与少年 S06（片名替换）&#10;某番剧关键词 => {[tmdbid=12345;type=tv;s=1]}（直绑作品）&#10;某长篇番剧 >> EP-12（集号偏移）&#10;也支持直接粘贴本工具导出的备份内容"
          />
        </div>

        <div
          v-if="importRawText.trim()"
          data-testid="import-identify-words-preview"
          class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.28)] px-3 py-2.5 text-xs space-y-1.5"
        >
          <p v-if="importPreview.error" class="text-rose-600 dark:text-rose-400">
            {{ importPreview.error }}
          </p>
          <template v-else>
            <div class="flex flex-wrap items-center gap-2">
              <span class="font-medium text-[hsl(var(--foreground))]">
                已识别 {{ importPreview.rules.length }} 条规则
              </span>
              <span
                v-if="importMode === 'merge' && importMergePreview.duplicateCount > 0"
                class="text-[11px] text-[hsl(var(--muted-foreground))]"
              >
                （重复 {{ importMergePreview.duplicateCount }} 条将跳过，实际新增 {{ importMergePreview.addedCount }} 条）
              </span>
              <span
                v-if="importPreview.skippedLines.length > 0"
                class="text-[11px] text-amber-700 dark:text-amber-300"
              >
                （另有 {{ importPreview.skippedLines.length }} 行已跳过）
              </span>
            </div>
            <div v-if="importTypeSummary.length" class="flex flex-wrap gap-1.5">
              <Badge v-for="pill in importTypeSummary" :key="pill" variant="outline" class="text-[10px]">
                {{ pill }}
              </Badge>
            </div>
            <p
              v-if="importMode === 'replace' && !importPreview.rules.length"
              data-testid="import-replace-empty-warning"
              class="text-[11px] text-rose-600 dark:text-rose-400"
            >
              覆盖导入至少需要 1 条有效规则，不会清空现有词表。
            </p>
          </template>
        </div>
      </div>

      <template #footer>
        <Button variant="outline" size="sm" class="h-8 text-xs" :disabled="importing" @click="closeImportModal">
          取消
        </Button>
        <Button
          size="sm"
          class="h-8 gap-1 text-xs"
          data-testid="confirm-import-identify-words-btn"
          :disabled="importing || saving || loading || Boolean(importPreview.error) || !importPreview.rules.length"
          @click="handleConfirmImport"
        >
          <Loader2 v-if="importing" class="h-3.5 w-3.5 animate-spin" />
          确认导入（{{ importMode === 'merge' ? importMergePreview.addedCount : importPreview.rules.length }} 条）
        </Button>
      </template>
    </BaseModal>
  </div>
</template>
