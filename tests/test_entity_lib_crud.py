# -*- coding: utf-8 -*-
"""M2 回归：SQLite CRUD + 内存倒排链指 + 单类隔离 + 崩溃点 3.1/3.3。"""
import threading

import pytest

from entity_library.service import EntityLibService


@pytest.fixture
def crypto_lib(tmp_path):
    return EntityLibService(db_path=str(tmp_path / "crypto.db"), allowed_types=["crypto"])


SOL = {
    "eid": "CRYPTO_SOL", "canonical": "Solana", "primary_type": "crypto",
    "sub_type": "layer1_layer2", "ticker": "SOL", "popularity": 0.96,
    "aliases": [
        {"text": "Solana", "alias_type": "canonical", "weight": 1.0},
        {"text": "SOL", "alias_type": "ticker", "weight": 0.98},
    ],
    "disambiguation_hints": {"boost_keywords": ["链上", "TVL"]},
}


def test_single_type_isolated_crud(crypto_lib):
    crypto_lib.upsert(SOL)
    hits = crypto_lib.link_single_type("SOL", entity_type="crypto")
    assert hits and hits[0]["eid"] == "CRYPTO_SOL"
    assert hits[0]["matched_alias_type"] == "ticker"

    crypto_lib.add_alias("CRYPTO_SOL", "索拉纳", alias_type="cn_translit", weight=0.9)
    assert crypto_lib.link_single_type("索拉纳", entity_type="crypto")[0]["eid"] == "CRYPTO_SOL"

    crypto_lib.remove_alias("CRYPTO_SOL", "索拉纳")
    assert crypto_lib.link_single_type("索拉纳", entity_type="crypto") == []

    crypto_lib.delete("CRYPTO_SOL", soft=True)
    assert crypto_lib.link_single_type("SOL", entity_type="crypto") == []
    assert crypto_lib.get("CRYPTO_SOL")["status"] == 0


def test_foreign_type_not_indexed(crypto_lib, tmp_path):
    """allowed_types=['crypto'] 时 organization 写入 DB 但不进内存索引。"""
    crypto_lib.upsert({
        "eid": "ORG_X", "canonical": "X Corp", "primary_type": "organization",
        "sub_type": "listed_company", "aliases": [{"text": "X", "weight": 1.0}],
    })
    assert crypto_lib.search_topk("X", types=["crypto"]) == []
    assert crypto_lib.get("ORG_X") is not None  # 数据仍在库


def test_batch_import_reloads_once(crypto_lib, tmp_path):
    """崩溃点 3.1：批量入库 reload_index 只调用一次。"""
    import json
    path = tmp_path / "seed.jsonl"
    with path.open("w", encoding="utf-8") as f:
        for i in range(1000):
            f.write(json.dumps({
                "eid": f"CRYPTO_{i}", "canonical": f"Token{i}",
                "primary_type": "crypto", "sub_type": "coin_token",
                "aliases": [{"text": f"T{i}", "weight": 0.9}],
            }, ensure_ascii=False) + "\n")

    real_reload = crypto_lib.reload_index
    calls = []
    def counting_reload():
        calls.append(1)
        return real_reload()
    crypto_lib.reload_index = counting_reload

    crypto_lib.batch_import_jsonl(path)
    assert len(calls) == 1, f"reload_index 调用 {len(calls)} 次，应为 1"


def test_concurrent_swap_search_no_stale(crypto_lib):
    """崩溃点 3.3：并发换快照与查询，不得返回陈旧结果。"""
    crypto_lib.upsert(SOL)
    errors = []
    stop = threading.Event()

    def writer():
        for i in range(50):
            crypto_lib.reload_index()
        stop.set()

    def reader():
        while not stop.is_set():
            hits = crypto_lib.search_topk("SOL", types=["crypto"], top_k=3)
            for h in hits:
                if h["eid"] not in ("CRYPTO_SOL",):
                    errors.append(h["eid"])

    t1 = threading.Thread(target=writer)
    t2 = threading.Thread(target=reader)
    t1.start(); t2.start()
    t1.join(); t2.join()
    assert not errors, f"陈旧/污染结果: {set(errors)}"
