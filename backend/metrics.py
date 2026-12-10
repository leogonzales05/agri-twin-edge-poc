"""
Metrics computation for agri-twin-edge-poc.

Computes:
- MAE vs reference for raw and filtered signals (with configurable warmup exclusion
  applied identically to both raw and filtered).
- N4 spike attenuation and recovery cycles within defined tolerances.
- N5 sustained EC increase: cycles to reach 90% of the reference change.
- Timing metrics: filter_time_ms vs total_roundtrip_ms (avg, P95, >3s count, missing count).
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

VARIABLES: Tuple[str, ...] = ("moisture_pct", "ec_ds_m")

SPIKE_RECOVERY_TOLERANCE: Dict[str, float] = {
    "moisture_pct": 0.50,  # % volumetric/gravimetric soil moisture
    "ec_ds_m": 0.10,       # dS/m electrical conductivity
}


def percentile_95(values: List[float]) -> Optional[float]:
    if not values:
        return None
    sorted_vals = sorted(values)
    idx = int(math.ceil(0.95 * len(sorted_vals))) - 1
    idx = max(0, min(len(sorted_vals) - 1, idx))
    return round(sorted_vals[idx], 4)


def compute_run_metrics(
    run_data: Dict[str, Any],
    warmup_cycles: int = 2,
    spike_cycle: int = 10,
    step_cycle: int = 10,
) -> Dict[str, Any]:
    """
    Compute full accuracy, event-response, and timing metrics for a single run.
    `run_data` contains `references` (dict[cycle_id -> record]) and
    `telemetry` (dict[cycle_id -> record]).
    """
    references: Dict[int, Dict[str, Any]] = run_data.get("references", {})
    telemetry: Dict[int, Dict[str, Any]] = run_data.get("telemetry", {})
    scenario: str = run_data.get("scenario", "unknown")

    all_cycle_ids = sorted(set(references.keys()) | set(telemetry.keys()))
    linked_cycles = sorted(set(references.keys()) & set(telemetry.keys()))

    # 1. MAE per variable (excluding warmup_cycles identically for raw and filtered)
    mae: Dict[str, Dict[str, Any]] = {}
    for var in VARIABLES:
        raw_errors: List[float] = []
        filt_errors: List[float] = []
        for cid in linked_cycles:
            if cid <= warmup_cycles:
                continue
            ref_nodes = references[cid]["nodes_map"]
            tel_nodes = telemetry[cid]["nodes_map"]
            for nid, ref_vals in ref_nodes.items():
                if nid not in tel_nodes:
                    continue
                ref_v = float(ref_vals[var])
                raw_v = float(tel_nodes[nid]["raw"][var])
                filt_v = float(tel_nodes[nid]["filtered"][var])
                raw_errors.append(abs(raw_v - ref_v))
                filt_errors.append(abs(filt_v - ref_v))

        raw_mae = round(sum(raw_errors) / len(raw_errors), 4) if raw_errors else None
        filt_mae = round(sum(filt_errors) / len(filt_errors), 4) if filt_errors else None
        reduction_pct = (
            round((1.0 - filt_mae / raw_mae) * 100.0, 2)
            if (raw_mae and raw_mae > 0 and filt_mae is not None)
            else None
        )
        mae[var] = {
            "raw_mae": raw_mae,
            "filtered_mae": filt_mae,
            "mae_reduction_pct": reduction_pct,
            "sample_count": len(raw_errors),
            "warmup_cycles_excluded": warmup_cycles,
        }

    # 2. N4 spike attenuation & recovery (relevant for spike_n4)
    spike_metrics: Optional[Dict[str, Any]] = None
    if scenario == "spike_n4" and spike_cycle in linked_cycles:
        spike_metrics = {}
        for var in VARIABLES:
            tol = SPIKE_RECOVERY_TOLERANCE[var]
            ref_spike = float(references[spike_cycle]["nodes_map"]["N4"][var])
            tel_spike = telemetry[spike_cycle]["nodes_map"]["N4"]
            raw_err = abs(float(tel_spike["raw"][var]) - ref_spike)
            filt_err = abs(float(tel_spike["filtered"][var]) - ref_spike)
            attenuation_abs = round(raw_err - filt_err, 4)
            attenuation_pct = round((1.0 - filt_err / raw_err) * 100.0, 2) if raw_err > 0 else 0.0

            recovery_cycles: Optional[int] = None
            for cid in linked_cycles:
                if cid < spike_cycle:
                    continue
                ref_v = float(references[cid]["nodes_map"]["N4"][var])
                filt_v = float(telemetry[cid]["nodes_map"]["N4"]["filtered"][var])
                if abs(filt_v - ref_v) <= tol:
                    recovery_cycles = cid - spike_cycle
                    break

            spike_metrics[var] = {
                "spike_cycle": spike_cycle,
                "tolerance": tol,
                "raw_peak_error": round(raw_err, 4),
                "filtered_peak_error": round(filt_err, 4),
                "attenuation_abs": attenuation_abs,
                "attenuation_pct": attenuation_pct,
                "recovery_cycles": recovery_cycles,
            }

    # 3. N5 sustained EC increase: cycles to 90% of reference change (relevant for ec_step_n5)
    ec_step_metrics: Optional[Dict[str, Any]] = None
    if scenario == "ec_step_n5":
        pre_refs = [
            float(references[cid]["nodes_map"]["N5"]["ec_ds_m"])
            for cid in linked_cycles
            if cid < step_cycle
        ]
        post_refs = [
            float(references[cid]["nodes_map"]["N5"]["ec_ds_m"])
            for cid in linked_cycles
            if cid >= step_cycle
        ]
        if pre_refs and post_refs:
            ref_before = sum(pre_refs) / len(pre_refs)
            ref_after = max(post_refs)
            delta_ref = ref_after - ref_before
            target_90 = ref_before + 0.90 * delta_ref
            cycles_to_90: Optional[int] = None
            reached_at_cycle: Optional[int] = None
            for cid in linked_cycles:
                if cid < step_cycle:
                    continue
                filt_ec = float(telemetry[cid]["nodes_map"]["N5"]["filtered"]["ec_ds_m"])
                if filt_ec >= target_90:
                    cycles_to_90 = cid - step_cycle + 1
                    reached_at_cycle = cid
                    break

            ec_step_metrics = {
                "step_cycle": step_cycle,
                "ref_before": round(ref_before, 4),
                "ref_after": round(ref_after, 4),
                "delta_ref": round(delta_ref, 4),
                "target_90_pct": round(target_90, 4),
                "cycles_to_90_pct": cycles_to_90,
                "reached_at_cycle": reached_at_cycle,
            }

    # 4. Timing metrics
    filter_times: List[float] = []
    roundtrip_times: List[float] = []
    over_3s_count = 0
    missing_count = 0

    for cid in all_cycle_ids:
        ref_rec = references.get(cid)
        tel_rec = telemetry.get(cid)
        if ref_rec is not None and tel_rec is None:
            missing_count += 1
            continue
        if tel_rec is not None:
            ft = float(tel_rec["filter_time_ms"])
            filter_times.append(ft)
            if ref_rec is not None and ref_rec.get("sent_at_ns") and tel_rec.get("received_at_ns"):
                rt_ms = (int(tel_rec["received_at_ns"]) - int(ref_rec["sent_at_ns"])) / 1_000_000.0
                roundtrip_times.append(rt_ms)
                if rt_ms > 3000.0:
                    over_3s_count += 1

    timing = {
        "total_batches_sent": len(references),
        "total_batches_received": len(telemetry),
        "batches_without_result": missing_count,
        "batches_over_3s": over_3s_count,
        "filter_time_ms": {
            "avg": round(sum(filter_times) / len(filter_times), 4) if filter_times else None,
            "p95": percentile_95(filter_times),
            "max": round(max(filter_times), 4) if filter_times else None,
        },
        "total_roundtrip_ms": {
            "avg": round(sum(roundtrip_times) / len(roundtrip_times), 4) if roundtrip_times else None,
            "p95": percentile_95(roundtrip_times),
            "max": round(max(roundtrip_times), 4) if roundtrip_times else None,
        },
    }

    return {
        "run_id": run_data.get("run_id"),
        "scenario": scenario,
        "cycles_linked": len(linked_cycles),
        "latest_cycle_id": max(telemetry.keys()) if telemetry else None,
        "mae": mae,
        "spike_n4": spike_metrics,
        "ec_step_n5": ec_step_metrics,
        "timing": timing,
    }
