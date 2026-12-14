# -*- coding: utf-8 -*-
"""FastAPI 管理后台：单文件页面、实体 CRUD、JSONL 导入与链指。"""
from __future__ import annotations

import json
import os
from collections import Counter
from contextlib import asynccontextmanager
from importlib import resources
from typing import Any, Dict, List, Literal, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from .models import EntityRecord
from .popularity_tracker import PopularityTracker
from .constants import SUB_TYPE_TAXONOMY
from .crypto_import import normalize_crypto_payload
from .service import EntityLibService

_MAX_IMPORT_BYTES = 10 * 1024 * 1024
_ENTITY_TYPES = ("organization", "crypto", "instrument", "name",
                 "address", "metric", "production", "concept")


class AliasPayload(BaseModel):
    text: str = Field(..., min_length=1)
    alias_type: str = Field(default="short_name", min_length=1)
    weight: float = Field(default=0.95, ge=0.0, le=1.0)


class LinkTestPayload(BaseModel):
    text: str = Field(..., min_length=1)
    entity_type: Optional[str] = None
    top_k: int = Field(default=5, ge=1, le=20)


class FeedbackPayload(BaseModel):
    eid: str = Field(..., min_length=1, max_length=256)
    event_type: Literal["click", "impression"] = "click"
    count: int = Field(default=1, ge=1, le=1000)


