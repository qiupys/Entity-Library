# -*- coding: utf-8 -*-
"""别名四层治理：可逆派生、结构化迁移、无证据保护与界面契约。"""
import pytest

from entity_library.models import EntityRecord
from entity_library.normalizer import expand_alias_keys
from entity_library.service import EntityLibService


def phoenix_payload():
    return {
        "eid": "LC:BJ:920000", "canonical": "安徽凤凰滤清器股份有限公司",
        "primary_type": "organization", "sub_type": "listed_company",
        "market": "BJ", "ticker": "920000", "popularity": 0.5,
        "aliases": [
            {"text": "安徽凤凰滤清器股份有限公司", "alias_type": "full_name", "weight": 1.0},
            {"text": "832000", "alias_type": "historical_ticker", "weight": 0.85, "source": "names"},
            {"text": "BJ832000", "alias_type": "historical_ticker", "weight": 0.85, "source": "derived"},
            {"text": "920000", "alias_type": "ticker", "weight": 0.98},
            {"text": "BJ920000", "alias_type": "ticker", "weight": 0.98, "source": "derived"},
            {"text": "920000.BJ", "alias_type": "ticker", "weight": 0.98, "source": "derived"},
            {"text": "ANHUI PHOENIX FILTER CO., LTD.", "alias_type": "en_name", "weight": 1.0},
            {"text": "安徽凤凰", "alias_type": "short_name", "weight": 1.0},
            {"text": "安徽凤凰滤清器", "alias_type": "full_name", "weight": 0.9},
        ],
        "historical_tickers": [{
            "value": "832000", "market": "BJ", "source": "cninfo_stock_list|em_f10",
            "valid_from": "", "valid_to": "", "weight": 0.85,
        }],
    }


def test_market_code_variants_are_bidirectional_and_memory_only():
    assert set(expand_alias_keys("920000", "BJ")) == {"920000", "bj920000", "920000.bj"}
    assert set(expand_alias_keys("BJ832000")) == {"832000", "bj832000", "832000.bj"}
    assert set(expand_alias_keys("600030.SH")) == {"600030", "sh600030", "600030.sh"}
    assert expand_alias_keys("SOL") == ["sol"]


def test_phoenix_record_collapses_to_current_names_and_one_historical_ticker(tmp_path):
    record = EntityRecord.from_dict(phoenix_payload())
    assert record.ticker == "920000" and record.market == "BJ"
    assert {(item.text, item.alias_type) for item in record.aliases} == {
        ("ANHUI PHOENIX FILTER CO., LTD.", "en_name"),
        ("安徽凤凰滤清器", "full_name"),
        ("安徽凤凰", "short_name"),
    }
    assert len(record.aliases) == 3
    assert len(record.historical_tickers) == 1
    history = record.historical_tickers[0]
    assert (history.value, history.market, history.valid_to) == ("832000", "BJ", "")
    # 清理是幂等的，不会因读写多次再次派生物理别名。
    assert EntityRecord.from_dict(record.to_dict()).to_dict() == record.to_dict()

    service = EntityLibService(tmp_path / "phoenix.db")
    service.storage.bulk_upsert([record])
    service.reload_index()
    for query in ("920000", "BJ920000", "920000.BJ"):
        hit = service.search_topk(query)[0]
        assert hit["eid"] == record.eid and hit["matched_alias_type"] == "ticker"
    for query in ("832000", "BJ832000", "832000.BJ"):
        hit = service.search_topk(query)[0]
        assert hit["eid"] == record.eid and hit["matched_alias_type"] == "historical_ticker"
        assert service.list(keyword=query)[0] == 1


def test_explicit_historical_alias_migrates_without_inventing_dates():
    payload = phoenix_payload()
    payload["historical_tickers"] = []
    record = EntityRecord.from_dict(payload)
    assert len(record.historical_tickers) == 1
    assert record.historical_tickers[0].value == "832000"
    assert record.historical_tickers[0].valid_to == ""
    assert all(alias.alias_type != "historical_ticker" for alias in record.aliases)


