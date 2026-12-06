<script setup lang="ts">
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { X, Eye, Loader2, ChevronDown, ChevronUp, Folder, FolderOpen, Search, ArrowUp, ArrowDown, Check, Sparkles } from 'lucide-vue-next'
import { useCreateTaskFormContext } from './useCreateTaskForm'

const {
  activeAccounts,
  isEditing,
  state,
  previewing,
  previewError,
  previewItems,
  previewTotal,
  showPreviewModal,
  previewHint,
  preferredAccountPicker,
  resourceSearchOpening,
  backupLinks,
  MAX_BACKUP_LINKS,
  backupOpen,
  backupInput,
  backupChecking,
  backupEditSnapshot,
  promotingIndex,
  mainLinkStatus,
  mainLinkReason,
  savepathCandidates,
  locateBackupLink,
  onBackupUrlEdited,
  addBackupFromInput,
  removeBackupLink,
  moveBackupLink,
  promoteBackupLink,
  openBackupPreview,
  statusLabel,
  statusClass,
  checkAllShareLinks,
  availablePreferredAccounts,
  accountDriveType,
  addPreferredAccount,
  movePreferredAccount,
  removePreferredAccount,
  normalizeSavepath,
  currentDriveType,
  applySavepathCandidate,
  triggerAutoFillSavepath,
  handlePreview,
  openPathBrowser,
  openResourceSearch,
  openResourceSearchForBackup,
} = useCreateTaskFormContext()
</script>

