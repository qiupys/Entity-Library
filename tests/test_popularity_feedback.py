# -*- coding: utf-8 -*-
"""动态热度、并发刷盘、反馈 API 与打标 query 幂等贡献。"""
from __future__ import annotations

import json
import sqlite3
import threading

import pytest

from entity_library.models import EntityRecord
from entity_library.offline_query_import import (analyze_query_files, apply_offline_analysis,
    reset_neutral_for_cold_start)
from entity_library.popularity_tracker import PopularityTracker
from entity_library.service import EntityLibService


def make_service(tmp_path):
    service = EntityLibService(tmp_path / "feedback.db")
    service.upsert({"eid": "CRYPTO_BTC", "canonical": "Bitcoin", "primary_type": "crypto",
                    "sub_type": "coin_token", "ticker": "BTC", "popularity": 0.5,
                    "base_popularity": 0.5})
    return service


def test_base_prior_is_not_backfilled_by_value_equality(tmp_path):
    service = make_service(tmp_path)
    with sqlite3.connect(service.storage.db_path) as conn:
        assert conn.execute("SELECT base_popularity FROM entities WHERE eid='CRYPTO_BTC'").fetchone()[0] == 0.5
        db_type = next(row[2] for row in conn.execute("PRAGMA table_info(entities)")
                       if row[1] == "base_popularity")
        assert db_type.upper() == "REAL"


def test_flush_uses_bayesian_ctr_and_preserves_static_prior(tmp_path):
    service = make_service(tmp_path)
    tracker = PopularityTracker(service, flush_threshold=1000)
    tracker.record_impression("CRYPTO_BTC", 20)
    tracker.record_click("CRYPTO_BTC", 10)
    assert tracker.status()["pending_events"] == 30
    assert tracker.flush_and_recompute() == 1
    record = service.get("CRYPTO_BTC")
    assert record["base_popularity"] == 0.5
    assert record["popularity"] == pytest.approx(0.5844, abs=0.0001)
    hit = service.search_topk("BTC")[0]
    assert hit["base_popularity"] == 0.5 and hit["popularity"] == record["popularity"]
    status = tracker.status()
    assert status["online_impressions"] == 20 and status["online_clicks"] == 10
    with pytest.raises(ValueError):
        tracker.record_click("CRYPTO_BTC", 0)


def test_failed_flush_restores_every_event_without_double_counting(tmp_path, monkeypatch):
    service = make_service(tmp_path)
    tracker = PopularityTracker(service)
    tracker.record_impression("CRYPTO_BTC", 7)
    tracker.record_click("CRYPTO_BTC", 2)
    monkeypatch.setattr(tracker, "_resolve_buffer", lambda _: (_ for _ in ()).throw(RuntimeError("forced")))
    with pytest.raises(RuntimeError, match="forced"):
        tracker.flush_and_recompute()
    assert tracker.status()["pending_events"] == 9
    monkeypatch.undo()
    assert tracker.flush_and_recompute() == 1
    status = tracker.status()
    assert status["online_impressions"] == 7 and status["online_clicks"] == 2
    assert tracker.flush_and_recompute() == 0
    assert tracker.status()["online_impressions"] == 7


def test_concurrent_producers_and_daily_decay_are_consistent(tmp_path):
    service = make_service(tmp_path)
    tracker = PopularityTracker(service, flush_threshold=1)
    threads = [threading.Thread(target=lambda: [tracker.record_impression("CRYPTO_BTC")
                                                for _ in range(100)]) for _ in range(20)]
    for thread in threads: thread.start()
    for thread in threads: thread.join()
    # 阈值只置位，不会在每条生产线程中同步重建索引。
    assert service.storage.get_by_eid("CRYPTO_BTC").popularity == 0.5
    tracker.flush_and_recompute()
    assert tracker.status()["online_impressions"] == 2000
    with sqlite3.connect(service.storage.db_path) as conn:
        conn.execute("UPDATE entity_stats SET offline_impressions=100,offline_clicks=50")
    before = service.get("CRYPTO_BTC")
    assert tracker.apply_daily_decay() == 1
    with sqlite3.connect(service.storage.db_path) as conn:
        row = conn.execute("SELECT impressions,offline_impressions,offline_clicks FROM entity_stats").fetchone()
    assert row == pytest.approx((1900.0, 95.0, 47.5))
    after = service.get("CRYPTO_BTC")
    assert after["base_popularity"] == before["base_popularity"] == 0.5
    assert after["popularity"] != before["popularity"]


