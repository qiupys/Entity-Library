# -*- coding: utf-8 -*-
"""M1 回归：归一化与多形态键展开（TDD 第一段，先于实现）。"""
import pytest

from entity_library.normalizer import expand_alias_keys, normalize_text


def test_normalize_nfkc_case_space():
    assert normalize_text("  ＳＯＬ  ") == "sol"
    assert normalize_text("Bank   of\tAmerica") == "bank of america"
    assert normalize_text("") == ""


def test_expand_ticker_suffix_dual_keys():
    keys = expand_alias_keys("600030.SH")
    assert "600030.sh" in keys
    assert "600030" in keys


def test_expand_english_punct_stripped():
    keys = expand_alias_keys("Apple, Inc.")
    assert "apple, inc." in keys
    assert "apple inc" in keys


def test_expand_dedup_and_empty():
    assert expand_alias_keys("") == []
    assert len(expand_alias_keys("SOL")) == 1
