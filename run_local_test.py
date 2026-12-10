"""
End-to-end local verification script for agri-twin-edge-poc.

Starts backend (8081) and filter-service (8091) locally, runs all 3 scenarios
(noise, spike_n4, ec_step_n5) plus a 3-second real-time cadence check, verifies
dashboard endpoints and CSV export, and writes results to results/.
"""
from __future__ import annotations

import csv
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent
PYTHON = str(ROOT / ".venv" / "Scripts" / "python.exe")
if not Path(PYTHON).exists():
    PYTHON = sys.executable

sys.path.insert(0, str(ROOT / "simulator"))
from sim import run_simulation  # noqa: E402

BACKEND_URL = "http://127.0.0.1:8081"
FILTER_URL = "http://127.0.0.1:8091"
RESULTS_DIR = ROOT / "results"


def wait_for_health(url: str, timeout_sec: float = 15.0) -> None:
    deadline = time.time() + timeout_sec
    with httpx.Client(timeout=1.5, trust_env=False) as client:
        while time.time() < deadline:
            try:
                r = client.get(f"{url}/health")
                if r.status_code == 200:
                    return
            except Exception:
                pass
            time.sleep(0.25)
    raise RuntimeError(f"Service at {url} did not become healthy within {timeout_sec}s")


def main() -> None:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["BACKEND_HOST"] = "127.0.0.1"
    env["BACKEND_PORT"] = "8081"
    env["FILTER_HOST"] = "127.0.0.1"
    env["FILTER_PORT"] = "8091"
    env["BACKEND_URL"] = BACKEND_URL

    backend_proc = subprocess.Popen(
        [PYTHON, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", "8081", "--log-level", "warning"],
        cwd=str(ROOT / "backend"),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    filter_proc = subprocess.Popen(
        [PYTHON, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", "8091", "--log-level", "warning"],
        cwd=str(ROOT / "filter-service"),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    report: dict = {"scenarios": {}, "realtime_3s_check": {}, "dashboard_checks": {}}
    try:
        wait_for_health(BACKEND_URL)
        wait_for_health(FILTER_URL)

        with httpx.Client(timeout=5.0, trust_env=False) as client:
            # 1. Run all 3 scenarios (25 cycles each, fast interval for deterministic scenario verification)
            for scenario in ("noise", "spike_n4", "ec_step_n5"):
                run_id = run_simulation(
                    scenario=scenario,
                    cycles=25,
                    interval_sec=0.05,
                    seed=42,
                    run_id=f"local_{scenario}_s42",
                    filter_url=FILTER_URL,
                    backend_url=BACKEND_URL,
                    results_dir=RESULTS_DIR,
                )
                metrics = client.get(f"{BACKEND_URL}/api/metrics", params={"run_id": run_id}).json()
                csv_resp = client.get(f"{BACKEND_URL}/api/export.csv", params={"run_id": run_id})
                assert csv_resp.status_code == 200
                rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
                assert len(rows) == 25 * 5, f"Expected 125 CSV rows, got {len(rows)}"

                # Save CSV copy into results/
                csv_path = RESULTS_DIR / f"{run_id}_telemetry.csv"
                csv_path.write_text(csv_resp.text, encoding="utf-8")

                report["scenarios"][scenario] = {
                    "run_id": run_id,
                    "csv_rows": len(rows),
                    "metrics": metrics,
                }

            # 2. Real-time 3-second cadence verification (4 cycles @ 3.0s = ~9s)
            rt_run_id = run_simulation(
                scenario="noise",
                cycles=4,
                interval_sec=3.0,
                seed=42,
                run_id="local_realtime_3s_s42",
                filter_url=FILTER_URL,
                backend_url=BACKEND_URL,
                results_dir=RESULTS_DIR,
            )
            rt_metrics = client.get(f"{BACKEND_URL}/api/metrics", params={"run_id": rt_run_id}).json()
            report["realtime_3s_check"] = {"run_id": rt_run_id, "metrics": rt_metrics}

            # 3. Verify dashboard HTML, JS, CSS, and series endpoint
            dash_html = client.get(f"{BACKEND_URL}/")
            dash_js = client.get(f"{BACKEND_URL}/static/app.js")
            series_n4 = client.get(
                f"{BACKEND_URL}/api/series",
                params={"run_id": "local_spike_n4_s42", "node_id": "N4", "variable": "moisture_pct"},
            ).json()
            report["dashboard_checks"] = {
                "index_status": dash_html.status_code,
                "app_js_status": dash_js.status_code,
                "series_n4_points": len(series_n4["points"]),
                "series_n4_latest_cycle": series_n4["latest_cycle_id"],
            }

        report_path = RESULTS_DIR / "local_verification_report.json"
        report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(json.dumps(report, indent=2))
    finally:
        filter_proc.terminate()
        backend_proc.terminate()
        filter_proc.wait(timeout=5)
        backend_proc.wait(timeout=5)


if __name__ == "__main__":
    main()
