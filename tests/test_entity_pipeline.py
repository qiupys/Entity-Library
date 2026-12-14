# -*- coding: utf-8 -*-
"""实体清洗、Ollama 契约、类型级联与 NER 只读桥接的端到端验收。"""
from __future__ import annotations

import os
import re
import sqlite3
import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")

from entity_library.cluster_dedup import HybridEntityClusterer, Qwen08BJudge  # noqa: E402
from entity_library.constants import SUB_TYPE_TAXONOMY, validate_sub_type  # noqa: E402
from entity_library.migrate_clean import clean_and_migrate_db, score_master_priority  # noqa: E402
from entity_library.models import AliasItem, EntityRecord  # noqa: E402
from entity_library.ollama import OllamaClient, OllamaEntityJudge, OllamaError  # noqa: E402
from entity_library.service import EntityLibService  # noqa: E402


class MockEmbedder:
    """高相似同义词与易混淆异义词共用测试向量空间。"""
    def encode(self, texts):
        vectors = []
        for text in texts:
            if "人工智能" in text or "AI技术" in text:
                vectors.append([0.98, 0.15, 0.0])
            elif "中信证券" in text:
                vectors.append([0.10, 0.90, 0.40])
            elif "中信银行" in text:
                vectors.append([0.12, 0.89, 0.42])
            else:
                vectors.append([0.0, 0.0, 1.0])
        return np.array(vectors, dtype=np.float32)


def generate_yes_only_for_ai(prompt: str) -> str:
    return "YES" if "人工智能" in prompt and "AI技术" in prompt else "NO"


def rec(eid: str, name: str, kind: str = "concept", sub: str = "tech_paradigm",
        market: str = "", ticker: str = "", popularity: float = 0.9,
        aliases: list[AliasItem] | None = None) -> EntityRecord:
    return EntityRecord(eid, name, kind, sub, market=market, ticker=ticker,
                        popularity=popularity,
                        aliases=aliases or [AliasItem(name, "canonical", 1.0)])


def test_taxonomy_is_complete_and_validated_at_model_boundary():
    assert len(SUB_TYPE_TAXONOMY) == 9  # 8 个主管理类别 + NER 兼容 others
    assert sum(len(values) for values in SUB_TYPE_TAXONOMY.values()) == 44
    assert validate_sub_type("organization", "broker_research") == "broker_research"
    assert validate_sub_type("organization", "unknown_sub_type") == "listed_company"
    with pytest.raises(ValueError):
        validate_sub_type("invalid_primary_type", "listed_company")
    assert rec("X", "测试", kind="organization", sub="unknown").sub_type == "listed_company"
    page = Path(__file__).parents[1].joinpath("entity_library/web/index.html").read_text(encoding="utf-8")
    assert re.search(r'<select[^>]+id="form-sub-type"', page)
    assert "onPrimaryTypeChange" in page and "subTypeTaxonomy" in page
    taxonomy_js = re.search(r"const subTypeTaxonomy = \{(.*?)\n      \};", page, re.S).group(1)
    for primary_type, options in SUB_TYPE_TAXONOMY.items():
        block = re.search(rf"{primary_type}: \[(.*?)\]", taxonomy_js, re.S).group(1)
        assert set(re.findall(r'value: "([^"]+)"', block)) == {value for value, _label in options}


def test_l1_merge_keeps_alias_index_and_does_not_mutate_inputs():
    master = rec("ORG_300750", "宁德时代", "organization", "listed_company", "SZ", "300750", 0.98)
    duplicate = rec("TMP_ORG_888", "宁德时代新能源", "organization", "listed_company", "SZ", "300750", 0.5,
                    [AliasItem("宁王", "slang", 0.92)])
    clusterer = HybridEntityClusterer()
    masters, redirects, logs = clusterer.deduplicate_bucket(
        [duplicate, master], priority_fn=score_master_priority)
    third = rec("TMP_ORG_999", "宁王", "organization", "listed_company", "", "", 0.4,
                [AliasItem("宁王", "slang", 0.95)])
    masters, redirects, _ = clusterer.deduplicate_bucket(
        masters + [third], priority_fn=score_master_priority)
    assert len(masters) == 1 and masters[0].eid == "ORG_300750"
    assert redirects["TMP_ORG_999"] == "ORG_300750"
    assert logs[0].stage == "L1_exact_ticker"
    assert {a.text for a in duplicate.aliases} == {"宁王"}