<template>
  <!-- ===== 基础信息 ===== -->
  <section class="space-y-4">
    <h3 class="section-heading">
      基础信息
    </h3>

    <!-- 任务名称 -->
    <div>
      <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">任务名称</label>
      <div class="relative">
        <Input v-model="state.taskname" placeholder="可选，默认从预览自动提取" class="pr-24" />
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

    <!-- F-064: 显眼三选一资源来源引导条 -->
    <div class="grid grid-cols-3 gap-2">
      <button
        type="button"
        class="rounded-xl border border-[hsl(var(--primary)/0.35)] bg-[hsl(var(--primary)/0.07)] px-2.5 py-2 text-left transition-colors hover:bg-[hsl(var(--primary)/0.14)] cursor-pointer"
        :disabled="resourceSearchOpening"
        @click="openResourceSearch"
      >
        <div class="text-xs font-semibold text-[hsl(var(--primary))]">从资源源搜索</div>
        <div class="mt-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">CloudSaver / PanSou / TG 频道</div>
      </button>
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] px-2.5 py-2">
        <div class="text-xs font-semibold text-[hsl(var(--foreground))]">粘贴分享链接</div>
        <div class="mt-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">支持夸克/115/天翼等</div>
      </div>
      <button
        type="button"
        class="rounded-xl border px-2.5 py-2 text-left transition-colors cursor-pointer"
        :class="state.auto_search_enabled ? 'border-emerald-500/45 bg-emerald-500/10' : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.2)] hover:bg-[hsl(var(--accent))]'"
        @click="state.auto_search_enabled = !state.auto_search_enabled"
      >
        <div class="text-xs font-semibold" :class="state.auto_search_enabled ? 'text-emerald-600 dark:text-emerald-400' : 'text-[hsl(var(--foreground))]'">
          {{ state.auto_search_enabled ? '已开自动搜源' : '开启自动搜源' }}
        </div>
        <div class="mt-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">全网盘定期自动追更</div>
      </button>
    </div>

    <!-- 分享链接 (F-073: 允许留空创建零链接追剧任务) -->
    <div>
      <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">
        分享链接
        <span class="ml-1 text-xs font-normal text-[hsl(var(--muted-foreground))]">（可选，留空将自动搜源回填）</span>
        <span v-if="state.shareurl.trim() && mainLinkStatus !== 'unknown'" class="ml-1.5 rounded-full border px-1.5 py-0.5 text-[10px] font-normal" :class="statusClass(mainLinkStatus)" :title="mainLinkReason || ''">
          {{ statusLabel(mainLinkStatus) }}
        </span>
      </label>
      <div class="flex gap-2">
        <Input v-model="state.shareurl" placeholder="粘贴分享链接，或留空自动搜源..." class="flex-1" />
        <Button variant="outline" size="sm" :disabled="!state.shareurl.trim() || previewing" @click="handlePreview">
          <Loader2 v-if="previewing" class="h-4 w-4 animate-spin" />
          <Eye v-else class="h-4 w-4" />
        </Button>
      </div>
      <p v-if="!state.shareurl.trim()" class="mt-1.5 rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-2.5 py-1.5 text-[11px] text-emerald-700 dark:text-emerald-300">
        零链接模式：只填任务名称与保存路径即可保存，系统会自动开启全网盘搜源并在后台异步回填分享链接。
      </p>
    </div>

    <!-- 备用分享链接：主链接失效时自动切换 -->
    <div class="modal-inset rounded-2xl px-3.5 py-2.5">
      <div class="flex items-center justify-between gap-2">
        <button class="flex items-center gap-1 text-sm font-medium text-[hsl(var(--foreground))]" @click="backupOpen = !backupOpen">
          <component :is="backupOpen ? ChevronUp : ChevronDown" class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
          多源链接
          <span v-if="backupLinks.length" class="rounded-full border border-[hsl(var(--primary))] px-1.5 text-[10px] text-[hsl(var(--primary))]">{{ backupLinks.length }}/{{ MAX_BACKUP_LINKS }}</span>
        </button>
        <div class="flex items-center gap-1">
          <Button size="sm" variant="ghost" class="h-7 text-xs" :disabled="!state.shareurl.trim() || backupChecking" @click="checkAllShareLinks">
            <Loader2 v-if="backupChecking" class="mr-1 h-3 w-3 animate-spin" />
            验证全部
          </Button>
          <Button size="sm" variant="ghost" class="h-7 text-xs" :disabled="backupLinks.length >= MAX_BACKUP_LINKS" @click="openResourceSearchForBackup('backup')">
            <Search class="mr-1 h-3 w-3" /> 搜索添加
          </Button>
        </div>
      </div>
      <div v-if="backupOpen" class="mt-2 space-y-2">
        <p class="text-xs text-[hsl(var(--muted-foreground))]">每次运行按下表顺序依次对全部链接做一次转存，哪条内容先更新就先被转存。<span class="text-[hsl(var(--foreground))]">顺序 = 转存优先级</span>：同一集多源都有时，靠前的源先转存，靠后的因去重自动跳过（把画质/命名更好的源放在前面）。已标失效的链接不再请求；需与主链接同网盘类型；添加时自动定位一次</p>
        <div v-if="!backupLinks.length" class="py-1 text-xs text-[hsl(var(--muted-foreground))]">暂无其它源链接</div>
        <div
          v-for="(row, idx) in backupLinks"
          :key="idx"
          class="flex items-center gap-1.5 rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--card))] px-2 py-1.5"
        >
          <span class="w-4 shrink-0 text-center text-[10px] text-[hsl(var(--muted-foreground))]" :title="`转存优先级 ${idx + 2}（主链接为 1）`">{{ idx + 2 }}</span>
          <Input
            v-model="row.url"
            class="h-7 min-w-0 flex-1 text-xs"
            placeholder="分享链接"
            :title="row.url"
            @focus="backupEditSnapshot = row.url"
            @change="onBackupUrlEdited(idx, backupEditSnapshot)"
            @keydown.enter.prevent="onBackupUrlEdited(idx, backupEditSnapshot)"
          />
          <span v-if="row.locating" class="inline-flex shrink-0 items-center gap-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
            <Loader2 class="h-3 w-3 animate-spin" /> 定位中
          </span>
          <span v-else class="shrink-0 rounded-full border px-1.5 text-[10px]" :class="statusClass(row.status)" :title="row.reason || ''">{{ statusLabel(row.status) }}</span>
          <button class="icon-action h-6 w-6 shrink-0" title="上移（提高转存优先级）" :disabled="idx === 0" @click="moveBackupLink(idx, -1)">
            <ArrowUp class="h-3 w-3" />
          </button>
          <button class="icon-action h-6 w-6 shrink-0" title="下移（降低转存优先级）" :disabled="idx === backupLinks.length - 1" @click="moveBackupLink(idx, 1)">
            <ArrowDown class="h-3 w-3" />
          </button>
          <button class="icon-action h-6 w-6 shrink-0" title="自动定位文件夹" :disabled="row.locating" @click="locateBackupLink(row)">
            <Folder class="h-3 w-3" />
          </button>
          <button class="icon-action h-6 w-6 shrink-0" title="预览内容（可选目录）" @click="openBackupPreview(row)">
            <Eye class="h-3 w-3" />
          </button>
          <button class="icon-action h-6 w-6 shrink-0" title="搜索换链" @click="openResourceSearchForBackup(`replace:${idx}`)">
            <Search class="h-3 w-3" />
          </button>
          <button class="icon-action h-6 w-6 shrink-0" :title="isEditing ? '设为主链接（优先级提到第 1；已保存的链接立即生效）' : '设为主链接（优先级提到第 1）'" :disabled="promotingIndex === idx" @click="promoteBackupLink(idx)">
            <Loader2 v-if="promotingIndex === idx" class="h-3 w-3 animate-spin" />
            <Check v-else class="h-3 w-3" />
          </button>
          <button class="icon-action h-6 w-6 shrink-0" title="删除" @click="removeBackupLink(idx)">
            <X class="h-3 w-3" />
          </button>
        </div>
        <div class="flex gap-2">
          <Input v-model="backupInput" placeholder="手动粘贴分享链接..." class="flex-1 text-xs" :disabled="backupLinks.length >= MAX_BACKUP_LINKS" @keydown.enter.prevent="addBackupFromInput" />
          <Button size="sm" variant="outline" :disabled="!backupInput.trim() || backupLinks.length >= MAX_BACKUP_LINKS" @click="addBackupFromInput">添加</Button>
        </div>
      </div>
    </div>

    <!-- 预览错误 -->
    <div v-if="previewError" class="rounded-md bg-red-50 p-3 text-sm text-red-600 dark:bg-red-950/30 dark:text-red-400">
      {{ previewError }}
    </div>
    <!-- 预览提示（自动预览 / 手动预览） -->
    <div v-if="previewHint || previewItems.length > 0" class="flex items-center gap-2">
      <p class="text-xs text-[hsl(var(--muted-foreground))]">
        {{ previewHint || `已预览 ${previewTotal} 个文件` }}
      </p>
      <button class="text-xs text-[hsl(var(--primary))] hover:underline" @click="showPreviewModal = true">
        查看详情
      </button>
    </div>

    <!-- 账号选择 + 多网盘优先级队列 -->
    <div class="space-y-2">
      <label class="block text-sm font-medium text-[hsl(var(--foreground))]">账号选择</label>
      <select
        v-model="state.account_choice"
        class="field-input"
      >
        <option value="__AUTO__">自动选择（按分享链接或下方优先队列匹配）</option>
        <option v-for="acc in activeAccounts" :key="acc.name" :value="acc.name">
          {{ acc.name }}（{{ acc.drive_type }}）
        </option>
      </select>
      <!-- 多网盘优先队列（自动搜源 / 跨网盘落盘按顺序选盘） -->
      <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.22)] p-2.5 space-y-2">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <span class="text-xs font-medium text-[hsl(var(--foreground))]">
            多网盘优先队列（可选）
          </span>
          <div v-if="availablePreferredAccounts.length > 0" class="flex items-center gap-1.5">
            <select
              v-model="preferredAccountPicker"
              class="h-7 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
              @change="addPreferredAccount()"
            >
              <option value="">+ 添加优先账号...</option>
              <option v-for="acc in availablePreferredAccounts" :key="acc.name" :value="acc.name">
                {{ acc.name }}（{{ acc.drive_type }}）
              </option>
            </select>
          </div>
        </div>
        <div v-if="state.preferred_accounts.length > 0" class="space-y-1.5">
          <div
            v-for="(accName, idx) in state.preferred_accounts"
            :key="accName"
            class="flex items-center justify-between gap-2 rounded-lg border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--background))] px-2.5 py-1.5 text-xs"
          >
            <div class="flex min-w-0 items-center gap-2">
              <span class="inline-flex h-5 min-w-5 items-center justify-center rounded-full bg-[hsl(var(--primary)/0.14)] px-1.5 text-[10px] font-semibold text-[hsl(var(--primary))]">
                #{{ idx + 1 }}
              </span>
              <span class="truncate font-medium text-[hsl(var(--foreground))]">{{ accName }}</span>
              <span v-if="accountDriveType(accName)" class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
                {{ accountDriveType(accName) }}
              </span>
            </div>
            <div class="flex shrink-0 items-center gap-0.5">
              <button
                type="button"
                class="rounded p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] disabled:opacity-35 cursor-pointer"
                :disabled="idx === 0"
                title="上移优先级"
                @click="movePreferredAccount(idx, -1)"
              >
                <ArrowUp class="h-3 w-3" />
              </button>
              <button
                type="button"
                class="rounded p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] disabled:opacity-35 cursor-pointer"
                :disabled="idx === state.preferred_accounts.length - 1"
                title="下移优先级"
                @click="movePreferredAccount(idx, 1)"
              >
                <ArrowDown class="h-3 w-3" />
              </button>
              <button
                type="button"
                class="rounded p-1 text-[hsl(var(--muted-foreground))] hover:bg-red-500/15 hover:text-red-500 cursor-pointer"
                title="移除"
                @click="removePreferredAccount(idx)"
              >
                <X class="h-3 w-3" />
              </button>
            </div>
          </div>
        </div>
        <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
          按 #1 → #2 → #3 顺序优先挑选资源与落盘账号；高优网盘无源或冷却时自动顺延下一优先网盘，并跨优先账号合并剧集判重。
        </p>
      </div>
    </div>

    <!-- 保存路径 -->
    <div>
      <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">
        保存路径 <span class="text-red-500">*</span>
      </label>
      <div class="flex gap-2">
        <Input v-model="state.savepath" placeholder="网盘保存路径，如 /转存目录/作品名(年份)" class="flex-1" />
        <Button
          v-if="state.tmdb_id || state.taskname.trim()"
          variant="outline"
          size="sm"
          title="根据账号默认目录 / 监控源与 TMDB 分类重新推荐保存路径"
          @click="triggerAutoFillSavepath(true)"
        >
          <Sparkles class="h-3.5 w-3.5 mr-1 text-amber-500" />
          推荐路径
        </Button>
        <Button variant="outline" size="sm" @click="openPathBrowser">
          <FolderOpen class="h-4 w-4 mr-1" />
          浏览
        </Button>
      </div>
      <!-- v2.41.3: 透明快捷双胶囊（落转存目录默认 vs 直达媒体库，一键切换并记住偏好） -->
      <div
        v-if="savepathCandidates.transfer || savepathCandidates.library"
        class="mt-2 flex flex-wrap gap-1.5"
      >
        <button
          v-if="savepathCandidates.transfer"
          type="button"
          class="inline-flex max-w-full items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11px] transition cursor-pointer"
          :class="
            normalizeSavepath(state.savepath) === savepathCandidates.transfer.path
              ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.1)] text-[hsl(var(--primary))] font-medium'
              : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] text-[hsl(var(--muted-foreground))] hover:border-[hsl(var(--primary)/0.5)] hover:text-[hsl(var(--foreground))]'
          "
          :title="`来源：${savepathCandidates.transfer.source}（点击切换并记住偏好）`"
          @click="applySavepathCandidate('transfer', true)"
        >
          <span class="shrink-0">📥 落转存目录</span>
          <span class="truncate font-mono opacity-85">{{ savepathCandidates.transfer.path }}</span>
          <span class="shrink-0 rounded bg-black/5 px-1 text-[10px] dark:bg-white/10">
            {{ savepathCandidates.transfer.source }}
          </span>
        </button>
        <button
          v-if="savepathCandidates.library"
          type="button"
          class="inline-flex max-w-full items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11px] transition cursor-pointer"
          :class="
            normalizeSavepath(state.savepath) === savepathCandidates.library.path
              ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.1)] text-[hsl(var(--primary))] font-medium'
              : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] text-[hsl(var(--muted-foreground))] hover:border-[hsl(var(--primary)/0.5)] hover:text-[hsl(var(--foreground))]'
          "
          :title="`来源：${savepathCandidates.library.source}（点击切换并记住偏好）`"
          @click="applySavepathCandidate('library', true)"
        >
          <span class="shrink-0">🎬 直达媒体库</span>
          <span class="truncate font-mono opacity-85">{{ savepathCandidates.library.path }}</span>
          <span class="shrink-0 rounded bg-black/5 px-1 text-[10px] dark:bg-white/10">
            {{ savepathCandidates.library.source }}
          </span>
        </button>
      </div>
    </div>
    <!-- F-064: 全网盘任务级自动搜源追更 + 115 自动换链 -->
    <div class="space-y-2 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] p-3">
      <label class="flex items-center gap-2 text-sm font-medium text-[hsl(var(--foreground))] cursor-pointer">
        <input v-model="state.auto_search_enabled" type="checkbox" class="h-4 w-4 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]" />
        自动从资源源搜索更新（全网盘适用）
      </label>
      <div v-if="state.auto_search_enabled" class="space-y-2 pl-6 text-xs text-[hsl(var(--muted-foreground))]">
        <div class="flex flex-wrap items-center gap-2.5">
          <label class="inline-flex items-center gap-1.5 cursor-pointer">
            <input v-model="state.auto_search_keep_manual" type="checkbox" class="rounded" />
            保留手动链接为备用
          </label>
          <select
            v-model="state.auto_search_trigger"
            class="h-7 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
          >
            <option value="both">定时 + 缺源/封禁时均触发</option>
            <option value="when_outdated">落后新集时触发（对比 TMDB）</option>
            <option value="on_missing">仅缺源或封禁时触发（最省配额）</option>
            <option value="scheduled">按周期定时巡检新集</option>
          </select>
          <select
            v-if="state.auto_search_trigger !== 'on_missing'"
            v-model.number="state.auto_search_min_interval_minutes"
            title="已有正常链接时的最小自动搜源间隔；缺源或链接被封禁时不受此冷却限制立即补救"
            class="h-7 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
          >
            <option :value="0">巡检间隔：每 15 分钟（跟随全局）</option>
            <option :value="60">巡检间隔：每 1 小时</option>
            <option :value="120">巡检间隔：每 2 小时</option>
            <option :value="180">巡检间隔：每 3 小时（推荐）</option>
            <option :value="360">巡检间隔：每 6 小时</option>
            <option :value="720">巡检间隔：每 12 小时</option>
            <option :value="1440">巡检间隔：每 24 小时</option>
          </select>
        </div>
        <p class="text-[11px] leading-relaxed">
          <template v-if="state.auto_search_trigger === 'on_missing'">
            已有正常链接时跳过定时搜源，仅当链接留空或失效/封禁时才自动搜索新源，最省搜源额度。
          </template>
          <template v-else-if="state.auto_search_trigger === 'when_outdated'">
            定时巡检先核对已存集数与 TMDB 最新已播集：已追平直接跳过，仅在落后新集、缺源或链接封禁时才发起搜源。
          </template>
          <template v-else>
            系统按所选冷却间隔自动巡检更全/更新的分享链（缺源或封禁时立即补救，不受冷却限制）；实际转存周期仍由下方「更新日模式 + 全局调度」控制。
          </template>
        </p>
      </div>
      <label v-if="currentDriveType() === '115'" class="flex items-center gap-2 text-xs text-[hsl(var(--muted-foreground))] cursor-pointer">
        <input v-model="state.auto_update_115_shareurl" type="checkbox" class="h-3.5 w-3.5 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]" />
        115 专属快速自动换链
      </label>
      <!-- F-078: 按集/期比对媒体库判重 + only_after_episode -->
      <div class="mt-2 space-y-2 border-t border-[hsl(var(--border))] pt-2">
        <label class="flex items-center gap-2 text-xs font-medium text-[hsl(var(--foreground))] cursor-pointer">
          <input v-model="state.dedup_library_episodes" type="checkbox" class="h-3.5 w-3.5 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]" />
          按「作品 + 集/期号」比对媒体库跳过已有集（防重复转存）
        </label>
        <div class="flex items-center gap-2 pl-5 text-xs text-[hsl(var(--muted-foreground))]">
          <span class="shrink-0">仅转存此集之后</span>
          <Input
            :model-value="state.only_after_episode ?? ''"
            type="number"
            min="1"
            placeholder="留空不限，如 32"
            class="h-7 w-36 text-xs"
            @update:model-value="state.only_after_episode = $event && Number($event) > 0 ? Number($event) : null"
          />
        </div>
        <div class="space-y-0.5 pt-1">
          <label class="flex items-center gap-2 text-xs font-medium text-[hsl(var(--foreground))] cursor-pointer">
            <input
              v-model="state.auto_delete_on_complete"
              type="checkbox"
              class="h-3.5 w-3.5 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]"
            />
            订阅完成后自动删除追剧任务
          </label>
          <p class="pl-5 text-[11px] text-[hsl(var(--muted-foreground))]">
            剧集已完结且追至最新集（或电影转存完成）并在联动同步结束后自动移除本任务，保留网盘文件与 STRM。
          </p>
        </div>
      </div>
    </div>
  </section>
</template>