import type { Component } from 'vue'
import {
  BookOpen,
  Bot,
  CalendarClock,
  Clapperboard,
  Database,
  FileSearch,
  Film,
  FolderCog,
  Globe,
  HardDrive,
  Home,
  PlayCircle,
  Radio,
  RefreshCw,
  Rss,
  ScrollText,
  Search,
  Settings,
  SlidersHorizontal,
  Users,
  Workflow,
  Wrench,
} from 'lucide-vue-next'
import { DRIVE_ACCOUNT_READ, SYNC_READ, TASK_READ, USER_READ } from '@/constants/permissions'
import { hasPermission } from '@/lib/permission'

export interface AppNavItem {
  id: string
  path?: string
  label: string
  mobileLabel: string
  icon: Component
  permission: string | null
  tour?: string
  children?: AppNavItem[]
}

/**
 * 桌面端 Sidebar 与移动端 MobileNav 共用的单一导航配置源（F-011 一级 6 项 + 二级分组）。
 * 所有现存 path 与 data-tour 保持原值不变，确保外部书签与引导流程零破坏。
 */
export const APP_NAV_ITEMS: AppNavItem[] = [
  {
    id: 'home',
    path: '/',
    label: '首页',
    mobileLabel: '首页',
    icon: Home,
    permission: null,
    tour: 'nav-home',
  },
  {
    id: 'group-drama',
    label: '追剧',
    mobileLabel: '追剧',
    icon: Clapperboard,
    permission: null,
    children: [
      { id: 'tasks', path: '/tasks', label: '追剧任务', mobileLabel: '任务', icon: Film, permission: TASK_READ, tour: 'nav-tasks' },
      { id: 'discover', path: '/discover', label: '影视发现', mobileLabel: '发现', icon: Search, permission: TASK_READ, tour: 'nav-discover' },
    ],
  },
  {
    id: 'group-organize',
    label: '整理',
    mobileLabel: '整理',
    icon: FolderCog,
    permission: null,
    children: [
      { id: 'monitor-organize', path: '/tasks/monitor-organize', label: '监控整理', mobileLabel: '整理', icon: FolderCog, permission: TASK_READ, tour: 'nav-monitor-organize' },
      { id: 'library-repair', path: '/tools/library-repair', label: '库内重整', mobileLabel: '重整', icon: Wrench, permission: TASK_READ, tour: 'nav-library-repair' },
      { id: 'media-targets', path: '/tools/media-targets', label: '媒体库目标', mobileLabel: '媒体库', icon: Database, permission: TASK_READ, tour: 'nav-media-targets' },
      { id: 'strm-scrape', path: '/tools/strm-scrape', label: 'NFO 刮削', mobileLabel: '刮削', icon: FileSearch, permission: TASK_READ, tour: 'nav-strm-scrape' },
    ],
  },
  {
    id: 'group-playback',
    label: '播放与 302',
    mobileLabel: '播放',
    icon: PlayCircle,
    permission: null,
    children: [
      { id: 'dl302', path: '/dl302', label: '302 代理', mobileLabel: '302', icon: Globe, permission: null, tour: 'nav-dl302' },
      { id: 'subscriptions-hub', path: '/tools/subscriptions-hub', label: '订阅与播放', mobileLabel: '订阅', icon: Rss, permission: TASK_READ, tour: 'nav-subscriptions-hub' },
    ],
  },
  {
    id: 'group-drives',
    label: '网盘',
    mobileLabel: '网盘',
    icon: HardDrive,
    permission: null,
    children: [
      { id: 'drives', path: '/drives', label: '网盘账号', mobileLabel: '网盘账号', icon: HardDrive, permission: DRIVE_ACCOUNT_READ, tour: 'nav-drives' },
      { id: 'sync', path: '/sync', label: '跨盘/本地同步', mobileLabel: '跨盘同步', icon: RefreshCw, permission: SYNC_READ, tour: 'nav-sync' },
    ],
  },
  {
    id: 'group-automation',
    label: '自动化',
    mobileLabel: '自动化',
    icon: Workflow,
    permission: null,
    children: [
      { id: 'ai-agent', path: '/agent', label: 'AI 助手', mobileLabel: 'AI助手', icon: Bot, permission: TASK_READ, tour: 'nav-ai-agent' },
      { id: 'telegram', path: '/telegram', label: 'Telegram 监控', mobileLabel: 'TG监控', icon: Radio, permission: TASK_READ, tour: 'nav-telegram' },
      { id: 'workflows', path: '/workflows', label: '工作流', mobileLabel: '工作流', icon: Workflow, permission: TASK_READ, tour: 'nav-workflows' },
      { id: 'scheduler', path: '/scheduler', label: '调度日历', mobileLabel: '调度', icon: CalendarClock, permission: TASK_READ, tour: 'nav-scheduler' },
    ],
  },
  {
    id: 'group-system',
    label: '系统',
    mobileLabel: '系统',
    icon: SlidersHorizontal,
    permission: null,
    children: [
      { id: 'ops-logs', path: '/logs', label: '运行日志与运维', mobileLabel: '日志', icon: ScrollText, permission: TASK_READ, tour: 'nav-logs' },
      { id: 'users', path: '/users', label: '用户', mobileLabel: '用户', icon: Users, permission: USER_READ, tour: 'nav-users' },
      { id: 'settings', path: '/settings', label: '设置', mobileLabel: '设置', icon: Settings, permission: null, tour: 'nav-settings' },
      { id: 'docs', path: '/docs', label: '说明文档', mobileLabel: '文档', icon: BookOpen, permission: null, tour: 'nav-docs' },
    ],
  },
]

/** 递归过滤导航项：分组在任一子项可见时显示，避免整组误消失 */
export function filterVisibleNavItems(permissions: string[], items: AppNavItem[] = APP_NAV_ITEMS): AppNavItem[] {
  const result: AppNavItem[] = []
  for (const item of items) {
    if (item.children && item.children.length > 0) {
      const visibleChildren = filterVisibleNavItems(permissions, item.children)
      if (visibleChildren.length > 0) {
        result.push({ ...item, children: visibleChildren })
      }
      continue
    }
    if (hasPermission(item.permission, permissions)) {
      result.push(item)
    }
  }
  return result
}

export function isNavPathActive(routePath: string, itemPath?: string): boolean {
  if (!itemPath) return false
  if (itemPath === '/') return routePath === '/'
  // /tasks/monitor-organize is a child path of /tasks: highlight only the exact one.
  if (itemPath === '/tasks') return routePath === '/tasks'
  return routePath.startsWith(itemPath)
}

export function isNavGroupActive(routePath: string, item: AppNavItem): boolean {
  if (item.path && isNavPathActive(routePath, item.path)) return true
  if (item.children?.length) {
    return item.children.some((child) => isNavGroupActive(routePath, child))
  }
  return false
}
