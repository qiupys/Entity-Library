# -*- coding: utf-8 -*-
"""打标 query 的只读链指审计与幂等离线热度贡献导入。"""
from __future__ import annotations

import collections
import hashlib
import json
import re
from pathlib import Path
from typing import Any, DefaultDict, Dict, Iterable, List, Sequence, Tuple

from .models import EntityRecord
from .normalizer import normalize_text
from .popularity_tracker import PopularityTracker
from .service import EntityLibService

_BATCH_RE = re.compile(r"^[A-Za-z0-9_.:-]{3,160}$")


class OfflineQueryError(ValueError):
    """打标数据格式、映射或离线贡献事务不满足约束。"""


def reset_neutral_for_cold_start(tracker: PopularityTracker) -> Dict[str, Any]:
    """清空可重建的离线信号，将全部现有实体重置为统一中性先验。

    只用于线上计数与待刷事件均为零的显式冷启动。实体、别名、历史字段和
    外部标识均不改动；拒绝混入线上行为，避免无法复现的热度污染。
    """
    with tracker._flush_lock:
        with tracker._lock:
            if tracker._pending_events or tracker._buffer:
                raise OfflineQueryError("存在待刷线上反馈，拒绝中性化冷启动")
        with tracker.service.storage._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            online = conn.execute("""SELECT COALESCE(SUM(impressions),0),
                COALESCE(SUM(clicks),0) FROM entity_stats""").fetchone()
            if online[0] or online[1]:
                raise OfflineQueryError("线上曝光或点击非零，拒绝覆盖真实反馈热度")
            total = conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
            previous_offline = conn.execute("""SELECT COUNT(*),
                COALESCE(SUM(impressions),0),COALESCE(SUM(clicks),0)
                FROM entity_offline_contributions""").fetchone()
            conn.execute("DELETE FROM entity_offline_contributions")
            conn.execute("DELETE FROM entity_query_batches")
            # 空统计行会引入贝叶斯 CTR 先验，使零覆盖实体偏离 0.5。
            # 已断言线上总数为零，因此删除的是可完整重建的离线统计，不含线上行为。
            conn.execute("DELETE FROM entity_stats")
            changed = conn.execute("""UPDATE entities SET popularity=0.5,
                base_popularity=0.5,updated_at=CURRENT_TIMESTAMP""").rowcount
            if changed != total or conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0] != total:
                raise OfflineQueryError("中性化计数不一致，事务已回滚")
        tracker._last_max_imp = None
        tracker.last_updated = total
    tracker.service.reload_index()
    return {"entities_reset": total, "popularity": 0.5, "base_popularity": 0.5,
            "previous_offline_rows": int(previous_offline[0]),
            "previous_offline_impressions": float(previous_offline[1]),
            "previous_offline_clicks": float(previous_offline[2]),
            "online_counts_modified": False, "entities_added": 0, "aliases_added": 0}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _entities(row: Dict[str, Any], path: Path, line_number: int) -> List[Tuple[str, str, str]]:
    label = row.get("label") or {}
    entities = label.get("entities") or []
    if not isinstance(entities, list):
        raise OfflineQueryError(f"{path}:{line_number}: label.entities 必须为数组")
    result = []
    for item in entities:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str) or not item["text"].strip():
            raise OfflineQueryError(f"{path}:{line_number}: 实体 text 必须为非空字符串")
        query_id = str(row.get("md5") or hashlib.sha256(row["query"].encode()).hexdigest())
        result.append((item["text"].strip(), str(item.get("type") or "").strip(), query_id))
    return result


