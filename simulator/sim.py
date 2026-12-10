"""
Agricultural 5-node simulator for agri-twin-edge-poc (runs on laptop).

Generates moisture_pct (%) and ec_ds_m (dS/m) for nodes N1..N5 every 3 seconds
(configurable), saves reference values locally before adding noise/faults,
registers reference + send timestamp on the laptop backend, and sends the
simulated sensor batch to the filtering service (Raspberry Pi or local).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import httpx

NODE_BASELINES: Dict[str, Dict[str, float]] = {
    "N1": {"moisture_pct": 27.40, "ec_ds_m": 2.28},
    "N2": {"moisture_pct": 30.20, "ec_ds_m": 1.92},
    "N3": {"moisture_pct": 28.10, "ec_ds_m": 2.34},
    "N4": {"moisture_pct": 18.60, "ec_ds_m": 2.76},
    "N5": {"moisture_pct": 25.80, "ec_ds_m": 3.58},
}

# Coherent with digital-twin/data-engine/physics_model.py SENSOR_NOISE_STD
NOISE_STD: Dict[str, float] = {
    "moisture_pct": 0.52,
    "ec_ds_m": 0.065,
}

# Coherent with digital-twin/data-engine/physics_model.py spike_magnitudes
SPIKE_MAGNITUDES: Dict[str, float] = {
    "moisture_pct": 16.50,
    "ec_ds_m": 3.45,
}

SCENARIOS: Tuple[str, ...] = ("noise", "spike_n4", "ec_step_n5")


def compute_reference_state(
    scenario: str,
    cycle_id: int,
    spike_cycle: int = 10,
    step_cycle: int = 10,
    ec_step_total: float = 1.50,
    ec_ramp_cycles: int = 6,
) -> Dict[str, Dict[str, float]]:
    """
    Compute deterministic ground-truth soil reference values for N1..N5 at `cycle_id`
    before any measurement noise or sensor-only fault is added.
    """
    refs: Dict[str, Dict[str, float]] = {}
    for idx, (node_id, base) in enumerate(NODE_BASELINES.items()):
        # Gentle, realistic slow soil variation across cycles
        phase = (cycle_id - 1) * 0.12 + idx * 0.7
        moisture = base["moisture_pct"] - 0.025 * (cycle_id - 1) + 0.18 * math.sin(phase)
        ec = base["ec_ds_m"] + 0.008 * math.sin(phase * 0.8)

        # Scenario 3: sustained EC increase in N5 changes the true simulated soil reference
        if scenario == "ec_step_n5" and node_id == "N5" and cycle_id >= step_cycle:
            progress = min(1.0, (cycle_id - step_cycle + 1) / float(max(1, ec_ramp_cycles)))
            ec += ec_step_total * progress

        refs[node_id] = {
            "moisture_pct": round(moisture, 2),
            "ec_ds_m": round(ec, 2),
        }
    return refs


def apply_sensor_noise_and_faults(
    refs: Dict[str, Dict[str, float]],
    scenario: str,
    cycle_id: int,
    rng: random.Random,
    spike_cycle: int = 10,
) -> List[Dict[str, object]]:
    """Apply Gaussian measurement noise and (for spike_n4) a sensor-only spike on N4."""
    readings: List[Dict[str, object]] = []
    for node_id, ref_vals in refs.items():
        m_raw = ref_vals["moisture_pct"] + rng.gauss(0.0, NOISE_STD["moisture_pct"])
        ec_raw = ref_vals["ec_ds_m"] + rng.gauss(0.0, NOISE_STD["ec_ds_m"])

        if scenario == "spike_n4" and node_id == "N4" and cycle_id == spike_cycle:
            m_raw += SPIKE_MAGNITUDES["moisture_pct"]
            ec_raw += SPIKE_MAGNITUDES["ec_ds_m"]

        readings.append(
            {
                "node_id": node_id,
                "moisture_pct": round(max(0.5, min(75.0, m_raw)), 2),
                "ec_ds_m": round(max(0.05, min(16.0, ec_raw)), 2),
            }
        )
    return readings


def run_simulation(
    scenario: str,
    cycles: int = 30,
    interval_sec: float = 3.0,
    seed: int = 42,
    run_id: Optional[str] = None,
    filter_url: str = "http://127.0.0.1:8091",
    backend_url: str = "http://127.0.0.1:8081",
    results_dir: Path = Path("results"),
    spike_cycle: int = 10,
    step_cycle: int = 10,
    timeout_sec: float = 5.0,
) -> str:
    if scenario not in SCENARIOS:
        raise ValueError(f"Unknown scenario '{scenario}'. Must be one of {SCENARIOS}.")

    if not run_id:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        run_id = f"{scenario}_s{seed}_{ts}"

    results_dir.mkdir(parents=True, exist_ok=True)
    ref_file = results_dir / f"{run_id}_references.jsonl"
    rng = random.Random(seed)

    filter_endpoint = f"{filter_url.rstrip('/')}/api/v1/filter-batch"
    ref_endpoint = f"{backend_url.rstrip('/')}/api/references"

    with httpx.Client(timeout=timeout_sec, trust_env=False) as client, ref_file.open("w", encoding="utf-8") as fh:
        for cycle_id in range(1, cycles + 1):
            cycle_start = time.perf_counter()

            refs = compute_reference_state(
                scenario=scenario,
                cycle_id=cycle_id,
                spike_cycle=spike_cycle,
                step_cycle=step_cycle,
            )
            readings = apply_sensor_noise_and_faults(
                refs=refs,
                scenario=scenario,
                cycle_id=cycle_id,
                rng=rng,
                spike_cycle=spike_cycle,
            )

            sent_at_ns = time.time_ns()
            timestamp_utc = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

            ref_record = {
                "run_id": run_id,
                "cycle_id": cycle_id,
                "scenario": scenario,
                "seed": seed,
                "timestamp_utc": timestamp_utc,
                "sent_at_ns": sent_at_ns,
                "nodes": [
                    {
                        "node_id": nid,
                        "moisture_pct": refs[nid]["moisture_pct"],
                        "ec_ds_m": refs[nid]["ec_ds_m"],
                    }
                    for nid in NODE_BASELINES
                ],
            }
            fh.write(json.dumps(ref_record) + "\n")
            fh.flush()

            # Register reference + laptop send timestamp on the laptop backend
            try:
                client.post(ref_endpoint, json=ref_record)
            except Exception as exc:
                print(f"[WARN] cycle={cycle_id} failed to register reference on backend: {exc}")

            batch_payload = {
                "run_id": run_id,
                "cycle_id": cycle_id,
                "scenario": scenario,
                "timestamp_utc": timestamp_utc,
                "readings": readings,
            }
            try:
                resp = client.post(filter_endpoint, json=batch_payload)
                if resp.status_code >= 400:
                    print(f"[WARN] cycle={cycle_id} filter-service HTTP {resp.status_code}: {resp.text}")
            except Exception as exc:
                print(f"[WARN] cycle={cycle_id} failed to send batch to filter-service: {exc}")

            if cycle_id < cycles and interval_sec > 0:
                elapsed = time.perf_counter() - cycle_start
                remaining = interval_sec - elapsed
                if remaining > 0:
                    time.sleep(remaining)

    return run_id


def main() -> None:
    parser = argparse.ArgumentParser(description="agri-twin-edge-poc 5-node agricultural simulator")
    parser.add_argument("--scenario", choices=SCENARIOS, default="noise")
    parser.add_argument("--cycles", type=int, default=30)
    parser.add_argument("--interval", type=float, default=float(os.getenv("SIM_INTERVAL_SEC", "3.0")))
    parser.add_argument("--seed", type=int, default=int(os.getenv("SIM_SEED", "42")))
    parser.add_argument("--run-id", type=str, default=None)
    parser.add_argument("--filter-url", type=str, default=os.getenv("FILTER_URL", "http://127.0.0.1:8091"))
    parser.add_argument("--backend-url", type=str, default=os.getenv("BACKEND_URL", "http://127.0.0.1:8081"))
    parser.add_argument("--results-dir", type=Path, default=Path(__file__).resolve().parent.parent / "results")
    parser.add_argument("--spike-cycle", type=int, default=10)
    parser.add_argument("--step-cycle", type=int, default=10)
    args = parser.parse_args()

    run_id = run_simulation(
        scenario=args.scenario,
        cycles=args.cycles,
        interval_sec=args.interval,
        seed=args.seed,
        run_id=args.run_id,
        filter_url=args.filter_url,
        backend_url=args.backend_url,
        results_dir=args.results_dir,
        spike_cycle=args.spike_cycle,
        step_cycle=args.step_cycle,
    )
    print(f"Simulation completed: run_id={run_id} scenario={args.scenario} cycles={args.cycles}")


if __name__ == "__main__":
    main()
