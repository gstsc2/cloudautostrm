import { describe, expect, it } from 'vitest'
import {
  isPathWithinRoot,
  joinLibraryRootWithRuleTarget,
  normalizeSavepath,
  recommendDramaSavepaths,
  resolveEffectiveSavepathMode,
  resolveTargetAccountForRecommend,
  type RecommendAccountLike,
  type RecommendCategoryRules,
  type RecommendMonitorSourceLike,
  type RecommendOrganizeTaskLike,
} from './savepathRecommend'

const NAS_ACCOUNTS: RecommendAccountLike[] = [
  { id: 1, name: '夸克', drive_type: 'quark', enabled: true, is_default: true, priority: 10, config: {} },
  { id: 2, name: '115', drive_type: '115', enabled: true, is_default: false, priority: 20, config: {} },
]

const NAS_SOURCES: RecommendMonitorSourceLike[] = [
  { id: 1, source_type: 'account', account_name: '夸克', dir_path: '/转存目录', enabled: true },
  { id: 2, source_type: 'account', account_name: '115', dir_path: '/CMS/待转存目录', enabled: true },
]

const NAS_JOBS: RecommendOrganizeTaskLike[] = [
  { id: 1, source_id: 1, target_root: '/媒体库', enabled: true },
  { id: 2, source_id: 2, target_root: '/Emby', enabled: true },
]

const RELATIVE_RULES: RecommendCategoryRules = {
  tv: [
    { target: '电视剧/国漫', match: { genre_ids: [16], origin_country: ['CN'] } },
    { target: '电视剧/综艺', match: { genre_ids: [10764, 10767] } },
    { target: '电视剧/国产剧', match: { origin_country: ['CN'] } },
    { target: '电视剧/其他剧集', match: {} },
  ],
  movie: [
    { target: '电影/华语电影', match: { original_language: ['zh'] } },
    { target: '电影/外语电影', match: {} },
  ],
}

const YUNCHULING_TMDB = {
  name: '云初令',
  first_air_date: '2026-12-09',
  genres: [{ id: 18, name: '剧情' }],
  origin_country: ['CN'],
  original_language: 'zh',
}

