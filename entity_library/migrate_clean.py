# -*- coding: utf-8 -*-
"""只读旧库、原子生成新库与 EID 重定向的离线清洗入口。"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional

from .cluster_dedup import HybridEntityClusterer
from .models import EntityRecord
from .storage import EntitySQLiteStorage


def score_master_priority(rec: EntityRecord) -> tuple:
    """标准 EID、激活状态、热度及别名完备度决定主记录。"""
    return (not rec.eid.startswith("TMP_"), rec.status == 1, rec.popularity,
            bool(rec.ticker), len(rec.aliases), rec.eid)


_score_master_priority = score_master_priority


def _read_source_records(source_db: Path) -> List[EntityRecord]:
    uri = f"{source_db.resolve().as_uri()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM entities WHERE status=1 ORDER BY eid").fetchall()
        alias_columns = {row[1] for row in conn.execute("PRAGMA table_info(entity_aliases)")}
        source_column = "source" if "source" in alias_columns else "'' AS source"
        alias_rows = conn.execute(
            f"SELECT eid,alias_text,alias_type,weight,{source_column} FROM entity_aliases").fetchall()
    aliases = defaultdict(list)
    for row in alias_rows:
        aliases[row["eid"]].append(row)

    def field(row, name, default):
        return row[name] if name in row.keys() else default

    return [EntityRecord.from_dict({
        "eid": row["eid"], "canonical": row["canonical"], "primary_type": row["primary_type"],
        "sub_type": row["sub_type"], "market": row["market"], "ticker": row["ticker"],
        "popularity": float(row["popularity"]), "status": int(row["status"]),
        "aliases": [{"text": a["alias_text"], "alias_type": a["alias_type"],
                     "weight": a["weight"], "source": a["source"]} for a in aliases[row["eid"]]],
        "disambiguation_hints": json.loads(row["hints_json"] or "{}"),
        "extra": json.loads(row["extra_json"] or "{}"),
        "former_names": json.loads(field(row, "former_names_json", "[]") or "[]"),
        "historical_tickers": json.loads(field(row, "historical_tickers_json", "[]") or "[]"),
        "parallel_tickers": json.loads(field(row, "parallel_tickers_json", "[]") or "[]"),
        "external_ids": json.loads(field(row, "external_ids_json", "{}") or "{}"),
        "cluster_id": field(row, "cluster_id", "") or "",
    }) for row in rows]


def _deduplicate(records: List[EntityRecord], clusterer: HybridEntityClusterer):
    buckets = defaultdict(list)
    for rec in records:
        buckets[rec.primary_type].append(rec)
    masters, redirects, audits, run_stats = [], {}, [], {}
    for primary_type in sorted(buckets):
        kept, moved, actions = clusterer.deduplicate_bucket(
            buckets[primary_type], priority_fn=score_master_priority)
        masters.extend(kept)
        redirects.update(moved)
        audits.extend(action.__dict__ for action in actions)
        run_stats[primary_type] = dict(clusterer.last_stats)
    return masters, redirects, audits, run_stats


def clean_and_migrate_db(old_db: str | Path, new_db: str | Path,
                         report_json: str | Path,
                         clusterer: Optional[HybridEntityClusterer] = None) -> Dict[str, int]:
    """生成全新清洗库；源库只读，目标存在即拒绝，任何失败不留半成品。"""
    source, target, report = Path(old_db), Path(new_db), Path(report_json)
    if source.resolve() == target.resolve():
        raise ValueError("清洗目标不能覆盖源库")
    if not source.is_file():
        raise FileNotFoundError(source)
    if target.exists():
        raise FileExistsError(f"目标库已存在，拒绝覆盖: {target}")
    records = _read_source_records(source)
    masters, redirects, audits, run_stats = _deduplicate(
        records, clusterer or HybridEntityClusterer())
    created = False
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        storage = EntitySQLiteStorage(target)
        created = True
        storage.replace_snapshot(masters, redirects)
        payload = {
            "original_count": len(records), "cleaned_count": len(masters),
            "merged_count": len(records) - len(masters),
            "redirects": redirects, "merges": audits, "run_stats": run_stats,
        }
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        if created:
            target.unlink(missing_ok=True)
        raise
    return {"original_count": len(records), "cleaned_count": len(masters),
            "merged_count": len(records) - len(masters)}


def main() -> None:
    """命令行清洗；模型参数只有显式给出时才启用。"""
    import argparse
    parser = argparse.ArgumentParser(description="EntityLib 只读聚簇清洗")
    parser.add_argument("old_db")
    parser.add_argument("new_db")
    parser.add_argument("report_json")
    parser.add_argument("--judge-model", default="", help="如 qwen3.5:0.8b；不指定则仅 L1 自动合并")
    parser.add_argument("--embed-model", default="", help="支持 /api/embed 的真实向量模型")
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11434")
    args = parser.parse_args()
    clusterer = HybridEntityClusterer()
    if args.judge_model or args.embed_model:
        from .ollama import OllamaClient, OllamaEmbedder, OllamaEntityJudge
        judge = (OllamaEntityJudge(client=OllamaClient(args.judge_model, args.ollama_url))
                 if args.judge_model else None)
        embedder = (OllamaEmbedder(client=OllamaClient(args.embed_model, args.ollama_url))
                    if args.embed_model else None)
        clusterer = HybridEntityClusterer(embedder=embedder, judge_llm=judge)
    print(json.dumps(clean_and_migrate_db(
        args.old_db, args.new_db, args.report_json, clusterer), ensure_ascii=False))


if __name__ == "__main__":
    main()
