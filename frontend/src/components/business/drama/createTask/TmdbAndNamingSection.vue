<script lang="ts">
import { computed, defineComponent, h, onBeforeUnmount, ref, watch, type PropType } from 'vue'
import { episodeOrder, fetchTmdbEpisodeGroups, fetchTmdbEpisodeGroupDetail, type EpisodeOrder } from '@/api/tmdb'
import type { TmdbEpisodeGroupItem } from '@/types/monitorOrganize'

const typeLabels: Record<number, string> = {
  1: '播出顺序', 2: '绝对集数', 3: 'DVD 顺序', 4: '数字发行', 5: '篇章分组', 6: '制作顺序', 7: '电视台顺序',
}

// 追剧、监控与人工修正共用同一选择器。显式选择与按类型自动匹配分别保存。
export const TmdbEpisodeGroupSelect = defineComponent({
  name: 'TmdbEpisodeGroupSelect',
  props: {
    tmdbId: { type: Number, required: true },
    modelValue: { type: Object as PropType<EpisodeOrder>, required: true },
  },
  emits: { 'update:modelValue': (_value: EpisodeOrder) => true },
  setup(props, { emit }) {
    const groups = ref<TmdbEpisodeGroupItem[]>([])
    const listHint = ref('')
    const distribution = ref('')
    const mode = computed(() => props.modelValue.episode_order_mode)
    const groupId = computed(() => props.modelValue.tmdb_episode_group_id)
    const previewId = computed(() => {
      if (mode.value === 'episode_group') return groupId.value
      const type = mode.value === 'dvd' ? 3 : mode.value === 'absolute' ? 2 : null
      return groups.value.find(g => g.type === type && g.episode_count > 0)?.id
    })
    let reqSeq = 0
    let detailSeq = 0
    let listController: AbortController | undefined
    let detailController: AbortController | undefined

    watch(() => props.tmdbId, async id => {
      const seq = ++reqSeq
      listController?.abort()
      groups.value = []
      listHint.value = ''
      if (!Number.isInteger(id) || id <= 0) return
      listController = new AbortController()
      listHint.value = '正在查询专属剧集组…'
      try {
        const data = await fetchTmdbEpisodeGroups(id, listController.signal)
        if (seq !== reqSeq) return
        groups.value = data.groups.filter(g => g.id && g.episode_count > 0)
        listHint.value = data.error ? '剧集组查询失败' : data.configured === false ? '尚未配置 TMDB'
          : groups.value.length ? '' : '本剧暂无专属剧集组'
      } catch {
        if (seq === reqSeq) listHint.value = '暂时无法查询剧集组，已有选择已保留'
      }
    }, { immediate: true })

    watch([previewId, () => props.tmdbId], async ([id]) => {
      const seq = ++detailSeq
      detailController?.abort()
      distribution.value = ''
      if (!id) return
      detailController = new AbortController()
      distribution.value = '正在读取各季集数…'
      try {
        const data = await fetchTmdbEpisodeGroupDetail(id, detailController.signal, props.tmdbId)
        if (seq !== detailSeq) return
        if (data.error) {
          distribution.value = '暂时无法预览各季集数'
          return
        }
        distribution.value = data.distribution || (data.seasons ?? [])
          .map(s => `S${String(s.season_number).padStart(2, '0')}(${s.episode_count}集)`).join(' · ') || '暂无各季集数'
      } catch {
        if (seq === detailSeq) distribution.value = '暂时无法预览各季集数'
      }
    }, { immediate: true })

    onBeforeUnmount(() => {
      reqSeq++
      detailSeq++
      listController?.abort()
      detailController?.abort()
    })

    function choose(event: Event) {
      const value = (event.target as HTMLSelectElement).value
      emit('update:modelValue', value === 'aired' || value === 'dvd' || value === 'absolute'
        ? episodeOrder({ episode_order_mode: value })
        : episodeOrder({ episode_order_mode: 'episode_group', tmdb_episode_group_id: value }))
    }

    return () => h('label', { class: 'block min-w-0 space-y-1.5 text-xs' }, [
      h('span', { class: 'font-medium' }, 'TMDB 剧集顺序'),
      h('select', {
        class: 'block h-9 w-full min-w-0 truncate rounded-xl border bg-[hsl(var(--background))] px-2.5 focus:border-[#E5B869]',
        value: groupId.value || mode.value, onChange: choose, 'aria-label': 'TMDB 剧集顺序',
      }, [
        h('option', { value: 'aired' }, '默认播出顺序（TMDB 标准季）'),
        h('option', { value: 'dvd' }, 'DVD 顺序'),
        h('option', { value: 'absolute' }, '绝对集数折算'),
        groupId.value && !groups.value.some(g => g.id === groupId.value)
          ? h('option', { value: groupId.value }, `已选剧集组 · ${groupId.value}`) : null,
        ...groups.value.map(g => h('option', { key: g.id, value: g.id },
          `[${typeLabels[g.type] || '专属剧集组'}] ${g.name} · 共 ${g.group_count} 组 ${g.episode_count} 集`)),
      ]),
      listHint.value && h('span', { class: 'block text-[hsl(var(--muted-foreground))]' }, listHint.value),
      distribution.value && h('span', { class: 'block break-words tabular-nums', role: 'status' }, distribution.value),
    ])
  },
})
</script>