def test_cross_board_history_is_not_cloned_into_current_market():
    record = EntityRecord.from_dict({
        "eid": "LC:SH:TEST", "canonical": "跨板测试", "primary_type": "organization",
        "sub_type": "listed_company", "market": "SH", "ticker": "688000",
        "aliases": [{"text": "832317", "alias_type": "historical_ticker", "weight": 0.85}],
        "historical_tickers": [{"value": "BJ832317", "market": "BJ", "weight": 0.85}],
    })
    assert [(item.value, item.market) for item in record.historical_tickers] == [("832317", "BJ")]


def test_plain_numeric_name_and_unknown_code_are_not_guessed_into_history():
    payload = phoenix_payload()
    payload["aliases"] = [
        {"text": "123456", "alias_type": "short_name", "weight": 0.9},
        {"text": "OTHER", "alias_type": "ticker", "weight": 0.9},
    ]
    record = EntityRecord.from_dict(payload)
    assert [(alias.text, alias.alias_type) for alias in record.aliases] == [
        ("123456", "short_name"), ("OTHER", "ticker")]
    assert len(record.historical_tickers) == 1


def test_external_parallel_and_main_fields_remove_only_matching_aliases():
    record = EntityRecord.from_dict({
        "eid": "LC:US:TEST", "canonical": "Example Corp", "primary_type": "organization",
        "sub_type": "listed_company", "market": "US", "ticker": "EX",
        "aliases": [
            {"text": "EX", "alias_type": "ticker", "weight": 0.98},
            {"text": "EX.ADR", "alias_type": "parallel_ticker", "weight": 0.95},
            {"text": "0000012345", "alias_type": "external_id", "weight": 0.85},
        ],
        "parallel_tickers": [{"value": "EX.ADR", "market": "US", "ticker_role": "secondary_ticker"}],
        "external_ids": {"cik": "0000012345"},
    })
    assert record.aliases == []
    assert len(record.parallel_tickers) == 1
    assert record.external_ids["cik"] == "0000012345"
    from entity_library.engine import EntityLinkEngine, MemoryIndexSnapshot
    engine = EntityLinkEngine(MemoryIndexSnapshot.build_from_records([record]))
    assert engine.search_topk("0000012345")[0].matched_alias_type == "external_id"
    assert engine.search_topk("EX.ADR")[0].matched_alias_type == "parallel_ticker"


def test_single_character_main_ticker_keeps_explicit_alias_exception():
    record = EntityRecord.from_dict({
        "eid": "LC:US:A", "canonical": "Agilent Technologies", "primary_type": "organization",
        "sub_type": "listed_company", "market": "US", "ticker": "A",
        "aliases": [{"text": "A", "alias_type": "ticker", "weight": 0.98}],
    })
    assert len(record.aliases) == 1
    from entity_library.engine import EntityLinkEngine, MemoryIndexSnapshot
    engine = EntityLinkEngine(MemoryIndexSnapshot.build_from_records([record]))
    assert engine.search_topk("A")[0].eid == "LC:US:A"


def test_add_alias_api_recovers_clean_record_and_rejects_derived_duplicate(tmp_path):
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from entity_library.api import create_app

    with TestClient(create_app(str(tmp_path / "guard.db"))) as client:
        assert client.post("/entities", json=phoenix_payload()).status_code == 200
        assert len(client.get("/entities/LC:BJ:920000").json()["aliases"]) == 3
        duplicate = client.post("/entities/LC:BJ:920000/aliases", json={
            "text": "BJ920000", "alias_type": "ticker", "weight": 0.98})
        assert duplicate.status_code == 422
        added = client.post("/entities/LC:BJ:920000/aliases", json={
            "text": "凤凰过滤器", "alias_type": "short_name", "weight": 0.9})
        assert added.status_code == 200
        assert len(added.json()["aliases"]) == 4
