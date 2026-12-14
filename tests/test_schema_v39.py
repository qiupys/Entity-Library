# -*- coding: utf-8 -*-
"""V3.9 结构化历史/并行属性、严格迁移与 NER 协议验收。"""
from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

import pytest

from entity_library.legacy_import import (_code_fields, _former_items,
                                         load_legacy_release, write_dry_run_report)
from entity_library.migrate_clean import clean_and_migrate_db
from entity_library.models import (AliasItem, EntityRecord, FormerNameItem,
                                   HistoricalTickerItem, ParallelTickerItem)
from entity_library.service import EntityLibService
from entity_library.storage import EntitySQLiteStorage, strict_atomic_build


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def make_release(tmp_path):
    root = tmp_path / "legacy"
    for sub in ("releases/publish/data", "releases/publish/index", "releases/logical"):
        (root / sub).mkdir(parents=True)
    specs = {
        "a_share": ("listed_company.a_share.jsonl", "listed_company_a_share.jsonl", [
            {"eid": "LC:SH:603033", "status": "active", "markets": ["SH"], "record_hash": "a1",
             "_src": {"default": "source", "cninfo": ["codes"]},
             "classification": {"industry": "example"},
             "codes": [{"namespace": "SH", "primary": True, "value": "603033"}],
             "names": {"short_name": "三维股份", "full_name": "三维股份公司"}},
            {"eid": "LC:BJ:920834", "status": "delisted", "markets": ["BJ"], "record_hash": "a2",
             "codes": [{"namespace": "BJ", "primary": True, "value": "920834"},
                       {"namespace": "BJ", "primary": False, "value": "832000",
                        "note": "历史/切换前代码，切换日期未获权威来源，不臆造"}],
             "names": {"short_name": "三维装备", "full_name": "三维装备公司",
                       "former_names": [{"value": "三维股份", "source": "EM_F10"},
                                        {"value": "三维股份", "source": "CNINFO"}]}}]),
        "hk": ("listed_company.hk.jsonl", "listed_company.hk.jsonl", [
            {"eid": "LC:HK:00001", "status": "active", "markets": ["HK"], "record_hash": "h1",
             "codes": [{"namespace": "HK", "primary": True, "value": "00001"},
                       {"namespace": "HK", "primary": False, "value": "80001",
                        "note": "人民币柜台/同主体并行代码，非当前主代码"}],
             "names": {"short_name": "长和", "full_name": "长江和记实业有限公司"}}]),
        "us": ("listed_company.us.jsonl", "listed_company.us.jsonl", [
            {"eid": "LC:US_CIK:0000001750", "status": "active", "markets": ["US"], "record_hash": "u1",
             "identifiers": {"cik": "0000001750"},
             "codes": [{"namespace": "US_TICKER", "primary": True, "value": "AIR"},
                       {"namespace": "US_CIK", "primary": False, "value": "0000001750",
                        "note": "SEC EDGAR CIK（稳定主键）"},
                       {"namespace": "US_TICKER", "primary": False, "value": "AIR.ADR",
                        "note": "SEC 登记的其他 ticker/ADR"}],
             "names": {"canonical_en": "AAR CORP", "full_name_en": "AAR CORP"}}]),
        "edu": ("academic_institution.jsonl", "academic_institution.jsonl", [
            {"eid": "AI:MOE:1", "status": "active", "subtype": "university", "record_hash": "e1",
             "attributes": {"moe_code": "1"}, "names": {"full_name": "测试大学"}}]),
        "gov": ("government_agency.jsonl", "government_agency.jsonl", [
            {"eid": "GA:GOV:shanghai", "status": "active", "subtype": "provincial", "record_hash": "g1",
             "names": {"full_name": "上海市", "short_name": "上海"}}]),
    }
    manifest_files = {}
    for source, (pub_name, logical_name, records) in specs.items():
        pub_path = root / "releases/publish/data" / pub_name
        logical_path = root / "releases/logical" / logical_name
        for path, rows in [(pub_path, records),
                           (logical_path, [dict(row, _prov={"ignored": True}) for row in records])]:
            path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
        manifest_files[f"data/{pub_name}"] = {"sha256": sha(pub_path)}
        alias_path = root / "releases/publish/index" / f"alias.norm.{source}.tsv"
        with alias_path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, delimiter="\t", fieldnames=[
                "norm_key", "eid", "value", "kind", "confidence", "hard_filter",
                "markets", "note", "source", "registry"])
            writer.writeheader()
            for row in records:
                names = row["names"]
                value = names.get("short_name") or names.get("canonical_en") or names.get("full_name")
                writer.writerow({"norm_key": value.lower(), "eid": row["eid"], "value": value,
                                 "kind": "official_short", "confidence": 1.0, "hard_filter": "Y",
                                 "markets": "", "note": "", "source": "names", "registry": "primary"})
                if row["eid"] == "LC:BJ:920834":
                    # 同一检索键由不同 registry 重复登记，证据应合并而不是重复实体。
                    writer.writerow({"norm_key": "三维股份", "eid": row["eid"], "value": "三维股份",
                                     "kind": "historical", "confidence": 0.9, "hard_filter": "N",
                                     "markets": "BJ", "note": "", "source": "CNINFO", "registry": "primary"})
                    writer.writerow({"norm_key": "三维股份", "eid": row["eid"], "value": "三维股份",
                                     "kind": "historical", "confidence": 0.9, "hard_filter": "N",
                                     "markets": "BJ", "note": "", "source": "CNINFO", "registry": "st_prefixed"})
                    writer.writerow({"norm_key": "bj832000", "eid": row["eid"], "value": "BJ832000",
                                     "kind": "code", "confidence": 1.0, "hard_filter": "Y",
                                     "markets": "BJ", "note": "", "source": "derived", "registry": "primary"})
        manifest_files[f"index/alias.norm.{source}.tsv"] = {"sha256": sha(alias_path)}
    (root / "releases/publish/MANIFEST.json").write_text(json.dumps({
        "build_id": "test-build", "as_of": "2026-11-10", "files": manifest_files,
        "record_count": 6}), encoding="utf-8")
    (root / "releases/publish/ci_gates.json").write_text(json.dumps({"verdict": "PASS"}), encoding="utf-8")
    return root


