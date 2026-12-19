# sk-XY-app: Notes (Flask) + container image CI

> TODO: replace `XY` / `YY`, add team members.

Small multi-user notes web app (register/login, per-user notes, admin page, Redis cache and login limiter,
`/health`, Prometheus `/metrics`). It is deployed by the **sk-XY-containerization** repository.

## Image

| | |
|---|---|
| Registry | `ghcr.io/devops-fri-yy/sk-xy-app` (GitHub Container Registry, private) |
| Build | multi-stage `Dockerfile`: `python:3.11-slim-bookworm` (builder) -> `gcr.io/distroless/python3-debian12:nonroot` (runtime) |
| Runtime image | no shell, no package manager, non-root user, ~60 MB |
| Platforms | `linux/amd64`, `linux/arm64` |

Why it is small and safe: dependencies are installed as binary wheels in the builder stage (`pip install --target /deps`)
and only `/deps`, `app.py` and `schema.sql` are copied into the distroless runtime. BuildKit features used:
`# syntax=docker/dockerfile:1.7`, a **cache mount** for pip, the **GitHub Actions cache** (`type=gha`) for layers, multi-platform build via QEMU.

## CI/CD (`.github/workflows/build.yml`)

| Trigger | What happens |
|---|---|
| pull request | lint (ruff, hadolint) -> build -> Trivy scan. Nothing is pushed |
| push to `main` | the same + push of `main`, `sha-<short>`, `latest` |
| tag `v1.2.3` | the same + push of `1.2.3`, `1.2` (semver tags) |

The build is scanned with **Trivy** *before* the push (CRITICAL/HIGH with an available fix fail the pipeline), and the pushed image
gets an SBOM, build provenance and a GitHub attestation. Authentication to GHCR uses the built-in `GITHUB_TOKEN`; no secrets to configure.

Release: `git tag v1.0.0 && git push origin v1.0.0`.

## Configuration (environment)

| Variable | Default | |
|---|---|---|
| `DB_HOST`, `DB_NAME`, `DB_USER` | `postgres`, `notes`, `notes` | |
| `REDIS_HOST` | `redis` | |
| `DB_PASSWORD`, `REDIS_PASSWORD`, `SECRET_KEY`, `APP_ADMIN_PASSWORD` | - | every one of them also works as `<NAME>_FILE` (path to a Docker secret) |

Commands: `app.py init` (idempotent: applies `schema.sql`, creates/resets `admin`), default command runs gunicorn (1 worker + 8 threads, because `prometheus_client` keeps metrics per process).

## Local build / test

```bash
docker buildx build -t notes-app:dev .
docker image ls notes-app:dev
```
