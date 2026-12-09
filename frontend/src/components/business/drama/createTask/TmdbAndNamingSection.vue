<script setup lang="ts">
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Loader2, Search, BookOpen } from 'lucide-vue-next'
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
} = useCreateTaskFormContext()
</script>

<template>
  <!-- ===== TMDB 关联 ===== -->
  <section class="space-y-4">
    <h3 class="section-heading">
      TMDB 关联（可选）
    </h3>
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

  <!-- ===== 命名与识别（直接展示单下拉选单：默认跟随全站，单击即可切换本任务规则） ===== -->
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
        <Input
          v-model="state.exclude_keywords_text"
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