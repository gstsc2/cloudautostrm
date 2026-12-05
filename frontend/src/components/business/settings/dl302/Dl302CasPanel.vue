<script setup lang="ts">
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import {
  AlertDialog,
  AlertDialogContent,
  AlertDialogHeader,
  AlertDialogFooter,
  AlertDialogTitle,
  AlertDialogDescription,
  AlertDialogCancel,
} from '@/components/ui/alert-dialog'
import { Save, Play, Pause, XCircle, RefreshCw, Zap, ListChecks, Database, HardDrive, BookOpen } from 'lucide-vue-next'
import Dl302CasTaskDialog from '../Dl302CasTaskDialog.vue'
import Dl302CasAutoCard from './Dl302CasAutoCard.vue'
import { useDl302Context } from './useDl302State'

const {
  props,
  router,
  canWrite,
  policySubTab,
  activeTab,
  drivers,
  form,
  savingCas,
  casEngine,
  casSubmitting,
  taskDialog,
  fastComputeDialog,
  currentTask,
  handleGenerateCas,
  scopedCasDialog,
  openScopedCasDialog,
  submitScopedCas,
  confirmFastCompute,
  runTaskAction,
  openTaskDialog,
  legacyCasMigrating,
  legacyCasResult,
  handleLegacyCasMigrate,
  saveCas,
  formatBytes,
  casStatusText,
  casStatusClass,
  buildCasSummary,
  accountCasBasePath,
  canGenerateCas,
  canPauseTask,
  canResumeTask,
  canCancelTask,
  taskPercent,
  taskProgressText,
} = useDl302Context()
</script>

