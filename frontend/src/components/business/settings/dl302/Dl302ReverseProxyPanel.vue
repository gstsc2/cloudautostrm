<script setup lang="ts">
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import { Save, Server, Globe, Plus, Trash2, BookOpen } from 'lucide-vue-next'
import { useDl302Context } from './useDl302State'

const {
  props,
  canWrite,
  policySubTab,
  activeTab,
  form,
  savingProxy,
  PROXY_TYPE_OPTIONS,
  proxyTargets,
  addProxyTarget,
  removeProxyTarget,
  saveProxy,
} = useDl302Context()
</script>

<template>
  <!-- ================= 反代设置 ================= -->
  <div v-show="activeTab === 'proxy' || (props.mode === 'policy' && policySubTab === 'proxy')" class="grid w-full grid-cols-1 items-start gap-5 xl:grid-cols-12">
    <div class="xl:col-span-12 rounded-xl border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted)/0.3)] px-3.5 py-2 text-xs text-[hsl(var(--muted-foreground))]">
      普通 STRM + 302 直链播放无需配置反代目标；仅在使用 Emby/Jellyfin 透明 302 劫持反代（8097 端口）或旧版 CAS 迁移时按需开启。
    </div>
    <div class="xl:col-span-7">
    <!-- 多目标反代列表 -->
    <SettingCard title="反代目标" description="配置多个反代目标，每个系统独立端口和处理方式" :icon="Server">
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
        暂无反代目标，点击下方按钮添加
      </div>
      <div v-for="(target, idx) in proxyTargets" :key="target._key" class="rounded-lg border border-[hsl(var(--border))] p-3 space-y-2">
        <div class="flex items-center justify-between">
          <span class="text-sm font-medium text-[hsl(var(--foreground))]">#{{ idx + 1 }} {{ target.name || '未命名' }}</span>
          <Button variant="ghost" size="sm" class="h-7 w-7 p-0 text-[hsl(var(--destructive))]" :disabled="!canWrite" @click="removeProxyTarget(idx)">
            <Trash2 class="h-4 w-4" />
          </Button>
        </div>
        <div class="grid grid-cols-2 gap-2">
          <div>
            <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">名称</label>
            <Input v-model="target.name" placeholder="如：飞牛影视" :disabled="!canWrite" class="h-8 text-sm" />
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
            <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">目标地址</label>
            <Input v-model="target.target_url" placeholder="http://192.168.1.100:8096" :disabled="!canWrite" class="h-8 text-sm" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">监听端口</label>
            <Input v-model="target.listen_addr" placeholder="5225" :disabled="!canWrite" class="h-8 text-sm" />
          </div>
          <div>
            <label class="mb-1 block text-xs text-[hsl(var(--muted-foreground))]">路径偏移</label>
            <Input v-model="target.path_offset" type="number" placeholder="0" :disabled="!canWrite" class="h-8 text-sm" />
          </div>
          <div class="flex items-end">
            <label class="flex items-center gap-2 text-xs text-[hsl(var(--muted-foreground))]">
              <input type="checkbox" v-model="target.enabled" :disabled="!canWrite" class="rounded" />
              启用
            </label>
          </div>
        </div>
      </div>
      <Button variant="outline" size="sm" :disabled="!canWrite" @click="addProxyTarget">
        <Plus class="mr-1 h-4 w-4" />
        添加反代目标
      </Button>
      <p class="text-xs text-[hsl(var(--muted-foreground))]">
        类型说明：飞牛影视＝响应改写模式，Emby/Jellyfin＝下载接口 302 拦截，通用透传＝纯代理无干预。
      </p>
    </SettingCard>
    </div>

    <div class="xl:col-span-5">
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
        <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">每行一个网段，命中内网直连绕过代理（所有反代目标共享）。</p>
      </div>
      <template #footer>
        <Button size="sm" :disabled="!canWrite || savingProxy" @click="saveProxy">
          <Save class="mr-1 h-4 w-4" />
          {{ savingProxy ? '保存中...' : '保存反代设置' }}
        </Button>
      </template>
    </SettingCard>
    </div>
  </div>
</template>
