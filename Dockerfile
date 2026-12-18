# syntax=docker/dockerfile:1
FROM python:3.12-slim-bookworm@sha256:1475c4f5b6bcb7d35e57661d6f5d7429ec4041275633c15f2b49350ac898276d AS base

FROM base AS dependencies
ENV HF_HOME=/opt/huggingface \
    HF_HUB_DISABLE_TELEMETRY=1 \
    HF_HUB_DISABLE_XET=1
COPY requirements.txt /tmp/requirements.txt
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --no-compile --only-binary=:all: \
        -r /tmp/requirements.txt \
    && /opt/venv/bin/pip check
RUN /opt/venv/bin/python - <<'PY'
from huggingface_hub import snapshot_download

snapshot_download(
    "sentence-transformers/all-MiniLM-L6-v2",
    revision="1110a243fdf4706b3f48f1d95db1a4f5529b4d41",
    allow_patterns=["*.json", "model.safetensors", "vocab.txt", "README.md"],
    token=False,
)
PY
# A pinned snapshot does not populate refs/main, which the app resolves offline.
RUN model_cache="$HF_HOME/hub/models--sentence-transformers--all-MiniLM-L6-v2" \
    && mkdir -p "$model_cache/refs" \
    && printf '%s\n' 1110a243fdf4706b3f48f1d95db1a4f5529b4d41 > "$model_cache/refs/main" \
    && rm -rf "$HF_HOME/hub/.locks" \
    && chmod -R a+rX,go-w "$HF_HOME"

FROM base AS runtime
RUN apt-get update \
    && apt-get install -y --no-install-recommends --only-upgrade libc6 libc-bin zlib1g libzstd1 \
    && apt-get install -y --no-install-recommends libgomp1 tesseract-ocr tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 12001 donapt \
    && groupadd --gid 12002 donapt-pdf \
    && useradd --uid 12001 --gid 12001 --no-create-home --shell /usr/sbin/nologin donapt \
    && useradd --uid 12002 --gid 12002 --no-create-home --shell /usr/sbin/nologin donapt-pdf \
    && mkdir /pdf-tmp
ENV PATH=/opt/venv/bin:$PATH \
    HF_HOME=/opt/huggingface \
    HF_HUB_OFFLINE=1 \
    HF_HUB_DISABLE_TELEMETRY=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
COPY --from=dependencies /opt/venv /opt/venv
COPY --from=dependencies /opt/huggingface /opt/huggingface
WORKDIR /app
COPY backend/ backend/
COPY frontend/ frontend/
EXPOSE 8080
ENTRYPOINT ["python", "-m", "backend.entrypoint"]
