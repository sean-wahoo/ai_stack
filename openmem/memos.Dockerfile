# OpenMem (MemOS) API server — built from a pinned MemOS release.
#
# Stage 1 fetches the MemOS source at a pinned tag; stage 2 installs the same
# dependency set that MemOS ships in docker/requirements.txt and copies src/.
# Kept as a multi-stage clone so the ai_stack repo stays self-contained (no
# vendored MemOS checkout required, no Aliyun-registry base image needed).
# syntax=docker/dockerfile:1

FROM python:3.11-slim AS fetch
ARG MEMOS_REF=v2.0.36
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN git clone --depth 1 --branch ${MEMOS_REF} https://github.com/MemTensor/MemOS.git /opt/memos

FROM python:3.11-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc g++ build-essential libffi-dev curl \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app

COPY --from=fetch /opt/memos/docker/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r /tmp/requirements.txt

COPY --from=fetch /opt/memos/src /app/src
ENV PYTHONPATH=/app/src

# Persistent data lives under /data (mounted from the compose volume).
RUN mkdir -p /data/memos/files /data/memos/cubes

EXPOSE 8000
CMD ["uvicorn", "memos.api.server_api:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
