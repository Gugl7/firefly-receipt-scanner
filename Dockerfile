# --- Stage 1: Resolve & install Python dependencies ---
FROM python:3.13-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1

COPY pyproject.toml uv.lock* /app/

# Install dependencies, then swap GUI opencv-python for headless OpenCV so the
# runtime image does not need libgl1 / Mesa / X11 (~200-300 MB saved).
RUN uv sync --no-dev \
    && (uv pip uninstall --python /app/.venv/bin/python opencv-python || true) \
    && uv pip install --python /app/.venv/bin/python opencv-python-headless


# --- Stage 2: Minimal runtime image ---
FROM python:3.13-slim

# Only minimal native runtime libs needed by ONNX Runtime / OpenCV-headless (~4 MB)
# Set --build-arg INSTALL_TESSERACT=true only if you want Tesseract as a fallback.
ARG INSTALL_TESSERACT=false
RUN apt-get update && apt-get install -y --no-install-recommends \
    libglib2.0-0 \
    libgomp1 \
    && if [ "$INSTALL_TESSERACT" = "true" ]; then \
        apt-get install -y --no-install-recommends \
            tesseract-ocr \
            tesseract-ocr-eng \
            tesseract-ocr-deu; \
    fi \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m appuser
WORKDIR /app

# Copy venv and app with final ownership directly (avoids chown -R doubling layer size)
COPY --from=builder --chown=appuser:appuser /app/.venv /app/.venv
COPY --chown=appuser:appuser ./app /app/app

ENV PATH="/app/.venv/bin:$PATH"
USER appuser

EXPOSE 8000

CMD ["uvicorn", "app.app:app", "--host", "0.0.0.0", "--port", "8000"]
