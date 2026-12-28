FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

# Install minimal shared libraries & fonts required by Playwright's chromium-headless-shell
# (avoids `playwright install --with-deps` pulling heavy X11/audio/daemon packages that fail dpkg in LXC)
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        libatomic1 \
        libnss3 \
        libnspr4 \
        libatk1.0-0 \
        libatk-bridge2.0-0 \
        libcups2 \
        libdrm2 \
        libxkbcommon0 \
        libxcomposite1 \
        libxdamage1 \
        libxfixes3 \
        libxrandr2 \
        libgbm1 \
        libasound2 \
        libpango-1.0-0 \
        libcairo2 \
        libdbus-1-3 \
        libexpat1 \
        libglib2.0-0 \
        libfontconfig1 \
        libx11-6 \
        libxcb1 \
        libxext6 \
        libxshmfence1 \
        fonts-liberation \
        fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt \
    && python -m playwright install --only-shell chromium \
    && rm -rf /tmp/* /root/.cache

COPY lidl_pdf_poller.py entrypoint.sh /app/
RUN chmod +x /app/lidl_pdf_poller.py /app/entrypoint.sh \
    && mkdir -p /data/db /data/queue

ENV QUEUE_DB=/data/db/lidl_queue.sqlite3 \
    QUEUE_DIR=/data/queue \
    OUTPUT_FORMAT=pdf \
    POLL_INTERVAL_SECONDS=1800

ENTRYPOINT ["/app/entrypoint.sh"]
