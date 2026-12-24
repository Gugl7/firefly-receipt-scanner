FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

# Install Python dependencies and headless Chromium with required system libraries/fonts
COPY requirements.txt /app/requirements.txt
RUN apt-get update && apt-get install -y --no-install-recommends \
        fonts-liberation \
        fonts-dejavu-core \
    && pip install --no-cache-dir -r /app/requirements.txt \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

COPY lidl_pdf_poller.py entrypoint.sh /app/
RUN chmod +x /app/lidl_pdf_poller.py /app/entrypoint.sh \
    && mkdir -p /data/db /data/queue

ENV QUEUE_DB=/data/db/lidl_queue.sqlite3 \
    QUEUE_DIR=/data/queue \
    OUTPUT_FORMAT=pdf \
    POLL_INTERVAL_SECONDS=1800

ENTRYPOINT ["/app/entrypoint.sh"]
