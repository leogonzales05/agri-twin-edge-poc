# Compatible with Linux ARM64 (Raspberry Pi 4/5 64-bit) and AMD64
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FILTER_HOST=0.0.0.0 \
    FILTER_PORT=8091 \
    BACKEND_URL=http://192.168.51.207:8081 \
    FORWARD_TIMEOUT_SEC=2.5 \
    FORWARD_MODE=sync \
    BATCH_FLUSH_INTERVAL_SEC=0.5 \
    BATCH_MAX_SIZE=250

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY kalman_filter.py main.py ./

EXPOSE 8091

CMD ["sh", "-c", "uvicorn main:app --host ${FILTER_HOST} --port ${FILTER_PORT}"]