<script setup lang="ts">
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Loader2, Search, BookOpen } from 'lucide-vue-next'
import SourceModeAndQualitySection from './SourceModeAndQualitySection.vue'
import { useCreateTaskFormContext } from './useCreateTaskForm'

const {
  props,
  state,
  showTmdbSearch,
  tmdbQuery,
  tmdbSearching,
  tmdbResults,
  tmdbSearchConfigured,
  activeVarietyDesc,
  hasCustomNamingOverride,
  unifiedNamingChoice,
  unifiedNamingOptions,
  selectedUnifiedNamingInfo,
  handleUnifiedNamingChange,
  openTmdbSearch,
  doTmdbSearch,
  selectTmdb,
  clearTmdbSelection,
  getTmdbTitle,
  getTmdbYear,
  getTmdbPoster,
  globalEpisodeMode,
  effectiveVarietyEpisodeMode,
  resourceSearchOpening,
  openResourceSearch,
} = useCreateTaskFormContext()
</script>

<template>
  <!-- ===== 作品名与 TMDB 关联（置顶） ===== -->
  <section class="space-y-4">
    <h3 class="section-heading">
      作品信息与 TMDB 关联
    </h3>
    <div>
      <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">作品 / 任务名称</label>
      <div class="relative">
        <Input v-model="state.taskname" placeholder="输入剧名或片名，关联 TMDB 后自动推荐保存路径" class="pr-24" />
        <Button
          size="sm" variant="ghost"
          class="absolute right-1 top-1/2 -translate-y-1/2 h-7 text-xs"
          :disabled="resourceSearchOpening"
          @click="openResourceSearch">
          <Loader2 v-if="resourceSearchOpening" class="h-3 w-3 mr-1 animate-spin" />
          <Search v-else class="h-3 w-3 mr-1" />
          搜索资源
        </Button>
      </div>
    </div>
    <div class="grid grid-cols-2 gap-3">
      <div>
        <label class="field-label">TMDB ID</label>
        <div class="flex gap-1.5">
          <Input
            :model-value="state.tmdb_id ?? ''"
            type="number"
            placeholder="如 12345"
            class="flex-1"
            @update:model-value="state.tmdb_id = $event ? Number($event) : null"
          />
          <Button variant="outline" size="sm" @click="openTmdbSearch">
            <Search class="h-4 w-4" />
          </Button>
          <Button v-if="state.tmdb_id" variant="outline" size="sm" @click="clearTmdbSelection">
            清除
          </Button>
        </div>
      </div>
      <div>
        <label class="field-label">类型</label>
        <select
          v-model="state.tmdb_media_type"
          class="field-input"
        >
          <option value="tv">剧集 (TV)</option>
          <option value="movie">电影 (Movie)</option>
        </select>
      </div>
    </div>

    <TmdbEpisodeGroupSelect
      v-if="props.open && state.tmdb_media_type === 'tv' && Number(state.tmdb_id) > 0"
      v-model="state.episodeOrder" :tmdb-id="Number(state.tmdb_id)"
    />

    <!-- TMDB 搜索面板 -->
    <div v-if="showTmdbSearch" class="rounded-md border border-[hsl(var(--border))] p-3 space-y-2">
      <div v-if="props.presetTmdb?.tmdb_search_reason" class="rounded-md bg-[hsl(var(--muted))] px-2.5 py-2 text-xs text-[hsl(var(--muted-foreground))]">
        <span v-if="props.presetTmdb.tmdb_search_reason === 'ambiguous'">自动识别到多个可能结果，请手动确认正确的 TMDB 条目。</span>
        <span v-else-if="props.presetTmdb.tmdb_search_reason === 'no-match'">未自动识别到 TMDB 条目，请手动搜索并关联。</span>
        <span v-else>当前未配置 TMDB API Key，暂时无法自动搜索关联。</span>
      </div>
      <Input
        v-model="tmdbQuery"
        placeholder="输入剧集或电影名称搜索 TMDB（同时搜全部类型）..."
        class="h-8 text-xs"
        @keydown.enter="doTmdbSearch"
      />
      <div v-if="!tmdbSearchConfigured" class="text-xs text-amber-600 py-1 text-center">
        未配置 TMDB API Key，无法返回搜索结果
      </div>
      <div v-if="tmdbSearching" class="flex items-center justify-center py-3">
        <Loader2 class="h-4 w-4 animate-spin text-[hsl(var(--muted-foreground))]" />
      </div>
      <div v-else-if="tmdbResults.length === 0 && !tmdbQuery.trim()" class="text-xs text-[hsl(var(--muted-foreground))] py-2 text-center">
        输入影视名称后可搜索并手动关联
      </div>
      <div v-else-if="tmdbResults.length === 0 && tmdbQuery.trim() && tmdbSearchConfigured" class="text-xs text-[hsl(var(--muted-foreground))] py-2 text-center">
        未找到匹配的 TMDB 结果
      </div>
      <div v-else class="max-h-48 overflow-y-auto space-y-1">
        <div
          v-for="item in tmdbResults"
          :key="`${item.media_type || 'tv'}-${item.id ?? item.name ?? ''}`"
          class="flex items-center gap-2 px-2 py-1.5 rounded cursor-pointer hover:bg-[hsl(var(--accent))]"
          @click="selectTmdb(item)"
        >
          <img
            v-if="getTmdbPoster(item)"
            :src="getTmdbPoster(item)"
            class="h-10 w-7 rounded object-cover shrink-0"
            alt=""
          />
          <div v-else class="h-10 w-7 rounded bg-[hsl(var(--muted))] flex items-center justify-center shrink-0">
            <Search class="h-3 w-3 text-[hsl(var(--muted-foreground))]" />
          </div>
          <div class="min-w-0 flex-1">
            <div class="flex items-center gap-1.5">
              <p class="text-xs font-medium text-[hsl(var(--foreground))] truncate">{{ getTmdbTitle(item) }}</p>
              <span
                class="shrink-0 rounded px-1.5 py-0.5 text-[10px] font-medium"
                :class="item.media_type === 'movie'
                  ? 'bg-amber-500/15 text-amber-700 dark:text-amber-300'
                  : 'bg-sky-500/15 text-sky-700 dark:text-sky-300'"
              >
                {{ item.media_type === 'movie' ? '电影' : '剧集' }}
              </span>
            </div>
            <p class="text-[10px] text-[hsl(var(--muted-foreground))]">
              {{ getTmdbYear(item) }} · ID: {{ item.id }}
            </p>
          </div>
        </div>
      </div>
    </div>
  </section>

  <!-- ===== 2. 搜源方式与画质策略（紧随作品信息，默认全自动托管 / 可选自定义链接按序转存） ===== -->
  <SourceModeAndQualitySection />

  <!-- ===== 3. 命名与识别（直接展示单下拉选单：默认跟随全站，单击即可切换本任务规则） ===== -->
  <section class="space-y-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.18)] p-3.5">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex flex-wrap items-center gap-2">
        <span class="text-xs font-semibold text-[hsl(var(--foreground))]">命名与识别</span>
        <span
          v-if="hasCustomNamingOverride"
          class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[10px] font-medium text-amber-600 dark:text-amber-400"
        >
          已单独覆写
        </span>
      </div>
      <div class="flex items-center gap-3">
        <router-link
          to="/settings?section=magic_regex"
          class="text-[11px] font-medium text-[hsl(var(--primary))] hover:underline"
        >
          修改全站默认
        </router-link>
        <a
          href="/docs#regex"
          target="_blank"
          rel="noopener noreferrer"
          title="查看正则与模板变量说明（新页面打开）"
          class="inline-flex items-center gap-1 text-[11px] font-normal text-[hsl(var(--primary))] hover:underline"
        >
          <BookOpen class="h-3.5 w-3.5" />
          使用说明
        </a>
      </div>
    </div>

    <!-- 唯一主下拉框：默认跟随全站，单击直接选本任务规则并按需展开细项 -->
    <div>
      <select
        :value="unifiedNamingChoice"
        class="field-input"
        @change="handleUnifiedNamingChange"
      >
        <option v-for="opt in unifiedNamingOptions" :key="opt.value" :value="opt.value">
          {{ opt.label }}
        </option>
      </select>
      <p
        v-if="unifiedNamingChoice === 'default'"
        class="mt-1.5 text-[11px] text-[hsl(var(--muted-foreground))]"
      >
        默认自动套用「系统设置 → 识别与命名中心」全局规则，单击上方下拉框即可仅对本任务切换规则。
      </p>
      <div
        v-else-if="selectedUnifiedNamingInfo && unifiedNamingChoice !== 'variety'"
        class="mt-1.5 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--background)/0.7)] px-3 py-2 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]"
      >
        <div class="text-[hsl(var(--foreground)/0.9)]">{{ selectedUnifiedNamingInfo.desc }}</div>
        <div v-if="selectedUnifiedNamingInfo.example" class="mt-0.5 break-all font-mono text-[10.5px] text-[hsl(var(--primary))]">
          {{ selectedUnifiedNamingInfo.example }}
        </div>
      </div>
    </div>

    <!-- 仅当选中「🎭 单独自定义综艺命名策略」时按需展开 -->
    <div
      v-if="unifiedNamingChoice === 'variety'"
      class="space-y-2.5 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--background)/0.65)] p-3"
    >
      <div class="grid gap-2.5 sm:grid-cols-2">
        <div>
          <label class="mb-1 block text-[11px] text-[hsl(var(--muted-foreground))]">综艺集号策略</label>
          <select v-model="state.variety_episode_mode" class="field-input !h-9 !text-xs">
            <option value="">跟随全站默认</option>
            <option value="tmdb_season">TMDB 全季与特别篇精准对齐 (tmdb_season · 推荐大综艺)</option>
            <option value="slot">Emby 槽位编号 (slot · 推荐综艺)</option>
            <option value="per_file">每文件顺延 (per_file)</option>
            <option value="per_period">每期同号 (per_period)</option>
          </select>
        </div>
        <div>
          <label class="mb-1 block text-[11px] text-[hsl(var(--muted-foreground))]">加更/衍生版处理</label>
          <select v-model="state.variety_extra_policy" class="field-input !h-9 !text-xs">
            <option value="">跟随全站默认</option>
            <option value="same_season">同季保留（默认）</option>
            <option value="season00">独立归入 Season 00 (S00E...)</option>
            <option value="exclude">排除跳过（加更/纯享/花絮不转存）</option>
          </select>
        </div>
      </div>
      <div class="space-y-1 rounded-lg bg-[hsl(var(--muted)/0.35)] px-2.5 py-2 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
        <div class="font-medium text-[hsl(var(--foreground))]">{{ activeVarietyDesc.title }}</div>
        <p>{{ activeVarietyDesc.desc }}</p>
        <p class="font-mono text-[10.5px] text-[hsl(var(--primary))]">示例：{{ activeVarietyDesc.example }}</p>
      </div>
    </div>

    <!-- 仅当选中「自定义正则改名（高级）」时按需展开 pattern / replace 与忽略扩展名 -->
    <div
      v-if="unifiedNamingChoice === 'custom_regex'"
      class="space-y-2.5 rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--background)/0.65)] p-3 text-xs"
    >
      <div>
        <label class="field-label">匹配正则 (pattern)</label>
        <Input v-model="state.pattern" placeholder="填写自定义正则表达式" />
      </div>
      <div>
        <label class="field-label">替换字符串 (replace)</label>
        <Input v-model="state.replace" placeholder="例如：{TASKNAME}.{SXX}E{E}.{EXT}" />
      </div>
      <label class="flex items-center gap-2 pt-0.5 text-xs text-[hsl(var(--foreground))] cursor-pointer">
        <input v-model="state.ignore_extension" type="checkbox" class="h-4 w-4 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]" />
        忽略扩展名（匹配与替换时不把 .mkv / .mp4 算入正则）
      </label>
    </div>

    <!-- P2-6: 仅配置过滤正则且替换模板为空时明确提示不会触发 TMDB/Guessit 自动重命名 -->
    <div
      v-if="state.pattern.trim() && !state.replace.trim()"
      class="rounded-xl border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-[11px] leading-relaxed text-amber-800 dark:text-amber-300"
    >
      ⚠ 当前仅填写了过滤正则（<code class="font-mono">{{ state.pattern.trim() }}</code>）且替换模板为空，系统处于<strong>仅过滤、不改名</strong>模式，<strong>不会触发 TMDB / Guessit 自动重命名</strong>。如需自动规范改名，请补全替换模板或将上方命名方式切回「跟随全站默认 / 单独自定义综艺命名策略」。
    </div>

    <!-- 任务级排除关键词 & TMDB 全季未匹配跳过（v2.60.4） -->
    <div class="space-y-2.5 border-t border-[hsl(var(--border)/0.7)] pt-2.5">
      <div>
        <label class="field-label">排除关键词（不转存）</label>
        <textarea
          v-model="state.exclude_keywords_text"
          rows="2"
          aria-label="排除关键词"
          class="min-h-15 max-h-40 w-full resize-y field-sizing-content rounded-xl border border-[hsl(var(--input))] bg-[hsl(var(--background)/0.82)] px-3.5 py-2 text-sm focus-visible:outline-[hsl(var(--ring))]"
          placeholder="逗号/换行分隔，示例：彩蛋, 预告, 花絮"
        />
        <p class="mt-1 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
          独立于「加更/衍生版处理」与筛选正则生效；按文件名纯子串不区分大小写匹配（不含扩展名与父目录），命中即跳过不转存。
        </p>
      </div>
      <div
        v-if="effectiveVarietyEpisodeMode === 'tmdb_season'"
        class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--background)/0.65)] px-3 py-2.5"
      >
        <label class="flex items-start gap-2 text-xs font-medium text-[hsl(var(--foreground))] cursor-pointer">
          <input
            v-model="state.tmdb_season_skip_unmatched"
            type="checkbox"
            class="mt-0.5 h-4 w-4 shrink-0 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]"
          />
          <span>
            TMDB 未匹配到剧集时跳过不转存
            <span
              v-if="!state.variety_episode_mode && globalEpisodeMode === 'tmdb_season'"
              class="ml-1 rounded-full bg-[hsl(var(--primary)/0.14)] px-1.5 py-0.5 text-[10px] font-normal text-[hsl(var(--primary))]"
            >
              继承全局 tmdb_season
            </span>
          </span>
        </label>
        <p class="mt-1 pl-6 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
          仅跳过 TMDB 0 候选文件，同日多集待确认正片与 TMDB 网络异常均保留保护；在转存预演中手动勾选的文件仍优先放行。
        </p>
      </div>
    </div>

    <!-- 任务级 AI 识别兜底开关（v2.40.0） -->
    <div class="border-t border-[hsl(var(--border)/0.7)] pt-2.5">
      <label class="flex items-center gap-2 text-xs font-medium text-[hsl(var(--foreground))] cursor-pointer">
        <input
          v-model="state.ai_fallback_enabled"
          type="checkbox"
          class="h-3.5 w-3.5 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]"
        />
        启用 AI 识别兜底（可选，默认关闭）
      </label>
      <p class="mt-0.5 pl-5 text-[11px] text-[hsl(var(--muted-foreground))]">
        仅当魔法规则与本地正则无法解析剧名/季集号时，自动调用全站「TMDB、搜源与 AI → AI 识别与大模型」辅助识别重命名（连续失败 3 次自动熔断，不阻塞转存）。
      </p>
    </div>
  </section>

  <!-- ===== 自动解压（识别 zip / rar / 7z 压缩包并在转存后提交网盘云解压） ===== -->
  <section class="space-y-3">
    <h3 class="section-heading">自动解压</h3>
    <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.18)] p-3.5 space-y-2.5">
      <label class="flex items-start justify-between gap-3 cursor-pointer">
        <div class="min-w-0">
          <div class="text-xs font-semibold text-[hsl(var(--foreground))]">自动解压压缩包</div>
          <p class="mt-0.5 text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
            自动识别分享中的 <code class="rounded bg-[hsl(var(--muted))] px-1">zip / rar / 7z</code> 压缩包并允许转存，转存成功后自动提交网盘云解压（夸克 / UC 网盘原生支持，需网盘 SVIP 权益；单视频产物自动按任务规则重命名并刷新 STRM）。
          </p>
        </div>
        <input
          v-model="state.auto_unarchive_enable"
          type="checkbox"
          class="mt-0.5 h-4 w-4 shrink-0 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]"
        />
      </label>

      <div
        v-if="state.auto_unarchive_enable"
        class="space-y-2 border-t border-[hsl(var(--border)/0.7)] pt-2.5 pl-1"
      >
        <label class="flex items-center gap-2 text-xs text-[hsl(var(--foreground))] cursor-pointer">
          <input
            v-model="state.auto_unarchive_clean"
            type="checkbox"
            class="h-3.5 w-3.5 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]"
          />
          解压完成后删除原始压缩包
        </label>
        <label class="flex items-center gap-2 text-xs text-[hsl(var(--foreground))] cursor-pointer">
          <input
            v-model="state.auto_unarchive_clean_zipdir"
            type="checkbox"
            :disabled="!state.auto_unarchive_clean"
            class="h-3.5 w-3.5 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]"
          />
          <span :class="!state.auto_unarchive_clean ? 'text-[hsl(var(--muted-foreground))]' : ''">
            同时删除解压产生的同名占位目录
          </span>
        </label>
      </div>
    </div>
  </section>
</template>
