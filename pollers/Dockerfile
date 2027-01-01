FROM python:3.13-slim

WORKDIR /app

# Install minimal system Chromium (no Playwright bundled browser download) so dm, Action,
# and OBI run in persistent browser profiles that automatically renew short-lived tokens.
RUN apt-get update && apt-get install -y --no-install-recommends \
    chromium \
    ca-certificates \
    fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY . /app/pollers

ENV QUEUE_DIR=/data/queue \
    QUEUE_DB=/data/db/pollers.sqlite3 \
    SESSIONS_DIR=/data/sessions \
    POLL_INTERVAL_SECONDS=3600 \
    POLLER_API_PORT=8001 \
    CHROMIUM_EXECUTABLE_PATH=/usr/bin/chromium

CMD ["python", "-u", "/app/pollers/run_pollers.py"]
