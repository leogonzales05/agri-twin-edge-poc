from __future__ import annotations

import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "filter-service"))
sys.path.insert(0, str(ROOT / "simulator"))
sys.path.insert(0, str(ROOT / "backend"))

from kalman_filter import RunScopedKalmanManager  # noqa: E402
from metrics import compute_run_metrics  # noqa: E402
from sim import apply_sensor_noise_and_faults, compute_reference_state  # noqa: E402


def test_kalman_run_isolation_and_deduplication() -> None:
    mgr = RunScopedKalmanManager()
    batch1 = [{"node_id": "N1", "moisture_pct": 27.4, "ec_ds_m": 2.28}]
    batch2 = [{"node_id": "N1", "moisture_pct": 28.0, "ec_ds_m": 2.35}]

    res1, dedup1 = mgr.process_batch("run_a", 1, batch1)
    assert dedup1 is False
    res2, dedup2 = mgr.process_batch("run_a", 2, batch2)
    assert dedup2 is False

    # Resending (run_a, 2) must return identical cached result and not update state
    res2_dup, dedup2_flag = mgr.process_batch("run_a", 2, [{"node_id": "N1", "moisture_pct": 99.0, "ec_ds_m": 9.9}])
    assert dedup2_flag is True
    assert res2_dup == res2

    # Separate run_id starts with fresh filter state
    res_b1, dedup_b1 = mgr.process_batch("run_b", 1, [{"node_id": "N1", "moisture_pct": 15.0, "ec_ds_m": 1.1}])
    assert dedup_b1 is False
    assert res_b1[0]["filtered"]["moisture_pct"] == 15.0


def test_simulator_reproducibility_and_scenarios() -> None:
    ref1 = compute_reference_state("noise", cycle_id=10)
    ref2 = compute_reference_state("spike_n4", cycle_id=10)
    # Spike in N4 must NOT alter reference
    assert ref1["N4"] == ref2["N4"]

    # Sustained EC increase in N5 MUST alter N5 EC reference
    ref_ec = compute_reference_state("ec_step_n5", cycle_id=15)
    assert ref_ec["N5"]["ec_ds_m"] > ref1["N5"]["ec_ds_m"] + 1.4

    # Seed reproducibility
    r_a = apply_sensor_noise_and_faults(ref1, "spike_n4", 10, random.Random(42))
    r_b = apply_sensor_noise_and_faults(ref1, "spike_n4", 10, random.Random(42))
    assert r_a == r_b
    n4_raw = next(x for x in r_a if x["node_id"] == "N4")
    assert n4_raw["moisture_pct"] > ref2["N4"]["moisture_pct"] + 14.0


def test_metrics_timing_over_3s_and_missing() -> None:
    run_data = {
        "run_id": "test_timing",
        "scenario": "noise",
        "references": {
            1: {"sent_at_ns": 1_000_000_000, "nodes_map": {"N1": {"moisture_pct": 27.0, "ec_ds_m": 2.2}}},
            2: {"sent_at_ns": 2_000_000_000, "nodes_map": {"N1": {"moisture_pct": 27.0, "ec_ds_m": 2.2}}},
            3: {"sent_at_ns": 3_000_000_000, "nodes_map": {"N1": {"moisture_pct": 27.0, "ec_ds_m": 2.2}}},
            4: {"sent_at_ns": 4_000_000_000, "nodes_map": {"N1": {"moisture_pct": 27.0, "ec_ds_m": 2.2}}},
        },
        "telemetry": {
            1: {
                "filter_time_ms": 0.2,
                "received_at_ns": 1_050_000_000,  # 50 ms
                "nodes_map": {"N1": {"raw": {"moisture_pct": 27.5, "ec_ds_m": 2.3}, "filtered": {"moisture_pct": 27.5, "ec_ds_m": 2.3}}},
            },
            2: {
                "filter_time_ms": 0.3,
                "received_at_ns": 2_100_000_000,  # 100 ms
                "nodes_map": {"N1": {"raw": {"moisture_pct": 27.6, "ec_ds_m": 2.3}, "filtered": {"moisture_pct": 27.2, "ec_ds_m": 2.24}}},
            },
            3: {
                "filter_time_ms": 0.4,
                "received_at_ns": 6_500_000_000,  # 3500 ms (> 3s)
                "nodes_map": {"N1": {"raw": {"moisture_pct": 27.8, "ec_ds_m": 2.35}, "filtered": {"moisture_pct": 27.1, "ec_ds_m": 2.22}}},
            },
            # cycle 4 missing
        },
    }
    m = compute_run_metrics(run_data, warmup_cycles=2)
    assert m["timing"]["batches_over_3s"] == 1
    assert m["timing"]["batches_without_result"] == 1
    assert m["mae"]["moisture_pct"]["raw_mae"] == 0.8
    assert m["mae"]["moisture_pct"]["filtered_mae"] == 0.1
