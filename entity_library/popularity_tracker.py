# -*- coding: utf-8 -*-
"""实体反馈热度：短锁聚合，后台串行刷盘、贝叶斯融合与时间衰减。"""
from __future__ import annotations

import math
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, DefaultDict, Dict, Iterable, List, Optional, Tuple, TYPE_CHECKING

if TYPE_CHECKING:
    from .service import EntityLibService


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _next_local_midnight() -> float:
    return (datetime.now() + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0).timestamp()


class PopularityTracker:
    """后台反馈闭环；record_* 热路径不执行 SQL 或索引重建。"""

    def __init__(self, service: "EntityLibService", flush_threshold: int = 200,
                 prior_alpha: float = 20.0, prior_ctr: float = 0.15,
                 flush_interval_seconds: float = 300.0,
                 decay_factor: float = 0.95, background: bool = False) -> None:
        if flush_threshold < 1 or flush_interval_seconds <= 0:
            raise ValueError("flush_threshold 必须 >=1，flush_interval_seconds 必须 >0")
        if prior_alpha <= 0 or not 0 <= prior_ctr <= 1 or not 0 < decay_factor <= 1:
            raise ValueError("贝叶斯先验或衰减系数非法")
        self.service = service
        self.flush_threshold = int(flush_threshold)
        self.prior_alpha = float(prior_alpha)
        self.prior_ctr = float(prior_ctr)
        self.flush_interval_seconds = float(flush_interval_seconds)
        self.decay_factor = float(decay_factor)
        self._buffer: DefaultDict[str, List[int]] = defaultdict(lambda: [0, 0])
        self._pending_events = 0
        self._lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._wakeup = threading.Event()
        self._stop = threading.Event()
        self._worker: Optional[threading.Thread] = None
        self._last_max_imp: Optional[float] = None
        self.last_flushed_at = ""
        self.last_decay_at = ""
        self.last_error = ""
        self.last_updated = 0
        self.last_dropped_events = 0
        if background:
            self.start()

    @staticmethod
    def _validate_count(count: int) -> int:
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 10000:
            raise ValueError("count 必须是 1..10000 的整数")
        return count

    def _record(self, eid: str, count: int, offset: int) -> None:
        count = self._validate_count(count)
        if not isinstance(eid, str) or not eid.strip():
            raise ValueError("eid 不能为空")
        should_wake = False
        with self._lock:
            self._buffer[eid.strip()][offset] += count
            self._pending_events += count
            should_wake = self._pending_events >= self.flush_threshold
        if should_wake:
            # 只原子置位；不在这段请求线程里刷 SQLite 或热重载。
            self._wakeup.set()

    def record_impression(self, eid: str, count: int = 1) -> None:
        self._record(eid, count, 0)

    def record_click(self, eid: str, count: int = 1) -> None:
        self._record(eid, count, 1)

    def status(self) -> Dict[str, Any]:
        with self._lock:
            pending = self._pending_events
            pending_entities = len(self._buffer)
        with self.service.storage._connect() as conn:
            stats = conn.execute("SELECT COUNT(*),COALESCE(SUM(impressions),0),COALESCE(SUM(clicks),0),"
                                 "COALESCE(SUM(offline_impressions),0),COALESCE(SUM(offline_clicks),0) "
                                 "FROM entity_stats").fetchone()
        return {
            "pending_events": pending, "pending_entities": pending_entities,
            "background_running": bool(self._worker and self._worker.is_alive()),
            "last_updated": self.last_updated, "last_dropped_events": self.last_dropped_events,
            "last_flushed_at": self.last_flushed_at, "last_decay_at": self.last_decay_at,
            "last_error": self.last_error, "tracked_entities": int(stats[0]),
            "online_impressions": float(stats[1]), "online_clicks": float(stats[2]),
            "offline_impressions": float(stats[3]), "offline_clicks": float(stats[4]),
        }

    def _resolve_buffer(self, snapshot: Dict[str, List[int]]) -> Tuple[Dict[str, List[int]], int]:
        resolved: DefaultDict[str, List[int]] = defaultdict(lambda: [0, 0])
        dropped = 0
        for eid, (impressions, clicks) in snapshot.items():
            canonical = self.service.storage.resolve_eid(eid)
            record = self.service.storage.get_by_eid(canonical) if canonical else None
            if not record or record.status != 1:
                dropped += impressions + clicks
                continue
            resolved[canonical][0] += impressions
            resolved[canonical][1] += clicks
        return dict(resolved), dropped

    def _restore_buffer(self, snapshot: Dict[str, List[int]]) -> None:
        with self._lock:
            for eid, (impressions, clicks) in snapshot.items():
                self._buffer[eid][0] += impressions
                self._buffer[eid][1] += clicks
                self._pending_events += impressions + clicks

    def _compute_new_popularity(self, base_pop: float, impressions: float,
                                clicks: float, max_log_imp: float) -> float:
        impressions = max(0.0, float(impressions))
        clicks = max(0.0, float(clicks))
        # 外部点击即使没有对应曝光，也不能产生 >100% 的伪 CTR。
        effective_impressions = max(impressions, clicks)
        smooth_ctr = ((clicks + self.prior_alpha * self.prior_ctr)
                      / (effective_impressions + self.prior_alpha))
        ctr_score = min(1.0, smooth_ctr / 0.45)
        imp_score = min(1.0, math.log1p(impressions) / max_log_imp if max_log_imp > 0 else 0.0)
        final = 0.55 * min(1.0, max(0.0, base_pop)) + 0.25 * imp_score + 0.20 * ctr_score
        return round(min(0.999, max(0.05, final)), 4)

    def _stat_rows(self, conn, eids: Optional[Iterable[str]] = None):
        params: List[str] = []
        where = ""
        if eids is not None:
            keys = list(eids)
            if not keys:
                return []
            where = f" WHERE e.eid IN ({','.join('?' for _ in keys)})"
            params = keys
        return conn.execute("""
            SELECT e.eid,e.base_popularity,s.impressions,s.clicks,
                   s.offline_impressions,s.offline_clicks
            FROM entity_stats AS s JOIN entities AS e ON e.eid=s.eid
        """ + where, params).fetchall()

    def _updates(self, conn, eids: Optional[Iterable[str]] = None) -> Tuple[List[Tuple[float, str]], float]:
        rows = self._stat_rows(conn)
        max_imp = max((float(row["impressions"] + row["offline_impressions"]) for row in rows),
                      default=0.0)
        max_log = max(math.log1p(max_imp), math.log1p(100.0))
        updates = []
        for row in self._stat_rows(conn, eids):
            updates.append((self._compute_new_popularity(
                float(row["base_popularity"]), float(row["impressions"] + row["offline_impressions"]),
                float(row["clicks"] + row["offline_clicks"]), max_log), row["eid"]))
        if updates:
            conn.executemany("UPDATE entities SET popularity=?,updated_at=CURRENT_TIMESTAMP WHERE eid=?", updates)
        return updates, max_imp

    def flush_and_recompute(self, reload_memory: bool = True) -> int:
        if not self._flush_lock.acquire(blocking=False):
            return 0  # 另一个后台 flush 已覆盖共享缓冲区；当前请求立即返回。
        with self._lock:
            snapshot = {eid: values[:] for eid, values in self._buffer.items()}
            self._buffer.clear()
            self._pending_events = 0
        if not snapshot:
            self._flush_lock.release()
            return 0
        try:
            resolved, dropped = self._resolve_buffer(snapshot)
            with self.service.storage._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                for eid, (impressions, clicks) in resolved.items():
                    conn.execute("""
                        INSERT INTO entity_stats (eid,impressions,clicks,last_active_at)
                        VALUES (?,?,?,CURRENT_TIMESTAMP)
                        ON CONFLICT(eid) DO UPDATE SET
                            impressions=impressions+excluded.impressions,
                            clicks=clicks+excluded.clicks,last_active_at=CURRENT_TIMESTAMP
                    """, (eid, impressions, clicks))
                if resolved:
                    # 全局曝光归一化变化会影响所有已有实体；在低频后台批次里统一重算。
                    updates, max_imp = self._updates(conn)
                    self._last_max_imp = max_imp
                else:
                    updates = []
            self.last_updated = len(updates)
            self.last_dropped_events = dropped
            self.last_flushed_at = _utc_now()
            self.last_error = ""
        except Exception as exc:
            self._restore_buffer(snapshot)
            self.last_error = f"flush_rolled_back: {exc}"
            raise
        finally:
            self._flush_lock.release()
        if reload_memory and updates:
            try:
                self.service.reload_index()
            except Exception as exc:
                # 数据库已提交，不回填计数，避免失败重试导致事件翻倍。
                self.last_error = f"flush_committed_index_reload_failed: {exc}"
                raise
        return len(updates)

    def recompute_all(self, reload_memory: bool = True) -> int:
        with self._flush_lock:
            with self.service.storage._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                updates, self._last_max_imp = self._updates(conn)
            self.last_updated = len(updates)
            self.last_error = ""
        if reload_memory and updates:
            self.service.reload_index()
        return len(updates)

    def apply_daily_decay(self, decay_factor: Optional[float] = None,
                          reload_memory: bool = True) -> int:
        factor = self.decay_factor if decay_factor is None else float(decay_factor)
        if not 0 < factor <= 1:
            raise ValueError("decay_factor 必须在 (0,1]")
        self.flush_and_recompute(reload_memory=reload_memory)
        with self._flush_lock:
            with self.service.storage._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                changed = conn.execute("""
                    UPDATE entity_stats SET impressions=impressions*?,clicks=clicks*?,
                        offline_impressions=offline_impressions*?,offline_clicks=offline_clicks*?,
                        last_decay_at=CURRENT_TIMESTAMP
                """, (factor, factor, factor, factor)).rowcount
                if changed:
                    updates, self._last_max_imp = self._updates(conn)
                else:
                    updates = []
            self.last_decay_at = _utc_now()
            self.last_error = ""
        if reload_memory and updates:
            self.service.reload_index()
        return len(updates)

    def start(self) -> None:
        if self._worker and self._worker.is_alive():
            return
        self._stop.clear()
        self._worker = threading.Thread(target=self._run, name="entitylib-feedback", daemon=True)
        self._worker.start()

    def _run(self) -> None:
        next_decay = _next_local_midnight()
        while not self._stop.is_set():
            timeout = max(0.0, min(self.flush_interval_seconds, next_decay - time.time()))
            self._wakeup.wait(timeout)
            if self._stop.is_set():
                break
            self._wakeup.clear()
            try:
                if time.time() >= next_decay:
                    self.apply_daily_decay()
                    next_decay = _next_local_midnight()
                else:
                    self.flush_and_recompute()
            except Exception:
                # last_error 已记录；线程保活，下一批或定时窗口可带来恢复。
                pass

    def close(self) -> None:
        self._stop.set()
        self._wakeup.set()
        if self._worker:
            self._worker.join(timeout=35.0)
            if self._worker.is_alive():
                raise RuntimeError("反馈后台线程未在 35 秒内退出")
        self.flush_and_recompute()