def test_feedback_redirects_and_background_close_flush(tmp_path):
    service = make_service(tmp_path)
    tracker = PopularityTracker(service, background=True, flush_threshold=1,
                                flush_interval_seconds=60)
    tracker.record_impression("CRYPTO_BTC", 3)
    tracker.close()
    assert tracker.status()["online_impressions"] == 3


def test_api_feedback_validates_counts_and_unknown_entities(tmp_path):
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from entity_library.api import create_app

    db = tmp_path / "api-feedback.db"
    service = make_service(tmp_path)
    # make_service 创建于同目录固定 feedback.db；API 复用该库暴露确定性统计。
    with TestClient(create_app(str(service.storage.db_path))) as client:
        assert client.get("/link", params={"text": "Bitcoin"}).status_code == 200
        accepted = client.post("/feedback", json={"eid": "CRYPTO_BTC", "event_type": "click"})
        assert accepted.status_code == 202
        assert client.post("/feedback", json={"eid": "UNKNOWN"}).status_code == 404
        assert client.post("/feedback", json={"eid": "CRYPTO_BTC", "count": 1001}).status_code == 422
        assert client.get("/feedback/status").json()["pending_events"] == 2
        assert client.post("/feedback/flush").json()["updated"] == 1
        status = client.get("/feedback/status").json()
        assert status["online_impressions"] == 1 and status["online_clicks"] == 1


def test_company_name_cannot_impersonate_index_cross_type(tmp_path):
    service = make_service(tmp_path)
    service.storage.bulk_upsert([
        EntityRecord.from_dict({"eid": "LC:US:NDAQ", "canonical": "Nasdaq, Inc.",
            "primary_type": "organization", "sub_type": "listed_company",
            "ticker": "NDAQ", "market": "US",
            "aliases": [{"text": "NASDAQ", "alias_type": "en_name", "weight": 0.96}]}),
        EntityRecord.from_dict({"eid": "LC:US:NVDA", "canonical": "NVIDIA CORP",
            "primary_type": "organization", "sub_type": "listed_company",
            "ticker": "NVDA", "market": "US"}),
    ])
    service.reload_index()
    source = tmp_path / "cross-type.jsonl"
    rows = [{"query": text, "md5": text, "label": {"entities": [{"text": text, "type": "instrument"}]}}
            for text in ("NASDAQ", "NVDA")]
    source.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    analysis = analyze_query_files(service, [source])
    assert analysis["contributions"] == {"LC:US:NVDA": [1, 1]}
    assert analysis["resolution_distribution"]["rejected_type_mismatch"] == 1


