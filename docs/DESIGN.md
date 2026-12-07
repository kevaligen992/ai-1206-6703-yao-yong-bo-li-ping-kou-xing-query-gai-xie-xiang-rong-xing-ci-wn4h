# 药用玻璃瓶口型查询改写与相容性词典热生效设计文档

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐（查询改写与词典版本生效）
- 工程定位：面向药用包材检索与相容性风控的纯标准库后端引擎，将采购俗称解析、玻璃材质等级归一、图谱改写消环、耐酸碱脱片门禁、温度缩放校准与 SQLite WAL 词典热切换整合为单机零外部依赖服务。
- 目标场景：药企包材采购员与制剂包装质量工程师在查询管制/模制玻璃瓶及胶塞铝盖配合方案时，需要输出规范瓶口改写树，并在词典热更新或回滚期间实时阻断脱片降级错代与不相容组合。

## 2. 系统模块划分与调用入口
| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `vial_mouth_tok` | 原位字符与字节偏移保真分词、BOM/全角/零宽清洗 | `CLI rewrite` / `POST /api/vial/rewrite` | `src/glass_vial_query/vial_mouth_tok/` | `tests/test_vial_mouth_tok.py` |
| `borosil_grade_norm` | 基于权威层级裁决的玻璃材质并查集别名归一 | `CLI rewrite` / `POST /api/vial/rewrite` | `src/glass_vial_query/borosil_grade_norm/` | `tests/test_borosil_grade_norm.py` |
| `closure_syn_graph` | 非递归 Tarjan SCC 消环、有界束搜索与脱片降级阻断 | `CLI rewrite` / `POST /api/vial/rewrite` | `src/glass_vial_query/closure_syn_graph/` | `tests/test_closure_syn_graph.py` |
| `pharma_compat_gate` | 药液 pH 耐受、冻干、121℃ 灭菌与瓶口胶塞径向匹配门禁 | `CLI rewrite` / `POST /api/vial/rewrite` | `src/glass_vial_query/pharma_compat_gate/` | `tests/test_pharma_compat_gate.py` |
| `vial_temp_cal` | 平移 LogSumExp、温度缩放 Decimal 归一与 Helmholtz OOD 拒识 | `CLI rewrite` / `POST /api/vial/rewrite` | `src/glass_vial_query/vial_temp_cal/` | `tests/test_vial_temp_cal.py` |
| `vial_dict_store` | SQLite WAL 乐观锁词典热发布、回滚与配置指纹传播 | `POST /api/vial/compat/publish` / `rollback` | `src/glass_vial_query/vial_dict_store/` | `tests/test_vial_dict_store.py` |
| `material_evidence_ledger` | 采购号材质补证台账、幂等提交/撤回与代际栅栏推荐裁定 | `POST /api/vial/procurement/evidence/submit` / `withdraw`、`GET /api/vial/procurement/ledger` | `src/glass_vial_query/material_evidence_ledger/` | `tests/test_material_evidence_ledger.py` |
| `vial_trace_log` | 改写树与脱片阻断单持久化归档及原子 JSON 导出 | `GET /api/vial/trace` / `CLI trace` | `src/glass_vial_query/vial_trace_log/` | `tests/test_vial_trace_log.py` |

## 3. 关键边界条件与防错设计
| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 检索串含 BOM、全角字符、零宽字符与 Emoji | 归一化后切片偏移错位导致关键词定位失真 | 逐字符建立原串索引映射表与 UTF-8 字节偏移表 | `src/glass_vial_query/vial_mouth_tok/offset_lexer.py` | `tests/test_vial_mouth_tok.py` |
| 多批次导入乱序玻璃材质别名 | 合并顺序不同导致规范代表元漂移 | 并查集按权威层级与水解抗性等级固定择优合并 | `src/glass_vial_query/borosil_grade_norm/grade_union_find.py` | `tests/test_borosil_grade_norm.py` |
| 瓶口-胶塞同义图存在回边环路或自引用 | 递归拓扑排序栈溢出或束搜索陷入重复复读 | 非递归 Tarjan SCC 识别并切断最低权重环边，配合 n-gram 重复阻断与合法转移掩码 | `src/glass_vial_query/closure_syn_graph/tarjan_beam_planner.py` | `tests/test_closure_syn_graph.py` |
| 高耐水玻璃向低耐水玻璃替换 | 强碱或冻干制剂引发玻璃内壁脱片风险 | 在束搜索扩展前强校验 `dst_hydrolytic_class <= src_hydrolytic_class`，越级直接阻断并出单 | `src/glass_vial_query/closure_syn_graph/tarjan_beam_planner.py` | `tests/test_closure_syn_graph.py` |
| 极端 Logits 与非药用包材跨领域查询 | `exp` 溢出产生 `NaN/Inf`，或域外查询被高置信度误放行 | 最大值平移 LogSumExp、12 位 Decimal 最大余额归一及 Helmholtz 自由能拒识阈值 | `src/glass_vial_query/vial_temp_cal/energy_calibrator.py` | `tests/test_vial_temp_cal.py` |
| 词典并发提交陈旧版本或热切换后缓存过期 | 历史版本号覆盖最新词典，或下游沿用旧规则缓存 | SQLite `BEGIN IMMEDIATE` 校验 `expected_version`，变更 `config_hash` 并广播失效下游缓存 | `src/glass_vial_query/vial_dict_store/dict_version_manager.py` | `tests/test_vial_dict_store.py` |
| 导出目录或数据库路径不可写 | 进程抛出未捕获 `OSError` 中断服务 | 原子临时文件写入配合只读降级内存缓冲并附带诊断告警码 | `src/glass_vial_query/core/vial_wal_store.py` | `tests/test_vial_trace_log.py` |

## 4. 核心一致性与工程不变式
- **版本单调与指纹传播一致性**：词典每次发布或回滚均在 SQLite WAL 单一写事务内推进版本号并计算规范化 JSON 的 SHA-256 `config_hash`，随后立即通过注册中心失效 `closure_syn_graph`、`pharma_compat_gate` 与 `vial_trace_log` 的缓存，禁止跨版本陈旧结果复用。
- **概率总和与阻断确定性**：温度缩放概率使用 `Decimal` 量化并以最大余额法调整误差，保证 `sum(probs) == Decimal("1.000000000000")`；同义改写消环与并查集归一对输入顺序完全置换不变。
- **跨模块边界隔离**：各业务子包仅通过 `contracts.py` 与 `service.py` 暴露契约，禁止跨模块引用私有算法实现，依赖图保持严格无环。
- **材质补证与推荐代际一致性**：补证仅按采购号作用域幂等受理（同 `idempotency_key` 重试不重复出凭据），缺材质时保留候选但只给 `MATERIAL_UNVERIFIED` 而非默认等级相容；每次补证/撤回在 WAL 写事务内推进单调 `generation`，旧推荐单向 `INVALIDATED` 并由系统重新裁定生成新 id，并发改写与迟到补证经写锁串行化，代际栅栏确保失效推荐永不复活，全部变动通过 `ledger_events` 可追溯。

## 5. 当前范围与运行边界
- 纯 Python 3.11 标准库离线自足运行，不依赖第三方机器学习框架、外部向量库或联网词典服务。
- 当前版本面向管制与模制注射剂西林瓶及配套胶塞铝盖规格；暂不覆盖预灌封玻璃注射器针头焊接工艺及塑料输液软袋材料评估。
