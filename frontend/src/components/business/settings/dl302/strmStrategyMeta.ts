export type StrmStrategyKey = 'account' | 'flat' | 'auto'

export interface StrmStrategyOption {
  key: StrmStrategyKey
  label: string
  shortLabel: string
}

export interface StrmStrategyMeta {
  label: string
  path: string
  note: string
  detail: string
}

export const PRIMARY_STRM_STRATEGY_OPTIONS: StrmStrategyOption[] = [
  { key: 'account', label: '按账号分目录（推荐）', shortLabel: '按账号分目录' },
  { key: 'flat', label: '扁平合并', shortLabel: '扁平合并' },
]

export const LEGACY_AUTO_STRATEGY_OPTION: StrmStrategyOption = {
  key: 'auto',
  label: '跨盘自动（旧版）',
  shortLabel: '跨盘自动',
}

export function getVisibleStrmStrategyOptions(
  _currentStrategy: StrmStrategyKey,
  savedStrategy: StrmStrategyKey,
): StrmStrategyOption[] {
  if (savedStrategy === 'auto') {
    return [...PRIMARY_STRM_STRATEGY_OPTIONS, LEGACY_AUTO_STRATEGY_OPTION]
  }
  return PRIMARY_STRM_STRATEGY_OPTIONS
}

export function getStrmStrategyMeta(strategy: StrmStrategyKey, rawRootDir: string): StrmStrategyMeta {
  const rootDir = (String(rawRootDir || '').trim() || '/strm').replace(/\/+$/, '') || '/strm'
  if (strategy === 'account') {
    return {
      label: '按账号分目录（推荐）',
      path: `${rootDir}/账号名/电影/片名.strm`,
      note: '多盘/多号/大库首选：各账号目录独立隔离，清理互不连坐，Emby 可按账号切换多版本。',
      detail: '',
    }
  }
  if (strategy === 'flat') {
    return {
      label: '扁平合并',
      path: `${rootDir}/电影/片名.strm`,
      note: '仅适合各盘片源不重叠、只想 Emby 挂单一根目录的场景：同名文件按账号优先级覆盖，任一网盘扫盘未完成时整库暂停孤儿清理。',
      detail: '',
    }
  }
  return {
    label: '跨盘自动（旧版兼容）',
    path: `${rootDir}/电影/片名.strm`,
    note: '旧版 /dl/auto/ 路径模式，不支持文件 ID 锚点秒开；存量链接可持续兼容播放。',
    detail: '建议切换到「按账号分目录（推荐）」或「扁平合并」后点击「按本地缓存快速重写」以获得秒开体验。',
  }
}
