FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --system --uid 10001 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin market \
    && mkdir -p /srv/kemo-capability-market \
    && chown 10001:10001 /srv/kemo-capability-market

COPY kemo_plugin_market ./kemo_plugin_market

USER 10001:10001
EXPOSE 8099 8100 8101

CMD ["python", "-m", "kemo_plugin_market", "serve", "--root", "/srv/kemo-capability-market/public", "--port", "8099", "--quiet"]
