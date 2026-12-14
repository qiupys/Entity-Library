# -*- coding: utf-8 -*-
"""五类核心种子的严格转换与冲突审计。

原始 JSONL 保持不变；全称提升、源字段纠错和独立工具关系隔离均写入 extra
作为可追踪证据。冲突只报告，不据此自动合并实体。
"""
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
CORE_TYPES = ("instrument", "name", "metric", "production", "concept")
EID_PREFIXES = {"instrument": "INS_", "name": "PER_", "metric": "MET_",
                "production": "IND_", "concept": "CON_"}
KNOWN_KEYS = {
    "eid", "canonical", "primary_type", "sub_type", "market", "ticker",
    "cluster_id", "popularity", "status", "aliases", "former_names",
    "historical_tickers", "parallel_tickers", "parallel_tick_ids",
    "external_ids", "disambiguation_hints", "extra",
}


class CoreSeedError(ValueError):
    """核心种子存在格式错误或实体身份建模冲突。"""


def _text(value: Any, name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise CoreSeedError(f"{name}: 必须为{'字符串' if allow_empty else '非空字符串'}")
    return value.strip()


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise CoreSeedError(f"{name}: 必须是有限数值")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise CoreSeedError(f"{name}: 必须是有限数值") from exc
    if not math.isfinite(result) or not 0 <= result <= 1:
        raise CoreSeedError(f"{name}: 必须在 [0,1] 且不能为 NaN")
    return result


def _validate_structured_items(raw: Mapping[str, Any], field: str) -> None:
    items = raw.get(field) or []
    if not isinstance(items, list):
        raise CoreSeedError(f"{raw.get('eid')}: {field} 必须为数组")
    for item in items:
        if not isinstance(item, dict):
            raise CoreSeedError(f"{raw.get('eid')}: {field} 元素必须为对象")
        _text(item.get("value"), f"{field}.value")
        _number(item.get("weight", 0.82 if field == "former_names" else 0.85),
                f"{field}.weight")


def normalize_core_payload(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """校验源记录并隔离非同主体代码，返回可传入 EntityRecord 的新对象。"""
    raw = json.loads(json.dumps(payload, ensure_ascii=False))
    unknown = set(raw) - KNOWN_KEYS
    if unknown:
        raise CoreSeedError(f"{raw.get('eid')}: 未知字段 {sorted(unknown)}")
    eid = _text(raw.get("eid"), "eid")
    primary_type = _text(raw.get("primary_type"), "primary_type")
    if primary_type not in CORE_TYPES:
        raise CoreSeedError(f"{eid}: 只允许导入 {CORE_TYPES}")
    if not eid.startswith(EID_PREFIXES[primary_type]):
        raise CoreSeedError(f"{eid}: EID 前缀与 {primary_type} 不匹配")
    sub_type = _text(raw.get("sub_type"), "sub_type")
    if sub_type not in {value for value, _ in SUB_TYPE_TAXONOMY[primary_type]}:
        raise CoreSeedError(f"{eid}: 未知细类 {primary_type}/{sub_type}")
    _text(raw.get("canonical"), "canonical")
    _text(raw.get("market", ""), "market", allow_empty=True)
    _text(raw.get("ticker", ""), "ticker", allow_empty=True)
    _text(raw.get("cluster_id", ""), "cluster_id", allow_empty=True)
    _number(raw.get("popularity"), "popularity")
    if raw.get("status") not in (0, 1) or isinstance(raw.get("status"), bool):
        raise CoreSeedError(f"{eid}: status 只能取 0/1")

    repairs: List[str] = []
    # 源拼写 parallel_tick_ids 只有在空对象且没有正式字段时才可安全修复。
    if "parallel_tick_ids" in raw:
        typo_value = raw.pop("parallel_tick_ids")
        if typo_value != {} or "parallel_tickers" in raw:
            raise CoreSeedError(f"{eid}: parallel_tick_ids 非空或与正式字段并存")
        raw["parallel_tickers"] = []
        repairs.append("field:parallel_tick_ids->parallel_tickers")

    aliases = raw.get("aliases") or []
    if not isinstance(aliases, list) or not aliases:
        raise CoreSeedError(f"{eid}: aliases 必须为非空数组")
    seen_aliases = set()
    original_canonical = raw["canonical"]
    for alias in aliases:
        if not isinstance(alias, dict):
            raise CoreSeedError(f"{eid}: alias 必须为对象")
        text = _text(alias.get("text"), "alias.text")
        alias_type = alias.get("alias_type")
        if alias_type == "":
            alias["alias_type"] = "canonical" if text == original_canonical else "short_name"
            repairs.append(f"alias_type:{text}->canonical")
        else:
            _text(alias_type, "alias.alias_type")
        key = (normalize_text(text), alias["alias_type"])
        if not key[0] or key in seen_aliases:
            raise CoreSeedError(f"{eid}: 重复或空别名 {text}")
        seen_aliases.add(key)
        _number(alias.get("weight"), "alias.weight")
        alias["source"] = _text(alias.get("source") or SEED_PROVENANCE, "alias.source")

    full_names = [a["text"].strip() for a in aliases if a.get("alias_type") == "full_name"]
    canonical_has_cjk = any("\u4e00" <= char <= "\u9fff" for char in raw["canonical"])
    same_script_full_names = [name for name in full_names if canonical_has_cjk == any(
        "\u4e00" <= char <= "\u9fff" for char in name)]
    # 中文全称与英文 full_name 不互相升格：例如“总锁仓量”不能变成 Total Value Locked。
    if same_script_full_names and normalize_text(raw["canonical"]) not in {
            normalize_text(name) for name in same_script_full_names}:
        repairs.append(f"canonical:{raw['canonical']}->{same_script_full_names[0]}")
        raw["canonical"] = same_script_full_names[0]

    _validate_structured_items(raw, "former_names")
    _validate_structured_items(raw, "historical_tickers")
    parallels = raw.get("parallel_tickers") or []
    if not isinstance(parallels, list):
        raise CoreSeedError(f"{eid}: parallel_tickers 必须为数组")
    same_entity_codes = []
    related_instruments = []
    for item in parallels:
        if not isinstance(item, dict):
            raise CoreSeedError(f"{eid}: parallel_ticker 必须为对象")
        role = _text(item.get("ticker_role"), "parallel_ticker.ticker_role")
        normalized = {
            "value": _text(item.get("value"), "parallel_ticker.value"),
            "market": _text(item.get("market"), "parallel_ticker.market"),
            "ticker_role": role,
            "source": _text(item.get("source") or SEED_PROVENANCE, "parallel_ticker.source"),
            "weight": _number(item.get("weight"), "parallel_ticker.weight"),
        }
        if role == "dual_code":
            same_entity_codes.append(normalized)
        elif role == "benchmark_etf":
            # ETF 是独立工具，只保留关系证据，不进入宿主实体的链指索引。
            related_instruments.append(normalized)
            repairs.append(f"related_instrument:{normalized['value']}")
        else:
            raise CoreSeedError(f"{eid}: 未经验证的并行代码角色 {role}")
    raw["parallel_tickers"] = same_entity_codes

    extra = raw.get("extra") or {}
    if not isinstance(extra, dict):
        raise CoreSeedError(f"{eid}: extra 必须为对象")
    if related_instruments:
        extra["related_instruments"] = related_instruments
    extra["seed_provenance"] = SEED_PROVENANCE
    extra["seed_normalization"] = repairs
    raw["extra"] = extra

    hints = raw.get("disambiguation_hints") or {}
    if not isinstance(hints, dict):
        raise CoreSeedError(f"{eid}: disambiguation_hints 必须为对象")
    if any(not isinstance(group, list) or not all(isinstance(x, str) for x in group)
           for group in hints.values()):
        raise CoreSeedError(f"{eid}: 消歧关键词必须为字符串数组")
    if not isinstance(raw.get("external_ids") or {}, dict):
        raise CoreSeedError(f"{eid}: external_ids 必须为对象")
    raw["aliases"].sort(key=lambda a: (a["text"] != raw["canonical"],
                                      normalize_text(a["text"]), a["alias_type"]))
    return raw


def load_core_seed(paths: str | Path | Sequence[str | Path],
                   expected_count: int | None = 100) -> List[EntityRecord]:
    if isinstance(paths, (str, Path)):
        paths = [paths]
    records: List[EntityRecord] = []
    seen = set()
    for path in paths:
        with Path(path).open(encoding="utf-8") as stream:
            for line_number, line in enumerate(stream, 1):
                if not line.strip():
                    raise CoreSeedError(f"{path}: 第 {line_number} 行不能为空")
                try:
                    record = EntityRecord.from_dict(normalize_core_payload(json.loads(line)))
                except (json.JSONDecodeError, TypeError, KeyError, ValueError) as exc:
                    raise CoreSeedError(f"{path}: 第 {line_number} 行导入失败: {exc}") from exc
                if record.eid in seen:
                    raise CoreSeedError(f"重复 EID: {record.eid}")
                seen.add(record.eid)
                records.append(record)
    if expected_count is not None and len(records) != expected_count:
        raise CoreSeedError(f"种子必须为 {expected_count} 条，实际 {len(records)} 条")
    counts = Counter(record.primary_type for record in records)
    if expected_count == 100 and counts != Counter({name: 20 for name in CORE_TYPES}):
        raise CoreSeedError(f"五类必须各 20 条，实际 {dict(counts)}")
    return records


def _record_keys(record: EntityRecord) -> Iterable[str]:
    values = [record.canonical, record.ticker]
    values.extend(alias.text for alias in record.aliases)
    values.extend(item.value for item in record.former_names)
    values.extend(item.value for item in record.historical_tickers)
    values.extend(item.value for item in record.parallel_tickers)
    return {normalize_text(value) for value in values if normalize_text(value)}


def audit_core_seed(records: Sequence[EntityRecord],
                    existing: Iterable[EntityRecord] = ()) -> Dict[str, Any]:
    existing = list(existing)
    existing_ids = {record.eid for record in existing}
    indexed: Dict[str, List[Dict[str, str]]] = {}
    for record in existing:
        for key in _record_keys(record):
            indexed.setdefault(key, []).append({
                "eid": record.eid, "canonical": record.canonical,
                "primary_type": record.primary_type, "market": record.market,
            })
    collisions = []
    for record in records:
        for key in _record_keys(record):
            for other in indexed.get(key, []):
                if other["eid"] != record.eid:
                    collisions.append({"seed_eid": record.eid, "normalized_key": key, **other})
    return {
        "seed_records": len(records),
        "primary_type_counts": dict(Counter(r.primary_type for r in records)),
        "sub_type_counts": {name: dict(Counter(r.sub_type for r in records
                                               if r.primary_type == name)) for name in CORE_TYPES},
        "existing_eid_collisions": sorted(existing_ids & {r.eid for r in records}),
        "exact_name_or_code_conflicts": collisions,
        "same_index_dual_codes": sum(len(r.parallel_tickers) for r in records),
        "independent_related_instruments": sum(len(r.extra.get("related_instruments", []))
                                                 for r in records),
        "normalization_events": {r.eid: r.extra.get("seed_normalization", [])
                                 for r in records if r.extra.get("seed_normalization")},
        "automatic_merges": 0,
    }
