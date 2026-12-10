from __future__ import annotations

import csv
import io
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from metrics import compute_run_metrics

BACKEND_HOST = os.getenv("BACKEND_HOST", "0.0.0.0")
BACKEND_PORT = int(os.getenv("BACKEND_PORT", "8081"))
STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(title="agri-twin-edge-poc Laptop Backend", version="1.0.0")


class ReferenceNodeIn(BaseModel):
    node_id: str
    moisture_pct: float
    ec_ds_m: float


class ReferenceBatchIn(BaseModel):
    run_id: str = Field(..., min_length=1)
    cycle_id: int = Field(..., ge=1)
    scenario: str = Field(default="noise")
    seed: Optional[int] = None
    timestamp_utc: Optional[str] = None
    sent_at_ns: int
    nodes: List[ReferenceNodeIn]


class TelemetryNodeIn(BaseModel):
    node_id: str
    raw: Dict[str, float]
    filtered: Dict[str, float]
    innovations_z: Optional[Dict[str, float]] = None


class TelemetryBatchIn(BaseModel):
    run_id: str = Field(..., min_length=1)
    cycle_id: int = Field(..., ge=1)
    scenario: str = Field(default="noise")
    filtered_at_utc: Optional[str] = None
    filter_time_ms: float
    deduplicated: bool = False
    nodes: List[TelemetryNodeIn]


