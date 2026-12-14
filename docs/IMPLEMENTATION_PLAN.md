# EntityLib + NER 解耦系统 · 实现设计与对齐文档

> 版本：v0.9.1（全称、高校分类、细类筛选与加密种子）｜基线：QP V3.8.2｜日期：2026-12-14
> 状态：M1–M9 验收通过；18,275 条正式入库；真实 embedding 仍待兼容模型。

---

## 0. 最终决策（已逐项对齐）

| # | 决策 | 结论 |
|---|------|------|
| D0 | 落点 | **桌面独立两项目**：`~/Desktop/entity_library`（EntityLib SDK）+ `~/Desktop/query_process`（NER）；agentic_search 只读参考 |
| D1 | 短码体系 | **按新规范 V3.8 九类**（O/K/C/N/A/F/M/P/X + T） |
| D2 | EntityLib 读路径 | **按规范另建 SQLite + 内存倒排**；旧实体仅抽取上市公司字段按新 schema 映射，不整体复制 |
| D3 | 包形态（**v0.5 变更**） | **EntityLib = 独立 SDK**：顶层包 `entity_library`，`pip install -e` 安装；NER 侧 `from entity_library import EntityLibService`。不再用 PEP420 / PYTHONPATH 合并 |
| D4 | NER 命名空间 | NER 保持 `qp.ner` 不变（`~/Desktop/query_process/qp/ner/`） |
| D5 | 测试 | pytest（dev）；运行时零三方依赖；NER 单测 Mock linker，零 SDK 依赖 |
| D6 | 崩溃点 | 先写回归测试再改实现（TDD 三段式） |
| D7 | 范围 | M1–M7 + M8 五类实体严格迁移；管理页面、真实词库和必要的 NER 协议透传在范围内；SFT 重标不在范围 |

> 决策时序：先提并入 agentic_search → 改桌面独立两项目 → 再把 EntityLib 提升为独立 SDK（v0.5，当前）。均以用户最后一轮为准。

---

## 1. 目录规范（三分离，硬约束）

```
~/Desktop/entity_library/                    # 项目A：EntityLib 独立 SDK
├── docs/IMPLEMENTATION_PLAN.md              # 本文
├── entity_library/                          # 【SDK 正式代码】pip 可安装顶层包
│   ├── __init__.py                          # 导出 EntityLibService 等
│   ├── models.py / normalizer.py
│   ├── storage.py / engine.py / service.py
│   └── api.py                               # FastAPI 后台（M6）
├── tests/                                   # 【测试 A】
│   ├── test_entity_lib_crud.py / test_models.py / test_normalizer.py / test_api.py
│   └── fixtures/
├── tmp/                                     # 【临时 A】.gitignore
├── pyproject.toml                           # setuptools 包配置 + dev/api extra
└── README.md

~/Desktop/query_process/                     # 项目B：NER 编解码与消歧
├── qp/ner/                                  # 【正式代码 B】保持 qp.ner
│   ├── interfaces.py / codec.py / parser.py
├── tests/                                   # 【测试 B】
│   ├── test_codec.py / test_ner_disambiguation.py
│   └── fixtures/mock_linker.py
├── tmp/ / pyproject.toml / README.md
```

**铁律**：
- `qp/` 与 `entity_library/` 内禁放 `test_*.py`；临时脚本只能落 `tmp/`。
- NER 通过 SDK import 注入：`from entity_library import EntityLibService`（pip install -e 后），非 PYTHONPATH 合并。
- NER 单测用 Mock linker，不装 SDK、不 import entity_library。
- agentic_search 只读参考，不修改、不复制其数据。

---

## 2. 极简编码原则（机械可检查）

