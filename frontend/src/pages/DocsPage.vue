<script setup lang="ts">
import { ref, onMounted, nextTick, watch } from 'vue'
import { useRoute } from 'vue-router'
import { BookOpen, Link as LinkIcon, ExternalLink, ChevronDown } from 'lucide-vue-next'

const route = useRoute()

// 目录按主题分组：后续新增主题（如网盘账号、同步任务等）直接往 tocGroups 里加一组即可，
// 各 section 的 id 保持全局唯一，支持 /docs#id 直达。
type TocSection = { id: string; label: string }
type TocGroup = { id: string; label: string; emoji: string; children: TocSection[] }

const tocGroups: TocGroup[] = [
  {
    id: 'quick-start-guide',
    label: '3 分钟开播指南',
    emoji: '🚀',
    children: [
      { id: 'quick-start', label: '4 步快速开播' },
    ],
  },
  {
    id: 'regex-guide',
    label: '正则重命名',
    emoji: '✨',
    children: [
      { id: 'regex', label: '总览' },
      { id: 'regex-modes', label: '三种使用模式' },
      { id: 'regex-basics', label: '正则入门（小白版）' },
      { id: 'magic-rules', label: '内置魔法规则' },
      { id: 'magic-variables', label: '魔法变量表' },
      { id: 'regex-examples', label: '实战示例' },
      { id: 'regex-tips', label: '常见问题与建议' },
    ],
  },
  {
    id: 'tmdb-guide',
    label: 'TMDB 智能重命名',
    emoji: '🎬',
    children: [
      { id: 'tmdb-overview', label: 'TMDB 设置总览' },
      { id: 'tmdb-variables', label: '模板变量表' },
      { id: 'tmdb-examples', label: '模板实战示例' },
      { id: 'tmdb-guessit', label: 'Guessit 兜底机制' },
    ],
  },
  {
    id: 'drama-offline-guide',
    label: '追剧与 115 离线',
    emoji: '📺',
    children: [
      { id: 'drama-completion', label: '追剧进度与「已完结」口径' },
      { id: 'offline-115', label: '115 离线直链、磁力订阅与广告过滤' },
    ],
  },
  {
    id: 'telegram-guide',
    label: 'Telegram 监控',
    emoji: '✈️',
    children: [
      { id: 'telegram-bot', label: 'Telegram 机器人自动捕获' },
      { id: 'telegram-mtproto', label: '个人账号群组监控（MTProto）' },
    ],
  },
  {
    id: 'library-ops-guide',
    label: '整理与媒体库健康',
    emoji: '🧹',
    children: [
      { id: 'identify-words', label: '片名纠正（5 种规则用法）' },
      { id: 'file-manager-organize', label: '目录浏览、一键整理/刮削与回滚' },
      { id: 'monitor-classify', label: '监控目录与分类规则' },
      { id: 'library-health', label: '媒体库健康分档巡检与 Emby 对账' },
    ],
  },
  {
    id: 'dl302-guide',
    label: '自研 302 / CAS / STRM',
    emoji: '🌐',
    children: [
      { id: 'dl302-overview', label: '概念速览（纯 Python 引擎）' },
      { id: 'external-playback', label: '外网播放三大方案保姆级教程' },
      { id: 'dl2-native', label: '自研 /dl2/ 8 盘播放与提速' },
      { id: 'cas-settings', label: '自研 CAS 秒传、自动化与跨盘搬运' },
      { id: 'strm-settings', label: 'STRM 参数与全量防护' },
      { id: 'proxy-settings', label: 'Emby/Jellyfin 8097 反代参数说明' },
    ],
  },
  {
    id: 'drive-guide',
    label: '网盘账号',
    emoji: '☁️',
    children: [
      { id: 'drive-paths', label: '三个路径配置的区别' },
      { id: 'drive-auth', label: '扫码/短信登录、回收站与定时清空' },
      { id: 'drive-openapi', label: '开放平台凭据、115 生活事件与统一协调中枢' },
    ],
  },
  {
    id: 'ai-agent-guide',
    label: 'AI 智能体助手',
    emoji: '🤖',
    children: [
      { id: 'ai-agent-overview', label: '配置与 30 项业务工具' },
      { id: 'ai-agent-safety', label: '三档安全分级与审批机制' },
    ],
  },
  {
    id: 'custom-plugin-guide',
    label: '自定义插件',
    emoji: '🧩',
    children: [
      { id: 'custom-plugins-upload', label: '上传插件与开发模板' },
      { id: 'custom-plugins-security', label: '5 层防瘫痪与防爆破护栏' },
    ],
  },
  {
    id: 'cache-guide',
    label: '缓存管理',
    emoji: '💾',
    children: [
      { id: 'cache-overview', label: '三类缓存说明' },
      { id: 'tmdb-cache', label: 'TMDB 缓存与定时刷新' },
    ],
  },
  {
    id: 'misc-guide',
    label: '通知与其他',
    emoji: '🔔',
    children: [
      { id: 'notifications', label: '通知渠道' },
      { id: 'transfer-settings', label: '转存设置' },
      { id: 'resource-search', label: '资源搜索' },
      { id: 'openlist', label: 'OpenList' },
    ],
  },
  {
    id: 'schedule-guide',
    label: '定时任务',
    emoji: '⏰',
    children: [
      { id: 'crontab', label: 'crontab 表达式' },
    ],
  },
  {
    id: 'troubleshooting-guide',
    label: '常见排障速查',
    emoji: '🛠️',
    children: [
      { id: 'troubleshooting', label: '5 大高频故障排查' },
    ],
  },
]

// 目录分组折叠状态：默认全部展开；hash 命中某组内条目时自动展开该组
const collapsedGroups = ref<Set<string>>(new Set())

function toggleGroup(groupId: string) {
  const next = new Set(collapsedGroups.value)
  if (next.has(groupId)) next.delete(groupId)
  else next.add(groupId)
  collapsedGroups.value = next
}

function groupOfSection(sectionId: string): string {
  for (const group of tocGroups) {
    if (group.id === sectionId) return group.id
    if (group.children.some((s) => s.id === sectionId)) return group.id
  }
  return ''
}