class RunStore:
    """Thread-safe in-memory store linking simulator references and filtered telemetry."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._runs: Dict[str, Dict[str, Any]] = {}

    def _ensure_run(self, run_id: str, scenario: str) -> Dict[str, Any]:
        if run_id not in self._runs:
            self._runs[run_id] = {
                "run_id": run_id,
                "scenario": scenario,
                "created_at_ns": time.time_ns(),
                "references": {},
                "telemetry": {},
            }
        elif scenario and self._runs[run_id]["scenario"] == "unknown":
            self._runs[run_id]["scenario"] = scenario
        return self._runs[run_id]

    def add_reference(self, payload: ReferenceBatchIn) -> None:
        with self._lock:
            run = self._ensure_run(payload.run_id, payload.scenario)
            nodes_map = {
                n.node_id: {"moisture_pct": n.moisture_pct, "ec_ds_m": n.ec_ds_m}
                for n in payload.nodes
            }
            run["references"][payload.cycle_id] = {
                "cycle_id": payload.cycle_id,
                "timestamp_utc": payload.timestamp_utc,
                "sent_at_ns": payload.sent_at_ns,
                "nodes_map": nodes_map,
            }

    def add_telemetry(self, payload: TelemetryBatchIn, received_at_ns: int) -> None:
        with self._lock:
            run = self._ensure_run(payload.run_id, payload.scenario)
            existing = run["telemetry"].get(payload.cycle_id)
            new_nodes = {
                n.node_id: {
                    "raw": n.raw,
                    "filtered": n.filtered,
                    "innovations_z": n.innovations_z or {},
                }
                for n in payload.nodes
            }
            if existing is None:
                run["telemetry"][payload.cycle_id] = {
                    "cycle_id": payload.cycle_id,
                    "filtered_at_utc": payload.filtered_at_utc,
                    "filter_time_ms": payload.filter_time_ms,
                    "deduplicated": payload.deduplicated,
                    "received_at_ns": received_at_ns,
                    "nodes_map": new_nodes,
                }
            else:
                existing["nodes_map"].update(new_nodes)
                if not payload.deduplicated:
                    existing["filter_time_ms"] = round(
                        float(existing["filter_time_ms"]) + float(payload.filter_time_ms), 4
                    )
                    existing["received_at_ns"] = max(int(existing["received_at_ns"]), received_at_ns)

    def list_runs(self) -> List[Dict[str, Any]]:
        with self._lock:
            items: List[Dict[str, Any]] = []
            for run_id, r in self._runs.items():
                tel_keys = r["telemetry"].keys()
                ref_keys = r["references"].keys()
                items.append(
                    {
                        "run_id": run_id,
                        "scenario": r["scenario"],
                        "references_count": len(ref_keys),
                        "telemetry_count": len(tel_keys),
                        "latest_cycle_id": max(tel_keys) if tel_keys else None,
                    }
                )
            items.sort(key=lambda x: self._runs[x["run_id"]]["created_at_ns"], reverse=True)
            return items

    def get_run_snapshot(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            r = self._runs.get(run_id)
            if r is None:
                return None
            return {
                "run_id": r["run_id"],
                "scenario": r["scenario"],
                "references": dict(r["references"]),
                "telemetry": dict(r["telemetry"]),
            }


store = RunStore()


@app.get("/health")
def health() -> dict:
    return {
        "status": "healthy",
        "service": "agri-twin-edge-backend",
        "runs_count": len(store.list_runs()),
    }


@app.post("/api/references")
def ingest_reference(payload: ReferenceBatchIn) -> dict:
    store.add_reference(payload)
    return {"status": "ok", "run_id": payload.run_id, "cycle_id": payload.cycle_id}


class TelemetryBatchListIn(BaseModel):
    batches: List[TelemetryBatchIn]


@app.post("/api/telemetry")
def ingest_telemetry(payload: TelemetryBatchIn) -> dict:
    received_at_ns = time.time_ns()
    store.add_telemetry(payload, received_at_ns=received_at_ns)
    return {"status": "ok", "run_id": payload.run_id, "cycle_id": payload.cycle_id}


@app.post("/api/telemetry-batch")
def ingest_telemetry_batch(payload: TelemetryBatchListIn) -> dict:
    received_at_ns = time.time_ns()
    for item in payload.batches:
        store.add_telemetry(item, received_at_ns=received_at_ns)
    return {"status": "ok", "batches_ingested": len(payload.batches)}


@app.get("/api/runs")
def list_runs() -> dict:
    return {"runs": store.list_runs()}


@app.get("/api/series")
def get_series(
    run_id: str = Query(...),
    node_id: str = Query("N1"),
    variable: str = Query("moisture_pct"),
) -> dict:
    if variable not in ("moisture_pct", "ec_ds_m"):
        raise HTTPException(status_code=400, detail="variable must be moisture_pct or ec_ds_m")
    snap = store.get_run_snapshot(run_id)
    if snap is None:
        raise HTTPException(status_code=404, detail=f"run_id '{run_id}' not found")

    all_cycles = sorted(set(snap["references"].keys()) | set(snap["telemetry"].keys()))
    points: List[Dict[str, Any]] = []
    for cid in all_cycles:
        ref_rec = snap["references"].get(cid)
        tel_rec = snap["telemetry"].get(cid)
        ref_val = ref_rec["nodes_map"].get(node_id, {}).get(variable) if ref_rec else None
        raw_val = tel_rec["nodes_map"].get(node_id, {}).get("raw", {}).get(variable) if tel_rec else None
        filt_val = tel_rec["nodes_map"].get(node_id, {}).get("filtered", {}).get(variable) if tel_rec else None
        filter_time_ms = tel_rec["filter_time_ms"] if tel_rec else None
        rt_ms = None
        if ref_rec and tel_rec and ref_rec.get("sent_at_ns") and tel_rec.get("received_at_ns"):
            rt_ms = round((int(tel_rec["received_at_ns"]) - int(ref_rec["sent_at_ns"])) / 1_000_000.0, 4)
        points.append(
            {
                "cycle_id": cid,
                "reference": ref_val,
                "raw": raw_val,
                "filtered": filt_val,
                "filter_time_ms": filter_time_ms,
                "total_roundtrip_ms": rt_ms,
            }
        )

    latest_cycle = max(snap["telemetry"].keys()) if snap["telemetry"] else None
    return {
        "run_id": run_id,
        "scenario": snap["scenario"],
        "node_id": node_id,
        "variable": variable,
        "latest_cycle_id": latest_cycle,
        "points": points,
    }


@app.get("/api/metrics")
def get_metrics(
    run_id: str = Query(...),
    warmup_cycles: int = Query(2, ge=0),
) -> dict:
    snap = store.get_run_snapshot(run_id)
    if snap is None:
        raise HTTPException(status_code=404, detail=f"run_id '{run_id}' not found")
    return compute_run_metrics(snap, warmup_cycles=warmup_cycles)


@app.get("/api/export.csv")
def export_csv(run_id: str = Query(...)) -> Response:
    snap = store.get_run_snapshot(run_id)
    if snap is None:
        raise HTTPException(status_code=404, detail=f"run_id '{run_id}' not found")

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "run_id",
            "scenario",
            "cycle_id",
            "node_id",
            "moisture_ref",
            "moisture_raw",
            "moisture_filtered",
            "ec_ref",
            "ec_raw",
            "ec_filtered",
            "filter_time_ms",
            "total_roundtrip_ms",
            "deduplicated",
        ]
    )

    all_cycles = sorted(set(snap["references"].keys()) | set(snap["telemetry"].keys()))
    for cid in all_cycles:
        ref_rec = snap["references"].get(cid)
        tel_rec = snap["telemetry"].get(cid)
        rt_ms = ""
        if ref_rec and tel_rec and ref_rec.get("sent_at_ns") and tel_rec.get("received_at_ns"):
            rt_ms = f"{(int(tel_rec['received_at_ns']) - int(ref_rec['sent_at_ns'])) / 1_000_000.0:.4f}"
        ft_ms = f"{tel_rec['filter_time_ms']:.4f}" if tel_rec else ""
        dedup = str(tel_rec.get("deduplicated", False)) if tel_rec else ""

        node_ids = sorted(
            set(ref_rec["nodes_map"].keys() if ref_rec else [])
            | set(tel_rec["nodes_map"].keys() if tel_rec else [])
        )
        for nid in node_ids:
            ref_n = ref_rec["nodes_map"].get(nid, {}) if ref_rec else {}
            tel_n = tel_rec["nodes_map"].get(nid, {}) if tel_rec else {}
            raw_n = tel_n.get("raw", {})
            filt_n = tel_n.get("filtered", {})
            writer.writerow(
                [
                    run_id,
                    snap["scenario"],
                    cid,
                    nid,
                    ref_n.get("moisture_pct", ""),
                    raw_n.get("moisture_pct", ""),
                    filt_n.get("moisture_pct", ""),
                    ref_n.get("ec_ds_m", ""),
                    raw_n.get("ec_ds_m", ""),
                    filt_n.get("ec_ds_m", ""),
                    ft_ms,
                    rt_ms,
                    dedup,
                ]
            )

    filename = f"{run_id}_telemetry.csv"
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=BACKEND_HOST, port=BACKEND_PORT)
