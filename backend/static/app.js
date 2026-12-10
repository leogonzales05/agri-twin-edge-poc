const runSelect = document.getElementById("runSelect");
const nodeSelect = document.getElementById("nodeSelect");
const varSelect = document.getElementById("varSelect");
const refreshBtn = document.getElementById("refreshBtn");
const exportCsvBtn = document.getElementById("exportCsvBtn");
const latestCycleBadge = document.getElementById("latestCycleBadge");
const scenarioBadge = document.getElementById("scenarioBadge");
const chartTitle = document.getElementById("chartTitle");
const maeMetricsEl = document.getElementById("maeMetrics");
const timingMetricsEl = document.getElementById("timingMetrics");
const eventMetricsEl = document.getElementById("eventMetrics");
const canvas = document.getElementById("seriesCanvas");
const ctx = canvas.getContext("2d");

let currentRunId = "";

async function fetchJSON(url) {
  const res = await fetch(url);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

async function loadRuns() {
  const data = await fetchJSON("/api/runs");
  const runs = data.runs || [];
  const prev = runSelect.value || currentRunId;
  runSelect.innerHTML = "";

  if (runs.length === 0) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "Esperando corridas...";
    runSelect.appendChild(opt);
    currentRunId = "";
    return;
  }

  for (const r of runs) {
    const opt = document.createElement("option");
    opt.value = r.run_id;
    opt.textContent = `${r.run_id} (${r.scenario}, ciclos: ${r.telemetry_count})`;
    runSelect.appendChild(opt);
  }

  if (prev && runs.some((r) => r.run_id === prev)) {
    runSelect.value = prev;
  } else {
    runSelect.value = runs[0].run_id;
  }
  currentRunId = runSelect.value;
}

function drawChart(points, variable) {
  const W = canvas.width;
  const H = canvas.height;
  ctx.clearRect(0, 0, W, H);

  if (!points || points.length === 0) {
    ctx.fillStyle = "#94a3b8";
    ctx.font = "15px system-ui, sans-serif";
    ctx.fillText("Sin puntos disponibles para esta selección.", 24, H / 2);
    return;
  }

  const pad = { left: 62, right: 24, top: 24, bottom: 42 };
  const plotW = W - pad.left - pad.right;
  const plotH = H - pad.top - pad.bottom;

  const vals = [];
  for (const p of points) {
    if (p.reference !== null) vals.push(p.reference);
    if (p.raw !== null) vals.push(p.raw);
    if (p.filtered !== null) vals.push(p.filtered);
  }
  if (vals.length === 0) return;

  let minV = Math.min(...vals);
  let maxV = Math.max(...vals);
  if (maxV - minV < 0.2) {
    minV -= 0.5;
    maxV += 0.5;
  } else {
    const margin = (maxV - minV) * 0.1;
    minV -= margin;
    maxV += margin;
  }

  const xFor = (idx) =>
    points.length === 1 ? pad.left + plotW / 2 : pad.left + (idx / (points.length - 1)) * plotW;
  const yFor = (v) => pad.top + plotH - ((v - minV) / (maxV - minV)) * plotH;

  // Grid & Y labels
  ctx.strokeStyle = "#1e293b";
  ctx.lineWidth = 1;
  ctx.fillStyle = "#94a3b8";
  ctx.font = "12px system-ui, sans-serif";
  const ticks = 5;
  for (let i = 0; i <= ticks; i++) {
    const t = i / ticks;
    const y = pad.top + t * plotH;
    const val = maxV - t * (maxV - minV);
    ctx.beginPath();
    ctx.moveTo(pad.left, y);
    ctx.lineTo(W - pad.right, y);
    ctx.stroke();
    ctx.fillText(val.toFixed(2), 10, y + 4);
  }

  // X labels
  const step = Math.max(1, Math.floor(points.length / 10));
  for (let i = 0; i < points.length; i += step) {
    const x = xFor(i);
    ctx.fillText(`C${points[i].cycle_id}`, x - 10, H - 14);
  }

  function plotLine(key, color, width, dashed = false) {
    ctx.save();
    ctx.strokeStyle = color;
    ctx.lineWidth = width;
    if (dashed) ctx.setLineDash([6, 4]);
    ctx.beginPath();
    let started = false;
    points.forEach((p, idx) => {
      const v = p[key];
      if (v === null || v === undefined) return;
      const x = xFor(idx);
      const y = yFor(v);
      if (!started) {
        ctx.moveTo(x, y);
        started = true;
      } else {
        ctx.lineTo(x, y);
      }
    });
    ctx.stroke();
    ctx.restore();
  }

  plotLine("raw", "#f59e0b", 1.8, false);
  plotLine("reference", "#22c55e", 2.2, true);
  plotLine("filtered", "#38bdf8", 2.6, false);
}