1. 运行时零新增三方包；pytest（dev）、FastAPI/uvicorn（api extra）。
2. 单文件优先；不建抽象工厂/多余中间层。
3. 单函数 ≤ 40 行；嵌套 ≤ 2 层。
4. 只在已验证边界校验；不为想象场景加 try/except。
5. 注释只写 why；docstring 一句话职责。
6. `EntityLinkerProtocol` 是 NER 唯一抽象。
7. 命名直白；热路径避免重复归一化、N+1 查询。
8. 三目录分离；先对齐后编码。

> 已写入用户级 `MEMORY.md`，跨会话生效。

---

## 3. 三个崩溃点的修复（TDD，均已通过）

### 3.1 O(N²) 索引重建 → 批量单次重载
- 断言：批量导入 1000 条 `reload_index` == 1；单条 CRUD 走增量。
- 实现：`batch_import_jsonl` 整批只 `reload_index()` 一次。✅ 测试通过

### 3.2 rerank 信号矛盾 → 主导模态仲裁
- 断言：SOL TVL → crypto；李宁股价 → organization；歧义双写。
- 实现：`primary_modality` 单枚举 + 模型类型硬锚点 `_ANCHOR_BONUS=0.15`。✅ 测试通过

### 3.3 lru_cache 竞态 → 版本化缓存键
- 断言：并发 swap + search 100 轮无陈旧结果。
- 实现：`MemoryIndexSnapshot.version` 自增，缓存键含 version。✅ 测试通过

---

## 4. 测试方案（已落地）

| 项目 | 文件 | 覆盖 |
|---|---|---|
| A | `tests/test_entity_lib_crud.py` | 单类隔离 CRUD、别名增删、批量重载次数、并发快照（3.1/3.3） |
| A | `tests/test_models.py` `test_normalizer.py` | 模型往返、双键展开 |
| A | `tests/test_api.py` | /entities CRUD、/link、/link/type |
| B | `tests/test_ner_disambiguation.py` | BOA 不拆、SOL TVL、李宁重分桶、歧义双写（3.2） |
| B | `tests/test_codec.py` | 9+1 短码往返、防幻觉 |

SDK 桥接验证：query_process 侧 `from entity_library import EntityLibService` 注入 NERParser 跑通。

---

## 5. 任务状态（M1–M5 完成，M6 进行中）

- **M1 ✅** 骨架 + models/normalizer（8 测试通过）
- **M2 ✅** storage/engine/service + 3.1/3.3（12 测试通过）
- **M3 ✅** interfaces/codec/parser + 3.2（10 测试通过）
- **M4 ✅** 两 README + SDK 桥接注入验证
- **M5 ✅** FastAPI /entities CRUD + /link（14 测试通过）
- **M6 ✅** 管理前端 + 侧栏类别统计 + 全量验收 + 红队自检（20 测试通过）

---

## 6. M6 管理前端补充设计（用户参考稿已确认方向）

- **范围**：只改 `entity_library`，不改 `query_process`；页面落 `entity_library/web/index.html`，由现有 `create_app` 在 `/` 托管。
- **交互**：8 类筛选、EID/标准名/代码/别名搜索、分页、新建/编辑/停用、别名增删、JSONL 批量导入、单类/跨类链指测试。
- **兼容**：保留 `/entities*`、`/link`；新增别名、导入和 `/link/test` 接口，不引入 `/api` 双套路由。
- **依赖**：无 Node、无 CDN、无 Alpine/Tailwind；单文件 HTML/CSS/原生 JS。上传由浏览器读取文本后以 `application/x-ndjson` 发送，避免新增 `python-multipart`。
- **视觉 token**：`shell #15333F` / `teal #167D70` / `mint #55C5B2` / `canvas #F2F6F7` / `line #E1E8E9`；系统中文字体，技术数据使用等宽数字；分类侧栏 + 实体工作区 ↔ 独立链指视图 → 原生对话框。
- **页面记忆点**：带实时数量的类别导航锚定管理范围；列表仅预览两个非 canonical 别名，完整别名收入编辑面板；链指结果以统一数据行直接对照命中类型与得分。

