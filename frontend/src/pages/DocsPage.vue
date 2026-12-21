<script setup lang="ts">
import { ref, computed, onMounted, onBeforeUnmount, nextTick, watch } from 'vue'
import { useRoute } from 'vue-router'
import {
  BookOpen,
  Link as LinkIcon,
  ChevronDown,
  ArrowUp,
  ListTree,
  Search,
  X,
  Home,
  Cloud,
  Tv,
  LifeBuoy,
  ArrowRight,
  Sparkles,
  CheckCircle2,
} from 'lucide-vue-next'
import BaseModal from '@/components/ui/BaseModal.vue'
import { copyToClipboard } from '@/lib/clipboard'

const route = useRoute()

type OnboardingScenarioId = 'home_nas' | 'cloud_vps' | 'auto_drama'
interface OnboardingStepItem {
  num: string
  title: string
  desc: string
  ctaLabel: string
  to: string
}
interface OnboardingScenario {
  id: OnboardingScenarioId
  badge: string
  title: string
  subtitle: string
  reassure: string
  steps: OnboardingStepItem[]
}

const activeOnboardingScenario = ref<OnboardingScenarioId>('home_nas')
const tocSearchQuery = ref('')

const onboardingScenarios: OnboardingScenario[] = [
  {
    id: 'home_nas',
    badge: '最推荐 · 开箱即用',
    title: '家里 NAS + Emby / 飞牛影视 / VidHub',
    subtitle: '适合飞牛、群晖、极空间、威联通等家庭设备，装好默认就是该模式，不用调复杂参数。',
    reassure: '默认已自动配好夸克/光鸭多路提速与非 root 媒体库读写权限，绑定网盘生成索引即可开播。',
    steps: [
      {
        num: '1',
        title: '扫码或短信绑定第 1 个网盘',
        desc: '支持夸克、UC、115、天翼、123、阿里、移动、光鸭等 10 大网盘，选好网盘里放电影剧集的根目录即可。',
        ctaLabel: '去绑定网盘',
        to: '/drives',
      },
      {
        num: '2',
        title: '填入影片资料库密钥（TMDB）',
        desc: '填好后就能自动识别片名、季集、海报和播出日历；国内网络如果连不上，顺手在同页填一下代理即可。',
        ctaLabel: '去填 TMDB',
        to: '/settings?section=engines&sub=tmdb',
      },
      {
        num: '3',
        title: '一键生成小体积 STRM 索引',
        desc: '确认播放地址前缀（填写与浏览器打开本管理台一致的局域网地址和端口），点一次「全量同步」就完成（每条仅几十至几百字节，不改动网盘原片）。',
        ctaLabel: '去生成 STRM',
        to: '/drives/strm',
      },
      {
        num: '4',
        title: '交给播放器直接开看',
        desc: 'Emby / Jellyfin / 飞牛影视直接挂载 /strm 目录扫库；Infuse / VidHub 也可以直接连本机的 /dav/ 网盘地址播放。',
        ctaLabel: '查看播放设置',
        to: '/settings?section=dl302',
      },
    ],
  },
  {
    id: 'cloud_vps',
    badge: '省带宽 · 纯直连',
    title: '小带宽云服务器 · 直连网盘看片',
    subtitle: '适合上传带宽较小的主站。主站提供播放地址，播放器直接从网盘读取视频。',
    reassure: '选「只直连网盘」后，主站不转发视频。百度、迅雷等需要中转的片源请先准备可直连的副本。',
    steps: [
      {
        num: '1',
        title: '先选「云服务器 · 只直连网盘」',
        desc: '进入「302 路由与加速」，在「基础运行模式」中选好再保存。302 表示播放器会自动跳到网盘取片。',
        ctaLabel: '去切部署环境',
        to: '/settings?section=dl302',
      },
      {
        num: '2',
        title: '优先绑定支持真 302 直连的网盘',
        desc: '推荐 115、123、天翼、移动 139、阿里云盘或夸克电视端直连；扫码或短信登录后选好影视根目录。',
        ctaLabel: '去绑定网盘',
        to: '/drives',
      },
      {
        num: '3',
        title: '填好外网访问地址并生成 STRM',
        desc: '在 STRM 同步页把播放前缀填成你外网能打开的域名或公网地址，再点一次「全量同步」。',
        ctaLabel: '去配置 STRM',
        to: '/drives/strm',
      },
      {
        num: '4',
        title: '手机 / 电视外网流畅直连',
        desc: '若希望外网客户端自动走 Emby 透明反代或隐藏内网地址，可在播放设置按需开启 8097 透明反代。',
        ctaLabel: '查看外网方案',
        to: '#external-playback',
      },
    ],
  },
  {
    id: 'auto_drama',
    badge: '全自动 · 省心追更',
    title: '自动追剧 + 监控整理 + 刷库通知',
    subtitle: '贴一条分享链接就能自动蹲更新、自动重命名分类、生成 STRM 并通知 Emby 刷新海报墙。',
    reassure: '已内置乱序补齐与防误删保护：第 24 集先来、第 23 集后到也不会漏集或误删任务，中途重启自动续跑。',
    steps: [
      {
        num: '1',
        title: '配好 TMDB 与媒体库连接',
        desc: '先填好 TMDB 密钥，再到媒体库目标里把 Emby / Jellyfin / 飞牛影视的地址和密钥测通。',
        ctaLabel: '去配媒体库',
        to: '/settings?section=media_library&sub=targets',
      },
      {
        num: '2',
        title: '建一条追剧任务或监控整理目录',
        desc: '连载剧贴分享链接建「追剧任务」；平时丢进固定文件夹的片子建「监控整理」，可先点「试运行」预看结果。',
        ctaLabel: '去建追剧任务',
        to: '/tasks',
      },
      {
        num: '3',
        title: '一步串联生成 STRM、写简介与刷库',
        desc: '在任务后处理里勾上生成索引、补齐海报简介与通知刷库，新集一到就会自动出现在你的媒体库里。',
        ctaLabel: '去配监控整理',
        to: '/organize/directories',
      },
      {
        num: '4',
        title: '绑定微信 / TG 接收追更提醒',
        desc: '支持企业微信、Telegram、飞书、钉钉等通知渠道，哪部剧更新了、有没有异常手机第一时间知道。',
        ctaLabel: '去配通知渠道',
        to: '/settings?section=notifications',
      },
    ],
  },
]

const currentOnboardingScenario = computed(
  () => onboardingScenarios.find((s) => s.id === activeOnboardingScenario.value) ?? onboardingScenarios[0],
)

interface QuickRescueItem {
  id: string
  symptom: string
  reason: string
  ctaLabel: string
  to: string
}

const quickRescueItems: QuickRescueItem[] = [
  {
    id: 'playback-slow-or-403',
    symptom: '播不了 / 报 403 / 外网一直转圈',
    reason: '常见原因是网盘登录过期，或外网宽带上行不足拉原画中转；先测活网盘，夸克外网建议开启转码清晰度。',
    ctaLabel: '去查播放与网盘',
    to: '/settings?section=dl302&sub=routes&focus=probe',
  },
  {
    id: 'emby-cant-see',
    symptom: 'Emby / 飞牛扫不到刚生成的影片',
    reason: '通常是两边挂载的 /strm 宿主机目录不一致，或 STRM 播放前缀误填了 127.0.0.1；新版已自动保证非 root 可读。',
    ctaLabel: '去核对 STRM',
    to: '/drives/strm',
  },
  {
    id: 'unverified-egress',
    symptom: '提示「反代出口未加白」被拦截',
    reason: '你前面套了 Lucky / Nginx / 群晖反代但还没把反代机器 IP 登记进去，补填一下可信反代地址立刻放行。',
    ctaLabel: '去加白反代 IP',
    to: '/settings?section=dl302&sub=proxy',
  },
  {
    id: 'drama-stuck',
    symptom: '追剧没更新，或担心跳集漏掉前面几集',
    reason: '点开任务看最近一次运行日志即可定位分享失效还是缺集；系统会自动盯着中间缺集，不会因为最新集先到就误判完结。',
    ctaLabel: '去查追剧任务',
    to: '/tasks',
  },
  {
    id: 'identify-wrong',
    symptom: '影片识别错片名，或者海报墙是空的',
    reason: '先确认 TMDB 密钥连通正常；遇到谐音片名或奇葩命名，在「片名纠正」里加一条直绑规则就能一直认准。',
    ctaLabel: '去加片名纠正',
    to: '/settings?section=magic_regex&sub=identify_words',
  },
  {
    id: 'account-cooldown',
    symptom: '115 / 网盘提示冷却保护或触发风控',
    reason: '系统检测到频繁跨设备切 IP 或风控信号会自动进入短时保护，避免账号受限；有备源或子号时会自动无缝接力。',
    ctaLabel: '去查账号状态',
    to: '/drives',
  },
]

// 目录按主题分组：后续新增主题（如网盘账号、同步任务等）直接往 tocGroups 里加一组即可，
// 各 section 的 id 保持全局唯一，支持 /docs#id 直达。
type TocSection = { id: string; label: string }
type TocGroup = { id: string; label: string; emoji: string; children: TocSection[] }

