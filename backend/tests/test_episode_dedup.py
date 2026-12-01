"""T1: 剧集/综艺判重 36 例参数化回归测试（覆盖 R2-106 边界、多版本标签、上下分集、期号与 SxxExx 交叉）。"""

from __future__ import annotations

import pytest

from app.services.library_episode_dedup import extract_episode_signature, should_skip_by_episode_dedup


# (source_filename, library_filename, should_intersect)
DEDUP_PAIRS: list[tuple[str, str, bool]] = [
    # --- 1~12: 必须相交（R2-106 边界 + 常规跨命名匹配） ---
    ("2026.11.05_第4期（上）_4K.mp4", "后会友期.S01E04.上.mp4", True),
    ("2026.11.05_第4期（下）_4K.mp4", "后会友期.S01E04.下.mp4", True),
    ("2026.11.05_第4期(上)_4K.mp4", "后会友期.S01E04.上.mp4", True),
    ("2026.11.27_沉浸版第7期（上）_4K.mp4", "后会友期.S01E07.上.沉浸版.mp4", True),
    ("2026.11.27_加更版第7期_4K.mp4", "后会友期.S01E07.加更版.mp4", True),
    ("2026.11.27_抢鲜版第7期_4K.mp4", "后会友期.S01E07.抢鲜版.mp4", True),
    ("2026.10.22_第1期_4K.mp4", "后会友期.S01E01.mp4", True),
    ("20261126第7期上.mp4", "后会友期.S01E07.上.mp4", True),
    ("20261126第7期下.mp4", "后会友期.S01E07.下.mp4", True),
    ("三体.第05集.2160p.mp4", "三体.S01E05.mkv", True),
    ("庆余年.EP12.4K.WEB-DL.mkv", "庆余年.S01E12.2160p.mkv", True),
    ("Breaking.Bad.S05E14.1080p.mkv", "绝命毒师.S05E14.2160p.BluRay.mkv", True),
    # --- 13~22: 完整日期 & 短日期期号相交 ---
    ("披荆斩棘.2024.08.15.4K.mp4", "披荆斩棘.20240815.mp4", True),
    ("歌手.2024-07-12.1080p.mp4", "歌手.2024.07.12.mkv", True),
    ("花儿与少年.2026.11.05.上.mp4", "花儿与少年.11.05上.mp4", True),
    ("你好星期六.2026-10-19.mp4", "你好星期六.10-19.mp4", True),
    ("明星大侦探.S09E03.上.mkv", "明星大侦探.S09E03（上）.mp4", True),
    ("明星大侦探.S09E03.下.mkv", "明星大侦探.S09E03（下）.mp4", True),
    ("Severance.S02E01.2160p.mkv", "人生切割术.S02E01.1080p.mp4", True),
    ("怪奇物语.S04E05.UHD.mkv", "Stranger.Things.S04E05.WEB-DL.mkv", True),
    ("凡人修仙传.E108.4K.mp4", "凡人修仙传.第108集.mp4", True),
    ("葬送的芙莉莲.第01话.1080p.mkv", "葬送的芙莉莲.S01E01.mkv", True),
    # --- 23~36: 必须不相交（不同版本/不同上下集/不同季集/不同期号） ---
    ("2026.11.05_第4期（上）_4K.mp4", "后会友期.S01E04.下.mp4", False),
    ("2026.11.05_第4期（上）_4K.mp4", "后会友期.S01E04.mp4", False),
    ("2026.11.05_沉浸版第4期_4K.mp4", "后会友期.S01E04.mp4", False),
    ("2026.11.05_加更版第4期_4K.mp4", "后会友期.S01E04.沉浸版.mp4", False),
    ("2026.11.05_抢鲜版第4期_4K.mp4", "后会友期.S01E04.加更版.mp4", False),
    ("2026.11.05_第4期（上）_4K.mp4", "后会友期.S01E05.上.mp4", False),
    ("2026.11.27_沉浸版第7期（上）_4K.mp4", "后会友期.S01E07.下.沉浸版.mp4", False),
    ("怪奇物语.S04E05.mkv", "怪奇物语.S03E05.mkv", False),
    ("怪奇物语.S04E05.mkv", "怪奇物语.S04E06.mkv", False),
    ("披荆斩棘.2024.08.15.mp4", "披荆斩棘.2024.08.22.mp4", False),
    ("你好星期六.10.19上.mp4", "你好星期六.10.19下.mp4", False),
    ("庆余年.S02E01.mp4", "庆余年.S01E01.mp4", False),
    ("三体.S01E01.mp4", "三体.S01E02.mp4", False),
    ("2026.11.05_纯享版第4期_4K.mp4", "后会友期.S01E04.花絮.mp4", False),
]


assert len(DEDUP_PAIRS) == 36


@pytest.mark.parametrize(
    ("src_name", "lib_name", "expected_match"),
    DEDUP_PAIRS,
    ids=[f"dedup_{i + 1:02d}" for i in range(len(DEDUP_PAIRS))],
)
def test_episode_dedup_36_pairs(src_name: str, lib_name: str, expected_match: bool):
    src_sig = extract_episode_signature(src_name)
    lib_sig = extract_episode_signature(lib_name)
    intersect = bool(set(src_sig["keys"]) & set(lib_sig["keys"]))
    assert intersect is expected_match, (
        f"src={src_name} keys={src_sig['keys']} vs lib={lib_name} keys={lib_sig['keys']}"
    )
    skip, _reason = should_skip_by_episode_dedup(src_name, existing_keys=set(lib_sig["keys"]))
    assert skip is expected_match