### M6 测试与红队门槛

1. 坏行 JSONL 在写入前整批拒绝，数据库无部分记录；合法导入只重构一次内存索引。
2. 页面脚本对所有实体字段做 HTML 转义，恶意别名不能注入 DOM；无需内联第三方脚本。
3. 所有变更后重新拉取当前筛选页，软删除立即从列表和链指消失；弹窗提交期间禁用重复写入。
4. 安装包必须包含 `web/index.html`，避免源码目录可用而 wheel 部署空白页。

## 7. M7 实体清洗、Ollama 与类型级联（用户参考稿对齐）

### 模块与边界

- `entity_library/constants.py`：8 个主管理类别 + NER 兼容 `others` 的 43 项中英 sub_type 词典；历史缺省保持 primary_type，显式未知细类回退首项，未知主类显式报错。
- `entity_library/cluster_dedup.py`：同主类桶内按优先级保留主记录；L1 同市场代码/高权重别名，L2 编辑距离，L3 可选稠密向量，L4 可选裁判。相同 EID 不能静默改写记录内容，原输入不被原地修改。
- `entity_library/ollama.py`：标准库 HTTP，适配 `/api/generate`（`think:false`）与 `/api/embed`（批量 `input`）；严格校验 YES/NO、向量数量/维度/有限值。模型/连接异常一律禁止自动合并。
- `entity_library/migrate_clean.py`：旧库 SQLite `mode=ro` 读取；目标库必须不存在；records + redirects 同事务写入，报告包含合并审计。`get` 与 CRUD 解析重定向，环检测报错。
- 前端只改 sub_type 表单与级联逻辑，保持当前视觉系统不变；others 仅用于 NER 兼容，不扩张现有 8 类管理导航。

### 量化与安全性门槛

1. 稠密向量按小批量编码，缓存形状 `(N,D)`，不分配 `(N,N)` 相似度矩阵；裁判仅裁决每条记录 Top-3 模糊候选，最坏调用 `3N`，而不是 `N²`。未配置裁判时仅 L1 键值归并，不计算模糊候选。内建离线稠密比较默认限制 10,000 条/主类，超出必须换 ANN 索引而非假装可线性扩展。
2. **合并防错**：两侧均有代码但市场或代码不同，别名相同也禁止合并；合并发生后更新 ticker/alias 反向索引，第三个同义实体仍可走 L1。
3. **故障关闭**：空向量、维度不一致、Ollama 400、裁判非严格 YES/NO 都显式报错或阻断该候选；禁止用文本哈希伪造语义向量。
4. **迁移安全**：源库只读且原记录可查；已有目标库拒绝覆盖；重定向环在 32 跳内报错；失败事务不产生半套主记录/重定向。
5. **模型实测（2026-12-14）**：本机 Ollama 0.40.22，`qwen3.5:0.8b` completion 裁判返回 NO/1.12s。原生与 OpenAI 兼容 embedding 对短文本均返回 400 上下文长度错误；在接口真实返回合規向量之前，L3 只能使用 Mock 验收，不能宣称 BGE-M3 或真实向量已可用。

### 测试与验收

新增 `tests/test_entity_pipeline.py`（11 条）：43 项类型与前端级联、L1 索引反向更新、跨市场保护、向量同义词合并、混淆主体拦截、无裁判禁止模糊合并、裁判故障关闭、迁移重定向与只读、报告失败清理、重定向环、Ollama 协议/实服务可选冒烟、query_process NER 只读桥接。query_process 只读注入验收，不修改或复制其源码。

### M7 实测结果