const tocGroups: TocGroup[] = [
  {
    id: 'quick-start-guide',
    label: '5 分钟新手通关与自救',
    emoji: '🚀',
    children: [
      { id: 'quick-start', label: '选场景 · 5 分钟开播向导' },
      { id: 'quick-rescue', label: '新手翻车 1 秒自救卡' },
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
    label: '整理与媒体库',
    emoji: '🧹',
    children: [
      { id: 'identify-words', label: '片名纠正（5 种规则用法）' },
      { id: 'file-manager-organize', label: '目录浏览、一键整理/刮削与回滚' },
      { id: 'monitor-classify', label: '监控目录与分类规则' },
      { id: 'emby-deep-delete', label: 'Emby + 神医助手三端回收站联动' },
    ],
  },
  {
    id: 'dl302-guide',
    label: '主站播放与分流风控',
    emoji: '🌐',
    children: [
      { id: 'dl302-overview', label: '单机播放还是加边缘云？' },
      { id: 'multi-account-offload', label: '中转、固定账号与网盘保护' },
      { id: 'proxy-settings', label: '主站 8097 反代与播放探针' },
      { id: 'cas-settings', label: 'CAS 秒传与跨网盘备份' },
      { id: 'external-playback', label: '外网播放三大方案保姆级教程' },
      { id: 'dl2-native', label: '自研 /dl2/ 10 盘播放与多路提速' },
      { id: 'strm-settings', label: 'STRM 参数与全量防护' },
    ],
  },
  {
    id: 'strmedge-guide',
    label: 'StrmEdge 边缘云网关',
    emoji: '☁️',
    children: [
      { id: 'strmedge-deploy', label: '4 步部署与一键配对' },
      { id: 'strmedge-nodes', label: '多节点分工与上线检查' },
      { id: 'playback-clients', label: '播放器设置与 302、307 跳转' },
      { id: 'strmedge-faq', label: '限速、导入、配对与后台排障' },
    ],
  },
  {
    id: 'automation-plugins-guide',
    label: '工作流与 PT 扩展',
    emoji: '⚡',
    children: [
      { id: 'visual-workflows', label: '可视化工作流 V2（6 套一键剧本）' },
      { id: 'pt-qb-plugin', label: '极简 PT × qBittorrent 追剧与保种' },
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
      { id: 'ai-agent-overview', label: '配置与 35 项业务工具（基础版可用）' },
      { id: 'ai-agent-safety', label: '三档安全分级与审批机制' },
    ],
  },
  {
    id: 'license-rules-guide',
    label: '版本权益与规则热更新',
    emoji: '💎',
    children: [
      { id: 'license-tiers', label: '公益基础版与 Pro 赞助支持版权益' },
      { id: 'rules-hot-update', label: '社区番剧与风控规则包在线热更新' },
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
      { id: 'troubleshooting', label: '高频故障排查' },
    ],
  },
]

// 目录分组折叠状态：默认仅展开「新手通关」，其余进阶目录收起防信息过载；hash 命中某组内条目时自动展开该组
const collapsedGroups = ref<Set<string>>(
  new Set(tocGroups.filter((g) => g.id !== 'quick-start-guide').map((g) => g.id)),
)

const chapterText = computed(() => {
  const sections = pageRootRef.value?.querySelectorAll('section[id]') ?? []
  return new Map(Array.from(sections, section => [section.id, section.textContent?.toLowerCase() ?? ''] as const))
})

const filteredTocGroups = computed(() => {
  const q = tocSearchQuery.value.trim().toLowerCase()
  if (!q) return tocGroups
  return tocGroups
    .map((group) => {
      const groupMatched = group.label.toLowerCase().includes(q)
      const matchedChildren = groupMatched
        ? group.children
        : group.children.filter(c => c.label.toLowerCase().includes(q)
          || c.id.toLowerCase().includes(q) || chapterText.value.get(c.id)?.includes(q))
      if (matchedChildren.length === 0) return null
      return { ...group, children: matchedChildren }
    })
    .filter((g): g is TocGroup => g !== null)
})

const allGroupsCollapsed = computed(() => collapsedGroups.value.size >= tocGroups.length)

function toggleAllGroups() {
  collapsedGroups.value = allGroupsCollapsed.value
    ? new Set()
    : new Set(tocGroups.map((g) => g.id))
}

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

const pageRootRef = ref<HTMLElement | null>(null)
const showFloatingNav = ref(false)
const tocModalOpen = ref(false)
let scrollContainer: HTMLElement | null = null

function updateFloatingNavVisibility() {
  const mainTop = scrollContainer?.scrollTop ?? 0
  const winTop = typeof window !== 'undefined' ? (window.scrollY || document.documentElement?.scrollTop || 0) : 0
  showFloatingNav.value = Math.max(mainTop, winTop) > 320
}

function scrollToTop() {
  if (scrollContainer && typeof scrollContainer.scrollTo === 'function') {
    scrollContainer.scrollTo({ top: 0, behavior: 'smooth' })
  }
  if (typeof window !== 'undefined' && typeof window.scrollTo === 'function') {
    window.scrollTo({ top: 0, behavior: 'smooth' })
  }
}

function jumpToSectionFromModal(id: string) {
  tocModalOpen.value = false
  window.history.replaceState(null, '', `#${id}`)
  nextTick(() => scrollToHash(`#${id}`))
}

onMounted(() => {
  scrollContainer = (pageRootRef.value?.closest('main') as HTMLElement | null) ?? null
  scrollContainer?.addEventListener('scroll', updateFloatingNavVisibility, { passive: true })
  window.addEventListener('scroll', updateFloatingNavVisibility, { passive: true })
  updateFloatingNavVisibility()
  nextTick(() => scrollToHash(route.hash))
})

onBeforeUnmount(() => {
  scrollContainer?.removeEventListener('scroll', updateFloatingNavVisibility)
  window.removeEventListener('scroll', updateFloatingNavVisibility)
  scrollContainer = null
})

watch(
  () => route.hash,
  (hash) => scrollToHash(hash),
)

function copyAnchor(id: string) {
  const url = `${window.location.origin}/docs#${id}`
  window.history.replaceState(null, '', `#${id}`)
  void copyToClipboard(url)
}

const edgeSetup = [
  {
    id: 'import',
    title: '1. 用终端导入离线包',
    instructions: '在边缘云上装好 Docker 和 Compose（按配置文件启动服务的工具）。把与机器匹配的离线包上传到服务器，以管理员身份打开终端，进入上传目录。下面以常见的 Intel / AMD 服务器为例，ARM 机器用 arm64 包，文件名按实物改。',
    blocks: [
      { label: '导入镜像', code: 'docker load -i strmedge-v1.3.0-linux-amd64.tar.gz' },
    ],
    note: '宝塔用户请保留原始 .tar.gz 文件，不要用网页解压或网页导入。看到 Loaded image 后，记下后面的完整镜像名和版本，第三步要用。',
  },
  {
    id: 'permissions',
    title: '2. 首次启动前，给数据目录写入权限',
    instructions: '在边缘云终端执行下面一整行。它只处理 StrmEdge 的专用数据目录，让运行服务的账号（编号 10001）能创建数据库。已有其他数据的目录请勿套用。',
    blocks: [
      { label: '创建数据目录并设置权限', code: 'mkdir -p /opt/strmedge/strmedge-data && chown -R 10001:10001 /opt/strmedge/strmedge-data && chmod 700 /opt/strmedge/strmedge-data' },
    ],
    note: '跳过这一步可能报 unable to open database file (14)，意思是服务无法打开数据库。请确认下方配置用的是同一个目录。',
  },
  {
    id: 'pair',
    title: '3. 主站一键配对，边缘云启动',
    instructions: '在主站启用「外部 302 边缘网关」，点「新增边缘节点（一键配对）」。给这台机器起个好认的名字，主站地址填边缘云能访问的 cloudautostrm 地址，例如 https://main.example.com。先选「仅 307 跳转」，需要这台机器转发视频时再选「307 + 代理中转」。',
    blocks: [
      { label: 'docker-compose.yml', code: `services:
  strmedge:
    image: strmedge:v1.3.0
    pull_policy: never
    restart: unless-stopped
    ports:
      - "8097:8097"
      - "127.0.0.1:8098:8098"
    volumes:
      - /opt/strmedge/strmedge-data:/data
    environment:
      TZ: "Asia/Shanghai"
      STRMEDGE_DB: "/data/strmedge.db"
      STRMEDGE_PROXY_ADDR: ":8097"
      STRMEDGE_ADMIN_ADDR: ":8098"
      STRMEDGE_ADMIN_TOKEN: "\${STRMEDGE_ADMIN_TOKEN:?请在 .env 填写管理员密钥}"
      STRMEDGE_PAIR_TOKEN: "\${STRMEDGE_PAIR_TOKEN:?请在 .env 填写配对码}"` },
      { label: '.env 文件（填好两行再启动）', code: `STRMEDGE_ADMIN_TOKEN=
STRMEDGE_PAIR_TOKEN=` },
      { label: '启动并检查状态', code: `cd /opt/strmedge && chmod 600 .env && docker compose up -d
docker compose ps` },
    ],
    note: '首次启动会自动配对。等约一分钟，在主站「已注册边缘节点」确认这台机器在线。保留数据目录，正常重启无需重新配对。',
  },
  {
    id: 'admin',
    title: '4. 登录 :8098，接入媒体库并限制账号共享',
    instructions: '示例只允许从边缘云本机访问后台。在自己的电脑打开终端，用下面的 SSH 命令建立加密通道，把用户名和域名换成登录服务器时用的值。保持终端开启，浏览器打开 http://127.0.0.1:8098，输入上一步自设的管理员密钥。',
    blocks: [
      { label: '在自己的电脑连接管理后台', code: 'ssh -N -L 8098:127.0.0.1:8098 用户名@边缘云域名' },
    ],
    note: '进入「播放与配置 → 媒体服务器」，选择 Emby 或 Jellyfin，填边缘云能直接访问的源站地址和媒体服务器密钥。例如两台机器已通过专用网络互通时可填 http://10.0.0.8:8096。别填节点自己的 :8097，否则请求会绕回原处。点「保存并应用」。',
  },
]

const edgeCopyStatus = ref<Record<string, string>>({})

async function copyEdgeBlock(label: string, code: string) {
  edgeCopyStatus.value = {
    [label]: await copyToClipboard(code) ? '已复制' : '请手动选中下方内容复制',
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
    name: '通用视频命名（历史兼容）',
    usage: '匹配所有常见视频文件，重命名为「任务名.SxxEyy.扩展名」。识别不到季号时默认 S01；常规改名建议优先使用「识别与命名中心 → 2. 输出命名风格」。',
    example: '「第3集.mp4」→「任务名.S01E3.mp4」',
  },
  {
    key: '$AUTO_MEDIA_TAGS',
    name: 'MoviePilot 自动保留画质与多版本（历史兼容）',
    usage: '自动识别原文件名中的分辨率、片源、HDR/SDR/杜比视界(DV)、帧率(60fps)、编码(H265)与音轨(Atmos)并拼接保留；常规全站多版本命名请优先在「识别与命名中心 → 2. 输出命名风格」选择「多版本留画质」。',
    example: '「沙丘2.2160p.WEB-DL.DV.HDR.60fps.H265.Atmos.mkv」→「沙丘2.S01E01.2160p.WEB-DL.DV.HDR.60fps.H265.Atmos.mkv」',
  },
  {
    key: '$VARIETY_SLOT',
    name: '综艺 Emby 槽位统一命名（历史兼容）',
    usage: '按 Emby 4 位槽位公式（期号×100+档位偏移）归档上/中/下/抢鲜/加更/纯享/先导片；常规配置建议直接在「识别与命名中心 → 3. 分版与特别篇」统一设定综艺编集策略。',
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
  { name: '{tmdb_id}', desc: 'TMDB 作品编号（推荐写成 [tmdbid={tmdb_id}]，无编号时自动清理空括号）', example: '庆余年 [tmdbid=95842].S02E03.mkv' },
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
  { name: '{audio_channels}', desc: '声道数', example: '5.1' },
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
    name: '电影带分辨率与 TMDB 编号',
    tpl: '{title_dot}.{year}.[tmdbid={tmdb_id}].{screen_size}{ext}',
    result: '流浪地球.2.2023.[tmdbid=842675].2160p.mp4',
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
  <div ref="pageRootRef" class="mx-auto max-w-6xl px-4 py-6 md:px-8">
    <!-- Page header + Quick Search -->
    <div class="mb-6 flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
      <div class="flex items-center gap-3">
        <div class="flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-[hsl(var(--primary))]/10">
          <BookOpen class="h-5 w-5 text-[hsl(var(--primary))]" />
        </div>
        <div>
          <h1 class="text-xl font-bold text-[hsl(var(--foreground))]">用户手册与新手向导</h1>
          <p class="text-xs text-[hsl(var(--muted-foreground))]">
            先按场景 5 分钟开播，遇到问题看 1 秒自救卡；下方进阶百科按需查阅（同步至 v3.5.1），点击标题旁 🔗 可复制直达链接
          </p>
        </div>
      </div>

      <div class="relative w-full sm:w-64">
        <Search class="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
        <input
          v-model="tocSearchQuery"
          type="text"
          data-testid="docs-toc-search"
          placeholder="搜章节：夸克 / WebDAV / 追剧 / 排障..."
          class="w-full rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] py-2 pl-8 pr-8 text-xs text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground))] focus:border-[hsl(var(--primary))] focus:outline-none"
        />
        <button
          v-if="tocSearchQuery"
          type="button"
          class="absolute right-2.5 top-1/2 -translate-y-1/2 text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
          aria-label="清空搜索"
          @click="tocSearchQuery = ''"
        >
          <X class="h-3.5 w-3.5" />
        </button>
      </div>
    </div>

    <div class="flex flex-col gap-6 lg:flex-row">
      <!-- TOC -->
      <nav class="lg:w-60 lg:flex-shrink-0">
        <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3 shadow-sm lg:sticky lg:top-4 lg:max-h-[calc(100dvh-9rem)] lg:overflow-y-auto lg:overscroll-contain">
          <div class="mb-2 flex items-center justify-between px-2">
            <span class="text-xs font-semibold tracking-wide text-[hsl(var(--muted-foreground))]">目录</span>
            <button
              type="button"
              data-testid="docs-toc-toggle-all"
              class="text-[11px] font-medium text-[hsl(var(--muted-foreground))] transition-colors hover:text-[hsl(var(--foreground))] cursor-pointer"
              @click="toggleAllGroups"
            >
              {{ allGroupsCollapsed ? '展开全部' : '收起全部' }}
            </button>
          </div>
          <div v-if="filteredTocGroups.length === 0" class="px-2 py-4 text-center text-xs text-[hsl(var(--muted-foreground))]">
            没有找到包含「{{ tocSearchQuery }}」的章节
          </div>
          <div class="space-y-1">
            <div v-for="group in filteredTocGroups" :key="group.id">
              <!-- 分组标题：点击折叠/展开 -->
              <button
                type="button"
                class="flex w-full items-center justify-between gap-2 rounded-md px-2 py-1.5 text-left text-sm font-medium text-[hsl(var(--foreground))] transition-colors hover:bg-[hsl(var(--accent))] cursor-pointer"
                @click="toggleGroup(group.id)"
              >
                <span class="flex min-w-0 flex-1 items-center gap-2">
                  <span class="inline-flex w-4 shrink-0 items-center justify-center text-[14px] leading-none">{{ group.emoji }}</span>
                  <span class="truncate">{{ group.label }}</span>
                </span>
                <ChevronDown
                  class="h-3.5 w-3.5 shrink-0 text-[hsl(var(--muted-foreground))] transition-transform"
                  :class="!tocSearchQuery && collapsedGroups.has(group.id) ? '-rotate-90' : ''"
                />
              </button>
              <!-- 组内条目 -->
              <div v-if="tocSearchQuery || !collapsedGroups.has(group.id)" class="mt-0.5 flex flex-wrap gap-1 lg:ml-3.5 lg:flex-col lg:gap-0.5 lg:border-l lg:border-[hsl(var(--border))] lg:pl-2.5">
                <a
                  v-for="item in group.children"
                  :key="item.id"
                  :href="`#${item.id}`"
                  class="block rounded-md px-2 py-1 text-left text-[13px] leading-snug text-[hsl(var(--muted-foreground))] transition-colors hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--accent-foreground))]"
                  :class="route.hash === `#${item.id}` ? 'bg-[hsl(var(--accent))] font-medium text-[hsl(var(--accent-foreground))]' : ''"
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
        <!-- ================= 章节：5 分钟新手通关与自救 ================= -->
        <div id="quick-start-guide" class="flex scroll-mt-4 items-center gap-2 pt-1">
          <h2 class="text-lg font-bold text-[hsl(var(--foreground))]">🚀 5 分钟新手通关与 1 秒自救</h2>
          <div class="h-px flex-1 bg-[hsl(var(--border))]" />
        </div>

        <!-- 选你的场景 · 5 分钟开播向导 -->
        <section
          id="quick-start"
          data-testid="docs-onboarding-wizard"
          class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm"
        >
          <div class="mb-4 flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 class="group flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
                🎬 选你的使用场景，照着点 4 步就能看片
                <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('quick-start')">
                  <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
                </button>
              </h2>
              <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
                不用先背完所有功能，先点选最贴近你的一条路线，其余进阶设置全部保持默认就行。
              </p>
            </div>
          </div>

          <!-- 3 场景切换卡片 -->
          <div class="mb-4 grid gap-2.5 sm:grid-cols-3">
            <button
              v-for="sc in onboardingScenarios"
              :key="sc.id"
              type="button"
              :data-testid="`docs-scenario-${sc.id}`"
              class="flex flex-col items-start rounded-xl border p-3 text-left transition-all cursor-pointer"
              :class="
                activeOnboardingScenario === sc.id
                  ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary))]/8 shadow-xs'
                  : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.2)] hover:border-[hsl(var(--primary)/0.45)]'
              "
              @click="activeOnboardingScenario = sc.id"
            >
              <div class="flex w-full items-center justify-between gap-2">
                <span class="inline-flex items-center gap-1.5 text-xs font-semibold text-[hsl(var(--primary))]">
                  <Home v-if="sc.id === 'home_nas'" class="h-3.5 w-3.5" />
                  <Cloud v-else-if="sc.id === 'cloud_vps'" class="h-3.5 w-3.5" />
                  <Tv v-else class="h-3.5 w-3.5" />
                  {{ sc.badge }}
                </span>
                <CheckCircle2 v-if="activeOnboardingScenario === sc.id" class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
              </div>
              <div class="mt-1.5 text-sm font-semibold text-[hsl(var(--foreground))]">{{ sc.title }}</div>
            </button>
          </div>

          <!-- 当前场景说明 + 安心提示 -->
          <div class="mb-4 rounded-xl border border-emerald-500/25 bg-emerald-500/8 px-3.5 py-2.5 text-xs leading-relaxed text-[hsl(var(--foreground))]">
            <div class="font-medium text-emerald-700 dark:text-emerald-300">
              <Sparkles class="mr-1 inline h-3.5 w-3.5 align-text-bottom" />
              {{ currentOnboardingScenario.reassure }}
            </div>
            <p class="mt-1 text-[hsl(var(--muted-foreground))]">{{ currentOnboardingScenario.subtitle }}</p>
          </div>

          <!-- 4 步手把手卡片（每步带页面直达按钮） -->
          <div class="grid gap-3 sm:grid-cols-2">
            <div
              v-for="step in currentOnboardingScenario.steps"
              :key="`${currentOnboardingScenario.id}-${step.num}`"
              class="flex flex-col justify-between rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] p-3.5"
            >
              <div class="space-y-1.5">
                <div class="flex items-center gap-2">
                  <span class="flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-[hsl(var(--primary))] text-[11px] font-bold text-[hsl(var(--primary-foreground))]">
                    {{ step.num }}
                  </span>
                  <span class="text-sm font-semibold text-[hsl(var(--foreground))]">{{ step.title }}</span>
                </div>
                <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                  {{ step.desc }}
                </p>
              </div>
              <div class="mt-3 pt-1">
                <a
                  v-if="step.to.startsWith('#')"
                  :href="step.to"
                  class="inline-flex items-center gap-1 rounded-lg bg-[hsl(var(--primary))]/10 px-2.5 py-1 text-xs font-medium text-[hsl(var(--primary))] transition-colors hover:bg-[hsl(var(--primary))]/20"
                >
                  <span>{{ step.ctaLabel }}</span>
                  <ArrowRight class="h-3 w-3" />
                </a>
                <router-link
                  v-else
                  :to="step.to"
                  class="inline-flex items-center gap-1 rounded-lg bg-[hsl(var(--primary))]/10 px-2.5 py-1 text-xs font-medium text-[hsl(var(--primary))] transition-colors hover:bg-[hsl(var(--primary))]/20"
                >
                  <span>{{ step.ctaLabel }}</span>
                  <ArrowRight class="h-3 w-3" />
                </router-link>
              </div>
            </div>
          </div>
        </section>

        <!-- 新手翻车 1 秒自救卡 -->
        <section
          id="quick-rescue"
          data-testid="docs-quick-rescue"
          class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm"
        >
          <div class="mb-3 flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 class="group flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
                <LifeBuoy class="h-4 w-4 text-[hsl(var(--primary))]" />
                新手翻车 1 秒自救卡（按症状直接点去修）
                <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('quick-rescue')">
                  <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
                </button>
              </h2>
              <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
                遇到下面 6 种最常见情况不用到处翻文档，点右下角按钮直达对应设置页就能解决。
              </p>
            </div>
          </div>
          <div class="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
            <div
              v-for="item in quickRescueItems"
              :key="item.id"
              class="flex flex-col justify-between rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.2)] p-3.5"
            >
              <div>
                <div class="text-xs font-semibold text-[hsl(var(--foreground))]">{{ item.symptom }}</div>
                <p class="mt-1.5 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                  {{ item.reason }}
                </p>
              </div>
              <div class="mt-3 flex justify-end">
                <router-link
                  :to="item.to"
                  class="inline-flex items-center gap-1 text-xs font-medium text-[hsl(var(--primary))] hover:underline"
                >
                  <span>{{ item.ctaLabel }}</span>
                  <ArrowRight class="h-3 w-3" />
                </router-link>
              </div>
            </div>
          </div>
        </section>

        <!-- 进阶参考手册分隔提示 -->
        <div class="rounded-xl border border-dashed border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.18)] px-4 py-3 text-xs text-[hsl(var(--muted-foreground))]">
          <strong class="text-[hsl(var(--foreground))]">📚 以下为进阶百科与完整功能说明</strong>（正则重命名、TMDB 模板变量、多账号分流、CAS 秒传、工作流与定时任务等）——新手日常使用无需全看，需要查某一项时直接用右上角搜索框或左侧目录直达即可。
        </div>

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
              <li><strong class="text-[hsl(var(--foreground))]">API Key</strong>：TMDB 开放平台的密钥，在官网注册即可获取。未设置时 TMDB 相关功能（海报、智能重命名、影视发现）不可用。</li>
              <li><strong class="text-[hsl(var(--foreground))]">语言</strong>：刮削元数据（标题、简介）使用的语言，默认 zh-CN（中文）。</li>
              <li><strong class="text-[hsl(var(--foreground))]">海报语言</strong>：优先获取的海报语言，默认 zh-CN。无对应语言海报时自动回退英文。</li>
              <li><strong class="text-[hsl(var(--foreground))]">启用 Guessit 兜底重命名</strong>：当任务关联了 TMDB 但没有配置正则时，用 Guessit 解析文件名并按模板重命名（见下方说明）。关闭后未配正则的文件按原名转存。</li>
              <li><strong class="text-[hsl(var(--foreground))]">剧集 / 电影重命名模板与 TMDB 编号</strong>：位于「系统设置 → 识别与命名 → 输出命名风格」，全站追剧、监控整理与手动整理共用；支持一键开启<strong>作品文件夹自动追加 <code class="rounded bg-[hsl(var(--muted))] px-1">[tmdbid=ID]</code></strong>，也可点击「+ TMDB 编号」在视频文件名模板里直接插入 <code class="rounded bg-[hsl(var(--muted))] px-1">[tmdbid={tmdb_id}]</code>（详见<a href="#tmdb-variables" class="text-[hsl(var(--primary))] hover:underline">模板变量</a>）。</li>
              <li><strong class="text-[hsl(var(--foreground))]">TMDB 剧集组（播出顺序选择）</strong>：监控整理、手动重匹配、追剧任务与 NFO 刮削全链路支持「默认播出顺序 / DVD 顺序 / 绝对集数 / 专属 TMDB 剧集组」，动漫与跨季分版综艺可按剧集组精准归档。</li>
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
            <li><strong class="text-[hsl(var(--foreground))]">综艺命名与自定义模板全站同源</strong>：追剧任务、监控整理与手动整理共享「系统设置 → 识别与命名中心」中的输出命名风格、多套自定义模板方案、综艺命名策略（Emby 4 位槽位 <code class="rounded bg-[hsl(var(--muted))] px-1">slot</code> / 每文件 / 每期）与加更/衍生版策略（同季 / <code class="rounded bg-[hsl(var(--muted))] px-1">Season 00</code> / 排除）；单任务手写正则仅用于一次性过滤或特殊捕获改名。</li>
            <li><strong class="text-[hsl(var(--foreground))]">分享预览逐项勾选与卡片/列表双视图（v2.39.10）</strong>：打开分享链接预览弹窗可直接勾选任意文件，点击底部<strong>「仅转存选中 (N)」</strong>执行一次性精准转存（不影响任务持久化配置）或点<strong>「从第 X 集起追」</strong>一键填充 <code class="rounded bg-[hsl(var(--muted))] px-1">only_after_episode</code>；追剧页顶栏支持切换<strong>「卡片 | 列表」</strong>双视图，任务较多时列表模式可高密度单行速览。</li>
            <li><strong class="text-[hsl(var(--foreground))]">订阅完成后自动删除</strong>：每个追剧任务可单独开启「订阅完成后自动删除任务」；无论通过单卡运行、全部运行、定时调度还是「停止已完结」触发，只要确认已完成转存即自动清理该订阅任务（保留网盘文件与 STRM）。</li>
            <li><strong class="text-[hsl(var(--foreground))]">首次建任务自动首跑、搜源日志合并与跨季续追</strong>：新建追剧任务后系统会自动触发首次执行（无需手动再点一次），且首次 0 集补库不受非播出日跳过限制；点击追剧卡片「日志」可同屏查看搜源、换源、磁力补位与转存全链路记录；支持按链接稳定度择优换源，并可在第一季完结后自动推进续追第二季及后续新季。</li>
            <li><strong class="text-[hsl(var(--foreground))]">高画质等待窗口与自动洗版</strong>：在「系统设置 → 识别与命名中心 → 4. 画质等待与洗版」可按剧集/电影/动漫/综艺分档设定目标画质与黄金等待窗口；4K 识别支持文件名连写（<code class="rounded bg-[hsl(var(--muted))] px-1">4KHDR</code>/<code class="rounded bg-[hsl(var(--muted))] px-1">2160P60</code>）、中文超高清词、就近父目录与无标识单集体积保守兜底，并配四道护栏安全洗版；在 Web 卡片或 TG 通知点<strong>「⚡ 立刻转存」</strong>后会自动触发目录缓存刷新、STRM 增量同步与 Emby 局部刷库。</li>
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
            <li>登录后一键「拉取我的群组与频道」，自由勾选任意公开或私密资源频道开启实时监听，也支持直接粘贴 <code class="rounded bg-[hsl(var(--muted))] px-1">t.me/xxx</code> 公开群或邀请链接一键解析并加入监控；在「捕获记录与测试」页可粘贴频道帖子离线预演正则与链接提取效果，失败记录支持一键重试。</li>
          </ul>
        </section>

        <!-- ================= 章节：监控整理与媒体库维护 ================= -->
        <div id="library-ops-guide" class="flex scroll-mt-4 items-center gap-2 pt-2">
          <h2 class="text-lg font-bold text-[hsl(var(--foreground))]">🧹 整理与媒体库维护</h2>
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
            <li><strong class="text-[hsl(var(--foreground))]">片名替换（左填错词 → 右填正名）</strong>：用于把谐音防和谐目录或简称替换为官方标准中文片名，例如左栏填 <code class="rounded bg-[hsl(var(--muted))] px-1">QYN第二季</code>、右栏填 <code class="rounded bg-[hsl(var(--muted))] px-1">庆余年</code>；注意右栏留空会直接删掉原词。</li>
            <li><strong class="text-[hsl(var(--foreground))]">正则替换</strong>：批量清洗带规律的前后缀，如左栏 <code class="rounded bg-[hsl(var(--muted))] px-1">【[^】]{1,40}】</code>、右栏留空即可清空所有中文方括号推广前缀。</li>
            <li><strong class="text-[hsl(var(--foreground))]">直绑 TMDB</strong>：同名撞车或顽固错配时，输入命中关键词并点「搜片」回填 TMDB ID（可选锁定季号），命中即 100% 秒认不走搜索与 AI。</li>
            <li><strong class="text-[hsl(var(--foreground))]">MPv2 内嵌标识标签</strong>：文件名或目录名直接携带 <code class="rounded bg-[hsl(var(--muted))] px-1">&#123;[tmdbid=209867;type=tv;g=剧集组ID;s=1;e=5]&#125;</code>（支持仅写 <code class="rounded bg-[hsl(var(--muted))] px-1">tmdbid</code> 或按需组合 <code class="rounded bg-[hsl(var(--muted))] px-1">type</code>/<code class="rounded bg-[hsl(var(--muted))] px-1">g</code>/<code class="rounded bg-[hsl(var(--muted))] px-1">s</code>/<code class="rounded bg-[hsl(var(--muted))] px-1">e</code>）时，无状态解析引擎将在最优先 Tier 1 直接锁定作品、剧集组与季集，免二次猜季。</li>
            <li><strong class="text-[hsl(var(--foreground))]">集号偏移与 MPv2 <code class="rounded bg-[hsl(var(--muted))] px-1">&lt;&gt; &gt;&gt;</code> 偏移词</strong>：长篇番剧跨季用绝对集号（如第 13 集实际为 S02E01）时，既可填片名关键词与整数偏移量 <code class="rounded bg-[hsl(var(--muted))] px-1">-12</code>，也支持 MPv2 定位偏移语法 <code class="rounded bg-[hsl(var(--muted))] px-1">前定位词 &lt;&gt; 后定位词 &gt;&gt; EP-12</code>（支持 <code class="rounded bg-[hsl(var(--muted))] px-1">EP</code>、<code class="rounded bg-[hsl(var(--muted))] px-1">+</code>/<code class="rounded bg-[hsl(var(--muted))] px-1">-</code>/<code class="rounded bg-[hsl(var(--muted))] px-1">*</code>/<code class="rounded bg-[hsl(var(--muted))] px-1">//</code> 安全算术表达式与整数步进），精准校准集号。</li>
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
            <li><strong class="text-[hsl(var(--foreground))]">单次自定义模板与综艺编集覆写</strong>：每次手动整理均可临时覆写命名模板（跟随全局 / 标准 / MP 多版本保留 HDR·DV / 自定义）与综艺编集策略（<code class="rounded bg-[hsl(var(--muted))] px-1">date_seq</code> 按发布时间连续独立编集、<code class="rounded bg-[hsl(var(--muted))] px-1">slot</code> Emby 4 位槽位、<code class="rounded bg-[hsl(var(--muted))] px-1">keep_name</code> 仅移目录保原名）。</li>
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
            <li><strong class="text-[hsl(var(--foreground))]">模块职责一目了然</strong>：<strong>整理 → 监控与整理目录</strong>管「增量新文件」（持续监控转存目录自动识别并移入媒体库，支持继承全站输出命名风格与 MP 多版本模板）；<strong>整理 → 文件管理</strong>管「存量目录/单文件手动整理与刮削」；<strong>系统设置 → 分类规则</strong>定义二级分类子目录；<strong>媒体库与刮削补全 → NFO 与海报刮削</strong>只负责给本地 <code class="rounded bg-[hsl(var(--muted))] px-1">.strm</code> 补全 <code class="rounded bg-[hsl(var(--muted))] px-1">.nfo</code> 与海报，绝不移动网盘文件。</li>
            <li><strong class="text-[hsl(var(--foreground))]">计划校对与原生联动</strong>：遇到复杂目录或识别存疑（<code class="rounded bg-[hsl(var(--muted))] px-1">needs_confirm</code>）时，先点「生成计划」，再到<strong>「整理记录 / 计划校对」</strong>筛出待确认项一键纠正 TMDB 或手动锁定季/集/跳过，最后执行落盘；常规「追剧转存 → 整理 → STRM → NFO → 刷库 → 通知」均由系统原生主链路自动完成。</li>
            <li><strong class="text-[hsl(var(--foreground))]">分网盘自适应监控策略（<code class="rounded bg-[hsl(var(--muted))] px-1">MonitorStrategy</code>）</strong>：默认选择「智能增量（推荐）」即可——115 普通目录自动走<strong>生活事件增量驱动</strong>（ProAPI 主通道 + WebAPI 405 自动 24h 兜底，无变更 0 次列目录；若目录含离线下载可一键勾选「此目录含 115 离线下载」）、本地目录走 <strong>inotify 实时监听</strong>、天翼/移动/阿里走<strong>目录修改时间剪枝</strong>（阿里 OpenAPI 额外定向短路）、百度非根目录走 <strong>listall 水位早停增量</strong>，其余网盘走<strong>站内直推定向快扫 + 定时兜底</strong>。</li>
            <li><strong class="text-[hsl(var(--foreground))]">115 极速全量 &amp; O(1) 实时增量 STRM</strong>：在 115 账号「进阶选项」中可按需开启<strong>扁平拉取全量极速建库（<code class="rounded bg-[hsl(var(--muted))] px-1">show_dir=0</code>）</strong>与<strong>15–120 秒高频实时生活事件监听</strong>；增量事件落库后直接 O(1) 直写/迁移/清理对应 <code class="rounded bg-[hsl(var(--muted))] px-1">.strm</code> 并触发 Emby/Jellyfin 局部刷库，免全库重扫，也可在 115 卡片「生活事件」弹窗一键体检与预览流水。</li>
            <li><strong class="text-[hsl(var(--foreground))]">开箱即用默认分类规则</strong>：全新部署自动内置电影 3 条（动画电影 / 华语电影 / 外语电影）与剧集 9 条（国漫 / 日番 / 纪录片 / 儿童 / 综艺 / 国产剧 / <strong>日韩剧</strong> / 欧美剧 / 未分类），支持按顺序微调与自由增删，按「先命中先归类」生效。</li>
            <li><strong class="text-[hsl(var(--foreground))]">三端统一任务级「排除关键词」（v2.60.4）</strong>：追剧任务、监控整理与手动整理全三端均支持独立配置排除关键词（如 <code class="rounded bg-[hsl(var(--muted))] px-1">预告,彩蛋,花絮</code>），按文件名纯子串不区分大小写跳过无 TMDB 衍生视频，独立于且不影响综艺加更正片策略。</li>
          </ul>
        </section>

        <section id="emby-deep-delete" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🗑️ Emby + 神医助手（StrmAssistant）三端回收站联动
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('emby-deep-delete')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-2.5 text-sm text-[hsl(var(--muted-foreground))]">
            <p>支持在 Emby 删除单集或影片时，自动联动清理本地 <code class="rounded bg-[hsl(var(--muted))] px-1">.strm</code> + 数据库索引/缓存 + 网盘回收站，且单集删单集、绝不误删整剧或触发全量 STRM 重建。</p>
            <ol class="list-decimal space-y-1.5 pl-5">
              <li><strong class="text-[hsl(var(--foreground))]">本页生成回调地址</strong>：前往「媒体服务器 → Emby 删剧实时反向同步」，生成并保存安全 Token；建议先开「预演模式」或选「仅清理本地」，确认无误后再切换「联动移入网盘回收站」。若 Emby 与容器的 STRM 路径前缀不一致，配置一条路径映射（严格校验位于 STRM 根目录内）。</li>
              <li><strong class="text-[hsl(var(--foreground))]">Emby 插件填写 Webhook</strong>：在 Emby 后台「插件 → Webhooks → 添加」，填入回调地址 <code class="rounded bg-[hsl(var(--muted))] px-1">/api/inbound/emby/&lt;Token&gt;</code>（JSON 格式）。</li>
              <li><strong class="text-[hsl(var(--foreground))]">选择触发事件</strong>：已安装神医助手（StrmAssistant）时开启其 <code class="rounded bg-[hsl(var(--muted))] px-1">deep.delete</code> 推送；未安装时勾选 Emby 原生 <code class="rounded bg-[hsl(var(--muted))] px-1">library.deleted</code>。</li>
            </ol>
            <ul class="list-disc space-y-1 pl-5 text-xs">
              <li><strong class="text-[hsl(var(--foreground))]">7 元 HMAC 签名与路径反查</strong>：回调携带的 <code class="rounded bg-[hsl(var(--muted))] px-1">/dl2/</code> 链接须通过 7 元 HMAC 验签并匹配本地目录缓存绝对路径，篡改或未签名一律 Fail-Closed 拒绝删盘。</li>
              <li><strong class="text-[hsl(var(--foreground))]">回收站安全红线</strong>：Webhook 联动只移入网盘回收站或软删目录（<code class="rounded bg-[hsl(var(--muted))] px-1">permanent=false</code> + <code class="rounded bg-[hsl(var(--muted))] px-1">require_safe_trash=true</code>），不支持回收站的网盘自动拦截不执行物理删除。</li>
              <li><strong class="text-[hsl(var(--foreground))]">并发防双删与 O(1) 清理</strong>：按文件粒度加锁去抖，防止 <code class="rounded bg-[hsl(var(--muted))] px-1">library.deleted</code> 与 <code class="rounded bg-[hsl(var(--muted))] px-1">deep.delete</code> 并发重投；精准清理单条清单、索引与 Go 直链缓存，零目录遍历卡顿。</li>
            </ul>
          </div>
        </section>

        <!-- ================= 章节：302 代理 / CAS / STRM ================= -->
        <div id="dl302-guide" class="flex scroll-mt-4 items-center gap-2 pt-2">
          <h2 class="text-lg font-bold text-[hsl(var(--foreground))]">🌐 主站播放与分流风控</h2>
          <div class="h-px flex-1 bg-[hsl(var(--border))]" />
        </div>

        <section id="dl302-overview" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🌐 单机播放还是加边缘云？
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('dl302-overview')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 break-words text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <p><strong>先把主站跑通。</strong>把 cloudautostrm 装在家里的网络存储设备（NAS）或小带宽服务器上。主站负责管理网盘、追剧、整理、生成 STRM（只记录播放地址的小文件），开播时再选账号、算出网盘直链。Emby / Jellyfin 扫描这些小文件，展示海报和剧集。</p>
            <div class="grid gap-3 md:grid-cols-2">
              <div class="space-y-2 rounded-lg border border-[hsl(var(--border))] p-3.5">
                <h3 class="font-semibold">一台主站，家里和外面都能看</h3>
                <p>只有一台机器也能用。播放器连<a href="#proxy-settings" class="text-[hsl(var(--primary))] hover:underline">主站 :8097</a>。能直连时，主站把网盘地址交给播放器。需要中转时，服务器替播放器取片再转发，消耗上传带宽。</p>
              </div>
              <div class="space-y-2 rounded-lg border border-primary/30 bg-primary/5 p-3.5">
                <h3 class="font-semibold">40M 主站 + 多台 200M 边缘云</h3>
                <p>只在公网大带宽机器上装 <a href="#strmedge-deploy" class="font-medium text-[hsl(var(--primary))] hover:underline">StrmEdge v1.3.0</a>，例如两台各有 200M 带宽的云服务器（VPS），其中一台可以在海外。每台都是一个播放入口，沿用同一主站和媒体库，无需重新绑盘或生成 STRM。</p>
              </div>
            </div>
            <p class="text-[hsl(var(--muted-foreground))]">一台主站可同时挂多台边缘云。观众连哪台，就用哪台的线路。直连时视频从网盘到播放器，中转时才会用到转发机器的带宽。两台 200M 不会叠成一条 400M 线路。</p>
          </div>
        </section>

        <section id="multi-account-offload" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🔀 主站播放与分流风控推荐设置
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('multi-account-offload')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 break-words text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <p>单账号先到 <router-link to="/settings?section=dl302&sub=routes" class="font-medium text-[hsl(var(--primary))] hover:underline">播放与 302 → 302 路由与加速</router-link> 选「家里 NAS · 默认播放」或「云服务器 · 只直连网盘」。有多个账号时，打开 Pro 的 <router-link to="/drives/routing" class="font-medium text-[hsl(var(--primary))] hover:underline">网盘 → 分流与风控</router-link>，先调顶部这三项。</p>
            <ol class="list-decimal space-y-2 pl-5">
              <li><strong>本机中转流量</strong>。40M 等小带宽主站优先选「只直连网盘」。带宽充足或确实需要中转，选「允许中转」，再到「中转与反向代理」勾选需要的网盘，限制同时播放路数和带宽。百度、迅雷需要中转才能播。</li>
              <li><strong>多号分流方式，强烈推荐选「固定账号」</strong>。同一观众走同一条线路，拖动进度条、切集时尽量沿用同一个账号，减少 115 因观看地址（IP）频繁变化而限制播放的风险。账号受限时仍可能换号。</li>
              <li><strong>换其他网盘播放</strong>。别的网盘也有同一部影片时，推荐「仅外网时换」，在家看原盘，出门优先看副本。想一直优先用原盘就选「仅出故障时换」。没有可用副本时，打开此项也不会凭空多出片源。</li>
            </ol>
            <div class="space-y-2 rounded-lg border border-amber-500/30 bg-amber-500/5 p-3.5">
              <h3 class="font-semibold text-amber-700 dark:text-amber-300">115 防风控保护</h3>
              <p>展开 115，点「一键开启推荐保护」，核对每个账号<strong>同时限 1 个 IP，换 IP 等 120 分钟</strong>。按钮只填空白项，已有设置请进「单号设置」检查。保存后再试播。手机从家里 Wi-Fi 换到移动网络也可能换 IP，保护期内请用其他可用账号或等候。</p>
            </div>
            <h3 class="font-semibold">哪些账号存片，哪些账号播放？</h3>
            <p>主号负责存片、扫库和生成 STRM。播放子号绑定同网盘主号，分担播放，无需再建一套 STRM。先选「优先子号，主号接手」，子号不可用时让主号兜底。想让主号一起分担就选「主号正常参与播放」。</p>
            <ul class="list-disc space-y-1.5 pl-5 text-[hsl(var(--muted-foreground))]">
              <li><strong>123 云盘流量限额</strong>按账号在网盘侧的实际额度算。出现「流量耗尽」时，先查当天剩余额度，改用有余量的账号或副本。调大「单号缓存配额」只增加存片空间，不能增加播放流量。</li>
              <li><strong>光鸭、百度、迅雷、阿里云盘</strong>建议仅用已有副本。先确认子号里有同一部影片，有复制选项时选「只播放子号已有的影片，不自动复制」。缺片时保留主号兜底，光鸭没有回收站，清理前先核对原片。</li>
              <li><strong>需要保护主号</strong>时，先绑定能播的子号或确认其他网盘有可用副本，再选「只存片，不播放」。若开启了「其他账号都没有这部影片时，允许主号临时播放」，缺片时主号通过检查仍可临时播放。要求主号完全不播就关闭该项。</li>
              <li><strong>禁用账号</strong>排在列表底部，不参与分流，角色、主号策略和单号设置等控件会锁定。要调整，请先回 <router-link to="/drives" class="text-[hsl(var(--primary))] hover:underline">网盘账号</router-link> 启用该账号。</li>
            </ul>
            <p>115、夸克、UC 可开「子号之间互传影片」，让已有影片的子号帮忙复制，减少主号分享次数。在「更多设置」查看每日分享上限，在「单号设置」留足网盘空间。「子号清理」用于清理播放副本，与跨盘备份分开管理。</p>
            <details class="rounded-lg border border-[hsl(var(--border))] p-3.5 text-xs">
              <summary class="cursor-pointer font-semibold">同时启用「同盘主/子号分流」与「跨盘分流 / CAS 灾备」时的播放优先级</summary>
              <p class="mt-2">CAS 用文件内容识别同一部影片，方便在其他网盘找备份。保存后可用「模拟预演」查看选号结果。</p>
              <ul class="mt-2 space-y-1.5 text-[hsl(var(--muted-foreground))]">
                <li>第 0 层 · 主动跨盘分流。先看「换其他网盘播放」是否要求优先用其他盘。</li>
                <li>第 1 层 · 同盘选号。按主号保护策略和账号可用情况选择播放账号。</li>
                <li>第 2 层 · 故障换盘。原盘无法播放时，尝试已核对过的其他网盘副本，原 STRM 不用改。</li>
                <li>第 3 层 · 防穿透保护。换盘后仍按目标盘的主号保护规则选号，避免绕过子号直接用主号。</li>
              </ul>
            </details>
          </div>
        </section>

        <section id="proxy-settings" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🔀 主站 :8097 反代与播放探针
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('proxy-settings')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 break-words text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <p>反代就是让主站代收播放器的请求，再转给媒体库。单机用这个入口就能保留原有 STRM 里的内网地址。使用边缘云时，节点可直接连接原始媒体库，无需再串一次主站 :8097。</p>
            <ol class="list-decimal space-y-2 pl-5">
              <li>确认主站和媒体库能读到同一批 STRM 文件。用 Docker 安装的主站要把容器端口映射到机器上，写成 <code>8097:8097</code>，修改后重新创建容器。<a href="#external-playback" class="text-[hsl(var(--primary))] hover:underline">外网方案二有示例</a>。</li>
              <li>打开 <router-link to="/settings?section=dl302&sub=proxy" class="font-medium text-[hsl(var(--primary))] hover:underline">播放器反代</router-link>，添加目标并选 Emby 或 Jellyfin。目标填媒体库原地址，如 <code>http://192.168.1.100:8096</code>，监听端口填 <code>:8097</code>。勾选「启用」和「改写 PlaybackInfo」（让播放器使用新入口），保存后确认「监听运行中」。路径映射先留空，多个目录同名匹配错时再填写两边对应的目录。</li>
              <li>播放器改连 <code>http://192.168.1.100:8097</code>，示例地址请换成主站地址。外面还有 Lucky 或 Nginx 转发时，把播放域名指向主站 :8097，保留观众原地址和播放器标识。只把自己管理的转发机器地址加入「可信反代 IP / 网段白名单」。</li>
              <li>打开 <router-link to="/settings?section=dl302&sub=routes&focus=probe" class="font-medium text-[hsl(var(--primary))] hover:underline">播放探针</router-link>，粘贴一条 .strm 文件里的完整播放地址，勾选「试读文件开头，检查是否可播放」，点「检查播放」。看到 <strong>206（分段试读正常）</strong>，说明主站能读到这部片的一段视频。</li>
            </ol>
            <p class="rounded-lg border border-primary/30 bg-primary/5 p-3.5">再用手机关闭 Wi-Fi，从播放域名登录，播放同一部片并拖动进度条。试读通过但手机打不开，先查域名转发和播放器填的端口。</p>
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
          <div class="rounded-lg border border-[hsl(var(--border))]">
            <table class="w-full table-fixed text-sm">
              <thead class="bg-[hsl(var(--muted))]/60">
                <tr>
                  <th class="w-[34%] px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))] sm:w-[210px]">参数</th>
                  <th class="w-[66%] px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))] sm:w-auto">说明</th>
                </tr>
              </thead>
              <tbody class="text-[hsl(var(--foreground))]">
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="break-words px-3 py-2 align-top font-medium">CAS 文件生成目录</td>
                  <td class="break-words px-3 py-2 align-top text-[hsl(var(--muted-foreground))]">生成的 .cas 文件统一上传到网盘的该目录（如 /cas），所有驱动账号共用。留空则 CAS 功能不可用。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="break-words px-3 py-2 align-top font-medium">CAS 并发 Worker</td>
                  <td class="break-words px-3 py-2 align-top text-[hsl(var(--muted-foreground))]">同时处理几个文件的 CAS 生成（1-32），默认 4。与复制任务的并发相互独立。值越大越快，但占用更多带宽和网盘请求配额。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="break-words px-3 py-2 align-top font-medium">STRM 扫描路径</td>
                  <td class="break-words px-3 py-2 align-top text-[hsl(var(--muted-foreground))]">CAS 任务的扫描目录，<strong>复用各网盘账号配置中的「STRM 扫描路径」</strong>，仅处理目录缓存里缺少 rapid record 的视频文件。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="break-words px-3 py-2 align-top font-medium">快速计算（fast_compute）</td>
                  <td class="break-words px-3 py-2 align-top text-[hsl(var(--muted-foreground))]">自研 Python CAS 引擎优先复用本地 WAL 哈希缓存（<code class="break-all rounded bg-[hsl(var(--muted))] px-1">cas_hash_cache</code>）跳过重复下载，未命中时单遍流式同步算出 MD5 / SHA1 / SHA256 / 115 pre_sha1 / 天翼 10 MiB slice_md5（绝不将大视频落盘）。</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div class="mt-3 rounded-lg border border-emerald-500/30 bg-emerald-500/5 p-3.5 text-xs leading-relaxed text-[hsl(var(--muted-foreground))] space-y-2">
            <div>
              <strong class="text-emerald-700 dark:text-emerald-300">✨ CAS 2.0 纯 Python 原生秒传、各盘哈希矩阵与真实收益：</strong>
              内置纯 Python 原生 CAS 引擎已是默认唯一引擎，开箱即用无需额外配置环境变量，默认启用 <code class="rounded bg-[hsl(var(--muted))] px-1">fast_compute=true</code> 优先复用本地缓存与网盘自带哈希，支持 8 大源盘流式多哈希校验（HTTP 200 忽略 Range 自动熔断 + 字节截断校验防毒化）、7 盘原生秒传（天翼 189 / 115 / 移动 139 / 123 / 夸克 / UC / 阿里云盘）、<strong>单文件只读秒传试算</strong>（严格区分 <code class="rounded bg-[hsl(var(--muted))] px-1">rapid_hit_drives</code> 与 <code class="rounded bg-[hsl(var(--muted))] px-1">rapid_ready_drives</code>），以及按目标盘权威算法严格对齐的 <code class="rounded bg-[hsl(var(--muted))] px-1">dedupe_strict=True</code> 去重（哈希或体积不匹配时严格拒绝穿透复用）。
            </div>
            <ul class="list-disc space-y-1 pl-5">
              <li><strong class="text-[hsl(var(--foreground))]">各网盘原生哈希算法矩阵与真实 0 流量互秒方向</strong>：<code class="rounded bg-[hsl(var(--muted))] px-1">123 / 189 / 百度 / 光鸭</code>＝整文件 MD5（其中天翼 189 对 <code class="rounded bg-[hsl(var(--muted))] px-1">&gt;10 MiB</code> 大文件额外要求 10 MiB 分片聚合 <code class="rounded bg-[hsl(var(--muted))] px-1">slice_md5</code>），<code class="rounded bg-[hsl(var(--muted))] px-1">quark / uc</code>＝MD5 + SHA1，<code class="rounded bg-[hsl(var(--muted))] px-1">115</code>＝SHA1 + 前 128 KiB <code class="rounded bg-[hsl(var(--muted))] px-1">pre_sha1</code>，<code class="rounded bg-[hsl(var(--muted))] px-1">aliyun</code>＝SHA1 + 8B <code class="rounded bg-[hsl(var(--muted))] px-1">proof_code</code>，<code class="rounded bg-[hsl(var(--muted))] px-1">139</code>＝SHA256。不同哈希家族无法靠中间网盘当跳板凭空转换（例如 115 与阿里云盘均只提供 SHA1，无法零流量转出 123/189/139 所需的 MD5 或 SHA256），异算法跨盘首次生成需由大宽带节点单遍流式算一次哈希并写入缓存。</li>
              <li><strong class="text-[hsl(var(--foreground))]">实事求是 3 大真实收益</strong>：① <strong>真正 0 流量跨盘秒传方向</strong>：<code class="rounded bg-[hsl(var(--muted))] px-1">天翼 189 / 夸克 / UC / 百度 / 光鸭 → 123 云盘</code>（MD5 直通）、<code class="rounded bg-[hsl(var(--muted))] px-1">115 ↔ 阿里云盘</code>（SHA1 直通，转 115 仅拉前 128 KiB）以及同盘互秒（<code class="rounded bg-[hsl(var(--muted))] px-1">123→123</code>、<code class="rounded bg-[hsl(var(--muted))] px-1">139→139</code>、<code class="rounded bg-[hsl(var(--muted))] px-1">115→115</code>）；② 跨盘 CAS（<code class="rounded bg-[hsl(var(--muted))] px-1">/cas/</code>）与风控工作台的同盘子号缓存（<code class="rounded bg-[hsl(var(--muted))] px-1">/_cloudautostrm_play_cache/</code>）目录、账本与写锁完全分离、互不冲突；③ 播放当前集时自动在后台静默预准备下两集，并支持 4 路并发加速与冷门副本定时瘦身（保留 <code class="rounded bg-[hsl(var(--muted))] px-1">.cas</code> 清单，后续点播随时零流量秒传恢复，始终保护在播与热门影片）。</li>
              <li><strong class="text-[hsl(var(--foreground))]">生命周期联动与远端 <code class="rounded bg-[hsl(var(--muted))] px-1">/cas/</code> 孤儿清理</strong>：源视频删除、改名或追剧 4K 洗版替换旧文件时，自动把旧副本标为 <code class="rounded bg-[hsl(var(--muted))] px-1">orphaned</code> 并合并写 <code class="rounded bg-[hsl(var(--muted))] px-1">.cas</code> 侧车（不误删他号副本、不播回旧版），删号同步级联清理；在「CAS 多源灾备资产看板」清理孤儿时支持先预演预览，并可按需勾选清理托管灾备目录内的远端孤儿副本（自动阻断迅雷/光鸭物理强删）。</li>
              <li><strong class="text-[hsl(var(--foreground))]">全量备份与恢复（统一主库 <code class="rounded bg-[hsl(var(--muted))] px-1">app.db</code> / MySQL + <code class="rounded bg-[hsl(var(--muted))] px-1">data/cas_store/*.cas</code>）</strong>：CAS 任务与哈希缓存表已并入统一主库（<code class="rounded bg-[hsl(var(--muted))] px-1">app.db</code> / MySQL），系统全量备份快照自动一致性纳入主库及 <code class="rounded bg-[hsl(var(--muted))] px-1">data/cas_store/*.cas</code> 清单并校验 <code class="rounded bg-[hsl(var(--muted))] px-1">sha256</code>；在 <code class="rounded bg-[hsl(var(--muted))] px-1">full_database</code> 模式下恢复将原子还原上述数据并热刷新引擎缓存（<code class="rounded bg-[hsl(var(--muted))] px-1">config_only</code> 模式保持不覆盖）。</li>
            </ul>
          </div>
          <div class="mt-3 rounded-lg border border-sky-500/30 bg-sky-500/5 p-3.5 text-xs leading-relaxed text-[hsl(var(--muted-foreground))] space-y-1.5">
            <div class="font-semibold text-sky-700 dark:text-sky-300">🤖 CAS 自动化增量任务（v2.45.0 · 默认关闭，按需开启）</div>
            <p>在「系统设置 → 播放与 302 → CAS 设置」顶部卡片中，可开启全自动 CAS 备源生成，无需每次手动点击：</p>
            <ul class="list-disc space-y-1 pl-5">
              <li><strong class="text-[hsl(var(--foreground))]">模式 A · 入库事件防抖增量</strong>：追剧转存、监控整理或跨盘同步完成后，自动把新增视频路径投入 60 秒防抖队列合并去重，批量生成 <code class="rounded bg-[hsl(var(--muted))] px-1">.cas</code> 备源；</li>
              <li><strong class="text-[hsl(var(--foreground))]">模式 B · 夜间低峰定时补漏</strong>：接入调度日历（默认每日 <code class="rounded bg-[hsl(var(--muted))] px-1">03:30</code>），自动巡检漏缺文件补齐秒传备源；</li>
              <li><strong class="text-[hsl(var(--foreground))]">6 道防风控与防撑爆护栏</strong>：① <strong>仅零流量快算（默认开）</strong>：仅使用本地已缓存哈希或源盘自带同算法哈希，绝不发起大文件下载流；② <strong>小带宽云服务器自动锁零流量</strong>：在运行环境选「云服务器 · 小带宽纯 302」后自动跳过需整片下载算哈希的跨算法目标盘，绝不拖垮 VPS 带宽；③ <strong>目标账号空间与单文件体积上限预检</strong>：在发送任何秒传写请求前校验目标盘单文件上限、剩余空间（含 1.2 倍余量与最小预留）及批内累计写入量，超限直接提前跳过；④ <strong>单轮预算上限</strong>（默认 20 个文件 / 50 GB，超额顺延下一轮）；⑤ <strong>低峰时间窗</strong>（支持跨零点如 <code class="rounded bg-[hsl(var(--muted))] px-1">01:00–06:30</code>）；⑥ <strong>写入协调锁避让</strong>：正在整理/搬运/自动复制的账号目录自动跳过不冲突；</li>
              <li><strong class="text-[hsl(var(--foreground))]">外网 302 黄金搭配</strong>：推荐在「目标网盘账号」明确仅勾选跨盘备源盘（如 <strong>移动 139 / 天翼 189 / 123</strong>，不要把 115 播放子号混选进跨盘目标）；追剧直存优先落 <strong>天翼 189</strong> 即可零流量顺手秒传至 <strong>123 云盘</strong>；家里大宽带 NAS 夜间低峰单遍流式算一次哈希后，115 / 夸克 / UC 也可秒传备源到 189 / 139，外网经 WebDAV 或 <code class="rounded bg-[hsl(var(--muted))] px-1">:8097</code> 反代即可升格真 302 直连，0 占家宽与 FRP 带宽。</li>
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
              <strong class="text-amber-700 dark:text-amber-300">为什么在外面能看到海报，却打不开影片？</strong>
              媒体库能通过域名打开，但 .strm 里可能仍是家里的内网地址，手机在外面无法访问。下列三种方案任选一种。Lucky 是域名转发工具，FRP 可让外网通过云服务器连回家里的服务。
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
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">真 302 盘直接 302 跳网盘 CDN，0 占家宽上行</td>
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

            <div class="space-y-2.5 rounded-lg border border-primary/30 bg-primary/5 p-4">
              <h3 class="text-sm font-semibold">方案二 · 用主站 :8097 转发 Emby / Jellyfin 请求</h3>
              <p class="text-xs text-[hsl(var(--muted-foreground))]">手机 → 播放域名 → Lucky → 主站 :8097 → 媒体库 :8096。主站把内网播放地址换成播放器能访问的地址，原 .strm 文件保持不变。</p>
              <p class="text-xs">在主站的 Docker 配置中核对以下两项。保留原有端口和其他设置，只补缺少的内容。第一项表示保存有效目标后自动开启反代，第二项让播放器能连到 8097。</p>
              <pre class="overflow-x-auto rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] p-2.5 font-mono text-xs">environment:
  - REVERSE_PROXY_302_ENABLED=auto
ports:
  - "8097:8097"</pre>
              <p class="text-xs">修改配置后重建主站容器，再按<a href="#proxy-settings" class="text-[hsl(var(--primary))] hover:underline">主站反代与播放探针</a>添加目标、配置转发并试播。若要把播放入口放在另一台大带宽服务器上，见<a href="#strmedge-deploy" class="text-[hsl(var(--primary))] hover:underline">边缘云部署</a>。</p>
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
                    <td class="px-3 py-2 font-medium">方案二配置目标后状态显示已禁用或无法访问</td>
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">确认 <code class="rounded bg-[hsl(var(--muted))] px-1">docker-compose.yaml</code> 未把 <code class="rounded bg-[hsl(var(--muted))] px-1">REVERSE_PROXY_302_ENABLED</code> 设为 <code class="rounded bg-[hsl(var(--muted))] px-1">0</code>（默认 <code class="rounded bg-[hsl(var(--muted))] px-1">auto</code> 即可自动热启），且已映射 <code class="rounded bg-[hsl(var(--muted))] px-1">8097:8097</code> 并重建容器。</td>
                  </tr>
                  <tr class="border-t border-[hsl(var(--border))]">
                    <td class="px-3 py-2 font-medium">方案二外网点播放依然连内网 IP 或 115 报 403</td>
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">确认 Lucky 转发到主站 :8097，保留观众地址和播放器标识。检查是否勾选「改写 PlaybackInfo」，主站与媒体库能否读取同一份 STRM 目录。115 发现播放器标识改变时可能拒绝播放。</td>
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

        <!-- ===== 自研 /dl2/ 10 盘播放与多路提速 ===== -->
        <section id="dl2-native" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            ⚡ 自研 /dl2/ 10 盘播放与多路提速
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('dl2-native')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <p>STRM 里的 <code>/dl2/</code> 地址会让主站按网盘、登录方式和线路选择播放方式。直连时播放器从网盘读取视频，中转时可把大文件分成小段、同时读取多段，缓解单路限速。</p>
            <ul class="list-disc space-y-1.5 pl-5 text-[hsl(var(--muted-foreground))]">
              <li><strong>优先直连</strong>。天翼、115、移动、123、阿里、光鸭可先试直连。光鸭遇到限速时，可在允许中转的机器上试多路提速。</li>
              <li><strong>需要中转</strong>。百度、迅雷要先允许中转并勾选相应网盘。夸克、UC 原画限速也可试多路中转，多人同时看同一片段时可共用已读取的内容。</li>
              <li><strong>想节约上传带宽</strong>。夸克、UC 可试「内外网都用云端转码直连」。由网盘提供处理过的版本，画质取决于网盘提供的清晰度。要看原片请选原画。</li>
              <li><strong>播放慢或失败</strong>。在「播放记录」点「看原因」，检查是否遇到账号保护、禁止中转或转发机器未登记。</li>
              <li><strong>对外开放播放地址</strong>。建议在「302 路由与加速」生成播放密钥，再更新已有 STRM，让播放链接带上密钥。不要公开分享完整地址。</li>
              <li><strong class="text-[hsl(var(--foreground))]">核对缺漏 vs 检查坏链</strong>：「STRM 运维 → 三方对账与坏链检查」集成<strong>核对缺漏</strong>（对比网盘缓存、本地 <code class="rounded bg-[hsl(var(--muted))] px-1">/strm</code> 与 Emby 查漏，只查不删）与<strong>检查坏链</strong>（抽查并修复本系统 <code class="rounded bg-[hsl(var(--muted))] px-1">.strm</code>，自动跳过回收区与外部工具文件）。</li>
              <li><strong class="text-[hsl(var(--foreground))]">自动下一集预热 &amp; 外部解析 API</strong>：播放当前集时自动异步预热下一集直链；同时开放 <code class="rounded bg-[hsl(var(--muted))] px-1">POST /api/dl2/resolve</code> 供第三方反代按需获取直链与过期时间（默认隐藏账号名与内部账号 ID）。</li>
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
                  <td class="px-3 py-2 font-medium">源优先级</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">视频优先：优先用原始视频文件生成 STRM；CAS 优先：优先用 .cas 文件生成（配合秒传播放）。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">生成方式</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">提供<strong>按账号分目录（推荐）</strong>与<strong>扁平合并</strong>两种独立布局（均内置文件 ID 锚点秒开与精准选号，详细对比见下表）；存量旧版 <code class="rounded bg-[hsl(var(--muted))] px-1">/dl/auto/</code> 链接后端持续兼容播放。</td>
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
                  <td class="px-3 py-2 font-medium">伴随字幕/NFO 镜像与多目录分库</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">外挂字幕同步分为<strong>「仅新入库增量拉取（推荐）/ 手动全量补扫 / 关闭」</strong>三档，自动将同目录 ≤20MB 的外挂字幕、NFO 与海报限速镜像到本地 .strm 旁，并联动 Emby/Jellyfin 局部刷库；同账号配了多个扫描目录时，可按需开启「保留顶层扫描目录」各自独立分库。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">媒体信息零风控补齐 &amp; 幽灵死链自愈</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">「媒体库健康 → 媒体信息补齐」支持优先查询 <strong>SHA-1 媒体信息缓存服务</strong>（仅发文件指纹与体积，不传文件名也不取网盘直链），并内置可选「本地 64 KiB 轻探测」兜底，全程后台进度条执行；同时自动登记非 115 网盘连续 2 次确认 404 的幽灵死链，支持预演后安全清理自有 <code class="rounded bg-[hsl(var(--muted))] px-1">.strm</code>。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">首次全量 4 项防护</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">内置单飞并发锁（防重复触发）、刷新限流退避、中断断点续传，以及按账号同步时的孤儿清理降级保护（单盘同步绝不误删其他网盘的 .strm；清理孤儿请执行不指定账号的全量同步）。</td>
                </tr>
              </tbody>
            </table>
          </div>

          <div class="mt-4 space-y-2">
            <h3 class="text-xs font-semibold text-[hsl(var(--foreground))]">
              按账号分目录（推荐） vs 扁平合并 · 白话选型对比
            </h3>
            <div class="overflow-x-auto rounded-lg border border-[hsl(var(--border))]">
              <table class="w-full min-w-[580px] text-xs">
                <thead class="bg-[hsl(var(--muted))]/60">
                  <tr>
                    <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">对比维度</th>
                    <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">按账号分目录（推荐）</th>
                    <th class="px-3 py-2 text-left font-medium text-[hsl(var(--muted-foreground))]">扁平合并（flat）</th>
                  </tr>
                </thead>
                <tbody class="divide-y divide-[hsl(var(--border))] text-[hsl(var(--foreground))]">
                  <tr>
                    <td class="px-3 py-2 font-medium">本地目录结构</td>
                    <td class="px-3 py-2 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">/strm/账号名/电影/片名.strm</td>
                    <td class="px-3 py-2 font-mono text-[11px] text-[hsl(var(--muted-foreground))]">/strm/电影/片名.strm</td>
                  </tr>
                  <tr>
                    <td class="px-3 py-2 font-medium">内链防伪锚点与选号</td>
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]" colspan="2">
                      两种方式均默认内嵌 <code class="rounded bg-[hsl(var(--muted))] px-1">?fid=&amp;aid=&amp;sig=</code> 防伪锚点，起播验签后直连对应网盘账号精准秒开、绝不串号（云端移动文件后自动按路径回退兜底）。
                    </td>
                  </tr>
                  <tr>
                    <td class="px-3 py-2 font-medium">同名片源处理</td>
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">各账号各自保留一份，Emby/Jellyfin 自动识别为多版本可手动切换。</td>
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">只保留高优先级主力盘的一份；低优账号增量入库不会篡位覆盖主力盘。</td>
                  </tr>
                  <tr>
                    <td class="px-3 py-2 font-medium">孤儿清理与删源保护</td>
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">按账号完全隔离，单盘离线或未扫完不影响其他账号正常清理。</td>
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">任一参与账号扫盘未完成时整库暂停孤儿清理；单盘删源时自动跨盘检查同路径副本防误删。</td>
                  </tr>
                  <tr>
                    <td class="px-3 py-2 font-medium">适用场景</td>
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">多网盘、多账号、万级以上大库首选。</td>
                    <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">仅适合各盘片源不重叠、希望 Emby 只挂单一根目录的轻量场景。</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
              旧版兼容说明：早期生成的 <code class="rounded bg-[hsl(var(--muted))] px-1">/dl/auto/</code> 跨盘自动链接后端持续兼容播放；因旧模式不支持文件 ID 锚点秒开，建议老用户在「STRM 控制卡」切换到上述任一方式后点击「按本地缓存快速重写」完成无痛升级。
            </p>
          </div>
        </section>

        <div id="strmedge-guide" class="flex scroll-mt-4 items-center gap-2 pt-2">
          <h2 class="text-lg font-bold text-[hsl(var(--foreground))]">☁️ StrmEdge 边缘云网关</h2>
          <div class="h-px flex-1 bg-[hsl(var(--border))]" />
        </div>

        <section id="strmedge-deploy" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🚀 StrmEdge v1.3.0 · 4 步部署与一键配对
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('strmedge-deploy')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 break-words text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <p>先用<a href="#proxy-settings" class="text-[hsl(var(--primary))] hover:underline">主站播放探针</a>试读一部影片。边缘云需要分别连通主站（获取播放地址）和 Emby / Jellyfin（获取媒体库）。如果主站在家，先让两台机器通过专用网络互通，或为节点配置能访问主站的加密地址。</p>
            <div v-for="step in edgeSetup" :id="`strmedge-${step.id}`" :key="step.id" class="scroll-mt-4 space-y-2.5 rounded-lg border border-[hsl(var(--border))] p-3.5">
              <h3 class="font-semibold">{{ step.title }}</h3>
              <p>{{ step.instructions }}</p>
              <div v-if="step.id === 'pair'" class="space-y-2">
                <router-link to="/settings?section=plugins&builtin=edge_gateway" class="inline-flex items-center gap-1 font-medium text-[hsl(var(--primary))] hover:underline">
                  打开主站边缘网关 <ArrowRight class="h-3.5 w-3.5" />
                </router-link>
                <p>在边缘云的 <code>/opt/strmedge</code> 下新建下面两个文件。第一个文件的 <code>image</code> 一行要与第一步导入的镜像名和版本完全一致。第二个文件叫 <code>.env</code>，文件名以点开头，别加 .txt。</p>
                <p>在两个等号后分别填写<strong>自己生成的管理员密钥</strong>（建议至少 16 位随机字母和数字）和<strong>主站生成的完整配对码</strong>。一机一码，10 分钟内用一次。不要把密钥或配对码发给观众，也不要用主站登录密码代替。</p>
              </div>
              <div v-for="block in step.blocks" :key="block.label" class="min-w-0 rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))]">
                <div class="flex flex-wrap items-center justify-between gap-2 border-b border-[hsl(var(--border))] px-3 py-1.5 text-xs">
                  <span class="font-medium">{{ block.label }}</span>
                  <button type="button" class="rounded px-2 py-1 font-medium text-[hsl(var(--primary))] hover:bg-[hsl(var(--accent))]"
                    :aria-label="`复制${block.label}`" @click="copyEdgeBlock(block.label, block.code)">
                    <span aria-live="polite">{{ edgeCopyStatus[block.label] || '复制' }}</span>
                  </button>
                </div>
                <pre class="overflow-x-auto p-3 font-mono text-xs leading-relaxed"><code>{{ block.code }}</code></pre>
              </div>
              <p class="text-[hsl(var(--muted-foreground))]">{{ step.note }}</p>
            </div>
            <div class="space-y-2 rounded-lg border border-amber-500/30 bg-amber-500/5 p-3.5">
              <h3 class="font-semibold text-amber-700 dark:text-amber-300">防多端共享，先观察再拦截</h3>
              <p>在「播放与配置 → 账号共享与防盗链 → 限制账号共享」按家庭人数填每位用户同时播放上限和设备数上限。填 0 表示该项不限。超限处理方式有三档，选好后点「保存并应用」。</p>
              <ul class="list-disc space-y-1.5 pl-5">
                <li><strong>仅提醒</strong>，允许继续播放。刚上线先用这档，看看家人切换手机和电视是否会触发提醒。</li>
                <li><strong>柔和拦截</strong>，选「拒绝新的播放请求」。已在看的设备继续播，新设备要等有人退出。</li>
                <li><strong>踢旧设备</strong>，选「依次停止较早的冲突播放，符合限制后放行」。适合希望新设备优先接着看的家庭。</li>
              </ul>
            </div>
          </div>
        </section>

        <section id="strmedge-nodes" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🌏 一台主站配多台边缘云
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('strmedge-nodes')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 break-words text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <p>每加一台机器，都在主站重新生成一个配对码，在新机器上重复<a href="#strmedge-deploy" class="text-[hsl(var(--primary))] hover:underline">上面四步</a>。每台用独立的管理员密钥和数据目录，不要复制第一台的数据库。配对成功并向主站报到后，节点自动继承主站有效的 Pro 权益。</p>
            <div class="grid gap-3 md:grid-cols-2">
              <div class="space-y-1.5 rounded-lg border border-[hsl(var(--border))] p-3.5">
                <h3 class="font-semibold">节点 A · 仅 307 跳转</h3>
                <p>给能直连网盘的观众用。播放器拿到地址后自己取片，节点不转发视频。适合节约服务器流量。</p>
              </div>
              <div class="space-y-1.5 rounded-lg border border-[hsl(var(--border))] p-3.5">
                <h3 class="font-semibold">节点 B · 307 + 代理中转</h3>
                <p>给需要中转的网盘或线路用。能直连时照常跳转，需要时由这台 200M 机器取片再转发。只给自己管理、与主站加密互通的机器开这项权限。</p>
              </div>
            </div>
            <p class="rounded-lg border border-amber-500/30 bg-amber-500/5 p-3.5"><strong>主站选了「只直连网盘」，节点也不能中转。</strong>要用节点 B，请在 <router-link to="/drives/routing" class="font-medium text-[hsl(var(--primary))] hover:underline">分流与风控</router-link> 选「允许中转」，勾选对应网盘并设置路数和带宽上限。主站和允许中转的节点会分配这些额度，主站也可能转发视频。40M 主站请从小额度试起，别照搬 200M。</p>
            <p><strong>逐台验收。</strong>给每台机器各配一个加密播放域名，分别转发到各自的 :8097。让手机用移动网络依次连接两个域名，登录同一媒体库，播放并拖动同一部影片。回到主站「边缘节点实时看板」，确认对应节点在线，查看直连、中转路数和已用带宽。需要换线路就在播放器里换服务器地址。</p>
          </div>
        </section>

        <section id="playback-clients" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            📺 播放器设置与 302、307 跳转
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('playback-clients')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 break-words text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <p>添加 Emby / Jellyfin 服务器时，单机填主站播放入口，多节点填选中的边缘云播放域名。局域网可直接填 <code>http://机器地址:8097</code>。登录用媒体库账号，<strong>:8098 只供管理员使用</strong>。</p>
            <ul class="list-disc space-y-2 pl-5">
              <li><strong>Infuse</strong> 推荐「直接模式」，打开媒体库时按需读取海报和片单，不用等整库同步。视频是否直连网盘还要看主站和节点设置。</li>
              <li><strong>VidHub / SenPlayer / 爆米花</strong> 添加对应媒体服务器，优先用内置播放器和原画。若手动设置过播放器标识，先恢复默认，减少 115 拒绝播放的情况。</li>
              <li><strong>Emby / Jellyfin 官方端</strong> 把本地和远程画质都设为「原始画质」，关闭自动降画质。设备能直接播放原片时，可在媒体库用户权限中禁用视频转码，避免服务器重新压制。若只有某部片黑屏，先关掉需要压进画面的字幕，或恢复转码再试。</li>
              <li><strong>MPV / Kodi</strong> 可用 MPV 打开 .strm 里的完整播放地址，或在 Kodi 的媒体库插件里填播放域名。直接打开文件里的地址会走文件指向的服务器，要验证边缘云请从节点入口播放。</li>
            </ul>
            <p class="rounded-lg border border-primary/30 bg-primary/5 p-3.5"><strong>302 和 307 会影响画质吗？</strong>主站常用 302，StrmEdge 用 307，都是让播放器跳到真正的取片地址。307 还要求跳转时保留原来的请求方式。主流播放器原生支持这两种跳转，无需另装插件。看同一份原片、走同一条线路时，两种跳转的看片速度和画质一样。卡顿先查网盘限速、线路和是否在转码。</p>
          </div>
        </section>

        <section id="strmedge-faq" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🛠️ 播放与边缘云常见故障速查
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('strmedge-faq')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 break-words text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <dl class="space-y-3">
              <div>
                <dt class="font-semibold">速度卡在 100KB/s 左右</dt>
                <dd class="mt-1">先看「播放记录 → 看原因」，用同一部片对比直连和中转。夸克、UC 原画直连慢，可到 <router-link to="/settings?section=dl302&sub=quark" class="text-[hsl(var(--primary))] hover:underline">网盘专属策略</router-link> 试云端转码直连。想保留原画且带宽够，再试多路中转。走边缘云时同时检查主站是否允许该盘中转、节点是否有中转额度。</dd>
              </div>
              <div>
                <dt class="font-semibold">宝塔导入 .tar.gz 失败</dt>
                <dd class="mt-1">检查包是否传完整、是否匹配服务器型号。回到<a href="#strmedge-import" class="text-[hsl(var(--primary))] hover:underline">第一步</a>，在终端从文件所在目录直接导入原包。启动时若提示找不到镜像，按导入结果修改配置里的镜像名和版本。</dd>
              </div>
              <div>
                <dt class="font-semibold">启动报 unable to open database file (14)</dt>
                <dd class="mt-1">数据库目录无法写入。在 <code>/opt/strmedge</code> 下执行 <code>docker compose stop</code>，核对映射到 <code>/data</code> 的目录，补做<a href="#strmedge-permissions" class="text-[hsl(var(--primary))] hover:underline">第二步权限设置</a>，再执行 <code>docker compose up -d</code>。保留原数据库。</dd>
              </div>
              <div>
                <dt class="font-semibold">配对失败，主站地址填了 127.0.0.1</dt>
                <dd class="mt-1">这个地址只指向当前机器，在容器里就指容器自己。改用节点能访问的主站域名或专用网络地址，确认能连到主站，再生成新码。若后台已有在线节点，无需重复配对。否则可在 :8098 的「上游与配对」粘贴新码，点「配对并连接」。</dd>
              </div>
              <div>
                <dt class="font-semibold">外网打不开 :8098 后台</dt>
                <dd class="mt-1">示例限制了公网直连，直接访问公网地址会失败。先在边缘云的 <code>/opt/strmedge</code> 下运行 <code>docker compose ps</code>，确认服务在运行且已映射 8098。再按<a href="#strmedge-admin" class="text-[hsl(var(--primary))] hover:underline">第四步</a>建立通道，确认电脑能登录服务器、终端未关闭。若电脑的 8098 已被占用，把命令中第一个 8098 换成 18098，浏览器改开 <code>http://127.0.0.1:18098</code>。无需向所有人开放管理端口。</dd>
              </div>
            </dl>
          </div>
        </section>

        <!-- ================= 章节：可视化工作流与 PT 扩展 ================= -->
        <div id="automation-plugins-guide" class="flex scroll-mt-4 items-center gap-2 pt-2">
          <h2 class="text-lg font-bold text-[hsl(var(--foreground))]">⚡ 工作流与 PT 扩展</h2>
          <div class="h-px flex-1 bg-[hsl(var(--border))]" />
        </div>

        <section id="visual-workflows" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            ⚡ 可视化工作流 V2（6 套一键中文剧本）
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('visual-workflows')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <p>进入顶栏 <strong>「整理 → 可视化工作流」</strong>（<code class="rounded bg-[hsl(var(--muted))] px-1">/workflows</code>），不用写代码就能把追剧、整理、瘦身、自愈与风控联动串成自动化流水线：</p>
            <ul class="list-disc space-y-1.5 pl-5 text-[hsl(var(--muted-foreground))]">
              <li><strong class="text-[hsl(var(--foreground))]">6 套开箱即用中文剧本</strong>：PT 全自动下载入库退种闭环、每周日空间自动大瘦身、凌晨全库自愈巡检、账号风控冻结自救、网盘离线全自动入库、网盘与 PT 双源追剧补位联动，点一下就能套用微调。</li>
              <li><strong class="text-[hsl(var(--foreground))]">8 类触发 + 18 项动作 + 单步试跑</strong>：支持手动、定时、入库完成、离线完成、PT 下载完成、空间达水位、死链发现与播放报错激增触发；每一步都支持「单步试跑」与取消，通知正文支持纯中文动态标签。</li>
            </ul>
          </div>
        </section>

        <section id="pt-qb-plugin" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🧲 极简 PT × qBittorrent 追剧与保种插件（Pro）
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('pt-qb-plugin')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <p>在 <strong>「系统设置 → 插件扩展」</strong> 中开启「PT × qBittorrent」插件（默认关闭、零后台开销），即可把常用 PT 站和本地 qBittorrent 接入同一套追剧整理体系：</p>
            <ul class="list-disc space-y-1.5 pl-5 text-[hsl(var(--muted-foreground))]">
              <li><strong class="text-[hsl(var(--foreground))]">标准订阅与精选推种</strong>：对接标准 RSS 与 Torznab（Jackett / Prowlarr），支持画质优选、自动跳过 H&amp;R 与零下载量优惠筛选、磁盘低空间熔断保护。</li>
              <li><strong class="text-[hsl(var(--foreground))]">硬链入库与安全退种</strong>：兼容 qB 4.x / 5.x 实时下载进度查看；下载完成后同盘零空间硬链入库并自动补追新集，满足保种时长与分享率达标后支持先预演再安全退种。</li>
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
                  <td class="px-3 py-2 font-medium">缓存路径<br /><span class="text-xs text-[hsl(var(--muted-foreground))]">网盘目录缓存根目录</span></td>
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

          <div class="mt-4 space-y-2.5 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/.25)] p-4 text-sm">
            <h3 class="font-semibold text-[hsl(var(--foreground))]">
              转存顺序和播放账号怎么选？
            </h3>
            <p>转存顺序决定优先把影片存到哪个账号，数值小的优先。播放时用哪个账号，请到<a href="#multi-account-offload" class="text-[hsl(var(--primary))] hover:underline">分流与风控</a>单独设置。</p>
            <ul class="list-disc space-y-1.5 pl-5 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
              <li>一个人、一个账号看，保留默认设置即可。多个 115 账号建议选「固定账号」。</li>
              <li>想按比例分担播放，选「按比例」，在「单号设置」把两个可用账号的分流比例分别填 100 和 50，前者分到的播放请求约为后者的两倍。</li>
              <li>分流比例填 0 表示最后使用，主号仍可能接手。想让主号只存片，先准备好子号或其他网盘的副本，选「只存片，不播放」，并关闭主号临时播放。</li>
            </ul>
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
              <li><strong class="text-[hsl(var(--foreground))]">扫码一键登录（免抓包）</strong>：夸克、UC、115、天翼云盘、阿里云盘与<strong>百度网盘（官方 APP 扫码）</strong>均支持在「添加/编辑网盘账号」弹窗内直接扫码登录；其中<strong>夸克与 UC 支持「网页扫码（扫盘/整理必选）」与「电视端扫码（真 302 与 4K 转码必选）」双模式</strong>，电视端扫码不会覆盖已有网页登录态；<strong>迅雷云盘</strong>内置合规设备授权引导与刷新令牌填写说明。</li>
              <li><strong class="text-[hsl(var(--foreground))]">手机号短信登录与移动 139 云端移动</strong>：天翼云盘、中国移动云盘（139）、光鸭云盘支持弹窗内直接发短信登录；123 云盘推荐账密登录。<strong>中国移动云盘（139）</strong>已完整解锁云端批量移动文件，全面支持监控整理搬迁、手动整理与蓝光目录迁移。</li>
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
            🤖 配置与 35 项业务工具（公益基础版可用）
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('ai-agent-overview')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <p><strong>AI 运维助手与 AI 疑难片名识别均已开放给公益基础版直接使用</strong>。可通过顶栏 <strong>🤖 AI 助手</strong> 唤起悬浮抽屉（全屏页 <code class="rounded bg-[hsl(var(--muted))] px-1">/agent</code> 同样可用），默认复用「设置 → TMDB、搜源与 AI → AI 识别模型」配置，也支持独立接入 DeepSeek / OpenAI / 阿里云百炼 / 硅基流动 / 本地 Ollama 等预设。</p>
            <ul class="list-disc space-y-1 pl-5 text-[hsl(var(--muted-foreground))]">
              <li><strong class="text-[hsl(var(--foreground))]">整理与刮削</strong>：查看监控源/整理任务、文件名识别测试、运行监控整理、库内重整预览/应用、综艺重编号、STRM NFO/海报刮削。</li>
              <li><strong class="text-[hsl(var(--foreground))]">STRM、播放与分流巡检</strong>：一键巡检 STRM/三方对账/Emby 差异核对、排查账号冷却与风控状态、同步 STRM、刷网盘目录缓存、刷 Emby、跨盘搬运及副本缓存瘦身（执行需人工审批）。</li>
              <li><strong class="text-[hsl(var(--foreground))]">任务、工作流与排障</strong>：查看/运行追剧任务与可视化工作流、查看 23 项中文定时调度、搜云盘资源、审批求片、浏览网盘文件、查询异常日志与触发系统自检。</li>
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
            <li><strong class="text-[hsl(var(--foreground))]">只读（read）</strong>：所有查询与预演操作始终自动执行，绝不修改数据。</li>
            <li><strong class="text-[hsl(var(--foreground))]">常规写入（medium）</strong>：刷缓存、重建 STRM、NFO 刮削、重命名整理、搬运（不删源）等，可在智能体设置中按需选择「自动执行」或「先弹确认卡」。</li>
            <li><strong class="text-[hsl(var(--foreground))]">高危操作（high）</strong>：删除网盘作品/单集、搬运并删源等操作<strong>强制弹出审批卡片</strong>，必须人工点击「批准执行」才落库运行并全程写入审计日志。</li>
          </ul>
        </section>

        <!-- ================= 章节：版本权益与规则热更新 ================= -->
        <div id="license-rules-guide" class="flex scroll-mt-4 items-center gap-2 pt-2">
          <h2 class="text-lg font-bold text-[hsl(var(--foreground))]">💎 版本权益与规则热更新</h2>
          <div class="h-px flex-1 bg-[hsl(var(--border))]" />
        </div>

        <section id="license-tiers" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            💎 公益基础版与 Pro 赞助支持版权益说明
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('license-tiers')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <p>基础能力面向个人自建长期开放，Pro 为愿意赞助项目持续开发维护的用户提供多账号分流与进阶扩展能力：</p>
            <ul class="list-disc space-y-1.5 pl-5 text-[hsl(var(--muted-foreground))]">
              <li><strong class="text-[hsl(var(--foreground))]">公益基础版</strong>：不限时、无需联网激活；10 大网盘每种限绑 1 个账号；完整支持单账号 302 直连、Emby/Jellyfin 反代、WebDAV、8 路流式代理、追剧整理、<strong>AI 运维助手与 AI 疑难片名识别</strong>、基础 OpenList 跨盘同步、手动创建与播放已有 <code class="rounded bg-[hsl(var(--muted))] px-1">.cas</code> 清单、NFO 刮削与媒体库巡检。</li>
              <li><strong class="text-[hsl(var(--foreground))]">Pro 赞助支持版</strong>：包含基础版全部能力，限绑 1 台自用设备并支持自助换机、联网核验后享 14 天断网宽限及保底版本离线使用；解锁同网盘多账号与主子号分流风控工作台、子号自动复制与互传、CAS 跨盘自动切换与失效补救、64 路流式代理与多节点边缘分流、115 按地区分配与极速全量扫描、123 子号自动清理恢复、插件扩展中心（含 OpenList 海外网盘托管与 PT 插件）、智能洗版、媒体信息云端缓存与规则包在线热更新。</li>
              <li><strong class="text-[hsl(var(--foreground))]">安全底线承诺</strong>：Pro 到期后保留所有已保存配置，绝不删除 <code class="rounded bg-[hsl(var(--muted))] px-1">.strm</code> 文件，不锁媒体库，不限制备份与恢复，不中断单账号正常播放。</li>
            </ul>
          </div>
        </section>

        <section id="rules-hot-update" class="scroll-mt-4 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-5 shadow-sm">
          <h2 class="group mb-3 flex items-center gap-2 text-base font-semibold text-[hsl(var(--foreground))]">
            🔄 社区番剧与风控规则包在线热更新（Pro）
            <button class="opacity-0 transition-opacity group-hover:opacity-100" title="复制本节链接" @click="copyAnchor('rules-hot-update')">
              <LinkIcon class="h-3.5 w-3.5 text-[hsl(var(--muted-foreground))]" />
            </button>
          </h2>
          <div class="space-y-3 text-sm leading-relaxed text-[hsl(var(--foreground))]">
            <ul class="list-disc space-y-1.5 pl-5 text-[hsl(var(--muted-foreground))]">
              <li><strong class="text-[hsl(var(--foreground))]">无需升级镜像即可跟进新番与网盘策略</strong>：系统内置数字签名校验的规则热更新机制，每日定时从公开加速地址拉取最新的番剧/字幕组/别名识别词典与各网盘风控保护建议，也可在「系统设置 → 授权、网络与外观」随时点击「立即检查更新」。</li>
              <li><strong class="text-[hsl(var(--foreground))]">失败自动保底与防回滚</strong>：下载失败、网络不通或验签不通过时自动保留当前生效规则，且拒绝被旧版本覆盖，绝不影响日常识别与播放。</li>
            </ul>
          </div>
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
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">缓存有效期、单文件上限、总容量上限；支持「清理过期」「一键清空」。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">分享链接缓存</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">分享链接解析结果（pwd_id/stoken 等）缓存，减少重复解析、规避网盘风控。</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">缓存有效期、容量；支持按条目清理。</td>
                </tr>
                <tr class="border-t border-[hsl(var(--border))]">
                  <td class="px-3 py-2 font-medium">TMDB 缓存</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">TMDB 详情（标题、季数、海报等）缓存，供任务统计与追剧信息复用。</td>
                  <td class="px-3 py-2 text-[hsl(var(--muted-foreground))]">定时刷新、批量刷新、冷数据清理、单条缓存有效期。</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p class="mt-3 text-xs text-[hsl(var(--muted-foreground))]">
            💡 <strong>内存与缓存 4 档热切换</strong>：在「运维与日志 → 缓存与维护」顶部可根据 NAS 内存大小随时热切换「自动自适应 / 省内存 / 均衡 / 高性能」档位，无需重启容器即可生效并支持实时释放空闲缓存内存。
          </p>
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
              <li><strong class="text-[hsl(var(--foreground))]">缓存列表</strong>：查看全部缓存条目，支持按类型/关键词/状态/是否过期筛选；每行可强制刷新、设置缓存有效期、删除。</li>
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
              每个通知渠道卡片均支持<strong>独立勾选需要接收的 7 类通知</strong>（订阅追剧 / 资源转存 / 整理入库 / 同步与 STRM / 媒体库巡检 / 播放风控告警 / 系统与插件），避免一个渠道被刷屏。自定义 Webhook 支持 <code class="rounded bg-[hsl(var(--muted))] px-1">$title</code> /
              <code class="rounded bg-[hsl(var(--muted))] px-1">$content</code> 占位符。另外，在任意页面按 <code class="rounded bg-[hsl(var(--muted))] px-1">Ctrl + K</code> 可直接模糊搜索追剧任务、网盘账号、监控目录、工作流与设置入口。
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
            <li><strong class="text-[hsl(var(--foreground))]">跨盘同步单文件实时进度详情（v2.61.1）</strong>：在同步任务详情弹窗中新增类 CASX 顶部「正在传输」实时焦点区、单文件进度条、已传/总字节、瞬时速率、耗时与传输模式徽章（秒传 / 流式 / 跳过 / 删除），支持「进行中」筛选，并支持关窗重开或定时/追剧联动任务自动续显实时进度。</li>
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
            OpenList（原 AList）是聚合网盘的目录列表服务。在「跨盘同步」页配置的 OpenList 基础连接（URL 与 Token，标准版直接可用）用于把网盘文件跨盘同步到 OpenList 挂载的存储。
            URL 形如 <code class="rounded bg-[hsl(var(--muted))] px-1">http://localhost:5245</code>，Token 在 OpenList 后台「用户」中获取。
          </p>
          <p class="mt-2 text-sm leading-relaxed text-[hsl(var(--muted-foreground))]">
            <strong>海外与边缘网盘及只读播放兜底回退（Pro 专属）：</strong>
            在「系统设置 → 插件扩展」中开启「OpenList 海外与边缘网盘（Pro）」可将 Google Drive / OneDrive / PikPak 等海外存储纳入播放与只读兜底回退（物理隔离，绝不写入原生网盘目录缓存）；
            也可通过环境变量 <code class="rounded bg-[hsl(var(--muted))] px-1">OPENLIST_PLAYBACK_MAPPINGS</code>
            或 302 设置中的 <code class="rounded bg-[hsl(var(--muted))] px-1">openlist_fallback_mappings</code>（JSON，如 <code class="rounded bg-[hsl(var(--muted))] px-1">{"189":"/189"}</code>）
            显式启用只读直链回退。
            所有外发请求均经过 SSRF 校验（允许局域网地址、拦截云元数据与非法协议），且跨源修改 OpenList URL 时将自动清空旧 Token 防泄露。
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
              在各定时设置卡片中已内置常用快捷预设与实时中文解析预览，可直接点选或展开自定义 5 段定时表达式。
            </p>
          </div>
        </section>

        <!-- ================= 章节：常见排障速查 ================= -->
        <div id="troubleshooting-guide" class="flex scroll-mt-4 items-center gap-2 pt-2">
          <h2 class="text-lg font-bold text-[hsl(var(--foreground))]">🛠️ 常见排障速查</h2>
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
                先去 <router-link to="/drives" class="font-medium text-[hsl(var(--primary))] hover:underline">网盘账号</router-link> 检查登录是否过期，再用<a href="#proxy-settings" class="text-[hsl(var(--primary))] hover:underline">播放探针</a>试读。遇到 100KB/s 限速、StrmEdge 配对失败或管理后台打不开，请看<a href="#strmedge-faq" class="text-[hsl(var(--primary))] hover:underline">播放与边缘云故障速查</a>。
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
                若点击的是「试运行」，系统仅生成预演计划表而不改动网盘，确认无误后在卡片或运行看板顶栏点击「立即执行」即可真实落盘；自动定时/事件触发的任务启用后直接执行。若单条标为「待确认」，说明置信度偏低或同名冲突被护栏拦截，点开运行记录人工确认即可。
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
            <div class="rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.2)] p-3.5">
              <div class="font-semibold">6. 走 8097 反代后，Emby 媒体信息里的路径不含内网 IP 正常吗？</div>
              <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
                正常。「改写 PlaybackInfo」会隐藏媒体信息中的内网地址和播放密钥，磁盘上的 .strm 文件保持不变。播放器仍可从 :8097 获取播放地址。
              </p>
            </div>
          </div>
        </section>
      </div>
    </div>

    <!-- 右下角轻毛玻璃悬浮「目录 + 返回顶部」双键（滚动超过 320px 后平滑出现） -->
    <Transition name="fade">
      <div
        v-if="showFloatingNav"
        data-testid="docs-floating-nav"
        class="fixed bottom-24 right-4 z-30 flex items-center gap-1.5 rounded-full border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--card)/0.82)] p-1.5 shadow-lg backdrop-blur-md lg:bottom-6 lg:right-6"
      >
        <button
          type="button"
          data-testid="docs-floating-toc-btn"
          class="inline-flex items-center gap-1.5 rounded-full px-3 py-1.5 text-xs font-medium text-[hsl(var(--foreground))] transition-colors hover:bg-[hsl(var(--accent))] active:scale-95 cursor-pointer"
          aria-label="打开快速目录"
          @click="tocModalOpen = true"
        >
          <ListTree class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
          <span>目录</span>
        </button>
        <span class="h-4 w-px bg-[hsl(var(--border)/0.8)]" aria-hidden="true" />
        <button
          type="button"
          data-testid="docs-floating-top-btn"
          class="inline-flex h-8 w-8 items-center justify-center rounded-full text-[hsl(var(--foreground))] transition-colors hover:bg-[hsl(var(--accent))] active:scale-95 cursor-pointer"
          title="返回顶部"
          aria-label="返回顶部"
          @click="scrollToTop"
        >
          <ArrowUp class="h-4 w-4" />
        </button>
      </div>
    </Transition>

    <!-- 居中毛玻璃快速目录弹窗（零 Sheet） -->
    <BaseModal
      v-model:open="tocModalOpen"
      title="快速目录"
      subtitle="选择任意章节平滑跳转"
      :icon="ListTree"
      size="sm"
      z-class="z-[80]"
    >
      <div class="space-y-3">
        <div v-for="group in tocGroups" :key="group.id" class="space-y-1.5">
          <div class="flex items-center gap-1.5 text-xs font-semibold text-[hsl(var(--muted-foreground))]">
            <span>{{ group.emoji }}</span>
            <span>{{ group.label }}</span>
          </div>
          <div class="flex flex-wrap gap-1.5">
            <button
              v-for="item in group.children"
              :key="item.id"
              type="button"
              :data-testid="`docs-toc-jump-${item.id}`"
              class="rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.35)] px-2.5 py-1.5 text-left text-xs text-[hsl(var(--foreground))] transition-colors hover:border-[hsl(var(--primary)/0.5)] hover:bg-[hsl(var(--accent))] cursor-pointer"
              @click="jumpToSectionFromModal(item.id)"
            >
              {{ item.label }}
            </button>
          </div>
        </div>
      </div>
    </BaseModal>
  </div>
</template>