def analyze_query_files(service: EntityLibService, paths: Sequence[str | Path], *,
                        candidate_limit: int = 1000) -> Dict[str, Any]:
    """流式读取，不把 120MB 文件或全部 query 物化进内存。"""
    files = [Path(path).resolve() for path in paths]
    if not files:
        raise OfflineQueryError("至少提供一个打标 JSONL")
    manifest = []
    for path in files:
        if not path.is_file():
            raise FileNotFoundError(path)
        manifest.append({"path": str(path), "bytes": path.stat().st_size, "sha256": _sha256(path)})
    engine = service.engine
    resolution_cache: Dict[str, List[Any]] = {}
    mention_cache: Dict[Tuple[str, str], Tuple[str, Any, List[Dict[str, str]]]] = {}
    contributions: DefaultDict[str, List[int]] = collections.defaultdict(lambda: [0, 0])
    counters = collections.Counter()
    label_types = collections.Counter()
    resolution_counts = collections.Counter()
    label_resolution_counts: DefaultDict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    top_unresolved = collections.Counter()
    unresolved_examples: Dict[Tuple[str, str], Dict[str, Any]] = {}

    for path in files:
        with path.open(encoding="utf-8") as stream:
            for line_number, line in enumerate(stream, 1):
                if not line.strip():
                    raise OfflineQueryError(f"{path}:{line_number}: 空行")
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict) or not isinstance(row.get("query"), str) or not row["query"].strip():
                        raise OfflineQueryError("query 必须为非空字符串")
                    mentions = _entities(row, path, line_number)
                except (json.JSONDecodeError, TypeError, KeyError) as exc:
                    raise OfflineQueryError(f"{path}:{line_number}: {exc}") from exc
                counters["query_rows"] += 1
                counters["queries_with_entities" if mentions else "queries_without_entities"] += 1
                resolved_in_query = set()
                accepted_mentions_in_query = 0
                for text, label_type, query_id in mentions:
                    counters["entity_mentions"] += 1
                    label_types[label_type or "(empty)"] += 1
                    cache_key = (text, label_type)
                    if cache_key not in mention_cache:
                        hits = resolution_cache.get(text)
                        if hits is None:
                            hits = engine.search_topk(text, top_k=100)
                            resolution_cache[text] = hits
                        typed = [hit for hit in hits if hit.primary_type == label_type]
                        candidates = [{"eid": hit.eid, "canonical": hit.canonical,
                                       "primary_type": hit.primary_type} for hit in hits[:10]]
                        if len(typed) == 1:
                            status = "resolved_type_disambiguated" if len(hits) > 1 else "resolved_unique"
                            selected = typed[0]
                        elif len(hits) == 1:
                            candidate = hits[0]
                            pair = {label_type, candidate.primary_type}
                            compatible_assets = pair <= {"instrument", "organization", "crypto"}
                            if pair == {"instrument", "organization"}:
                                # 公司简称可能是交易所/指数语境；只接受明确的股票代码跨域。
                                compatible_assets = (candidate.matched_alias_type == "ticker"
                                    and normalize_text(text) == normalize_text(candidate.ticker))
                            if label_type and candidate.primary_type != label_type and not compatible_assets:
                                selected = None
                                status = "rejected_type_mismatch"
                            else:
                                selected = candidate
                                status = ("resolved_type_mismatch" if label_type
                                          and selected.primary_type != label_type else "resolved_unique")
                        else:
                            selected = None
                            status = "unmatched" if not hits else (
                                "ambiguous_typed" if len(typed) > 1 else "ambiguous")
                        mention_cache[cache_key] = (status, selected, candidates)
                    status, selected, candidates = mention_cache[cache_key]
                    resolution_counts[status] += 1
                    label_resolution_counts[label_type or "(empty)"][status] += 1
                    if selected is not None:
                        accepted_mentions_in_query += 1
                        if selected.eid in resolved_in_query:
                            counters["duplicate_mentions_within_query"] += 1
                        else:
                            resolved_in_query.add(selected.eid)
                            counters["resolved_mentions"] += 1
                    else:
                        key = (text, label_type)
                        top_unresolved[key] += 1
                        unresolved_examples[key] = {"text": text, "type": label_type,
                            "resolution": status, "candidates": candidates,
                            "query": row["query"], "query_id": query_id,
                            "normalization_key": normalize_text(text)}
                if mentions:
                    if accepted_mentions_in_query == len(mentions):
                        counters["queries_fully_resolved"] += 1
                    elif accepted_mentions_in_query:
                        counters["queries_partially_resolved"] += 1
                    else:
                        counters["queries_with_no_resolved_entity"] += 1
                for eid in resolved_in_query:
                    contributions[eid][0] += 1
                    contributions[eid][1] += 1

    with service.storage._connect() as conn:
        total_entities = conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
        active_entities = conn.execute("SELECT COUNT(*) FROM entities WHERE status=1").fetchone()[0]
    candidates = []
    for (text, label_type), count in top_unresolved.most_common(candidate_limit):
        candidates.append({"mention_queries": count, **unresolved_examples[(text, label_type)]})
    top_resolved = []
    for eid, values in sorted(contributions.items(), key=lambda item: (-item[1][0], item[0]))[:100]:
        record = service.get(eid)
        top_resolved.append({"eid": eid, "canonical": record["canonical"] if record else "",
            "primary_type": record["primary_type"] if record else "", "query_count": values[0]})
    return {
        "status": "dry_run_analyzed", "sources": manifest,
        "policy": {"positive_label": "one_offline_impression_and_click_per_query_eid",
            "resolution": "typed_unique_or_global_unique_only", "eval_data_must_not_be_applied": True,
            "base_popularity_modified_by_analysis": False, "entity_auto_created": False,
            "alias_auto_added": False, "online_clicks_contaminated": False,
            "evaluation_only_when_not_applied": True},
        "query_rows": counters["query_rows"],
        "queries_with_entities": counters["queries_with_entities"],
        "queries_without_entities": counters["queries_without_entities"],
        "queries_fully_resolved": counters["queries_fully_resolved"],
        "queries_partially_resolved": counters["queries_partially_resolved"],
        "queries_with_no_resolved_entity": counters["queries_with_no_resolved_entity"],
        "entity_mentions": counters["entity_mentions"],
        "resolved_mentions": counters["resolved_mentions"],
        "duplicate_mentions_within_query": counters["duplicate_mentions_within_query"],
        "unresolved_or_ambiguous_mentions": counters["entity_mentions"] - counters["resolved_mentions"]
                                            - counters["duplicate_mentions_within_query"],
        "unique_mention_text_types": len(mention_cache),
        "label_type_distribution": dict(label_types),
        "coverage_by_label_type": {
            label_type: {
                "mention_occurrences": sum(statuses.values()),
                "accepted_mention_occurrences": sum(count for status, count in statuses.items()
                                                    if status.startswith("resolved_")),
                "acceptance_rate": round(sum(count for status, count in statuses.items()
                    if status.startswith("resolved_")) / sum(statuses.values()), 6),
                "resolution_distribution": dict(statuses),
            } for label_type, statuses in sorted(label_resolution_counts.items())
        },
        "resolution_distribution": dict(resolution_counts),
        "resolved_eids": len(contributions),
        "database_entities": total_entities,
        "database_active_entities": active_entities,
        "mention_coverage_rate": round(counters["resolved_mentions"] / counters["entity_mentions"], 6)
                                  if counters["entity_mentions"] else 0.0,
        "full_query_coverage_rate": round(counters["queries_fully_resolved"] / counters["queries_with_entities"], 6)
                                    if counters["queries_with_entities"] else 0.0,
        "database_eid_coverage_rate": round(len(contributions) / active_entities, 6)
                                      if active_entities else 0.0,
        "top_resolved_entities": top_resolved,
        "contributions": dict(contributions),
        "top_unresolved_candidates": candidates,
    }


