# -*- coding: utf-8 -*-
"""EntityLib 门面：存储 CRUD + 内存链指 + 索引热重载。"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .engine import EntityLinkEngine, MemoryIndexSnapshot
from .models import AliasItem, EntityRecord
from .normalizer import expand_alias_keys, normalize_text
from .storage import EntitySQLiteStorage


class EntityLibService:
    """
    对外统一入口：
    1. allowed_types 支持只加载指定类别，实现单类独立部署。
    2. 任何 CRUD 后自动刷新内存索引；批量入库只刷新一次（崩溃点 3.1）。
    """

    def __init__(self, db_path: str | Path = "data/entity_lib.db",
                 allowed_types: Optional[Sequence[str]] = None,
                 auto_reload: bool = True) -> None:
        self.storage = EntitySQLiteStorage(db_path=db_path)
        self.allowed_types = set(allowed_types) if allowed_types else None
        self.auto_reload = auto_reload
        self.engine = EntityLinkEngine()
        self.reload_index()

    def reload_index(self) -> int:
        """从存储重建倒排索引并原子切换。"""
        def _records() -> Iterable[EntityRecord]:
            for rec in self.storage.iter_all_active():
                if self.allowed_types and rec.primary_type not in self.allowed_types:
                    continue
                yield rec
        snap = MemoryIndexSnapshot.build_from_records(_records())
        self.engine.swap_snapshot(snap)
        return len(snap.docs)

    # ---------------- 链指 ----------------
    def link_single_type(self, text: str, entity_type: str,
                         top_k: int = 3) -> List[Dict[str, Any]]:
        return [c.to_dict() for c in self.engine.link_by_type(text, entity_type, top_k)]

    def search_topk(self, text: str, types: Optional[Sequence[str]] = None,
                    top_k: int = 5) -> List[Dict[str, Any]]:
        return [c.to_dict() for c in self.engine.search_topk(text, types, top_k)]

    # ---------------- CRUD ----------------
    def upsert(self, data: Dict[str, Any] | EntityRecord) -> EntityRecord:
        rec = data if isinstance(data, EntityRecord) else EntityRecord.from_dict(data)
        self.storage.upsert_entity(rec)
        if self.auto_reload:
            self.reload_index()
        return rec

    def batch_import_jsonl(self, path: str | Path) -> int:
        """批量导入：整批只重载一次索引。"""
        count = self.storage.import_from_jsonl(path)
        if self.auto_reload:
            self.reload_index()
        return count

    def get(self, eid: str) -> Optional[Dict[str, Any]]:
        resolved = self.storage.resolve_eid(eid)
        rec = self.storage.get_by_eid(resolved) if resolved else None
        if not rec:
            return None
        result = rec.to_dict()
        if resolved != eid:
            result["redirected_from"] = eid
        return result

    def list(self, primary_type: Optional[str] = None, keyword: Optional[str] = None,
             limit: int = 50, offset: int = 0, sub_type: Optional[str] = None,
             ) -> Tuple[int, List[Dict[str, Any]]]:
        # 主类和细类下推到 SQL；关键词仍需扫描结构化历史字段。
        records = [r for r in self.storage.iter_all_active(primary_type, sub_type)]
        if keyword:
            kw = keyword.casefold()
            records = [
                r for r in records
                if kw in r.eid.casefold() or kw in r.canonical.casefold()
                or any(kw in key for key in expand_alias_keys(r.ticker, r.market))
                or any(kw in a.text.casefold() for a in r.aliases)
                or any(kw in item.value.casefold() for item in r.former_names)
                or any(kw in key for item in r.historical_tickers
                       for key in expand_alias_keys(item.value, item.market))
                or any(kw in key for item in r.parallel_tickers
                       for key in expand_alias_keys(item.value, item.market))
                or any(kw in text.casefold() for text in r.external_ids)
                or any(kw in text.casefold() for text in r.external_ids.values())
            ]
        total = len(records)
        return total, [r.to_dict() for r in records[offset:offset + limit]]

    def stats(self) -> Dict[str, Any]:
        by_sub_type = self.storage.type_counts()
        by_type = {name: sum(values.values()) for name, values in by_sub_type.items()}
        return {"total": sum(by_type.values()), "by_type": by_type, "by_sub_type": by_sub_type}

    def add_alias(self, eid: str, text: str, alias_type: str = "short_name",
                  weight: float = 0.95) -> bool:
        resolved = self.storage.resolve_eid(eid)
        if not resolved:
            return False
        record = self.storage.get_by_eid(resolved)
        if not record:
            return False
        payload = record.to_dict()
        payload["aliases"].append(AliasItem(text, alias_type, weight).to_dict())
        cleaned = EntityRecord.from_dict(payload)
        if normalize_text(text) not in {normalize_text(alias.text) for alias in cleaned.aliases}:
            raise ValueError("该标识已由标准字段或结构化历史、并行代码自动覆盖，无需重复添加")
        self.storage.upsert_entity(cleaned)
        if self.auto_reload:
            self.reload_index()
        return True

    def remove_alias(self, eid: str, alias_text: str) -> bool:
        resolved = self.storage.resolve_eid(eid)
        ok = bool(resolved) and self.storage.remove_alias(resolved, alias_text)
        if ok and self.auto_reload:
            self.reload_index()
        return ok

    def update_fields(self, eid: str, **fields: Any) -> bool:
        resolved = self.storage.resolve_eid(eid)
        ok = bool(resolved) and self.storage.patch_entity(resolved, **fields)
        if ok and self.auto_reload:
            self.reload_index()
        return ok

    def delete(self, eid: str, soft: bool = True) -> bool:
        resolved = self.storage.resolve_eid(eid)
        ok = bool(resolved) and self.storage.delete_entity(resolved, soft=soft)
        if ok and self.auto_reload:
            self.reload_index()
        return ok
