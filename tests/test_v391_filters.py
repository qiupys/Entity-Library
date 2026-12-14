# -*- coding: utf-8 -*-
"""V3.9.1：高校全称、细分类筛选与统计回归。"""
from entity_library.models import EntityRecord
from entity_library.service import EntityLibService
from entity_library.api import create_app
from fastapi.testclient import TestClient


def test_admin_api_sub_type_filter_and_taxonomy(tmp_path):
    db = tmp_path / "api_filters.db"
    service = EntityLibService(db)
    service.upsert({"eid": "EDU_PKU", "canonical": "北京大学", "primary_type": "organization",
                    "sub_type": "academic_institution",
                    "aliases": [{"text": "北大", "alias_type": "short_name", "weight": 0.98}]})
    service.upsert({"eid": "CRYPTO_SOL", "canonical": "Solana", "primary_type": "crypto",
                    "sub_type": "layer1_layer2", "market": "CRYPTO", "ticker": "SOL"})
    client = TestClient(create_app(str(db)))
    response = client.get("/entities", params={"primary_type": "organization",
                                                "sub_type": "academic_institution",
                                                "keyword": "北大"})
    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert response.json()["items"][0]["canonical"] == "北京大学"
    stats = client.get("/entities/stats").json()
    assert stats["total"] == 2
    assert stats["by_sub_type"]["organization"]["academic_institution"] == 1
    assert {"value": "academic_institution", "label": "高校/科研机构"} in stats["taxonomy"]["organization"]
    assert stats["by_type"]["crypto"] == 1


def test_service_sub_type_filter_and_stats_are_composable(tmp_path):
    service = EntityLibService(tmp_path / "filters.db")
    service.storage.bulk_upsert([
        EntityRecord.from_dict({"eid": "EDU_PKU", "canonical": "北京大学",
            "primary_type": "organization", "sub_type": "academic_institution",
            "aliases": [{"text": "北大", "alias_type": "short_name", "weight": 0.98}]}),
        EntityRecord.from_dict({"eid": "EDU_RUC", "canonical": "中国人民大学",
            "primary_type": "organization", "sub_type": "academic_institution",
            "aliases": [{"text": "人大", "alias_type": "short_name", "weight": 0.98}]}),
        EntityRecord("ORG_PKU_BANK", "北大某商业公司", "organization", "unlisted_company"),
        EntityRecord("CRYPTO_SOL", "Solana", "crypto", "layer1_layer2", ticker="SOL"),
    ])
    total, items = service.list("organization", None, 50, 0,
                               sub_type="academic_institution")
    assert total == 2
    assert {item["canonical"] for item in items} == {"北京大学", "中国人民大学"}
    assert all(item["sub_type"] == "academic_institution" for item in items)
    total, items = service.list("organization", "北大", 50, 0,
                               sub_type="academic_institution")
    assert total == 1 and items[0]["eid"] == "EDU_PKU"
    assert service.stats()["by_sub_type"]["organization"]["academic_institution"] == 2
    assert service.stats()["by_sub_type"]["organization"]["unlisted_company"] == 1
