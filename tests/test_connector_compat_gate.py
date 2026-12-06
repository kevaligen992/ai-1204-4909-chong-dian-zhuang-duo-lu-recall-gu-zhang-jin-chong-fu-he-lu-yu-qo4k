"""Unit tests for M5 connector_compat_gate including  temperature-calibrated OOD rejection."""

from __future__ import annotations

import unittest

from ev_charger_recall.connector_compat_gate.protocol_calib_gate import (
    temperature_scaled_sigmoid,
    temperature_scaled_softmax,
)
from ev_charger_recall.connector_compat_gate.service import ConnectorCompatGateService
from ev_charger_recall.grid_load_throttler.contracts import (
    FeederThrottleVerdict,
    GridThrottleSnapshot,
    ThrottleCacheTelemetry,
)
from ev_charger_recall.pile_fault_barrier.contracts import (
    FaultBarrierSnapshot,
    StationFaultVerdict,
)
from ev_charger_recall.route_grid_retriever.contracts import (
    DriverRecallQuery,
    StationCatalogEntry,
)


def _station(
    sid: str,
    protocols: list[str],
    vrange: list[int],
    logits: dict[str, float],
) -> StationCatalogEntry:
    return StationCatalogEntry.from_dict(
        {
            "station_id": sid,
            "station_name": sid,
            "feeder_id": "FD-1",
            "grid_cell": "G1",
            "lat": 30.21,
            "lon": 120.21,
            "rated_kw": 240.0,
            "voltage_range_v": vrange,
            "protocols": protocols,
            "total_stalls": 10,
            "busy_stalls": 2,
            "queue_cars": 0,
            "historical_display_pos": 1,
            "connector_logits": logits,
        }
    )


def _clean_snapshots(sids: list[str], blocked_sid: str = "", throttled_sid: str = "") -> tuple[FaultBarrierSnapshot, GridThrottleSnapshot]:
    f_verdicts = {}
    t_verdicts = {}
    for sid in sids:
        f_verdicts[sid] = StationFaultVerdict(
            station_id=sid,
            blocked=(sid == blocked_sid),
            winning_action="EMERGENCY_THERMAL_CUTOFF" if sid == blocked_sid else "HEALTHY",
            winning_rule_id="R1" if sid == blocked_sid else "",
            winning_priority=100 if sid == blocked_sid else 0,
            effective_derate_ratio=0.0 if sid == blocked_sid else 1.0,
            active_rule_ids=("R1",) if sid == blocked_sid else (),
            merged_outage_windows=(),
            merged_outage_seconds=0,
            reason="blocked" if sid == blocked_sid else "ok",
        )
        t_verdicts[sid] = FeederThrottleVerdict(
            station_id=sid,
            feeder_id="FD-1",
            throttled=(sid == throttled_sid),
            available_kw=0.0 if sid == throttled_sid else 400.0,
            remaining_stall_quota=0 if sid == throttled_sid else 8,
            matched_schedule_id="S1" if sid == throttled_sid else "",
            tariff_band="PEAK_SHEDDING" if sid == throttled_sid else "OFF_PEAK_OPEN",
            cache_fingerprint="fp1",
            served_from_cache=False,
            reason="throttled" if sid == throttled_sid else "ok",
        )
    f_snap = FaultBarrierSnapshot(query_ts=1000, fault_epoch=2, fault_digest="fdig-2", verdicts=f_verdicts)
    t_snap = GridThrottleSnapshot(
        query_ts=1000,
        throttle_epoch=3,
        throttle_digest="tdig-3",
        verdicts=t_verdicts,
        cache_telemetry=ThrottleCacheTelemetry(0, 1, 0, 1, 3, "tdig-3"),
    )
    return f_snap, t_snap


def _query(protocol: str = "GB_T_2015_DC", voltage: int = 800) -> DriverRecallQuery:
    return DriverRecallQuery.from_dict(
        {
            "query_id": "Q-M5-01",
            "driver_id": "DRV-5",
            "query_ts": 1000,
            "origin_lat": 30.21,
            "origin_lon": 120.21,
            "dest_lat": 30.22,
            "dest_lon": 120.22,
            "vehicle_voltage_v": voltage,
            "connector_protocol": protocol,
        }
    )