describe('INV-08: drama savepath recommendation (云初令 real incident + orthogonal matrix)', () => {
  it('reproduces and fixes 云初令 auto-select zero-link: falls back to default account transfer dir and anchors library root', () => {
    const res = recommendDramaSavepaths({
      accounts: NAS_ACCOUNTS,
      accountChoice: '__AUTO__',
      preferredAccounts: [],
      driveType: null,
      mediaType: 'tv',
      taskname: '云初令',
      tmdbDetail: YUNCHULING_TMDB,
      categoryRules: RELATIVE_RULES,
      monitorSources: NAS_SOURCES,
      organizeTasks: NAS_JOBS,
      modePref: 'transfer',
    })

    // 1. 默认首选「落转存目录」必须命中默认启用账号（夸克）的监控源目录，绝不回落到云盘根 /电视剧/...
    expect(res.transfer?.path).toBe('/转存目录/云初令(2026)')
    expect(res.chosen?.path).toBe('/转存目录/云初令(2026)')
    expect(res.chosen?.mode).toBe('transfer')
    expect(res.chosen?.managedRoot).toBe('/转存目录')
    expect(res.chosen?.relativeSubpath).toBe('云初令(2026)')

    // 2. 「直达媒体库」必须把相对分类规则 `电视剧/国产剧` 锚定到 `/媒体库` 下
    expect(res.library?.path).toBe('/媒体库/电视剧/国产剧/云初令(2026)')
    expect(res.library?.managedRoot).toBe('/媒体库')
    expect(res.library?.relativeSubpath).toBe('电视剧/国产剧/云初令(2026)')
    expect(isPathWithinRoot(res.library?.path, '/媒体库')).toBe(true)
  })

  it('anchors relative category_rules.target under 115 /Emby library root when 115 is preferred or chosen', () => {
    const res = recommendDramaSavepaths({
      accounts: NAS_ACCOUNTS,
      accountChoice: '__AUTO__',
      preferredAccounts: ['115', '夸克'],
      driveType: null,
      mediaType: 'tv',
      taskname: '云初令',
      tmdbDetail: YUNCHULING_TMDB,
      categoryRules: RELATIVE_RULES,
      monitorSources: NAS_SOURCES,
      organizeTasks: NAS_JOBS,
      modePref: 'library',
    })

    expect(res.transfer?.path).toBe('/CMS/待转存目录/云初令(2026)')
    expect(res.library?.path).toBe('/Emby/电视剧/国产剧/云初令(2026)')
    expect(res.chosen?.path).toBe('/Emby/电视剧/国产剧/云初令(2026)')
    expect(res.chosen?.driveType).toBe('115')
  })

  it('never escapes to cloud root /电视剧/... even when no monitor/account library root is configured', () => {
    const res = recommendDramaSavepaths({
      accounts: [{ id: 1, name: '夸克', drive_type: 'quark', enabled: true, is_default: true, config: {} }],
      accountChoice: '__AUTO__',
      preferredAccounts: [],
      driveType: null,
      mediaType: 'tv',
      taskname: '云初令',
      tmdbDetail: YUNCHULING_TMDB,
      categoryRules: RELATIVE_RULES,
      monitorSources: [],
      organizeTasks: [],
      modePref: 'transfer',
    })

    expect(res.transfer).toBeNull()
    expect(res.library?.path).toBe('/媒体库/电视剧/国产剧/云初令(2026)')
    expect(res.chosen?.path).toBe('/媒体库/电视剧/国产剧/云初令(2026)')
    expect(res.chosen?.path.startsWith('/电视剧/')).toBe(false)
  })

  it('prefers explicit account default_transfer_dir / default_library_root over monitor dirs', () => {
    const customAccounts: RecommendAccountLike[] = [
      {
        id: 1,
        name: '夸克',
        drive_type: 'quark',
        enabled: true,
        is_default: true,
        config: { default_transfer_dir: '/定制转存', default_library_root: '/定制媒体库' },
      },
    ]
    const res = recommendDramaSavepaths({
      accounts: customAccounts,
      accountChoice: '夸克',
      preferredAccounts: [],
      driveType: 'quark',
      mediaType: 'tv',
      taskname: '云初令',
      tmdbDetail: YUNCHULING_TMDB,
      categoryRules: RELATIVE_RULES,
      monitorSources: NAS_SOURCES,
      organizeTasks: NAS_JOBS,
      modePref: 'transfer',
    })

    expect(res.transfer?.path).toBe('/定制转存/云初令(2026)')
    expect(res.library?.path).toBe('/定制媒体库/电视剧/国产剧/云初令(2026)')
  })

  it('avoids duplicate overlapping segments when libRoot already ends with category prefix', () => {
    const joined = joinLibraryRootWithRuleTarget('/媒体库/电视剧', '电视剧/国产剧', '电视剧')
    expect(joined.libDir).toBe('/媒体库/电视剧/国产剧')
    expect(joined.categorySubpath).toBe('国产剧')
  })

  it('property invariant matrix: for all combinations of roots, relative/absolute rule targets, and modes, recommended path strictly stays inside managed root', () => {
    const libRoots = ['/媒体库', '/Emby', '/Media/Library', '/媒体库/电视剧', '']
    const ruleTargets = [
      '电视剧/国产剧',
      '/电视剧/国产剧',
      '/媒体库/电视剧/国产剧',
      '/媒体库',
      '动漫/国漫',
      '电影/华语电影',
      '../越界/电视剧',
      '',
    ]
    const transferRoots = ['/转存目录', '/CMS/待转存目录', '/incoming/drama', '']
    const modes: Array<'transfer' | 'library'> = ['transfer', 'library']

    for (const libRoot of libRoots) {
      for (const ruleTarget of ruleTargets) {
        const joined = joinLibraryRootWithRuleTarget(libRoot, ruleTarget, '电视剧')
        const expectedRoot = normalizeSavepath(libRoot) && normalizeSavepath(libRoot) !== '/'
          ? normalizeSavepath(libRoot)
          : '/媒体库'
        expect(isPathWithinRoot(joined.libDir, expectedRoot)).toBe(true)
        expect(joined.libDir.includes('..')).toBe(false)
      }
    }

    for (const transferRoot of transferRoots) {
      for (const libRoot of libRoots) {
        for (const modePref of modes) {
          const accs: RecommendAccountLike[] = [
            {
              id: 1,
              name: '主账号',
              drive_type: 'quark',
              enabled: true,
              is_default: true,
              config: {
                default_transfer_dir: transferRoot,
                default_library_root: libRoot,
              },
            },
          ]
          const res = recommendDramaSavepaths({
            accounts: accs,
            accountChoice: '__AUTO__',
            preferredAccounts: [],
            driveType: null,
            mediaType: 'tv',
            taskname: '测试剧集',
            tmdbDetail: YUNCHULING_TMDB,
            categoryRules: RELATIVE_RULES,
            monitorSources: [],
            organizeTasks: [],
            modePref,
          })
          expect(res.chosen).not.toBeNull()
          if (res.transfer) {
            expect(isPathWithinRoot(res.transfer.path, transferRoot)).toBe(true)
          }
          if (res.library) {
            const expectedLibRoot = libRoot || '/媒体库'
            expect(isPathWithinRoot(res.library.path, expectedLibRoot)).toBe(true)
          }
          // 无论何种组合，绝不逃逸到云盘根目录 /电视剧/...
          expect(res.chosen!.path.startsWith('/电视剧/')).toBe(false)
        }
      }
    }
  })

  it('resolveTargetAccountForRecommend skips disabled preferred accounts and falls back cleanly', () => {
    const accounts: RecommendAccountLike[] = [
      { id: 1, name: '禁用号', drive_type: 'quark', enabled: false, priority: 1 },
      { id: 2, name: '115', drive_type: '115', enabled: true, priority: 20 },
      { id: 3, name: '夸克默认', drive_type: 'quark', enabled: true, is_default: true, priority: 10 },
    ]
    const acc1 = resolveTargetAccountForRecommend({
      accounts,
      accountChoice: '__AUTO__',
      preferredAccounts: ['禁用号', '115'],
      driveType: null,
    })
    expect(acc1?.name).toBe('115')

    const acc2 = resolveTargetAccountForRecommend({
      accounts,
      accountChoice: '__AUTO__',
      preferredAccounts: [],
      driveType: null,
    })
    expect(acc2?.name).toBe('夸克默认')
  })

  it('appends [tmdbid=ID] to recommended savepaths when global appendFolderTmdbId is enabled without duplicating', () => {
    const accs: RecommendAccountLike[] = [
      {
        id: 1,
        name: '移动',
        drive_type: 'cloud139',
        enabled: true,
        is_default: true,
        config: { default_transfer_dir: '/更新中', default_library_root: '/影视' },
      },
    ]
    const withId = recommendDramaSavepaths({
      accounts: accs,
      accountChoice: '移动',
      preferredAccounts: [],
      driveType: 'cloud139',
      mediaType: 'tv',
      taskname: '太平年',
      tmdbId: 234567,
      tmdbDetail: { id: 234567, name: '太平年', first_air_date: '2026-01-10', genres: [], origin_country: ['CN'] },
      appendFolderTmdbId: true,
      categoryRules: RELATIVE_RULES,
      monitorSources: [],
      organizeTasks: [],
      modePref: 'transfer',
    })
    expect(withId.transfer?.path).toBe('/更新中/太平年(2026) [tmdbid=234567]')
    expect(withId.library?.path).toBe('/影视/电视剧/国产剧/太平年(2026) [tmdbid=234567]')

    const withoutId = recommendDramaSavepaths({
      accounts: accs,
      accountChoice: '移动',
      preferredAccounts: [],
      driveType: 'cloud139',
      mediaType: 'tv',
      taskname: '太平年',
      tmdbId: 234567,
      tmdbDetail: { id: 234567, name: '太平年', first_air_date: '2026-01-10', genres: [], origin_country: ['CN'] },
      appendFolderTmdbId: false,
      categoryRules: RELATIVE_RULES,
      monitorSources: [],
      organizeTasks: [],
      modePref: 'transfer',
    })
    expect(withoutId.transfer?.path).toBe('/更新中/太平年(2026)')
  })

  it('Phase 5-2: enforces priority manual > user_pref > smart_default and safe fallback for direct-to-library', () => {
    // 1. 智能初值：有监控整理默认 transfer，无监控整理默认 library
    expect(resolveEffectiveSavepathMode({ manualChoice: null, userPref: null, hasActiveMonitorOrganize: true }))
      .toEqual({ mode: 'transfer', source: 'smart_default' })
    expect(resolveEffectiveSavepathMode({ manualChoice: null, userPref: null, hasActiveMonitorOrganize: false }))
      .toEqual({ mode: 'library', source: 'smart_default' })
    // 2. 后端偏好优先于智能初值；本次手选优先于后端偏好
    expect(resolveEffectiveSavepathMode({ manualChoice: null, userPref: 'library', hasActiveMonitorOrganize: true }))
      .toEqual({ mode: 'library', source: 'user_pref' })
    expect(resolveEffectiveSavepathMode({ manualChoice: 'transfer', userPref: 'library', hasActiveMonitorOrganize: false }))
      .toEqual({ mode: 'transfer', source: 'manual' })

    // 3. 首选直达但未匹配 TMDB → 安全回退转存目录并给大白话原因
    const unmatched = recommendDramaSavepaths({
      accounts: NAS_ACCOUNTS,
      accountChoice: '夸克',
      preferredAccounts: [],
      driveType: 'quark',
      mediaType: 'tv',
      taskname: '未识别合集',
      tmdbId: null,
      tmdbDetail: null,
      categoryRules: RELATIVE_RULES,
      monitorSources: NAS_SOURCES,
      organizeTasks: NAS_JOBS,
      modePref: 'library',
      enforceDirectGate: true,
    })
    expect(unmatched.directEligible).toBe(false)
    expect(unmatched.chosen?.mode).toBe('transfer')
    expect(unmatched.chosen?.path).toBe('/转存目录/未识别合集')
    expect(unmatched.directFallbackReason).toContain('未匹配 TMDB')

    // 4. 下一条可识别链接仍按直达偏好直达媒体库
    const matched = recommendDramaSavepaths({
      accounts: NAS_ACCOUNTS,
      accountChoice: '夸克',
      preferredAccounts: [],
      driveType: 'quark',
      mediaType: 'tv',
      taskname: '云初令',
      tmdbId: 12345,
      tmdbDetail: { ...YUNCHULING_TMDB, id: 12345 },
      categoryRules: RELATIVE_RULES,
      monitorSources: NAS_SOURCES,
      organizeTasks: NAS_JOBS,
      modePref: 'library',
      enforceDirectGate: true,
    })
    expect(matched.directEligible).toBe(true)
    expect(matched.chosen?.mode).toBe('library')
    expect(matched.chosen?.path).toBe('/媒体库/电视剧/国产剧/云初令(2026)')
    expect(matched.directFallbackReason).toBe('')
  })
})
