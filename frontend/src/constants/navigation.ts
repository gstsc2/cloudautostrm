import type { Component } from 'vue'
import {
  Clapperboard,
  ClipboardList,
  FileCode2,
  Film,
  FolderCog,
  FolderOpen,
  HardDrive,
  Home,
  RefreshCw,
  Rss,
  ScrollText,
  Search,
  Settings,
  SlidersHorizontal,
  Users,
} from 'lucide-vue-next'
import {
  DRIVE_ACCOUNT_READ,
  NOTIFY_READ,
  PLUGIN_READ,
  SYNC_READ,
  TASK_READ,
  USER_READ,
} from '@/constants/permissions'
import { hasPermission } from '@/lib/permission'

export interface AppNavItem {
  id: string
  path?: string
  label: string
  mobileLabel: string
  icon: Component
  permission: string | string[] | null
  tour?: string
  children?: AppNavItem[]
}

/**
 * 顶栏 Header、Sidebar 与移动端 MobileNav 共用的单一导航配置源（v2.41.6：首页 + 3/3/3/3 零三级菜单）：
 * - 追剧（3 项）：追剧与离线 / 影视发现 / 自动订阅（TG 渠道配置归入「系统设置 → 通知与交互」）；
 * - 整理（3 项）：整理记录 / 文件管理 / 监控与整理目录；
 * - 网盘（3 项）：网盘账号 / STRM 同步 / 跨盘/本地同步；
 * - 系统（3 项）：系统设置 / 运维与日志 / 用户与权限。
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
      { id: 'tasks', path: '/tasks', label: '追剧与离线', mobileLabel: '追剧', icon: Film, permission: TASK_READ, tour: 'nav-tasks' },
      { id: 'discover', path: '/discover', label: '影视发现', mobileLabel: '发现', icon: Search, permission: TASK_READ, tour: 'nav-discover' },
      { id: 'subscriptions-hub', path: '/subscriptions', label: '自动订阅', mobileLabel: '订阅', icon: Rss, permission: TASK_READ, tour: 'nav-subscriptions-hub' },
    ],
  },
  {
    id: 'group-organize',
    label: '整理',
    mobileLabel: '整理',
    icon: FolderCog,
    permission: null,
    children: [
      { id: 'organize-records', path: '/organize/records', label: '整理记录', mobileLabel: '整理记录', icon: ClipboardList, permission: TASK_READ, tour: 'nav-organize-records' },
      { id: 'organize-files', path: '/organize/files', label: '文件管理', mobileLabel: '文件管理', icon: FolderOpen, permission: TASK_READ, tour: 'nav-organize-files' },
      { id: 'organize-directories', path: '/organize/directories', label: '监控与整理目录', mobileLabel: '监控目录', icon: FolderCog, permission: TASK_READ, tour: 'nav-organize-directories' },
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
      { id: 'drives-strm', path: '/drives/strm', label: 'STRM 同步', mobileLabel: 'STRM同步', icon: FileCode2, permission: TASK_READ, tour: 'nav-drives-strm' },
      { id: 'sync', path: '/sync', label: '跨盘/本地同步', mobileLabel: '跨盘同步', icon: RefreshCw, permission: SYNC_READ, tour: 'nav-sync' },
    ],
  },
  {
    id: 'group-system',
    label: '系统',
    mobileLabel: '系统',
    icon: SlidersHorizontal,
    permission: null,
    children: [
      { id: 'settings', path: '/settings', label: '系统设置', mobileLabel: '设置', icon: Settings, permission: [TASK_READ, NOTIFY_READ, PLUGIN_READ], tour: 'nav-settings' },
      { id: 'ops-logs', path: '/logs', label: '运维与日志', mobileLabel: '运维日志', icon: ScrollText, permission: TASK_READ, tour: 'nav-logs' },
      { id: 'users', path: '/users', label: '用户与权限', mobileLabel: '用户', icon: Users, permission: USER_READ, tour: 'nav-users' },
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
  if (itemPath === '/tasks') return routePath === '/tasks'
  if (itemPath === '/drives') return routePath === '/drives'
  return routePath.startsWith(itemPath)
}

export function isNavGroupActive(routePath: string, item: AppNavItem): boolean {
  if (item.path && isNavPathActive(routePath, item.path)) return true
  if (item.children?.length) {
    return item.children.some((child) => isNavGroupActive(routePath, child))
  }
  return false
}
