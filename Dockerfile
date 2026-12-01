# syntax=docker/dockerfile:1
# ---------- build stage: install wheels into a virtualenv ----------
FROM python:3.11-slim AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

# ---------- runtime stage ----------
FROM python:3.11-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    APP_ENV=production \
    PORT=8000 \
    WEB_CONCURRENCY=2
RUN groupadd --system app && useradd --system --gid app --home-dir /app --shell /usr/sbin/nologin app
WORKDIR /app
COPY --from=build /opt/venv /opt/venv
COPY --chown=app:app app ./app
COPY --chown=app:app alembic ./alembic
COPY --chown=app:app alembic.ini ./
USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os,urllib.request,sys; sys.exit(0 if urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8000\")}/health', timeout=4).status == 200 else 1)"
# No --reload in production. Graceful shutdown on SIGTERM is handled by uvicorn.
# --no-proxy-headers: uvicorn must not replace the client address with the client-controlled
# left-most X-Forwarded-For entry. The app derives the client IP itself (app/core/rate_limit.client_ip):
# the TCP peer by default; X-Forwarded-For only when the deployment sets TRUST_PROXY_HEADERS=true and
# TRUSTED_PROXY_HOPS after verifying the proxy chain. The image deliberately sets neither.
# The https scheme (X-Forwarded-Proto) is restored by app.core.middleware.ForwardedProtoMiddleware.
CMD ["sh", "-c", "python -m app.preflight && exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --workers ${WEB_CONCURRENCY} --no-proxy-headers --no-server-header --timeout-graceful-shutdown 20"]
