FROM python:3.15-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN adduser --system --group --home /app pulseroom

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# collectstatic must run with the *production* storage backend, otherwise the
# manifest that CompressedManifestStaticFilesStorage looks up at request time is
# missing and every page 500s. Env vars here are build-time only and never used
# to serve traffic. DATABASE_URL is required whenever DEBUG=0 (settings refuse
# SQLite in that mode) but collectstatic never opens a connection.
RUN DEBUG=0 \
    SECRET_KEY=build-time-only-not-used-at-runtime-xxxxxxxxxxxxxxxx \
    DATABASE_URL=postgres://build:build@127.0.0.1:5432/build \
    ALLOWED_HOSTS=localhost \
    CSRF_TRUSTED_ORIGINS=https://localhost \
    SUPPORT_EMAIL=build@localhost \
    REQUIRE_MFA_FOR_STAFF=0 \
    ALLOW_INMEMORY_CHANNEL_LAYER=1 \
    python manage.py collectstatic --noinput \
 && mkdir -p /app/media \
 && chown -R pulseroom:pulseroom /app

USER pulseroom

EXPOSE 8000

# Readiness (DB/cache/channel layer), not liveness — do not route traffic on a green /livez alone.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/readyz', timeout=4).status == 200 else 1)"

CMD ["daphne", "-b", "0.0.0.0", "-p", "8000", "config.asgi:application"]
