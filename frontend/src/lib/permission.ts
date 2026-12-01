/**
 * 统一权限判定工具（供 navigation.ts、Header.vue 等多处复用）。
 * 权限列表为空时视为未启用细粒度拦截（放开显示）。
 */
export function hasPermission(permission: string | null, permissions: string[]): boolean {
  if (!permission) return true
  if (permissions.length === 0) return true
  return permissions.includes(permission)
}