def test_structured_fields_survive_storage_and_keep_distinct_match_types(tmp_path):
    record = EntityRecord.from_dict({
        "eid": "LC:TEST:1", "canonical": "测试证券", "primary_type": "organization",
        "sub_type": "listed_company", "market": "HK", "ticker": "00001", "status": 1,
        "aliases": [{"text": "测试证券", "alias_type": "canonical", "weight": 1.0}],
        "former_names": [{"value": "旧名", "source": "OFFICIAL"}],
        "historical_tickers": [{"value": "10001", "market": "HK"}],
        "parallel_tickers": [{"value": "80001", "market": "HK", "ticker_role": "rmb_counter"}],
        "external_ids": {"cik": "0000001750"},
        "extra": {"listing_status": "delisted", "source_status": "delisted"},
    })
    service = EntityLibService(tmp_path / "records.db")
    service.upsert(record.to_dict())
    assert service.get(record.eid) == record.to_dict()
    expected = [("旧名", "former_name", 0.82), ("10001", "historical_ticker", 0.85),
                ("80001", "parallel_ticker", 0.95), ("00001", "ticker", 0.98)]
    for text, matched_type, weight in expected:
        hit = service.link_single_type(text, "organization")[0]
        assert hit["matched_alias_type"] == matched_type
        assert hit["score"] == round(weight * 0.85 + record.popularity * 0.15, 4)
        assert hit["extra"]["listing_status"] == "delisted"


def test_cross_board_history_uses_its_own_code_namespace():
    history, _, _ = _code_fields("a_share", {
        "eid": "LC:SH:688287", "_src": {"default": "CNINFO"},
        "codes": [{"namespace": "BJ", "primary": False, "value": "832317",
                   "note": "历史/切换前代码，切换日期未获权威来源，不臆造"}],
    }, "SH", "688287")
    assert history[0].value == "832317" and history[0].market == "BJ"
    with pytest.raises(ValueError, match="语义未知"):
        _code_fields("a_share", {
            "eid": "X", "codes": [{"namespace": "HK", "primary": False,
                                   "value": "00001", "note": "不明"}],
        }, "SH", "688287")