<template>
    <!-- ================= CAS 管理 ================= -->
    <div v-show="activeTab === 'cas' || (props.mode === 'policy' && policySubTab === 'cas')" class="w-full space-y-5">
      <div class="rounded-xl border border-emerald-500/30 bg-emerald-500/5 p-4 text-xs leading-relaxed text-[hsl(var(--muted-foreground))] space-y-2">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <span class="font-semibold text-emerald-700 dark:text-emerald-300">
            ⚡ {{ casEngine?.native_enabled !== false ? '自研纯 Python CAS 秒传引擎在线（零 Go 依赖）' : '兼容模式：Go dl302 CAS 引擎' }}
          </span>
          <div v-if="casEngine" class="flex flex-wrap items-center gap-2 text-[11px]">
            <span class="rounded bg-[hsl(var(--background))] px-2 py-0.5 border border-[hsl(var(--border))]">
              哈希缓存：<b>{{ casEngine.hash_cache_entries }}</b> 条
            </span>
            <span class="rounded bg-[hsl(var(--background))] px-2 py-0.5 border border-[hsl(var(--border))]">
              本地 .cas 清单：<b>{{ casEngine.local_cas_files }}</b> 份
            </span>
            <span class="rounded bg-[hsl(var(--background))] px-2 py-0.5 border border-[hsl(var(--border))]">
              支持秒传：<b>{{ casEngine.supported_rapid_drives.length }}</b> 盘
            </span>
          </div>
        </div>
        <div>
          「生成 CAS 数据」复用账号配置中的 <b class="text-[hsl(var(--foreground))]">STRM 扫描路径</b>：通过单遍流式计算 MD5 / SHA1 / SHA256 / 115 pre_sha1 / 天翼 slice_md5（支持 <code class="rounded bg-[hsl(var(--muted))] px-1">fast_compute</code> 复用哈希缓存），向其余启用网盘零流量探测秒传并写入 <code class="rounded bg-[hsl(var(--muted))] px-1">.cas</code> 多源清单（供 <code class="rounded bg-[hsl(var(--muted))] px-1">/dl2/</code> 多源自动故障转移播放）。
        </div>
      </div>

      <!-- v2.45.0: CAS 自动化增量任务（模式 A 入库防抖 + 模式 B 夜间补漏 + 4 道防风控护栏） -->
      <Dl302CasAutoCard />

      <!-- CAS settings -->
      <SettingCard
        title="CAS 秒传设置"
        description="跨网盘零流量秒传备源：提前算好文件指纹后，主盘限速或失效时可无缝切换至 189 / 139 / 115 等备源盘 302 直连"
        :icon="Database"
      >
        <template #actions>
          <a
            href="/docs#cas-settings"
            target="_blank"
            rel="noopener noreferrer"
            title="查看 CAS 参数说明（新页面打开）"
            class="inline-flex items-center gap-0.5 text-xs text-[hsl(var(--primary))] hover:underline"
          >
            <BookOpen class="h-3 w-3" />
            参数说明
          </a>
        </template>
        <div class="grid grid-cols-1 gap-4 sm:grid-cols-3">
          <div>
            <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">CAS 文件生成目录</label>
            <Input v-model="form.cas_root_dir" placeholder="/cas" :disabled="!canWrite" />
            <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">上传到网盘的统一目录，所有驱动共用。</p>
          </div>
          <div>
            <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">CAS 并发 Worker</label>
            <Input v-model="form.cas_workers" type="number" placeholder="4" :disabled="!canWrite" />
            <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">并发数（1-32），与复制任务独立，默认 4。</p>
          </div>
          <div>
            <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">CAS 复制下载模式</label>
            <div class="mp-tabs flex w-full">
              <button
                type="button"
                class="mp-tab flex-1 justify-center py-1.5 text-xs"
                :class="form.copy_download_mode === '0' ? 'mp-tab--active' : ''"
                :disabled="!canWrite"
                @click="form.copy_download_mode = '0'"
              >
                流式（边下边传）
              </button>
              <button
                type="button"
                class="mp-tab flex-1 justify-center py-1.5 text-xs"
                :class="form.copy_download_mode === '1' ? 'mp-tab--active' : ''"
                :disabled="!canWrite"
                @click="form.copy_download_mode = '1'"
              >
                下载（先下后传）
              </button>
            </div>
            <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">CAS 跨盘复制任务的下载传输方式（0=流式 / 1=先下载再上传）。</p>
          </div>
        </div>
        <div v-if="legacyCasResult" class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] p-3 text-xs space-y-1">
          <div class="font-medium text-[hsl(var(--foreground))]">{{ legacyCasResult.message }}</div>
          <div v-if="legacyCasResult.sample_paths?.length" class="font-mono text-[11px] text-[hsl(var(--muted-foreground))] space-y-0.5 max-h-28 overflow-auto">
            <div v-for="p in legacyCasResult.sample_paths.slice(0, 8)" :key="p" class="truncate">{{ p }}</div>
          </div>
        </div>
        <template #footer>
          <Button size="sm" :disabled="!canWrite || savingCas" @click="saveCas">
            <Save class="mr-1 h-4 w-4" />
            {{ savingCas ? '保存中...' : '保存 CAS 设置' }}
          </Button>
          <Button size="sm" variant="outline" :disabled="!canWrite || legacyCasMigrating" @click="handleLegacyCasMigrate(true)">
            <RefreshCw class="mr-1 h-3.5 w-3.5" :class="legacyCasMigrating ? 'animate-spin' : ''" />
            扫描旧版 CASX
          </Button>
          <Button
            v-if="legacyCasResult && legacyCasResult.unmanaged_count > 0"
            size="sm"
            variant="outline"
            :disabled="!canWrite || legacyCasMigrating"
            @click="handleLegacyCasMigrate(false)"
          >
            <Zap class="mr-1 h-3.5 w-3.5" />
            一键转换旧版 CASX（{{ Math.min(100, legacyCasResult.unmanaged_count) }} 条）
          </Button>
        </template>
      </SettingCard>

      <!-- Driver groups -->
      <div class="space-y-5">
        <div>
          <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">驱动账号</h3>
          <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
            按账号配置 STRM/CAS 扫描路径并触发批量或单作品 CAS 清单生成；日常使用普通 STRM + 302 播放时无需手动生成 CAS。
          </p>
        </div>
        <div v-if="!drivers.length" class="rounded-xl border border-dashed border-[hsl(var(--border))] py-12 text-center text-sm text-[hsl(var(--muted-foreground))]">暂无支持 302 的驱动账号</div>
        <div v-for="driver in drivers.filter(d => d.code !== 'guangya')" :key="driver.code" class="space-y-3">
          <div class="flex flex-wrap items-center gap-2">
            <span class="text-sm font-semibold text-[hsl(var(--foreground))]">{{ driver.drive_name }}</span>
            <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
              账号 {{ driver.account_count }} · 启用 {{ driver.enabled_count }} · 默认 {{ driver.default_account_name || '-' }}
            </span>
          </div>
          <div v-if="driver.accounts?.length" class="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
            <div v-for="account in driver.accounts" :key="account.account_id" class="flex flex-col gap-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-4 shadow-sm transition-shadow hover:shadow-md">
              <!-- header -->
              <div class="flex items-start gap-3">
                <div class="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-[hsl(var(--primary))]/10 text-[hsl(var(--primary))]">
                  <HardDrive class="h-4 w-4" />
                </div>
                <div class="min-w-0 flex-1">
                  <div class="flex items-center gap-2">
                    <span class="truncate text-sm font-semibold text-[hsl(var(--foreground))]">{{ account.account_name }}</span>
                    <span v-if="account.is_default" class="shrink-0 rounded-full bg-[hsl(var(--secondary))] px-1.5 py-0 text-[10px] text-[hsl(var(--secondary-foreground))]">默认</span>
                  </div>
                  <div class="truncate text-xs text-[hsl(var(--muted-foreground))]">{{ account.nickname || account.username || '未命名账号' }} · {{ account.drive_name }}</div>
                </div>
              </div>
              <!-- status pills -->
              <div class="flex flex-wrap gap-1.5">
                <span class="rounded-full px-2 py-0.5 text-[11px]" :class="account.enabled ? 'bg-green-500/15 text-green-600 dark:text-green-400' : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'">
                  {{ account.enabled ? '启用' : '禁用' }}
                </span>
                <span class="rounded-full px-2 py-0.5 text-[11px]" :class="account.runtime_status === 'active' ? 'bg-green-500/15 text-green-600 dark:text-green-400' : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'">
                  {{ account.runtime_status === 'active' ? '在线' : (account.runtime_status || '未探测') }}
                </span>
                <span class="rounded-full px-2 py-0.5 text-[11px]" :class="casStatusClass(currentTask(account)?.status)">
                  {{ casStatusText(currentTask(account)?.status) }}
                </span>
                <span
                  v-if="account.supports_302 === false || account.credential_mode === 'tv_only'"
                  class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[11px] font-medium text-amber-700 dark:text-amber-300"
                >
                  缺网页 Cookie
                </span>
              </div>
              <!-- BUG-036: TV-only warning banner -->
              <div
                v-if="account.supports_302 === false || account.credential_mode === 'tv_only'"
                class="rounded-xl border border-amber-500/30 bg-amber-500/10 px-2.5 py-2 text-[11px] leading-relaxed text-amber-700 dark:text-amber-300"
              >
                <div class="flex items-center justify-between gap-2">
                  <span class="font-semibold">TV 扫码模式：不支持 302 直链 / CAS</span>
                  <button
                    type="button"
                    class="shrink-0 font-semibold text-[hsl(var(--primary))] hover:underline cursor-pointer"
                    @click="router.push('/drives')"
                  >
                    去补 Cookie
                  </button>
                </div>
                <p class="mt-0.5 text-[10.5px] opacity-90">
                  请前往「网盘账号」重新扫码获取网页 Cookie 或手动粘贴浏览器 Cookie。
                </p>
              </div>
              <!-- path + summary -->
              <div class="space-y-1 text-xs">
                <div class="text-[hsl(var(--muted-foreground))]">STRM 扫描路径</div>
                <code class="block truncate rounded-md bg-[hsl(var(--muted))] px-2 py-1 text-[11px] text-[hsl(var(--foreground))]" :title="accountCasBasePath(account) || '未配置'">
                  {{ accountCasBasePath(account) || '未配置' }}
                </code>
                <p class="pt-0.5 leading-relaxed text-[hsl(var(--muted-foreground))]">{{ buildCasSummary(account, currentTask(account)) }}</p>
              </div>
              <!-- progress -->
              <div v-if="canGenerateCas(account) && currentTask(account)" class="space-y-1">
                <div class="h-1.5 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]">
                  <div class="h-full rounded-full bg-[hsl(var(--primary))] transition-all" :style="{ width: `${taskPercent(currentTask(account))}%` }" />
                </div>
                <div class="flex justify-between text-[11px] text-[hsl(var(--muted-foreground))]">
                  <span>进度 {{ taskProgressText(currentTask(account)) }}</span>
                  <span>{{ formatBytes(currentTask(account)?.done_bytes || 0) }} / {{ formatBytes(currentTask(account)?.total_bytes || 0) }}</span>
                </div>
              </div>
              <!-- actions -->
              <div class="mt-auto flex flex-wrap items-center gap-1 border-t border-[hsl(var(--border))] pt-3">
                <Button
                  v-if="canGenerateCas(account)"
                  size="sm"
                  class="h-7 px-2 text-xs"
                  :disabled="!canWrite || Boolean(casSubmitting[account.account_id])"
                  @click="handleGenerateCas(account)"
                >
                  <Zap class="mr-1 h-3 w-3" />
                  {{ casSubmitting[account.account_id] ? '提交中' : '生成 CAS' }}
                </Button>
                <Button
                  v-if="canGenerateCas(account)"
                  variant="outline"
                  size="sm"
                  class="h-7 px-2 text-xs"
                  :disabled="!canWrite || Boolean(casSubmitting[account.account_id])"
                  title="按单作品目录或指定视频文件生成 CAS"
                  @click="openScopedCasDialog(account)"
                >
                  单作品 CAS
                </Button>
                <Button v-if="canPauseTask(currentTask(account))" variant="ghost" size="sm" class="h-7 px-2 text-xs" :disabled="!canWrite" @click="runTaskAction(account, 'pause')">
                  <Pause class="mr-1 h-3 w-3" />暂停
                </Button>
                <Button v-if="canResumeTask(currentTask(account))" variant="ghost" size="sm" class="h-7 px-2 text-xs" :disabled="!canWrite" @click="runTaskAction(account, 'resume')">
                  <Play class="mr-1 h-3 w-3" />继续
                </Button>
                <Button v-if="canCancelTask(currentTask(account))" variant="ghost" size="sm" class="h-7 px-2 text-xs text-red-500 hover:text-red-600" :disabled="!canWrite" @click="runTaskAction(account, 'cancel')">
                  <XCircle class="mr-1 h-3 w-3" />停止
                </Button>
                <div class="flex-1" />
                <Button v-if="canGenerateCas(account)" variant="ghost" size="sm" class="h-7 px-2 text-xs" @click="openTaskDialog(account)">
                  <ListChecks class="mr-1 h-3 w-3" />管理任务
                </Button>
                <span v-else-if="account.supports_302 === false || account.credential_mode === 'tv_only'" class="text-[11px] text-amber-600 dark:text-amber-400">
                  需网页 Cookie
                </span>
                <span v-else class="text-[11px] text-[hsl(var(--muted-foreground))]">未配置扫描路径</span>
              </div>
            </div>
          </div>
          <div v-else class="rounded-xl border border-dashed border-[hsl(var(--border))] py-6 text-center text-xs text-[hsl(var(--muted-foreground))]">当前驱动下暂无账号</div>
        </div>
      </div>
    </div>

  <!-- CAS task dialog -->
  <Dl302CasTaskDialog
    :open="taskDialog.open"
    :account-id="taskDialog.accountId"
    :account-name="taskDialog.accountName"
    @close="taskDialog.open = false"
  />

  <!-- cloud139 fast compute confirm -->
  <AlertDialog :open="fastComputeDialog.open" @update:open="(v: boolean) => { if (!v) { fastComputeDialog.open = false; fastComputeDialog.account = null } }">
    <AlertDialogContent>
      <AlertDialogHeader>
        <AlertDialogTitle>使用快速计算能力？</AlertDialogTitle>
        <AlertDialogDescription>
          启用后会优先通过云端目录列表返回的 SHA256(contentHash) 生成 CAS，显著减少下载 + 本地哈希；拿不到 hash 时会自动回退原流程。
        </AlertDialogDescription>
      </AlertDialogHeader>
      <AlertDialogFooter>
        <AlertDialogCancel @click="fastComputeDialog.open = false; fastComputeDialog.account = null">取消</AlertDialogCancel>
        <Button variant="outline" size="sm" @click="confirmFastCompute(false)">按原方式</Button>
        <Button size="sm" @click="confirmFastCompute(true)">使用快速计算</Button>
      </AlertDialogFooter>
    </AlertDialogContent>
  </AlertDialog>

  <!-- v2.35.0: 单作品/指定文件 CAS 提交弹窗 -->
  <AlertDialog
    :open="scopedCasDialog.open"
    @update:open="(v: boolean) => { if (!v) { scopedCasDialog.open = false; scopedCasDialog.account = null } }"
  >
    <AlertDialogContent class="max-w-lg">
      <AlertDialogHeader>
        <AlertDialogTitle>单作品 / 指定路径生成 CAS · {{ scopedCasDialog.account?.account_name }}</AlertDialogTitle>
        <AlertDialogDescription>
          支持仅对单部作品目录或指定视频文件快速计算多哈希并写入 .cas 清单，避免扫描整库。路径须位于账号 STRM 扫描路径下（每行一条）。
        </AlertDialogDescription>
      </AlertDialogHeader>
      <div class="space-y-3 py-2 text-xs">
        <div class="space-y-1">
          <label class="font-medium text-[hsl(var(--foreground))]">作品目录路径（dir_paths，可选）</label>
          <textarea
            v-model="scopedCasDialog.dirPathsText"
            rows="2"
            placeholder="例如：/媒体库/电视剧/韩剧/冬季 (2026)"
            class="w-full rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 py-1.5 font-mono text-xs focus:outline-none focus:ring-1 focus:ring-[hsl(var(--ring))]"
          />
        </div>
        <div class="space-y-1">
          <label class="font-medium text-[hsl(var(--foreground))]">指定视频文件路径（file_paths，可选）</label>
          <textarea
            v-model="scopedCasDialog.filePathsText"
            rows="2"
            placeholder="例如：/媒体库/电视剧/韩剧/冬季 (2026)/Season 01/冬季.S01E01.mkv"
            class="w-full rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2.5 py-1.5 font-mono text-xs focus:outline-none focus:ring-1 focus:ring-[hsl(var(--ring))]"
          />
        </div>
        <label class="flex items-center gap-2 cursor-pointer select-none">
          <input v-model="scopedCasDialog.fastCompute" type="checkbox" class="rounded border-[hsl(var(--border))]" />
          <span>优先复用本地哈希缓存 / 云端快速哈希（fast_compute）</span>
        </label>
      </div>
      <AlertDialogFooter>
        <AlertDialogCancel @click="scopedCasDialog.open = false; scopedCasDialog.account = null">取消</AlertDialogCancel>
        <Button size="sm" @click="submitScopedCas">提交单作品 CAS 任务</Button>
      </AlertDialogFooter>
    </AlertDialogContent>
  </AlertDialog>
</template>
