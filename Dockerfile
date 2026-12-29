FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:0.13.0 /uv /uvx /bin/

# Install Tesseract OCR and language packs for local OCR
RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    tesseract-ocr-eng \
    tesseract-ocr-deu \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m appuser
WORKDIR /app

# Install dependencies first (cached until pyproject.toml/uv.lock change)
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock /app/
RUN uv sync --frozen --no-dev --no-install-project

COPY --chown=appuser:appuser ./app /app/app
USER appuser

# Expose the port the app runs on
EXPOSE 8000

# /static/ stays reachable when APP_PASSWORD is set
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["/app/.venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/static/manifest.json', timeout=4)"]

# Run from the prebuilt venv; no dependency sync at container start
CMD ["/app/.venv/bin/uvicorn", "app.app:app", "--host", "0.0.0.0", "--port", "8000"]
