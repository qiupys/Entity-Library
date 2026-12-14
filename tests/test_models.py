# -*- coding: utf-8 -*-
"""M1 回归：领域模型构造、序列化与脏数据容错。"""
from entity_library.models import AliasItem, EntityRecord, LinkCandidate


def test_entity_record_roundtrip():
    rec = EntityRecord.from_dict({
        "eid": "CRYPTO_SOL",
        "canonical": "Solana",
        "primary_type": "crypto",
        "sub_type": "layer1_layer2",
        "aliases": [{"text": "SOL", "alias_type": "ticker", "weight": 0.98}],
        "disambiguation_hints": {"boost_keywords": ["链上"]},
    })
    assert rec.eid == "CRYPTO_SOL"
    assert rec.sub_type == "layer1_layer2"
    assert rec.aliases[0].text == "SOL"
    d = rec.to_dict()
    assert EntityRecord.from_dict(d).to_dict() == d


def test_from_dict_sub_type_defaults_to_primary():
    rec = EntityRecord.from_dict({
        "eid": "X", "canonical": "X", "primary_type": "metric",
    })
    assert rec.sub_type == "metric"
    assert rec.popularity == 0.5
    assert rec.status == 1


def test_from_dict_drops_empty_alias():
    rec = EntityRecord.from_dict({
        "eid": "X", "canonical": "X", "primary_type": "name",
        "aliases": [{"text": "  "}, {"text": "ok"}],
    })
    assert [a.text for a in rec.aliases] == ["ok"]


def test_alias_and_candidate_to_dict():
    assert AliasItem(text="a").to_dict()["alias_type"] == "short_name"
    c = LinkCandidate(eid="e", canonical="c", primary_type="crypto",
                      sub_type="coin", matched_alias_type="ticker",
                      market="CRYPTO", ticker="C", score=0.9, popularity=0.8)
    assert c.to_dict()["score"] == 0.9
