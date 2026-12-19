# syntax=docker/dockerfile:1.7

# ---------- stage 1: build dependencies (has pip, wheels, shell) ----------
# Python 3.11 on Debian 12 = exactly the interpreter shipped in the distroless runtime image.
FROM python:3.11-slim-bookworm AS builder
WORKDIR /build
COPY requirements.txt .
# BuildKit cache mount: pip's download cache survives between builds (fast rebuilds).
# --only-binary: never compile anything -> no compiler needed, reproducible result.
# hadolint ignore=DL3042
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --only-binary=:all: --target /deps -r requirements.txt

# ---------- stage 2: runtime (no shell, no package manager, non-root) ----------
FROM gcr.io/distroless/python3-debian12:nonroot AS runtime
LABEL org.opencontainers.image.title="notes-app" \
      org.opencontainers.image.description="Notes - Flask app (gunicorn) for the DevOps containerization project" \
      org.opencontainers.image.source="https://github.com/devops-fri-YY/sk-XY-app"
WORKDIR /app
ENV PYTHONPATH=/deps \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
COPY --from=builder /deps /deps
COPY app.py schema.sql ./
EXPOSE 8000
# one worker + threads: prometheus_client keeps its metrics per process
ENTRYPOINT ["/usr/bin/python3"]
CMD ["-m", "gunicorn", "--workers", "1", "--threads", "8", "--bind", "0.0.0.0:8000", \
     "--access-logfile", "-", "--error-logfile", "-", "app:app"]
# No curl/wget in distroless -> the health check is a tiny Python one-liner
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
  CMD ["/usr/bin/python3", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).status == 200 else 1)"]
