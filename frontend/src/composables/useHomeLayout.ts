import { computed, reactive, watch } from 'vue'

export type HomeWidgetId = 'hero' | 'hot' | 'calendar' | 'activity' | 'storage'
export type HomeWidgetSize = 'S' | 'M' | 'L'
export type HomeCanvasWidth = 'compact' | 'wide' | 'ultra'

export interface HomeLayoutState {
  order: HomeWidgetId[]
  visible: Record<HomeWidgetId, boolean>
  sizes: Record<HomeWidgetId, HomeWidgetSize>
  splitRatio: number
  canvasWidth: HomeCanvasWidth
}

export const HOME_WIDGET_META: Record<
  HomeWidgetId,
  { name: string; desc: string; sizeLabels: Record<HomeWidgetSize, string> }
> = {
  hero: {
    name: '影院主视觉 Hero',
    desc: 'Spotlight 搜索 + 5 项 KPI 丝带 + 三卡舞台',
    sizeLabels: { S: '精简 S', M: '标准 M', L: '舒展 L' },
  },
  hot: {
    name: '正在热播海报墙',
    desc: '热门剧集 / 电影 / 动画一键追剧',
    sizeLabels: { S: '8列紧凑', M: '7列标准', L: '5列大海报' },
  },
  calendar: {
    name: '追剧日历',
    desc: '7 列横排周历与月视图排期',
    sizeLabels: { S: '紧凑 1条', M: '标准 2条', L: '舒展展开' },
  },
  activity: {
    name: '近期整理与入库',
    desc: '追剧转存与监控整理合并流（失败/待确认自动置顶，点击直达重整）',
    sizeLabels: { S: '3条', M: '5条', L: '8条' },
  },
  storage: {
    name: '存储空间分布',
    desc: '多网盘分色总条与单盘容量明细',
    sizeLabels: { S: '极简条', M: '2×2网格', L: '明细列表' },
  },
}

const STORAGE_KEY = 'cloudautostrm_home_layout_v1'
const ALL_WIDGETS: HomeWidgetId[] = ['hero', 'hot', 'calendar', 'activity', 'storage']

function createDefaultLayout(): HomeLayoutState {
  return {
    order: ['hero', 'hot', 'calendar', 'activity', 'storage'],
    visible: { hero: true, hot: true, calendar: true, activity: true, storage: true },
    sizes: { hero: 'M', hot: 'M', calendar: 'M', activity: 'M', storage: 'M' },
    splitRatio: 53,
    canvasWidth: 'wide',
  }
}

function loadSavedLayout(): HomeLayoutState {
  const def = createDefaultLayout()
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY)
    if (!raw) return def
    const parsed = JSON.parse(raw)
    if (!parsed || typeof parsed !== 'object') return def

    const order: HomeWidgetId[] = []
    if (Array.isArray(parsed.order)) {
      for (const id of parsed.order) {
        if (ALL_WIDGETS.includes(id) && !order.includes(id)) order.push(id)
      }
    }
    for (const id of ALL_WIDGETS) {
      if (!order.includes(id)) order.push(id)
    }

    const visible = { ...def.visible }
    if (parsed.visible && typeof parsed.visible === 'object') {
      for (const id of ALL_WIDGETS) {
        if (typeof parsed.visible[id] === 'boolean') visible[id] = parsed.visible[id]
      }
    }

    const sizes = { ...def.sizes }
    if (parsed.sizes && typeof parsed.sizes === 'object') {
      for (const id of ALL_WIDGETS) {
        const s = parsed.sizes[id]
        if (s === 'S' || s === 'M' || s === 'L') sizes[id] = s
      }
    }

    const ratio = Number(parsed.splitRatio)
    const splitRatio = Number.isFinite(ratio) ? Math.max(30, Math.min(70, Math.round(ratio))) : def.splitRatio
    const cw = parsed.canvasWidth
    const canvasWidth: HomeCanvasWidth = cw === 'compact' || cw === 'wide' || cw === 'ultra' ? cw : 'wide'

    return { order, visible, sizes, splitRatio, canvasWidth }
  } catch {
    return def
  }
}

const layoutState = reactive<HomeLayoutState>(loadSavedLayout())
const editMode = reactive({ active: false })

watch(
  layoutState,
  (val) => {
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(val))
    } catch {
      // ignore storage quota errors
    }
  },
  { deep: true },
)

export function useHomeLayout() {
  const isOpsPaired = computed(() => {
    const ia = layoutState.order.indexOf('activity')
    const is = layoutState.order.indexOf('storage')
    return Math.abs(ia - is) === 1 && layoutState.visible.activity && layoutState.visible.storage
  })

  const maxWidthClass = computed(() => {
    if (layoutState.canvasWidth === 'compact') return 'max-w-[1360px]'
    if (layoutState.canvasWidth === 'ultra') return 'max-w-[1680px]'
    return 'max-w-[1520px]'
  })

  function toggleVisible(id: HomeWidgetId, next?: boolean) {
    layoutState.visible[id] = typeof next === 'boolean' ? next : !layoutState.visible[id]
  }

  function setSize(id: HomeWidgetId, size: HomeWidgetSize) {
    layoutState.sizes[id] = size
  }

  function setSplitRatio(pct: number) {
    layoutState.splitRatio = Math.max(30, Math.min(70, Math.round(pct)))
  }

  function setCanvasWidth(w: HomeCanvasWidth) {
    layoutState.canvasWidth = w
  }

  function moveItem(id: HomeWidgetId, delta: -1 | 1) {
    const idx = layoutState.order.indexOf(id)
    const next = idx + delta
    if (idx < 0 || next < 0 || next >= layoutState.order.length) return
    const copy = [...layoutState.order]
    const [moved] = copy.splice(idx, 1)
    copy.splice(next, 0, moved)
    layoutState.order = copy
  }

  function reorderToIndex(fromIdx: number, toIdx: number) {
    if (fromIdx === toIdx || fromIdx < 0 || toIdx < 0) return
    if (fromIdx >= layoutState.order.length || toIdx >= layoutState.order.length) return
    const copy = [...layoutState.order]
    const [moved] = copy.splice(fromIdx, 1)
    copy.splice(toIdx, 0, moved)
    layoutState.order = copy
  }

  function resetLayout() {
    const def = createDefaultLayout()
    layoutState.order = def.order
    layoutState.visible = def.visible
    layoutState.sizes = def.sizes
    layoutState.splitRatio = def.splitRatio
    layoutState.canvasWidth = def.canvasWidth
  }

  return {
    layout: layoutState,
    editMode,
    isOpsPaired,
    maxWidthClass,
    toggleVisible,
    setSize,
    setSplitRatio,
    setCanvasWidth,
    moveItem,
    reorderToIndex,
    resetLayout,
  }
}
