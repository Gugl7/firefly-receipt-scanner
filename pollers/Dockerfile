FROM python:3.13-slim

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

COPY . /app/pollers

ENV QUEUE_DIR=/data/queue \
    QUEUE_DB=/data/db/pollers.sqlite3 \
    SESSIONS_DIR=/data/sessions \
    POLL_INTERVAL_SECONDS=3600

CMD ["python", "-u", "/app/pollers/run_pollers.py"]
