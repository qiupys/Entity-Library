# -*- coding: utf-8 -*-
"""EntityLib 领域模型：实体记录、别名、链指候选。"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .constants import validate_sub_type
from .normalizer import expand_alias_keys, normalize_text, split_market_ticker


@dataclass
class AliasItem:
    text: str
    alias_type: str = "short_name"
    weight: float = 0.95
    source: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class FormerNameItem:
    """曾用名证据；lower weight 只影响排序，不丢失候选。"""
    value: str
    alias_type: str = "former_name"
    source: str = ""
    valid_from: str = ""
    valid_to: str = ""
    weight: float = 0.82

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class HistoricalTickerItem:
    """有明确历史/切换前证据的证券代码。"""
    value: str
    market: str = ""
    source: str = ""
    valid_from: str = ""
    valid_to: str = ""
    weight: float = 0.85

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ParallelTickerItem:
    """同主体并行交易代码，与历史代码严格隔离。"""
    value: str
    market: str = ""
    ticker_role: str = "parallel"
    source: str = ""
    weight: float = 0.95

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class EntityRecord:
    eid: str
    canonical: str
    primary_type: str
    sub_type: str
    market: str = ""
    ticker: str = ""
    popularity: float = 0.5
    status: int = 1
    aliases: List[AliasItem] = field(default_factory=list)
    disambiguation_hints: Dict[str, List[str]] = field(default_factory=dict)
    extra: Dict[str, Any] = field(default_factory=dict)
    # 新字段向后追加，保持旧版位置参数调用兼容。
    former_names: List[FormerNameItem] = field(default_factory=list)
    historical_tickers: List[HistoricalTickerItem] = field(default_factory=list)
    parallel_tickers: List[ParallelTickerItem] = field(default_factory=list)
    external_ids: Dict[str, str] = field(default_factory=dict)
    cluster_id: str = ""  # 只有明确跨市场同主体证据才允许赋值。
    base_popularity: Optional[float] = None  # 静态先验与线上动态分严格分离。

    def __post_init__(self) -> None:
        if self.base_popularity is None:
            self.base_popularity = float(self.popularity)
        self.sub_type = self.sub_type or self.primary_type
        if self.sub_type == self.primary_type:
            validate_sub_type(self.primary_type, "")
            return
        self.sub_type = validate_sub_type(self.primary_type, self.sub_type)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "EntityRecord":
        aliases = [
            a if isinstance(a, AliasItem) else AliasItem(
                text=str(a.get("text", "")).strip(),
                alias_type=str(a.get("alias_type", "short_name")),
                weight=float(a.get("weight", 0.95)),
                source=str(a.get("source", "")),
            )
            for a in (data.get("aliases") or []) if str(a.get("text", "")).strip()
        ]
        former_names = [
            f if isinstance(f, FormerNameItem) else FormerNameItem(
                value=str(f.get("value", "")).strip(),
                alias_type=str(f.get("alias_type", "former_name")),
                source=str(f.get("source", "")),
                valid_from=str(f.get("valid_from") or ""),
                valid_to=str(f.get("valid_to") or ""),
                weight=float(f.get("weight", 0.82)),
            ) for f in (data.get("former_names") or [])
            if str(f.get("value", "")).strip()
        ]
        historical_tickers = [
            h if isinstance(h, HistoricalTickerItem) else HistoricalTickerItem(
                value=str(h.get("value", "")).strip(),
                market=str(h.get("market") or data.get("market") or "").strip(),
                source=str(h.get("source", "")),
                valid_from=str(h.get("valid_from") or ""),
                valid_to=str(h.get("valid_to") or ""),
                weight=float(h.get("weight", 0.85)),
            ) for h in (data.get("historical_tickers") or [])
            if str(h.get("value", "")).strip()
        ]
        parallel_tickers = [
            p if isinstance(p, ParallelTickerItem) else ParallelTickerItem(
                value=str(p.get("value", "")).strip(),
                market=str(p.get("market") or data.get("market") or "").strip(),
                ticker_role=str(p.get("ticker_role", "parallel")),
                source=str(p.get("source", "")),
                weight=float(p.get("weight", 0.95)),
            ) for p in (data.get("parallel_tickers") or [])
            if str(p.get("value", "")).strip()
        ]
        hints = data.get("disambiguation_hints") or {}
        raw_market = str(data.get("market") or "").strip()
        ticker, inferred_market = split_market_ticker(str(data.get("ticker") or ""), raw_market)
        record = cls(
            eid=str(data["eid"]).strip(),
            canonical=str(data["canonical"]).strip(),
            primary_type=str(data["primary_type"]).strip(),
            sub_type=str(data.get("sub_type") or data["primary_type"]).strip(),
            market=raw_market or inferred_market,
            ticker=ticker,
            popularity=float(data.get("popularity", hints.get("popularity", 0.5))),
            status=int(data.get("status", 1)),
            aliases=aliases,
            disambiguation_hints=hints,
            extra=dict(data.get("extra") or {}),
            former_names=former_names,
            historical_tickers=historical_tickers,
            parallel_tickers=parallel_tickers,
            external_ids={str(key): str(value) for key, value in
                          (data.get("external_ids") or {}).items()},
            cluster_id=str(data.get("cluster_id") or "").strip(),
            base_popularity=(float(data["base_popularity"])
                             if data.get("base_popularity") is not None else None),
        )
        _govern_identity_buckets(record)
        return record

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["aliases"] = [a.to_dict() if isinstance(a, AliasItem) else a for a in self.aliases]
        return d


_HISTORICAL_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,31}$")


def _keys_for_buckets(items: List[Any]) -> set[str]:
    return {key for item in items for key in expand_alias_keys(item.value, item.market)}


def _govern_identity_buckets(record: EntityRecord) -> None:
    """隔离主标识、现行名称与结构化代码，且不把普通数字名称猜成历史代码。

    只有 alias_type=historical_ticker 且形态确为代码时才自动迁移；市场前后缀
    归一化为纯代码，时间窗来自结构化证据，缺失时保持为空。
    """
    for item in record.historical_tickers:
        item.value, item.market = split_market_ticker(item.value, item.market)
    for item in record.parallel_tickers:
        item.value, item.market = split_market_ticker(item.value, item.market)

    canonical_key = normalize_text(record.canonical)
    main_ticker_keys = set(expand_alias_keys(record.ticker, record.market)) if record.ticker else set()
    historical_keys = _keys_for_buckets(record.historical_tickers)
    parallel_keys = _keys_for_buckets(record.parallel_tickers)
    external_keys = {normalize_text(value) for value in record.external_ids.values()}
    existing_history = {(normalize_text(item.market), normalize_text(item.value))
                        for item in record.historical_tickers}
    clean_aliases: List[AliasItem] = []
    seen_aliases: set[str] = set()

    for alias in record.aliases:
        norm = normalize_text(alias.text)
        if not norm or norm in seen_aliases or norm == canonical_key:
            continue
        if alias.alias_type == "historical_ticker" and _HISTORICAL_CODE_RE.fullmatch(alias.text):
            if norm in historical_keys:
                continue
            value, market = split_market_ticker(alias.text, record.market)
            history_key = (normalize_text(market), normalize_text(value))
            if history_key not in existing_history:
                record.historical_tickers.append(HistoricalTickerItem(
                    value=value, market=market,
                    source=alias.source, weight=min(alias.weight, 0.85)))
                existing_history.add(history_key)
                historical_keys.update(expand_alias_keys(value, market))
            continue
        if ((norm in main_ticker_keys and len(normalize_text(record.ticker)) >= 2)
                or norm in historical_keys or norm in parallel_keys):
            continue
        if alias.alias_type == "external_id" and norm in external_keys:
            continue
        clean_aliases.append(alias)
        seen_aliases.add(norm)

    record.aliases = clean_aliases
    unique_history: List[HistoricalTickerItem] = []
    seen_history: set[Tuple[str, str]] = set()
    for item in record.historical_tickers:
        key = (normalize_text(item.market), normalize_text(item.value))
        if key not in seen_history:
            unique_history.append(item)
            seen_history.add(key)
    record.historical_tickers = unique_history


@dataclass
class LinkCandidate:
    eid: str
    canonical: str
    primary_type: str
    sub_type: str
    matched_alias_type: str
    market: str
    ticker: str
    score: float
    popularity: float
    disambiguation_hints: Dict[str, List[str]] = field(default_factory=dict)
    extra: Dict[str, Any] = field(default_factory=dict)
    former_names: List[FormerNameItem] = field(default_factory=list)
    historical_tickers: List[HistoricalTickerItem] = field(default_factory=list)
    parallel_tickers: List[ParallelTickerItem] = field(default_factory=list)
    external_ids: Dict[str, str] = field(default_factory=dict)
    cluster_id: str = ""
    base_popularity: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
