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
- **寻桩单重试幂等（INV-11）**：同一 `query_id`（寻桩单号）的重试必须复用首条台账记录，`recall_order_registry` 以 `query_id` 为主键并在同一 SQLite 事务内与 `recall_ledgers` 落盘；重复提交只递增 `retry_count`，物理台账行保持 1 条。默认 `record_pipeline_run` 仍为追加语义（每次管线运行一条），幂等路径由 `record_recall_order(...)` / `record_pipeline_run(..., idempotent=True)` / `execute_recall_order(...)` / `POST /api/recall/order` 显式开启。

### 2.5 ReinstatementAdjudicationReceipt（人工撤障 + 弱网补传预警裁定回执）
- 入口时序：`ClearanceCredential`（人工撤障凭证：`credential_id/station_id/operator_id/issued_at/valid_until/verified/evidence_ref/cleared_rule_ids`，有效期半开 `[issued_at, valid_until)`）→ `SupplementaryWarning`（弱网存储转发补传预警：`warning_id/warning_code/severity[_level]/observed_at/received_at/network/temperature_c/thermal_correlated`，`delay_seconds=max(0, received_at-observed_at)`）。
- 裁定动作枚举 `ruling`：
  - `HOLD_EMERGENCY_CUTOFF`：`as_of_ts` 存在更新的活跃 `EMERGENCY_THERMAL_CUTOFF` 时，凭证与晚到预警均不得改写急停，不予复服；
  - `DERATE_OBSERVATION_PENDING_REINSPECTION`：凭证有效且补传预警构成高热关联（高严重度 + 热码/温度阈值）时，登记 `PARTIAL_POWER_DERATE`（`derate_ratio=policy.reinstatement_adjudication.observation_derate_ratio`，默认 0.5）观察窗并创建复检工单与复核告警——**系统对主场景的裁定口径**；
  - `FULL_POWER_OPEN_REVIEW_ONLY`：凭证有效且预警非高热/低严重度时，维持 `MANUAL_ALLOW_OVERRIDE` 满功率，仅写 `ReviewAlert`；
  - `EMERGENCY_CUTOFF_FROM_DELAYED_WARNING`：无有效凭证 + 高热预警时，直接升级紧急停服；
  - `DERATE_OBSERVATION_NO_VALID_CLEARANCE`：其余保守兜底。
- 回执必须携带结构化 `restoration_basis`（复服口径）：`code`、中文 `label_zh`（以“复服口径：”开头，写明恢复范围 `NONE/DERATED_OBSERVATION/FULL_POWER`、降额比例、凭证号与复检前置条件）、`effective_derate_ratio`、`required_before_full_restore`；并附 `ruling_label_zh`、`actions`（实际落库动作）、`decision_reasons`、`ordering_guards`、裁定前后 `fault_epoch` 与 `receipt_checksum`。同一 `case_id` 重复裁定回放已存回执，不重复施加动作。

### 2.6 时序与并发不变量（补传/限荷/台账）
- **遥测时序（INV-09）**：晚到旧遥测以 `observed_at`（而非 `received_at`）排序；当站点在 `as_of_ts` 受活跃 `EMERGENCY_THERMAL_CUTOFF` 管辖且急停状态时间戳 `updated_at` 新于观测时间时，记录以 `REJECTED_STALE_TELEMETRY_NEWER_EMERGENCY` 隔离审计，不得写入或改写故障状态，急停裁决保持不变。另有已受理遥测水位线单调保护。
- **限荷并发 CAS（INV-10）**：`grid_throttles` 增加行版本 `version`；`GridLoadThrottlerService.submit_schedule_update(raw, expected_version=..., expected_updated_at=...)` 在单个 WAL 事务内先做版本 CAS（`VERSION_CONFLICT` / `UPDATED_AT_CONFLICT`），再做计划新鲜度单调守卫（`incoming.updated_at < stored.updated_at` → `STALE_PLAN_OLDER_THAN_CURRENT`）。被拒写入不推进 epoch、不清缓存；先发出的旧计划在任何线程调度顺序下都不能覆盖较新限荷结果（无 token 时由新鲜度守卫保证 newer-wins）。
- **寻桩单重试幂等（INV-11）**：见 2.4。
- **回执可审计（INV-12）**：撤障凭证、补传预警、遥测事件、复检工单、复核告警、裁定回执均落 SQLite 新表并可按站点/案例查询；回执带 SHA-256 校验和。

## 3. CLI 与 HTTP API 契约

### 3.1 CLI 命令（`python3 -m ev_charger_recall.cli`）
- `demo`：加载样例站点、故障规则与限荷计划，运行标准车主寻桩请求并输出 JSON。
- `degraded`：运行大偏移常量方差 + 200 倍量纲畸变、未知老旧接口 OOD、零走廊命中、全阻断零可用桩四类退化用例并输出 JSON。
- `fault`：查询、登记、删除故障规则或查看站点重叠检修窗口合并结果。
- `recall`：对单条寻桩 JSON 执行完整 7 模块管线，可选导出守恒台账。
- `ledger`：查看最近台账记录或执行原子 JSON 导出。
- `adjudicate --scenario-file <json>`：执行人工撤障 + 弱网补传预警裁定场景（含旧遥测守卫、限荷 CAS、寻桩单重试幂等校验），输出带复服口径回执的完整报告；默认读取 `sample_data/reinstatement_scenario.json`。

### 3.2 HTTP API 端点（`python3 -m ev_charger_recall.api`，容器端口 `8000`，宿主机端口 `18209`）
- `GET /healthz`：健康检查、SQLite WAL 模式与双 epoch 摘要
- `GET /routes`：路由清单
- `POST /api/recall`：执行多路召回、履约拦截、ETA 排序与守恒台账落盘（body 带 `idempotent/retry/dedupe_ledger=true` 或 `idempotency_key` 时按 `query_id` 幂等写台账）
- `POST /api/recall/order`：重试安全的寻桩单入口，同一 `query_id` 仅写一条台账
- `POST /api/degraded`：执行退化场景校验集合
- `GET /api/faults` / `POST /api/faults`：查询与更新故障停服规则
- `POST /api/telemetry/ingest`：弱网补传遥测入库，经新旧时序守卫；被旧急停覆盖的记录返回 202 与 `accepted=false`
- `GET /api/throttles` / `POST /api/throttles`：查询与更新电网限荷计划
- `POST /api/throttles/cas`：带 `expected_version/expected_updated_at` 的并发安全限荷写入；旧计划返回 `applied=false` 与 `STALE_PLAN_OLDER_THAN_CURRENT/VERSION_CONFLICT`（`raise_on_conflict=true` 时返回 409）
- `POST /api/reinstatement/cases`：提交撤障凭证 + 补传预警案例，返回带 `restoration_basis`（复服口径）的裁定回执
- `POST /api/reinstatement/scenario`：执行完整裁定场景（种子规则、遥测守卫、CAS、回执、台账双重试）
- `GET /api/ledger/latest` / `POST /api/ledger/export`：查询最新台账与原子导出 JSON
