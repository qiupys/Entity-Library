# -*- coding: utf-8 -*-
"""M6 管理前端：页面托管、别名、原子导入与链指回归。"""
import json
from importlib import resources

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from entity_library.api import create_app  # noqa: E402


SOL = {
    "eid": "CRYPTO_SOL", "canonical": "Solana", "primary_type": "crypto",
    "sub_type": "layer1_layer2", "ticker": "SOL", "popularity": 0.96,
    "aliases": [{"text": "SOL", "alias_type": "ticker", "weight": 0.98}],
}
BOA = {
    "eid": "ORG_BOA", "canonical": "Bank of America", "primary_type": "organization",
    "sub_type": "investment_bank", "ticker": "BAC", "market": "US",
    "aliases": [{"text": "BOA", "alias_type": "short_name", "weight": 0.96}],
}


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(db_path=str(tmp_path / "admin.db"))) as test_client:
        yield test_client


def test_admin_page_is_packaged_and_self_contained(client):
    asset = resources.files("entity_library").joinpath("web/index.html")
    assert asset.is_file()
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    for marker in ('id="entity-table"', 'id="entity-dialog"', 'id="link-tester"', 'id="import-dialog"'):
        assert marker in response.text
    assert "https://" not in response.text
    assert "http://" not in response.text


def test_list_keyword_matches_eid_and_alias(client):
    client.post("/entities", json=SOL)
    assert client.get("/entities", params={"keyword": "crypto_sol"}).json()["total"] == 1
    assert client.get("/entities", params={"keyword": "sol", "primary_type": "crypto"}).json()["total"] == 1


def test_alias_endpoints_reload_index(client):
    client.post("/entities", json=SOL)
    added = client.post("/entities/CRYPTO_SOL/aliases", json={
        "text": "索拉纳", "alias_type": "cn_translit", "weight": 0.91,
    })
    assert added.status_code == 200
    assert client.post("/link/test", json={"text": "索拉纳", "entity_type": "crypto"}).json()["hits"][0]["eid"] == "CRYPTO_SOL"

    removed = client.delete("/entities/CRYPTO_SOL/aliases", params={"text": "索拉纳"})
    assert removed.status_code == 200
    assert client.post("/link/test", json={"text": "索拉纳"}).json()["hits"] == []
    assert client.delete("/entities/CRYPTO_SOL/aliases", params={"text": "不存在"}).status_code == 404


def test_jsonl_import_is_atomic_and_links_immediately(client):
    valid = "\n".join(["# seed", json.dumps(SOL), "", json.dumps(BOA)])
    imported = client.post(
        "/entities/import", content=valid,
        headers={"content-type": "application/x-ndjson"},
    )
    assert imported.status_code == 200
    assert imported.json() == {"status": "ok", "imported": 2, "total_active_indexed": 2}
    assert client.post("/link/test", json={"text": "BOA", "top_k": 6}).json()["hits"][0]["eid"] == "ORG_BOA"
    assert client.post("/link/test", json={"text": "SOL", "entity_type": "organization"}).json()["hits"] == []

    invalid = json.dumps({"eid": "ORG_NEW", "canonical": "Should Rollback", "primary_type": "organization"})
    invalid += "\n{not-json}"
    failed = client.post(
        "/entities/import", content=invalid,
        headers={"content-type": "application/x-ndjson"},
    )
    assert failed.status_code == 400
    assert "第 2 行" in failed.json()["detail"]
    assert client.get("/entities/ORG_NEW").status_code == 404


def test_link_test_rejects_invalid_pagination(client):
    client.post("/entities", json=SOL)
    assert client.post("/link/test", json={"text": "SOL", "top_k": 0}).status_code == 422
    assert client.get("/entities", params={"limit": 0}).status_code == 422


def test_entity_type_stats_cover_all_navigation_buckets(client):
    client.post("/entities", json=SOL)
    client.post("/entities", json=BOA)
    response = client.get("/entities/stats")
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 2
    assert data["by_type"]["crypto"] == 1
    assert data["by_type"]["organization"] == 1
    assert set(data["by_type"]) == {
        "organization", "crypto", "instrument", "name",
        "address", "metric", "production", "concept",
    }
    client.delete("/entities/CRYPTO_SOL")
    assert client.get("/entities/stats").json()["total"] == 1


def test_editor_roundtrip_preserves_structured_evidence_and_searches_it(client):
    rich = {
        "eid": "LC:HK:00001", "canonical": "长和", "primary_type": "organization",
        "sub_type": "listed_company", "market": "HK", "ticker": "00001", "popularity": 0.5,
        "aliases": [{"text": "长和", "alias_type": "canonical", "weight": 1.0, "source": "names"}],
        "former_names": [{"value": "旧称", "source": "HKEX"}],
        "historical_tickers": [{"value": "10001", "market": "HK"}],
        "parallel_tickers": [{"value": "80001", "market": "HK", "ticker_role": "rmb_counter"}],
        "external_ids": {"cik": "0000001750"}, "cluster_id": "CLU_VERIFIED",
        "extra": {"listing_status": "delisted", "source_status": "delisted"},
    }
    assert client.post("/entities", json=rich).status_code == 200
    before = client.get("/entities/LC:HK:00001").json()
    # 模拟编辑弹窗的基本字段保存：新字段随原记录回写，不能默认清空。
    payload = dict(before)
    payload["canonical"] = "长和（已更新）"
    payload["popularity"] = 0.6
    response = client.post("/entities", json=payload)
    assert response.status_code == 200
    for field in ("former_names", "historical_tickers", "parallel_tickers",
                  "external_ids", "cluster_id", "extra"):
        assert response.json()[field] == before[field]
    for keyword in ("旧称", "10001", "80001", "0000001750"):
        assert client.get("/entities", params={"keyword": keyword}).json()["total"] == 1
    page = client.get("/").text
    for marker in ("renderStructuredEvidence", "listingBadge", "已退市", "待上市",
                   "former_names: collectStructuredRows", "historical_tickers: collectStructuredRows",
                   "parallel_tickers: editingEntity", "external_ids: editingEntity",
                   'id="derived-preview"', 'id="history-editor"', 'id="former-editor"'):
        assert marker in page
