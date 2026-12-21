import { describe, expect, it } from 'vitest'
import { getVisibleStrmStrategyOptions } from '@/components/business/settings/dl302/strmStrategyMeta'

describe('STRM 生成方式', () => {
  it('仅为已保存跨盘自动配置的用户保留兼容入口', () => {
    for (const selected of ['auto', 'account', 'flat'] as const) {
      for (const saved of ['account', 'flat'] as const) {
        expect(getVisibleStrmStrategyOptions(selected, saved).map(x => x.key)).toEqual(['account', 'flat'])
      }
      expect(getVisibleStrmStrategyOptions(selected, 'auto').map(x => x.key)).toContain('auto')
    }
  })
})
