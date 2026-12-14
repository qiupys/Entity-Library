# -*- coding: utf-8 -*-
"""内存倒排检索引擎：单类隔离桶 + 版本化无锁快照（崩溃点 3.3）。"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from itertools import count
from typing import Dict, Iterable, List, Optional, Sequence

from .models import EntityRecord, LinkCandidate
from .normalizer import expand_alias_keys, normalize_text

_VERSION = count(1)


@dataclass(slots=True)
class _Posting:
    eid: str
    alias_type: str
    weight: float


class MemoryIndexSnapshot:
    """不可变快照：全局倒排 + 单类隔离倒排，构建后只读。"""

    def __init__(self, version: int) -> None:
        self.version = version
        self.docs: Dict[str, EntityRecord] = {}
        self.global_inverted: Dict[str, List[_Posting]] = {}
        self.typed_inverted: Dict[str, Dict[str, List[_Posting]]] = {}

    def add_record(self, rec: EntityRecord) -> None:
        if rec.status != 1:
            return
        self.docs[rec.eid] = rec
        bucket = self.typed_inverted.setdefault(rec.primary_type, {})
        postings: Dict[str, _Posting] = {}

        def register(raw_text: str, alias_type: str, weight: float, market: str = "") -> None:
            for key in expand_alias_keys(raw_text, market):
                previous = postings.get(key)
                if previous is None or weight > previous.weight:
                    postings[key] = _Posting(rec.eid, alias_type, weight)

        register(rec.canonical, "canonical", 1.0)
        # 单字母 ticker 是日常语言高噪声词，不自动建链指索引；显式别名仍可召回。
        if rec.ticker and len(normalize_text(rec.ticker)) >= 2:
            register(rec.ticker, "ticker", 0.98, rec.market)
        for alias in rec.aliases:
            register(alias.text, alias.alias_type, alias.weight)
        for item in rec.parallel_tickers:
            register(item.value, "parallel_ticker", item.weight, item.market)
        for item in rec.historical_tickers:
            register(item.value, "historical_ticker", item.weight, item.market)
        for value in rec.external_ids.values():
            register(value, "external_id", 0.85)
        for item in rec.former_names:
            register(item.value, item.alias_type, item.weight)

        for key, posting in postings.items():
            self.global_inverted.setdefault(key, []).append(posting)
            bucket.setdefault(key, []).append(posting)

    @classmethod
    def build_from_records(cls, records: Iterable[EntityRecord]) -> "MemoryIndexSnapshot":
        snap = cls(next(_VERSION))
        for rec in records:
            snap.add_record(rec)
        return snap


class EntityLinkEngine:
    def __init__(self, snapshot: Optional[MemoryIndexSnapshot] = None) -> None:
        self._snapshot = snapshot or MemoryIndexSnapshot(next(_VERSION))

    def swap_snapshot(self, new_snapshot: MemoryIndexSnapshot) -> None:
        # 原子替换引用；缓存键含 version，旧结果不会被新查询命中。
        self._snapshot = new_snapshot

    @lru_cache(maxsize=65536)
    def _lookup_cached(
        self, version: int, norm_key: str,
        types_tuple: Optional[tuple[str, ...]], top_k: int,
    ) -> List[LinkCandidate]:
        snap = self._snapshot
        # 查询可能发生在 swap 前后，需以 key 中的 version 为准取对应快照。
        if snap.version != version:
            return []
        if types_tuple and len(types_tuple) == 1:
            postings = snap.typed_inverted.get(types_tuple[0], {}).get(norm_key, [])
        else:
            postings = snap.global_inverted.get(norm_key, [])

        out: List[LinkCandidate] = []
        for p in postings:
            doc = snap.docs.get(p.eid)
            if not doc or doc.status != 1:
                continue
            if types_tuple and doc.primary_type not in types_tuple:
                continue
            out.append(LinkCandidate(
                eid=doc.eid, canonical=doc.canonical, primary_type=doc.primary_type,
                sub_type=doc.sub_type, matched_alias_type=p.alias_type,
                market=doc.market, ticker=doc.ticker,
                score=round(p.weight * 0.85 + doc.popularity * 0.15, 4),
                popularity=doc.popularity, disambiguation_hints=doc.disambiguation_hints,
                extra=doc.extra, former_names=doc.former_names,
                historical_tickers=doc.historical_tickers,
                parallel_tickers=doc.parallel_tickers,
                external_ids=doc.external_ids, cluster_id=doc.cluster_id,
                base_popularity=doc.base_popularity))
        out.sort(key=lambda c: -c.score)
        return out[:top_k]

    def _lookup(self, text: str, types: Optional[Sequence[str]], top_k: int) -> List[LinkCandidate]:
        key = normalize_text(text)
        if not key:
            return []
        types_tuple = tuple(sorted(set(types))) if types else None
        return self._lookup_cached(self._snapshot.version, key, types_tuple, top_k)

    def link_by_type(self, text: str, entity_type: str, top_k: int = 3) -> List[LinkCandidate]:
        """独立单类链指接口。"""
        return self._lookup(text, (entity_type,), top_k)

    def search_topk(self, text: str, types: Optional[Sequence[str]] = None,
                    top_k: int = 5) -> List[LinkCandidate]:
        """通用单类/跨类 Top-K 检索。"""
        return self._lookup(text, types, top_k)
