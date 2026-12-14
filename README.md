# EntityLib · 独立实体链指 SDK

金融查询理解（QP）V3.8 的 EntityLib：SQLite 持久化 CRUD + 内存倒排链指，支持单类隔离。作为**独立可安装 SDK** 供 NER 及其他项目 `import` 使用，不依赖任何 QP 包结构。

## 安装

```bash
pip install -e .             # SDK 本体（运行时零三方依赖）
pip install -e '.[dev]'      # + pytest
pip install -e '.[api]'      # + FastAPI 管理后台
```

Python ≥ 3.10。

## 快速开始

```python
from entity_library import EntityLibService

lib = EntityLibService(db_path="data/entity.db", allowed_types=["crypto"])
lib.upsert({
    "eid": "CRYPTO_SOL", "canonical": "Solana", "primary_type": "crypto",
    "sub_type": "layer1_layer2", "ticker": "SOL", "popularity": 0.96,
    "aliases": [{"text": "SOL", "alias_type": "ticker", "weight": 0.98}],
})
lib.link_single_type("SOL", entity_type="crypto")
```

## 管理后台

```bash
pip install -e '.[api]'
python3 -m entity_library.api
```

浏览器打开 <http://127.0.0.1:8088>。默认数据库为当前目录下的 `data/entity_lib.db`，可用环境变量调整：

```bash
ENTITYLIB_DB_PATH=/absolute/path/entity.db ENTITYLIB_PORT=8089 python3 -m entity_library.api
```

支持 8 类实体筛选、EID/标准名/代码/别名搜索、分页、新建/编辑/软停用、别名增删、JSONL 批量导入和单类/跨类在线链指。左侧类别导航实时显示激活数量，链指测试使用独立工作视图；页面为零 CDN、零 Node 构建的单文件 HTML/CSS/原生 JavaScript。

JSONL 使用 UTF-8 编码、每行一个实体对象，单文件上限 10 MB；任意坏行都会使整批导入失败，合法记录通过单个事务写入并只重建一次内存索引。命令行等价导入：

```bash
curl -H 'Content-Type: application/x-ndjson' --data-binary '@seed_entities.jsonl' \
  http://127.0.0.1:8088/entities/import
```

后台默认仅监听 `127.0.0.1`，当前不包含鉴权，不应直接暴露到公网。

## Schema V3.9 与五类旧库严格导入

`EntityRecord` 新增五个一等字段，均支持 SQLite 持久化、管理 API 透传和结构化证据回读：

- `former_names`：曾用名、来源、合法时间窗，召回权重 0.82。
- `historical_tickers`：明确历史／切换前代码及其自身市场，权重 0.85。
- `parallel_tickers`：港股并行柜台、美股其他 ticker／ADR，权重 0.95。
- `external_ids`：CIK、USCC、MOE code 等稳定标识，不冒充历史 ticker。
- `cluster_id`：只有明确同主体证据才能赋值，不按同名或证券代码尾号自动推断。

**`status` 仅表示词库启停。** 上市状态独立放在 `extra.listing_status`：退市股必须保持 `status=1`；待上市仅保留 `extra.source_status=pending_listing`，不写成 active。管理台展示退市／待上市标识，普通字段编辑会回写并保留全部结构化证据。

```bash
# 默认只读旧发布物，生成严格 dry-run；不创建正式库。
python3 -m entity_library.legacy_import \
  "/Users/pengyu/Desktop/entity_library_old" \
  "tmp/legacy_strict_dry_run.json"

# 检查报告后，原子写全新正式库。
python3 -m entity_library.legacy_import \
  "/Users/pengyu/Desktop/entity_library_old" \
  "tmp/legacy_formal_import.json" \
  --apply --db "/Users/pengyu/Desktop/entity_library/data/entity_lib.db"
```

本次五类共 **18,243 条**：A 股 5,928 / 港股 2,733 / 美股 5,695 / 高校 3,196 / 政府与行政 691。旧发布 `MANIFEST` SHA256、发布/逻辑 EID 与记录指纹全部校验；源数据不修改。正常 JSONL 的旧契约保持不变，五类 strict 导入不使用静默类型回退。

已有正式库默认拒绝覆盖；完整替换前需显式传入 `--backup /new/backup/path.db`，且备份路径不可存在。构建流程为同目录临时库 → `BEGIN IMMEDIATE` 单事务 → 数量核验 → 原子替换。全量替换属于离线操作，替换后应重启管理服务。