def write_candidate_jsonl(analysis: Dict[str, Any], path: str | Path) -> None:
    with Path(path).open("w", encoding="utf-8") as stream:
        for item in analysis["top_unresolved_candidates"]:
            stream.write(json.dumps(item, ensure_ascii=False) + "\n")


def apply_offline_analysis(tracker: PopularityTracker, analysis: Dict[str, Any],
                           batch_id: str) -> Dict[str, Any]:
    """按稳定 batch_id 替换贡献，线上事件不变，统计与动态热度同事务提交。"""
    if not _BATCH_RE.fullmatch(batch_id):
        raise OfflineQueryError("batch_id 仅允许 3..160 位字母、数字及 _ . : -")
    contributions = analysis.get("contributions") or {}
    tracker.flush_and_recompute()
    with tracker._flush_lock:
        with tracker.service.storage._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            old_eids = {row[0] for row in conn.execute(
                "SELECT eid FROM entity_offline_contributions WHERE batch_id=?", (batch_id,))}
            conn.execute("""
                INSERT INTO entity_query_batches(batch_id,source_manifest_json,query_rows,entity_mentions)
                VALUES (?,?,?,?) ON CONFLICT(batch_id) DO UPDATE SET
                    source_manifest_json=excluded.source_manifest_json,
                    query_rows=excluded.query_rows,entity_mentions=excluded.entity_mentions,
                    imported_at=CURRENT_TIMESTAMP
            """, (batch_id, json.dumps({"sources": analysis["sources"], "policy": analysis["policy"]},
                                        ensure_ascii=False), analysis["query_rows"], analysis["entity_mentions"]))
            conn.execute("DELETE FROM entity_offline_contributions WHERE batch_id=?", (batch_id,))
            conn.executemany("""INSERT INTO entity_offline_contributions(batch_id,eid,impressions,clicks)
                VALUES (?,?,?,?)""", [(batch_id, eid, values[0], values[1])
                                      for eid, values in sorted(contributions.items())])
            for eid in old_eids | set(contributions):
                row = conn.execute("""SELECT COALESCE(SUM(impressions),0),COALESCE(SUM(clicks),0)
                    FROM entity_offline_contributions WHERE eid=?""", (eid,)).fetchone()
                conn.execute("""
                    INSERT INTO entity_stats(eid,offline_impressions,offline_clicks,last_active_at)
                    VALUES (?,?,?,CURRENT_TIMESTAMP) ON CONFLICT(eid) DO UPDATE SET
                        offline_impressions=excluded.offline_impressions,
                        offline_clicks=excluded.offline_clicks,last_active_at=CURRENT_TIMESTAMP
                """, (eid, float(row[0]), float(row[1])))
            updates, tracker._last_max_imp = tracker._updates(conn)
            stored = conn.execute("""SELECT COUNT(*),COALESCE(SUM(impressions),0),COALESCE(SUM(clicks),0)
                FROM entity_offline_contributions WHERE batch_id=?""", (batch_id,)).fetchone()
            expected_impressions = sum(values[0] for values in contributions.values())
            expected_clicks = sum(values[1] for values in contributions.values())
            if stored[0] != len(contributions) or stored[1] != expected_impressions or stored[2] != expected_clicks:
                raise OfflineQueryError("离线贡献入库计数不一致，事务已回滚")
        if contributions:
            tracker.service.reload_index()
    tracker.last_updated = len(updates)
    return {"batch_id": batch_id, "resolved_eids": len(contributions),
            "offline_impressions": expected_impressions, "offline_clicks": expected_clicks,
            "updated_entities": len(updates), "base_popularity_modified": False,
            "online_counts_modified": False}


