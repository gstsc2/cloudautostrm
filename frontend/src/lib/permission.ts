/**
 * 统一权限判定工具（供 navigation.ts、Header.vue、Sidebar.vue 等多处复用）。
 * M-26: 权限列表为空时严格 Fail-Closed 返回 false（仅无权限要求项放行）。
 */
export function hasPermission(
  permission: string | string[] | null | undefined,
  permissions: string[],
): boolean {
  if (!permission) return true
  if (Array.isArray(permission)) {
    if (permission.length === 0) return true
    if (permissions.length === 0) return false
    return permission.some((p) => permissions.includes(p))
  }
  if (permissions.length === 0) return false
  return permissions.includes(permission)
}
