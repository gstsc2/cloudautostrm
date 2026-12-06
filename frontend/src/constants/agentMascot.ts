import frierenImg from '@/assets/mascot/frieren.png'
import remImg from '@/assets/mascot/rem.png'
import mikuImg from '@/assets/mascot/miku.png'
import chisatoImg from '@/assets/mascot/chisato.png'
import saberImg from '@/assets/mascot/saber.png'
import maiImg from '@/assets/mascot/mai.png'
import kurumiImg from '@/assets/mascot/kurumi.png'
import lucyImg from '@/assets/mascot/lucy.png'
import doraemonImg from '@/assets/mascot/doraemon.png'
import totoroImg from '@/assets/mascot/totoro.png'
import sakuraImg from '@/assets/mascot/sakura.png'
import cardwitchImg from '@/assets/mascot/cardwitch.png'
import catImg from '@/assets/mascot/cat.png'
import shibaImg from '@/assets/mascot/shiba.png'

export type MascotCategory = 'anime' | 'cartoon' | 'card' | 'pet'

export interface MascotSkinItem {
  id: string
  name: string
  styleLabel: string
  category: MascotCategory
  src: string
  aspectRatio: number
}

export const MASCOT_CATEGORIES: Array<{ key: 'all' | MascotCategory; label: string }> = [
  { key: 'all', label: '全部' },
  { key: 'anime', label: '热门动漫' },
  { key: 'cartoon', label: '动画经典' },
  { key: 'card', label: '卡片人物' },
  { key: 'pet', label: '萌宠桌宠' },
]

export const MASCOT_SKINS: MascotSkinItem[] = [
  {
    id: 'frieren',
    name: '芙莉莲',
    styleLabel: '白金奇幻法师',
    category: 'anime',
    src: frierenImg,
    aspectRatio: 222 / 280,
  },
  {
    id: 'rem',
    name: '雷姆',
    styleLabel: '经典蕾丝女仆',
    category: 'anime',
    src: remImg,
    aspectRatio: 138 / 280,
  },
  {
    id: 'miku',
    name: '初音未来',
    styleLabel: '未来科技歌姬',
    category: 'anime',
    src: mikuImg,
    aspectRatio: 246 / 280,
  },
  {
    id: 'chisato',
    name: '锦木千束',
    styleLabel: '元气红裙 JK',
    category: 'anime',
    src: chisatoImg,
    aspectRatio: 143 / 280,
  },
  {
    id: 'saber',
    name: 'Saber',
    styleLabel: '王道皇家骑士',
    category: 'anime',
    src: saberImg,
    aspectRatio: 147 / 280,
  },
  {
    id: 'mai',
    name: '樱岛麻衣',
    styleLabel: '5 头身学院学姐',
    category: 'anime',
    src: maiImg,
    aspectRatio: 105 / 280,
  },
  {
    id: 'kurumi',
    name: '时崎狂三',
    styleLabel: '暗黑哥特洋装',
    category: 'anime',
    src: kurumiImg,
    aspectRatio: 187 / 280,
  },
  {
    id: 'lucy',
    name: '露西 Lucy',
    styleLabel: '赛博朋克机能',
    category: 'anime',
    src: lucyImg,
    aspectRatio: 115 / 280,
  },
  {
    id: 'doraemon',
    name: '哆啦A梦',
    styleLabel: '国民蓝胖子动画',
    category: 'cartoon',
    src: doraemonImg,
    aspectRatio: 249 / 280,
  },
  {
    id: 'totoro',
    name: '龙猫精灵',
    styleLabel: '吉卜力森林精灵',
    category: 'cartoon',
    src: totoroImg,
    aspectRatio: 229 / 280,
  },
  {
    id: 'cardwitch',
    name: '黑金藏品卡魔女',
    styleLabel: '盲盒破框金卡',
    category: 'card',
    src: cardwitchImg,
    aspectRatio: 185 / 280,
  },
  {
    id: 'sakura',
    name: '木之本樱',
    styleLabel: '魔法库洛牌少女',
    category: 'card',
    src: sakuraImg,
    aspectRatio: 183 / 280,
  },
  {
    id: 'cat',
    name: '招财胖橘猫',
    styleLabel: '铃铛挥爪萌宠',
    category: 'pet',
    src: catImg,
    aspectRatio: 252 / 280,
  },
  {
    id: 'shiba',
    name: '微笑小柴犬',
    styleLabel: '黑金星标豆柴',
    category: 'pet',
    src: shibaImg,
    aspectRatio: 241 / 280,
  },
]

export const DEFAULT_MASCOT_SKIN_ID = 'frieren'
export const DEFAULT_MASCOT_SIZE = 112
export const MASCOT_SIZE_MIN = 72
export const MASCOT_SIZE_MAX = 156
export const MASCOT_SIZE_STEP = 4

export const DEFAULT_MASCOT_MOBILE_SIZE = 64
export const MASCOT_MOBILE_SIZE_MIN = 44
export const MASCOT_MOBILE_SIZE_MAX = 120

export const MASCOT_SKIN_STORAGE_KEY = 'cloudautostrm_agent_mascot_skin_v1'
export const MASCOT_SIZE_STORAGE_KEY = 'cloudautostrm_agent_mascot_size_v1'
export const MASCOT_MOBILE_SIZE_STORAGE_KEY = 'cloudautostrm_agent_mascot_mobile_size_v1'

export function resolveMascotSkin(skinId: string | null | undefined): MascotSkinItem {
  return MASCOT_SKINS.find((item) => item.id === skinId) ?? MASCOT_SKINS[0]
}

export function clampMascotSize(val: number): number {
  if (!Number.isFinite(val)) return DEFAULT_MASCOT_SIZE
  return Math.min(MASCOT_SIZE_MAX, Math.max(MASCOT_SIZE_MIN, Math.round(val)))
}

export function clampMascotMobileSize(val: number): number {
  if (!Number.isFinite(val)) return DEFAULT_MASCOT_MOBILE_SIZE
  return Math.min(MASCOT_MOBILE_SIZE_MAX, Math.max(MASCOT_MOBILE_SIZE_MIN, Math.round(val)))
}
