# 药用玻璃瓶口型查询改写与相容性词典契约规范

## 1. 数据结构与字段契约

### 1.1 分词切分单元 (`MouthToken`)
| 字段 | 类型 | 约束与说明 |
|---|---|---|
| `text` | `str` | 清洗归一化后的文本片段（NFKC 半角化、去除零宽字符） |
| `raw_slice` | `str` | 按 `[char_start:char_end]` 从原始字符串截回的原汁片段 |
| `char_start` / `char_end` | `int` | 原始 Unicode 字符串半开区间 `[char_start, char_end)` |
| `byte_start` / `byte_end` | `int` | 原始 UTF-8 字节序列半开区间 `[byte_start, byte_end)`，满足 `raw_bytes[byte_start:byte_end].decode("utf-8") == raw_slice` |
| `token_kind` | `str` | 枚举：`CAPACITY`、`NECK_FINISH`、`GLASS_ALIAS`、`VIAL_FORM`、`DRUG_CONTEXT`、`TERM` |

### 1.2 玻璃材质规范档案 (`CanonicalGrade`)
- `canonical_id`: `USP_TYPE_I_BORO_50` | `YBB_BORO_70_LOW` | `USP_TYPE_II_TREATED_SODA` | `USP_TYPE_III_SODA_LIME`
- `hydrolytic_class`: 整型 `1 | 2 | 3`（数值越小耐水耐酸碱抗脱片能力越强）
- `thermal_expansion_ppm`: `Decimal` 字符串（如 `"5.0"`、`"7.0"`、`"9.0"`）
- `ph_min` / `ph_max`: `Decimal` 精度保留 2 位小数

### 1.3 改写树与脱片阻断单 (`RewriteTreeResult` / `DelaminationBlockTicket`)
- 合法改写边必须满足 `dst_hydrolytic_class <= src_hydrolytic_class`；若出现 `dst_hydrolytic_class > src_hydrolytic_class`，生成 `DelaminationBlockTicket` 并标记错误码 `ERR_DELAMINATION_DOWNGRADE`。
- `config_hash`: 64 位小写十六进制 SHA-256 摘要，覆盖当前生效词典全部材质规则、pH 窗口、同义边与校准参数。

## 2. 核心数学公式与数值容限

### 2.1 平移 LogSumExp 与温度缩放 Softmax
给定候选分数向量 $z \in \mathbb{R}^K$ 与温度参数 $T > 0$，先计算最大稳定平移项：
$$m = \max_{1 \le i \le K} \frac{z_i}{T}$$
$$\text{LogSumExp}_T(z) = m + \ln \sum_{i=1}^{K} \exp\left(\frac{z_i}{T} - m\right)$$
$$p_i = \frac{\exp\left(\frac{z_i}{T} - m\right)}{\sum_{j=1}^{K} \exp\left(\frac{z_j}{T} - m\right)}$$
- 与 `Decimal` 高精度参考实现的最大绝对误差容限：$\text{atol} < 10^{-6}$。
- 概率向量按 `Decimal("1e-12")` 量化后采用最大余额法补齐尾差，严格满足 $\sum_{i=1}^{K} p_i = \text{Decimal}("1.000000000000")$。

### 2.2 Helmholtz 自由能域外拒识（OOD）
$$E(z; T) = -T \cdot \text{LogSumExp}_T(z) = -T \left(m + \ln \sum_{i=1}^{K} \exp\left(\frac{z_i}{T} - m\right)\right)$$
当满足 `E(z; T) > energy_ood_threshold` 或药用包材领域有效词元数量低于 `min_domain_token_count` 时，判定为域外非药用容器查询（`is_ood = true`，原因码 `OOD_NON_PHARMA_CONTAINER`）。

### 2.3 束搜索长度归一化与序列转移约束
$$\text{NormScore}(s, L) = \frac{s}{\max(1, L)^{\alpha}}, \quad \alpha \in (0, 1]$$
束搜索扩展过程强制执行：
1. 任意连续 `no_repeat_ngram_size` 元词组不得在同一路径重复；
2. BIO 槽位标签仅允许合法转移（如 `I-VIAL` 仅可接在 `B-VIAL` 或 `I-VIAL` 之后，禁止从 `O` 或 `B-GLASS` 跃迁至 `I-VIAL`）。

## 3. 状态传播与版本号规则
1. 词典版本 `version` 为严格单调递增正整数（每次发布或回滚创建新提交事务并推进生效游标，回滚生成新操作审计记录并切换生效 `active_version` 与 `config_hash`）。
2. `BEGIN IMMEDIATE` 事务内校验 `expected_version == current_active_version`；若不一致立即回滚事务并抛出 `ERR_STALE_DICT_VERSION`。
3. 事务提交后更新内存注册中心 `config_hash`，向 `closure_syn_graph`、`pharma_compat_gate`、`vial_trace_log` 广播失效指令；下游在读取任何缓存结果前校验 `(cached_config_hash == current_config_hash)`，不匹配则强制重算。