def test_labeled_query_resolution_and_offline_batch_idempotence(tmp_path):
    service = make_service(tmp_path)
    service.storage.bulk_upsert([
        EntityRecord.from_dict({"eid": "CON_AI", "canonical": "人工智能",
            "primary_type": "concept", "sub_type": "tech_paradigm",
            "aliases": [{"text": "AI", "alias_type": "en_name", "weight": 0.99}]}),
        EntityRecord.from_dict({"eid": "LC:US:AI", "canonical": "C3.ai, Inc.",
            "primary_type": "organization", "sub_type": "listed_company",
            "ticker": "AI", "market": "US"}),
        EntityRecord.from_dict({"eid": "ORG:A", "canonical": "同名甲",
            "primary_type": "organization", "sub_type": "listed_company",
            "aliases": [{"text": "同名", "alias_type": "short_name"}]}),
        EntityRecord.from_dict({"eid": "ORG:B", "canonical": "同名乙",
            "primary_type": "organization", "sub_type": "listed_company",
            "aliases": [{"text": "同名", "alias_type": "short_name"}]}),
        EntityRecord.from_dict({"eid": "LC:US:ST", "canonical": "Sensata Technologies",
            "primary_type": "organization", "sub_type": "listed_company",
            "ticker": "ST", "market": "US"}),
    ])
    service.reload_index()
    rows = [
        {"query": "Bitcoin 与 AI", "md5": "q1", "label": {"entities": [
            {"text": "Bitcoin", "type": "instrument"}, {"text": "Bitcoin", "type": "instrument"},
            {"text": "AI", "type": "concept"}]}},
        {"query": "同名股", "md5": "q2", "label": {"entities": [{"text": "同名", "type": "organization"}]}},
        {"query": "新指标", "md5": "q3", "label": {"entities": [{"text": "新指标", "type": "metric"}]}},
        {"query": "剔除ST股票", "md5": "q4", "label": {"entities": [{"text": "ST", "type": "concept"}]}},
    ]
    source = tmp_path / "labeled.jsonl"
    source.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    analysis = analyze_query_files(service, [source])
    assert analysis["query_rows"] == 4 and analysis["resolved_mentions"] == 2
    assert analysis["queries_fully_resolved"] == 1
    assert analysis["queries_partially_resolved"] == 0
    assert analysis["queries_with_no_resolved_entity"] == 3
    assert analysis["database_active_entities"] == 6
    assert analysis["resolution_distribution"]["rejected_type_mismatch"] == 1
    assert analysis["resolution_distribution"]["resolved_type_mismatch"] == 2  # Bitcoin 重复 mention 各审计一次
    assert analysis["resolution_distribution"]["resolved_type_disambiguated"] == 1
    assert analysis["contributions"] == {"CRYPTO_BTC": [1, 1], "CON_AI": [1, 1]}
    tracker = PopularityTracker(service)
    first = apply_offline_analysis(tracker, analysis, "test:labeled:v1")
    second = apply_offline_analysis(tracker, analysis, "test:labeled:v1")
    assert first["offline_impressions"] == second["offline_impressions"] == 2
    status = tracker.status()
    assert status["offline_impressions"] == status["offline_clicks"] == 2
    assert status["online_impressions"] == status["online_clicks"] == 0
    assert service.get("CON_AI")["base_popularity"] == 0.5


def test_neutral_cold_start_rebuilds_only_existing_eids(tmp_path):
    service = make_service(tmp_path)
    service.upsert({"eid": "MET:ZERO", "canonical": "零覆盖指标",
                    "primary_type": "metric", "sub_type": "financial_metric",
                    "popularity": 0.91})
    source = tmp_path / "cold.jsonl"
    source.write_text(json.dumps({"query": "Bitcoin", "md5": "q1", "label": {
        "entities": [{"text": "Bitcoin", "type": "instrument"}]}}) + "\n", encoding="utf-8")
    analysis = analyze_query_files(service, [source])
    tracker = PopularityTracker(service)
    apply_offline_analysis(tracker, analysis, "test:cold:v1")
    original_eids = {record.eid for record in service.storage.iter_all_active()}
    reset = reset_neutral_for_cold_start(tracker)
    assert reset["entities_reset"] == 2
    assert {record.eid for record in service.storage.iter_all_active()} == original_eids
    assert all(record.popularity == record.base_popularity == 0.5
               for record in service.storage.iter_all_active())
    with sqlite3.connect(service.storage.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM entity_stats").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM entity_query_batches").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM entity_offline_contributions").fetchone()[0] == 0
    apply_offline_analysis(tracker, analysis, "test:cold:v1")
    assert service.get("CRYPTO_BTC")["popularity"] > 0
    assert service.get("MET:ZERO")["popularity"] == 0.5
    assert {record.eid for record in service.storage.iter_all_active()} == original_eids
    assert tracker.status()["online_impressions"] == tracker.status()["online_clicks"] == 0


def test_neutral_cold_start_refuses_pending_or_persisted_online_feedback(tmp_path):
    service = make_service(tmp_path)
    tracker = PopularityTracker(service)
    tracker.record_click("CRYPTO_BTC")
    from entity_library.offline_query_import import OfflineQueryError
    with pytest.raises(OfflineQueryError, match="待刷"):
        reset_neutral_for_cold_start(tracker)
    tracker.flush_and_recompute()
    with pytest.raises(OfflineQueryError, match="线上曝光或点击非零"):
        reset_neutral_for_cold_start(tracker)
    assert tracker.status()["online_clicks"] == 1