def _public_report(analysis: Dict[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in analysis.items() if key != "contributions"}


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="打标 query 离线链指与贡献分析")
    parser.add_argument("db")
    parser.add_argument("paths", nargs="+")
    parser.add_argument("--report", required=True)
    parser.add_argument("--candidates", required=True)
    parser.add_argument("--apply", metavar="BATCH_ID")
    args = parser.parse_args()
    service = EntityLibService(args.db)
    analysis = analyze_query_files(service, args.paths)
    report_path = Path(args.report)
    report_path.write_text(json.dumps(_public_report(analysis), ensure_ascii=False, indent=2), encoding="utf-8")
    write_candidate_jsonl(analysis, args.candidates)
    result = apply_offline_analysis(PopularityTracker(service), analysis, args.apply) if args.apply else None
    if result:
        report = json.loads(report_path.read_text(encoding="utf-8"))
        report["application"] = result
        report["status"] = "applied_and_verified"
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"status": "applied_and_verified" if result else "dry_run_analyzed",
        "query_rows": analysis["query_rows"], "entity_mentions": analysis["entity_mentions"],
        "resolved_mentions": analysis["resolved_mentions"],
        "resolved_eids": analysis["resolved_eids"], "application": result}, ensure_ascii=False))


if __name__ == "__main__":
    main()
