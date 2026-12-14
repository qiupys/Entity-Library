# -*- coding: utf-8 -*-
"""消歧词机制回归：正反面消歧词必须消除白银/DOGE 歧义，且不误杀。"""
import pytest

from entity_library.disambiguation import decide, is_adopted


ADDRESS_BAIYIN = {
    "boost_keywords": ["人民政府", "白银市", "甘肃", "行政区"],
    "suppress_keywords": ["白银期货", "现货白银", "沪银", "白银价格", "贵金属", "白银T+D", "白银股"],
}
CRYPTO_DOGE = {
    "boost_keywords": ["马斯克", "Meme", "币价", "代币", "Musk"],
    "suppress_keywords": ["政府效率部", "DOGE部门", "Department of Government Efficiency", "马斯克政府"],
}


def test_suppress_rejects_commodity_context_for_baiyin_address():
    assert decide(ADDRESS_BAIYIN, "沪银跌一个点一手白银空挣多少") == "suppress"
    assert not is_adopted(ADDRESS_BAIYIN, "现货白银价格走势")
    assert decide(ADDRESS_BAIYIN, "白银期货主力合约") == "suppress"


def test_boost_accepts_government_context_for_baiyin_address():
    assert decide(ADDRESS_BAIYIN, "白银市人民政府发布公告") == "boost"
    assert is_adopted(ADDRESS_BAIYIN, "甘肃白银市行政区调整")


def test_suppress_rejects_government_context_for_doge_crypto():
    assert decide(CRYPTO_DOGE, "DOGE部门政府效率部裁员") == "suppress"
    assert not is_adopted(CRYPTO_DOGE, "马斯克政府效率部 DOGE")


def test_boost_accepts_crypto_context_for_doge():
    assert decide(CRYPTO_DOGE, "Dogecoin 币价马斯克 Meme") == "boost"
    assert is_adopted(CRYPTO_DOGE, "DOGE 代币价格")


def test_neutral_never_rejects():
    # 无消歧信号时默认采纳——保守原则，不误杀。
    assert decide({}, "随便一句话") == "neutral"
    assert is_adopted({}, "随便一句话")
    assert decide({"boost_keywords": ["链上"]}, "完全没有关键词") == "neutral"
    assert is_adopted({"boost_keywords": ["链上"]}, "完全没有关键词")


def test_case_insensitive_and_substring_match():
    assert decide(CRYPTO_DOGE, "department of government efficiency 新规") == "suppress"
    assert decide({"suppress_keywords": ["Emeren"]}, "EMEREN solar") == "suppress"