def _parse_jsonl(body: bytes) -> List[EntityRecord]:
    if len(body) > _MAX_IMPORT_BYTES:
        raise HTTPException(413, "JSONL 文件不能超过 10 MB")
    try:
        lines = body.decode("utf-8").splitlines()
    except UnicodeDecodeError as exc:
        raise HTTPException(400, "文件必须使用 UTF-8 编码") from exc
    records = []
    for line_number, line in enumerate(lines, start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            payload = json.loads(line)
            if (isinstance(payload, dict) and payload.get("primary_type") == "crypto"
                    and payload.get("market") == "CRYPTO"
                    and "external_ids" in payload and "parallel_tickers" in payload):
                payload = normalize_crypto_payload(payload)
            records.append(EntityRecord.from_dict(payload))
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(400, f"第 {line_number} 行解析失败: {exc}") from exc
    return records


def create_app(db_path: str = "data/entity_lib.db",
               allowed_types: Optional[List[str]] = None,
               feedback_background: bool = False,
               feedback_flush_threshold: int = 200,
               feedback_flush_interval_seconds: float = 300.0) -> FastAPI:
    feedback: Optional[PopularityTracker] = None

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        yield
        if feedback is not None:
            feedback.close()

    app = FastAPI(title="EntityLib 管理后台", version="0.3.0", lifespan=lifespan)
    svc = EntityLibService(db_path=db_path, allowed_types=allowed_types)
    feedback = PopularityTracker(svc, flush_threshold=feedback_flush_threshold,
        flush_interval_seconds=feedback_flush_interval_seconds, background=feedback_background)
    app.state.entity_service = svc
    app.state.entity_feedback = feedback

    def record_impressions(hits: List[Dict[str, Any]]) -> None:
        for hit in hits:
            feedback.record_impression(hit["eid"])

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def admin_page():
        page = resources.files("entity_library").joinpath("web/index.html")
        return HTMLResponse(page.read_text(encoding="utf-8"),
                            headers={"Cache-Control": "no-store"})

    @app.post("/entities")
    def upsert(payload: Dict[str, Any]):
        try:
            data = dict(payload)
            # 人工编辑“热度先验”时更新静态基准，而不是被下一次反馈重算覆盖。
            if "base_popularity" not in data and "popularity" in data:
                data["base_popularity"] = data["popularity"]
            return svc.upsert(data).to_dict()
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/entities/stats")
    def entity_stats():
        stats = svc.stats()
        stats["by_type"] = {name: stats["by_type"].get(name, 0) for name in _ENTITY_TYPES}
        stats["taxonomy"] = {key: [{"value": value, "label": label}
                                      for value, label in values]
                             for key, values in SUB_TYPE_TAXONOMY.items() if key in _ENTITY_TYPES}
        return stats

    @app.get("/entities/{eid}")
    def get(eid: str):
        rec = svc.get(eid)
        if not rec:
            raise HTTPException(404, "entity not found")
        return rec

    @app.get("/entities")
    def list_entities(primary_type: Optional[str] = None, keyword: Optional[str] = None,
                      sub_type: Optional[str] = None,
                      limit: int = Query(default=50, ge=1, le=200),
                      offset: int = Query(default=0, ge=0)):
        total, items = svc.list(primary_type, keyword, limit, offset, sub_type=sub_type)
        return {"total": total, "items": items}

    @app.patch("/entities/{eid}")
    def update(eid: str, fields: Dict[str, Any]):
        if not svc.update_fields(eid, **fields):
            raise HTTPException(404, "entity not found")
        return svc.get(eid)

    @app.delete("/entities/{eid}")
    def delete(eid: str, soft: bool = True):
        if not svc.delete(eid, soft=soft):
            raise HTTPException(404, "entity not found")
        return {"eid": eid, "deleted": True}

    @app.post("/entities/{eid}/aliases")
    def add_alias(eid: str, payload: AliasPayload):
        try:
            if not svc.add_alias(eid, payload.text.strip(), payload.alias_type.strip(), payload.weight):
                raise HTTPException(400, "别名无效或实体不存在")
            return svc.get(eid)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.delete("/entities/{eid}/aliases")
    def remove_alias(eid: str, text: str = Query(..., min_length=1)):
        if not svc.remove_alias(eid, text):
            raise HTTPException(404, "alias not found")
        return svc.get(eid)

    @app.post("/entities/import")
    async def import_jsonl(request: Request):
        records = _parse_jsonl(await request.body())
        imported = svc.storage.bulk_upsert(records)
        indexed = svc.reload_index()
        return {"status": "ok", "imported": imported, "total_active_indexed": indexed}

    @app.post("/link/test")
    def link_test(payload: LinkTestPayload):
        text = payload.text.strip()
        if not text:
            raise HTTPException(422, "测试文本不能为空")
        hits = (svc.link_single_type(text, payload.entity_type, payload.top_k)
                if payload.entity_type else svc.search_topk(text, top_k=payload.top_k))
        record_impressions(hits)
        return {"query": text, "entity_type": payload.entity_type or "ALL", "hits": hits}

    @app.get("/link")
    def link(text: str, top_k: int = Query(default=5, ge=1, le=20)):
        hits = svc.search_topk(text, top_k=top_k)
        record_impressions(hits)
        return hits

    @app.get("/link/type")
    def link_type(text: str, entity_type: str, top_k: int = Query(default=3, ge=1, le=20)):
        hits = svc.link_single_type(text, entity_type, top_k=top_k)
        record_impressions(hits)
        return hits

    @app.post("/feedback", status_code=202)
    def report_feedback(payload: FeedbackPayload):
        eid = payload.eid.strip()
        resolved = svc.storage.resolve_eid(eid)
        record = svc.storage.get_by_eid(resolved) if resolved else None
        if not record or record.status != 1:
            raise HTTPException(404, "实体不存在或未激活")
        try:
            if payload.event_type == "click":
                feedback.record_click(resolved, payload.count)
            else:
                feedback.record_impression(resolved, payload.count)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"status": "accepted", "event_type": payload.event_type,
                "eid": resolved, "count": payload.count}

    @app.get("/feedback/status")
    def feedback_status():
        return feedback.status()

    @app.post("/feedback/flush")
    def flush_feedback():
        return {"status": "ok", "updated": feedback.flush_and_recompute()}

    @app.post("/feedback/decay")
    def decay_feedback():
        return {"status": "ok", "updated": feedback.apply_daily_decay()}

    return app


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(create_app(os.getenv("ENTITYLIB_DB_PATH", "data/entity_lib.db"),
        feedback_background=True,
        feedback_flush_threshold=int(os.getenv("ENTITYLIB_FEEDBACK_FLUSH_THRESHOLD", "200")),
        feedback_flush_interval_seconds=float(os.getenv("ENTITYLIB_FEEDBACK_FLUSH_INTERVAL", "300"))),
                host=os.getenv("ENTITYLIB_HOST", "127.0.0.1"),
                port=int(os.getenv("ENTITYLIB_PORT", "8088")))
