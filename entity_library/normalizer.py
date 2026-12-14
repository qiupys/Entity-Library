# -*- coding: utf-8 -*-
"""文本归一化与检索键展开：NFKC + 大小写 + 空格；代码后缀/英文标点多形态。"""
from __future__ import annotations

import re
import unicodedata
from typing import List

_SPACE_RE = re.compile(r"\s+")
_TICKER_SUFFIX_RE = re.compile(r"^(\d{5,6})\.(sh|sz|bj|hk)$", re.IGNORECASE)
_PREFIX_TICKER_RE = re.compile(r"^(sh|sz|bj|hk)(\d{5,6})$", re.IGNORECASE)
_PURE_CN_TICKER_RE = re.compile(r"^\d{6}$")


def split_market_ticker(raw_ticker: str, market: str = "") -> tuple[str, str]:
    """剥离可逆的市场前后缀，返回（存储代码、市场）；不推断纯代码所属市场。"""
    norm = normalize_text(raw_ticker)
    default_market = normalize_text(market).upper()
    suffix = _TICKER_SUFFIX_RE.match(norm)
    if suffix:
        return suffix.group(1), (suffix.group(2) or default_market).upper()
    prefix = _PREFIX_TICKER_RE.match(norm)
    if prefix:
        return prefix.group(2), (prefix.group(1) or default_market).upper()
    return raw_ticker.strip(), default_market


def normalize_text(text: str) -> str:
    """NFKC 折叠、转小写、压缩空白。空输入返回空串。"""
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", text).strip().lower()
    return _SPACE_RE.sub(" ", s)


def expand_alias_keys(raw_alias: str, market: str = "") -> List[str]:
    """展开等价检索键；市场代码变体只进内存，不要求重复入库。"""
    norm = normalize_text(raw_alias)
    if not norm:
        return []
    keys = {norm}
    mkt = normalize_text(market)

    suffix = _TICKER_SUFFIX_RE.match(norm)
    if suffix:
        code = suffix.group(1)
        mkt = suffix.group(2)
        keys.add(code)
        keys.add(f"{mkt}{code}")
    prefix = _PREFIX_TICKER_RE.match(norm)
    if prefix:
        code = prefix.group(2)
        mkt = prefix.group(1)
        keys.add(code)
        keys.add(f"{code}.{mkt}")
    if _PURE_CN_TICKER_RE.fullmatch(norm) and mkt in {"sh", "sz", "bj"}:
        keys.add(f"{mkt}{norm}")
        keys.add(f"{norm}.{mkt}")

    if "," in norm or ("." in norm and not suffix):
        stripped = _SPACE_RE.sub(" ", norm.replace(",", " ").replace(".", " ")).strip()
        if len(stripped) >= 2:
            keys.add(stripped)

    return sorted(keys)
