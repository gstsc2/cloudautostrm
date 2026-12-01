"""分类规则测试：默认规则懒种、按序首个命中、整组替换。"""

from __future__ import annotations

import json

from app.models.category_rule import CategoryRule
from app.services.monitor_organize import classify


def test_seed_default_rules_once(db_session):
    first = classify.load_rules(db_session)
    assert set(first) == {"movie", "tv"}
    assert first["movie"][0].name == "动画电影"
    assert first["tv"][-1].name == "未分类"

    total = db_session.query(CategoryRule).count()
    classify.load_rules(db_session)  # 再读一次不应重复种
    assert db_session.query(CategoryRule).count() == total


def test_match_first_hit_wins(db_session):
    rules = classify.load_rules(db_session)["tv"]
    # 动画 + 日本 → 日番（国漫要求中国，不命中）
    rule, reason = classify.match_rule(rules, {"genre_ids": [16], "origin_country": ["JP"]})
    assert rule is not None and rule.name == "日番"

    # 动画 + 中国 → 国漫（排在日番前面）
    rule, _ = classify.match_rule(rules, {"genre_ids": [16], "origin_country": ["CN"]})
    assert rule is not None and rule.name == "国漫"

    # 完全没信息 → 兜底未分类
    rule, reason = classify.match_rule(rules, {})
    assert rule is not None and rule.name == "未分类"
    assert reason == "兜底规则"


def test_replace_rules_and_json_roundtrip(db_session):
    rules = [
        {"name": "日番", "target": "日韩/日番", "match": {"genre_ids": [16], "origin_country": ["JP"]}},
        {"name": "未分类", "target": "未分类", "match": {}},
    ]
    classify.replace_rules(db_session, "tv", rules)
    db_session.commit()

    loaded = classify.load_rules(db_session)["tv"]
    assert [rule.name for rule in loaded] == ["日番", "未分类"]
    assert loaded[0].target == "日韩/日番"
    assert json.loads(loaded[0].match_json)["origin_country"] == ["JP"]

    rule, _ = classify.match_rule(loaded, {"genre_ids": [16], "origin_country": ["JP"]})
    assert rule is not None and rule.target == "日韩/日番"


def test_match_details_normalizes_genres():
    details = {"genres": [{"id": 16}, {"id": 10765}], "original_language": "ja", "origin_country": ["JP"]}
    normalized = classify.match_details(details)
    assert normalized["genre_ids"] == [16, 10765]
    assert normalized["original_language"] == "ja"
    assert normalized["origin_country"] == ["JP"]
