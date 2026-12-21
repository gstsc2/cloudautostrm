import type { NavigationGuard, RouteRecordRaw } from 'vue-router'
import { TASK_READ, SYNC_READ, USER_READ, DRIVE_ACCOUNT_READ } from '@/constants/permissions'

export const redirectLegacyRouting: NavigationGuard = to => {
  if (to.name === 'settings' && to.query.section === 'dl302' && to.query.sub === 'routing') {
    return { name: 'DrivesRoutingRisk', replace: true }
  }
}

export const appRoutes: RouteRecordRaw[] = [
  {
    path: '/',
    component: () => import('@/layouts/AppLayout.vue'),
    children: [
      {
        path: '',
        name: 'home',
        component: () => import('@/pages/HomePage.vue'),
        meta: { title: '追剧首页' },
      },
      {
        path: 'discover',
        name: 'discover',
        component: () => import('@/pages/DiscoverPage.vue'),
        meta: { title: '影视发现', permission: TASK_READ },
      },
      {
        path: 'organize/records',
        name: 'OrganizeRecords',
        component: () => import('@/pages/OrganizeRecordsPage.vue'),
        meta: { title: '整理记录', permission: TASK_READ },
      },
      {
        path: 'organize/files',
        name: 'FileManager',
        component: () => import('@/pages/FileManagerPage.vue'),
        meta: { title: '文件管理', permission: TASK_READ },
      },
      {
        path: 'organize/directories',
        name: 'OrganizeDirectories',
        component: () => import('@/pages/OrganizeDirectoriesPage.vue'),
        meta: { title: '监控整理', permission: TASK_READ },
      },
      {
        path: 'organize-hub',
        redirect: '/organize/files',
      },
      {
        path: 'organize',
        redirect: '/organize/records',
      },
      {
        path: 'workflows',
        name: 'Workflows',
        component: () => import('@/pages/WorkflowsPage.vue'),
        meta: { title: '可视化工作流', permission: TASK_READ },
      },
      {
        // v2.39.0: 调度日历已并入「运维与日志 → 调度管理」Tab，旧书签自动跳转
        path: 'scheduler',
        name: 'scheduler',
        redirect: (to) => ({ path: '/logs', query: { ...to.query, tab: 'calendar' } }),
      },
      {
        path: 'agent',
        name: 'agent',
        component: () => import('@/pages/AgentPage.vue'),
        meta: { title: 'AI 智能体助手', permission: TASK_READ },
      },
      {
        // v2.39.13: Telegram 渠道配置归入「系统设置 → 通知与交互」，旧书签自动平滑跳转
        path: 'telegram',
        name: 'telegram',
        redirect: (to) => ({ path: '/settings', query: { ...to.query, section: 'notifications', channel: 'telegram' } }),
      },
      {
        path: 'tasks',
        name: 'tasks',
        component: () => import('@/pages/TasksPage.vue'),
        meta: { title: '追剧任务', permission: TASK_READ },
      },
      {
        // v2.39.12: 监控整理按场景分流到整理记录 / 文件管理 / 系统设置，旧书签零破坏
        path: 'tasks/monitor-organize',
        name: 'MonitorOrganize',
        redirect: (to) => {
          const tab = String(to.query.tab || '')
          if (tab === 'repair' || tab === 'redundant') {
            return { path: '/organize/files', query: { ...to.query, tab } }
          }
          if (tab === 'identify') {
            return { path: '/settings', query: { section: 'magic_regex' } }
          }
          if (tab === 'ai') {
            return { path: '/settings', query: { section: 'ai' } }
          }
          if (tab === 'rules') {
            return { path: '/settings', query: { section: 'category_rules' } }
          }
          if (tab === 'tasks' || tab === 'sources' || tab === 'templates') {
            return { path: '/organize/directories' }
          }
          if (tab === 'board') {
            return { path: '/organize/records', query: { status: 'needs_confirm' } }
          }
          return { path: '/organize/records' }
        },
      },
      {
        path: 'drama',
        redirect: '/',
      },
      {
        path: 'sync',
        name: 'sync',
        component: () => import('@/pages/SyncPage.vue'),
        meta: { title: '跨盘/本地同步', permission: SYNC_READ },
      },
      {
        path: 'drives',
        name: 'drives',
        component: () => import('@/pages/DrivesPage.vue'),
        meta: { title: '网盘账号', permission: DRIVE_ACCOUNT_READ },
      },
      {
        path: 'drives/routing',
        name: 'DrivesRoutingRisk',
        component: () => import('@/pages/DrivesRoutingRiskPage.vue'),
        meta: { title: '分流与风控', permission: TASK_READ },
      },
      {
        path: 'drives/strm',
        name: 'StrmSync',
        component: () => import('@/pages/StrmSyncPage.vue'),
        meta: { title: 'STRM 同步', permission: TASK_READ },
      },
      {
        // 库内重整独立页已并入「文件管理 → 批量重整」，旧书签自动跳转
        path: 'tools/library-repair',
        redirect: (to) => ({ path: '/organize/files', query: { ...to.query, tab: 'browse' } }),
      },
      {
        // v2.39.12: 媒体库与刮削补全已归入「系统设置 → 媒体库与刮削补全」，旧书签自动跳转
        path: 'tools/media-targets',
        name: 'MediaTargets',
        redirect: (to) => ({
          path: '/settings',
          query: { section: 'media_library', sub: String(to.query.tab || 'targets') },
        }),
      },
      {
        // m-23: 兼容历史 /media-targets 书签跳转
        path: 'media-targets',
        redirect: (to) => ({
          path: '/settings',
          query: { section: 'media_library', sub: String(to.query.tab || 'targets') },
        }),
      },
      {
        // v2.39.0/v2.39.12: NFO 刮削自动跳转到媒体库与刮削补全
        path: 'tools/strm-scrape',
        name: 'StrmScrape',
        redirect: () => ({ path: '/settings', query: { section: 'media_library', sub: 'scrape' } }),
      },
      {
        path: 'subscriptions',
        name: 'SubscriptionsHub',
        component: () => import('@/pages/SubscriptionsHubPage.vue'),
        meta: { title: '自动订阅', permission: TASK_READ },
      },
      {
        // v2.39.13: 旧订阅中心路径平滑跳转至「自动订阅」
        path: 'tools/subscriptions-hub',
        redirect: (to) => ({ path: '/subscriptions', query: { ...to.query } }),
      },
      {
        // v2.39.12: 播放与 302 撤销独立一级侧栏，三路平滑重定向
        path: 'dl302',
        name: 'dl302',
        redirect: (to) => {
          const tab = String(to.query.tab || '')
          if (tab === 'telemetry' || tab === 'sessions' || tab === 'quality' || tab === 'analytics') {
            return { path: '/logs', query: { tab: 'playback', sub: tab === 'analytics' ? 'telemetry' : tab } }
          }
          if (tab === 'dl302' || tab === 'cas' || tab === 'proxy' || tab === 'advanced') {
            return { path: '/settings', query: { section: 'dl302', sub: tab === 'advanced' ? String(to.query.sub || 'cas') : tab } }
          }
          return { path: '/drives/strm', query: to.query.sub ? { sub: String(to.query.sub) } : {} }
        },
      },
      {
        path: 'settings',
        name: 'settings',
        component: () => import('@/pages/SettingsPage.vue'),
        meta: { title: '设置' },
      },
      {
        path: 'settings/drive-accounts',
        redirect: '/drives',
      },
      {
        path: 'docs',
        name: 'docs',
        component: () => import('@/pages/DocsPage.vue'),
        meta: { title: '说明文档' },
      },
      {
        path: 'users',
        name: 'users',
        component: () => import('@/pages/UsersPage.vue'),
        meta: { title: '用户', permission: USER_READ },
      },
      {
        path: 'logs',
        name: 'OperationLogs',
        component: () => import('@/pages/OperationLogsPage.vue'),
        meta: { title: '运维与日志', permission: TASK_READ },
      },
    ],
  },
]

export const publicRoutes: RouteRecordRaw[] = [
  {
    path: '/login',
    name: 'login',
    component: () => import('@/pages/LoginPage.vue'),
    meta: { title: '登录' },
  },
  {
    path: '/setup',
    name: 'setup',
    component: () => import('@/pages/SetupPage.vue'),
    meta: { title: '初始化' },
  },
  {
    path: '/403',
    name: 'forbidden',
    component: () => import('@/pages/ForbiddenPage.vue'),
    meta: { title: '无权限' },
  },
  {
    path: '/:pathMatch(.*)*',
    name: 'not-found',
    component: () => import('@/pages/NotFoundPage.vue'),
    meta: { title: '页面未找到' },
  },
]