def test_legacy_schema_migration_is_additive_and_preserves_rows(tmp_path):
    old_db = tmp_path / "legacy-schema.db"
    with sqlite3.connect(old_db) as conn:
        conn.executescript("""
            CREATE TABLE entities (
                eid TEXT PRIMARY KEY, canonical TEXT NOT NULL,
                primary_type TEXT NOT NULL, sub_type TEXT NOT NULL,
                market TEXT DEFAULT '', ticker TEXT DEFAULT '',
                popularity REAL DEFAULT 0.5, status INTEGER DEFAULT 1,
                hints_json TEXT DEFAULT '{}', extra_json TEXT DEFAULT '{}',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE entity_aliases (
                id INTEGER PRIMARY KEY AUTOINCREMENT, eid TEXT,
                alias_text TEXT, norm_text TEXT, alias_type TEXT, weight REAL,
                UNIQUE(eid, alias_text)
            );
            INSERT INTO entities(eid,canonical,primary_type,sub_type)
                VALUES ('OLD','旧记录','concept','tech_paradigm');
        """)
    EntitySQLiteStorage(old_db)
    with sqlite3.connect(old_db) as conn:
        assert {row[1] for row in conn.execute("PRAGMA table_info(entities)")} >= {
            "former_names_json", "historical_tickers_json", "parallel_tickers_json",
            "external_ids_json", "cluster_id"}
        assert "source" in {row[1] for row in conn.execute("PRAGMA table_info(entity_aliases)")}
    record = EntityLibService(old_db).get("OLD")
    assert record["canonical"] == "旧记录"
    assert record["former_names"] == [] and record["external_ids"] == {}


def test_legacy_release_strict_mapping_and_atomic_readback(make_release, tmp_path):
    records, audit = load_legacy_release(make_release)
    assert len(records) == 6
    by_eid = {r.eid: r for r in records}
    listed = by_eid["LC:BJ:920834"]
    assert listed.status == 1 and listed.extra["listing_status"] == "delisted"
    assert [(x.value, x.source) for x in listed.former_names] == [("三维股份", "CNINFO|EM_F10")]
    assert [x.value for x in listed.historical_tickers] == ["832000"]
    assert [x.value for x in by_eid["LC:HK:00001"].parallel_tickers] == ["80001"]
    assert by_eid["LC:HK:00001"].parallel_tickers[0].ticker_role == "rmb_counter"
    assert by_eid["LC:US_CIK:0000001750"].external_ids["cik"] == "0000001750"
    assert by_eid["AI:MOE:1"].sub_type == "academic_institution"
    assert by_eid["AI:MOE:1"].canonical == "测试大学"
    assert by_eid["LC:BJ:920834"].canonical == "三维装备公司"
    assert any(alias.text == "三维装备" and alias.alias_type == "short_name"
               for alias in by_eid["LC:BJ:920834"].aliases)
    assert by_eid["GA:GOV:shanghai"].canonical == "上海市"
    assert by_eid["GA:GOV:shanghai"].primary_type == "address"
    assert audit["secondary_codes"]["us:cik"] == 1
    assert not any(r.cluster_id for r in records)

    report = write_dry_run_report(records, audit, tmp_path / "report.json")
    assert report["record_count"] == 6
    assert any(p["query"] == "三维股份" for p in report["query_probes"])
    db = tmp_path / "data/entity_lib.db"
    assert strict_atomic_build(records, db) == 6
    service = EntityLibService(db)
    assert service.get("LC:BJ:920834")["former_names"][0]["source"] == "CNINFO|EM_F10"
    hits = service.search_topk("三维股份", top_k=5)
    assert [x["eid"] for x in hits] == ["LC:SH:603033", "LC:BJ:920834"]
    assert hits[1]["matched_alias_type"] == "former_name"
    assert hits[0]["score"] - hits[1]["score"] < 0.16
    with pytest.raises(FileExistsError, match="backup_path"):
        strict_atomic_build(records, db)
    assert service.get("LC:SH:603033") is not None


def test_strict_rejects_bad_source_and_failed_transaction(make_release, tmp_path):
    bad = make_release / "releases/publish/data/academic_institution.jsonl"
    bad.write_text(bad.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="SHA256"):
        load_legacy_release(make_release)
    with pytest.raises(ValueError):
        strict_atomic_build([], tmp_path / "empty.db")
    target = tmp_path / "existing.db"
    target.write_text("original", encoding="utf-8")
    with pytest.raises(FileExistsError):
        strict_atomic_build([EntityRecord("X", "X", "concept", "tech_paradigm")], target)
    assert target.read_text(encoding="utf-8") == "original"


