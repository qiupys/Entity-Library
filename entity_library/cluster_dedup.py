# -*- coding: utf-8 -*-
"""规则、字面、可选向量与可选裁判的实体聚簇引擎。"""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Callable, Dict, List, Optional, Protocol, Sequence, Tuple

from .models import AliasItem, EntityRecord
from .normalizer import normalize_text


class EmbeddingModelProtocol(Protocol):
    def encode(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        """按输入顺序返回等长稠密向量。"""
        ...


class JudgeLLMProtocol(Protocol):
    def is_same_entity(self, rec_a: EntityRecord, rec_b: EntityRecord) -> bool:
        """只在两个记录确实同指时返回 True。"""
        ...


class Qwen08BJudge:
    """Qwen 同指裁判；推理输出必须是严格 YES/NO。"""

    PROMPT_TEMPLATE = (
        "你是金融实体库去重裁判。判断两个名称是否应合并为同一实体记录。\n"
        "全称、简称、常用缩写、中英文名和别名差异可以合并；概念增加“技术”后缀但应用范围未改变也可以合并。\n"
        "名称相似但主体不同、涉及不同人物或不同概念的不能合并。只回答 YES 或 NO。\n"
        "示例：\n区块链技术 <-> 区块链：YES\n市盈率 <-> PE：YES\n"
        "高盛 <-> Goldman Sachs：YES\n中信证券 <-> 中信证券股份有限公司：YES\n"
        "中信证券 <-> 中信银行：NO\n贵州茅台 <-> 茅台：YES\n人工智能 <-> 机器学习：NO\n"
        "待判断：\n"
        "实体A：名称={canon_a}｜类别={type_a}/{sub_a}｜市场代码={mkt_a} {tkr_a}｜别名={alias_a}\n"
        "实体B：名称={canon_b}｜类别={type_b}/{sub_b}｜市场代码={mkt_b} {tkr_b}｜别名={alias_b}\n回答："
    )

    def __init__(self, generate_fn: Callable[[str], str]) -> None:
        self.generate_fn = generate_fn

    def is_same_entity(self, rec_a: EntityRecord, rec_b: EntityRecord) -> bool:
        prompt = self.PROMPT_TEMPLATE.format(
            canon_a=rec_a.canonical, type_a=rec_a.primary_type, sub_a=rec_a.sub_type,
            mkt_a=rec_a.market or "-", tkr_a=rec_a.ticker or "-",
            alias_a=",".join(a.text for a in rec_a.aliases[:5]),
            canon_b=rec_b.canonical, type_b=rec_b.primary_type, sub_b=rec_b.sub_type,
            mkt_b=rec_b.market or "-", tkr_b=rec_b.ticker or "-",
            alias_b=",".join(a.text for a in rec_b.aliases[:5]))
        answer = (self.generate_fn(prompt) or "").strip().upper().rstrip("。.!！")
        if answer not in {"YES", "NO"}:
            raise ValueError(f"裁判必须只返回 YES 或 NO，实际为: {answer!r}")
        return answer == "YES"


@dataclass
class ClusterMergeAction:
    kept_eid: str
    kept_canonical: str
    dropped_eid: str
    dropped_canonical: str
    stage: str
    score: float


class HybridEntityClusterer:
    """贪心主记录聚簇；向量故障与裁判故障不得触发自动合并。"""

    def __init__(self, embedder: Optional[EmbeddingModelProtocol] = None,
                 judge_llm: Optional[JudgeLLMProtocol] = None,
                 edit_threshold: float = 0.88, bge_candidate_threshold: float = 0.78,
                 max_vector_records: int = 10_000, embed_batch_size: int = 64) -> None:
        self.embedder, self.judge_llm = embedder, judge_llm
        self.edit_threshold = edit_threshold
        self.bge_candidate_threshold = bge_candidate_threshold
        self.max_vector_records, self.embed_batch_size = max_vector_records, embed_batch_size
        self.last_stats: Dict[str, int] = {}

    @staticmethod
    def _build_embed_text(rec: EntityRecord) -> str:
        aliases = " ".join(a.text for a in rec.aliases[:6] if a.text != rec.canonical)
        return f"[{rec.primary_type}:{rec.sub_type}] {rec.canonical} {rec.ticker} {aliases}".strip()

    def _encode_vectors(self, records: List[EntityRecord]) -> Any:
        if not self.embedder or not self.judge_llm or len(records) <= 1:
            return None
        if len(records) > self.max_vector_records:
            raise ValueError("单桶记录超过 10,000，请切换 ANN 向量索引，禁止分配平方级计算量")
        import numpy as np
        texts = [self._build_embed_text(rec) for rec in records]
        chunks = []
        for start in range(0, len(texts), self.embed_batch_size):
            chunk = np.asarray(self.embedder.encode(texts[start:start + self.embed_batch_size]),
                               dtype=np.float32)
            if chunk.ndim != 2 or len(chunk) != min(self.embed_batch_size, len(texts) - start):
                raise ValueError("embedding 返回数量与输入不一致")
            chunks.append(chunk)
        vectors = np.vstack(chunks)
        if vectors.shape[1] == 0 or not np.isfinite(vectors).all():
            raise ValueError("embedding 返回空向量或非有限值")
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        if (norms == 0).any():
            raise ValueError("embedding 返回零范数向量")
        return vectors / norms

    @staticmethod
    def _listing_conflict(rec: EntityRecord, other: EntityRecord) -> bool:
        if not rec.ticker or not other.ticker:
            return False
        return (rec.market.strip().upper() != other.market.strip().upper()
                or normalize_text(rec.ticker) != normalize_text(other.ticker))

    @staticmethod
    def _l1_keys(rec: EntityRecord) -> List[str]:
        texts = [rec.canonical] + [a.text for a in rec.aliases if a.weight >= 0.90]
        return list(dict.fromkeys(k for k in map(normalize_text, texts) if k))

    def _index_master(self, rec: EntityRecord, pos: int,
                      ticker_idx: Dict[Tuple[str, str], int],
                      alias_idx: Dict[str, List[int]]) -> None:
        ticker = normalize_text(rec.ticker)
        if ticker:
            ticker_idx[(rec.market.strip().upper(), ticker)] = pos
        for key in self._l1_keys(rec):
            bucket = alias_idx.setdefault(key, [])
            if pos not in bucket:
                bucket.append(pos)

    def _find_l1(self, rec: EntityRecord, masters: List[EntityRecord],
                 ticker_idx: Dict[Tuple[str, str], int],
                 alias_idx: Dict[str, List[int]]) -> Tuple[Optional[int], str]:
        ticker = normalize_text(rec.ticker)
        pos = ticker_idx.get((rec.market.strip().upper(), ticker)) if ticker else None
        if pos is not None:
            return pos, "L1_exact_ticker"
        for key in self._l1_keys(rec):
            for candidate in alias_idx.get(key, []):
                if not self._listing_conflict(rec, masters[candidate]):
                    return candidate, "L1_alias_collision"
        return None, ""

    def _fuzzy_candidates(self, rec: EntityRecord, cur_idx: int,
                          masters: List[EntityRecord], master_indices: List[int],
                          vectors: Any, stats: Dict[str, int]) -> List[Tuple[int, str, float]]:
        if not self.judge_llm:
            return []
        candidates = []
        norm_name = normalize_text(rec.canonical)
        for pos, master in enumerate(masters):
            if self._listing_conflict(rec, master):
                continue
            stats["candidate_pairs"] += 1
            edit = SequenceMatcher(None, norm_name, normalize_text(master.canonical)).ratio()
            bge = float(vectors[cur_idx] @ vectors[master_indices[pos]]) if vectors is not None else 0.0
            if edit >= self.edit_threshold or bge >= self.bge_candidate_threshold:
                stage = "L3_bge_m3" if bge >= edit else "L2_edit_dist"
                candidates.append((pos, stage, max(edit, bge)))
        candidates.sort(key=lambda item: -item[2])
        return candidates[:3]

    def _choose_fuzzy(self, rec: EntityRecord, masters: List[EntityRecord],
                      candidates: List[Tuple[int, str, float]],
                      stats: Dict[str, int]) -> Tuple[Optional[int], str, float]:
        for pos, stage, score in candidates:
            if self.judge_llm:
                stats["judge_calls"] += 1
                try:
                    accepted = self.judge_llm.is_same_entity(masters[pos], rec)
                except Exception:
                    stats["judge_errors"] += 1
                    continue
                if accepted:
                    return pos, f"L4_qwen_0.8b({stage})", round(score, 4)
            # 未配置裁判时模糊候选只供审计/人工复核，绝不自动清洗。

        return None, "", 1.0

    @staticmethod
    def _merge_evidence(master: EntityRecord, duplicate: EntityRecord, field: str,
                        key_fn: Callable[[Any], tuple]) -> None:
        merged = {}
        for item in getattr(master, field) + getattr(duplicate, field):
            key = key_fn(item)
            previous = merged.get(key)
            if previous is None:
                merged[key] = item
            else:
                previous.source = "|".join(sorted(set(previous.source.split("|")) |
                                                 set(item.source.split("|"))))
                previous.weight = max(previous.weight, item.weight)
        setattr(master, field, list(merged.values()))

    @staticmethod
    def _merge_records(master: EntityRecord, duplicate: EntityRecord) -> None:
        aliases = {alias.text: alias for alias in master.aliases}
        aliases.setdefault(duplicate.canonical, AliasItem(duplicate.canonical, "short_name", 0.95))
        for alias in duplicate.aliases:
            if alias.text not in aliases or alias.weight > aliases[alias.text].weight:
                aliases[alias.text] = alias
        master.aliases = list(aliases.values())
        for key in set(master.disambiguation_hints) | set(duplicate.disambiguation_hints):
            merged = master.disambiguation_hints.get(key, []) + duplicate.disambiguation_hints.get(key, [])
            master.disambiguation_hints[key] = list(dict.fromkeys(merged))
        for key, value in duplicate.extra.items():
            master.extra.setdefault(key, value)
        master.popularity = max(master.popularity, duplicate.popularity)
        if not master.ticker and duplicate.ticker:
            master.market, master.ticker = duplicate.market, duplicate.ticker
        for field, key_fn in (
            ("former_names", lambda x: (normalize_text(x.value), x.alias_type,
                                        x.valid_from, x.valid_to)),
            ("historical_tickers", lambda x: (normalize_text(x.value), x.market,
                                              x.valid_from, x.valid_to)),
            ("parallel_tickers", lambda x: (normalize_text(x.value), x.market, x.ticker_role)),
        ):
            HybridEntityClusterer._merge_evidence(master, duplicate, field, key_fn)
        for key, value in duplicate.external_ids.items():
            if key in master.external_ids and master.external_ids[key] != value:
                raise ValueError(f"合并记录的外部标识冲突: {master.eid}/{duplicate.eid}/{key}")
            master.external_ids[key] = value
        if master.cluster_id and duplicate.cluster_id and master.cluster_id != duplicate.cluster_id:
            raise ValueError(f"跨主体簇标记冲突: {master.eid}/{duplicate.eid}")
        master.cluster_id = master.cluster_id or duplicate.cluster_id
        seen_reviews = {json.dumps(item, ensure_ascii=False, sort_keys=True)
                        for item in master.extra.get("evidence_review_required", [])}
        for item in duplicate.extra.get("evidence_review_required", []):
            if json.dumps(item, ensure_ascii=False, sort_keys=True) not in seen_reviews:
                master.extra.setdefault("evidence_review_required", []).append(item)

    def deduplicate_bucket(self, records: List[EntityRecord],
                           priority_fn: Callable[[EntityRecord], tuple]
                           ) -> Tuple[List[EntityRecord], Dict[str, str], List[ClusterMergeAction]]:
        """返回主记录、old_eid 到主 EID 的映射及合并审计。"""
        if not records:
            self.last_stats = {"records": 0, "candidate_pairs": 0, "judge_calls": 0,
                               "judge_errors": 0, "merged": 0}
            return [], {}, []
        if len({rec.eid for rec in records}) != len(records):
            raise ValueError("同一桶内 EID 必须唯一")
        sorted_recs = sorted(copy.deepcopy(records), key=priority_fn, reverse=True)
        vectors = self._encode_vectors(sorted_recs)
        stats = {"records": len(records), "candidate_pairs": 0, "judge_calls": 0,
                 "judge_errors": 0, "merged": 0}
        masters: List[EntityRecord] = []
        master_indices: List[int] = []
        ticker_idx: Dict[Tuple[str, str], int] = {}
        alias_idx: Dict[str, List[int]] = {}
        redirects: Dict[str, str] = {}
        audits: List[ClusterMergeAction] = []

        for index, rec in enumerate(sorted_recs):
            pos, stage = self._find_l1(rec, masters, ticker_idx, alias_idx)
            score = 1.0
            if pos is None:
                candidates = self._fuzzy_candidates(rec, index, masters, master_indices, vectors, stats)
                pos, stage, score = self._choose_fuzzy(rec, masters, candidates, stats)
            if pos is None:
                master_indices.append(index)
                pos = len(masters)
                masters.append(rec)
            else:
                master = masters[pos]
                redirects[rec.eid] = master.eid
                self._merge_records(master, rec)
                audits.append(ClusterMergeAction(master.eid, master.canonical,
                                                 rec.eid, rec.canonical, stage, score))
                stats["merged"] += 1
            self._index_master(masters[pos], pos, ticker_idx, alias_idx)
        self.last_stats = stats
        return masters, redirects, audits
