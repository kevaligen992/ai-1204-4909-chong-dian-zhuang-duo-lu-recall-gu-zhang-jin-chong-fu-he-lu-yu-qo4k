# EV 充电桩多路召回与故障禁充负荷履约联动契约规范（SPEC）

## 1. 模块依赖 DAG

```text
M1 route_grid_retriever ──▶ M2 station_channel_merger ──┐
                                                         ├──▶ M6 charging_eta_scorer ──▶ M7 charger_recall_ledger
M3 pile_fault_barrier   ──┬──▶ M5 connector_compat_gate ─┤                                      ▲
M4 grid_load_throttler  ──┘                              └──────────────────────────────────────┘
```

- 跨模块导入仅允许引用上游模块的 `__init__.py`、`contracts.py` 或 `service.py`。
- 所有持久化共享能力由 `src/ev_charger_recall/core/grid_state_db.py` 统一以 SQLite WAL 模式提供，不向业务域泄漏底层 SQL。

## 2. 核心数据契约

### 2.1 DriverRecallQuery（寻桩请求）
- `query_id: str`：请求唯一编号
- `driver_id: str`：车主编号
- `query_ts: int`：查询时刻（Unix 秒级时间戳）
- `origin_lat, origin_lon, dest_lat, dest_lon: float`：路线起终点 WGS-84 坐标
- `corridor_radius_km: float`：沿途地理网格走廊半径（公里）
- `preferred_min_kw: float`：期望快充最低额定功率（kW）
- `required_charge_kw: float`：本次充电申请接入功率（kW）
- `battery_soc_pct, target_soc_pct, battery_capacity_kwh: float`：当前电量、目标电量与电池容量
- `vehicle_voltage_v: int`：车辆电压平台（如 `400` / `800`）
- `connector_protocol: str`：车辆物理充电接口协议（如 `GB_T_2015_DC`, `CCS2_DC`, `NACS_J3400`）

### 2.2 FaultRuleRecord（桩群故障停服规则）
- 半开生效窗 `[start_ts, end_ts)`，强制校验 `start_ts < end_ts`。
- 显式动作优先级：
  `EMERGENCY_THERMAL_CUTOFF (100)` > `OFFLINE_HEARTBEAT_LOST (85)` > `GRID_RELAY_TRIP (80)` > `SCHEDULED_MAINTENANCE (60)` > `PARTIAL_POWER_DERATE (35)` > `MANUAL_ALLOW_OVERRIDE (15)`。
- 每次写入或删除均更新 `state_epochs(domain_key='fault_barrier')` 的递增 `epoch_version` 与 `state_digest`。

### 2.3 FeederThrottleSchedule（馈线峰谷限荷计划）
- 半开生效窗 `[start_ts, end_ts)`，强制校验 `start_ts < end_ts`。
- 双维配额检查：
  - 功率余量：`available_kw = max(0, feeder_cap_kw - current_load_kw - reserve_margin_kw) >= max(required_charge_kw, default_min_charge_kw)`
  - 并发桩位：`remaining_stall_quota = max(0, max_concurrent_stalls - active_stalls) > 0`
- 每次写入均更新 `state_epochs(domain_key='grid_throttler')`，并触发缓存指纹失效。

### 2.4 RecallLedgerRecord（候选集守恒台账）
- 守恒条件：
  1. `set(playable_station_ids) ∩ set(rejected_station_ids) == ∅`
  2. `set(playable_station_ids) ∪ set(rejected_station_ids) == set(recalled_station_ids)`
  3. `playable_count + rejected_count == recalled_count`
- 拒绝归因严格按阶段先后唯一归口：`FAULT_BARRIER` → `GRID_THROTTLE` → `CONNECTOR_OOD` / `CONNECTOR_INCOMPATIBLE`。
- 导出文件通过同目录临时文件写入 + `fsync` + `os.replace` 保证原子落盘，并附带 `export_checksum`。

## 3. CLI 与 HTTP API 契约

### 3.1 CLI 命令（`python3 -m ev_charger_recall.cli`）
- `demo`：加载样例站点、故障规则与限荷计划，运行标准车主寻桩请求并输出 JSON。
- `degraded`：运行大偏移常量方差 + 200 倍量纲畸变、未知老旧接口 OOD、零走廊命中、全阻断零可用桩四类退化用例并输出 JSON。
- `fault`：查询、登记、删除故障规则或查看站点重叠检修窗口合并结果。
- `recall`：对单条寻桩 JSON 执行完整 7 模块管线，可选导出守恒台账。
- `ledger`：查看最近台账记录或执行原子 JSON 导出。

### 3.2 HTTP API 端点（`python3 -m ev_charger_recall.api`，容器端口 `8000`，宿主机端口 `18209`）
- `GET /healthz`：健康检查、SQLite WAL 模式与双 epoch 摘要
- `GET /routes`：路由清单
- `POST /api/recall`：执行多路召回、履约拦截、ETA 排序与守恒台账落盘
- `POST /api/degraded`：执行退化场景校验集合
- `GET /api/faults` / `POST /api/faults`：查询与更新故障停服规则
- `GET /api/throttles` / `POST /api/throttles`：查询与更新电网限荷计划
- `GET /api/ledger/latest` / `POST /api/ledger/export`：查询最新台账与原子导出 JSON
