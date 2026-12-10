"""
Kalman filter module for agri-twin-edge-poc.

Provenance:
    Adapted from `digital-twin/data-engine/kalman_filter.py`
    (`ScalarKalmanFilter1D`, `KALMAN_QR_CONFIG`, `VARIABLE_DECIMALS`).
    Scoped to the 5 agricultural nodes (N1..N5) and 2 edge-POC variables
    (`moisture_pct`, `ec_ds_m`), with per-`run_id` state isolation and
    `(run_id, cycle_id)` idempotency tracking.
"""
from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

NODE_IDS: Tuple[str, ...] = ("N1", "N2", "N3", "N4", "N5")
VARIABLES: Tuple[str, ...] = ("moisture_pct", "ec_ds_m")

# Calibration (Q: process variance, R: measurement variance) from digital-twin
KALMAN_QR_CONFIG: Dict[str, Tuple[float, float]] = {
    "moisture_pct": (0.0950, 0.2704),
    "ec_ds_m": (0.0042, 0.004225),
}

VARIABLE_DECIMALS: Dict[str, int] = {
    "moisture_pct": 2,
    "ec_ds_m": 2,
}


@dataclass
class ScalarKalmanFilter1D:
    """1D scalar Kalman filter with Huber-like innovation gating for outlier spikes."""

    q_var: float
    r_var: float
    x_est: float = 0.0
    p_cov: float = 1.0
    initialized: bool = False

    def step(self, measurement: float) -> Tuple[float, float]:
        """Run Predict + Update for a scalar measurement; return (filtered_value, norm_innovation)."""
        z = float(measurement)
        if not self.initialized:
            self.x_est = z
            self.p_cov = self.r_var
            self.initialized = True
            return self.x_est, 0.0

        x_pred = self.x_est
        p_pred = self.p_cov + self.q_var

        innovation = z - x_pred
        nominal_s = (self.p_cov + self.q_var) + self.r_var
        norm_innovation = innovation / math.sqrt(max(1e-9, nominal_s))

        # Robust outlier gate: inflate R_eff when |z_innov| > 3.8
        abs_z = abs(norm_innovation)
        if abs_z > 3.8:
            r_eff = self.r_var * ((abs_z / 1.15) ** 2.8)
        else:
            r_eff = self.r_var

        kalman_gain = p_pred / (p_pred + r_eff)
        self.x_est = x_pred + kalman_gain * innovation
        self.p_cov = (1.0 - kalman_gain) * p_pred

        return self.x_est, float(norm_innovation)


class RunScopedKalmanManager:
    """
    Maintains an independent bank of Kalman filters (5 nodes x 2 variables) per `run_id`
    and deduplicates repeated `(run_id, cycle_id)` batches.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._runs: Dict[str, Dict[str, Dict[str, ScalarKalmanFilter1D]]] = {}
        # Cache per (run_id, cycle_id, node_id) so both multi-node batches and
        # concurrent single-node sensor requests deduplicate independently.
        self._processed_nodes: Dict[str, Dict[Tuple[int, str], Dict[str, Any]]] = {}

    def _get_or_create_run_bank(self, run_id: str) -> Dict[str, Dict[str, ScalarKalmanFilter1D]]:
        if run_id not in self._runs:
            bank: Dict[str, Dict[str, ScalarKalmanFilter1D]] = {}
            for nid in NODE_IDS:
                bank[nid] = {
                    var: ScalarKalmanFilter1D(
                        q_var=KALMAN_QR_CONFIG[var][0],
                        r_var=KALMAN_QR_CONFIG[var][1],
                    )
                    for var in VARIABLES
                }
            self._runs[run_id] = bank
            self._processed_nodes[run_id] = {}
        return self._runs[run_id]

    def process_batch(
        self,
        run_id: str,
        cycle_id: int,
        readings: List[Dict[str, Any]],
    ) -> Tuple[List[Dict[str, Any]], bool]:
        """
        Filter all node readings for `(run_id, cycle_id)`.
        If a `(run_id, cycle_id, node_id)` was already processed, returns its cached
        result without updating that node's filter state a second time.
        """
        with self._lock:
            bank = self._get_or_create_run_bank(run_id)
            run_cache = self._processed_nodes[run_id]

            results: List[Dict[str, Any]] = []
            all_deduplicated = True
            for item in readings:
                node_id = str(item["node_id"])
                cache_key = (cycle_id, node_id)
                if cache_key in run_cache:
                    results.append(run_cache[cache_key])
                    continue

                all_deduplicated = False
                if node_id not in bank:
                    bank[node_id] = {
                        var: ScalarKalmanFilter1D(
                            q_var=KALMAN_QR_CONFIG[var][0],
                            r_var=KALMAN_QR_CONFIG[var][1],
                        )
                        for var in VARIABLES
                    }
                node_filters = bank[node_id]
                raw_vals: Dict[str, float] = {}
                filtered_vals: Dict[str, float] = {}
                innovations_z: Dict[str, float] = {}
                for var in VARIABLES:
                    raw_v = float(item[var])
                    est, z_innov = node_filters[var].step(raw_v)
                    raw_vals[var] = round(raw_v, VARIABLE_DECIMALS[var])
                    filtered_vals[var] = round(est, VARIABLE_DECIMALS[var])
                    innovations_z[var] = round(z_innov, 3)

                node_res = {
                    "node_id": node_id,
                    "raw": raw_vals,
                    "filtered": filtered_vals,
                    "innovations_z": innovations_z,
                }
                run_cache[cache_key] = node_res
                results.append(node_res)

            return results, (all_deduplicated and len(readings) > 0)

    def stats(self) -> Dict[str, int]:
        with self._lock:
            total_node_cycles = sum(len(nodes) for nodes in self._processed_nodes.values())
            return {
                "active_runs": len(self._runs),
                "processed_batches": total_node_cycles,
            }