function scrollToHash(hash: string) {
  const id = String(hash || '').replace(/^#/, '')
  if (!id) return
  const groupId = groupOfSection(id)
  if (groupId && collapsedGroups.value.has(groupId)) {
    const next = new Set(collapsedGroups.value)
    next.delete(groupId)
    collapsedGroups.value = next
  }
  const el = document.getElementById(id)
  if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' })
}

onMounted(() => {
  nextTick(() => scrollToHash(route.hash))
})

watch(
  () => route.hash,
  (hash) => scrollToHash(hash),
)

function copyAnchor(id: string) {
  const url = `${window.location.origin}/docs#${id}`
  window.history.replaceState(null, '', `#${id}`)
  try {
    navigator.clipboard?.writeText(url)
  } catch {
    // clipboard 不可用时忽略，仅更新地址栏 hash
  }
}

// 内置规则说明（与后端 MagicRename.magic_regex / builtin_magic_regex_labels 对齐）
const builtinRuleDocs = [
  {
    key: '$TV_REGEX',
    name: '剧集集数（SxxExx）',
    usage: '从文件名中提取季号和集数，重命名为「S01E02.mp4」这种简洁格式。适合文件名里已带集数的剧集。',
    example: '「败犬女主.S02E03.1080p.mp4」→「S02E03.mp4」',
  },
  {
    key: '$TV_MAGIC',
    name: '通用视频命名',
    usage: '匹配所有常见视频文件，重命名为「任务名.SxxEyy.扩展名」。识别不到季号时默认 S01。追剧与监控整理均可用。',
    example: '「第3集.mp4」→「任务名.S01E3.mp4」',
  },
  {
    key: '$AUTO_MEDIA_TAGS',
    name: 'MoviePilot 自动保留画质与多版本（HDR/SDR/杜比分开）',
    usage: '自动识别原文件名中的分辨率、片源、HDR/SDR/杜比视界(DV)、帧率(60fps)、编码(H265)与音轨(Atmos)，自动拼接保留技术标签并清理多余点号，让多版本天然分开不冲突。追剧与监控整理均可用。',
    example: '「沙丘2.2160p.WEB-DL.DV.HDR.60fps.H265.Atmos.mkv」→「沙丘2.S01E01.2160p.WEB-DL.DV.HDR.60fps.H265.Atmos.mkv」',
  },
  {
    key: '$VARIETY_SLOT',
    name: '综艺 Emby 槽位统一命名（同步监控整理）',
    usage: '直接复用监控整理的 Emby 4 位槽位公式（期号×100+档位偏移），上/中/下/抢鲜/加更/纯享/先导片各自落入固定槽位，乱序补发绝不漂移，追剧与监控整理保持完全一致。',
    example: '「第3期上.mp4」→「任务名.S01E0301.第3期上.mp4」；「第3期加更版.mp4」→「任务名.S01E0340.第3期加更版.mp4」',
  },
  {
    key: '$SHOW_MAGIC',
    name: '综艺期数命名',
    usage: '匹配带「第x期」的综艺文件（自动排除纯享/加更/抢先/预告），重命名为「任务名.SxxEyy.第y期(上/中/下).扩展名」，序号自动递增。',
    example: '「xx综艺第5期上.mp4」→「任务名.S01E06.第5期上.mp4」',
  },
  {
    key: '$SHOW_PRO',
    name: '综艺期数命名（含日期）',
    usage: '和 $SHOW_MAGIC 类似，但文件名里带日期，格式为「序号.任务名.日期.第y期(上/中/下).扩展名」。',
    example: '「xx综艺20240102第5期.mp4」→「06.任务名.20240102.第5期.mp4」',
  },
  {
    key: '$BLACK_WORD',
    name: '黑名单过滤（仅筛选不改名）',
    usage: '只转存不含「纯享/加更/超前企划/训练室」等黑名单词的文件，不做重命名。',
    example: '「正片第1期.mp4」保留；「第1期纯享版.mp4」跳过',
  },
]

// 魔法变量说明（与后端 MagicRename.magic_variable 对齐）
const magicVariableDocs = [
  { name: '{TASKNAME}', desc: '任务名称', example: '任务叫「庆余年」→ 庆余年' },
  { name: '{EXT}', desc: '文件扩展名（不带点）', example: 'abc.mp4 → mp4' },
  { name: '{CHINESE}', desc: '文件名中第一段连续 2 个以上的中文', example: '「EP01庆余年.mp4」→ 庆余年' },
  { name: '{DATE}', desc: '日期，自动补全为 8 位数字', example: '「1.2期.mp4」→ 20260102' },
  { name: '{YEAR}', desc: '四位年份', example: '「2024.EP01.mp4」→ 2024' },
  { name: '{S}', desc: '季号数字（不带 S 前缀），识别不到则为空', example: 'S02E03 → 2' },
  { name: '{SXX}', desc: '带 S 前缀的季号，识别不到时默认 S01', example: 'S02E03 → S02；无季号 → S01' },
  { name: '{E}', desc: '集数/期数数字，按多种规则依次尝试识别', example: '「第12集」「E12」「EP12」→ 12' },
  { name: '{PART}', desc: '上/中/下等部分标识', example: '「第5期上」→ 上' },
  { name: '{VER}', desc: '「xx版」版本标识', example: '「精编版」→ 精编版' },
  { name: '{RES} / {SCREEN_SIZE}', desc: '分辨率（自动归一化 4K/UHD → 2160p）', example: '2160p / 1080p' },
  { name: '{HDR} / {EFFECT}', desc: '动态范围与特效（精准区分 DV / DV.HDR / HDR10+ / HDR / HLG / SDR）', example: 'DV.HDR / SDR' },
  { name: '{FPS}', desc: '帧率标记', example: '60fps / 120fps' },
  { name: '{SOURCE} / {EDITION}', desc: '片源与版本（REMUX / BluRay / WEB-DL / IMAX）', example: 'WEB-DL / IMAX.REMUX' },
  { name: '{VCODEC} / {ACODEC}', desc: '视频编码与音频编码', example: 'H265 / TrueHD.Atmos' },
  { name: '{GROUP}', desc: '发布/压制制作组', example: 'FRDS / HHWEB' },
  { name: '{MEDIA_TAGS}', desc: 'MoviePilot 风格自动组合格式标签（分辨率+片源+HDR/SDR/DV+帧率+编码+音轨，自动分开多版本）', example: '2160p.WEB-DL.DV.HDR.60fps.H265.DDP.Atmos' },
  { name: '{SLOT_E} / {PERIOD}', desc: '同步监控整理的综艺 4 位槽位集号与「第N期」标识', example: '0301 / 第3期' },
  { name: '{I} / {II} / {III}', desc: '自动递增序号，I 的个数决定补零位数；会接着目标目录里已有的序号继续编号', example: '{II} → 01、02、03…' },
]

// TMDB 重命名模板变量（与后端 guessit_fallback._build_guessit_tags / ctx 对齐）
const tmdbVariableDocs = [
  { name: '{title}', desc: 'TMDB 剧集/电影标题（已按语言设置本地化）', example: '庆余年' },
  { name: '{title_dot}', desc: '标题中的空格替换为点号', example: '庆余年 第二季 → 庆余年.第二季' },
  { name: '{season}', desc: '季号，两位补零', example: 'S02' },
  { name: '{episode}', desc: '集号，两位补零', example: 'E03' },
  { name: '{season_num}', desc: '季号数字（不补零）', example: '2' },
  { name: '{episode_num}', desc: '集号数字（不补零）', example: '3' },
  { name: '{year}', desc: '年份（电影为上映年，剧集/综艺为首播或匹配播出年）', example: '2025' },
  { name: '{air_date}', desc: '综艺/剧集匹配或解析出的播出日期（YYYY-MM-DD）', example: '2025-04-12' },
  { name: '{period}', desc: '综艺「第N期」期数（两位补零）', example: '05' },
  { name: '{part}', desc: '综艺上/中/下分段标记', example: '上' },
  { name: '{version_tag}', desc: '综艺版本词（加更版/纯享版/沉浸版/未删减等）', example: '加更版' },
  { name: '{variety_suffix}', desc: '自动合并分段与版本词（模板未显式使用时自动以「 - 后缀」追加，兼容 Emby 多版本）', example: '上.加更版' },
  { name: '{ep_title}', desc: 'TMDB 单集标题（按播出日期或期数命中 TMDB 时可用）', example: '春日限定特辑' },
  { name: '{ext}', desc: '扩展名（带点）', example: '.mp4' },
  { name: '{orig}', desc: '原始完整文件名（含扩展名）', example: '庆余年.S02E03.1080p.mp4' },
  { name: '{orig_base}', desc: '原始文件名（不含扩展名）', example: '庆余年.S02E03.1080p' },
  { name: '{orig_base_dot}', desc: '原始文件名（不含扩展名，空格转点）', example: '庆余年.S02E03.1080p' },
  { name: '{screen_size} / {videoFormat}', desc: '分辨率（4K/UHD 自动归一化为 2160p；监控整理与追剧通用）', example: '2160p / 1080p' },
  { name: '{hdr} / {dynamic_range} / {effect}', desc: '动态范围与特效（精准区分 DV / DV.HDR / HDR10+ / HDR / HLG / SDR，防多版本冲突）', example: 'DV.HDR / HDR10+ / SDR' },
  { name: '{fps} / {bit_depth}', desc: '帧率与色深标记', example: '60fps / 10bit' },
  { name: '{source} / {edition}', desc: '片源与特别版本（REMUX / BluRay / WEB-DL / IMAX）', example: 'WEB-DL / IMAX.BluRay' },
  { name: '{video_codec} / {videoCodec}', desc: '视频编码（统一归一化 H265 / H264 / AV1）', example: 'H265' },
  { name: '{audio_codec} / {audioCodec}', desc: '音频编码（含 Atmos / TrueHD / DTS-HD.MA / DDP）', example: 'TrueHD.Atmos / DDP.Atmos' },
  { name: '{release_group} / {resourceTeam}', desc: '制作/发布组', example: 'FRDS / HHWEB' },
  { name: '{media_tags}', desc: 'MoviePilot 风格全自动组合画质标签（分辨率+片源+HDR/SDR/DV+帧率+编码+音轨，监控整理与追剧双端同步识别）', example: '2160p.WEB-DL.DV.HDR.60fps.H265.DDP.Atmos' },
  { name: '{audio_codec}', desc: '音频编码', example: 'AAC' },
  { name: '{audio_channels}', desc: '声道数', example: '5.1' },
  { name: '{release_group}', desc: '压制组', example: 'Group' },
  { name: '{container}', desc: '容器格式', example: 'mp4' },
  { name: '{language}', desc: '语言', example: '中文' },
  { name: '{subtitle_language}', desc: '字幕语言', example: '简中' },
  { name: '{other}', desc: '其他标签（HDR 等）', example: 'HDR' },
  { name: '{tags} / {tags_dot}', desc: '上述媒体标签用点号拼接', example: '1080p.Web.H.265' },
  { name: '{tags_space}', desc: '上述媒体标签用空格拼接', example: '1080p Web H.265' },
]

const tmdbTemplateExamples = [
  {
    name: '标准剧集（默认）',
    tpl: '{title}.S{season}E{episode}{ext}',
    result: '庆余年.S02E03.mp4',
  },
  {
    name: '剧集带分辨率',
    tpl: '{title}.S{season}E{episode}.{screen_size}{ext}',
    result: '庆余年.S02E03.1080p.mp4',
  },
  {
    name: '剧集带完整标签',
    tpl: '{title}.S{season}E{episode}.{tags_dot}{ext}',
    result: '庆余年.S02E03.1080p.Web.H.265.mp4',
  },
  {
    name: '电影（默认）',
    tpl: '{title_dot}.{year}{ext}',
    result: '流浪地球.2.2023.mp4',
  },
  {
    name: '电影带分辨率',
    tpl: '{title_dot}.{year}.{screen_size}{ext}',
    result: '流浪地球.2.2023.2160p.mp4',
  },
]

// crontab 常用示例
const cronExamples = [
  { expr: '0 */6 * * *', desc: '每 6 小时执行一次（0 点、6 点、12 点、18 点）' },
  { expr: '30 8 * * *', desc: '每天早上 8:30 执行' },
  { expr: '0 9,21 * * *', desc: '每天 9:00 和 21:00 各执行一次' },
  { expr: '0 22 * * 5', desc: '每周五晚上 22:00 执行' },
  { expr: '*/30 18-23 * * *', desc: '每天 18 点到 23 点之间，每 30 分钟执行一次' },
  { expr: '0 4 1 * *', desc: '每月 1 号凌晨 4 点执行' },
]
</script>

<template>
  <div class="mx-auto max-w-6xl px-4 py-6 md:px-8">
    <!-- Page header -->
    <div class="mb-6 flex items-center gap-3">
      <div class="flex h-10 w-10 items-center justify-center rounded-xl bg-[hsl(var(--primary))]/10">
        <BookOpen class="h-5 w-5 text-[hsl(var(--primary))]" />
      </div>
      <div>
        <h1 class="text-xl font-bold text-[hsl(var(--foreground))]">用户手册与功能说明</h1>
        <p class="text-xs text-[hsl(var(--muted-foreground))]">
          覆盖 3 分钟开播指南、纯 Python 自研 302/CAS/WebDAV、签名锚点与伴随字幕镜像、115 生活事件与统一变更协调中枢、自适应监控整理、AI 智能体助手与排障速查（同步至 v2.57.0），点击标题旁 🔗 可复制直达链接
        </p>
      </div>
    </div>

    <div class="flex flex-col gap-6 lg:flex-row">
      <!-- TOC -->
      <nav class="lg:w-56 lg:flex-shrink-0">
        <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3 shadow-sm lg:sticky lg:top-4 lg:max-h-[calc(100dvh-9rem)] lg:overflow-y-auto lg:overscroll-contain">
          <div class="mb-2 px-2 text-xs font-semibold uppercase tracking-wide text-[hsl(var(--muted-foreground))]">目录</div>
          <div class="space-y-1">
            <div v-for="group in tocGroups" :key="group.id">
              <!-- 分组标题：点击折叠/展开 -->
              <button
                class="flex w-full items-center justify-between rounded-md px-2 py-1.5 text-sm font-medium text-[hsl(var(--foreground))] transition-colors hover:bg-[hsl(var(--accent))]"
                @click="toggleGroup(group.id)"
              >
                <span class="flex items-center gap-1.5">
                  <span>{{ group.emoji }}</span>
                  {{ group.label }}
                </span>
                <ChevronDown
                  class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))] transition-transform"
                  :class="collapsedGroups.has(group.id) ? '-rotate-90' : ''"
                />
              </button>
              <!-- 组内条目 -->
              <div v-if="!collapsedGroups.has(group.id)" class="mt-0.5 flex flex-wrap gap-1 lg:ml-3 lg:flex-col lg:gap-0.5 lg:border-l lg:border-[hsl(var(--border))] lg:pl-2">
                <a
                  v-for="item in group.children"
                  :key="item.id"
                  :href="`#${item.id}`"
                  class="rounded-md px-2 py-1 text-sm text-[hsl(var(--muted-foreground))] transition-colors hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--accent-foreground))]"
                  :class="route.hash === `#${item.id}` ? 'bg-[hsl(var(--accent))] text-[hsl(var(--accent-foreground))]' : ''"
                >
                  {{ item.label }}
                </a>
              </div>
            </div>
          </div>
        </div>
      </nav>

      <!-- Content -->
      <div class="min-w-0 flex-1 space-y-6">
        <!-- ================= 章节：3 分钟开播指南 ================= -->
        <div id="quick-start-guide" class="flex scroll-mt-4 items-center gap-2 pt-1">
          <h2 class="text-lg font-bold text-[hsl(var(--foreground))]">🚀 3 分钟开播指南</h2>
          <div class="h-px flex-1 bg-[hsl(var(--border))]" />
        </div>

        <section id="quick-start" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🎬 4 步完成首次开播（新手最短路径）
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('quick-start')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="grid gap-3 sm:grid-cols-2 text-sm">
            <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] p-3.5 space-y-1.5">
              <div class="font-semibold text-[hsl(var(--foreground))]">① 扫码绑定第 1 个网盘</div>
              <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                前往 <router-link to="/drives" class="font-medium text-[hsl(var(--primary))] hover:underline">网盘账号</router-link>，支持夸克 / UC / 115 / 天翼 / 阿里云盘直接扫码（免 F12 抓包），天翼 / 移动 / 光鸭支持短信验证码登录；选好「默认影视库根目录」即可。
              </p>
            </div>
            <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] p-3.5 space-y-1.5">
              <div class="font-semibold text-[hsl(var(--foreground))]">② 填写 TMDB API Key</div>
              <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                前往 <router-link to="/settings?section=engines&sub=tmdb" class="font-medium text-[hsl(var(--primary))] hover:underline">设置 → 引擎设置</router-link> 填入免费申请的 TMDB API Key（国内网络若超时可顺手开启 HTTP 代理或镜像站），解锁精准识别、追剧日历与海报墙。
              </p>
            </div>
            <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] p-3.5 space-y-1.5">
              <div class="font-semibold text-[hsl(var(--foreground))]">③ 开启并生成 STRM</div>
              <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                前往 <router-link to="/drives/strm" class="font-medium text-[hsl(var(--primary))] hover:underline">STRM 同步</router-link>，确认 STRM 前缀与输出目录（默认 <code class="rounded bg-[hsl(var(--muted))] px-1">/strm</code>），点击一次「全量同步」即可在本地生成零体积 <code class="rounded bg-[hsl(var(--muted))] px-1">.strm</code> 索引。
              </p>
            </div>
            <div class="rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] p-3.5 space-y-1.5">
              <div class="font-semibold text-[hsl(var(--foreground))]">④ 接入播放器直接看片</div>
              <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                Emby / Jellyfin / 飞牛影视直接挂载容器 <code class="rounded bg-[hsl(var(--muted))] px-1">/strm</code> 目录；Infuse / VidHub / SenPlayer 等直连播放器可直接挂载 <code class="rounded bg-[hsl(var(--muted))] px-1">/dav/</code> WebDAV 享受 302 原画直连。
              </p>
            </div>
          </div>
        </section>

        <!-- ================= 章节：正则重命名 ================= -->
        <div id="regex-guide" class="flex scroll-mt-4 items-center gap-2 pt-1">
          <h2 class="text-lg font-bold text-[hsl(var(--foreground))]">✨ 正则重命名</h2>
          <div class="h-px flex-1 bg-[hsl(var(--border))]" />
        </div>

        <!-- ===== 正则总览 ===== -->
        <section id="regex" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            📌 总览
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('regex')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <p>
              追剧任务里有两个和正则相关的输入框：<strong>匹配正则（pattern）</strong> 和 <strong>替换字符串（replace）</strong>。
              简单记：<strong>pattern 决定「转存哪些文件」，replace 决定「转存后叫什么名字」</strong>。
            </p>
            <ul class="list-disc space-y-1 pl-5 text-[hsl(var(--muted-foreground))]">
              <li>系统会拿 pattern 去匹配分享里的每个文件名，<strong>匹配不上的文件直接跳过</strong>（不转存）。</li>
              <li>匹配上的文件，如果填了 replace，就按 replace 生成新文件名；replace 里可以用 <code class="rounded bg-[hsl(var(--muted))] px-1">\1</code> 引用 pattern 括号里捕获的内容，也可以用 <a href="#magic-variables" class="text-[hsl(var(--primary))] hover:underline">魔法变量</a>。</li>
              <li>不想自己写？pattern 直接填内置规则的 key（如 <code class="rounded bg-[hsl(var(--muted))] px-1">$TV_REGEX</code>），replace 留空即可套用<a href="#magic-rules" class="text-[hsl(var(--primary))] hover:underline">内置魔法规则</a>。任务编辑页的「内置规则」下拉框就是干这个的。</li>
              <li>正则语法为 Python <code class="rounded bg-[hsl(var(--muted))] px-1">re</code> 模块语法，反向引用写 <code class="rounded bg-[hsl(var(--muted))] px-1">\1</code>（不是 <code class="rounded bg-[hsl(var(--muted))] px-1">$1</code>）。</li>
            </ul>
          </div>
        </section>

        <!-- ===== 三种模式 ===== -->
        <section id="regex-modes" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🔀 三种使用模式
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('regex-modes')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="overflow-x-auto rounded-lg border border-[hsl(var(--border))]">
            <table class="w-full min-w-[560px] text-sm">
              <thead class="bg-[hsl(var(--muted))]/60">
                <tr>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">pattern</th>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">replace</th>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">效果</th>
                </tr>
              </thead>
              <tbody class="text-[hsl(var(--foreground))]">
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2">留空</td>
                  <td class="px-3 py-2">留空</td>
                  <td class="px-3 py-2">全部文件按原名转存。若任务关联了 TMDB 且未关闭智能重命名，会自动用 guessit 识别剧集并按模板重命名（智能兜底）。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2">填写</td>
                  <td class="px-3 py-2">留空</td>
                  <td class="px-3 py-2"><strong>仅筛选模式</strong>：只转存 pattern 匹配到的文件，不改名。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2">填写</td>
                  <td class="px-3 py-2">填写</td>
                  <td class="px-3 py-2"><strong>筛选 + 重命名</strong>：匹配到的文件按 replace 模板改名后转存。</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p class="mt-3 text-xs text-[hsl(var(--muted-foreground))]">
            注：pattern 填内置规则 key（如 $TV_REGEX）且 replace 留空时，自动使用该内置规则的 replace，属于「筛选 + 重命名」模式。
          </p>
        </section>

        <!-- ===== 正则入门 ===== -->
        <section id="regex-basics" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🧑‍🏫 正则入门（小白版）
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('regex-basics')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <p class="mb-3 text-sm text-[hsl(var(--muted-foreground))]">正则就是「文件名的搜索规则」。记住下面这几个符号，90% 的场景就够用了：</p>
          <div class="overflow-x-auto rounded-lg border border-[hsl(var(--border))]">
            <table class="w-full min-w-[560px] text-sm">
              <thead class="bg-[hsl(var(--muted))]/60">
                <tr>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">写法</th>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">意思</th>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">例子</th>
                </tr>
              </thead>
              <tbody class="text-[hsl(var(--foreground))]">
                <tr class="border-t border-[hsl(var(--border))]"><td class="px-3 py-2 font-mono">.</td><td class="px-3 py-2">任意一个字符</td><td class="px-3 py-2 font-mono text-xs">a.c 可匹配 abc、a1c</td></tr>
                <tr class="border-t border-[hsl(var(--border))]"><td class="px-3 py-2 font-mono">\d</td><td class="px-3 py-2">一个数字（0-9）</td><td class="px-3 py-2 font-mono text-xs">\d\d 匹配 01、12</td></tr>
                <tr class="border-t border-[hsl(var(--border))]"><td class="px-3 py-2 font-mono">+ / * / ?</td><td class="px-3 py-2">前面的内容重复 1 次以上 / 0 次以上 / 0 或 1 次</td><td class="px-3 py-2 font-mono text-xs">\d+ 匹配 3、42、100</td></tr>
                <tr class="border-t border-[hsl(var(--border))]"><td class="px-3 py-2 font-mono">.*</td><td class="px-3 py-2">任意长度的任意内容（最常用的「随便什么」）</td><td class="px-3 py-2 font-mono text-xs">第.*集 匹配「第3集」「第12集」</td></tr>
                <tr class="border-t border-[hsl(var(--border))]"><td class="px-3 py-2 font-mono">( )</td><td class="px-3 py-2">分组捕获，把括号里匹配到的内容「存下来」，在 replace 里用 \1、\2 取出</td><td class="px-3 py-2 font-mono text-xs">第(\d+)集 → replace 里 \1 就是集数</td></tr>
                <tr class="border-t border-[hsl(var(--border))]"><td class="px-3 py-2 font-mono">[ ]</td><td class="px-3 py-2">方括号内任选一个字符</td><td class="px-3 py-2 font-mono text-xs">[Ee]p 匹配 Ep、ep</td></tr>
                <tr class="border-t border-[hsl(var(--border))]"><td class="px-3 py-2 font-mono">(a|b)</td><td class="px-3 py-2">a 或 b</td><td class="px-3 py-2 font-mono text-xs">\.(mp4|mkv) 匹配 .mp4 或 .mkv</td></tr>
                <tr class="border-t border-[hsl(var(--border))]"><td class="px-3 py-2 font-mono">^ / $</td><td class="px-3 py-2">开头 / 结尾</td><td class="px-3 py-2 font-mono text-xs">\.mp4$ 表示以 .mp4 结尾</td></tr>
                <tr class="border-t border-[hsl(var(--border))]"><td class="px-3 py-2 font-mono">\.</td><td class="px-3 py-2">真正的点号（. 是特殊符号，要加 \ 转义；( ) [ ] 同理）</td><td class="px-3 py-2 font-mono text-xs">\.mp4 匹配 .mp4</td></tr>
                <tr class="border-t border-[hsl(var(--border))]"><td class="px-3 py-2 font-mono">^(?!.*词)</td><td class="px-3 py-2">排除：不含某个词才匹配（进阶但很实用）</td><td class="px-3 py-2 font-mono text-xs">^(?!.*预告).* 排除带「预告」的文件</td></tr>
              </tbody>
            </table>
          </div>
          <div class="mt-3 rounded-lg bg-[hsl(var(--muted))]/40 p-3 text-sm text-[hsl(var(--muted-foreground))]">
            💡 一个完整例子：文件名「庆余年 第03集.mp4」，pattern 写
            <code class="rounded bg-[hsl(var(--muted))] px-1 font-mono text-xs">第(\d+)集.*\.(mp4|mkv)</code>，
            replace 写 <code class="rounded bg-[hsl(var(--muted))] px-1 font-mono text-xs">E\1.\2</code>，
            结果就是「E03.mp4」——\1 取到了 03，\2 取到了 mp4。
          </div>
        </section>

        <!-- ===== 内置规则 ===== -->
        <section id="magic-rules" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🪄 内置魔法规则
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('magic-rules')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <p class="mb-3 text-sm text-[hsl(var(--muted-foreground))]">
            在 pattern 输入框里直接填下面的 key（replace 留空）即可套用。也可以在
            「设置 → 重命名规则」里覆盖内置规则、添加自定义规则（自定义 key 需以 $ 开头）。
          </p>
          <div class="space-y-3">
            <div v-for="rule in builtinRuleDocs" :key="rule.key" class="rounded-lg border border-[hsl(var(--border))] p-3">
              <div class="mb-1 flex flex-wrap items-center gap-2">
                <code class="rounded bg-[hsl(var(--primary))]/10 px-1.5 py-0.5 font-mono text-xs font-semibold text-[hsl(var(--primary))]">{{ rule.key }}</code>
                <span class="text-sm font-medium text-[hsl(var(--foreground))]">{{ rule.name }}</span>
              </div>
              <p class="text-sm text-[hsl(var(--muted-foreground))]">{{ rule.usage }}</p>
              <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">例：{{ rule.example }}</p>
            </div>
          </div>
        </section>

        <!-- ===== 魔法变量 ===== -->
        <section id="magic-variables" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🧩 魔法变量表（用在 replace 里）
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('magic-variables')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <p class="mb-3 text-sm text-[hsl(var(--muted-foreground))]">
            replace 模板里可以直接写这些占位符，系统会从<strong>原文件名</strong>里自动提取对应内容填进去；提取不到时替换为空（{SXX} 例外，默认 S01）。
          </p>
          <div class="overflow-x-auto rounded-lg border border-[hsl(var(--border))]">
            <table class="w-full min-w-[560px] text-sm">
              <thead class="bg-[hsl(var(--muted))]/60">
                <tr>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">变量</th>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">含义</th>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">示例</th>
                </tr>
              </thead>
              <tbody class="text-[hsl(var(--foreground))]">
                <tr v-for="mv in magicVariableDocs" :key="mv.name" class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-mono text-xs font-semibold">{{ mv.name }}</td>
                  <td class="px-3 py-2">{{ mv.desc }}</td>
                  <td class="px-3 py-2 text-xs text-[hsl(var(--muted-foreground))]">{{ mv.example }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>

        <!-- ===== 实战示例 ===== -->
        <section id="regex-examples" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            📚 实战示例
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('regex-examples')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-4 text-sm">
            <div>
              <p class="font-medium text-[hsl(var(--foreground))]">1. 只转存 mp4，不改名（仅筛选）</p>
              <p class="mt-1 font-mono text-xs text-[hsl(var(--muted-foreground))]">pattern：\.mp4$　　replace：留空</p>
            </div>
            <div>
              <p class="font-medium text-[hsl(var(--foreground))]">2. 排除预告和花絮</p>
              <p class="mt-1 font-mono text-xs text-[hsl(var(--muted-foreground))]">pattern：^(?!.*预告)(?!.*花絮).*\.(mp4|mkv)$　　replace：留空</p>
            </div>
            <div>
              <p class="font-medium text-[hsl(var(--foreground))]">3. 「第x集」重命名为标准剧集格式</p>
              <p class="mt-1 font-mono text-xs text-[hsl(var(--muted-foreground))]">pattern：.*第(\d+)集.*\.(mp4|mkv)　　replace：{TASKNAME}.S01E\1.\2</p>
              <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">「庆余年 第3集 4K.mp4」→「庆余年.S01E3.mp4」</p>
            </div>
            <div>
              <p class="font-medium text-[hsl(var(--foreground))]">4. 全用魔法变量，不写捕获组</p>
              <p class="mt-1 font-mono text-xs text-[hsl(var(--muted-foreground))]">pattern：.*\.(mp4|mkv)$　　replace：{TASKNAME}.{SXX}E{E}.{EXT}</p>
              <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">季号、集数、扩展名都由系统从原文件名自动识别。</p>
            </div>
            <div>
              <p class="font-medium text-[hsl(var(--foreground))]">5. 综艺按期数自动编号</p>
              <p class="mt-1 font-mono text-xs text-[hsl(var(--muted-foreground))]">pattern：$SHOW_MAGIC　　replace：留空</p>
              <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">或自定义 replace：{TASKNAME}.S01E{II}.第{E}期{PART}.{EXT}，其中 {II} 会接着已保存的最大序号继续编号。</p>
            </div>
          </div>
        </section>

        <!-- ===== 常见问题 ===== -->
        <section id="regex-tips" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            💡 常见问题与建议
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('regex-tips')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <ul class="list-disc space-y-2 pl-5 text-sm text-[hsl(var(--muted-foreground))]">
            <li><strong class="text-[hsl(var(--foreground))]">先预览再保存</strong>：任务创建/编辑页有「预览」功能，能直接看到每个文件筛选、重命名后的结果，强烈建议每次改完正则先预览。</li>
            <li><strong class="text-[hsl(var(--foreground))]">别忘了扩展名</strong>：replace 结尾记得带上 <code class="rounded bg-[hsl(var(--muted))] px-1">.{EXT}</code> 或捕获组（如 \2），否则新文件名没有后缀。</li>
            <li><strong class="text-[hsl(var(--foreground))]">「忽略扩展名」开关</strong>：勾选后判断文件是否已存在时不比较扩展名，可避免同一集的 mp4/mkv 重复转存。</li>
            <li><strong class="text-[hsl(var(--foreground))]">重命名冲突</strong>：多个文件重命名后目标名相同时，系统只保留体积最大的那个，其余跳过。</li>
            <li><strong class="text-[hsl(var(--foreground))]">测试正则</strong>：「设置 → 重命名规则」的编辑弹窗里有测试面板，可输入文件名实时验证。</li>
            <li><strong class="text-[hsl(var(--foreground))]">替换写法</strong>：反向引用用 <code class="rounded bg-[hsl(var(--muted))] px-1">\1</code>（Python 风格），不要写成 $1。</li>
          </ul>
        </section>

        <!-- ================= 章节：TMDB 智能重命名 ================= -->
        <div id="tmdb-guide" class="flex scroll-mt-4 items-center gap-2 pt-2">
          <h2 class="text-lg font-bold text-[hsl(var(--foreground))]">🎬 TMDB 智能重命名</h2>
          <div class="h-px flex-1 bg-[hsl(var(--border))]" />
        </div>

        <!-- ===== TMDB 设置总览 ===== -->
        <section id="tmdb-overview" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🎬 TMDB 设置总览
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('tmdb-overview')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <p>
              TMDB（The Movie Database）用于<strong>影视元数据刮削、海报获取和智能重命名</strong>。
              基础连接参数在「系统设置 → TMDB、搜源与 AI → TMDB 设置」中配置，重命名模板则在「系统设置 → 识别与命名 → 输出命名风格」统一维护。各参数说明：
            </p>
            <ul class="list-disc space-y-1 pl-5 text-[hsl(var(--muted-foreground))]">
              <li><strong class="text-[hsl(var(--foreground))]">API Key</strong>：TMDB 开放平台的密钥，免费注册即可获取。未设置时 TMDB 相关功能（海报、智能重命名、影视发现）不可用。</li>
              <li><strong class="text-[hsl(var(--foreground))]">语言</strong>：刮削元数据（标题、简介）使用的语言，默认 zh-CN（中文）。</li>
              <li><strong class="text-[hsl(var(--foreground))]">海报语言</strong>：优先获取的海报语言，默认 zh-CN。无对应语言海报时自动回退英文。</li>
              <li><strong class="text-[hsl(var(--foreground))]">启用 Guessit 兜底重命名</strong>：当任务关联了 TMDB 但没有配置正则时，用 Guessit 解析文件名并按模板重命名（见下方说明）。关闭后未配正则的文件按原名转存。</li>
              <li><strong class="text-[hsl(var(--foreground))]">剧集 / 电影重命名模板</strong>：位于「系统设置 → 识别与命名 → 输出命名风格」，用于 Guessit 兜底重命名，支持<a href="#tmdb-variables" class="text-[hsl(var(--primary))] hover:underline">模板变量</a>。</li>
            </ul>
          </div>
        </section>

        <!-- ===== TMDB 模板变量表 ===== -->
        <section id="tmdb-variables" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🧩 TMDB 模板变量表
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('tmdb-variables')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <p class="mb-3 text-sm text-[hsl(var(--muted-foreground))]">
            在「系统设置 → 识别与命名 → 输出命名风格」的<strong>剧集 / 电影重命名模板</strong>中可直接写这些占位符。
            标题、季号、集号、年份来自 TMDB 元数据；分辨率、编码等标签由 Guessit 从原文件名识别，识别不到时替换为空。
          </p>
          <div class="overflow-x-auto rounded-lg border border-[hsl(var(--border))]">
            <table class="w-full min-w-[560px] text-sm">
              <thead class="bg-[hsl(var(--muted))]/60">
                <tr>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">变量</th>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">含义</th>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">示例</th>
                </tr>
              </thead>
              <tbody class="text-[hsl(var(--foreground))]">
                <tr v-for="mv in tmdbVariableDocs" :key="mv.name" class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-mono text-xs font-semibold">{{ mv.name }}</td>
                  <td class="px-3 py-2">{{ mv.desc }}</td>
                  <td class="px-3 py-2 text-xs text-[hsl(var(--muted-foreground))]">{{ mv.example }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p class="mt-3 text-xs text-[hsl(var(--muted-foreground))]">
            注：模板中若未包含 <code class="rounded bg-[hsl(var(--muted))] px-1">{ext}</code>，系统会自动在末尾补上扩展名。
          </p>
        </section>

        <!-- ===== TMDB 模板示例 ===== -->
        <section id="tmdb-examples" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            📚 TMDB 模板实战示例
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('tmdb-examples')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-4 text-sm">
            <div v-for="ex in tmdbTemplateExamples" :key="ex.name">
              <p class="font-medium text-[hsl(var(--foreground))]">{{ ex.name }}</p>
              <p class="mt-1 font-mono text-xs text-[hsl(var(--muted-foreground))]">模板：{{ ex.tpl }}</p>
              <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">结果：<span class="font-mono text-[hsl(var(--foreground))]">{{ ex.result }}</span></p>
            </div>
          </div>
        </section>

        <!-- ===== Guessit 兜底机制 ===== -->
        <section id="tmdb-guessit" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🔁 Guessit 兜底重命名机制
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('tmdb-guessit')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <p>Guessit 是一个从文件名中识别剧集信息的库。当满足以下<strong>全部条件</strong>时触发兜底重命名：</p>
            <ul class="list-disc space-y-1 pl-5 text-[hsl(var(--muted-foreground))]">
              <li>任务已关联 TMDB（选择了剧集/电影）；</li>
              <li>任务<strong>没有配置</strong>匹配正则（pattern）和替换字符串（replace）；</li>
              <li>「启用 Guessit 兜底重命名」开关开启；</li>
              <li>文件是视频文件（非视频文件跳过，保持原名）。</li>
            </ul>
            <p class="text-[hsl(var(--muted-foreground))]">
              触发后：Guessit 从原文件名解析季号/集号，<strong>标题优先使用 TMDB 元数据</strong>（保证与媒体库一致），
              再套用「系统设置 → 识别与命名 → 输出命名风格」中的模板生成新文件名。若 TMDB 无法提供季信息且文件名也识别不出季号，
              会尝试用 TMDB 的季列表映射；仍无法确定时该剧集文件保持原名。
            </p>
            <div class="rounded-lg bg-[hsl(var(--muted))]/40 p-3 text-[hsl(var(--muted-foreground))]">
              💡 优先级：<strong class="text-[hsl(var(--foreground))]">配置了正则 → 按正则重命名</strong>；
              <strong class="text-[hsl(var(--foreground))]">未配置正则 + 关联 TMDB → Guessit 兜底</strong>；
              <strong class="text-[hsl(var(--foreground))]">未配置正则 + 未关联 TMDB → 原名转存</strong>。
            </div>
          </div>
        </section>

        <!-- ================= 章节：追剧与 115 离线 ================= -->
        <div id="drama-offline-guide" class="flex scroll-mt-4 items-center gap-2 pt-2">
          <h2 class="text-lg font-bold text-[hsl(var(--foreground))]">📺 追剧与 115 离线下载</h2>
          <div class="h-px flex-1 bg-[hsl(var(--border))]" />
        </div>

        <section id="drama-completion" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            📺 追剧进度、TMDB 识别与「已完结」精准口径
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('drama-completion')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <ul class="list-disc space-y-1.5 pl-5 text-sm text-[hsl(var(--muted-foreground))]">
            <li><strong class="text-[hsl(var(--foreground))]">TMDB 全类型搜索与零链接订阅</strong>：新建/编辑追剧任务搜索 TMDB 时默认同时检索<strong>电影 + 剧集</strong>（带类型徽章），选中后自动识别并同步视频类型；支持不填分享链接直接建任务，开启自动搜源后定时从已启用搜索源回填。</li>
            <li><strong class="text-[hsl(var(--foreground))]">「已完结」精准分组口径</strong>：电影需 TMDB 已上映（<code class="rounded bg-[hsl(var(--muted))] px-1">Released</code>）且已实际转存/入库，剧集需 TMDB 已完结且已追齐至最新集，才会归入「已完结」分组。尚未搜到资源转存的已上映电影会显示<strong>「已上映」</strong>、未追齐的完结剧显示<strong>「全集已出」</strong>，均留在「进行中」，且不会被顶部「停止已完结任务」误停。</li>
            <li><strong class="text-[hsl(var(--foreground))]">自动搜源触发策略与巡检冷却（v2.39.9）</strong>：支持 4 种触发策略——<strong>「仅缺源或封禁时触发」</strong>（已有正常链接时跳过定时搜源，最省搜源额度）、<strong>「落后新集时触发」</strong>（巡检先比对快照/媒体库进度与 TMDB 最新已播集，已追平自动跳过）、<strong>「定时 + 缺源/封禁时均触发」</strong>与<strong>「按周期定时巡检新集」</strong>；并支持单任务配置<strong>巡检冷却间隔</strong>（默认 3 小时，可选 15 分钟～24 小时；缺源或链接封禁时豁免冷却立即补救）。实际转存周期仍由任务内「更新日模式（自动按 TMDB 播出日 / 手动星期）+ 顶部全局定时调度」控制。</li>
            <li><strong class="text-[hsl(var(--foreground))]">进度快照与「刷新进度快照」</strong>：每次追剧任务正常执行完成后会自动刷新该任务的保存目录快照与已存集数（目录被监控整理移走时自动回退读取媒体库缓存）；顶栏「刷新进度快照」按钮仅在手动改了网盘文件或批量新建任务尚未跑过时按需点击即可。</li>
            <li><strong class="text-[hsl(var(--foreground))]">综艺命名与重命名规则全站同源</strong>：追剧任务直接同步监控整理的综艺命名策略（Emby 4 位槽位 <code class="rounded bg-[hsl(var(--muted))] px-1">slot</code> / 每文件 / 每期）与加更/衍生版策略（同季 / <code class="rounded bg-[hsl(var(--muted))] px-1">Season 00</code> / 排除），并共用「设置 → 重命名正则规则」与内置 <code class="rounded bg-[hsl(var(--muted))] px-1">$AUTO_MEDIA_TAGS</code> / <code class="rounded bg-[hsl(var(--muted))] px-1">$VARIETY_SLOT</code>。</li>
            <li><strong class="text-[hsl(var(--foreground))]">分享预览逐项勾选与卡片/列表双视图（v2.39.10）</strong>：打开分享链接预览弹窗可直接勾选任意文件，点击底部<strong>「仅转存选中 (N)」</strong>执行一次性精准转存（不影响任务持久化配置）或点<strong>「从第 X 集起追」</strong>一键填充 <code class="rounded bg-[hsl(var(--muted))] px-1">only_after_episode</code>；追剧页顶栏支持切换<strong>「卡片 | 列表」</strong>双视图，任务较多时列表模式可高密度单行速览。</li>
            <li><strong class="text-[hsl(var(--foreground))]">订阅完成后自动删除</strong>：每个追剧任务可单独开启「订阅完成后自动删除任务」；无论通过单卡运行、全部运行、定时调度还是「停止已完结」触发，只要确认已完成转存即自动清理该订阅任务（保留网盘文件与 STRM）。</li>
          </ul>
        </section>

        <section id="offline-115" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🧲 115 离线下载（含 HTTP 直链）、磁力订阅与广告过滤
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('offline-115')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <ul class="list-disc space-y-1.5 pl-5 text-sm text-[hsl(var(--muted-foreground))]">
            <li><strong class="text-[hsl(var(--foreground))]">支持协议（按网盘能力区分）</strong>：115 网盘已全面支持 <code class="rounded bg-[hsl(var(--muted))] px-1">magnet:?</code>、<code class="rounded bg-[hsl(var(--muted))] px-1">http://</code>、<code class="rounded bg-[hsl(var(--muted))] px-1">https://</code>、<code class="rounded bg-[hsl(var(--muted))] px-1">ed2k://</code>、<code class="rounded bg-[hsl(var(--muted))] px-1">ftp://</code> 直链离线（自动拦截空主机与 <code class="rounded bg-[hsl(var(--muted))] px-1">localhost</code>/回环地址）；每 5 分钟自动轮询进度。</li>
            <li><strong class="text-[hsl(var(--foreground))]">离线广告文件自动过滤</strong>：可在离线下载页配置屏蔽扩展名（如 <code class="rounded bg-[hsl(var(--muted))] px-1">.url/.html/.apk</code>）、屏蔽关键词、自定义正则、最小视频体积与小文本清理，支持先预演再执行；离线完成后自动过滤广告并唤醒同目录离线监控源整理入库。</li>
            <li><strong class="text-[hsl(var(--foreground))]">磁力 RSS / Torznab 订阅源</strong>：内置常见磁力 RSS 与 Torznab 预设，按关键词、包含/排除正则、文件大小范围定时抓取并按 <code class="rounded bg-[hsl(var(--muted))] px-1">info_hash</code> 幂等去重推送至 115 离线队列。</li>
          </ul>
        </section>

        <!-- ================= 章节：Telegram 机器人与群组监控 ================= -->
        <div id="telegram-guide" class="flex scroll-mt-4 items-center gap-2 pt-2">
          <h2 class="text-lg font-bold text-[hsl(var(--foreground))]">✈️ Telegram 机器人与群组监控</h2>
          <div class="h-px flex-1 bg-[hsl(var(--border))]" />
        </div>

        <section id="telegram-bot" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🤖 Telegram 机器人自动捕获
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('telegram-bot')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <ul class="list-disc space-y-1.5 pl-5 text-sm text-[hsl(var(--muted-foreground))]">
            <li>在顶栏「追剧 → Telegram 监控」配置 <code class="rounded bg-[hsl(var(--muted))] px-1">Bot Token</code>、管理员 User ID 与允许捕获的群组/频道 ID（填 <code class="rounded bg-[hsl(var(--muted))] px-1">*</code> 允许全部进群），支持自定义 API Host 反代与 SOCKS5/HTTP 代理。</li>
            <li>私聊发送或群组转发含磁力/网盘分享链接（115/夸克/天翼/阿里/123/UC 等）的帖子时，自动按包含/排除关键词过滤，磁力推给 115 离线、网盘分享链立即创建转存，并可选在聊天内回复执行结果。</li>
          </ul>
        </section>

        <section id="telegram-mtproto" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            📡 个人账号群组监控（MTProto）
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('telegram-mtproto')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <ul class="list-disc space-y-1.5 pl-5 text-sm text-[hsl(var(--muted-foreground))]">
            <li>镜像已内置 <code class="rounded bg-[hsl(var(--muted))] px-1">telethon</code>：填写从 <code class="rounded bg-[hsl(var(--muted))] px-1">my.telegram.org</code> 申请的 <code class="rounded bg-[hsl(var(--muted))] px-1">api_id</code> / <code class="rounded bg-[hsl(var(--muted))] px-1">api_hash</code> 与手机号，通过验证码（含 2FA 两步验证）登录，密钥与会话全程经 Fernet 加密落库。</li>
            <li>登录后一键「拉取我的群组与频道」，自由勾选任意公开或私密资源频道开启实时监听；也可在「捕获记录与测试」页粘贴频道帖子离线预演正则与链接提取效果，失败记录支持一键重试。</li>
          </ul>
        </section>

        <!-- ================= 章节：监控整理与媒体库健康 ================= -->
        <div id="library-ops-guide" class="flex scroll-mt-4 items-center gap-2 pt-2">
          <h2 class="text-lg font-bold text-[hsl(var(--foreground))]">🧹 监控整理、库内重整与媒体库健康</h2>
          <div class="h-px flex-1 bg-[hsl(var(--border))]" />
        </div>

        <section id="identify-words" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🏷️ 片名纠正（5 种规则怎么选，全站追剧与整理共享）
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('identify-words')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <p class="mb-3 text-sm text-[hsl(var(--muted-foreground))]">
            在「系统设置 → 识别与命名中心 → 片名纠正」中配置，同时作用于父目录与文件名，追剧转存、监控整理与手动整理全站共享（命中后自动跳过 AI 兜底，省 Token）。
          </p>
          <ul class="list-disc space-y-1.5 pl-5 text-sm text-[hsl(var(--muted-foreground))]">
            <li><strong class="text-[hsl(var(--foreground))]">屏蔽词</strong>：直接删除文件名/目录里的广告、水印与推广字样（如 <code class="rounded bg-[hsl(var(--muted))] px-1">抢鲜版</code>、<code class="rounded bg-[hsl(var(--muted))] px-1">无水印</code>）。</li>
            <li><strong class="text-[hsl(var(--foreground))]">片名替换（左填错词 → 右填正名）</strong>：用于把谐音防和谐目录或简称替换为官方标准中文片名，例如左栏填 <code class="rounded bg-[hsl(var(--muted))] px-1">厚毁/油期-</code>、右栏填 <code class="rounded bg-[hsl(var(--muted))] px-1">后会友期</code>；注意右栏留空会直接删掉原词。</li>
            <li><strong class="text-[hsl(var(--foreground))]">正则替换</strong>：批量清洗带规律的前后缀，如左栏 <code class="rounded bg-[hsl(var(--muted))] px-1">【[^】]{1,40}】</code>、右栏留空即可清空所有中文方括号推广前缀。</li>
            <li><strong class="text-[hsl(var(--foreground))]">直绑 TMDB</strong>：同名撞车或顽固错配时，输入命中关键词并点「搜片」回填 TMDB ID（可选锁定季号），命中即 100% 秒认不走搜索与 AI。</li>
            <li><strong class="text-[hsl(var(--foreground))]">集号偏移</strong>：长篇番剧跨季用绝对集号（如第 13 集实际为 S02E01）时，填片名关键词与偏移量 <code class="rounded bg-[hsl(var(--muted))] px-1">-12</code> 自动校准。</li>
          </ul>
        </section>

        <section id="file-manager-organize" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            📂 目录浏览、文件夹一键整理 / 刮削与一键回滚
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('file-manager-organize')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <ul class="list-disc space-y-1.5 pl-5 text-sm text-[hsl(var(--muted-foreground))]">
            <li><strong class="text-[hsl(var(--foreground))]">直接针对文件夹一键整理</strong>：在「文件管理 → 目录浏览与整理」中，点击任意云盘或本地文件夹行右侧的 <strong>「整理」</strong>（或底部多选批量整理），系统会零风控自动递归展开子目录内的视频文件并预览重命名与归档路径。</li>
            <li><strong class="text-[hsl(var(--foreground))]">目标库严格同账号绑定 + 可视化选目录</strong>：弹窗内「目的路径」优先列出当前网盘账号自身配置的「默认媒体库根目录 / 默认转存目录」及同账号监控目标库，支持点「选目录」零风控树状点选，且严格禁止跨账号串台或误填本地盘符路径。</li>
            <li><strong class="text-[hsl(var(--foreground))]">单次自定义模板与综艺编集覆写</strong>：每次手动整理均可临时覆写命名模板（跟随全局 / 标准 / MP 多版本保留 HDR·DV / 魔法正则 / 自定义）与综艺编集策略（<code class="rounded bg-[hsl(var(--muted))] px-1">date_seq</code> 按发布时间连续独立编集、<code class="rounded bg-[hsl(var(--muted))] px-1">slot</code> Emby 4 位槽位、<code class="rounded bg-[hsl(var(--muted))] px-1">keep_name</code> 仅移目录保原名）。</li>
            <li><strong class="text-[hsl(var(--foreground))]">一键刮削（MP v2 风格）</strong>：点击文件夹行 <strong>「刮削」</strong> 可直接搜索绑定 TMDB ID，一键为云盘对应 STRM 目录或本地媒体目录写入 <code class="rounded bg-[hsl(var(--muted))] px-1">tvshow.nfo</code> / <code class="rounded bg-[hsl(var(--muted))] px-1">movie.nfo</code> 与海报。</li>
            <li><strong class="text-[hsl(var(--foreground))]">异步进度条与整理历史 / 一键回滚</strong>：超过 15 个文件自动切后台异步执行并顶部实时显示进度条与「停止」按钮；点击右上角 <strong>「整理历史 / 回滚」</strong> 可查看云盘与本地每批整理记录并一键还原原文件名与原目录（同步联动刷新 STRM）。</li>
          </ul>
        </section>

        <section id="monitor-classify" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🗂️ 监控与整理目录 &amp; 默认分类规则
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('monitor-classify')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <ul class="list-disc space-y-1.5 pl-5 text-sm text-[hsl(var(--muted-foreground))]">
            <li><strong class="text-[hsl(var(--foreground))]">模块职责一目了然</strong>：<strong>整理 → 监控与整理目录</strong>管「增量新文件」（持续监控转存目录自动识别并移入媒体库，支持套用 <code class="rounded bg-[hsl(var(--muted))] px-1">$XXX</code> 自定义规则与 MP 多版本模板）；<strong>整理 → 文件管理</strong>管「存量目录/单文件手动整理与刮削」；<strong>系统设置 → 分类规则</strong>定义二级分类子目录；<strong>媒体库与刮削补全 → NFO 与海报刮削</strong>只负责给本地 <code class="rounded bg-[hsl(var(--muted))] px-1">.strm</code> 补全 <code class="rounded bg-[hsl(var(--muted))] px-1">.nfo</code> 与海报，绝不移动网盘文件。</li>
            <li><strong class="text-[hsl(var(--foreground))]">计划校对与原生联动</strong>：遇到复杂目录或识别存疑（<code class="rounded bg-[hsl(var(--muted))] px-1">needs_confirm</code>）时，先点「生成计划」，再到<strong>「整理记录 / 计划校对」</strong>筛出待确认项一键纠正 TMDB 或手动锁定季/集/跳过，最后执行落盘；常规「追剧转存 → 整理 → STRM → NFO → 刷库 → 通知」均由系统原生主链路自动完成。</li>
            <li><strong class="text-[hsl(var(--foreground))]">分网盘自适应监控策略（<code class="rounded bg-[hsl(var(--muted))] px-1">MonitorStrategy</code>）</strong>：默认选择「自动按网盘择优」即可——115 自动走<strong>生活事件增量驱动</strong>（ProAPI 主通道 + WebAPI 405 自动 24h 兜底，无变更 0 次列目录）、本地目录走 <strong>inotify 实时监听</strong>、天翼/移动/阿里走<strong>目录修改时间剪枝</strong>（阿里 OpenAPI 额外短路）、百度非根目录走 <strong>listall 极速整树</strong>，其余网盘走<strong>倒序轮询 + 全网盘通用站内写后 8 秒直推唤醒</strong>。</li>
            <li><strong class="text-[hsl(var(--foreground))]">115 极速全量 &amp; O(1) 实时增量 STRM</strong>：在 115 账号「进阶选项」中可按需开启<strong>扁平拉取全量极速建库（<code class="rounded bg-[hsl(var(--muted))] px-1">show_dir=0</code>）</strong>与<strong>15–120 秒高频实时生活事件监听</strong>；增量事件落库后直接 O(1) 直写/迁移/清理对应 <code class="rounded bg-[hsl(var(--muted))] px-1">.strm</code> 并触发 Emby/Jellyfin 局部刷库，免全库重扫，也可在 115 卡片「生活事件」弹窗一键体检与预览流水。</li>
            <li><strong class="text-[hsl(var(--foreground))]">开箱即用默认分类规则</strong>：全新部署自动内置电影 3 条（动画电影 / 华语电影 / 外语电影）与剧集 9 条（国漫 / 日番 / 纪录片 / 儿童 / 综艺 / 国产剧 / <strong>日韩剧</strong> / 欧美剧 / 未分类），支持按顺序微调与自由增删，按「先命中先归类」生效。</li>
          </ul>
        </section>

        <section id="library-health" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🩺 媒体库健康分档巡检与 Emby 漂移对账
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('library-health')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <ul class="list-disc space-y-1.5 pl-5 text-sm text-[hsl(var(--muted-foreground))]">
            <li><strong class="text-[hsl(var(--foreground))]">自适应扫描目录（默认全量 <code class="rounded bg-[hsl(var(--muted))] px-1">/</code>）</strong>：手动扫描与每周一 08:07 定时周报默认扫描全量根目录 <code class="rounded bg-[hsl(var(--muted))] px-1">/</code>，系统会自动列出实际含子文件的顶层目录供下拉切换（自动排除网盘根目录散落单文件与空目录），彻底避免非 <code class="rounded bg-[hsl(var(--muted))] px-1">/媒体库</code> 目录结构报 404。</li>
            <li><strong class="text-[hsl(var(--foreground))]">分辨率分档码率口径</strong>：HD/4K 电影默认低码率阈值 <code class="rounded bg-[hsl(var(--muted))] px-1">8 Mbps</code>、剧集 <code class="rounded bg-[hsl(var(--muted))] px-1">4 Mbps</code>；标清（&lt;720p）电影 <code class="rounded bg-[hsl(var(--muted))] px-1">3 Mbps</code>、剧集 <code class="rounded bg-[hsl(var(--muted))] px-1">2 Mbps</code>（均支持环境变量自定义）。缺少码率/分辨率元数据的条目单列为 <strong>「缺少码率/分辨率」提示项</strong>，不误报为严重异常。</li>
            <li><strong class="text-[hsl(var(--foreground))]">两级忽略规则</strong>：默认忽略 <code class="rounded bg-[hsl(var(--muted))] px-1">**/综艺/**,**/预告/**,**/花絮/**</code>（可通过 <code class="rounded bg-[hsl(var(--muted))] px-1">LIBRARY_HEALTH_IGNORE_GLOBS</code> 调整），并支持在媒体目录放置更高优先级的 <code class="rounded bg-[hsl(var(--muted))] px-1">.healthignore</code> 文件精细排除。</li>
            <li><strong class="text-[hsl(var(--foreground))]">告警分级与 Emby 对账</strong>：系统自检仅在存在<strong>严重项（severe）</strong>时标黄告警，提示项（info）仅作参考展示；Emby 漂移对账会自动排除尚未挂载 <code class="rounded bg-[hsl(var(--muted))] px-1">/strm</code> 的 Emby 媒体库，聚焦真实缺漏与死链。</li>
          </ul>
        </section>

        <!-- ================= 章节：302 代理 / CAS / STRM ================= -->
        <div id="dl302-guide" class="flex scroll-mt-4 items-center gap-2 pt-2">
          <h2 class="text-lg font-bold text-[hsl(var(--foreground))]">🌐 自研 302 / CAS / STRM</h2>
          <div class="h-px flex-1 bg-[hsl(var(--border))]" />
        </div>

        <!-- ===== 概念速览 ===== -->
        <section id="dl302-overview" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🌐 概念速览（100% 纯 Python 引擎）
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('dl302-overview')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <p>自 v2.33.0 起已彻底移除外部 Go <code class="rounded bg-[hsl(var(--muted))] px-1">dl302</code> 进程，全部 302 直连、流式反代、CAS 秒传与 STRM 均由内置纯 Python FastAPI + Nginx 统一承担，仅需映射统一端口（容器内 <code class="rounded bg-[hsl(var(--muted))] px-1">5115</code>，宿主机按需映射到如 <code class="rounded bg-[hsl(var(--muted))] px-1">5116</code>）：</p>
            <ul class="list-disc space-y-1 pl-5 text-[hsl(var(--muted-foreground))]">
              <li><strong class="text-[hsl(var(--foreground))]">302 直连与流式反代（<code class="rounded bg-[hsl(var(--muted))] px-1">/dl2/</code>）</strong>：天翼/115/移动/123/阿里 5 盘走真 302 跳转让播放器直连网盘 CDN，几乎零带宽占用；夸克/UC/光鸭 3 盘走流式反代 + 片头片尾快缓，不泄露 Cookie。</li>
              <li><strong class="text-[hsl(var(--foreground))]">CAS（内容寻址秒传）</strong>：单遍流式计算多网盘哈希并写入本地 WAL 缓存（<code class="rounded bg-[hsl(var(--muted))] px-1">cas_hash_cache</code>）与 <code class="rounded bg-[hsl(var(--muted))] px-1">.cas</code> 侧车清单，支持跨盘零流量秒传与 <code class="rounded bg-[hsl(var(--muted))] px-1">/dl2/cas/</code> 多源故障转移播放。</li>
              <li><strong class="text-[hsl(var(--foreground))]">STRM</strong>：生成指向 <code class="rounded bg-[hsl(var(--muted))] px-1">/dl2/...</code> 的 <code class="rounded bg-[hsl(var(--muted))] px-1">.strm</code> 文本文件，供 Emby / Jellyfin / 飞牛影视扫描入库直接播放。</li>
            </ul>
            <p class="text-[hsl(var(--muted-foreground))]">
              不建议把管理后台直接暴露公网；若需外网播放，推荐反向代理时按需仅开放 <code class="rounded bg-[hsl(var(--muted))] px-1">/dl2/</code> 播放路径并配置 HTTPS。
            </p>
          </div>
        </section>

        <!-- ===== CAS 参数 ===== -->
        <section id="cas-settings" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            ⚡ CAS 参数说明
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('cas-settings')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="overflow-x-auto rounded-lg border border-[hsl(var(--border))]">
            <table class="w-full min-w-[560px] text-sm">
              <thead class="bg-[hsl(var(--muted))]/60">
                <tr>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">参数</th>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">说明</th>
                </tr>
              </thead>
              <tbody class="text-[hsl(var(--foreground))]">
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">CAS 文件生成目录</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">生成的 .cas 文件统一上传到网盘的该目录（如 /cas），所有驱动账号共用。留空则 CAS 功能不可用。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">CAS 并发 Worker</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">同时处理几个文件的 CAS 生成（1-32），默认 4。与复制任务的并发相互独立。值越大越快，但占用更多带宽和网盘请求配额。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">STRM 扫描路径</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">CAS 任务的扫描目录，<strong>复用各网盘账号配置中的「STRM 扫描路径」</strong>，仅处理目录缓存里缺少 rapid record 的视频文件。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">快速计算（fast_compute）</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">自研 Python CAS 引擎优先复用本地 WAL 哈希缓存（<code class="rounded bg-[hsl(var(--muted))] px-1">cas_hash_cache</code>）跳过重复下载，未命中时单遍流式同步算出 MD5 / SHA1 / SHA256 / 115 pre_sha1 / 天翼 10 MiB slice_md5（绝不将大视频落盘）。</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div class="mt-3 rounded-lg border border-emerald-500/30 bg-emerald-500/5 p-3 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
            <strong class="text-emerald-700 dark:text-emerald-300">✨ 自研 Python CAS 秒传、只读试算与跨盘搬运：</strong>
            内置纯 Python CAS 引擎支持 8 大源盘流式多哈希、7 盘零流量原生秒传（天翼 189 / 115 / 移动 139 / 123 / 夸克 / UC / 阿里云盘）、<strong>单文件只读秒传试算</strong>（不创建任何文件，严格区分真实命中 <code class="rounded bg-[hsl(var(--muted))] px-1">rapid_hit_drives</code> 与预检就绪 <code class="rounded bg-[hsl(var(--muted))] px-1">rapid_ready_drives</code>），以及跨账号严格 MD5 核验哈希复用。通过 <code class="rounded bg-[hsl(var(--muted))] px-1">/dl2/cas/{path}</code> 播放 <code class="rounded bg-[hsl(var(--muted))] px-1">.cas</code> 侧车时自动按「真 302 优先 → 故障自动切换备源」调度；跨盘搬运（如天翼 ↔ 115、夸克 → 天翼）也会自动复用缓存优先秒传，并支持冲突跳过防重复副本与 <code class="rounded bg-[hsl(var(--muted))] px-1">switch_strm=false</code> 不扰动现有 STRM。
          </div>
          <div class="mt-3 rounded-lg border border-sky-500/30 bg-sky-500/5 p-3.5 text-xs leading-relaxed text-[hsl(var(--muted-foreground))] space-y-1.5">
            <div class="font-semibold text-sky-700 dark:text-sky-300">🤖 CAS 自动化增量任务（v2.45.0 · 默认关闭，按需开启）</div>
            <p>在「系统设置 → 播放与 302 → CAS 设置」顶部卡片中，可开启全自动 CAS 备源生成，无需每次手动点击：</p>
            <ul class="list-disc space-y-1 pl-5">
              <li><strong class="text-[hsl(var(--foreground))]">模式 A · 入库事件防抖增量</strong>：追剧转存、监控整理或跨盘同步完成后，自动把新增视频路径投入 60 秒防抖队列合并去重，批量生成 <code class="rounded bg-[hsl(var(--muted))] px-1">.cas</code> 备源；</li>
              <li><strong class="text-[hsl(var(--foreground))]">模式 B · 夜间低峰定时补漏</strong>：接入调度日历（默认每日 <code class="rounded bg-[hsl(var(--muted))] px-1">03:30</code>），自动巡检漏缺文件补齐秒传备源；</li>
              <li><strong class="text-[hsl(var(--foreground))]">4 道防风控护栏</strong>：① <strong>仅零流量快算（默认开）</strong>：仅使用本地已缓存哈希，绝不发起大文件下载流；② <strong>单轮预算上限</strong>（默认 30 个文件 / 200 GB，超额顺延下一轮）；③ <strong>低峰时间窗</strong>（支持跨零点如 <code class="rounded bg-[hsl(var(--muted))] px-1">01:00–06:00</code>）；④ <strong>写入协调锁避让</strong>：正在整理/搬运的账号目录自动跳过不冲突；</li>
              <li><strong class="text-[hsl(var(--foreground))]">外网 302 黄金搭配</strong>：把自动目标盘限定为 <strong>天翼 189 / 移动 139</strong>，夸克/UC 新剧入库后自动零流量秒传一份备源，外网播放通过 WebDAV 或 <code class="rounded bg-[hsl(var(--muted))] px-1">:8097</code> 反代即可自动升格真 302 直连，0 占家宽与 FRP 带宽。</li>
            </ul>
          </div>
        </section>

        <!-- ===== 外网播放三大方案保姆级教程 ===== -->
        <section id="external-playback" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🌍 外网播放三大方案保姆级教程（Lucky / FRP / Emby / WebDAV）
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('external-playback')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-4 text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <div class="rounded-lg border border-amber-500/30 bg-amber-500/5 p-3 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
              <strong class="text-amber-700 dark:text-amber-300">💡 先懂原理（为什么裸 Lucky 反代 Emby 外网播不了内网 .strm？）：</strong>
              点播放时，原生 Emby 会直接把 <code class="rounded bg-[hsl(var(--muted))] px-1">.strm</code> 里写的地址（例如 <code class="rounded bg-[hsl(var(--muted))] px-1">http://192.168.1.100:5116/dl2/...</code>）原样通过 <code class="rounded bg-[hsl(var(--muted))] px-1">PlaybackInfo</code> 发给手机让其直连；手机在 4G/5G 外网根本连不上局域网 IP，因此一直转圈或报错。下面提供 <strong>3 套完整方案</strong>，按你的习惯任选其一即可：
            </div>

            <!-- 三大方案对比表 -->
            <div class="overflow-x-auto rounded-lg border border-[hsl(var(--border))]">
              <table class="w-full min-w-[660px] text-xs">
                <thead class="bg-[hsl(var(--muted))]/60">
                  <tr>
                    <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">方案</th>
                    <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">是否要改 .strm 内网 IP</th>
                    <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">适用客户端</th>
                    <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">流量消耗</th>
                    <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">最适合谁</th>
                  </tr>
                </thead>
                <tbody class="text-[hsl(var(--foreground))]">
                  <tr class="border-t border-[hsl(var(--border))]">
                    <td class="px-3 py-2 font-medium">方案一：内置只读 WebDAV（<code class="rounded bg-[hsl(var(--muted))] px-1">/dav/</code>）</td>
                    <td class="px-3 py-2 text-emerald-600 dark:text-emerald-400 font-medium">不需要改（保持内网）</td>
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">Infuse / VidHub / SenPlayer / Fileball / AfuseKt / Kodi / PotPlayer / RaiDrive</td>
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">真 302 盘 0 占家宽/FRP 带宽（含 FRP 防倒灌保护）</td>
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">想最省心、外网用第三方播放器直连、多人独立只读子账号</td>
                  </tr>
                  <tr class="border-t border-[hsl(var(--border))]">
                    <td class="px-3 py-2 font-medium">方案二：内置 <code class="rounded bg-[hsl(var(--muted))] px-1">:8097</code> Emby 反代 302</td>
                    <td class="px-3 py-2 text-emerald-600 dark:text-emerald-400 font-medium">不需要改（保持内网）</td>
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">Emby / Jellyfin 全平台客户端（iOS / Android / TV / Web / Infuse 挂 Emby）</td>
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">真 302 盘直接 307 跳网盘 CDN，0 占家宽上行</td>
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">家里已配好内网 .strm，外网仍想用 Emby 域名和播放记录（同类 emby2alist 体验）</td>
                  </tr>
                  <tr class="border-t border-[hsl(var(--border))]">
                    <td class="px-3 py-2 font-medium">方案三：纯 .strm 改公网前缀 + 防盗链 Token</td>
                    <td class="px-3 py-2 text-amber-600 dark:text-amber-400 font-medium">改为公网域名并一键覆写</td>
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">Emby / Jellyfin / 飞牛影视等任意支持 .strm 的媒体库</td>
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">真 302 盘直接跳 CDN，无需多开反代端口</td>
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">家里路由器支持 NAT 回流或本地 DNS，追求最少组件</td>
                  </tr>
                </tbody>
              </table>
            </div>

            <!-- 方案一：内置只读 WebDAV -->
            <div class="rounded-lg border border-[hsl(var(--border))] p-4 space-y-2.5">
              <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">方案一 · 内置只读 WebDAV（<code class="rounded bg-[hsl(var(--muted))] px-1">/dav/</code>）—— 零改 .strm、免 Emby 反代</h3>
              <p class="text-xs text-[hsl(var(--muted-foreground))]">
                WebDAV 服务端直接在 NAS 内部读取你的 STRM 媒体库目录，对外投影为<strong>真实视频文件名 + 真实体积 + 本地海报/NFO/字幕</strong>（自动隐藏 <code class="rounded bg-[hsl(var(--muted))] px-1">.strm</code> 扩展名）；外网播放器点播时直接返回网盘 CDN 的 <code class="rounded bg-[hsl(var(--muted))] px-1">302 Found</code> 公网直链，完全不受 <code class="rounded bg-[hsl(var(--muted))] px-1">.strm</code> 内网 IP 影响，且所有写方法（PUT/DELETE/MKCOL/MOVE）强制 <code class="rounded bg-[hsl(var(--muted))] px-1">405</code> 只读零删盘风险。
              </p>
              <ol class="list-decimal space-y-1.5 pl-5 text-xs text-[hsl(var(--muted-foreground))]">
                <li>进入 <strong class="text-[hsl(var(--foreground))]">系统设置 → 播放与 302 → 外网 WebDAV</strong>，开启总开关；</li>
                <li>填写 <strong class="text-[hsl(var(--foreground))]">公网访问基址</strong>（如已有 Lucky 域名 <code class="rounded bg-[hsl(var(--muted))] px-1">https://cas.你的域名:7788</code> 或专用域名 <code class="rounded bg-[hsl(var(--muted))] px-1">https://dav.你的域名</code>），保存；</li>
                <li>如果走<strong>云服务器 FRP 中转</strong>，务必保持 <strong class="text-[hsl(var(--foreground))]">「禁止代理回退（保护 FRP 流量）」</strong> 开启：天翼/115/139/123/阿里与带 <code class="rounded bg-[hsl(var(--muted))] px-1">.cas</code> 备源的视频正常 302 秒播，无 302 备源的夸克/UC 原画则拦截返回 403，绝不把几十 GB 视频灌进云服务器流量包；</li>
                <li>新增至少一个 <strong class="text-[hsl(var(--foreground))]">只读子账号</strong>（可按家庭成员勾选独立可见根目录，如仅开放 <code class="rounded bg-[hsl(var(--muted))] px-1">/电影</code>、<code class="rounded bg-[hsl(var(--muted))] px-1">/电视剧</code>），点击页面内置的<strong>「连通性自测」</strong>验证通过；</li>
                <li><strong class="text-[hsl(var(--foreground))]">Lucky / FRP 转发</strong>：
                  <ul class="mt-1 list-disc space-y-0.5 pl-4">
                    <li>若复用现有 Lucky 管理台域名（如 <code class="rounded bg-[hsl(var(--muted))] px-1">https://cas.你的域名:7788</code>）：无需改 Lucky，播放器直接填 <code class="rounded bg-[hsl(var(--muted))] px-1">https://cas.你的域名:7788/dav/</code>；</li>
                    <li>若希望隔离管理台：在 Lucky 新建独立子域名，仅放行路径 <code class="rounded bg-[hsl(var(--muted))] px-1">/dav</code> → <code class="rounded bg-[hsl(var(--muted))] px-1">http://NAS_IP:5116</code>，兜底路径 <code class="rounded bg-[hsl(var(--muted))] px-1">/</code> 返回 <code class="rounded bg-[hsl(var(--muted))] px-1">404</code>（面板内可一键复制 Lucky 与 FRP+Nginx 完整模板）。</li>
                  </ul>
                </li>
                <li><strong class="text-[hsl(var(--foreground))]">客户端填入参数</strong>：协议选 <code class="rounded bg-[hsl(var(--muted))] px-1">HTTPS (WebDAV)</code>，路径填 <code class="rounded bg-[hsl(var(--muted))] px-1">/dav/</code>，填入刚创建的只读子账号与密码即可（已针对 Infuse、VidHub、SenPlayer、Fileball、AfuseKt、Kodi、PotPlayer、RaiDrive 做好 115 UA 透传与 <code class="rounded bg-[hsl(var(--muted))] px-1">HEAD 200</code> 零网盘探测优化）。</li>
              </ol>
            </div>

            <!-- 方案二：内置 8097 Emby 反代 302 -->
            <div class="rounded-lg border border-primary/30 bg-primary/5 p-4 space-y-2.5">
              <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">方案二 · 内置 <code class="rounded bg-[hsl(var(--muted))] px-1">:8097</code> Emby / Jellyfin 302 反代（保持 .strm 内网 IP 不改）</h3>
              <p class="text-xs text-[hsl(var(--muted-foreground))]">
                外网完整链路：<code class="rounded bg-[hsl(var(--muted))] px-1">外网 Emby 客户端 → Lucky (https://ys.你的域名:端口) → cloudautostrm :8097 → 原生 Emby :8096</code>。
                当 <code class="rounded bg-[hsl(var(--muted))] px-1">:8097</code> 识别到外网 IP（自动解析 Lucky 透传的 <code class="rounded bg-[hsl(var(--muted))] px-1">X-Forwarded-For</code>）时，会自动完成两步无缝接管：① 改写 <code class="rounded bg-[hsl(var(--muted))] px-1">/Items/{id}/PlaybackInfo</code>，关闭内网 <code class="rounded bg-[hsl(var(--muted))] px-1">.strm</code> 直连并改走 <code class="rounded bg-[hsl(var(--muted))] px-1">/Videos/{id}/stream</code>；② 拦截 <code class="rounded bg-[hsl(var(--muted))] px-1">/Videos/{id}/stream</code>，读取 <code class="rounded bg-[hsl(var(--muted))] px-1">.strm</code> 并直接返回 <code class="rounded bg-[hsl(var(--muted))] px-1">307</code> 跳转到网盘 CDN。你的 <code class="rounded bg-[hsl(var(--muted))] px-1">StrmPrefixURL</code> 可以永远保持内网 IP！
              </p>
              <ol class="list-decimal space-y-1.5 pl-5 text-xs text-[hsl(var(--muted-foreground))]">
                <li>
                  <strong class="text-[hsl(var(--foreground))]">在 NAS 的 <code class="rounded bg-[hsl(var(--muted))] px-1">docker-compose.yaml</code> 开启反代插件并映射端口</strong>（然后执行 <code class="rounded bg-[hsl(var(--muted))] px-1">docker compose up -d</code>）：
                  <pre class="mt-1.5 overflow-x-auto rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] p-2.5 font-mono text-[11px] text-[hsl(var(--foreground))]">environment:
  - REVERSE_PROXY_302_ENABLED=1
ports:
  - "5116:5115"
  - "8097:8097"</pre>
                </li>
                <li>
                  <strong class="text-[hsl(var(--foreground))]">在管理台添加 Emby 反代目标</strong>：进入 <strong>系统设置 → 播放与 302 → 播放器反代</strong>，点击「添加反代目标」：
                  <ul class="mt-1 list-disc space-y-0.5 pl-4">
                    <li>名称：<code class="rounded bg-[hsl(var(--muted))] px-1">Emby 302 反代</code>，系统类型选 <code class="rounded bg-[hsl(var(--muted))] px-1">Emby</code>（Jellyfin 选 Jellyfin）；</li>
                    <li>目标地址：填原生 Emby 的内网地址（例如 <code class="rounded bg-[hsl(var(--muted))] px-1">http://192.168.1.100:8096</code>）；</li>
                    <li>监听端口：填 <code class="rounded bg-[hsl(var(--muted))] px-1">:8097</code>（与 compose 映射端口一致），勾选 <strong>「启用」</strong> 与 <strong>「外网改写 PlaybackInfo」</strong>；</li>
                    <li><strong>STRM 容器路径映射</strong>：核对 Emby 容器挂载 STRM 的路径与本容器（默认 <code class="rounded bg-[hsl(var(--muted))] px-1">/strm</code>）是否一致——相同可留空；不同则填一行映射（例如 Emby 挂在 <code class="rounded bg-[hsl(var(--muted))] px-1">/media/strm</code> 就填 <code class="rounded bg-[hsl(var(--muted))] px-1">/media/strm =&gt; /strm</code>）；</li>
                    <li>点击 <strong>「保存反代设置」</strong>，确认页面顶部状态栏变为绿色 <strong>「监听运行中」</strong> 且显示 <code class="rounded bg-[hsl(var(--muted))] px-1">:8097 → http://...:8096 · PlaybackInfo</code>。</li>
                  </ul>
                </li>
                <li>
                  <strong class="text-[hsl(var(--foreground))]">修改 Lucky 里 Emby 规则的后端端口</strong>：把 <code class="rounded bg-[hsl(var(--muted))] px-1">https://ys.你的域名:端口</code> 的转发后端从原生 Emby 的 <code class="rounded bg-[hsl(var(--muted))] px-1">http://192.168.1.100:8096</code> 改成 <code class="rounded bg-[hsl(var(--muted))] px-1">http://192.168.1.100:8097</code>（保持 Lucky 默认的「透传客户端 IP / X-Forwarded-For」开启，并建议关闭大文件响应缓冲）。
                </li>
                <li>
                  <strong class="text-[hsl(var(--foreground))]">双端验收</strong>：
                  <ul class="mt-1 list-disc space-y-0.5 pl-4">
                    <li><strong>手机 5G 外网</strong>打开 Emby（<code class="rounded bg-[hsl(var(--muted))] px-1">https://ys.你的域名:端口</code>）点播 189/115/139/123 影片 → 直接秒开且 NAS 上行流量几乎为 0；</li>
                    <li><strong>家里 Wi-Fi 内网</strong>：命中「内网网段 (CIDR)」自动旁路直连，继续享受局域网高速起播；</li>
                    <li><strong>夸克 / UC 影片</strong>：建议在「302 路由与加速」把夸克设为「全场景转码 302」，或开启 CAS 自动秒传备源到 189/139，外网同样走真 302 零占家宽；未命中 302 时也会自动经 Emby 回退流式播放不报错。</li>
                  </ul>
                </li>
              </ol>
            </div>

            <!-- 方案三：纯 .strm 公网前缀 -->
            <div class="rounded-lg border border-[hsl(var(--border))] p-4 space-y-2">
              <h3 class="text-sm font-semibold text-[hsl(var(--foreground))]">方案三 · 纯 .strm 公网前缀 + 防盗链 Token（无需额外端口）</h3>
              <ol class="list-decimal space-y-1 pl-5 text-xs text-[hsl(var(--muted-foreground))]">
                <li>进入 <strong class="text-[hsl(var(--foreground))]">系统设置 → 播放与 302 → 302 路由与加速</strong>，生成并保存 24 位随机 <strong class="text-[hsl(var(--foreground))]">播放直链 Token（<code class="rounded bg-[hsl(var(--muted))] px-1">Dl2UrlToken</code>）</strong>；</li>
                <li>进入 <strong class="text-[hsl(var(--foreground))]">STRM 同步 → STRM 开关与配置</strong>，将 <code class="rounded bg-[hsl(var(--muted))] px-1">StrmPrefixURL</code> 改为你的公网地址（例如 <code class="rounded bg-[hsl(var(--muted))] px-1">https://cas.你的域名:7788</code>，末尾不加 <code class="rounded bg-[hsl(var(--muted))] px-1">/</code>），保存后点击 <strong>「立即更新存量 .strm」</strong>（仅本地覆写，不扫网盘，不丢 Emby 播放记录）；</li>
                <li>若手机 5G 能播但家里 Wi-Fi 打不开，在路由器开启 <strong>NAT 回流（Hairpin NAT）</strong>，或在 AdGuard Home / OpenWrt 添加一条本地 DNS 将域名指向 NAS 内网 IP 即可。</li>
              </ol>
            </div>

            <!-- 常见外网排查表 -->
            <div class="overflow-x-auto rounded-lg border border-[hsl(var(--border))]">
              <table class="w-full min-w-[600px] text-xs">
                <thead class="bg-[hsl(var(--muted))]/60">
                  <tr>
                    <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">常见现象</th>
                    <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">排查与解决方法</th>
                  </tr>
                </thead>
                <tbody class="text-[hsl(var(--foreground))]">
                  <tr class="border-t border-[hsl(var(--border))]">
                    <td class="px-3 py-2 font-medium">方案二开启后状态仍是「默认关闭」</td>
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">确认 <code class="rounded bg-[hsl(var(--muted))] px-1">docker-compose.yaml</code> 已添加 <code class="rounded bg-[hsl(var(--muted))] px-1">REVERSE_PROXY_302_ENABLED=1</code> 与 <code class="rounded bg-[hsl(var(--muted))] px-1">8097:8097</code>，并执行了容器重建（仅 restart 不生效新环境变量）。</td>
                  </tr>
                  <tr class="border-t border-[hsl(var(--border))]">
                    <td class="px-3 py-2 font-medium">方案二外网点播放依然连内网 IP</td>
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">① 确认 Lucky 已将 Emby 后端改指到 <code class="rounded bg-[hsl(var(--muted))] px-1">:8097</code>（不是 <code class="rounded bg-[hsl(var(--muted))] px-1">:8096</code>）；② 确认目标已勾选「外网改写 PlaybackInfo」；③ 确认 Emby 容器 STRM 路径已在 <code class="rounded bg-[hsl(var(--muted))] px-1">STRM 容器路径映射</code> 填对；④ 确认 Lucky 未关闭 <code class="rounded bg-[hsl(var(--muted))] px-1">X-Forwarded-For</code> 透传。</td>
                  </tr>
                  <tr class="border-t border-[hsl(var(--border))]">
                    <td class="px-3 py-2 font-medium">WebDAV 播放夸克/UC 报 403</td>
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">这是 FRP 流量保护在生效（防止代理流打爆云服务器带宽）。可为该影片生成 189/139 的 CAS 秒传备源，或在公网家宽场景下按需为对应子账号开启「允许代理回退」。</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </section>

        <!-- ===== 自研 /dl2/ 8 盘播放与提速 ===== -->
        <section id="dl2-native" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            ⚡ 自研 /dl2/ 8 盘播放与 STRM 提速
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('dl2-native')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <p>自研 <code class="rounded bg-[hsl(var(--muted))] px-1">/dl2/{drive}/{path}</code> 播放引擎已完整覆盖 8 大网盘，按驱动协议自动分流：</p>
            <ul class="list-disc space-y-1 pl-5 text-[hsl(var(--muted-foreground))]">
              <li><strong class="text-[hsl(var(--foreground))]">5 盘真 302 直连（redirect 模式）</strong>：天翼云盘（<code class="rounded bg-[hsl(var(--muted))] px-1">/dl2/189/</code>，&gt;950 MiB 短路直调 <code class="rounded bg-[hsl(var(--muted))] px-1">getFileInfo</code>）、115 网盘（<code class="rounded bg-[hsl(var(--muted))] px-1">/dl2/115/</code>，按播放器 UA 分桶缓存防 403）、中国移动云盘（<code class="rounded bg-[hsl(var(--muted))] px-1">/dl2/139/</code>）、123 云盘（<code class="rounded bg-[hsl(var(--muted))] px-1">/dl2/123/</code>）、阿里云盘（<code class="rounded bg-[hsl(var(--muted))] px-1">/dl2/aliyun/</code>）。<code class="rounded bg-[hsl(var(--muted))] px-1">HEAD</code> 请求由服务端直接返回 <code class="rounded bg-[hsl(var(--muted))] px-1">200 OK + Content-Length</code>，避免跟随 307 触发 S3 403。</li>
              <li><strong class="text-[hsl(var(--foreground))]">3 盘流式反代（proxy 模式）</strong>：夸克（<code class="rounded bg-[hsl(var(--muted))] px-1">/dl2/quark/</code>）、UC（<code class="rounded bg-[hsl(var(--muted))] px-1">/dl2/uc/</code>）、光鸭（<code class="rounded bg-[hsl(var(--muted))] px-1">/dl2/guangya/</code>）通过长连接池 + 有界内存<strong>片头 2 MiB / 片尾 1 MiB 快缓</strong>（默认 128 MiB）流式透传，二次探测/起播可低至数毫秒且绝不向播放器泄露 Cookie。</li>
              <li><strong class="text-[hsl(var(--foreground))]">夸克全场景转码 302</strong>：在「系统设置 → 播放与 302 → 夸克转码策略」可将夸克播放模式设为<strong>「全场景转码 302（推荐）」</strong>，内网默认 <code class="rounded bg-[hsl(var(--muted))] px-1">4k</code>、外网默认 <code class="rounded bg-[hsl(var(--muted))] px-1">super</code>，TV 4K MP4 直链始终走真 307 绝不拉回下载反代，有效规避夸克下载流量额度限速；同时可按需选择无转码文件（如 <code class="rounded bg-[hsl(var(--muted))] px-1">.iso</code>）的策略：<strong>温和降级原画</strong>或<strong>严格仅转码</strong>。</li>
              <li><strong class="text-[hsl(var(--foreground))]">播放直链 Token 鉴权（按需开启）</strong>：在「系统设置 → 播放与 302 → 302 路由与加速」可一键生成播放 Token（开启后须重建一次 STRM 使链接携带 <code class="rounded bg-[hsl(var(--muted))] px-1">?token=...</code>）。公网直接暴露 <code class="rounded bg-[hsl(var(--muted))] px-1">/dl2/</code> 时强烈建议开启以防盗链消耗流量；纯内网或经 WireGuard/Tailscale VPN 外网访问时留空即可。</li>
              <li><strong class="text-[hsl(var(--foreground))]">核对缺漏 vs 检查坏链</strong>：「STRM 运维 → 三方对账与坏链检查」集成<strong>核对缺漏</strong>（对比网盘缓存、本地 <code class="rounded bg-[hsl(var(--muted))] px-1">/strm</code> 与 Emby 查漏生成/多余文件，只查不删）与<strong>检查坏链</strong>（抽查前 500 个本系统 <code class="rounded bg-[hsl(var(--muted))] px-1">.strm</code> 里的播放网址并按需重建修复，自动跳过 <code class="rounded bg-[hsl(var(--muted))] px-1">.trash/</code> 回收区与外部工具文件）。</li>
              <li><strong class="text-[hsl(var(--foreground))]">自动下一集预热 &amp; 外部解析 API</strong>：播放当前集时自动异步预热下一集直链；同时开放 <code class="rounded bg-[hsl(var(--muted))] px-1">POST /api/dl2/resolve</code> 供第三方反代按需获取直链与精确 <code class="rounded bg-[hsl(var(--muted))] px-1">expires_in / expires_at</code>（默认隐藏账号名与内部账号 ID）。</li>
            </ul>
          </div>
        </section>

        <!-- ===== STRM 参数 ===== -->
        <section id="strm-settings" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            📄 STRM 参数说明
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('strm-settings')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="overflow-x-auto rounded-lg border border-[hsl(var(--border))]">
            <table class="w-full min-w-[560px] text-sm">
              <thead class="bg-[hsl(var(--muted))]/60">
                <tr>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">参数</th>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">说明</th>
                </tr>
              </thead>
              <tbody class="text-[hsl(var(--foreground))]">
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">STRM 自动生效</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">后端默认启用（无需手动开关）。给网盘账号配好 STRM 扫描路径后点击「全量同步」即自动补全访问前缀并建库，随后入库与删源自动联动（应急停用可设环境变量 STRM_ENABLED=0）。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">包含 CAS 文件目录</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">对已配置 STRM 扫描路径的账号，额外扫描 CAS 生成目录，为 .cas 文件补充生成 STRM。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">源优先级</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">视频优先：优先用原始视频文件生成 STRM；CAS 优先：优先用 .cas 文件生成（配合秒传播放）。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">生成模式</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">自动（flat）：合并所有账号目录结构，链接指向对应驱动 <code class="rounded bg-[hsl(var(--muted))] px-1">/dl2/{drive}/...</code>；独立（independent）：按账号名隔离一级目录，多账号同名文件互不冲突。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">STRM 生成目录</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">.strm 文件输出目录（默认 /strm），媒体库需将此目录加入扫描。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">前缀 URL</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">.strm 文件内播放地址的前缀（如 <code class="rounded bg-[hsl(var(--muted))] px-1">http://192.168.1.10:5115</code> 或宿主机映射端口 <code class="rounded bg-[hsl(var(--muted))] px-1">:5116</code>），应为媒体库与播放器可访问到本服务的地址。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">播放直链极速秒开（内嵌防伪文件 ID）</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">「按账号分目录 / 扁平合并」独立模式<strong>默认内置开启（无需手动配置，新老用户统一生效）</strong>。系统自动在 ID 型网盘的 .strm 直链尾部写入 HMAC-SHA256 防篡改文件编号 <code class="rounded bg-[hsl(var(--muted))] px-1">?fid=&amp;pc=&amp;aid=&amp;sz=&amp;sig=</code>，115 网盘省掉 50% 起播 API 降风控，万级/PB 级大库验签后 0 查表秒播；网盘移动文件后自动安全回退路径查找不报 404（百度/本地/CAS/跨盘自动模式自动跳过；如需应急关闭可配置环境变量 <code class="rounded bg-[hsl(var(--muted))] px-1">STRM_EMBED_FID_ANCHOR=0</code>）。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">伴随字幕/NFO 镜像 &amp; 局部刷库</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">开启伴随镜像后自动将网盘同目录 ≤20MB 的外挂字幕（.ass/.srt/.vtt/.sup）、.nfo 与海报异步限速镜像到本地 .strm 旁，并串行衔接 Emby/Jellyfin 目录级局部刷库（支持 <code class="rounded bg-[hsl(var(--muted))] px-1">STRM 路径替换映射</code> 避免跨容器路径双前缀）。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">首次全量 4 项防护</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">内置单飞并发锁（防重复触发）、刷新限流退避、中断断点续传，以及按账号同步时的孤儿清理降级保护（单盘同步绝不误删其他网盘的 .strm；清理孤儿请执行不指定账号的全量同步）。</td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>

        <!-- ===== 反代参数 ===== -->
        <section id="proxy-settings" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🔀 Emby / Jellyfin 8097 反代参数说明
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('proxy-settings')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <p>「播放器反代」用于在<strong>不改动内网 <code class="rounded bg-[hsl(var(--muted))] px-1">.strm</code> 地址</strong>的前提下，给 Emby / Jellyfin / 飞牛影视套一层纯 Python 透明 302 反代（默认关闭 <code class="rounded bg-[hsl(var(--muted))] px-1">REVERSE_PROXY_302_ENABLED=0</code> 零开销，开启后按配置自动监听端口）。完整外网对接步骤见上方 <a href="#external-playback" class="text-[hsl(var(--primary))] hover:underline">🌍 外网播放三大方案保姆级教程</a>。每个反代目标包含：</p>
            <ul class="list-disc space-y-1.5 pl-5 text-[hsl(var(--muted-foreground))]">
              <li><strong class="text-[hsl(var(--foreground))]">系统类型</strong>：<code class="rounded bg-[hsl(var(--muted))] px-1">Emby / Jellyfin</code>＝外网自动改写 <code class="rounded bg-[hsl(var(--muted))] px-1">PlaybackInfo</code> + 流接口 307 劫持直连网盘 CDN；<code class="rounded bg-[hsl(var(--muted))] px-1">飞牛影视</code>＝响应改写模式；<code class="rounded bg-[hsl(var(--muted))] px-1">通用透传</code>＝纯代理不干预。</li>
              <li><strong class="text-[hsl(var(--foreground))]">目标地址</strong>：被代理的原生媒体服务内网地址（如 <code class="rounded bg-[hsl(var(--muted))] px-1">http://192.168.1.100:8096</code>）。</li>
              <li><strong class="text-[hsl(var(--foreground))]">监听端口</strong>：本容器开放的新反代端口（如 <code class="rounded bg-[hsl(var(--muted))] px-1">:8097</code>，需在 compose 中映射 <code class="rounded bg-[hsl(var(--muted))] px-1">8097:8097</code>，禁止占用保留端口 5115 / 8000）。Lucky 或播放器连接这个端口。</li>
              <li><strong class="text-[hsl(var(--foreground))]">外网改写 PlaybackInfo（v2.45.1 · 默认开）</strong>：针对外网客户端请求 <code class="rounded bg-[hsl(var(--muted))] px-1">/Items/{id}/PlaybackInfo</code>，自动把命中本服务 <code class="rounded bg-[hsl(var(--muted))] px-1">.strm</code> 的片源改为 <code class="rounded bg-[hsl(var(--muted))] px-1">SupportsDirectPlay=false</code> + <code class="rounded bg-[hsl(var(--muted))] px-1">SupportsDirectStream=true</code> 并脱敏内网地址，迫使客户端走 <code class="rounded bg-[hsl(var(--muted))] px-1">/Videos/{id}/stream</code> 进而由反代 307 跳转到网盘 CDN。</li>
              <li><strong class="text-[hsl(var(--foreground))]">STRM 容器路径映射（v2.45.1 · 可选）</strong>：当 Emby 容器挂载 STRM 的目录名与本容器（默认 <code class="rounded bg-[hsl(var(--muted))] px-1">/strm</code>）不一致时，每行填一条 <code class="rounded bg-[hsl(var(--muted))] px-1">Emby路径 =&gt; 本容器路径</code>（例如 <code class="rounded bg-[hsl(var(--muted))] px-1">/media/strm =&gt; /strm</code>），最长前缀优先匹配；若未填也会自动按根文件夹名尝试回退匹配。</li>
              <li><strong class="text-[hsl(var(--foreground))]">内网网段 (CIDR) &amp; Lucky 真实 IP 识别</strong>：自动识别经本机/局域网 Lucky、Nginx、FRP 透传的 <code class="rounded bg-[hsl(var(--muted))] px-1">X-Forwarded-For</code> / <code class="rounded bg-[hsl(var(--muted))] px-1">X-Real-IP</code>（公网直连则防伪造不采信 XFF）。命中内网网段直连旁路，外网 IP 触发 302 劫持与 PlaybackInfo 改写。</li>
            </ul>
          </div>
        </section>

        <!-- ================= 章节：网盘账号 ================= -->
        <div id="drive-guide" class="flex scroll-mt-4 items-center gap-2 pt-2">
          <h2 class="text-lg font-bold text-[hsl(var(--foreground))]">☁️ 网盘账号</h2>
          <div class="h-px flex-1 bg-[hsl(var(--border))]" />
        </div>

        <!-- ===== 三个路径配置 ===== -->
        <section id="drive-paths" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            📂 三个路径配置的区别
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('drive-paths')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <p class="mb-3 text-sm text-[hsl(var(--muted-foreground))]">
            网盘账号弹窗里的所有目录项<strong>全部填写云盘内路径（不是 NAS 本地 `/strm` 目录）</strong>。日常只需填写上方「默认转存目录」与「默认媒体库根目录」，下方三个高级扫盘与 STRM 路径留空即自动按动静分离推导；多根目录或特殊隔离时再展开自定义：
          </p>
          <div class="overflow-x-auto rounded-lg border border-[hsl(var(--border))]">
            <table class="w-full min-w-[640px] text-sm">
              <thead class="bg-[hsl(var(--muted))]/60">
                <tr>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">配置项</th>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">用途</th>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">影响范围</th>
                </tr>
              </thead>
              <tbody class="text-[hsl(var(--foreground))]">
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">缓存路径<br /><span class="text-xs text-[hsl(var(--muted-foreground))]">lsdir_cache_path</span></td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">目录缓存（ls_dir）的扫描根目录，也是<strong>同步任务的默认目标基路径</strong>。</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">同步任务、追剧联动、目录浏览、秒传判断。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">STRM 扫描路径<br /><span class="text-xs text-[hsl(var(--muted-foreground))]">strm_scan_path</span></td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">STRM 生成与 CAS 生成的扫描目录，支持多个（逗号分隔）。<strong>同时也是 302 播放的代理基路径</strong>（取第一个）。</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">STRM 生成、CAS 生成、302 播放路径解析。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">STRM 输出子目录<br /><span class="text-xs text-[hsl(var(--muted-foreground))]">strm_output_subdir</span></td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">可选的<strong>本地相对子目录</strong>（如 <code>video</code> 或 <code>123/video</code>）。当云盘只扫描 <code>/video</code>（不扫整盘根目录），又希望本地落盘到 <code>/strm/video/4K/...</code> 而非平铺到 <code>/strm/4K/...</code> 时填写；支持 <code>auto</code> / <code>flat</code> / <code>account</code> 全部布局，不影响网盘播放直链。</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">STRM 落盘子目录隔离、NFO/海报本地路径对齐。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">302_path（旧参数）</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">历史遗留参数，<strong>已废弃</strong>。仅在缓存路径为空时作为回退。新配置请勿使用。</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">仅回退兼容。</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div class="mt-3 rounded-lg bg-amber-500/10 border border-amber-500/40 p-3 text-sm text-amber-600 dark:text-amber-400">
            ⚠️ 常见误区：STRM 扫描路径的第一项会被用作 302 播放的代理基路径。如果你的同步目标目录（缓存路径）不在 STRM 扫描路径下，
            302 播放解析时可能把目标路径错误地拼到扫描路径下。建议把<strong>缓存路径包含在 STRM 扫描路径列表中</strong>，或两者保持一致。
          </div>
        </section>

        <!-- ===== 扫码 / 短信登录与回收站隔离区 ===== -->
        <section id="drive-auth" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            📱 扫码 / 短信登录与回收站隔离区
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('drive-auth')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <ul class="list-disc space-y-1.5 pl-5 text-[hsl(var(--muted-foreground))]">
              <li><strong class="text-[hsl(var(--foreground))]">扫码一键登录（免 F12 抓包）</strong>：夸克（<code class="rounded bg-[hsl(var(--muted))] px-1">quark</code>）、UC 网盘（<code class="rounded bg-[hsl(var(--muted))] px-1">uc</code>）、115 网盘（<code class="rounded bg-[hsl(var(--muted))] px-1">115</code>）、天翼云盘（<code class="rounded bg-[hsl(var(--muted))] px-1">cloud189</code>）、阿里云盘（<code class="rounded bg-[hsl(var(--muted))] px-1">aliyun</code>）均支持在「添加/编辑网盘账号」弹窗或账号卡片上直接扫码登录；其中<strong>夸克与 UC 扫码确认后会自动换取并写入完整网页 Cookie</strong>（含 <code class="rounded bg-[hsl(var(--muted))] px-1">__puus/__pus</code>），可直接用于空间容量查询、目录整理与 302/STRM 播放。</li>
              <li><strong class="text-[hsl(var(--foreground))]">手机号短信登录</strong>：天翼云盘（<code class="rounded bg-[hsl(var(--muted))] px-1">cloud189</code>）、中国移动云盘（<code class="rounded bg-[hsl(var(--muted))] px-1">cloud139</code>）、光鸭云盘（<code class="rounded bg-[hsl(var(--muted))] px-1">guangya</code>）支持在「添加/编辑网盘账号」弹窗内直接发短信登录；123 云盘（<code class="rounded bg-[hsl(var(--muted))] px-1">123pan</code>）推荐使用账号密码登录；天翼账密登录触发二次风控校验时也会自动弹出图形码/短信验证窗。</li>
              <li><strong class="text-[hsl(var(--foreground))]">删除分级、软删除隔离区与 115/天翼回收站定时清空</strong>：夸克/UC/115 删除走原生回收站（支持页面浏览与一键还原）；<strong>115 网盘</strong>与<strong>天翼云盘</strong>均支持在账号编辑弹窗开启<strong>「定时清空回收站」</strong>（默认关闭，可配保留天数，填 <code class="rounded bg-[hsl(var(--muted))] px-1">0</code> 为全部清空；115 按需填 6 位安全密码，天翼复用登录态无需密码，每日凌晨 <code class="rounded bg-[hsl(var(--muted))] px-1">03:15</code> 自动清理释放空间）；天翼云盘删除文件同时保留 <code class="rounded bg-[hsl(var(--muted))] px-1">/_回收/YYYY-MM-DD/</code> 软删除隔离区 30 天防误删。</li>
            </ul>
          </div>
        </section>

        <!-- ===== 开放平台凭据、115 生活事件与统一变更协调中枢 ===== -->
        <section id="drive-openapi" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            ⚡ 开放平台凭据、115 生活事件与统一变更协调中枢（v2.50.0）
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('drive-openapi')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <ul class="list-disc space-y-1.5 pl-5 text-[hsl(var(--muted-foreground))]">
              <li><strong class="text-[hsl(var(--foreground))]">115 开放平台（OpenAPI）</strong>：在账号编辑弹窗「进阶：开放平台凭据」填入 OAuth <code class="rounded bg-[hsl(var(--muted))] px-1">open_access_token / open_refresh_token / open_client_id / open_client_secret</code> 后，列目录与取直链自动走官方 OpenAPI（双进程跨锁自动续期）；<strong>建议同时保留网页 Cookie</strong>，以便继续使用 115 生活事件（秒级增量）与空间统计。</li>
              <li><strong class="text-[hsl(var(--foreground))]">123 云盘开放平台 V2</strong>：填入官方 <code class="rounded bg-[hsl(var(--muted))] px-1">open_client_id / open_client_secret</code> 后自动切换 OpenAPI V2 高速列目录与取链，支持跨进程互斥自动续期。</li>
              <li><strong class="text-[hsl(var(--foreground))]">阿里云盘开放平台</strong>：填入 <code class="rounded bg-[hsl(var(--muted))] px-1">open_access_token</code> 后启用 200 条/页高速列目录与 <code class="rounded bg-[hsl(var(--muted))] px-1">openFile/search</code> 增量监控短路；注意开放平台 Access Token 有效期约 2 小时，过期触发 401 时将自动熔断 30 分钟回退 Web 通道。</li>
              <li><strong class="text-[hsl(var(--foreground))]">115 生活事件与 O(1) 实时 STRM</strong>：纯网页 Cookie 即可用（无需 OpenAPI）；支持「开启最近操作并体检」、ProAPI/WebAPI 405 三次自动切 24h 兜底、按回溯窗口补同步与游标重置，三态目录归属校验保障反查失败绝不误删本地缓存与 .strm。</li>
              <li><strong class="text-[hsl(var(--foreground))]">统一云盘变更与缓存协调中枢</strong>：全站追剧转存、跨盘同步、离线完成、115 生活事件、本地 inotify 与文件管理写操作均已收口至统一协调中枢（<code class="rounded bg-[hsl(var(--muted))] px-1">cache_freshness_coordinator</code>），自动完成写锁避让、父子目录去重合并、缓存补刷与匹配监控整理源秒级直推唤醒。</li>
              <li><strong class="text-[hsl(var(--foreground))]">Telegram 个人号检索隐私护栏</strong>：在「资源搜索 → Telegram 频道」启用个人号检索时，单飞互斥复用在线 MTProto 连接（彻底避免踢号），且「仅已选监控频道」未勾选频道时严格拦截绝不误扫全局私聊；即使选「全部已加入群组/频道」也会自动过滤 1对1 私聊对话。</li>
            </ul>
          </div>
        </section>

        <!-- ================= 章节：AI 智能体助手 ================= -->
        <div id="ai-agent-guide" class="flex scroll-mt-4 items-center gap-2 pt-2">
          <h2 class="text-lg font-bold text-[hsl(var(--foreground))]">🤖 AI 智能体助手</h2>
          <div class="h-px flex-1 bg-[hsl(var(--border))]" />
        </div>

        <section id="ai-agent-overview" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🤖 配置与 30 项业务工具
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('ai-agent-overview')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <p>可通过顶栏右上角 <strong>🤖 AI 助手快捷按钮</strong> 随时唤起悬浮抽屉（全屏页 <code class="rounded bg-[hsl(var(--muted))] px-1">/agent</code> 仍可直接访问），默认复用「设置 → AI 识别配置」的 OpenAI 兼容模型（也支持独立配置 DeepSeek / OpenAI / 阿里云百炼 / 硅基流动 / 本地 Ollama 等预设）。</p>
            <ul class="list-disc space-y-1 pl-5 text-[hsl(var(--muted-foreground))]">
              <li><strong class="text-[hsl(var(--foreground))]">整理与刮削</strong>：查看监控源/整理任务、文件名识别测试、运行监控整理、库内重整预览/应用、综艺重编号、STRM NFO/海报刮削。</li>
              <li><strong class="text-[hsl(var(--foreground))]">STRM 与 302 播放</strong>：一键巡检 STRM/三方对账/Emby 漂移/<code class="rounded bg-[hsl(var(--muted))] px-1">/dl2/</code> 与 CAS 引擎状态、同步 STRM、刷网盘目录缓存、刷 Emby、跨盘搬运。</li>
              <li><strong class="text-[hsl(var(--foreground))]">任务与运维排障</strong>：查看/运行追剧任务、监控整理与定时调度、搜云盘资源、审批求片、浏览网盘文件、查询异常日志、触发系统自检。</li>
            </ul>
          </div>
        </section>

        <section id="ai-agent-safety" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🛡️ 三档安全分级与审批机制
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('ai-agent-safety')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <ul class="list-disc space-y-1.5 pl-5 text-sm text-[hsl(var(--muted-foreground))]">
            <li><strong class="text-[hsl(var(--foreground))]">只读（read）</strong>：所有查询与 <code class="rounded bg-[hsl(var(--muted))] px-1">dry_run=true</code> 预演始终自动执行，绝不修改数据。</li>
            <li><strong class="text-[hsl(var(--foreground))]">常规写入（medium）</strong>：刷缓存、重建 STRM、NFO 刮削、重命名整理、搬运（不删源）等，可在智能体设置中按需选择「自动执行」或「先弹确认卡」。</li>
            <li><strong class="text-[hsl(var(--foreground))]">高危操作（high）</strong>：删除网盘作品/单集、搬运并删源等操作<strong>强制弹出审批卡片</strong>，必须人工点击「批准执行」才落库运行并全程写入审计日志。</li>
          </ul>
        </section>

        <!-- ================= 章节：自定义插件 ================= -->
        <div id="custom-plugin-guide" class="flex scroll-mt-4 items-center gap-2 pt-2">
          <h2 class="text-lg font-bold text-[hsl(var(--foreground))]">🧩 自定义插件</h2>
          <div class="h-px flex-1 bg-[hsl(var(--border))]" />
        </div>

        <section id="custom-plugins-upload" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🧩 上传自定义插件与开发模板
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('custom-plugins-upload')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <p>进入 <strong>「设置 → 插件管理」</strong>，支持为「转存插件」与「同步插件」点击 <strong>「下载模板」</strong> 与 <strong>「上传插件」</strong>，持久保存在 <code class="rounded bg-[hsl(var(--muted))] px-1">data/custom_plugins/</code> 下，升级容器镜像不会丢失。</p>
            <ul class="list-disc space-y-1 pl-5 text-[hsl(var(--muted-foreground))]">
              <li>文件名需为小写字母/数字/下划线（如 <code class="rounded bg-[hsl(var(--muted))] px-1">my_webhook.py</code>），顶层主类命名为大驼峰（<code class="rounded bg-[hsl(var(--muted))] px-1">MyWebhook</code>）或首字母大写，并至少实现 <code class="rounded bg-[hsl(var(--muted))] px-1">task_before</code> / <code class="rounded bg-[hsl(var(--muted))] px-1">run</code> / <code class="rounded bg-[hsl(var(--muted))] px-1">task_after</code> 之一。</li>
              <li><code class="rounded bg-[hsl(var(--muted))] px-1">default_config</code> 中每项的行尾 <code class="rounded bg-[hsl(var(--muted))] px-1"># 注释</code> 会自动渲染为前端动态配置表单，含 <code class="rounded bg-[hsl(var(--muted))] px-1">token / password / secret / cookie</code> 的字段自动脱敏存储。</li>
            </ul>
          </div>
        </section>

        <section id="custom-plugins-security" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🔒 5 层防容器瘫痪与防网络爆破护栏
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('custom-plugins-security')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <ul class="list-disc space-y-1.5 pl-5 text-sm text-[hsl(var(--muted-foreground))]">
            <li><strong class="text-[hsl(var(--foreground))]">权限与开关</strong>：仅超级管理员可上传/删除；新插件<strong>默认禁用</strong>且禁止覆盖或删除内置核心插件；设环境变量 <code class="rounded bg-[hsl(var(--muted))] px-1">ALLOW_CUSTOM_PLUGIN_UPLOAD=0</code> 可一键全局锁死。</li>
            <li><strong class="text-[hsl(var(--foreground))]">静态 AST 安全扫描</strong>：默认拦截 <code class="rounded bg-[hsl(var(--muted))] px-1">subprocess / ctypes / pty / multiprocessing / eval / exec / os.system / shutil.rmtree</code> 与顶层死循环；单文件 ≤ 256 KB，导入超时 10 秒失败自动回滚。</li>
            <li><strong class="text-[hsl(var(--foreground))]">超时与线程池隔离</strong>：单次钩子执行上限 30 秒（<code class="rounded bg-[hsl(var(--muted))] px-1">CUSTOM_PLUGIN_TIMEOUT_SEC</code>），独立有界 4 线程池执行，绝不拖死主进程或调度器。</li>
            <li><strong class="text-[hsl(var(--foreground))]">频控防爆破与外联校验</strong>：单插件默认 30 次/分钟（<code class="rounded bg-[hsl(var(--muted))] px-1">CUSTOM_PLUGIN_MAX_CALLS_PER_MIN</code>），上传限 10 次/分钟，保存配置时校验外联 URL 安全性。</li>
            <li><strong class="text-[hsl(var(--foreground))]">异常隔离与自动熔断</strong>：单插件崩溃绝不影响主任务及其他内置插件；连续异常或超时 5 次自动落库熔断禁用（<code class="rounded bg-[hsl(var(--muted))] px-1">circuit_open</code>），修复后手动开启自动复位。</li>
          </ul>
        </section>

        <!-- ================= 章节：缓存管理 ================= -->
        <div id="cache-guide" class="flex scroll-mt-4 items-center gap-2 pt-2">
          <h2 class="text-lg font-bold text-[hsl(var(--foreground))]">💾 缓存管理</h2>
          <div class="h-px flex-1 bg-[hsl(var(--border))]" />
        </div>

        <!-- ===== 三类缓存 ===== -->
        <section id="cache-overview" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            💾 三类缓存说明
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('cache-overview')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <p class="mb-3 text-sm text-[hsl(var(--muted-foreground))]">「设置 → 缓存管理」管理三类本地缓存，作用是减少重复请求、加速页面加载：</p>
          <div class="overflow-x-auto rounded-lg border border-[hsl(var(--border))]">
            <table class="w-full min-w-[640px] text-sm">
              <thead class="bg-[hsl(var(--muted))]/60">
                <tr>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">缓存</th>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">缓存内容</th>
                  <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">可配置项</th>
                </tr>
              </thead>
              <tbody class="text-[hsl(var(--foreground))]">
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">代理图片缓存</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">影视发现的海报/图片经本服务代理下载后的本地磁盘缓存，避免每次浏览都重新拉取。</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">TTL、单文件上限、总容量上限；支持「清理过期」「一键清空」。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">分享链接缓存</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">分享链接解析结果（pwd_id/stoken 等）缓存，减少重复解析、规避网盘风控。</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">TTL、容量；支持按条目清理。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">TMDB 缓存</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">TMDB 详情（标题、季数、海报等）缓存，供任务统计与追剧信息复用。</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">定时刷新、批量刷新、冷数据清理、单条 TTL。</td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>

        <!-- ===== TMDB 缓存 ===== -->
        <section id="tmdb-cache" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🎬 TMDB 缓存与定时刷新
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('tmdb-cache')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <p>TMDB 缓存页分三个子标签：</p>
            <ul class="list-disc space-y-1 pl-5 text-[hsl(var(--muted-foreground))]">
              <li><strong class="text-[hsl(var(--foreground))]">缓存列表</strong>：查看全部缓存条目，支持按类型/关键词/状态/是否过期筛选；每行可强制刷新、设置 TTL、删除。</li>
              <li><strong class="text-[hsl(var(--foreground))]">工具</strong>：「刷新任务关联缓存」从任务提取已关联的 TMDB 条目批量刷新；「清理冷数据」删除长期未访问的条目；「快速定位」按 tmdb_id 排查单条缓存状态。</li>
              <li><strong class="text-[hsl(var(--foreground))]">定时刷新</strong>：按 <a href="#crontab" class="text-[hsl(var(--primary))] hover:underline">crontab</a> 周期性刷新缓存，保持剧集更新状态（如更新星期、下一集播出时间）新鲜。</li>
            </ul>
            <p class="text-[hsl(var(--muted-foreground))]">定时刷新参数：</p>
            <ul class="list-disc space-y-1 pl-5 text-[hsl(var(--muted-foreground))]">
              <li><strong class="text-[hsl(var(--foreground))]">crontab / timezone</strong>：刷新周期与时区（默认 0 */6 * * *，Asia/Shanghai）。</li>
              <li><strong class="text-[hsl(var(--foreground))]">每次最多刷新条目</strong>：单次定时任务最多刷新多少条，避免一次性请求过多被 TMDB 限流。</li>
              <li><strong class="text-[hsl(var(--foreground))]">仅刷新任务关联条目</strong>：开启后只刷新已被追剧任务关联的条目（推荐），减少无效刷新。</li>
              <li><strong class="text-[hsl(var(--foreground))]">冷数据保留天数</strong>：超过该天数未访问的条目会在清理时删除。</li>
            </ul>
          </div>
        </section>

        <!-- ================= 章节：通知与其他 ================= -->
        <div id="misc-guide" class="flex scroll-mt-4 items-center gap-2 pt-2">
          <h2 class="text-lg font-bold text-[hsl(var(--foreground))]">🔔 通知与其他</h2>
          <div class="h-px flex-1 bg-[hsl(var(--border))]" />
        </div>

        <!-- ===== 通知渠道 ===== -->
        <section id="notifications" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🔔 通知渠道
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('notifications')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <p>「设置 → 通知配置」支持 18 种通知渠道。每个渠道<strong>填好必填项 → 打开启用开关 → 点「测试」验证</strong>即可。</p>
            <ul class="list-disc space-y-1 pl-5 text-[hsl(var(--muted-foreground))]">
              <li><strong class="text-[hsl(var(--foreground))]">手机推送</strong>：Bark（iOS）、PushPlus、Server酱、PushDeer、PushMe、WxPusher。</li>
              <li><strong class="text-[hsl(var(--foreground))]">IM 机器人</strong>：Telegram、钉钉、飞书、企业微信（机器人/应用）、go-cqhttp（QQ）、DoDo、微加机器人。</li>
              <li><strong class="text-[hsl(var(--foreground))]">自建/通用</strong>：SMTP 邮件、Gotify、Ntfy、自定义 Webhook。</li>
            </ul>
            <p class="text-[hsl(var(--muted-foreground))]">
              自定义 Webhook 的 URL 和 Body 支持 <code class="rounded bg-[hsl(var(--muted))] px-1">$title</code> /
              <code class="rounded bg-[hsl(var(--muted))] px-1">$content</code> 占位符，发送时自动替换为通知标题和正文。
              追剧任务、同步任务完成或失败时会向所有已启用渠道推送。
            </p>
          </div>
        </section>

        <!-- ===== 转存设置 ===== -->
        <section id="transfer-settings" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🔀 转存设置
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('transfer-settings')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <ul class="list-disc space-y-2 pl-5 text-sm text-[hsl(var(--muted-foreground))]">
            <li><strong class="text-[hsl(var(--foreground))]">跳过已转存历史</strong>：开启后转存时跳过历史记录中已成功转存过的文件，避免重复转存。适合分享链接长期有效的追剧场景。</li>
            <li><strong class="text-[hsl(var(--foreground))]">下载模式</strong>：CAS 复制任务的下载方式。流式（0）＝边下边传，不占本地磁盘；下载（1）＝先完整下载到本地再上传，更稳定但占磁盘。网络不稳定导致流式失败时可切换为下载模式。</li>
          </ul>
        </section>

        <!-- ===== 资源搜索 ===== -->
        <section id="resource-search" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🔎 资源搜索
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('resource-search')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <ul class="list-disc space-y-2 pl-5 text-sm text-[hsl(var(--muted-foreground))]">
            <li><strong class="text-[hsl(var(--foreground))]">内置聚合 (net)</strong>：内置公共聚合网盘资源搜索，开箱即用，支持直接按影视名检索。</li>
            <li><strong class="text-[hsl(var(--foreground))]">CloudSaver / 盘搜 (PanSou)</strong>：对接自建 CloudSaver（支持多 TG 频道聚合，读超时默认放宽至 <strong>25 秒</strong>，可由 <code class="rounded bg-[hsl(var(--muted))] px-1">CLOUDSAVER_READ_TIMEOUT_SECONDS</code> 覆盖）与 PanSou；自建源连续失败 3 次触发短熔断仅 <strong>60 秒</strong> 自动恢复（外部公网/会员站为 10 分钟）。</li>
            <li><strong class="text-[hsl(var(--foreground))]">Telegram 频道（已绑定个人号 · tg_user）</strong>：直接复用你在「通知与交互 → Telegram」已登录的个人账号（MTProto）按关键词检索已关注频道或全部对话中的网盘与磁力链接；监听在线时自动复用同一连接防踢号，新建追剧、自动搜源与磁力订阅均可直接使用。</li>
            <li><strong class="text-[hsl(var(--foreground))]">聚影（jying.top）与 Re0（re0.me）115 专属资源站</strong>：支持 Cookie 认证、每日定时自动签到、设置页独立出站代理与聚影 FlareSolverr 过盾接口；自动追剧搜源时仅在目标或已启用账号包含 115 网盘时按需调用，避免白耗频率与封号风险。</li>
            <li><strong class="text-[hsl(var(--foreground))]">磁力 RSS / Torznab</strong>：供 115 离线与磁力订阅源检索磁力种子，自动关联广告过滤与整理入库。</li>
          </ul>
          <p class="mt-2 text-sm text-[hsl(var(--muted-foreground))]">启用后在「资源搜索」弹窗或追剧自动搜源中即可聚合检索，所有凭据（JWT / Cookie / 密码）接口均已脱敏，绝不向前端明文回显。</p>
        </section>

        <!-- ===== OpenList ===== -->
        <section id="openlist" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🗂️ OpenList
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('openlist')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <p class="text-sm leading-relaxed text-[hsl(var(--muted-foreground))]">
            OpenList（原 AList）是聚合网盘的目录列表服务。配置其 URL 和 Token 后，同步任务可以把文件同步到 OpenList 挂载的存储。
            URL 形如 <code class="rounded bg-[hsl(var(--muted))] px-1">http://localhost:5245</code>，Token 在 OpenList 后台「用户」中获取。
          </p>
        </section>

        <!-- ================= 章节：定时任务 ================= -->
        <div id="schedule-guide" class="flex scroll-mt-4 items-center gap-2 pt-2">
          <h2 class="text-lg font-bold text-[hsl(var(--foreground))]">⏰ 定时任务</h2>
          <div class="h-px flex-1 bg-[hsl(var(--border))]" />
        </div>

        <!-- ===== crontab ===== -->
        <section id="crontab" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            ⏰ 定时表达式（crontab）
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('crontab')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 text-sm text-[hsl(var(--foreground))]">
            <p>
              系统的定时任务（追剧全局调度、账号探测、TMDB 缓存刷新等）都使用 5 段式 crontab 表达式，从左到右依次是：
              <code class="rounded bg-[hsl(var(--muted))] px-1 font-mono text-xs">分钟(0-59) 小时(0-23) 日(1-31) 月(1-12) 星期(0-6，0=周日)</code>，段之间用空格分隔。
            </p>
            <ul class="list-disc space-y-1 pl-5 text-[hsl(var(--muted-foreground))]">
              <li><code class="rounded bg-[hsl(var(--muted))] px-1">*</code> 表示「每」；<code class="rounded bg-[hsl(var(--muted))] px-1">*/6</code> 表示「每隔 6」；</li>
              <li><code class="rounded bg-[hsl(var(--muted))] px-1">1,3,5</code> 表示「1 和 3 和 5」；<code class="rounded bg-[hsl(var(--muted))] px-1">9-18</code> 表示「9 到 18」。</li>
            </ul>
            <div class="overflow-x-auto rounded-lg border border-[hsl(var(--border))]">
              <table class="w-full min-w-[480px] text-sm">
                <thead class="bg-[hsl(var(--muted))]/60">
                  <tr>
                    <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">表达式</th>
                    <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">含义</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="ex in cronExamples" :key="ex.expr" class="border-t border-[hsl(var(--border))]">
                    <td class="px-3 py-2 font-mono text-xs">{{ ex.expr }}</td>
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">{{ ex.desc }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p class="text-[hsl(var(--muted-foreground))]">
              拿不准写法时，可以用在线工具验证：
              <a
                href="https://tool.lu/crontab"
                target="_blank"
                rel="noopener noreferrer"
                class="inline-flex items-center gap-1 text-[hsl(var(--primary))] hover:underline"
              >
                tool.lu/crontab
                <ExternalLink class="h-3.5 w-3.5" />
              </a>
              （注意选择 5 位表达式模式）。
            </p>
          </div>
        </section>

        <!-- ================= 章节：5 大常见排障速查 ================= -->
        <div id="troubleshooting-guide" class="flex scroll-mt-4 items-center gap-2 pt-2">
          <h2 class="text-lg font-bold text-[hsl(var(--foreground))]">🛠️ 5 大常见排障速查</h2>
          <div class="h-px flex-1 bg-[hsl(var(--border))]" />
        </div>

        <section id="troubleshooting" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🩺 高频问题定位与一步解决
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('troubleshooting')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] p-3.5">
              <div class="font-semibold">1. 播放器提示 403 / 无法播放 / 卡顿缓冲</div>
              <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
                先去 <router-link to="/drives" class="font-medium text-[hsl(var(--primary))] hover:underline">网盘账号</router-link> 测活，确认 Cookie/Token 未过期；夸克网盘建议在 <router-link to="/dl302" class="font-medium text-[hsl(var(--primary))] hover:underline">播放与 302</router-link> 开启「全场景转码 302」避免下载限速；外网访问 Emby 时若直链仍指内网 IP，可改用 WebDAV <code class="rounded bg-[hsl(var(--muted))] px-1">/dav/</code> 或开启「8097 播放器透明反代」。
              </p>
            </div>
            <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] p-3.5">
              <div class="font-semibold">2. 影片识别失败、错认或海报墙空白</div>
              <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
                检查 <router-link to="/settings?section=engines&sub=tmdb" class="font-medium text-[hsl(var(--primary))] hover:underline">TMDB API Key</router-link> 是否有效且容器可连通 TMDB（不通时配置代理/镜像）；谐音片名或奇怪命名可在顶栏快捷捷径「片名试认」测试，并在 <router-link to="/settings?section=magic_regex&sub=identify_words" class="font-medium text-[hsl(var(--primary))] hover:underline">片名纠正</router-link> 添加直绑规则。
              </p>
            </div>
            <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] p-3.5">
              <div class="font-semibold">3. 监控整理任务跑完了但网盘文件没动</div>
              <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
                新建任务默认是安全的「试运行（dry_run）」模式，只会生成计划表不会真实移动；确认预览无误后，编辑任务把模式切为「直接执行」。若单条标为「待确认」，说明置信度偏低或同名冲突被护栏拦截，点开运行记录人工确认即可。
              </p>
            </div>
            <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] p-3.5">
              <div class="font-semibold">4. 首次部署初始化找不到 X-Setup-Token</div>
              <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
                若通过局域网/公网 IP 访问初始化页，容器启动时会在标准日志打印一次性安全令牌；在宿主机执行 <code class="rounded bg-[hsl(var(--muted))] px-1">docker logs cloudautostrm 2&gt;&amp;1 | grep -i setup_token</code> 即可提取，或在 <code class="rounded bg-[hsl(var(--muted))] px-1">setup</code> 页一键复制该命令。
              </p>
            </div>
            <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] p-3.5">
              <div class="font-semibold">5. 运维探针变红或新传文件在目录里看不到</div>
              <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
                进入 <router-link to="/logs?tab=probes" class="font-medium text-[hsl(var(--primary))] hover:underline">运行日志 → 探针与诊断</router-link> 查看具体哪项探针报错（绝无静默吞错）；若刚在网盘手机端传了新文件，在目录选择器或文件管理器点一次「实时刷新」即可同步最新云端快照。
              </p>
            </div>
          </div>
        </section>
      </div>
    </div>
  </div>
</template>
