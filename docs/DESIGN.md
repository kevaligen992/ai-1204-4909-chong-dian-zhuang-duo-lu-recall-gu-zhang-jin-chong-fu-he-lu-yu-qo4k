# 系统设计文档 · 充电桩多路召回与故障禁充负荷履约联动（`ev_charger_recall`）

## 1. 系统定位与架构概览

- 领域：AI/ML - 搜索与推荐
- 形态：纯后端（Python 3.11 零第三方依赖标准库 CLI + ThreadingHTTPServer HTTP API + SQLite WAL）
- 主业务对象与产出：新能源车主寻桩请求与站点故障停服/电网限荷状态 → 位置纠偏多路可充桩列表与离线桩实时剔除单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| `route_grid_retriever` | 车主沿途地理网格、快充功率偏好与历史偏好三路召回与空命中安全指标 | 模块门面 `service.py` | `src/ev_charger_recall/route_grid_retriever/contracts.py` `src/ev_charger_recall/route_grid_retriever/corridor_recall_engine.py` `src/ev_charger_recall/route_grid_retriever/service.py` | `tests/test_route_grid_retriever.py` |
| `station_channel_merger` | 多路异构分数 Welford Z-Score 与分位数校准、RRF 秩融合与 SNIPS 位置偏置纠偏 | 模块门面 `service.py` | `src/ev_charger_recall/station_channel_merger/contracts.py` `src/ev_charger_recall/station_channel_merger/rank_fusion_engine.py` `src/ev_charger_recall/station_channel_merger/service.py` | `tests/test_station_channel_merger.py` |
| `pile_fault_barrier` | 桩群过温/离线/跳闸/检修停服规则显式优先级裁决与重叠窗口合并（SQLite WAL） | 模块门面 `service.py` | `src/ev_charger_recall/pile_fault_barrier/contracts.py` `src/ev_charger_recall/pile_fault_barrier/outage_arbitrator.py` `src/ev_charger_recall/pile_fault_barrier/service.py` | `tests/test_pile_fault_barrier.py` |
| `grid_load_throttler` | 电网峰谷半开时段 `[start, end)` 配额拦截与 epoch 指纹缓存失效（SQLite WAL） | 模块门面 `service.py` | `src/ev_charger_recall/grid_load_throttler/contracts.py` `src/ev_charger_recall/grid_load_throttler/feeder_quota_engine.py` `src/ev_charger_recall/grid_load_throttler/service.py` | `tests/test_grid_load_throttler.py` |
| `connector_compat_gate` | 车型接口协议与电压平台匹配及温度校准置信度/熵 OOD 未知老旧接口拒识 | 模块门面 `service.py` | `src/ev_charger_recall/connector_compat_gate/contracts.py` `src/ev_charger_recall/connector_compat_gate/protocol_calib_gate.py` `src/ev_charger_recall/connector_compat_gate/service.py` | `tests/test_connector_compat_gate.py` |
| `charging_eta_scorer` | 结合故障降额/限荷余量/接口状态重算行驶+排队+充电总耗时与摘要联动缓存失效 | 模块门面 `service.py` | `src/ev_charger_recall/charging_eta_scorer/contracts.py` `src/ev_charger_recall/charging_eta_scorer/queue_eta_ranker.py` `src/ev_charger_recall/charging_eta_scorer/service.py` | `tests/test_charging_eta_scorer.py` |
| `charger_recall_ledger` | 跨模块寻桩召回与故障/限荷/接口不兼容剔除守恒台账、SQLite WAL 落盘与原子 JSON 导出 | 模块门面 `service.py` | `src/ev_charger_recall/charger_recall_ledger/contracts.py` `src/ev_charger_recall/charger_recall_ledger/conservation_ledger.py` `src/ev_charger_recall/charger_recall_ledger/service.py` | `tests/test_charger_recall_ledger.py` |
| `reinstatement_adjudication`（撤障补传裁定） | 人工撤障凭证 + 弱网延迟补传预警的确定性裁定、标明复服口径的回执、降功率观察/复检工单/复核告警落库，并串联遥测时序守卫、限荷 CAS 与寻桩单台账幂等 | 模块门面 `service.py` + 运行时 `EvChargerRecallRuntime.run_reinstatement_scenario` | `src/ev_charger_recall/reinstatement_adjudication/contracts.py` `src/ev_charger_recall/reinstatement_adjudication/adjudicator.py` `src/ev_charger_recall/reinstatement_adjudication/service.py` | `tests/test_reinstatement_adjudication.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 规则优先级冲突仲裁 | 多条桩群规则并存时（如最新人工放行/降额与既有热失控急停冲突），按显式动作优先级表与确定性次序裁决，禁止按写入时间覆盖急停 | M3 `pile_fault_barrier` | `src/ev_charger_recall/pile_fault_barrier/outage_arbitrator.py:120` | `tests/test_pile_fault_barrier.py::TestPileFaultBarrier::test_emergency_thermal_cutoff_overrides_newer_allow_and_derate` |
| 半开时间与数值区间边界 | 电网峰谷限荷时段严格采用半开区间 `[start_ts, end_ts)` 并在馈线剩余功率与并发桩位双维配额上拦截，避免闭区间误杀下一个平谷起始秒 | M4 `grid_load_throttler` | `src/ev_charger_recall/grid_load_throttler/feeder_quota_engine.py:16` | `tests/test_grid_load_throttler.py::TestGridLoadThrottler::test_half_open_window_enforces_start_and_releases_exact_end` |
| 版本生效时间窗重叠控制 | 同一站点多段重叠或相邻检修停服窗口通过扫描线区间合并去重计算总停服时长，同时在 `[start_ts, end_ts)` 边界精确阻断与释放 | M3 `pile_fault_barrier` | `src/ev_charger_recall/pile_fault_barrier/outage_arbitrator.py:31` | `tests/test_pile_fault_barrier.py::TestPileFaultBarrier::test_overlapping_maintenance_windows_merge_without_double_count` |
| 单趟方差归约与零方差保护 | 多路异构分数存在常量大偏移（`1e5 + eps` 零方差）与 200 倍量纲畸变时，采用 Welford 数值稳定方差归约、经验分位数与 RRF 秩融合保持排序量纲不变且无 NaN | M2 `station_channel_merger` | `src/ev_charger_recall/station_channel_merger/rank_fusion_engine.py:18` | `tests/test_station_channel_merger.py::TestStationChannelMerger::test_scale_invariance_under_200x_channel_distortion_and_large_offset` |
| 空集与零正样本安全评测 | 偏远路线零命中、空标注集或 `k<=0` 场景下对 Recall@K / NDCG@K / Precision@K 执行零分母保护，返回有限 `0.0` 与显式 `empty_hit_flag` | M1 `route_grid_retriever` | `src/ev_charger_recall/route_grid_retriever/corridor_recall_engine.py:67` | `tests/test_route_grid_retriever.py::TestRouteGridRetriever::test_empty_corridor_hit_returns_safe_zero_metrics` |
| 置信度校准与分布外拒识 | 面对未知老旧充电接口协议或模糊低置信度协议打分，执行协议白名单核验 + 温度缩放概率校准与归一化熵 OOD 拒识，避免误配硬件接口 | M5 `connector_compat_gate` | `src/ev_charger_recall/connector_compat_gate/protocol_calib_gate.py:71` | `tests/test_connector_compat_gate.py::TestConnectorCompatGate::test_unknown_legacy_protocol_is_ood_rejected` |
| 多路异构分数融合与位置纠偏 | 历史偏好通道存在首页高位曝光偏差，采用带下界截断的逆倾向加权（SNIPS）对历史展示位置做纠偏，防止老旧高位桩长期压制低曝光快充新站 | M2 `station_channel_merger` | `src/ev_charger_recall/station_channel_merger/rank_fusion_engine.py:65` | `tests/test_station_channel_merger.py::TestStationChannelMerger::test_position_bias_ips_lifts_underexposed_lower_rank_station` |
| 版本与参数变更缓存自动失效 | 馈线限荷判定缓存与下游 ETA 排序缓存均以 SHA-256 摘要绑定 `throttle_epoch` / `fault_digest`，规则变更后立即失效旧缓存防止返回过期可用态 | M4 `grid_load_throttler` | `src/ev_charger_recall/grid_load_throttler/feeder_quota_engine.py:64` | `tests/test_grid_load_throttler.py::TestGridLoadThrottler::test_cache_hit_and_instant_invalidation_on_schedule_mutation` |
| 撤障后补传预警的安全裁定与复服口径 | 人工撤障凭证后到达弱网延迟高热预警时，在“满功率+仅复核告警（二次过热风险）”与“降功率限流观察待复检（效率损失）”之间按确定性决策表裁定：凭证有效且高热关联 → 50% 降额观察 + 复检工单 + 复核告警，回执 `restoration_basis` 显式标明复服口径；活跃急停优先维持停服；非热低危才满功率仅告警 | M8 `reinstatement_adjudication` + M3 | `src/ev_charger_recall/reinstatement_adjudication/adjudicator.py` | `tests/test_reinstatement_adjudication.py::TestReinstatementAdjudication::test_clearance_then_late_thermal_warning_rules_derate_observation_with_basis` |
| 晚到旧遥测不得改写较新紧急停服 | 弱网补传遥测以观测时间 `observed_at` 而非到达时间排序；观测早于活跃急停状态时间戳时隔离拒绝并审计，急停裁决与状态保持不变，另设已受理遥测水位线单调保护 | M3 `pile_fault_barrier` | `src/ev_charger_recall/pile_fault_barrier/telemetry_guard.py` | `tests/test_reinstatement_adjudication.py::TestTelemetryOrderingGuard::test_stale_healthy_snapshot_rejected_while_newer_emergency_active` |
| 并发限荷修改的旧计划覆盖防护 | 限荷计划写入增加 `version` 乐观锁 CAS 与 `updated_at` 计划新鲜度单调守卫，单 WAL 事务内裁决；先发出的旧计划晚到时返回 `STALE_PLAN_OLDER_THAN_CURRENT`/`VERSION_CONFLICT`，较新限荷结果不被覆盖，线程交错下 newer-wins | M4 `grid_load_throttler` | `src/ev_charger_recall/grid_load_throttler/concurrency.py`、`core/grid_state_db.py::cas_upsert_grid_throttle` | `tests/test_reinstatement_adjudication.py::TestThrottleCasConcurrency::test_newer_plan_persisted_then_late_older_plan_rejected` 与 `test_threaded_concurrent_writes_newer_plan_always_wins` |
| 同一寻桩单重试台账幂等 | `recall_order_registry` 以 `query_id` 为主键并与台账行同事务写入；重试返回首条台账记录、递增 `retry_count`，物理台账行恒为 1；默认管线仍保持追加语义，幂等经显式入口开启 | M7 `charger_recall_ledger` + core | `src/ev_charger_recall/charger_recall_ledger/service.py::record_recall_order`、`core/grid_state_db.py::persist_ledger_record_once` | `tests/test_reinstatement_adjudication.py::TestLedgerRetryIdempotency::test_same_query_id_retry_writes_single_ledger_record` |

## 4. 核心不变式与一致性约束

- **版本与缓存一致性**：每次策略、词典、特征契约或权限配置发生发布或回滚，均生成确定性配置指纹并同步失效关联子系统缓存。
- **并发写原子性**：所有状态切换均在 SQLite WAL 事务内执行版本校验与原子落盘，过期提交直接拒绝并保留错误码。
- **数值与边界稳定性**：概率归一化、方差归约与空集指标计算均经过极端值保护，确保无 `NaN` / `Inf` 或除零异常。

## 5. 运行边界与非目标范围

- 本系统定位为单机离线自足的检索/推荐核心引擎（CLI + 标准库 HTTP 服务），不依赖外部消息队列、分布式向量库或第三方 Python 运行时包。
- 持久化状态默认写入本地 SQLite WAL 数据库与原子 JSON 快照文件；容器部署支持纯标准库跨架构（`arm64` / `amd64`）无网运行。
