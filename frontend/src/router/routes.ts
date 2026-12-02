import type { RouteRecordRaw } from 'vue-router'
import { TASK_READ, SYNC_READ, USER_READ, DRIVE_ACCOUNT_READ } from '@/constants/permissions'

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
        path: 'workflows',
        name: 'workflows',
        component: () => import('@/pages/WorkflowsPage.vue'),
        meta: { title: '工作流编排', permission: TASK_READ },
      },
      {
        path: 'scheduler',
        name: 'scheduler',
        component: () => import('@/pages/SchedulerPage.vue'),
        meta: { title: '调度日历', permission: TASK_READ },
      },
      {
        path: 'agent',
        name: 'agent',
        component: () => import('@/pages/AgentPage.vue'),
        meta: { title: 'AI 智能体助手', permission: TASK_READ },
      },
      {
        path: 'telegram',
        name: 'telegram',
        component: () => import('@/pages/TelegramPage.vue'),
        meta: { title: 'Telegram 监控', permission: TASK_READ },
      },
      {
        path: 'tasks',
        name: 'tasks',
        component: () => import('@/pages/TasksPage.vue'),
        meta: { title: '追剧任务', permission: TASK_READ },
      },
      {
        path: 'tasks/monitor-organize',
        name: 'MonitorOrganize',
        component: () => import('@/pages/MonitorOrganizePage.vue'),
        meta: { title: '监控整理', permission: TASK_READ },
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
        path: 'tools/library-repair',
        name: 'LibraryRepair',
        component: () => import('@/pages/LibraryRepairPage.vue'),
        meta: { title: '库内重整', permission: TASK_READ },
      },
      {
        path: 'tools/media-targets',
        name: 'MediaTargets',
        component: () => import('@/pages/MediaTargetsPage.vue'),
        meta: { title: '媒体库目标', permission: TASK_READ },
      },
      {
        path: 'tools/strm-scrape',
        name: 'StrmScrape',
        component: () => import('@/pages/StrmScrapePage.vue'),
        meta: { title: 'NFO 刮削', permission: TASK_READ },
      },
      {
        path: 'tools/subscriptions-hub',
        name: 'SubscriptionsHub',
        component: () => import('@/pages/SubscriptionsHubPage.vue'),
        meta: { title: '订阅与播放', permission: TASK_READ },
      },
      {
        path: 'dl302',
        name: 'dl302',
        component: () => import('@/pages/Dl302Page.vue'),
        meta: { title: '302 代理' },
      },
      {
        path: 'settings',
        name: 'settings',
        component: () => import('@/pages/SettingsPage.vue'),
        meta: { title: '设置' },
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
        meta: { title: '运行日志与运维', permission: TASK_READ },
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
]
