<script setup lang="ts">
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import { Save, Server, Globe, Plus, Trash2, BookOpen, RefreshCw } from 'lucide-vue-next'
import { useDl302Context } from './useDl302State'

const {
  props,
  canWrite,
  configLoaded,
  policySubTab,
  activeTab,
  form,
  savingProxy,
  PROXY_TYPE_OPTIONS,
  proxyTargets,
  reverseProxyStatus,
  reloadingReverseProxy,
  reloadReverseProxyNow,
  addProxyTarget,
  removeProxyTarget,
  saveProxy,
} = useDl302Context()
</script>

<template>
  <!-- ================= 反代设置 ================= -->
  <div v-show="activeTab === 'proxy' || (props.mode === 'policy' && policySubTab === 'proxy')" class="grid w-full grid-cols-1 items-start gap-5 xl:grid-cols-12">
    <div class="xl:col-span-12 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.3)] px-3.5 py-2.5 text-xs text-[hsl(var(--muted-foreground))] flex flex-wrap items-center justify-between gap-2">
      <div class="space-y-0.5">
        <div class="flex flex-wrap items-center gap-2">
          <span
            class="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium"
            :class="reverseProxyStatus?.running
              ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
              : reverseProxyStatus?.enabled
                ? reverseProxyStatus?.env_mode === 'auto'
                  ? 'bg-sky-500/15 text-sky-700 dark:text-sky-300'
                  : 'bg-amber-500/15 text-amber-700 dark:text-amber-300'
                : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'"
          >
            {{
              reverseProxyStatus?.running
                ? '监听运行中'
                : reverseProxyStatus?.enabled
                  ? (reverseProxyStatus?.env_mode === 'auto' ? '自动就绪（auto）' : '已开启待监听')
                  : '已强制禁用（off）'
            }}
          </span>
          <span class="text-[hsl(var(--foreground))]">
            {{ reverseProxyStatus?.note || '默认 auto 自动模式（零目标零开销）：添加有效反代目标并保存即自动热启监听；仅在通过 Emby/Jellyfin 反代（如 :8097）走 302 直连时需要配置。' }}
          </span>
        </div>
        <div v-if="reverseProxyStatus?.listeners?.length" class="flex flex-wrap gap-1.5 pt-1">
          <span
            v-for="l in reverseProxyStatus.listeners"
            :key="l.port"
            class="inline-flex items-center gap-1 rounded border px-1.5 py-0.5 font-mono text-[11px]"
            :class="l.listening
              ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
              : 'border-rose-500/30 bg-rose-500/10 text-rose-700 dark:text-rose-300'"
          >
            {{ l.listen_addr }} → {{ l.target_url }}
            <span v-if="l.rewrite_playback_info && (l.type === 'emby' || l.type === 'jellyfin')">· PlaybackInfo</span>
          </span>
        </div>
        <div v-else-if="reverseProxyStatus && !reverseProxyStatus.enabled" class="text-[11px] text-[hsl(var(--muted-foreground))]">
          当前容器通过 <code class="rounded bg-[hsl(var(--muted))] px-1">REVERSE_PROXY_302_ENABLED=0</code> 强制禁用了反代；
          如需启用，请在 <code class="rounded bg-[hsl(var(--muted))] px-1">docker-compose.yaml</code> 改为
          <code class="rounded bg-[hsl(var(--muted))] px-1">REVERSE_PROXY_302_ENABLED=auto</code>（或 <code class="rounded bg-[hsl(var(--muted))] px-1">1</code>）并映射宿主端口
          <code class="rounded bg-[hsl(var(--muted))] px-1">8097:8097</code>（Docker bridge 模式必需）后重建容器。
        </div>
        <div v-else-if="reverseProxyStatus?.enabled && !reverseProxyStatus?.running" class="text-[11px] text-[hsl(var(--muted-foreground))]">
          自动就绪（<code class="rounded bg-[hsl(var(--muted))] px-1">REVERSE_PROXY_302_ENABLED={{ reverseProxyStatus.env_mode || 'auto' }}</code>）：
          在下方添加并启用反代目标保存后即自动热启；Docker bridge 部署请确认已映射宿主端口 <code class="rounded bg-[hsl(var(--muted))] px-1">8097:8097</code>。
        </div>
      </div>
      <div class="flex items-center gap-2">
        <a
          href="/docs#external-playback"
          target="_blank"
          rel="noopener noreferrer"
          class="inline-flex items-center gap-1 text-xs text-[hsl(var(--primary))] hover:underline"
        >
          <BookOpen class="h-3.5 w-3.5" />
          外网播放保姆级教程
        </a>
        <Button
          v-if="reverseProxyStatus?.enabled"
          variant="outline"
          size="sm"
          class="h-7 px-2.5 text-xs"
          :disabled="!canWrite || reloadingReverseProxy"
          @click="reloadReverseProxyNow"
        >
          <RefreshCw class="mr-1 h-3 w-3" :class="reloadingReverseProxy ? 'animate-spin' : ''" />
          {{ reloadingReverseProxy ? '重载中...' : '热重载监听' }}
        </Button>
      </div>
    </div>

    <div class="xl:col-span-7">
    <!-- 多目标反代列表 -->
    <SettingCard
      title="8097 播放器透明反代"
      description="不改内网 .strm 地址，让外网 Emby / Jellyfin 客户端自动劫持并 302 直连网盘 CDN，节省家庭上传与云服务器中转带宽"
      :icon="Server"
    >
      <template #actions>
        <a
          href="/docs#proxy-settings"
          target="_blank"
          rel="noopener noreferrer"
          title="查看反代参数说明（新页面打开）"
          class="inline-flex items-center gap-0.5 text-xs text-[hsl(var(--primary))] hover:underline"
        >
          <BookOpen class="h-3 w-3" />
          参数说明
        </a>
      </template>
      <div v-if="proxyTargets.length === 0" class="rounded-lg border border-dashed border-[hsl(var(--border))] py-6 text-center text-sm text-[hsl(var(--muted-foreground))]">
        暂无反代目标，点击下方按钮添加（例如监听 <code class="rounded bg-[hsl(var(--muted))] px-1">:8097</code> 反代原生 Emby <code class="rounded bg-[hsl(var(--muted))] px-1">:8096</code>）
      </div>
      <div v-for="(target, idx) in proxyTargets" :key="target._key" class="rounded-lg border border-[hsl(var(--border))] p-3 space-y-2.5">
        <div class="flex items-center justify-between">
          <span class="text-sm font-medium text-[hsl(var(--foreground))]">#{{ idx + 1 }} {{ target.name || '未命名' }}</span>
          <Button variant="ghost" size="sm" class="h-7 w-7 p-0 text-[hsl(var(--destructive))]" :disabled="!canWrite" @click="removeProxyTarget(idx)">
            <Trash2 class="h-4 w-4" />
          </Button>
        </div>
        <div class="grid grid-cols-1 gap-2 sm:grid-cols-2">
          <div>
            <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">名称</label>
            <Input v-model="target.name" placeholder="如：Emby 302 反代" :disabled="!canWrite" class="h-8 text-sm" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">系统类型</label>
            <select
              v-model="target.type"
              :disabled="!canWrite"
              class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-sm text-[hsl(var(--foreground))] focus:outline-none focus:ring-2 focus:ring-[hsl(var(--ring))] disabled:opacity-50"
            >
              <option v-for="opt in PROXY_TYPE_OPTIONS" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
            </select>
          </div>
          <div>
            <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">目标地址（原生 Emby/Jellyfin）</label>
            <Input v-model="target.target_url" placeholder="http://192.168.1.100:8096" :disabled="!canWrite" class="h-8 text-sm" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">监听端口（容器内端口）</label>
            <Input v-model="target.listen_addr" placeholder=":8097" :disabled="!canWrite" class="h-8 text-sm" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">路径偏移</label>
            <Input v-model.number="target.path_offset" type="number" placeholder="0" :disabled="!canWrite" class="h-8 text-sm" />
          </div>
          <div class="flex flex-wrap items-end gap-x-4 gap-y-2 pb-1">
            <label class="flex items-center gap-2 text-xs text-[hsl(var(--foreground))]">
              <input type="checkbox" v-model="target.enabled" :disabled="!canWrite" class="rounded" />
              启用
            </label>
            <label
              v-if="target.type === 'emby' || target.type === 'jellyfin'"
              class="flex items-center gap-2 text-xs text-[hsl(var(--foreground))]"
              title="请求 PlaybackInfo 时自动改写 DirectStreamUrl 走反代流接口 302 跳转网盘 CDN，并脱敏内网路径"
            >
              <input type="checkbox" v-model="target.rewrite_playback_info" :disabled="!canWrite" class="rounded" />
              改写 PlaybackInfo
            </label>
            <label
              v-if="target.type === 'emby' || target.type === 'jellyfin'"
              class="flex items-center gap-2 text-xs text-[hsl(var(--foreground))]"
              title="默认关闭（推荐）：内外网统一 302 直连网盘 CDN，避免 Docker bridge (172.17.0.1) 或 Tailscale 组网被误判内网跳过 302；开启后命中内网网段的请求将直连原生媒体服务器"
            >
              <input type="checkbox" v-model="target.bypass_intranet" :disabled="!canWrite" class="rounded" />
              内网直连旁路
            </label>
          </div>
        </div>

        <div v-if="target.type === 'emby' || target.type === 'jellyfin'" class="space-y-2.5 pt-1">
          <div>
            <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">
              例外旁路网段（<code class="rounded bg-[hsl(var(--muted))] px-1">bypass_cidrs</code>，可选，每行或逗号分隔一个 CIDR）
            </label>
            <textarea
              v-model="target._bypass_cidrs_text"
              rows="2"
              :disabled="!canWrite"
              placeholder="留空 = 仅当开启「内网直连旁路」时使用右侧全局内网网段；如仅放行特定局域网可填 192.168.1.0/24"
              class="w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 py-1.5 font-mono text-xs text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground))] focus:outline-none focus:ring-2 focus:ring-[hsl(var(--ring))] disabled:opacity-50"
            />
            <p class="mt-1 text-[11px] text-[hsl(var(--muted-foreground))]">
              默认关闭「内网直连旁路」且留空时，内外网客户端统一走 302 直连（彻底避免 Docker bridge 网关或 Tailscale/WireGuard 被误判内网而跳过 302）。填写本项后仅对命中的网段旁路直连原生 Emby/Jellyfin。
            </p>
          </div>
          <div>
            <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">
              STRM 容器路径映射（可选，每行一条 <code class="rounded bg-[hsl(var(--muted))] px-1">Emby路径 => 本容器路径</code>）
            </label>
            <textarea
              v-model="target.strm_path_map"
              rows="2"
              :disabled="!canWrite"
              placeholder="/media/strm => /strm"
              class="w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 py-1.5 font-mono text-xs text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground))] focus:outline-none focus:ring-2 focus:ring-[hsl(var(--ring))] disabled:opacity-50"
            />
            <p class="mt-1 text-[11px] text-[hsl(var(--muted-foreground))]">
              大多数情况可留空（Emby 返回已展开的 <code class="rounded bg-[hsl(var(--muted))] px-1">/dl2/</code> 链接，或路径包含 <code class="rounded bg-[hsl(var(--muted))] px-1">/strm/</code> 时均会自动识别）；仅当播放未命中 302 劫持且 Emby 挂载目录名不含 <code class="rounded bg-[hsl(var(--muted))] px-1">/strm/</code> 时再按前缀映射。
            </p>
          </div>
        </div>
      </div>
      <Button variant="outline" size="sm" :disabled="!canWrite" @click="addProxyTarget">
        <Plus class="mr-1 h-4 w-4" />
        添加反代目标
      </Button>
      <p class="text-xs text-[hsl(var(--muted-foreground))]">
        类型说明：Emby/Jellyfin＝自动改写 PlaybackInfo + 流接口 302 劫持 + WebSocket 透传（自动识别 Lucky/Nginx 的 <code class="rounded bg-[hsl(var(--muted))] px-1">X-Forwarded-For</code> 真实客户端 IP，并内置浏览器 Web 端 CORS / Mixed Content 单跳兜底）；飞牛影视＝响应改写模式；通用透传＝纯代理无干预。
      </p>
    </SettingCard>
    </div>

    <div class="xl:col-span-5 space-y-5">
    <!-- 全局配置（内网CIDR等） -->
    <SettingCard title="全局设置" description="所有反代目标共享的全局配置" :icon="Globe">
      <div>
        <label class="mb-1.5 block text-sm font-medium text-[hsl(var(--foreground))]">内网网段 (CIDR)</label>
        <textarea
          v-model="form.intranet_cidrs_text"
          rows="6"
          :disabled="!canWrite"
          placeholder="10.0.0.0/8&#10;172.16.0.0/12&#10;192.168.0.0/16&#10;127.0.0.0/8&#10;::1/128"
          class="w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 py-2 font-mono text-sm text-[hsl(var(--foreground))] placeholder:text-[hsl(var(--muted-foreground))] focus:outline-none focus:ring-2 focus:ring-[hsl(var(--ring))] disabled:opacity-50"
        />
        <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">
          每行一个网段。经 Lucky / Nginx 反代进入的请求会自动读取 <code class="rounded bg-[hsl(var(--muted))] px-1">X-Forwarded-For</code> 真实客户端 IP；仅在左侧目标勾选「内网直连旁路」且未填目标例外网段时用于判断直连旁路，其余场景用于夸克内外网画质分流。
        </p>
      </div>
      <div class="mt-3 rounded-lg border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.35)] p-3 text-xs leading-relaxed text-[hsl(var(--muted-foreground))] space-y-1">
        <div class="font-medium text-[hsl(var(--foreground))]">Lucky / 外网对接速查（保持 .strm 内网 IP 不改）</div>
        <div>1. 默认 <code class="rounded bg-[hsl(var(--background))] px-1">REVERSE_PROXY_302_ENABLED=auto</code>（配目标即自动热启）；若使用 Docker bridge，请确认已映射 <code class="rounded bg-[hsl(var(--background))] px-1">8097:8097</code>；</div>
        <div>2. 左侧添加 Emby/Jellyfin 目标：目标填原生地址（如 <code class="rounded bg-[hsl(var(--background))] px-1">http://192.168.1.100:8096</code>）、监听填 <code class="rounded bg-[hsl(var(--background))] px-1">:8097</code>、勾选「改写 PlaybackInfo」（内网直连旁路默认关闭即可内外网统一 302）；</div>
        <div>3. Lucky 把外网 Emby 域名后端从 <code class="rounded bg-[hsl(var(--background))] px-1">:8096</code> 改指到 <code class="rounded bg-[hsl(var(--background))] px-1">http://NAS_IP:8097</code>（保留默认透传 X-Forwarded-For）。</div>
      </div>
      <template #footer>
        <Button size="sm" :disabled="!canWrite || !configLoaded || savingProxy" @click="saveProxy">
          <Save class="mr-1 h-4 w-4" />
          {{ savingProxy ? '保存中...' : '保存反代设置' }}
        </Button>
      </template>
    </SettingCard>
    </div>
  </div>
</template>
