"""
Stepped capacity & stress benchmark for agri-twin-edge-poc.

Tests how many sensor nodes (N1..Nk) the Raspberry Pi filter-service can handle
before exceeding the 3-second budget or dropping readings, in two modes:
  - batch:      1 HTTP POST containing all N nodes per cycle
  - concurrent: N concurrent HTTP POSTs (1 per sensor) per cycle

Can run against a live Raspberry Pi (--filter-url http://192.168.51.233:8091)
or in --local-self-test mode (spawns local backend & filter-service).
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import random
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import httpx

ROOT = Path(__file__).resolve().parent
RESULTS_DIR = ROOT / "results"


def build_nodes(num_nodes: int, rng: random.Random) -> tuple[list[dict], list[dict]]:
    refs: List[Dict[str, Any]] = []
    readings: List[Dict[str, Any]] = []
    for i in range(1, num_nodes + 1):
        nid = f"N{i}"
        m_ref = round(25.0 + (i % 7) * 0.8, 2)
        ec_ref = round(2.2 + (i % 5) * 0.3, 2)
        refs.append({"node_id": nid, "moisture_pct": m_ref, "ec_ds_m": ec_ref})
        readings.append(
            {
                "node_id": nid,
                "moisture_pct": round(m_ref + rng.gauss(0.0, 0.52), 2),
                "ec_ds_m": round(ec_ref + rng.gauss(0.0, 0.065), 2),
            }
        )
    return refs, readings


def run_stage(
    num_nodes: int,
    cycles: int,
    interval_sec: float,
    mode: str,
    filter_url: str,
    backend_url: str,
    seed: int = 42,
    max_workers: int = 64,
    settle_wait_sec: float = 1.5,
) -> Dict[str, Any]:
    rng = random.Random(seed + num_nodes)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_id = f"stress_{mode}_n{num_nodes}_{ts}"

    filter_ep = f"{filter_url.rstrip('/')}/api/v1/filter-batch"
    ref_ep = f"{backend_url.rstrip('/')}/api/references"

    http_errors = 0
    with httpx.Client(timeout=5.0, trust_env=False) as client:
        for cycle_id in range(1, cycles + 1):
            t_cycle = time.perf_counter()
            refs, readings = build_nodes(num_nodes, rng)
            sent_at_ns = time.time_ns()
            timestamp_utc = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

            client.post(
                ref_ep,
                json={
                    "run_id": run_id,
                    "cycle_id": cycle_id,
                    "scenario": "noise",
                    "seed": seed,
                    "timestamp_utc": timestamp_utc,
                    "sent_at_ns": sent_at_ns,
                    "nodes": refs,
                },
            )

            if mode == "batch":
                try:
                    r = client.post(
                        filter_ep,
                        json={
                            "run_id": run_id,
                            "cycle_id": cycle_id,
                            "scenario": "noise",
                            "timestamp_utc": timestamp_utc,
                            "readings": readings,
                        },
                    )
                    if r.status_code >= 400:
                        http_errors += 1
                except Exception:
                    http_errors += 1
            else:
                # Concurrent: 1 HTTP POST per sensor node
                def _send_one(reading: dict) -> bool:
                    with httpx.Client(timeout=5.0, trust_env=False) as c_one:
                        resp = c_one.post(
                            filter_ep,
                            json={
                                "run_id": run_id,
                                "cycle_id": cycle_id,
                                "scenario": "noise",
                                "timestamp_utc": timestamp_utc,
                                "readings": [reading],
                            },
                        )
                        return 200 <= resp.status_code < 300

                workers = min(max_workers, num_nodes)
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futs = [pool.submit(_send_one, rd) for rd in readings]
                    for fut in as_completed(futs):
                        try:
                            if not fut.result():
                                http_errors += 1
                        except Exception:
                            http_errors += 1

            if cycle_id < cycles and interval_sec > 0:
                rem = interval_sec - (time.perf_counter() - t_cycle)
                if rem > 0:
                    time.sleep(rem)

        # Allow async_batch forwarder to flush final cycle
        time.sleep(settle_wait_sec)

        metrics = client.get(f"{backend_url.rstrip('/')}/api/metrics", params={"run_id": run_id}).json()
        csv_resp = client.get(f"{backend_url.rstrip('/')}/api/export.csv", params={"run_id": run_id})
        received_rows = 0
        if csv_resp.status_code == 200:
            rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
            received_rows = sum(1 for r in rows if r.get("moisture_filtered") not in ("", None))

    expected_rows = num_nodes * cycles
    timing = metrics.get("timing", {})
    rt = timing.get("total_roundtrip_ms", {})
    ft = timing.get("filter_time_ms", {})

    degraded = (
        http_errors > 0
        or timing.get("batches_without_result", 0) > 0
        or timing.get("batches_over_3s", 0) > 0
        or received_rows < expected_rows
    )

    return {
        "nodes": num_nodes,
        "cycles": cycles,
        "mode": mode,
        "run_id": run_id,
        "expected_readings": expected_rows,
        "received_readings": received_rows,
        "http_errors": http_errors,
        "filter_avg_ms": ft.get("avg"),
        "filter_p95_ms": ft.get("p95"),
        "roundtrip_avg_ms": rt.get("avg"),
        "roundtrip_p95_ms": rt.get("p95"),
        "roundtrip_max_ms": rt.get("max"),
        "batches_over_3s": timing.get("batches_over_3s", 0),
        "batches_without_result": timing.get("batches_without_result", 0),
        "status": "DEGRADED" if degraded else "OK",
    }


def _wait_health(url: str) -> None:
    with httpx.Client(timeout=1.5, trust_env=False) as c:
        for _ in range(40):
            try:
                if c.get(f"{url}/health").status_code == 200:
                    return
            except Exception:
                pass
            time.sleep(0.25)
    raise RuntimeError(f"Service {url} not healthy")


def main() -> None:
    parser = argparse.ArgumentParser(description="Stepped capacity benchmark for agri-twin-edge-poc")
    parser.add_argument("--nodes-list", type=str, default="5,25,50,100")
    parser.add_argument("--cycles", type=int, default=4)
    parser.add_argument("--interval", type=float, default=3.0)
    parser.add_argument("--mode", choices=("batch", "concurrent"), default="concurrent")
    parser.add_argument("--filter-url", type=str, default="http://127.0.0.1:8091")
    parser.add_argument("--backend-url", type=str, default="http://127.0.0.1:8081")
    parser.add_argument("--forward-mode", choices=("sync", "async_batch"), default="async_batch",
                        help="Only used with --local-self-test")
    parser.add_argument("--local-self-test", action="store_true")
    args = parser.parse_args()

    nodes_list = [int(x.strip()) for x in args.nodes_list.split(",") if x.strip()]
    procs: List[subprocess.Popen] = []

    try:
        if args.local_self_test:
            py = str(ROOT / ".venv" / "Scripts" / "python.exe")
            if not Path(py).exists():
                py = sys.executable
            env = os.environ.copy()
            env["BACKEND_URL"] = args.backend_url
            env["FORWARD_MODE"] = args.forward_mode
            env["BATCH_FLUSH_INTERVAL_SEC"] = "0.3"
            procs.append(
                subprocess.Popen(
                    [py, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", "8081", "--log-level", "warning"],
                    cwd=str(ROOT / "backend"),
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            )
            procs.append(
                subprocess.Popen(
                    [py, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", "8091", "--log-level", "warning"],
                    cwd=str(ROOT / "filter-service"),
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            )
            _wait_health(args.backend_url)
            _wait_health(args.filter_url)

        results: List[Dict[str, Any]] = []
        print(f"Running stress test: mode={args.mode}, nodes={nodes_list}, cycles={args.cycles}, interval={args.interval}s")
        for n in nodes_list:
            res = run_stage(
                num_nodes=n,
                cycles=args.cycles,
                interval_sec=args.interval,
                mode=args.mode,
                filter_url=args.filter_url,
                backend_url=args.backend_url,
            )
            results.append(res)
            print(
                f"N={n:>4} | recv={res['received_readings']}/{res['expected_readings']} | "
                f"err={res['http_errors']} | filter_avg={res['filter_avg_ms']}ms | "
                f"rt_p95={res['roundtrip_p95_ms']}ms | >3s={res['batches_over_3s']} | {res['status']}"
            )

        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        out_path = RESULTS_DIR / "stress_test_report.json"
        out_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
        print(f"Saved stress report to {out_path}")
    finally:
        for p in procs:
            p.terminate()
            p.wait(timeout=5)


if __name__ == "__main__":
    main()
