> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# ev_charger_recall — 充电桩多路召回与故障禁充负荷履约联动

面向新能源车主寻桩场景的纯后端（Python 3.11 零第三方依赖标准库）多路召回与履约拦截服务。系统将沿途地理网格、快充功率偏好与历史偏好三路召回，与站点实时故障停服、电网峰谷限荷配额、车型接口协议温度校准 OOD 拒识、排队充电 ETA 重排及候选守恒台账联为一体。

## 目录结构

- `src/ev_charger_recall/core/grid_state_db.py`：SQLite WAL 持久化、状态 epoch 版本管理与原子 JSON 导出
- `src/ev_charger_recall/route_grid_retriever/`（M1）：三路召回与空命中安全指标（``）
- `src/ev_charger_recall/station_channel_merger/`（M2）：Welford Z-Score/分位数校准、RRF 融合与 SNIPS 位置偏置纠偏（``, ``）
- `src/ev_charger_recall/pile_fault_barrier/`（M3）：故障优先级裁决与重叠停服窗口合并（``, ``）
- `src/ev_charger_recall/grid_load_throttler/`（M4）：半开时段 `[start, end)` 馈线限荷配额与缓存指纹失效（``, ``）
- `src/ev_charger_recall/connector_compat_gate/`（M5）：接口协议/电压匹配与温度校准 OOD 拒识（``）
- `src/ev_charger_recall/charging_eta_scorer/`（M6）：行驶/排队/降额充电总 ETA 重算与上游摘要联动缓存失效
- `src/ev_charger_recall/charger_recall_ledger/`（M7）：跨模块召回与剔除集合守恒台账与原子 JSON 导出，按 `query_id` 的寻桩单重试幂等
- `src/ev_charger_recall/reinstatement_adjudication/`（M8）：人工撤障凭证 + 弱网延迟补传预警的确定性裁定、带「复服口径」的回执、降功率观察待复检/复核告警，并串联旧遥测时序守卫、限荷 CAS 与台账重试去重
- `src/ev_charger_recall/cli.py` / `api.py`：命令行工具与 `ThreadingHTTPServer` HTTP API
- `configs/charger_recall_policy.json`：召回、融合、优先级、限荷与校准策略配置
- `sample_data/`：站点目录、正常寻桩请求、故障规则、电网限荷计划及退化场景数据

## 快速验证

### 1. 运行单元测试（Python 3.11 标准库）

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI

```bash
# 标准寻桩演示
PYTHONPATH=src python3 -m ev_charger_recall.cli demo

# 退化与异常场景验证（1e5+eps 常量方差、200倍量纲畸变、未知老旧接口 OOD、零命中、全阻断）
PYTHONPATH=src python3 -m ev_charger_recall.cli degraded

# 查看 ST-HZ-003 重叠检修窗口合并结果
PYTHONPATH=src python3 -m ev_charger_recall.cli fault --station ST-HZ-003 --merged

# 导出守恒台账 JSON
PYTHONPATH=src python3 -m ev_charger_recall.cli ledger --limit 10 --export /tmp/ev_ledger.json

# 人工撤障后弱网补传预警裁定（复服口径回执 + 旧遥测守卫 + 限荷 CAS + 台账重试去重）
PYTHONPATH=src python3 -m ev_charger_recall.cli adjudicate \
  --scenario-file sample_data/reinstatement_scenario.json \
  --receipt-out /tmp/ev_reinstatement_report.json
```

裁定主口径：有效人工撤障凭证 + 高热关联的弱网补传预警 → `DERATE_OBSERVATION_PENDING_REINSPECTION`，站点按 50% 额定功率降额观察、开复检工单与复核告警，回执 `restoration_basis.label_zh` 明确「复服口径」；活跃较新紧急停服优先维持，晚到旧遥测被隔离拒绝；并发限荷旧计划被 CAS/新鲜度守卫拒绝；同一寻桩单两次重试只落一条台账。

### 3. 启动 HTTP API 服务

```bash
PYTHONPATH=src EV_CHARGER_PORT=8000 python3 -m ev_charger_recall.api
```

### 4. Docker Compose 运行（宿主机端口 `18209` -> 容器端口 `8000`）

```bash
docker compose up --build -d
curl -s http://127.0.0.1:18209/healthz
curl -s http://127.0.0.1:18209/routes
curl -s -X POST http://127.0.0.1:18209/api/recall -H "Content-Type: application/json" -d '{}'

# 撤障 + 补传预警裁定（也可 POST /api/reinstatement/cases 提交单案例）
curl -s -X POST http://127.0.0.1:18209/api/reinstatement/scenario \
  -H "Content-Type: application/json" \
  -d "{\"scenario\": $(python3 -c 'import json;print(json.dumps(json.load(open("sample_data/reinstatement_scenario.json"))))')}"
```

新增端点：`POST /api/recall/order`（寻桩单重试幂等）、`POST /api/telemetry/ingest`（旧遥测时序守卫）、`POST /api/throttles/cas`（并发限荷 CAS）、`POST /api/reinstatement/cases` 与 `POST /api/reinstatement/scenario`（复服口径回执）。
