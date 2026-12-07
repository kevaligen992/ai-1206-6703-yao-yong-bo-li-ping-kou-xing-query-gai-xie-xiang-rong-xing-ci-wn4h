> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 药用玻璃瓶口型查询改写与相容性词典热生效 (`glass_vial_query`)

面向药企包材采购员与制剂包装质量工程师的纯后端查询改写与相容性核验引擎。基于 Python 3.11 标准库构建，零第三方运行时依赖，支持管制/模制药用玻璃瓶口型俗称切分、硼硅玻璃材质等级等价类合并、瓶口-胶塞同义改写消环与脱片降级错代阻断、酸碱及冻干/湿热灭菌相容性门禁、Logits 温度缩放校准与域外拒识、以及基于 SQLite WAL 乐观锁的词典热发布、回滚与跨模块配置指纹失效传播。

## 核心能力

- **原位偏移保真分词 (`vial_mouth_tok`)**：处理 UTF-8 BOM、全角/半角混排、零宽字符与 Emoji 混合检索串，精确维持每个切分单元在原始文本与字节流中的 `[start, end)` 区间。
- **玻璃等级并查集归一 (`borosil_grade_norm`)**：以 USP/EP/YBB 权威等级排序为代表元裁决规则，保证 `5.0中硼硅`、`中性硼硅`、`USP Type I`、`YBB00332002` 等别名在任意合并顺序下收敛至唯一规范等级与水解抗性分级。
- **同义图消环与脱片阻断 (`closure_syn_graph`)**：使用非递归 Tarjan 强连通分量检测自动识别并打断瓶口-胶塞同义图中的环路与自引用，执行带长度归一化、重复 n-gram 拦截与合法标签转移掩码的有界束搜索，并对水解抗性降级替换（`dst_hydrolytic_class > src_hydrolytic_class`）硬阻断并生成脱片风险阻断单。
- **制剂相容性门禁 (`pharma_compat_gate`)**：校验药液 pH 耐受窗口、冻干工艺壁厚均一性、湿热灭菌热冲击及瓶口-胶塞公称直径匹配（13mm / 20mm）。
- **数值稳定校准与 OOD 拒识 (`vial_temp_cal`)**：采用极值平移 LogSumExp、温度缩放 Softmax 与 `Decimal` 最大余额归一，并计算 Helmholtz 自由能以拒识非药用包材的域外查询。
- **词典热生效与版本传播 (`vial_dict_store`)**：在 SQLite WAL + `BEGIN IMMEDIATE` 事务内执行单调版本乐观锁发布与回滚，生成 `config_hash` 并同步失效下游改写、门禁与追溯模块缓存。
- **采购号材质补证台账 (`material_evidence_ledger`)**：按采购号受理幂等材质补证（同 `idempotency_key` 重试不重复出凭据），缺材质时保留改写候选但只给 `MATERIAL_UNVERIFIED`、绝不以默认等级认定相容；补证提交/撤回在 WAL 写事务内推进单调裁定代际，由系统重新裁定各规格推荐，旧推荐单向失效且并发改写/迟到补证无法复活，并以追加式审计事件完整追溯推荐变动依据。
- **改写树与阻断单归档 (`vial_trace_log`)**：持久化每次查询改写树与脱片阻断单，支持原子写盘导出 JSON（含只读目录降级回退）。

## 快速运行

### 运行全量单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### CLI 子命令示例

```bash
# 正常与标准检索演示
PYTHONPATH=src python3 -m glass_vial_query.cli demo

# 退化输入、环路消解、极端 Logits、陈旧版本与只读回退演示
PYTHONPATH=src python3 -m glass_vial_query.cli degraded

# 单条瓶口查询改写与相容性核验
PYTHONPATH=src python3 -m glass_vial_query.cli rewrite --query "２０ｍｌ\u200b中硼硅西林瓶 20mm压盖 pH9.4 冻干"

# 查看最近追溯与阻断单
PYTHONPATH=src python3 -m glass_vial_query.cli trace --limit 5

# 强碱采购：缺证查询 -> 提交材质补证 -> 撤回补证（同 idempotency-key 重试不重复出凭据）
PYTHONPATH=src python3 -m glass_vial_query.cli evidence-submit \
  --procurement-no PO-ALKALI-01 --grade-alias "5.0中硼硅" --doc-ref COA-ALKALI-C1 \
  --specs "20ML|20mm压盖" --idempotency-key alkali-1 --ph 10.2 --lyophilization --autoclave --stopper-mm 20
PYTHONPATH=src python3 -m glass_vial_query.cli ledger --procurement-no PO-ALKALI-01
PYTHONPATH=src python3 -m glass_vial_query.cli evidence-withdraw --evidence-id EV-PO-ALKALI-01-xxxx --reason "供应商撤销背书"
```

### 启动 HTTP 服务与 Docker Compose

```bash
# 本地直接启动
PYTHONPATH=src GVQ_PORT=19203 python3 -m glass_vial_query.server

# Docker Compose 启动（宿主机 19203 -> 容器 8000）
docker compose up --build -d
curl -s http://127.0.0.1:19203/healthz
curl -s http://127.0.0.1:19203/routes
```

## HTTP API 路由

| 方法与路径 | 功能 |
|---|---|
| `GET /healthz` | 服务健康状态、当前词典版本与 `config_hash` |
| `GET /routes` | 全部可用 HTTP 路由清单 |
| `POST /api/vial/rewrite` | 执行瓶口查询改写树生成、相容性门禁与脱片风险核验 |
| `POST /api/vial/compat/publish` | 乐观锁校验并热发布新版本相容性词典，同步刷新缓存指纹 |
| `POST /api/vial/compat/rollback` | 回滚至历史词典版本并广播配置指纹失效 |
| `GET /api/vial/trace` | 查询改写追溯记录与脱片错代阻断单，支持导出与只读回退诊断 |
| `POST /api/vial/procurement/evidence/submit` | 按采购号幂等提交材质补证并重新裁定各规格推荐（单调代际） |
| `POST /api/vial/procurement/evidence/withdraw` | 撤回材质补证，由系统裁定剩余可推荐规格并失效旧推荐 |
| `GET /api/vial/procurement/ledger` | 查询采购号下补证、代际推荐与追加式审计事件链 |
