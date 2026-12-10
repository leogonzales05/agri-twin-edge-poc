# agri-twin-edge-poc

Prototipo independiente para medir si una **Raspberry Pi** (Linux ARM64) puede recibir lecturas simuladas de 5 nodos agrícolas (`N1`..`N5`) cada 3 segundos, filtrarlas con un filtro de Kalman 1D y reenviarlas a un backend y dashboard en la laptop.

> **Procedencia del filtro de Kalman:** `filter-service/kalman_filter.py` adapta `ScalarKalmanFilter1D`, `KALMAN_QR_CONFIG` y `VARIABLE_DECIMALS` desde `digital-twin/data-engine/kalman_filter.py` (tratado como referencia de solo lectura), acotado a `moisture_pct` (%) y `ec_ds_m` (dS/m) con aislamiento por `run_id` e idempotencia por `(run_id, cycle_id)`.

---

## Estructura del proyecto

- `simulator/sim.py`: Simulador de 5 nodos (`N1`..`N5`) con semilla configurable, guardado local de referencias antes de ruido/fallas (`results/<run_id>_references.jsonl`) y tres escenarios (`noise`, `spike_n4`, `ec_step_n5`).
- `filter-service/`: Servicio Python (FastAPI + Uvicorn) con `/health`, `/api/v1/filter-batch`, `Dockerfile` compatible con Linux ARM64 y `.env.example`.
- `backend/`: Backend ligero en Python + dashboard propio en `backend/static/` (curvas cruda, filtrada y de referencia, selectores de corrida/nodo/variable, último ciclo recibido, métricas y exportación a CSV).
- `backend/metrics.py`: Cálculo de MAE (excluyendo `warmup_cycles = 2` ciclos iniciales en **ambas** señales, cruda y filtrada), atenuación y recuperación de pico en `N4` (tolerancias: `0.50 %` para humedad, `0.10 dS/m` para EC), ciclos hasta el 90 % del aumento de EC en `N5`, y tiempos (`filter_time_ms` vs `total_roundtrip_ms` medido con el reloj de la laptop).
- `tests/`: Pruebas unitarias con `pytest`.
- `run_local_test.py`: Prueba integral local de los 3 escenarios, cadencia de 3 s, dashboard y CSV.

---

## 1. Ejecución local en Windows (PowerShell)

Activa o usa el entorno virtual dentro del proyecto (`.venv`):

```powershell
cd d:\ARCHIVOS\Projects\agri-twin-edge-poc
```

### Terminal 1 — Backend y Dashboard en la laptop (puerto `8081`)

```powershell
$env:BACKEND_HOST = "0.0.0.0"
$env:BACKEND_PORT = "8081"
.\.venv\Scripts\python.exe -m uvicorn main:app --app-dir backend --host 0.0.0.0 --port 8081
```

Dashboard disponible en: `http://127.0.0.1:8081/`

### Terminal 2 — Servicio de filtrado en modo local (puerto `8091`)

```powershell
$env:FILTER_HOST = "0.0.0.0"
$env:FILTER_PORT = "8091"
$env:BACKEND_URL = "http://127.0.0.1:8081"
.\.venv\Scripts\python.exe -m uvicorn main:app --app-dir filter-service --host 0.0.0.0 --port 8091
```

### Terminal 3 — Simulador en la laptop (lote cada 3 segundos)

```powershell
# Escenario 1: Ruido de medición
.\.venv\Scripts\python.exe simulator\sim.py --scenario noise --cycles 30 --interval 3.0 --seed 42

# Escenario 2: Pico de sensor en N4 (ciclo 10)
.\.venv\Scripts\python.exe simulator\sim.py --scenario spike_n4 --cycles 30 --interval 3.0 --seed 42

# Escenario 3: Aumento sostenido de EC en N5 (desde ciclo 10)
.\.venv\Scripts\python.exe simulator\sim.py --scenario ec_step_n5 --cycles 30 --interval 3.0 --seed 42
```

