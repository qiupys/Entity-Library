# -*- coding: utf-8 -*-
"""基于 disambiguation_hints 的上下文消歧：正反面消歧词判定。

EntityRecord.disambiguation_hints 约定两层键：
  - boost_keywords：命中则提高该候选采纳置信度（正面证据）。
  - suppress_keywords：命中则否决该候选（反面证据，优先级最高）。

设计原则（保守消歧）：
  1. 仅当 query 上下文命中 suppress_keywords 时才否决——避免无证据误杀。
  2. boost 命中给正分，无命中为 0；不因缺 boost 而否决。
  3. 词匹配大小写不敏感； substr 命中（中文/英文片段均可）。
  4. 该模块是纯函数，不依赖 Service/DB，可被链指引擎、离线 query 导入、
     NER 训练数据构建等所有下游共用，是消歧逻辑的单一事实源。

典型消歧场景（本次落地）：
  - 白银市人民政府(address) 的别名"白银"：在"白银期货/现货白银/沪银"语境
    应否决（那是贵金属 production），suppress_keywords 承载这些反面词。
  - Dogecoin(crypto) 的 ticker "DOGE"：在"政府效率部/DOGE部门"语境应否决，
    suppress_keywords 承载这些反面词。
"""
from __future__ import annotations

from typing import Any, Dict, List

BOOST_KEY = "boost_keywords"
SUPPRESS_KEY = "suppress_keywords"


def _norm(text: str) -> str:
    return (text or "").strip().lower()


def decide(hints: Dict[str, List[str]] | None, query: str) -> str:
    """返回采纳判定：'suppress' / 'boost' / 'neutral'。

    - suppress：上下文命中反面消歧词 → 否决该候选。
    - boost：未命中反面、命中正面 → 采纳（高置信）。
    - neutral：无反面命中、也无正面 → 采纳（默认，不误杀）。
    """
    ctx = _norm(query)
    hints = hints or {}
    suppress = [_norm(w) for w in (hints.get(SUPPRESS_KEY) or [])]
    boost = [_norm(w) for w in (hints.get(BOOST_KEY) or [])]
    if any(w and w in ctx for w in suppress):
        return "suppress"
    if any(w and w in ctx for w in boost):
        return "boost"
    return "neutral"


def is_adopted(hints: Dict[str, List[str]] | None, query: str) -> bool:
    """是否采纳该候选：仅 suppress 时不采纳。"""
    return decide(hints, query) != "suppress"