## 4. 错误与诊断原因码表
| 错误/诊断码 | 触发条件 |
|---|---|
| `ERR_EMPTY_QUERY` | 输入查询文本为空或仅含不可见控制符 |
| `ERR_GRADE_CLASS_CONFLICT` | 并查集试图合并不同水解抗性等级的玻璃别名 |
| `ERR_CYCLE_DETECTED_BROKEN` | 同义图检测到强连通环路并已切断最低权环边 |
| `ERR_DELAMINATION_DOWNGRADE` | 试图从低水解等级号（高耐水）替换为高水解等级号（低耐水） |
| `ERR_PH_OUT_OF_RANGE` | 药液 pH 超出所选玻璃等级耐受区间 |
| `ERR_LYO_UNSUPPORTED` | 冻干制剂匹配到不支持冻干热冲击的抗裂等级 |
| `ERR_CLOSURE_DIAMETER_MISMATCH` | 瓶口标称直径（如 13mm）与请求胶塞直径（如 20mm）冲突 |
| `OOD_NON_PHARMA_CONTAINER` | Helmholtz 自由能超限或无药用包材词元触发域外拒识 |
| `ERR_STALE_DICT_VERSION` | 词典发布/回滚传入过期 `expected_version` |
| `ERR_MATERIAL_EVIDENCE_MISSING` | 采购号下没有覆盖该规格的生效材质补证，候选保留但禁止以默认等级认定相容 |
| `ERR_MATERIAL_GRADE_UNRESOLVABLE` | 补证所载材质别名无法在当前生效词典归一，补证不予受理 |
| `ERR_EVIDENCE_NOT_FOUND` | 撤回操作引用了不存在的材质补证记录 |
| `ERR_STALE_RECOMMENDATION_FENCED` | 改写请求出示的推荐 id 已失效或不属于当前裁定代际，被代际栅栏拦截且永不复活 |
| `WARN_READONLY_STORAGE_FALLBACK` | 目标数据库或导出目录不可写，已降级至内存缓冲 |

## 5. 材质补证台账与推荐代际不变式

### 5.1 采购号作用域的补证状态机
- 材质补证（`MaterialEvidence`）按 `procurement_no` 作用域，仅允许 `ACTIVE -> WITHDRAWN` 单向转移；撤回后记录保留用于审计，物理上不可删除、不可复活。
- 提交补证以 `(procurement_no, idempotency_key)` 唯一索引去重：同一次补证重试返回原凭据，不再产生新证据行、新推荐或新代际，仅追加 `IDEMPOTENT_REPLAY` 审计事件。

### 5.2 缺材质不默认相容
- 改写时若查询无有效材质别名且采购号下无覆盖该规格的生效补证，裁定为 `MATERIAL_UNVERIFIED`：改写候选分支照常返回，但相容性门禁返回 `MATERIAL_UNVERIFIED` 裁定（非 `ALLOWED`），`canonical_grade` 记为 `MATERIAL_UNVERIFIED`，并携带 `ERR_MATERIAL_EVIDENCE_MISSING`。
- 同义图种子在未核实时采用显式哨兵水解等级（大于全部真实等级 1..3），保证边自身的脱片降级阻断仍然生效，而不会因假定默认等级而被静默放行。

### 5.3 代际裁定与失效推荐不可复活
- 每次补证提交或撤回都在单一 `BEGIN IMMEDIATE` 事务内把该采购号的 `generation` 严格 +1，并对受影响规格执行：先把既有 ACTIVE 推荐单向置为 `INVALIDATED`，再依据当前生效补证重新裁定并生成**全新推荐 id**。
- 未核实规格不产生推荐行，只产生 `REWRITE_ADJUDICATED_UNVERIFIED` 审计事件；`list_active_recommendations` 只包含有真实裁定（`RECOMMENDED` / `INCOMPATIBLE`）的行。
- 撤回一份补证后，仅对仍被其他生效补证覆盖的规格保留推荐；失去全部依据的规格旧推荐被失效且不得沿用。
- 并发改写与迟到补证由 WAL 写锁全局串行化。改写请求可携带 `presented_recommendation_id`，若该 id 已失效或代际不匹配，事务提交 `FENCED_STALE_RECOMMENDATION` 事件后抛出 `ERR_STALE_RECOMMENDATION_FENCED`，失效 id 在任何并发/迟到记录下都不会恢复为 ACTIVE。
