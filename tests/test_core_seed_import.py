# -*- coding: utf-8 -*-
"""五类核心种子的数量、全称、独立工具关系和跨桶歧义回归。"""
from pathlib import Path

import pytest

from entity_library.models import EntityRecord
from entity_library.seed_import import (CoreSeedError, audit_core_seed, load_core_seed,
                                       normalize_core_payload)
from entity_library.service import EntityLibService

ROOT = Path(__file__).parents[1]
SEEDS = [ROOT / "tmp/missing_5_categories_seed.jsonl",
         ROOT / "tmp/missing_5_categories_seed_part2.jsonl"]


def test_load_100_core_records_with_strict_schema_and_readback(tmp_path):
    if not all(path.is_file() for path in SEEDS):
        pytest.skip("用户种子尚未提供")
    records = load_core_seed(SEEDS)
    assert len(records) == len({record.eid for record in records}) == 100
    by_eid = {record.eid: record for record in records}
    assert by_eid["INS_SH_000001"].canonical == "上证综合指数"
    assert by_eid["INS_SZ_399006"].canonical == "创业板指数"
    assert by_eid["MET_CRYPTO_TVL"].canonical == "总锁仓量"
    assert by_eid["INS_US_SPX"].parallel_tickers == []
    assert by_eid["INS_US_NDX"].parallel_tickers == []
    assert by_eid["INS_US_SPX"].extra["related_instruments"][0]["value"] == "SPY"
    assert by_eid["INS_US_NDX"].extra["related_instruments"][0]["value"] == "QQQ"
    assert len(by_eid["INS_SH_000300"].parallel_tickers) == 1
    assert by_eid["CON_RWA"].extra["seed_normalization"] == [
        "field:parallel_tick_ids->parallel_tickers"]
    assert by_eid["CON_QUANTUM_SIG"].extra["seed_normalization"] == []

    service = EntityLibService(tmp_path / "core.db")
    service.storage.bulk_upsert(records)
    service.reload_index()
    for record in records:
        assert service.get(record.eid) == record.to_dict()
    assert service.stats()["by_type"] == {
        "instrument": 20, "name": 20, "metric": 20, "production": 20, "concept": 20}
    assert service.search_topk("SPY") == []
    assert service.search_topk("QQQ") == []
    assert service.search_topk("399300.SZ")[0]["eid"] == "INS_SH_000300"
    assert service.search_topk("巴菲特")[0]["eid"] == "PER_BUFFETT"
    assert service.search_topk("CPI")[0]["eid"] == "MET_CPI"
    assert service.search_topk("HBM")[0]["eid"] == "IND_HBM"
    assert service.search_topk("RWA")[0]["eid"] == "CON_RWA"


def test_code_000001_returns_index_and_pingan_as_distinct_candidates(tmp_path):
    if not all(path.is_file() for path in SEEDS):
        pytest.skip("用户种子尚未提供")
    records = load_core_seed(SEEDS)
    records.append(EntityRecord.from_dict({
        "eid": "LC:SZ:000001", "canonical": "平安银行股份有限公司",
        "primary_type": "organization", "sub_type": "listed_company",
        "market": "SZ", "ticker": "000001", "popularity": 0.99,
        "aliases": [{"text": "平安银行", "alias_type": "short_name", "weight": 0.99}],
    }))
    service = EntityLibService(tmp_path / "codes.db")
    service.storage.bulk_upsert(records)
    service.reload_index()
    hits = service.search_topk("000001", types=["organization", "instrument"], top_k=5)
    assert {hit["eid"] for hit in hits} >= {"INS_SH_000001", "LC:SZ:000001"}
    assert {hit["primary_type"] for hit in hits} == {"instrument", "organization"}
    assert service.search_topk("000001", types=["organization"])[0]["eid"] == "LC:SZ:000001"


def test_seed_audit_reports_but_never_merges_conflicts(tmp_path):
    if not all(path.is_file() for path in SEEDS):
        pytest.skip("用户种子尚未提供")
    records = load_core_seed(SEEDS)
    existing = [EntityRecord.from_dict({
        "eid": "LC:SZ:000001", "canonical": "平安银行股份有限公司",
        "primary_type": "organization", "sub_type": "listed_company",
        "market": "SZ", "ticker": "000001",
        "aliases": [{"text": "平安银行", "alias_type": "short_name", "weight": 0.99}],
    })]
    audit = audit_core_seed(records, existing)
    assert audit["seed_records"] == 100 and audit["automatic_merges"] == 0
    assert audit["existing_eid_collisions"] == []
    assert audit["same_index_dual_codes"] == 4
    assert audit["independent_related_instruments"] == 2
    assert {"seed_eid": "INS_SH_000001", "normalized_key": "000001",
            "eid": "LC:SZ:000001", "canonical": "平安银行股份有限公司",
            "primary_type": "organization", "market": "SZ"} in audit["exact_name_or_code_conflicts"]


def test_unknown_parallel_role_is_rejected():
    payload = {
        "eid": "INS_TEST", "canonical": "测试指数", "primary_type": "instrument",
        "sub_type": "index", "market": "SH", "ticker": "TEST", "popularity": 0.5,
        "status": 1, "aliases": [{"text": "测试指数", "alias_type": "canonical", "weight": 1.0}],
        "parallel_tickers": [{"value": "OTHER", "market": "US", "ticker_role": "other_asset",
                              "weight": 0.9}],
    }
    with pytest.raises(CoreSeedError, match="未经验证"):
        normalize_core_payload(payload)