def test_ner_preserves_conflicts_and_listing_status(tmp_path):
    root = Path("/Users/pengyu/Desktop/query_process")
    if not (root / "qp/ner/parser.py").is_file():
        pytest.skip("独立 query_process 未安装")
    sys.path.insert(0, str(root))
    parser = pytest.importorskip("qp.ner.parser").NERParser
    service = EntityLibService(tmp_path / "ner.db")
    current = EntityRecord("LC:SH:603033", "三维股份", "organization", "listed_company",
                           market="SH", ticker="603033", popularity=0.5)
    former = EntityRecord.from_dict({
        "eid": "LC:BJ:920834", "canonical": "三维装备", "primary_type": "organization",
        "sub_type": "listed_company", "market": "BJ", "ticker": "920834", "popularity": 0.5,
        "former_names": [{"value": "三维股份"}],
        "extra": {"listing_status": "delisted"},
    })
    service.storage.bulk_upsert([current, former])
    service.reload_index()
    result = parser(linker=service).parse([{"text": "三维股份", "type": "organization"}], "三维股份")
    item = result["organization"][0]
    assert item["eid"] == "LC:SH:603033"
    assert item["is_ambiguous"] is True
    assert [(c["eid"], c.get("matched_alias_type")) for c in item["candidates"]] == [
        ("LC:SH:603033", "canonical"), ("LC:BJ:920834", "former_name")]
    assert item["candidates"][1]["listing_status"] == "delisted"
    assert item["candidates"][1]["former_names"][0]["value"] == "三维股份"


def test_invalid_time_is_quarantined_not_rewritten_or_dropped():
    raw = {
        "eid": "LC:US_CIK:0000003570", "names": {"former_names": [
            {"value": "VALID NAME", "source": "SEC", "valid_from": "2018-06-04T00:00:00.000Z",
             "valid_to": "2019-03-28T00:00:00.000Z"},
            {"value": "BEXY COMMUNICATIONS INC", "source": "SEC",
             "valid_from": "1996-07-15T04:00:00.000Z", "valid_to": "1996-06-13T04:00:00.000Z"},
        ]},
    }
    issues = []
    values = list(_former_items(raw, "test", issues))
    assert values[0][2] == "2018-06-04T00:00:00.000Z"
    assert values[1] == ("BEXY COMMUNICATIONS INC", "SEC", "", "")
    assert len(issues) == 1
    assert issues[0]["evidence"]["valid_from"] == "1996-07-15T04:00:00.000Z"
    assert issues[0]["evidence"]["valid_to"] == "1996-06-13T04:00:00.000Z"
    with pytest.raises(ValueError, match="起点晚于终点"):
        list(_former_items(raw, "test"))


def test_offline_dedup_preserves_first_class_evidence(tmp_path):
    source, target, report = (tmp_path / "old.db", tmp_path / "new.db", tmp_path / "merge.json")
    service = EntityLibService(source)
    master = EntityRecord.from_dict({
        "eid": "LC:HK:00001", "canonical": "长和", "primary_type": "organization",
        "sub_type": "listed_company", "market": "HK", "ticker": "00001", "popularity": 0.9,
        "cluster_id": "CLU_VERIFIED", "external_ids": {"cik": "1"},
        "former_names": [{"value": "旧称", "source": "CNINFO"}],
        "extra": {"listing_status": "delisted"},
    })
    duplicate = EntityRecord.from_dict({
        "eid": "TMP_HK_1", "canonical": "长和实业", "primary_type": "organization",
        "sub_type": "listed_company", "market": "HK", "ticker": "00001", "popularity": 0.5,
        "cluster_id": "CLU_VERIFIED", "external_ids": {"lei": "L1"},
        "former_names": [{"value": "旧称", "source": "HKEX"}],
        "historical_tickers": [{"value": "10001", "market": "HK"}],
        "parallel_tickers": [{"value": "80001", "market": "HK", "ticker_role": "rmb_counter"}],
        "extra": {"evidence_review_required": [{"eid": "TMP_HK_1", "reason": "review"}]},
    })
    service.storage.bulk_upsert([master, duplicate])
    assert clean_and_migrate_db(source, target, report) == {
        "original_count": 2, "cleaned_count": 1, "merged_count": 1}
    migrated = EntityLibService(target)
    record = migrated.get("TMP_HK_1")
    assert record["eid"] == "LC:HK:00001"
    assert record["former_names"][0]["source"] == "CNINFO|HKEX"
    assert record["external_ids"] == {"cik": "1", "lei": "L1"}
    assert record["cluster_id"] == "CLU_VERIFIED"
    assert migrated.link_single_type("10001", "organization")[0]["matched_alias_type"] == "historical_ticker"
    assert migrated.link_single_type("80001", "organization")[0]["matched_alias_type"] == "parallel_ticker"
    assert record["extra"]["evidence_review_required"][0]["eid"] == "TMP_HK_1"