- 全量含真实裁判：**31 passed / 2.68s**；`ENTITYLIB_OLLAMA_LIVE=1` 打开真实模型回归。
- 实服务提示词红队：初版把人工智能/AI技术误判为 NO；少样本边界约束修复后，人工智能/AI技术=YES、宁德时代/公司全称=YES、中信证券/中信银行=NO。公司全称用例不使用提示词样例。
- 真实演示库迁移：33 条读入、32 条主记录，`METRIC_PE → MET_PE_RATIO` 通过 L1 合并；源库未改，旧 EID 重定向可读。
- 规模基准：L1 5,000 条不合并约 28.45ms；稠密+Mock 裁判 N=256/D=64 约 260.20ms，32,640 个候选对、762 次裁判，向量缓存 64KiB，未分配 256KiB 方阵。该计时不是实际 Ollama 吞吐承诺。
- 前端执行 Node 语法、43 项前后端字典一致性和 DOM 桩级联；浏览器确认 Solana 的 crypto/layer1_layer2 保留；设计审计 0.0 clean。
- embedding 的 `/api/embed`、`/v1/embeddings` 与显式 `num_ctx=4096` 均无法从本机生成模型取得向量。Ollama 官方 `bge-m3` 是 567M embedding 模型（1.2GB/8K），下载与安装需用户授权；不在本次擅自新增模型或宣称语义验收通过。

## 8. M8 Schema V3.9 与五类正式实体迁移

### 字段、状态与检索

- `EntityRecord` / `LinkCandidate` 增加 `former_names`、`historical_tickers`、`parallel_tickers`、`external_ids`、`cluster_id`，新字段向后追加，兼容旧位置参数。凭证 JSON 与原例分开存储；旧库只补列，不从 extra 盲目升格。
- 同一实体同一检索键只保留最高权重；canonical 1.0、现行 ticker 0.98、并行代码 0.95、历史代码 0.85、曾用名 0.82。CLI 数据源外部 ID 如 CIK 以 0.85 `external_id` 召回，主字段与证据仍独立。
- 顶层 `status=1` 是检索启用；`extra.listing_status` 属于证券上市业务事实。退市不跌出索引；待上市不映射成 active。
- 同市场同代码／同名字实体不自动合并，`cluster_id` 不按同尾号、跨市场同名自动构造。同名／历史名／代码撞车都能保留 Top-K。
- `storage.iter_all_active` 改为实体／别名两次批量查询，消除 18k 实体一次 reload 的 N+1；读路径统一“canonical 优先，再按 norm/type”排序，避免批读和单读序列化顺序漂移。
- 离线聚簇读写兼容新字段；去重按证据合并曾用名／历史与并行代码及来源，冲突 external_id/cluster_id 拒绝自动裁定。

### strict 输入与失败边界

- `legacy_import.py` 仅读 `entity_library_old/releases/publish/{data,index,MANIFEST.json,ci_gates.json}` 与 `releases/logical`，不碰原始抓取、LLM cache、tombstones 或未选中的类目。
- 校验发布文件 SHA256、门禁 PASS、发布／逻辑 EID 集合、canonical、record_hash、曾用名证据投影、主代码与市场、别名登记、合法 ISO 时间。
- A 股跨板历史代码以代码自身 namespace 标记，如 SH688287 的历史 BJ832317；不能把历史代码定位成当前 SH。HK 40 个并行柜台与 US 1,403 个 SEC 其他 ticker/ADR不混入历史代码；5,695 个 CIK 是 external id。
- 曾用名相同且同时间窗合并来源；同名不同合法窗口保留多条。非法窗口不交换或截断，原值、原因保留于 `extra.evidence_review_required`，目标结构化窗口留空并进入报告；这不是静默吞掉记录。
- `strict_atomic_build` 拒空集、重复 EID、先存临时库且要求全量事务成功才原子改名；覆盖已有正式库必须提供新备份路径，用 SQLite backup API 保全旧库。此接口为离线替换，运行中的服务需在替换后重启。

### 五类正式迁移实绩

