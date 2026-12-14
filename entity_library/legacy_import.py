# -*- coding: utf-8 -*-
"""旧版最终发布物 -> 当前 Schema 的严格、只读、可复核导入。

不做同名实体自动合并，不推断 cluster_id，不把辅助识别码归为历史 ticker。
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Sequence, Tuple

from .constants import SUB_TYPE_TAXONOMY
from .engine import EntityLinkEngine, MemoryIndexSnapshot
from .models import (AliasItem, EntityRecord, FormerNameItem,
                     HistoricalTickerItem, ParallelTickerItem)
from .normalizer import normalize_text
from .storage import strict_atomic_build


SOURCE_DEFINITIONS = {
    "a_share": {
        "published": "listed_company.a_share.jsonl",
        "logical": "listed_company_a_share.jsonl",
        "primary_type": "organization", "sub_type": "listed_company",
    },
    "hk": {
        "published": "listed_company.hk.jsonl", "logical": "listed_company.hk.jsonl",
        "primary_type": "organization", "sub_type": "listed_company",
    },
    "us": {
        "published": "listed_company.us.jsonl", "logical": "listed_company.us.jsonl",
        "primary_type": "organization", "sub_type": "listed_company",
    },
    "edu": {
        "published": "academic_institution.jsonl", "logical": "academic_institution.jsonl",
        "primary_type": "organization", "sub_type": "academic_institution",
    },
    "gov": {
        "published": "government_agency.jsonl", "logical": "government_agency.jsonl",
        "primary_type": "organization", "sub_type": "regulator",
    },
}
SECURITIES = {"a_share", "hk", "us"}
SOURCE_STATUSES = {"active", "suspended", "delisted", "renamed", "merged", "pending_listing"}
LISTING_STATUSES = {"active", "suspended", "delisted"}
HISTORICAL_NOTE = "历史/切换前代码，切换日期未获权威来源，不臆造"
CIK_NOTE = "SEC EDGAR CIK（稳定主键）"
US_SECONDARY_NOTE = "SEC 登记的其他 ticker/ADR"
PROBES = ("三维股份", "东方明珠", "乐视网", "*ST中发")


class StrictImportError(ValueError):
    """发布契约或映射语义不满足 strict 条件。"""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise StrictImportError(f"{field}: 必须是非空字符串")
    return value.strip()


def _weight(value: Any, field: str) -> float:
    if isinstance(value, bool):
        raise StrictImportError(f"{field}: 权重必须是数值")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise StrictImportError(f"{field}: 权重必须是数值") from exc
    if not math.isfinite(result) or not 0 <= result <= 1:
        raise StrictImportError(f"{field}: 权重必须在 [0,1]")
    return result


def _iso_time(value: Any, field: str) -> str:
    text = _required_text(value, field)
    try:
        parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith(("Z", "z"))
                                        else text)
        if parsed.tzinfo is not None and parsed.utcoffset() is None:
            raise ValueError("缺小时区偏移")
        # 统一排序与比较依据；无偏移的日期/时间保持源语义，输出原精度。
        if parsed.tzinfo is not None:
            parsed.astimezone(timezone.utc)
    except ValueError as exc:
        raise StrictImportError(f"{field}: 非法 ISO 日期/时间: {text}") from exc
    return text


def _source_for(raw: Mapping[str, Any], field: str) -> str:
    provenance = raw.get("_src") or {}
    default = provenance.get("default", field)
    sources = {str(default)}
    for source, fields in provenance.items():
        if source == "default" or not isinstance(fields, list):
            continue
        if any(item == field or str(item).startswith(field + ".") for item in fields):
            sources.add(str(source))
    return "|".join(sorted(sources))


def _canonical(raw: Mapping[str, Any], source: str) -> str:
    if not isinstance(raw.get("names"), dict):
        raise StrictImportError(f"{raw.get('eid')}: names 必须是对象")
    names = raw["names"]
    # 全类别统一：正式全称优先，其次英文全称；简称只作为检索别名。
    keys = ("full_name", "full_name_en", "canonical_en", "short_name")
    for key in keys:
        if isinstance(names.get(key), str) and names[key].strip():
            return names[key].strip()
    raise StrictImportError(f"{raw.get('eid')}: 缺少可用的现行名称")


def _former_items(raw: Mapping[str, Any], field: str, issues: List[Dict[str, Any]] | None = None):
    for value in (raw.get("names") or {}).get("former_names") or []:
        if isinstance(value, str):
            value = {"value": value, "source": field}
        if not isinstance(value, dict):
            raise StrictImportError(f"{raw.get('eid')}: 非结构化曾用名")
        name = _required_text(value.get("value"), "former_name.value")
        source = _required_text(value.get("source", field), "former_name.source")
        start = value.get("valid_from") or ""
        end = value.get("valid_to") or ""
        try:
            for label, occurring in (("valid_from", start), ("valid_to", end)):
                if occurring:
                    _iso_time(occurring, label)
            if start and end and start > end:
                raise StrictImportError("曾用名时间窗起点晚于终点")
        except (TypeError, ValueError) as exc:
            if issues is None:
                raise StrictImportError(f"{raw.get('eid')}: 无效曾用名证据: {exc}: {value}") from exc
            issues.append({"kind": "invalid_former_time_window", "eid": raw.get("eid"),
                           "reason": str(exc), "evidence": value})
            # 原始时间保留在隔离区，不能让它看起来像一个可信窗口。
            start, end = "", ""
        yield (name, source, start, end)


def _join_sources(values: Iterable[str]) -> str:
    return "|".join(sorted({v for value in values for v in str(value).split("|") if v}))


class _AliasAccumulator:
    """仅在同一个 EID 内按当前归一化键合并登记，绝不跨主体消歧。"""

    def __init__(self) -> None:
        self.aliases: Dict[str, AliasItem] = {}
        self.former: Dict[str, List[Dict[str, Any]]] = {}

    def alias(self, text: str, alias_type: str, weight: float, source: str) -> None:
        key = normalize_text(text)
        if not key:
            return
        old = self.aliases.get(key)
        if old is None:
            self.aliases[key] = AliasItem(text, alias_type, weight, source)
            return
        old.source = _join_sources((old.source, source))
        if weight > old.weight:
            old.weight, old.alias_type = weight, alias_type

    def former_name(self, text: str, source: str, start: str = "", end: str = "") -> None:
        key = normalize_text(text)
        if not key:
            return
        rows = self.former.setdefault(key, [])
        for row in rows:
            if row["valid_from"] == start and row["valid_to"] == end:
                row["source"].add(source)
                return
        # 同名不同合法窗口保留为不同历史事实，不能合并成捏造的时间窗。
        rows.append({"value": text, "source": {source},
                     "valid_from": start, "valid_to": end})

    def export(self, canonical: str = "") -> Tuple[List[AliasItem], List[FormerNameItem]]:
        return (
            sorted(self.aliases.values(),
                   key=lambda a: (a.text != canonical, normalize_text(a.text), a.alias_type)),            [FormerNameItem(
                value=x["value"], source=_join_sources(x["source"]),
                valid_from=x["valid_from"], valid_to=x["valid_to"],
            ) for _key, rows in sorted(self.former.items()) for x in rows],
        )


def _identity_fields(raw: Mapping[str, Any], source: str) -> Tuple[str, str]:
    if source in SECURITIES:
        markets = raw.get("markets")
        if not isinstance(markets, list) or len(markets) != 1:
            raise StrictImportError(f"{raw.get('eid')}: 上市主体必须恰有一个市场")
        market = _required_text(markets[0], "market")
        expected = {"a_share": {"SH", "SZ", "BJ"}, "hk": {"HK"}, "us": {"US"}}[source]
        if market not in expected:
            raise StrictImportError(f"{raw.get('eid')}: {source} 意外市场 {market}")
        primary = [x for x in raw.get("codes") or [] if isinstance(x, dict) and x.get("primary") is True]
        if len(primary) != 1:
            raise StrictImportError(f"{raw.get('eid')}: 必须恰有一个现行主代码")
        expected_namespace = "US_TICKER" if source == "us" else market
        if primary[0].get("namespace") != expected_namespace:
            raise StrictImportError(f"{raw.get('eid')}: 主代码与市场命名空间不匹配")
        return market, _required_text(primary[0].get("value"), "ticker")
    return "", ""


def _add_name_aliases(acc: _AliasAccumulator, raw: Mapping[str, Any]) -> None:
    types = {
        "short_name": "short_name", "canonical_en": "en_name", "canonical_zh": "short_name",
        "full_name": "full_name", "full_name_en": "en_name", "short_name_en": "en_name",
    }
    for field, alias_type in types.items():
        value = (raw.get("names") or {}).get(field)
        if isinstance(value, str) and value.strip():
            acc.alias(value.strip(), alias_type, 1.0, "names")


def _code_fields(source: str, raw: Mapping[str, Any], market: str, ticker: str,
                 issues: List[Dict[str, Any]] | None = None):
    historical: Dict[str, HistoricalTickerItem] = {}
    parallel: Dict[str, ParallelTickerItem] = {}
    external: Dict[str, str] = {}
    for code in raw.get("codes") or []:
        if not isinstance(code, dict):
            raise StrictImportError(f"{raw.get('eid')}: 非结构化代码记录")
        value = _required_text(code.get("value"), "code.value")
        if code.get("primary") is True:
            continue
        namespace = code.get("namespace")
        note = code.get("note") or ""
        if namespace == "US_CIK" and note == CIK_NOTE:
            external["cik"] = value
            continue
        if namespace == "US_TICKER" and note == US_SECONDARY_NOTE:
            role = "secondary_ticker"  # 来源同时涵盖多 ticker / ADR，不自行拆分身份。
            parallel[normalize_text(value)] = ParallelTickerItem(
                value=value, market=market, ticker_role=role, source=_source_for(raw, "codes"))
            continue
        if source == "hk" and namespace == "HK" and "并行代码" in note:
            role = "rmb_counter" if "人民币柜台" in note else "secondary_ticker"
            parallel[normalize_text(value)] = ParallelTickerItem(
                value=value, market=market, ticker_role=role, source=_source_for(raw, "codes"))
            continue
        if source == "a_share" and namespace in {"SH", "SZ", "BJ"} and note == HISTORICAL_NOTE:
            start = code.get("valid_from") or ""
            end = code.get("valid_to") or ""
            try:
                for label, occurring in (("valid_from", start), ("valid_to", end)):
                    if occurring:
                        _iso_time(occurring, label)
                if start and end and start > end:
                    raise StrictImportError(f"{raw.get('eid')}: 历史代码时间窗错误")
            except (TypeError, ValueError) as exc:
                if issues is None:
                    raise
                issues.append({"kind": "invalid_historical_ticker_time_window",
                               "eid": raw.get("eid"), "reason": str(exc), "evidence": code})
                start, end = "", ""
            historical[normalize_text(value)] = HistoricalTickerItem(
                value=value, market=_required_text(namespace, "code.namespace"),
                source=_source_for(raw, "codes"),
                valid_from=start, valid_to=end)
            continue
        raise StrictImportError(
            f"{raw.get('eid')}: 非主代码语义未知，不能自动归类: {namespace}, {value}, {note}")
    identifiers = raw.get("identifiers") or {}
    if not isinstance(identifiers, dict):
        raise StrictImportError(f"{raw.get('eid')}: identifiers 必须是对象")
    for key, value in identifiers.items():
        if value is None or value == "":
            continue
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise StrictImportError(f"{raw.get('eid')}: external id {key} 类型不支持")
        if external.get(str(key), str(value)) != str(value):
            raise StrictImportError(f"{raw.get('eid')}: external id {key} 冲突")
        external[str(key)] = str(value)
    attributes = raw.get("attributes") or {}
    if source == "edu" and isinstance(attributes, dict) and attributes.get("moe_code") is not None:
        external["moe_code"] = _required_text(attributes["moe_code"], "attributes.moe_code")
    return list(historical.values()), list(parallel.values()), external


def _read_jsonl(path: Path) -> Iterable[Dict[str, Any]]:
    with path.open(encoding="utf-8") as stream:
        for line_no, line in enumerate(stream, 1):
            if not line.strip():
                raise StrictImportError(f"{path}:{line_no}: 空行")
            try:
                value = json.loads(line)
            except json.JSONDecodeError as exc:
                raise StrictImportError(f"{path}:{line_no}: JSON 解析失败: {exc}") from exc
            if not isinstance(value, dict):
                raise StrictImportError(f"{path}:{line_no}: 每行必须是 JSON 对象")
            yield value


def load_legacy_release(source_root: str | Path, only: Sequence[str] | None = None,
                        require_manifest: bool = True) -> Tuple[List[EntityRecord], Dict[str, Any]]:
    """只读全量转换；任何异常都在返回前抛出，调用方不会得到半个词库。"""
    root = Path(source_root).expanduser().resolve()
    publish = root / "releases/publish"
    selected = list(only or SOURCE_DEFINITIONS)
    unknown = set(selected) - SOURCE_DEFINITIONS.keys()
    if unknown:
        raise StrictImportError(f"未知来源: {sorted(unknown)}")
    manifest_path = publish / "MANIFEST.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else None
    if require_manifest and manifest is None:
        raise StrictImportError("缺少旧发布 MANIFEST.json")
    manifest = manifest or {"files": {}, "build_id": "untracked-fixture", "as_of": None}
    gates_path = publish / "ci_gates.json"
    if gates_path.exists():
        gates = json.loads(gates_path.read_text(encoding="utf-8"))
        if gates.get("verdict") != "PASS":
            raise StrictImportError(f"旧发布门禁不是 PASS: {gates.get('verdict')}")

    all_records: List[EntityRecord] = []
    known_eids: set[str] = set()
    audit: Dict[str, Any] = {
        "mode": "STRICT_DRY_RUN", "source_root": str(root), "release": {
            "build_id": manifest.get("build_id"), "as_of": manifest.get("as_of"),
        },
        "sources": {}, "integrity_verified": True,
        "secondary_codes": {}, "source_status_counts": {}, "mapping_policy": {
            "merge_entities": False, "cluster_id_inference": False,
            "ambiguity_margin": 0.16, "non_listed_popularity": 0.5,
        },
    }
    secondary = Counter()
    source_statuses = Counter()
    total_alias_rows = 0
    total_registry_duplicates = 0

    for source in selected:
        definition = SOURCE_DEFINITIONS[source]
        published_path = publish / "data" / definition["published"]
        alias_path = publish / "index" / f"alias.norm.{source}.tsv"
        logical_path = root / "releases/logical" / definition["logical"]
        for path in (published_path, alias_path, logical_path):
            if not path.is_file():
                raise FileNotFoundError(path)
        for relative in (f"data/{definition['published']}", f"index/alias.norm.{source}.tsv"):
            if manifest.get("files"):
                expected = manifest["files"][relative]["sha256"]
                actual = _sha256(publish / relative)
                if actual != expected:
                    raise StrictImportError(f"SHA256 不一致: {relative}")

        source_records: Dict[str, EntityRecord] = {}
        accumulators: Dict[str, _AliasAccumulator] = {}
        published_eids: set[str] = set()
        source_stats = Counter()
        source_former: Dict[str, set] = {}
        source_issues: List[Dict[str, Any]] = []
        statuses = Counter()
        for raw in _read_jsonl(published_path):
            eid = _required_text(raw.get("eid"), "eid")
            if eid in known_eids:
                raise StrictImportError(f"跨来源或同文件重复 EID: {eid}")
            known_eids.add(eid)
            published_eids.add(eid)
            market, ticker = _identity_fields(raw, source)
            _canonical(raw, source)
            status = _required_text(raw.get("status"), "source status")
            if status not in SOURCE_STATUSES:
                raise StrictImportError(f"{eid}: 不支持来源状态 {status}")
            statuses[status] += 1
            source_statuses[status] += 1
            record_issues: List[Dict[str, Any]] = []
            history, parallel, external = _code_fields(source, raw, market, ticker, record_issues)
            source_stats["historical_tickers"] += len(history)
            source_stats["parallel_tickers"] += len(parallel)
            source_stats["external_ids"] += len(external)
            for item in history:
                secondary[f"{source}:{item.market}:historical"] += 1
            for item in parallel:
                secondary[f"{source}:{item.ticker_role}"] += 1
            secondary.update(f"{source}:{key}" for key in external)
            extra = {key: value for key, value in raw.items()
                     if key not in {"eid", "names", "codes", "markets", "status"}}
            extra.update(legacy_source=source, source_status=status)
            if source == "edu" and raw.get("subtype"):
                extra["legacy_subtype"] = raw["subtype"]
            if source in SECURITIES and status in LISTING_STATUSES:
                extra["listing_status"] = status
            primary_type = definition["primary_type"]
            sub_type = definition["sub_type"]
            if source == "gov" and raw.get("subtype") in {"provincial", "prefecture"}:
                primary_type = "address"
                sub_type = {"provincial": "province_state", "prefecture": "city"}[raw["subtype"]]
            if (primary_type, sub_type) not in {
                (key, value) for key, values in SUB_TYPE_TAXONOMY.items() for value, _label in values
            }:
                raise StrictImportError(f"{eid}: 目标类型不符合当前词典: {primary_type}/{sub_type}")
            drained_extra = dict(extra)
            record = EntityRecord(
                eid=eid, canonical=_canonical(raw, source), primary_type=primary_type,
                sub_type=sub_type, market=market, ticker=ticker, popularity=0.5, status=1,
                historical_tickers=history, parallel_tickers=parallel, external_ids=external,
                # 源数据没有 cluster_id；绝不按同尾号/同名自动推断。
                cluster_id=_required_text(raw["cluster_id"], "cluster_id") if raw.get("cluster_id") else "",
                extra=drained_extra,
            )
            source_records[eid] = record
            accumulators[eid] = _AliasAccumulator()
            _add_name_aliases(accumulators[eid], raw)
            direct_former = list(_former_items(raw, "names.former_names", record_issues))
            if record_issues:
                record.extra["evidence_review_required"] = record_issues
                source_issues.extend(record_issues)
            for name, evidence, start, end in direct_former:
                accumulators[eid].former_name(name, evidence, start, end)
            source_former[eid] = {item[:2] for item in direct_former}
            source_stats["direct_former_name_evidence"] += len(direct_former)

        logical_seen = set()
        mismatches = []
        for raw in _read_jsonl(logical_path):
            eid = _required_text(raw.get("eid"), "logical eid")
            if eid in logical_seen:
                raise StrictImportError(f"逻辑层重复 EID: {eid}")
            logical_seen.add(eid)
            if eid not in published_eids:
                mismatches.append(f"逻辑层额外记录 {eid}")
                continue
            published = source_records[eid]
            if not raw.get("record_hash"):
                raise StrictImportError(f"{eid}: 逻辑层缺少 record_hash")
            if raw.get("record_hash") != published.extra.get("record_hash"):
                mismatches.append(f"记录指纹不一致 {eid}")
            if normalize_text(_canonical(raw, source)) != normalize_text(published.canonical):
                mismatches.append(f"canonical 不一致 {eid}")
            if source_former[eid] != {
                item[:2] for item in _former_items(raw, "names.former_names", [])
            }:
                mismatches.append(f"曾用名证据不一致 {eid}")
        missing = published_eids - logical_seen
        if missing or mismatches:
            raise StrictImportError(f"{source} 发布/逻辑一致性失败: {mismatches[:10]}; 缺少 {len(missing)} 条")

        registry_seen = set()
        registry_duplicates = 0
        alias_rows = 0
        with alias_path.open(encoding="utf-8", newline="") as stream:
            reader = csv.DictReader(stream, delimiter="\t")
            expected_columns = {"norm_key", "eid", "value", "kind", "confidence", "hard_filter",
                                "markets", "note", "source", "registry"}
            if set(reader.fieldnames or []) != expected_columns:
                raise StrictImportError(f"{alias_path}: 别名索引字段不符合发布契约")
            for line_no, row in enumerate(reader, 2):
                eid = row["eid"]
                if eid not in source_records:
                    raise StrictImportError(f"{alias_path}:{line_no}: 别名指向不存在的 EID {eid}")
                text = _required_text(row.get("value"), "alias.value")
                kind = _required_text(row.get("kind"), "alias.kind")
                weight = _weight(row.get("confidence"), "alias.confidence")
                key = (eid, normalize_text(text), kind)
                if key in registry_seen:
                    registry_duplicates += 1
                registry_seen.add(key)
                alias_rows += 1
                acc = accumulators[eid]
                if kind in {"historical", "st_name"}:
                    acc.former_name(text, row["source"])
                else:
                    alias_type = {
                        "full_name": "full_name", "official_short": "short_name",
                        "translated": "en_name", "nickname": "short_name",
                        "code": "ticker", "ticker": "ticker", "market_suffix": "ticker",
                    }.get(kind)
                    if alias_type is None:
                        raise StrictImportError(f"{eid}: 未知别名类型 {kind}")
                    record = source_records[eid]
                    for item in record.historical_tickers:
                        if normalize_text(text) in {
                            normalize_text(item.value),
                            normalize_text(item.market + item.value),
                            normalize_text(f"{item.value}.{item.market}"),
                            normalize_text(f"{item.market}.{item.value}"),
                        }:
                            alias_type, weight = "historical_ticker", item.weight
                            break
                    for item in record.parallel_tickers:
                        if normalize_text(text) in {
                            normalize_text(item.value),
                            normalize_text(item.market + item.value),
                            normalize_text(f"{item.value}.{item.market}"),
                            normalize_text(f"{item.market}.{item.value}"),
                        }:
                            alias_type, weight = "parallel_ticker", item.weight
                            break
                    if kind == "code" and text.casefold() == eid.removeprefix("LC:US_CIK:").casefold():
                        alias_type, weight = "external_id", 0.85
                    acc.alias(text, alias_type, min(weight, 0.98) if alias_type == "ticker" else weight,
                              row["source"])
        for eid, record in source_records.items():
            record.aliases, record.former_names = accumulators[eid].export(record.canonical)
            source_stats["aliases"] += len(record.aliases)
            source_stats["former_names"] += len(record.former_names)
        all_records.extend(source_records.values())
        audit["sources"][source] = {
            "records": len(source_records), "source_status": dict(statuses),
            **source_stats, "alias_rows": alias_rows,
            "registry_duplicate_rows": registry_duplicates,
            "evidence_review_required": source_issues,
            "hashes": {
                "published": _sha256(published_path), "logical": _sha256(logical_path),
                "aliases": _sha256(alias_path),
            },
        }
        total_alias_rows += alias_rows
        total_registry_duplicates += registry_duplicates
    expected_count = manifest.get("record_count")
    if expected_count is not None and not only and expected_count != len(all_records):
        # 发布 MANIFEST 包含全部类目，而本导入只选五类；差值必须来自明确的未选类目数。
        expected_selected = audit.get("expected_selected_count")
        if expected_selected is not None and expected_selected != len(all_records):
            raise StrictImportError(f"五类数量不符: expected={expected_selected}, actual={len(all_records)}")
        audit["unselected_release_records"] = expected_count - len(all_records)
    audit.update(record_count=len(all_records), alias_rows=total_alias_rows,
                 registry_duplicate_rows=total_registry_duplicates,
                 secondary_codes=dict(secondary), source_status_counts=dict(source_statuses))
    return all_records, audit


def write_dry_run_report(records: List[EntityRecord], audit: Dict[str, Any],
                         report_path: str | Path) -> Dict[str, Any]:
    """开始写 DB 前生成映射抽样、分桶统计与多候选核验报告。"""
    by_eid = {r.eid: r for r in records}
    chosen = [eid for eid in ("LC:SZ:300104", "LC:SH:600030", "LC:HK:00001",
                              "LC:US_CIK:0000001750") if eid in by_eid]
    selected = chosen + [r.eid for r in records if r.eid not in chosen][:2]
    snapshot = MemoryIndexSnapshot.build_from_records(records)
    engine = EntityLinkEngine(snapshot)
    queries = list(PROBES) + [records[0].canonical]
    probes = []
    for query in queries:
        hits = [hit.to_dict() for hit in engine.search_topk(query, top_k=5)]
        result_items = [{
            "eid": hit["eid"], "canonical": hit["canonical"], "market": hit["market"],
            "ticker": hit["ticker"], "matched_alias_type": hit["matched_alias_type"],
            "score": hit["score"], "listing_status": hit["extra"].get("listing_status"),
        } for hit in hits]
        ambiguous = len(hits) > 1 and hits[0]["score"] - hits[1]["score"] < 0.16
        probes.append({"query": query, "is_ambiguous": ambiguous, "candidates": result_items})
    for record in records:
        if record.status != 1:
            raise StrictImportError(f"{record.eid}: 旧业务状态不应进入词库启停字段")
        if record.extra.get("listing_status") == "delisted" and record.status != 1:
            raise StrictImportError(f"{record.eid}: 退市实体被错误停用")
    output = {
        "schema": "entity-lib/v3.9",
        **audit,
        "totals": {
            "records": len(records),
            "status_enabled": sum(r.status == 1 for r in records),
            "active": sum(r.extra.get("listing_status") == "active" for r in records),
            "delisted": sum(r.extra.get("listing_status") == "delisted" for r in records),
            "pending_listing_without_active": sum(
                r.extra.get("source_status") == "pending_listing" and "listing_status" not in r.extra
                for r in records),
            "former_names": sum(len(r.former_names) for r in records),
            "historical_tickers": sum(len(r.historical_tickers) for r in records),
            "parallel_tickers": sum(len(r.parallel_tickers) for r in records),
            "external_ids": sum(len(r.external_ids) for r in records),
            "inferred_cluster_ids": sum(bool(r.cluster_id) for r in records),
            "evidence_review_required": sum(len(r.extra.get("evidence_review_required", []))
                                             for r in records),
        },
        "mapping_samples": [by_eid[eid].to_dict() for eid in selected],
        "query_probes": probes,
    }
    report = Path(report_path)
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description="旧发布到 EntityLib V3.9 的 strict dry-run / 原子导入")
    parser.add_argument("source_root", help="旧 entity_library 根目录，必须含 releases/publish 与 logical")
    parser.add_argument("report", help="必须输出的 dry-run JSON 报告")
    parser.add_argument("--only", nargs="+", choices=tuple(SOURCE_DEFINITIONS), default=None)
    parser.add_argument("--apply", action="store_true", help="真实写正式库；默认仅预检不写库")
    parser.add_argument("--db", default="data/entity_lib.db")
    parser.add_argument("--backup", default="", help="已有正式库时的 SQLite 备份新路径")
    args = parser.parse_args()
    records, audit = load_legacy_release(args.source_root, only=args.only)
    report = write_dry_run_report(records, audit, args.report)
    if args.apply:
        count = strict_atomic_build(records, args.db, backup_path=args.backup or None)
        report["application"] = {"status": "built", "database": str(Path(args.db).resolve()),
                                 "records": count, "backup": args.backup or None}
        Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        report["application"] = {"status": "dry_run_only", "database": None}
        Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"mode": report["application"]["status"], "records": len(records),
                      "totals": report["totals"], "report": args.report}, ensure_ascii=False))


if __name__ == "__main__":
    main()
