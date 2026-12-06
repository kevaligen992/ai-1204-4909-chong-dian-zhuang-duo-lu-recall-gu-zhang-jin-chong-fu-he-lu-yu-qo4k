# 架构与核心设计 · ev_charger_recall — 充电桩多路召回与故障禁充负荷履约联动

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `route_grid_retriever` | 车主沿途地理网格、快充功率偏好与历史偏好三路召回与空命中安全指标 | `src/ev_charger_recall/route_grid_retriever/contracts.py` `src/ev_charger_recall/route_grid_retriever/corridor_recall_engine.py` `src/ev_charger_recall/route_grid_retriever/service.py` | `tests/test_route_grid_retriever.py` |
| `station_channel_merger` | 多路异构分数 Welford Z-Score 与分位数校准、RRF 秩融合与 SNIPS 位置偏置纠偏 | `src/ev_charger_recall/station_channel_merger/contracts.py` `src/ev_charger_recall/station_channel_merger/rank_fusion_engine.py` `src/ev_charger_recall/station_channel_merger/service.py` | `tests/test_station_channel_merger.py` |
| `pile_fault_barrier` | 桩群过温/离线/跳闸/检修停服规则显式优先级裁决与重叠窗口合并（SQLite WAL） | `src/ev_charger_recall/pile_fault_barrier/contracts.py` `src/ev_charger_recall/pile_fault_barrier/outage_arbitrator.py` `src/ev_charger_recall/pile_fault_barrier/service.py` | `tests/test_pile_fault_barrier.py` |
| `grid_load_throttler` | 电网峰谷半开时段 `[start, end)` 配额拦截与 epoch 指纹缓存失效（SQLite WAL） | `src/ev_charger_recall/grid_load_throttler/contracts.py` `src/ev_charger_recall/grid_load_throttler/feeder_quota_engine.py` `src/ev_charger_recall/grid_load_throttler/service.py` | `tests/test_grid_load_throttler.py` |
| `connector_compat_gate` | 车型接口协议与电压平台匹配及温度校准置信度/熵 OOD 未知老旧接口拒识 | `src/ev_charger_recall/connector_compat_gate/contracts.py` `src/ev_charger_recall/connector_compat_gate/protocol_calib_gate.py` `src/ev_charger_recall/connector_compat_gate/service.py` | `tests/test_connector_compat_gate.py` |
| `charging_eta_scorer` | 结合故障降额/限荷余量/接口状态重算行驶+排队+充电总耗时与摘要联动缓存失效 | `src/ev_charger_recall/charging_eta_scorer/contracts.py` `src/ev_charger_recall/charging_eta_scorer/queue_eta_ranker.py` `src/ev_charger_recall/charging_eta_scorer/service.py` | `tests/test_charging_eta_scorer.py` |
| `charger_recall_ledger` | 跨模块寻桩召回与故障/限荷/接口不兼容剔除守恒台账、SQLite WAL 落盘与原子 JSON 导出、按 `query_id` 的重试幂等 | `src/ev_charger_recall/charger_recall_ledger/contracts.py` `src/ev_charger_recall/charger_recall_ledger/conservation_ledger.py` `src/ev_charger_recall/charger_recall_ledger/service.py` | `tests/test_charger_recall_ledger.py` `tests/test_reinstatement_adjudication.py` |
| `reinstatement_adjudication` | 人工撤障凭证与弱网延迟补传预警的确定性裁定、复服口径回执、降功率观察待复检/复核告警、遥测时序守卫与限荷 CAS 串联 | `src/ev_charger_recall/reinstatement_adjudication/contracts.py` `src/ev_charger_recall/reinstatement_adjudication/adjudicator.py` `src/ev_charger_recall/reinstatement_adjudication/service.py` | `tests/test_reinstatement_adjudication.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 多条桩群规则并存时（如最新人工放行/降额与既有热失控急停冲突），按显式动作优先级表与确定性次序裁决，禁止按写入时间覆盖急停：M3 `pile_fault_barrier` | `src/ev_charger_recall/pile_fault_barrier/outage_arbitrator.py:120` | `tests/test_pile_fault_barrier.py::TestPileFaultBarrier::test_emergency_thermal_cutoff_overrides_newer_allow_and_derate` |
| INV-02 | 电网峰谷限荷时段严格采用半开区间 `[start_ts, end_ts)` 并在馈线剩余功率与并发桩位双维配额上拦截，避免闭区间误杀下一个平谷起始秒：M4 `grid_load_throttler` | `src/ev_charger_recall/grid_load_throttler/feeder_quota_engine.py:16` | `tests/test_grid_load_throttler.py::TestGridLoadThrottler::test_half_open_window_enforces_start_and_releases_exact_end` |
| INV-03 | 同一站点多段重叠或相邻检修停服窗口通过扫描线区间合并去重计算总停服时长，同时在 `[start_ts, end_ts)` 边界精确阻断与释放：M3 `pile_fault_barrier` | `src/ev_charger_recall/pile_fault_barrier/outage_arbitrator.py:31` | `tests/test_pile_fault_barrier.py::TestPileFaultBarrier::test_overlapping_maintenance_windows_merge_without_double_count` |
| INV-04 | 多路异构分数存在常量大偏移（`1e5 + eps` 零方差）与 200 倍量纲畸变时，采用 Welford 数值稳定方差归约、经验分位数与 RRF 秩融合保持排序量纲不变且无 NaN：M2 `station_channel_merger` | `src/ev_charger_recall/station_channel_merger/rank_fusion_engine.py:18` | `tests/test_station_channel_merger.py::TestStationChannelMerger::test_scale_invariance_under_200x_channel_distortion_and_large_offset` |
| INV-05 | 偏远路线零命中、空标注集或 `k<=0` 场景下对 Recall@K / NDCG@K / Precision@K 执行零分母保护，返回有限 `0.0` 与显式 `empty_hit_flag`：M1 `route_grid_retriever` | `src/ev_charger_recall/route_grid_retriever/corridor_recall_engine.py:67` | `tests/test_route_grid_retriever.py::TestRouteGridRetriever::test_empty_corridor_hit_returns_safe_zero_metrics` |
| INV-06 | 面对未知老旧充电接口协议或模糊低置信度协议打分，执行协议白名单核验 + 温度缩放概率校准与归一化熵 OOD 拒识，避免误配硬件接口：M5 `connector_compat_gate` | `src/ev_charger_recall/connector_compat_gate/protocol_calib_gate.py:71` | `tests/test_connector_compat_gate.py::TestConnectorCompatGate::test_unknown_legacy_protocol_is_ood_rejected` |
| INV-07 | 历史偏好通道存在首页高位曝光偏差，采用带下界截断的逆倾向加权（SNIPS）对历史展示位置做纠偏，防止老旧高位桩长期压制低曝光快充新站：M2 `station_channel_merger` | `src/ev_charger_recall/station_channel_merger/rank_fusion_engine.py:65` | `tests/test_station_channel_merger.py::TestStationChannelMerger::test_position_bias_ips_lifts_underexposed_lower_rank_station` |
| INV-08 | 馈线限荷判定缓存与下游 ETA 排序缓存均以 SHA-256 摘要绑定 `throttle_epoch` / `fault_digest`，规则变更后立即失效旧缓存防止返回过期可用态：M4 `grid_load_throttler` | `src/ev_charger_recall/grid_load_throttler/feeder_quota_engine.py:64` | `tests/test_grid_load_throttler.py::TestGridLoadThrottler::test_cache_hit_and_instant_invalidation_on_schedule_mutation` |
| INV-09 | 弱网晚到的旧遥测记录按 `observed_at` 排序，不得改写较新的活跃紧急停服；旧记录隔离审计、急停裁决保持：M3 `pile_fault_barrier.telemetry_guard` | `src/ev_charger_recall/pile_fault_barrier/telemetry_guard.py` | `tests/test_reinstatement_adjudication.py::TestTelemetryOrderingGuard::test_stale_healthy_snapshot_rejected_while_newer_emergency_active` |
| INV-10 | 并发修改限荷时以 `version` CAS + `updated_at` 新鲜度守卫保证先发出的旧计划不得覆盖较新限荷结果，WAL 事务内裁决并返回拒绝码：M4 `grid_load_throttler` + core | `src/ev_charger_recall/grid_load_throttler/concurrency.py`、`src/ev_charger_recall/core/grid_state_db.py::cas_upsert_grid_throttle` | `tests/test_reinstatement_adjudication.py::TestThrottleCasConcurrency::test_newer_plan_persisted_then_late_older_plan_rejected` |
| INV-11 | 同一寻桩单（`query_id`）重试不得重复写入台账：`recall_order_registry` 主键幂等 + 同事务台账行，重试返回原记录并累加 `retry_count`，物理行恒为 1：M7 | `src/ev_charger_recall/charger_recall_ledger/service.py::record_recall_order` | `tests/test_reinstatement_adjudication.py::TestLedgerRetryIdempotency::test_same_query_id_retry_writes_single_ledger_record` |
| INV-12 | 人工撤障后到达弱网补传预警时，回执必须标明复服口径；高热关联预警裁定降功率限流观察待复检（默认 50%）并开复检工单/复核告警，活跃急停维持停服，非热低危才满功率仅告警：M8 `reinstatement_adjudication` | `src/ev_charger_recall/reinstatement_adjudication/adjudicator.py` | `tests/test_reinstatement_adjudication.py::TestReinstatementAdjudication::test_clearance_then_late_thermal_warning_rules_derate_observation_with_basis` |
