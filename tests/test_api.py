# -*- coding: utf-8 -*-
"""M5 回归：FastAPI /entities CRUD 与 /link 链指接口。"""
import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from entity_library.api import create_app  # noqa: E402


@pytest.fixture
def client(tmp_path):
    app = create_app(db_path=str(tmp_path / "api.db"), allowed_types=["crypto"])
    with TestClient(app) as c:
        yield c


SOL = {
    "eid": "CRYPTO_SOL", "canonical": "Solana", "primary_type": "crypto",
    "sub_type": "layer1_layer2", "ticker": "SOL", "popularity": 0.96,
    "aliases": [{"text": "SOL", "alias_type": "ticker", "weight": 0.98}],
}


def test_upsert_get_list_delete(client):
    assert client.post("/entities", json=SOL).status_code == 200
    got = client.get("/entities/CRYPTO_SOL").json()
    assert got["canonical"] == "Solana"
    assert client.get("/entities", params={"primary_type": "crypto"}).json()["total"] == 1

    assert client.patch("/entities/CRYPTO_SOL", json={"popularity": 0.5}).status_code == 200
    assert client.get("/entities/CRYPTO_SOL").json()["popularity"] == 0.5

    assert client.delete("/entities/CRYPTO_SOL").status_code == 200
    assert client.get("/entities/CRYPTO_SOL").json()["status"] == 0


def test_link_endpoints(client):
    client.post("/entities", json=SOL)
    r = client.get("/link", params={"text": "SOL", "top_k": 3}).json()
    assert r[0]["eid"] == "CRYPTO_SOL"
    r2 = client.get("/link/type", params={"text": "SOL", "entity_type": "crypto"}).json()
    assert r2[0]["eid"] == "CRYPTO_SOL"
