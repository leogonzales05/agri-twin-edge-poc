from __future__ import annotations

import os
import queue
import threading
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import FastAPI
from pydantic import BaseModel, Field

from kalman_filter import RunScopedKalmanManager

FILTER_HOST = os.getenv("FILTER_HOST", "0.0.0.0")
FILTER_PORT = int(os.getenv("FILTER_PORT", "8091"))
BACKEND_URL = os.getenv("BACKEND_URL", "http://127.0.0.1:8081").rstrip("/")
FORWARD_TIMEOUT_SEC = float(os.getenv("FORWARD_TIMEOUT_SEC", "2.5"))
FORWARD_MODE = os.getenv("FORWARD_MODE", "sync").strip().lower()  # "sync" | "async_batch"
BATCH_FLUSH_INTERVAL_SEC = float(os.getenv("BATCH_FLUSH_INTERVAL_SEC", "0.5"))
BATCH_MAX_SIZE = int(os.getenv("BATCH_MAX_SIZE", "250"))

app = FastAPI(title="agri-twin-edge-poc Filter Service", version="1.1.0")
kalman_manager = RunScopedKalmanManager()
forward_client = httpx.Client(timeout=FORWARD_TIMEOUT_SEC, trust_env=False)
forward_lock = threading.Lock()
async_queue: queue.Queue = queue.Queue(maxsize=10000)
worker_stats = {"batches_flushed": 0, "flush_errors": 0}


def _send_telemetry_batch(items: List[Dict[str, Any]]) -> Tuple[bool, Optional[int], Optional[str]]:
    """Consolidate queued items by (run_id, cycle_id) and POST to /api/telemetry-batch."""
    if not BACKEND_URL or not items:
        return False, None, None

    grouped: Dict[Tuple[str, int], Dict[str, Any]] = {}
    for item in items:
        key = (item["run_id"], item["cycle_id"])
        if key not in grouped:
            grouped[key] = {
                "run_id": item["run_id"],
                "cycle_id": item["cycle_id"],
                "scenario": item["scenario"],
                "filtered_at_utc": item["filtered_at_utc"],
                "filter_time_ms": item["filter_time_ms"],
                "deduplicated": item["deduplicated"],
                "nodes": list(item["nodes"]),
            }
        else:
            grouped[key]["nodes"].extend(item["nodes"])
            grouped[key]["filter_time_ms"] = round(
                grouped[key]["filter_time_ms"] + item["filter_time_ms"], 4
            )

    payload = {"batches": list(grouped.values())}
    try:
        with forward_lock:
            resp = forward_client.post(f"{BACKEND_URL}/api/telemetry-batch", json=payload)
        ok = 200 <= resp.status_code < 300
        return ok, resp.status_code, (None if ok else f"HTTP {resp.status_code}")
    except Exception as exc:
        return False, None, str(exc)


def _async_batch_worker() -> None:
    while True:
        batch: List[Dict[str, Any]] = []
        try:
            first = async_queue.get(timeout=BATCH_FLUSH_INTERVAL_SEC)
            batch.append(first)
        except queue.Empty:
            continue

        deadline = time.monotonic() + BATCH_FLUSH_INTERVAL_SEC
        while len(batch) < BATCH_MAX_SIZE:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                batch.append(async_queue.get(timeout=min(0.05, remaining)))
            except queue.Empty:
                if async_queue.empty():
                    break

        ok, _, _ = _send_telemetry_batch(batch)
        if ok:
            worker_stats["batches_flushed"] += 1
        else:
            worker_stats["flush_errors"] += 1


@app.on_event("startup")
def _start_worker() -> None:
    if FORWARD_MODE == "async_batch":
        t = threading.Thread(target=_async_batch_worker, daemon=True, name="async-batch-forwarder")
        t.start()


class NodeReadingIn(BaseModel):
    node_id: str
    moisture_pct: float
    ec_ds_m: float


class FilterBatchRequest(BaseModel):
    run_id: str = Field(..., min_length=1)
    cycle_id: int = Field(..., ge=1)
    scenario: str = Field(default="noise")
    timestamp_utc: Optional[str] = None
    readings: List[NodeReadingIn] = Field(..., min_length=1)


@app.get("/health")
def health() -> dict:
    s = kalman_manager.stats()
    return {
        "status": "healthy",
        "service": "agri-twin-edge-filter",
        "backend_url": BACKEND_URL,
        "forward_mode": FORWARD_MODE,
        "queue_depth": async_queue.qsize(),
        "batches_flushed": worker_stats["batches_flushed"],
        "flush_errors": worker_stats["flush_errors"],
        "active_runs": s["active_runs"],
        "processed_batches": s["processed_batches"],
    }


@app.post("/api/v1/filter-batch")
def filter_batch(payload: FilterBatchRequest) -> dict:
    t0_ns = time.perf_counter_ns()
    reading_dicts = [r.model_dump() for r in payload.readings]
    results, deduplicated = kalman_manager.process_batch(
        run_id=payload.run_id,
        cycle_id=payload.cycle_id,
        readings=reading_dicts,
    )
    filter_time_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 4)

    filtered_at_utc = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    forward_payload = {
        "run_id": payload.run_id,
        "cycle_id": payload.cycle_id,
        "scenario": payload.scenario,
        "filtered_at_utc": filtered_at_utc,
        "filter_time_ms": filter_time_ms,
        "deduplicated": deduplicated,
        "nodes": results,
    }

    forwarded = False
    queued = False
    forward_status: Optional[int] = None
    forward_error: Optional[str] = None

    if FORWARD_MODE == "async_batch":
        if BACKEND_URL:
            try:
                async_queue.put_nowait(forward_payload)
                queued = True
            except queue.Full:
                forward_error = "async_queue_full"
    elif BACKEND_URL:
        try:
            with forward_lock:
                resp = forward_client.post(f"{BACKEND_URL}/api/telemetry", json=forward_payload)
            forward_status = resp.status_code
            forwarded = 200 <= resp.status_code < 300
            if not forwarded:
                forward_error = f"HTTP {resp.status_code}"
        except Exception as exc:
            forward_error = str(exc)

    return {
        "status": "ok",
        "run_id": payload.run_id,
        "cycle_id": payload.cycle_id,
        "scenario": payload.scenario,
        "deduplicated": deduplicated,
        "filter_time_ms": filter_time_ms,
        "forward_mode": FORWARD_MODE,
        "queued": queued,
        "forwarded": forwarded,
        "forward_status": forward_status,
        "forward_error": forward_error,
        "nodes": results,
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=FILTER_HOST, port=FILTER_PORT)