def test_explicit_ticker_conflict_blocks_same_name_cross_market_merge():
    us = rec("ORG_US", "Example Holdings", "organization", market="US", ticker="EXM")
    hk = rec("ORG_HK", "Example Holdings", "organization", market="HK", ticker="EXM")
    masters, redirects, _ = HybridEntityClusterer().deduplicate_bucket(
        [us, hk], priority_fn=score_master_priority)
    assert len(masters) == 2 and redirects == {}


def test_bge_candidate_requires_qwen_verdict_for_synonym_and_confusing_pair():
    ai = rec("CON_AI", "人工智能", popularity=0.95)
    duplicate = rec("TMP_AI", "AI技术", popularity=0.6,
                    aliases=[AliasItem("AI技术", "short_name", 0.95), AliasItem("AI", "en_name", 0.98)])
    clusterer = HybridEntityClusterer(MockEmbedder(), Qwen08BJudge(generate_yes_only_for_ai))
    masters, redirects, logs = clusterer.deduplicate_bucket(
        [duplicate, ai], priority_fn=score_master_priority)
    assert len(masters) == 1 and masters[0].eid == "CON_AI"
    assert {"人工智能", "AI技术", "AI"}.issubset({a.text for a in masters[0].aliases})
    assert redirects["TMP_AI"] == "CON_AI"
    assert logs[0].stage.startswith("L4_qwen_0.8b")

    sec = rec("ORG_SEC", "中信证券", "organization", "broker_research")
    bank = rec("ORG_BANK", "中信银行", "organization", "listed_company")
    masters, redirects, _ = clusterer.deduplicate_bucket(
        [sec, bank], priority_fn=score_master_priority)
    assert len(masters) == 2 and redirects == {}
    assert clusterer.last_stats["judge_calls"] >= 1


def test_without_judge_fuzzy_similarity_cannot_auto_merge():
    ai = rec("CON_AI", "人工智能", popularity=0.95)
    duplicate = rec("TMP_AI", "AI技术", popularity=0.6,
                    aliases=[AliasItem("AI技术", "short_name", 0.95), AliasItem("AI", "en_name", 0.98)])
    clusterer = HybridEntityClusterer(embedder=MockEmbedder())
    masters, redirects, _ = clusterer.deduplicate_bucket(
        [duplicate, ai], priority_fn=score_master_priority)
    assert len(masters) == 2 and redirects == {}


def test_invalid_judge_response_fails_closed_without_auto_merge():
    sec = rec("ORG_SEC", "中信证券", "organization", "broker_research")
    bank = rec("ORG_BANK", "中信银行", "organization", "listed_company")
    clusterer = HybridEntityClusterer(MockEmbedder(), Qwen08BJudge(lambda _prompt: "MAYBE"))
    with pytest.raises(ValueError, match="YES"):
        clusterer.judge_llm.is_same_entity(sec, bank)
    masters, redirects, _ = clusterer.deduplicate_bucket(
        [sec, bank], priority_fn=score_master_priority)
    assert len(masters) == 2 and redirects == {}
    assert clusterer.last_stats["judge_errors"] >= 1


def test_clean_migration_is_atomic_read_only_and_resolves_redirects(tmp_path):
    old_db, new_db, report = tmp_path / "old.db", tmp_path / "new.db", tmp_path / "report.json"
    old = EntityLibService(old_db)
    old.upsert(rec("ORG_300750", "宁德时代", "organization", "listed_company", "SZ", "300750", 0.98).to_dict())
    old.upsert(rec("TMP_ORG_888", "宁德时代新能源", "organization", "listed_company", "SZ", "300750", 0.5,
                   [AliasItem("宁王", "slang", 0.92)]).to_dict())
    stats = clean_and_migrate_db(old_db, new_db, report)
    assert stats == {"original_count": 2, "cleaned_count": 1, "merged_count": 1}
    assert old.get("TMP_ORG_888") is not None
    migrated = EntityLibService(new_db)
    assert migrated.link_single_type("宁王", "organization")[0]["eid"] == "ORG_300750"
    assert migrated.get("TMP_ORG_888")["eid"] == "ORG_300750"
    assert migrated.get("TMP_ORG_888")["redirected_from"] == "TMP_ORG_888"
    with sqlite3.connect(new_db) as conn:
        row = conn.execute("SELECT new_eid FROM eid_redirects WHERE old_eid='TMP_ORG_888'").fetchone()
        assert row[0] == "ORG_300750"
    with pytest.raises(FileExistsError):
        clean_and_migrate_db(old_db, new_db, report)