class TestConnectorCompatGate(unittest.TestCase):
    """Tests for protocol/voltage matching and  temperature-calibrated OOD rejection."""

    def test_unknown_legacy_protocol_is_ood_rejected(self) -> None:
        """unknown legacy connector triggers OOD_UNKNOWN_PROTOCOL abstain instead of guessing."""
        svc = ConnectorCompatGateService()
        st = _station("ST-1", ["GB_T_2015_DC"], [400, 1000], {"GB_T_2015_DC": 3.8})
        f_snap, t_snap = _clean_snapshots(["ST-1"])
        batch = svc.filter_candidates(
            query=_query(protocol="LEGACY_PROPRIETARY_1998", voltage=400),
            candidate_station_ids=["ST-1"],
            station_index={"ST-1": st},
            fault_snapshot=f_snap,
            throttle_snapshot=t_snap,
        )
        self.assertEqual(batch.eligible_station_ids, ())
        self.assertEqual(batch.ood_rejected_ids, ("ST-1",))
        self.assertEqual(batch.verdicts["ST-1"].decision_code, "OOD_UNKNOWN_PROTOCOL")

    def test_temperature_calibration_rejects_low_confidence_uncertain_adapter(self) -> None:
        """ambiguous logit passes uncalibrated 0.52 threshold (raw=0.587) but fails calibrated entropy guard."""
        svc = ConnectorCompatGateService()
        # logit=0.35 -> raw sigmoid=0.587 (>0.52), but calibrated T=1.65 -> cal=0.553 with binary entropy=0.992 (>0.78)
        st = _station("ST-AMB", ["GB_T_2015_DC"], [400, 1000], {"GB_T_2015_DC": 0.35})
        f_snap, t_snap = _clean_snapshots(["ST-AMB"])
        batch = svc.filter_candidates(
            query=_query(protocol="GB_T_2015_DC", voltage=800),
            candidate_station_ids=["ST-AMB"],
            station_index={"ST-AMB": st},
            fault_snapshot=f_snap,
            throttle_snapshot=t_snap,
        )
        v = batch.verdicts["ST-AMB"]
        self.assertGreater(v.raw_softmax_prob, 0.58)
        self.assertFalse(v.compatible)
        self.assertTrue(v.ood_rejected)
        self.assertEqual(v.decision_code, "OOD_LOW_CALIBRATED_CONFIDENCE")

    def test_voltage_platform_mismatch_rejects_800v_vehicle_on_400v_station(self) -> None:
        svc = ConnectorCompatGateService()
        st_low = _station("ST-400", ["GB_T_2015_DC"], [220, 500], {"GB_T_2015_DC": 3.6})
        f_snap, t_snap = _clean_snapshots(["ST-400"])
        batch = svc.filter_candidates(
            query=_query(protocol="GB_T_2015_DC", voltage=800),
            candidate_station_ids=["ST-400"],
            station_index={"ST-400": st_low},
            fault_snapshot=f_snap,
            throttle_snapshot=t_snap,
        )
        self.assertEqual(batch.eligible_station_ids, ())
        self.assertEqual(batch.verdicts["ST-400"].decision_code, "VOLTAGE_PLATFORM_MISMATCH")

    def test_upstream_fault_and_throttle_exclusions_bypass_compat_gate_and_propagate_epochs(self) -> None:
        svc = ConnectorCompatGateService()
        st1 = _station("ST-1", ["GB_T_2015_DC"], [400, 1000], {"GB_T_2015_DC": 3.5})
        st2 = _station("ST-2", ["GB_T_2015_DC"], [400, 1000], {"GB_T_2015_DC": 3.5})
        st3 = _station("ST-3", ["GB_T_2015_DC"], [400, 1000], {"GB_T_2015_DC": 3.5})
        f_snap, t_snap = _clean_snapshots(["ST-1", "ST-2", "ST-3"], blocked_sid="ST-1", throttled_sid="ST-2")
        batch = svc.filter_candidates(
            query=_query(protocol="GB_T_2015_DC", voltage=800),
            candidate_station_ids=["ST-1", "ST-2", "ST-3"],
            station_index={"ST-1": st1, "ST-2": st2, "ST-3": st3},
            fault_snapshot=f_snap,
            throttle_snapshot=t_snap,
        )
        self.assertEqual(batch.upstream_excluded_ids, ("ST-1", "ST-2"))
        self.assertEqual(batch.eligible_station_ids, ("ST-3",))
        self.assertEqual(batch.fault_epoch, 2)
        self.assertEqual(batch.throttle_epoch, 3)

    def test_multi_port_station_passes_both_supported_protocols(self) -> None:
        svc = ConnectorCompatGateService()
        st = _station(
            "ST-MULTI",
            ["GB_T_2015_DC", "CCS2_DC"],
            [400, 1000],
            {"GB_T_2015_DC": 4.0, "CCS2_DC": 3.2, "CHADEMO_DC": -2.8},
        )
        f_snap, t_snap = _clean_snapshots(["ST-MULTI"])
        b_gbt = svc.filter_candidates(_query("GB_T_2015_DC", 800), ["ST-MULTI"], {"ST-MULTI": st}, f_snap, t_snap)
        b_ccs = svc.filter_candidates(_query("CCS2_DC", 400), ["ST-MULTI"], {"ST-MULTI": st}, f_snap, t_snap)
        self.assertEqual(b_gbt.eligible_station_ids, ("ST-MULTI",))
        self.assertEqual(b_ccs.eligible_station_ids, ("ST-MULTI",))

    def test_temperature_softmax_and_sigmoid_numerical_stability(self) -> None:
        probs = temperature_scaled_softmax({"A": 500.0, "B": 499.0}, temperature=1.5)
        self.assertAlmostEqual(sum(probs.values()), 1.0, places=6)
        self.assertGreater(probs["A"], probs["B"])
        self.assertGreater(temperature_scaled_sigmoid(3.0, 1.0), temperature_scaled_sigmoid(3.0, 2.0))


if __name__ == "__main__":
    unittest.main()
