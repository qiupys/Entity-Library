# -*- coding: utf-8 -*-
"""实体分类唯一词典：8 个主管理类别、others 兼容桶，共 44 个细类。"""
from __future__ import annotations

SUB_TYPE_TAXONOMY = {
    "organization": (
        ("listed_company", "上市公司"),
        ("unlisted_company", "未上市商业公司/独角兽"),
        ("broker_research", "券商/证券研究所"),
        ("fund_manager", "公募基金/私募资管"),
        ("regulator", "政府部门/央行/监管机构"),
        ("exchange", "交易所/自律组织"),
        ("academic_institution", "高校/科研机构"),
    ),
    "crypto": (
        ("coin_token", "公链原生币/功能代币"),
        ("stablecoin", "法币/算法稳定币"),
        ("layer1_layer2", "公链底层与二层网络"),
        ("defi_protocol", "DeFi/Web3 协议"),
        ("nft_collection", "头部 NFT 系列"),
    ),
    "instrument": (
        ("mutual_fund", "公募开放式/封闭式基金"),
        ("etf", "场内 ETF 基金"),
        ("index", "市场指数"),
        ("convertible_bond", "可转换公司债券"),
        ("gov_credit_bond", "国债/地方债/信用债"),
        ("futures_options", "期货与期权合约"),
    ),
    "name": (
        ("executive", "上市公司高管/创始人"),
        ("analyst", "卖方分析师/经济学家"),
        ("fund_person", "基金经理/知名投资人"),
        ("kol_investor", "财经博主/大V/游资"),
        ("public_figure", "政商界名流/公众人物"),
    ),
    "address": (
        ("country", "国家与主权经济体"),
        ("province_state", "省/直辖市/州"),
        ("city", "地级市/核心城市"),
        ("economic_zone", "经济区/自贸区/都市圈"),
    ),
    "metric": (
        ("financial_metric", "财务报表指标"),
        ("valuation_metric", "估值倍数指标"),
        ("market_metric", "盘面交易与资金指标"),
        ("macro_metric", "宏观经济统计指标"),
        ("onchain_metric", "区块链链上量化指标"),
    ),
    "production": (
        ("industry_sector", "标准行业板块"),
        ("product_hardware", "具体消费品/硬件设备"),
        ("commodity", "大宗商品/原材料"),
        ("tech_process", "制造工艺/基础设施技术"),
    ),
    "concept": (
        ("trading_mechanism", "市场交易与资金机制"),
        ("macro_policy", "宏观政策与监管制度"),
        ("market_event", "市场异动与风险事件"),
        ("crypto_concept", "加密与 Web3 抽象范畴"),
        ("tech_paradigm", "抽象泛科技范式"),
    ),
    "others": (
        ("financial_doc", "金融信息载体与文件"),
        ("market_board", "特色榜单与大盘统称"),
        ("corporate_action", "公司治理与常规事项"),
    ),
}


def validate_sub_type(primary_type: str, sub_type: str) -> str:
    """校验细类；未知细类回退主类默认项，未知主类拒绝入库。"""
    if primary_type not in SUB_TYPE_TAXONOMY:
        raise ValueError(f"未知 primary_type: {primary_type}")
    valid = {value for value, _label in SUB_TYPE_TAXONOMY[primary_type]}
    return sub_type if sub_type in valid else SUB_TYPE_TAXONOMY[primary_type][0][0]