def test_failed_report_write_removes_only_new_target_and_preserves_source(tmp_path):
    source = tmp_path / "source.db"
    EntityLibService(source).upsert(rec("CON_AI", "人工智能").to_dict())
    target = tmp_path / "target.db"
    report_directory = tmp_path / "report-is-directory"
    report_directory.mkdir()
    with pytest.raises(IsADirectoryError):
        clean_and_migrate_db(source, target, report_directory)
    assert not target.exists()
    assert EntityLibService(source).get("CON_AI") is not None


def test_redirect_cycles_cannot_cause_infinite_lookup(tmp_path):
    service = EntityLibService(tmp_path / "cycle.db")
    with sqlite3.connect(service.storage.db_path) as conn:
        conn.executemany("INSERT INTO eid_redirects(old_eid,new_eid) VALUES (?,?)", [("A", "B"), ("B", "A")])
    with pytest.raises(ValueError, match="cycle"):
        service.get("A")


def test_ollama_adapters_validate_protocol_and_live_model_contract():
    client = OllamaClient()
    client._post = lambda _path, _payload: {"embeddings": [[1.0, 0.0], [0.5, 0.5]]}
    assert client.embed(["人工智能", "AI技术"]) == [[1.0, 0.0], [0.5, 0.5]]
    client._post = lambda _path, _payload: {"embeddings": [[1.0]]}
    with pytest.raises(OllamaError, match="数量"):
        client.embed(["A", "B"])
    client._post = lambda _path, _payload: {"embeddings": [[1.0, 0.0], [1.0]]}
    with pytest.raises(OllamaError, match="维度"):
        client.embed(["A", "B"])

    class FakeClient:
        def generate(self, _prompt):
            return "NO"
    judge = OllamaEntityJudge(client=FakeClient())
    assert judge.is_same_entity(rec("A", "中信证券", "organization"), rec("B", "中信银行", "organization")) is False
    if os.getenv("ENTITYLIB_OLLAMA_LIVE") != "1":
        pytest.skip("设置 ENTITYLIB_OLLAMA_LIVE=1 后执行真实 Ollama 裁判冒烟")
    live = OllamaEntityJudge()
    assert live.is_same_entity(rec("A", "中信证券", "organization"), rec("B", "中信银行", "organization")) is False
    assert live.is_same_entity(rec("A", "人工智能"), rec("B", "AI技术")) is True
    assert live.is_same_entity(rec("A", "宁德时代", "organization"),
                               rec("B", "宁德时代新能源科技股份有限公司", "organization")) is True


def test_ner_parser_readonly_bridge_cross_bucket_disambiguation(tmp_path):
    root = Path("/Users/pengyu/Desktop/query_process")
    if not root.joinpath("qp/ner/parser.py").is_file():
        pytest.skip("未安装独立 query_process 项目")
    sys.path.insert(0, str(root))
    codec = pytest.importorskip("qp.ner.codec")
    parser_module = pytest.importorskip("qp.ner.parser")
    service = EntityLibService(tmp_path / "bridge.db")
    for item in [
        rec("ORG_BAC", "美国银行", "organization", "listed_company", "US", "BAC", 0.95,
            [AliasItem("Bank of America", "en_name", 1.0)]),
        rec("ORG_02331_HK", "李宁", "organization", "listed_company", "HK", "02331", 0.88,
            [AliasItem("李宁", "short_name", 1.0)]),
        rec("PER_LINING", "李宁", "name", "public_figure", popularity=0.85),
        rec("MET_PE_RATIO", "市盈率", "metric", "valuation_metric", popularity=0.95,
            aliases=[AliasItem("PE", "en_name", 0.98)]),
    ]:
        service.upsert(item.to_dict())
    parsed = parser_module.NERParser(linker=service).parse(
        codec.decode_ner_output(
            "O:Bank of America|N:李宁|A:America|M:股价；PE|T:今日",
            "Bank of America和李宁今日股价与PE"),
        "Bank of America和李宁今日股价与PE")
    assert "address" not in parsed and "name" not in parsed
    assert {item["eid"] for item in parsed["organization"]} == {"ORG_BAC", "ORG_02331_HK"}
    pe_item = next(item for item in parsed["metric"] if item["word"] == "PE")
    assert pe_item["canonical"] == "市盈率"
    encoded = codec.encode_ner_target([
        {"text": "Q3", "type": "time"}, {"text": "Apple, Inc.", "type": "organization"},
        {"text": "SOL", "type": "crypto"}])
    assert encoded == "O:Apple, Inc.|K:SOL|T:Q3"