### Pruebas unitarias y verificación integral local

```powershell
.\.venv\Scripts\python.exe -m pytest tests -v
.\.venv\Scripts\python.exe run_local_test.py
```

---

## 2. Despliegue en Raspberry Pi (Linux ARM64)

Marcadores de red de ejemplo:
- **Raspberry Pi:** `192.168.51.233`
- **Laptop (Backend + Simulador):** `192.168.51.207`

Una vez copiada la carpeta `agri-twin-edge-poc` a la Raspberry Pi:

```bash
cd ~/agri-twin-edge-poc/filter-service

# Construir imagen Docker para Linux ARM64
docker build -t agri-twin-filter:arm64 .

# Ejecutar contenedor persistente durante toda la corrida
docker run -d \
  --name agri-twin-filter \
  --restart unless-stopped \
  -p 8091:8091 \
  -e FILTER_HOST=0.0.0.0 \
  -e FILTER_PORT=8091 \
  -e BACKEND_URL=http://192.168.51.207:8081 \
  -e FORWARD_TIMEOUT_SEC=2.5 \
  -e FORWARD_MODE=async_batch \
  -e BATCH_FLUSH_INTERVAL_SEC=0.5 \
  -e BATCH_MAX_SIZE=250 \
  agri-twin-filter:arm64

# Verificar salud del servicio en la Raspberry Pi
curl http://192.168.51.233:8091/health
```

> `FORWARD_MODE` soporta `sync` (reenvío inmediato por petición) o `async_batch` (cola en memoria + micro-batching hacia `/api/telemetry-batch` cada `BATCH_FLUSH_INTERVAL_SEC`).

Luego, en la laptop (`192.168.51.207`), inicia el backend (`0.0.0.0:8081`) y apunta el simulador a la Raspberry Pi:

```powershell
.\.venv\Scripts\python.exe simulator\sim.py `
  --scenario spike_n4 `
  --cycles 30 `
  --interval 3.0 `
  --seed 42 `
  --filter-url http://192.168.51.233:8091 `
  --backend-url http://127.0.0.1:8081
```

---

## 3. Prueba de estrés escalonada (`stress_test.py`)

Permite medir hasta cuántos nodos concurrentes soporta la Raspberry Pi antes de superar 3 s o perder lecturas (guarda el reporte en `results/stress_test_report.json`):

```powershell
# Contra Raspberry Pi (ej. 192.168.51.236)
.\.venv\Scripts\python.exe stress_test.py `
  --nodes-list 5,25,50,100,200 `
  --cycles 5 `
  --interval 3.0 `
  --mode concurrent `
  --filter-url http://192.168.51.236:8091 `
  --backend-url http://127.0.0.1:8081

# En modo local autocontenido
.\.venv\Scripts\python.exe stress_test.py --local-self-test --nodes-list 5,25,50 --cycles 3 --interval 0.2 --mode concurrent --forward-mode async_batch
```

### Resultados medidos en Raspberry Pi (`async_batch`, modo `concurrent`, 5 ciclos/etapa)

| Nodos (`N`) | Lecturas recibidas | Errores HTTP | Filtrado prom / P95 | Roundtrip total prom / P95 | `> 3 s` | Estado |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 5 | 25 / 25 | 0 | 0.613 / 0.798 ms | 296.47 / 413.88 ms | 0 | `OK` |
| 25 | 125 / 125 | 0 | 2.414 / 3.257 ms | 317.28 / 446.87 ms | 0 | `OK` |
| 50 | 250 / 250 | 0 | 3.528 / 4.318 ms | 357.74 / 502.11 ms | 0 | `OK` |
| 100 | 500 / 500 | 0 | 7.192 / 8.928 ms | 657.45 / 785.20 ms | 0 | `OK` |
| 200 | 1000 / 1000 | 0 | 14.992 / 17.611 ms | 1076.29 / 1247.44 ms | 0 | `OK` |
