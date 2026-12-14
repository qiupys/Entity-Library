# -*- coding: utf-8 -*-
"""用户提供的加密种子严格导入：名称规范化、关系隔离及跨库冲突审计。"""
from __future__ import annotations

import json
import math
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Sequence

from .constants import SUB_TYPE_TAXONOMY
from .models import EntityRecord
from .normalizer import normalize_text

SEED_PROVENANCE = "user_supplied_2026-12-14"
RELATED_ROLES = {"wrapped_token", "liquid_staking", "stablecoin", "synthetic_dollar", "rwa_token"}


class CryptoSeedError(ValueError):
    """种子格式或实体语义不满足严格导入条件。"""


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise CryptoSeedError(f"{name}: 权重必须是有限数值")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise CryptoSeedError(f"{name}: 权重必须是有限数值") from exc
    if not math.isfinite(result) or not 0 <= result <= 1:
        raise CryptoSeedError(f"{name}: 权重必须在 [0,1] 且不能为 NaN")
    return result


def _text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CryptoSeedError(f"{name}: 必须为非空字符串")
    return value.strip()


def normalize_crypto_payload(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """保留源内容，纠正标准名与独立资产关系，且不克隆外部嵌套引用。"""
    raw = json.loads(json.dumps(payload, ensure_ascii=False))
    eid = _text(raw.get("eid"), "eid")
    if not eid.startswith("CRYPTO_"):
        raise CryptoSeedError(f"{eid}: 种子 EID 必须使用 CRYPTO_ 前缀")
    if raw.get("primary_type") != "crypto":
        raise CryptoSeedError(f"{eid}: 只允许导入 crypto 主类")
    sub_type = _text(raw.get("sub_type"), "sub_type")
    if sub_type not in {value for value, _ in SUB_TYPE_TAXONOMY["crypto"]}:
        raise CryptoSeedError(f"{eid}: 未知 crypto 细类 {sub_type}")
    if _text(raw.get("market"), "market") != "CRYPTO":
        raise CryptoSeedError(f"{eid}: 市场必须为 CRYPTO")
    _text(raw.get("ticker"), "ticker")
    _text(raw.get("canonical"), "canonical")
    _number(raw.get("popularity"), "popularity")
    if raw.get("status") not in (0, 1) or isinstance(raw.get("status"), bool):
        raise CryptoSeedError(f"{eid}: status 只能取 0/1")
    aliases = raw.get("aliases") or []
    if not isinstance(aliases, list):
        raise CryptoSeedError(f"{eid}: aliases 必须为数组")
    seen_aliases = set()
    for alias in aliases:
        if not isinstance(alias, dict):
            raise CryptoSeedError(f"{eid}: alias 必须为对象")
        text = _text(alias.get("text"), "alias.text")
        key = (normalize_text(text), _text(alias.get("alias_type"), "alias.alias_type"))
        if key in seen_aliases:
            raise CryptoSeedError(f"{eid}: 重复别名 {text}")
        seen_aliases.add(key)
        _number(alias.get("weight"), "alias.weight")
    # 同一主记录下 canonical 若是正式全称之一，保持原值；否则提升至全称。
    full_names = [a["text"].strip() for a in aliases if a.get("alias_type") == "full_name"
                  and isinstance(a.get("text"), str) and a["text"].strip()]
    if full_names and normalize_text(raw["canonical"]) not in {normalize_text(name) for name in full_names}:
        raw["canonical"] = full_names[0]

    for field, value_field in (("former_names", "value"), ("historical_tickers", "value")):
        for item in raw.get(field) or []:
            if not isinstance(item, dict):
                raise CryptoSeedError(f"{eid}: {field} 必须为结构化对象")
            _text(item.get(value_field), f"{field}.{value_field}")
            _number(item.get("weight"), f"{field}.weight")

    # 这些角色代表独立资产，而非同一资产并行交易代码；不丢弃关系，也不污染链指身份。
    related = []
    for item in raw.pop("parallel_tickers", []) or []:
        if not isinstance(item, dict):
            raise CryptoSeedError(f"{eid}: parallel_ticker 必须为对象")
        role = _text(item.get("ticker_role"), "parallel_ticker.ticker_role")
        if role not in RELATED_ROLES:
            raise CryptoSeedError(f"{eid}: 未知关联资产角色 {role}")
        related.append({
            "value": _text(item.get("value"), "parallel_ticker.value"),
            "market": _text(item.get("market"), "parallel_ticker.market"),
            "ticker_role": role, "weight": _number(item.get("weight"), "parallel_ticker.weight"),
            "source": str(item.get("source") or SEED_PROVENANCE),
        })
    if related:
        raw.setdefault("extra", {})["related_assets"] = related
    raw["parallel_tickers"] = []
    # 与 SQLite 读回相同：canonical 优先，其余按归一化文本及类型稳定排序。
    raw["aliases"].sort(key=lambda a: (a["text"] != raw["canonical"],
                                      normalize_text(a["text"]), a.get("alias_type", "")))
    raw.setdefault("extra", {})["seed_provenance"] = SEED_PROVENANCE
    for group in (raw.get("disambiguation_hints") or {}).values():
        if not isinstance(group, list) or not all(isinstance(x, str) for x in group):
            raise CryptoSeedError(f"{eid}: 消歧关键词必须为字符串数组")
    external_ids = raw.get("external_ids") or {}
    if not isinstance(external_ids, dict) or not isinstance(external_ids.get("coingecko_id"), str):
        raise CryptoSeedError(f"{eid}: 必须提供字符串 coingecko_id")
    return raw


def load_crypto_seed(path: str | Path, expected_count: int | None = 32) -> List[EntityRecord]:
    records: List[EntityRecord] = []
    seen = set()
    with Path(path).open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.strip():
                raise CryptoSeedError(f"第 {line_number} 行不能为空")
            try:
                payload = json.loads(line)
                record = EntityRecord.from_dict(normalize_crypto_payload(payload))
            except (json.JSONDecodeError, TypeError, KeyError, ValueError) as exc:
                raise CryptoSeedError(f"第 {line_number} 行导入失败: {exc}") from exc
            if record.eid in seen:
                raise CryptoSeedError(f"重复 EID: {record.eid}")
            seen.add(record.eid)
            records.append(record)
    if expected_count is not None and len(records) != expected_count:
        raise CryptoSeedError(f"种子必须为 {expected_count} 条，实际 {len(records)} 条")
    return records


def audit_crypto_seed(records: Sequence[EntityRecord],
                      existing: Iterable[EntityRecord] = ()) -> Dict[str, Any]:
    """只报告跨主体冲突，禁止把相同 ticker 当成自动合并证据。"""
    indexed: Dict[str, List[Dict[str, str]]] = {}
    for record in existing:
        if record.primary_type != "crypto":
            for key in {normalize_text(record.ticker), normalize_text(record.canonical)} - {""}:
                indexed.setdefault(key, []).append({"eid": record.eid, "canonical": record.canonical,
                                                    "primary_type": record.primary_type})
    conflicts = []
    for record in records:
        for key in {normalize_text(record.ticker), normalize_text(record.canonical)} - {""}:
            for other in indexed.get(key, []):
                conflicts.append({"crypto_eid": record.eid, "crypto_canonical": record.canonical,
                                  "normalized_key": key, **other})
    return {
        "seed_records": len(records), "seed_provenance": SEED_PROVENANCE,
        "sub_type_counts": dict(Counter(r.sub_type for r in records)),
        "former_names": sum(len(r.former_names) for r in records),
        "historical_tickers": sum(len(r.historical_tickers) for r in records),
        "related_assets": sum(len(r.extra.get("related_assets", [])) for r in records),
        "coingecko_ids": sum(bool(r.external_ids.get("coingecko_id")) for r in records),
        "explicit_cluster_ids": sum(bool(r.cluster_id) for r in records),
        "cross_category_ticker_or_name_conflicts": conflicts,
        "single_character_tickers_skipped_from_inverted_index": [
            r.ticker for r in records if r.ticker and len(normalize_text(r.ticker)) < 2],
    }


def single_character_tickers_are_not_indexed(records: Sequence[EntityRecord]) -> bool:
    from .engine import EntityLinkEngine, MemoryIndexSnapshot
    engine = EntityLinkEngine(MemoryIndexSnapshot.build_from_records(records))
    return all(not engine.search_topk(r.ticker)
               for r in records if r.ticker and len(normalize_text(r.ticker)) < 2)