| 来源 | 记录 | 映射 |
|---|---:|---|
| A 股 | 5,928 | organization / listed_company |
| 港股 | 2,733 | organization / listed_company |
| 美股 | 5,695 | organization / listed_company |
| 高校 | 3,196 | organization / unlisted_company；原 academic subtype 在 extra |
| 政府与行政 | 691 | 327 organization / regulator；31 address / province_state；333 address / city |

合计 18,243。`listing_status=active` 14,183，`delisted` 161，`source_status=pending_listing` 12；结构化曾用名 14,988，历史代码 259，并行代码 1,443，外部标识 22,116，推断簇 0。37 条 SEC 曾用名倒置时间窗全部隔离。
另有 4 组同市场现行同名、36 组跨主体共用曾用名、57 条曾用名-现行身份交叉及 1,219 条 A 股重复别名登记，均已拆类报告；重复登记去重并合并证据，不删除实体。

### NER 协议与验收

- 本轮按新协议的必要范围修改 `query_process/qp/ner/parser.py`：`_AMBIGUITY_MARGIN=0.16`，强链指与字典链指透传 `listing_status`；多候选包含市场／代码、命中类型及结构化历史属性。此处范围晚于 M6/M7 的只读约束，独立记录与回归。
- 临时全量库读取+校验 1.3516s，原子建库 0.4179s，索引重建 0.6435s，数据库 32,858,112 bytes；完整执行 2.74s，峰值驻留约 356 MiB。所有统计数据以本机实测为准，不是跨环境性能承诺。
- 实测 `三维股份` 返回现行 603033(0.925) 和曾用名 920834(0.772)，`东方明珠` 双代码，`乐视网` canonical 不变且透传 delisted；`BJ832317` 命中 historical_ticker，港股 80016 命中 parallel_ticker。
- 最终 EntityLib **39 passed + 1 个可选实服务跳过**；query_process **10 passed**。正式库 18,243 条每条实体字典与独立转换结果全部一致，没有只抽样或只比数量。
- 管理台列表支持状态标记、历史属性只读展示与结构化字段搜索；普通编辑保留所有新字段；前端脚本语法和色板审计完成。

## 9. M9 V3.9.1 名称与细分类修复

- `legacy_import._canonical` 统一改为 `full_name > full_name_en > canonical_en > short_name`；旧简称仍注册为 short_name。影响：A 股 5,928、港股 2,733、美股 4,768、高校 155、政府 613 条 canonical。
- 新增 `academic_institution`（高校/科研机构），细类总数 44。3,196 所高校移出商业公司类，保留 MOE code、原始 subtype 与证据。
- `crypto_import.py` 严格导入用户提供的 32 项种子。WBTC、stETH、GHO、USDS、USDY 等独立资产从 parallel_tickers 转为 `extra.related_assets`，不是合并或删除；全部记录保留 `seed_provenance=user_supplied_2026-12-14`。
- 单字符 ticker 默认不建索引（S/A 降噪），显式别名仍然可以召回；与旧美国股票的 8 组 name/ticker 交叉只保留多候选。
- `EntityLibService.list` 新增 sub_type 下推过滤，`stats` 返回分类聚合计数；前端细类下拉联动并与关键词、分页组合。页面 JavaScript 通过真实事件调用 8089 API 验证 organization/academic_institution=3196 和 crypto 四类数量。
- 首次读回发现 crypto 别名顺序与 SQLite 不一致，改为同一稳定序列化规则；重复执行时扣除同 EID 替换数，不能放宽全字典断言。
- 正式库 18,275 条逐记录逐字段匹配。原始备份 `data/backups/entity_lib_pre_v391_20261214_153222.db`，迁移报告 `tmp/v391_formal_migration.json`。EntityLib **42 passed + 1 个可选跳过**，query_process **10 passed**，前端设计审计 0.0。

## 10. 不在范围
- 原始词库直接覆盖清洗 / SFT 语料重标；生产部署、鉴权、限流；无真实 embedding 能力时伪造语义质量结论。
