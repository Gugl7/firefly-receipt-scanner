FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

# Install core runtime deps (libatomic1 is required by Playwright's bundled Node binary on slim images)
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        libatomic1 \
        fonts-liberation \
        fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt \
    && python -m playwright install --with-deps --only-shell chromium \
    && rm -rf /var/lib/apt/lists/* /tmp/* /root/.cache

COPY lidl_pdf_poller.py entrypoint.sh /app/
RUN chmod +x /app/lidl_pdf_poller.py /app/entrypoint.sh \
    && mkdir -p /data/db /data/queue

ENV QUEUE_DB=/data/db/lidl_queue.sqlite3 \
    QUEUE_DIR=/data/queue \
    OUTPUT_FORMAT=pdf \
    POLL_INTERVAL_SECONDS=1800

ENTRYPOINT ["/app/entrypoint.sh"]