冲突时不合并实体、不独占检索。源码中 4 组同市场共名、36 组跨主体曾用名均保留。非法证据时间窗不转正、不互换；原值进入 `extra.evidence_review_required` 和报告隔离清单。本次有 37 条此类 SEC 时间窗，所有实体主体仍保留且启用。

临时全量验收实测：原子建库 0.42 秒，18,243 条内存索引重建 0.64 秒，数据库 32.86 MB，构建／读取／NER 验收合计 2.74 秒。正式库已再次做全部 18,243 条逐字典比对，内容与转换结果 100% 一致。

## 离线聚簇清洗与 Ollama

```bash
pip install -e '.[ml]'
python3 -m entity_library.migrate_clean old.db cleaned.db merge_report.json \
  --judge-model qwen3.5:0.8b
```

源库使用 SQLite `mode=ro` 只读，目标库必须不存在；主记录和 `eid_redirects` 在同一事务写入。原 EID 可通过 `EntityLibService.get(old_eid)` 查询，返回主记录及 `redirected_from`。旧 EID 的别名/字段修改与停用也会解析到主记录。

- 不指定裁判时，只有同市场代码和高权重别名等 L1 硬规则可以自动合并，无模糊候选计算。
- 指定裁判后启用编辑距离候选；裁判只返回严格 YES/NO，模型/接口异常禁止自动合并。
- 语义向量必须另传支持 `/api/embed` 的真实模型，例如 `--embed-model bge-m3`。客户端校验数量、维度和有限值，不会用文本哈希伪装向量。
- 本机 `qwen3.5:0.8b` 的裁判已实测通过；当前 Ollama/MLX 对其 embedding 请求返回 400 上下文错误，不能作为已验证的向量模型使用。

44 个 sub_type 由 `entity_library/constants.py` 校验，并在管理弹窗中按主类显示中文选项。历史缺省 sub_type 仍保持原 primary_type；显式未知细类按词典默认项归一化。

## V3.9.1 全称、高校与加密种子

- 五类旧来源统一使用 `full_name > full_name_en > canonical_en > short_name` 的标准名优先级；原名仍作为别名参与检索。3,196 所高校现在为 `organization/academic_institution`（高校/科研机构），不再归入商业公司。
- 正式库追加用户提供的 32 条加密种子：9 coin_token、2 stablecoin、13 layer1_layer2、8 defi_protocol，共 **18,275 条**。`crypto_import.py` 校验结构、权重、类型、EID 和跨库冲突，并将 WBTC、GHO 等独立资产的关系保存为 `extra.related_assets`，不冒充并行 ticker。
- 单字符 ticker 不自动建立倒排索引；其他市场的合法单字符代码仍可显式配置别名。单桶查询 `S / A` 不召回 Sonic/Vaulta，跨库不删除美股合法候选。
- 管理台新增主类 → 细类联动筛选，统计接口返回 `by_sub_type` 和分类词典。关键词继续为包含匹配，精确链指仍为归一化精确匹配，两者不应混用数量做结论。
- 正式库迁移前备份到 `data/backups/entity_lib_pre_v391_20261214_153222.db`。迁移报告位于 `tmp/v391_formal_migration.json`，18,275 条全字段读回一致。更新后访问 `http://127.0.0.1:8089/#entities`。

## 被 NER 注入

NER 在独立项目 `~/Desktop/query_process`，安装本 SDK 后直接注入，无需 PYTHONPATH 合并：

```python
from entity_library import EntityLibService   # 本 SDK
from qp.ner.parser import NERParser           # NER 项目

parser = NERParser(linker=EntityLibService(db_path="data/entity.db"))
```

## 模块

- `entity_library/` — SDK 正式代码（service/engine/storage/models/normalizer/api）
- `entity_library/web/index.html` — 管理页面，随 wheel 打包
- `tests/` — pytest 测试，含 API/管理页面回归
- `tmp/` — 临时文件（gitignore）
- `docs/IMPLEMENTATION_PLAN.md` — 设计与决策文档

## 测试

```bash
python3 -m pytest tests/ -q --basetemp=/tmp/entitylib-tests
```

`--basetemp` 用于规避本机沙箱偶发的 `tmp_path` 目录竞争。
