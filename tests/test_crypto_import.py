# -*- coding: utf-8 -*-
"""用户提供加密种子的严格转换、关联资产与歧义召回测试。"""
from pathlib import Path

from entity_library.crypto_import import (audit_crypto_seed, load_crypto_seed,
                                          single_character_tickers_are_not_indexed)
from entity_library.service import EntityLibService


SEED = Path(__file__).parents[1] / "tmp/crypto_seed.jsonl"


def test_crypto_seed_full_names_and_related_assets(tmp_path):
    if not SEED.is_file():
        return
    records = load_crypto_seed(SEED)
    assert len(records) == 32
    assert len({record.eid for record in records}) == 32
    by_eid = {record.eid: record for record in records}
    assert by_eid["CRYPTO_SKY"].canonical == "Sky Protocol"
    assert by_eid["CRYPTO_RNDR"].canonical == "Render Network"
    assert all(not record.parallel_tickers for record in records)
    assert by_eid["CRYPTO_BTC"].extra["related_assets"][0]["value"] == "WBTC"
    assert by_eid["CRYPTO_BTC"].extra["seed_provenance"] == "user_supplied_2026-12-14"
    assert single_character_tickers_are_not_indexed(records)

    service = EntityLibService(tmp_path / "crypto.db")
    service.storage.bulk_upsert(records)
    service.reload_index()
    for record in records:
        assert service.get(record.eid) == record.to_dict()
    assert service.search_topk("Sonic")[0]["eid"] == "CRYPTO_S"
    assert service.search_topk("Fantom")[0]["matched_alias_type"] == "former_name"
    assert service.search_topk("FTM")[0]["matched_alias_type"] == "historical_ticker"
    # 这些代码是独立资产的关系证据，不冒充 WBTC/GHO 主实体的并行链指。
    assert service.search_topk("MKR")[0]["eid"] == "CRYPTO_SKY"
    assert service.search_topk("S") == [] and service.search_topk("A") == []
    assert service.search_topk("WBTC") == []