function renderMetrics(m) {
  const unit = varSelect.value === "moisture_pct" ? "%" : "dS/m";
  const v = varSelect.value;
  const maeVar = m.mae && m.mae[v] ? m.mae[v] : null;
  if (maeVar) {
    maeMetricsEl.innerHTML = `
      <div class="metric-row"><span>MAE Cruda (${v})</span><strong>${maeVar.raw_mae ?? "—"} ${unit}</strong></div>
      <div class="metric-row"><span>MAE Filtrada (${v})</span><strong>${maeVar.filtered_mae ?? "—"} ${unit}</strong></div>
      <div class="metric-row"><span>Reducción de MAE</span><strong>${maeVar.mae_reduction_pct ?? "—"} %</strong></div>
      <div class="metric-row"><span class="muted">Warmup excluido (ambas)</span><span>${maeVar.warmup_cycles_excluded} ciclos</span></div>
    `;
  }

  const t = m.timing || {};
  const ft = t.filter_time_ms || {};
  const rt = t.total_roundtrip_ms || {};
  timingMetricsEl.innerHTML = `
    <div class="metric-row"><span>Filtrado (prom / P95)</span><strong>${ft.avg ?? "—"} / ${ft.p95 ?? "—"} ms</strong></div>
    <div class="metric-row"><span>Total envío→backend (prom / P95)</span><strong>${rt.avg ?? "—"} / ${rt.p95 ?? "—"} ms</strong></div>
    <div class="metric-row"><span>Lotes &gt; 3000 ms</span><strong>${t.batches_over_3s ?? 0}</strong></div>
    <div class="metric-row"><span>Lotes sin resultado</span><strong>${t.batches_without_result ?? 0}</strong></div>
  `;

  if (m.spike_n4) {
    const s = m.spike_n4[v] || m.spike_n4.moisture_pct;
    eventMetricsEl.innerHTML = `
      <div class="metric-row"><span>Pico N4 (ciclo ${s.spike_cycle})</span><strong>Atenuación ${s.attenuation_pct}%</strong></div>
      <div class="metric-row"><span>Error crudo → filtrado</span><strong>${s.raw_peak_error} → ${s.filtered_peak_error}</strong></div>
      <div class="metric-row"><span>Recuperación (tol ${s.tolerance})</span><strong>${s.recovery_cycles ?? "—"} ciclos</strong></div>
    `;
  } else if (m.ec_step_n5) {
    const e = m.ec_step_n5;
    eventMetricsEl.innerHTML = `
      <div class="metric-row"><span>Salto EC N5 (desde ciclo ${e.step_cycle})</span><strong>${e.ref_before} → ${e.ref_after} dS/m</strong></div>
      <div class="metric-row"><span>Objetivo 90%</span><strong>${e.target_90_pct} dS/m</strong></div>
      <div class="metric-row"><span>Ciclos hasta 90%</span><strong>${e.cycles_to_90_pct ?? "—"} ciclos</strong></div>
    `;
  } else {
    eventMetricsEl.innerHTML = `<span class="muted">Escenario base de ruido (sin evento inyectado).</span>`;
  }
}

async function refreshDashboard() {
  await loadRuns();
  if (!currentRunId) return;

  const nodeId = nodeSelect.value;
  const variable = varSelect.value;
  const [series, metrics] = await Promise.all([
    fetchJSON(`/api/series?run_id=${encodeURIComponent(currentRunId)}&node_id=${nodeId}&variable=${variable}`),
    fetchJSON(`/api/metrics?run_id=${encodeURIComponent(currentRunId)}`),
  ]);

  latestCycleBadge.textContent = `Último ciclo: ${series.latest_cycle_id ?? "—"}`;
  scenarioBadge.textContent = `Escenario: ${series.scenario}`;
  chartTitle.textContent = `${nodeId} · ${variable === "moisture_pct" ? "Humedad (%)" : "EC (dS/m)"}`;

  drawChart(series.points, variable);
  renderMetrics(metrics);
}

runSelect.addEventListener("change", () => {
  currentRunId = runSelect.value;
  refreshDashboard().catch(console.error);
});
nodeSelect.addEventListener("change", () => refreshDashboard().catch(console.error));
varSelect.addEventListener("change", () => refreshDashboard().catch(console.error));
refreshBtn.addEventListener("click", () => refreshDashboard().catch(console.error));
exportCsvBtn.addEventListener("click", () => {
  if (!currentRunId) return;
  window.location.href = `/api/export.csv?run_id=${encodeURIComponent(currentRunId)}`;
});

refreshDashboard().catch(console.error);
setInterval(() => refreshDashboard().catch(console.error), 3000);
