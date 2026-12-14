# -*- coding: utf-8 -*-
"""SQLite 持久化：事务批量入库与精准 CRUD。"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .models import (AliasItem, EntityRecord, FormerNameItem,
                     HistoricalTickerItem, ParallelTickerItem)
from .normalizer import normalize_text

_FIELDS = ("canonical", "primary_type", "sub_type", "market", "ticker",
           "popularity", "base_popularity", "status")


class EntitySQLiteStorage:
    def __init__(self, db_path: str | Path = "data/entity_lib.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS entities (
                    eid TEXT PRIMARY KEY, canonical TEXT NOT NULL,
                    primary_type TEXT NOT NULL, sub_type TEXT NOT NULL,
                    market TEXT DEFAULT '', ticker TEXT DEFAULT '',
                    popularity REAL DEFAULT 0.5, base_popularity REAL DEFAULT 0.5,
                    status INTEGER DEFAULT 1,
                    hints_json TEXT DEFAULT '{}', extra_json TEXT DEFAULT '{}',
                    former_names_json TEXT DEFAULT '[]',
                    historical_tickers_json TEXT DEFAULT '[]',
                    parallel_tickers_json TEXT DEFAULT '[]',
                    external_ids_json TEXT DEFAULT '{}',
                    cluster_id TEXT DEFAULT '',
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS idx_entities_type ON entities(primary_type, status);
                CREATE TABLE IF NOT EXISTS entity_aliases (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    eid TEXT NOT NULL, alias_text TEXT NOT NULL,
                    norm_text TEXT NOT NULL, alias_type TEXT NOT NULL,
                    weight REAL DEFAULT 0.95,
                    source TEXT DEFAULT '',
                    FOREIGN KEY(eid) REFERENCES entities(eid) ON DELETE CASCADE,
                    UNIQUE(eid, alias_text)
                );
                CREATE INDEX IF NOT EXISTS idx_aliases_norm ON entity_aliases(norm_text);
                CREATE TABLE IF NOT EXISTS eid_redirects (
                    old_eid TEXT PRIMARY KEY, new_eid TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS idx_eid_redirects_new ON eid_redirects(new_eid);
                CREATE TABLE IF NOT EXISTS entity_stats (
                    eid TEXT PRIMARY KEY,
                    impressions REAL NOT NULL DEFAULT 0.0 CHECK(impressions >= 0),
                    clicks REAL NOT NULL DEFAULT 0.0 CHECK(clicks >= 0),
                    offline_impressions REAL NOT NULL DEFAULT 0.0 CHECK(offline_impressions >= 0),
                    offline_clicks REAL NOT NULL DEFAULT 0.0 CHECK(offline_clicks >= 0),
                    last_active_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_decay_at TIMESTAMP DEFAULT NULL,
                    FOREIGN KEY (eid) REFERENCES entities(eid) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS entity_query_batches (
                    batch_id TEXT PRIMARY KEY, source_manifest_json TEXT NOT NULL,
                    query_rows INTEGER NOT NULL, entity_mentions INTEGER NOT NULL,
                    imported_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS entity_offline_contributions (
                    batch_id TEXT NOT NULL, eid TEXT NOT NULL,
                    impressions REAL NOT NULL CHECK(impressions >= 0),
                    clicks REAL NOT NULL CHECK(clicks >= 0),
                    PRIMARY KEY(batch_id,eid),
                    FOREIGN KEY(batch_id) REFERENCES entity_query_batches(batch_id) ON DELETE CASCADE,
                    FOREIGN KEY(eid) REFERENCES entities(eid) ON DELETE CASCADE
                );
            """)
        # 旧库只升级结构，不擅自把 extra 中含义不明的数据升格。
        with self._connect() as conn:
            entity_columns = {row[1] for row in conn.execute("PRAGMA table_info(entities)")}
            for column, default in (
                ("former_names_json", "'[]'"), ("historical_tickers_json", "'[]'"),
                ("parallel_tickers_json", "'[]'"), ("external_ids_json", "'{}'"),
                ("cluster_id", "''"),
            ):
                if column not in entity_columns:
                    conn.execute(f"ALTER TABLE entities ADD COLUMN {column} TEXT DEFAULT {default}")
            if "base_popularity" not in entity_columns:
                conn.execute("ALTER TABLE entities ADD COLUMN base_popularity REAL DEFAULT NULL")
            # 只回填真正缺失的基准；0.5 本身可能是人工合法先验。
            conn.execute("UPDATE entities SET base_popularity=popularity WHERE base_popularity IS NULL")
            stats_columns = {row[1] for row in conn.execute("PRAGMA table_info(entity_stats)")}
            for column, definition in (
                ("impressions", "REAL NOT NULL DEFAULT 0.0"),
                ("clicks", "REAL NOT NULL DEFAULT 0.0"),
                ("offline_impressions", "REAL NOT NULL DEFAULT 0.0"),
                ("offline_clicks", "REAL NOT NULL DEFAULT 0.0"),
                ("last_decay_at", "TIMESTAMP DEFAULT NULL"),
            ):
                if column not in stats_columns:
                    conn.execute(f"ALTER TABLE entity_stats ADD COLUMN {column} {definition}")
            if "source" not in {row[1] for row in conn.execute("PRAGMA table_info(entity_aliases)")}:
                conn.execute("ALTER TABLE entity_aliases ADD COLUMN source TEXT DEFAULT ''")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @staticmethod
    def _upsert_with_conn(conn: sqlite3.Connection, rec: EntityRecord) -> None:
        conn.execute("""
            INSERT INTO entities (eid, canonical, primary_type, sub_type, market,
                ticker, popularity, base_popularity, status, hints_json, extra_json,
                former_names_json, historical_tickers_json, parallel_tickers_json,
                external_ids_json, cluster_id, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
            ON CONFLICT(eid) DO UPDATE SET
                canonical=excluded.canonical, primary_type=excluded.primary_type,
                sub_type=excluded.sub_type, market=excluded.market,
                ticker=excluded.ticker, popularity=excluded.popularity,
                base_popularity=excluded.base_popularity,
                status=excluded.status, hints_json=excluded.hints_json,
                extra_json=excluded.extra_json,
                former_names_json=excluded.former_names_json,
                historical_tickers_json=excluded.historical_tickers_json,
                parallel_tickers_json=excluded.parallel_tickers_json,
                external_ids_json=excluded.external_ids_json,
                cluster_id=excluded.cluster_id, updated_at=CURRENT_TIMESTAMP
        """, (rec.eid, rec.canonical, rec.primary_type, rec.sub_type,
              rec.market, rec.ticker, rec.popularity, rec.base_popularity, rec.status,
              json.dumps(rec.disambiguation_hints, ensure_ascii=False),
              json.dumps(rec.extra, ensure_ascii=False),
              json.dumps([x.to_dict() for x in rec.former_names], ensure_ascii=False),
              json.dumps([x.to_dict() for x in rec.historical_tickers], ensure_ascii=False),
              json.dumps([x.to_dict() for x in rec.parallel_tickers], ensure_ascii=False),
              json.dumps(rec.external_ids, ensure_ascii=False), rec.cluster_id))
        conn.execute("DELETE FROM entity_aliases WHERE eid=?", (rec.eid,))
        # canonical/ticker 由主表与内存索引自动生成，不再复制进物理别名表。
        alias_map = {}
        for alias in rec.aliases:
            if alias.text:
                alias_map[alias.text] = alias
        conn.executemany(
            "INSERT INTO entity_aliases (eid,alias_text,norm_text,alias_type,weight,source) VALUES (?,?,?,?,?,?)",
            [(rec.eid, a.text, normalize_text(a.text), a.alias_type, a.weight, a.source)
             for a in alias_map.values() if normalize_text(a.text)])

    def _write_records_in_tx(self, conn: sqlite3.Connection,
                             records: Iterable[EntityRecord]) -> int:
        count = 0
        for rec in records:
            self._upsert_with_conn(conn, rec)
            count += 1
        return count

    def bulk_upsert(self, records: Iterable[EntityRecord]) -> int:
        with self._connect() as conn:
            return self._write_records_in_tx(conn, records)

    def replace_snapshot(self, records: Iterable[EntityRecord], redirects: Dict[str, str]) -> None:
        """主记录与重定向同事务替换，禁止半套迁移结果。"""
        with self._connect() as conn:
            conn.execute("DELETE FROM entity_aliases")
            conn.execute("DELETE FROM eid_redirects")
            conn.execute("DELETE FROM entities")
            for rec in records:
                self._upsert_with_conn(conn, rec)
            conn.executemany("INSERT INTO eid_redirects(old_eid,new_eid) VALUES (?,?)",
                             list(redirects.items()))

    def upsert_entity(self, record: EntityRecord) -> None:
        self.bulk_upsert([record])

    def import_from_jsonl(self, path: str | Path) -> int:
        def _iter():
            with Path(path).open(encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        yield EntityRecord.from_dict(json.loads(line))
        return self.bulk_upsert(_iter())

    def _row_to_record(self, row: sqlite3.Row, aliases: List[sqlite3.Row]) -> EntityRecord:
        return EntityRecord(
            eid=row["eid"], canonical=row["canonical"],
            primary_type=row["primary_type"], sub_type=row["sub_type"],
            market=row["market"], ticker=row["ticker"],
            popularity=float(row["popularity"]), status=int(row["status"]),
            aliases=sorted(
                [AliasItem(a["alias_text"], a["alias_type"], float(a["weight"]), a["source"])
                 for a in aliases],
                key=lambda a: (a.text != row["canonical"], normalize_text(a.text), a.alias_type)),
            disambiguation_hints=json.loads(row["hints_json"] or "{}"),
            extra=json.loads(row["extra_json"] or "{}"),
            former_names=[FormerNameItem(**item) for item in
                          json.loads(row["former_names_json"] or "[]")],
            historical_tickers=[HistoricalTickerItem(**item) for item in
                                json.loads(row["historical_tickers_json"] or "[]")],
            parallel_tickers=[ParallelTickerItem(**item) for item in
                              json.loads(row["parallel_tickers_json"] or "[]")],
            external_ids=json.loads(row["external_ids_json"] or "{}"),
            cluster_id=row["cluster_id"] or "",
            base_popularity=float(row["base_popularity"]
                                  if row["base_popularity"] is not None else row["popularity"]),
        )

    def resolve_eid(self, eid: str, max_hops: int = 32) -> Optional[str]:
        """解析主 EID；脏重定向环显式报错，悬挂重定向返回 None。"""
        seen = set()
        with self._connect() as conn:
            for _ in range(max_hops):
                if eid in seen:
                    raise ValueError(f"eid redirect cycle detected at {eid}")
                seen.add(eid)
                if conn.execute("SELECT 1 FROM entities WHERE eid=?", (eid,)).fetchone():
                    return eid
                row = conn.execute(
                    "SELECT new_eid FROM eid_redirects WHERE old_eid=?", (eid,)).fetchone()
                if not row:
                    return None
                eid = row["new_eid"]
        raise ValueError(f"eid redirect exceeds {max_hops} hops")

    def get_by_eid(self, eid: str) -> Optional[EntityRecord]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM entities WHERE eid=?", (eid,)).fetchone()
            if not row:
                return None
            aliases = conn.execute(
                "SELECT alias_text,alias_type,weight,source FROM entity_aliases WHERE eid=?", (eid,)
            ).fetchall()
            return self._row_to_record(row, aliases)

    def iter_all_active(self, primary_type: Optional[str] = None,
                        sub_type: Optional[str] = None) -> Iterable[EntityRecord]:
        """两趟批量读取，避免全库热重载时每实体一次 SQL 的 N+1 开销。"""
        sql = "SELECT * FROM entities WHERE status=1"
        alias_sql = """SELECT a.eid,a.alias_text,a.alias_type,a.weight,a.source
            FROM entity_aliases AS a JOIN entities AS e ON e.eid=a.eid
            WHERE e.status=1"""
        params: List[Any] = []
        if primary_type:
            sql += " AND primary_type=?"
            alias_sql += " AND e.primary_type=?"
            params.append(primary_type)
        if sub_type:
            sql += " AND sub_type=?"
            alias_sql += " AND e.sub_type=?"
            params.append(sub_type)
        sql += " ORDER BY eid"
        alias_sql += " ORDER BY a.eid,a.id"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            grouped: Dict[str, List[sqlite3.Row]] = {}
            for alias in conn.execute(alias_sql, params):
                grouped.setdefault(alias["eid"], []).append(alias)
            for row in rows:
                yield self._row_to_record(row, grouped.get(row["eid"], []))

    def type_counts(self) -> Dict[str, Dict[str, int]]:
        """只扫描分类列，避免管理台统计时物化整个实体索引。"""
        result: Dict[str, Dict[str, int]] = {}
        with self._connect() as conn:
            rows = conn.execute("""
                SELECT primary_type,sub_type,COUNT(*) AS amount FROM entities
                WHERE status=1 GROUP BY primary_type,sub_type
            """).fetchall()
        for row in rows:
            result.setdefault(row["primary_type"], {})[row["sub_type"]] = row["amount"]
        return result

    def add_or_update_alias(self, eid: str, alias: AliasItem) -> bool:
        norm = normalize_text(alias.text)
        if not norm:
            return False
        with self._connect() as conn:
            if not conn.execute("SELECT 1 FROM entities WHERE eid=?", (eid,)).fetchone():
                return False
            conn.execute("""
                INSERT INTO entity_aliases (eid,alias_text,norm_text,alias_type,weight,source)
                VALUES (?,?,?,?,?,?)
                ON CONFLICT(eid,alias_text) DO UPDATE SET
                    norm_text=excluded.norm_text, alias_type=excluded.alias_type,
                    weight=excluded.weight, source=excluded.source
            """, (eid, alias.text, norm, alias.alias_type, alias.weight, alias.source))
            return True

    def remove_alias(self, eid: str, alias_text: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM entity_aliases WHERE eid=? AND alias_text=?", (eid, alias_text))
            return cur.rowcount > 0

    def patch_entity(self, eid: str, **fields: Any) -> bool:
        updates = {k: v for k, v in fields.items() if k in _FIELDS}
        if not updates:
            return False
        clause = ", ".join(f"{k}=?" for k in updates)
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE entities SET {clause}, updated_at=CURRENT_TIMESTAMP WHERE eid=?",
                list(updates.values()) + [eid])
            return cur.rowcount > 0

    def delete_entity(self, eid: str, soft: bool = True) -> bool:
        with self._connect() as conn:
            sql = ("UPDATE entities SET status=0, updated_at=CURRENT_TIMESTAMP WHERE eid=?"
                   if soft else "DELETE FROM entities WHERE eid=?")
            return conn.execute(sql, (eid,)).rowcount > 0


def strict_atomic_build(records: Iterable[EntityRecord], final_db_path: str | Path,
                        backup_path: Optional[str | Path] = None) -> int:
    """离线完整建库：全过程无异常才原子替换正式库。"""
    final = Path(final_db_path)
    temporary = final.with_name(final.name + ".tmp")
    if temporary.exists():
        raise FileExistsError(f"上次构建临时库仍存在，需先核查: {temporary}")
    if final.exists() and backup_path is None:
        raise FileExistsError("替换已有正式库时，必须显式指定 backup_path")
    final.parent.mkdir(parents=True, exist_ok=True)
    materialized = list(records)
    if not materialized:
        raise ValueError("strict build refuses an empty entity set")
    if len({rec.eid for rec in materialized}) != len(materialized):
        raise ValueError("strict build refuses duplicate EIDs")
    created_temporary = False
    try:
        storage = EntitySQLiteStorage(temporary)
        created_temporary = True
        with storage._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            count = storage._write_records_in_tx(conn, materialized)
            stored = conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
            if stored != count:
                raise RuntimeError(f"entity count mismatch: prepared={count}, stored={stored}")
        if final.exists():
            backup = Path(backup_path)
            if backup.resolve() == final.resolve() or backup.exists():
                raise FileExistsError(f"备份路径无效或已存在: {backup}")
            backup.parent.mkdir(parents=True, exist_ok=True)
            # SQLite 在线备份 API 保留事务一致性，不依赖 cp 时的宿主进程状态。
            with sqlite3.connect(str(final)) as source, sqlite3.connect(str(backup)) as target:
                source.backup(target)
        temporary.replace(final)
        return len(materialized)
    except Exception:
        # 只清理本函数创建的临时库；旧正式库与备份永不删除。
        if created_temporary and temporary != final:
            temporary.unlink(missing_ok=True)
        raise
