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
| `WARN_READONLY_STORAGE_FALLBACK` | 目标数据库或导出目录不可写，已降级至内存缓冲 |
