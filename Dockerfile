FROM python:3.11.18-alpine

ARG WB_VERSION=2.1.3-local

ENV PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8788 \
    API_KEY= \
    TZ=Asia/Shanghai \
    WB_VERSION=${WB_VERSION}

WORKDIR /app

RUN apk add --no-cache tzdata ca-certificates && \
    cp /usr/share/zoneinfo/${TZ} /etc/localtime && \
    echo "${TZ}" > /etc/timezone

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && rm -f /tmp/requirements.txt

COPY app/wb_*.py app/native_modalities.json app/dashboard.html ./
COPY --chmod=755 app/bin/wb-tls-bridge /app/bin/wb-tls-bridge
COPY app/licenses/wb-tls-bridge/ /app/licenses/wb-tls-bridge/

RUN mkdir -p /app/accounts /app/usage /app/subbridge-data

VOLUME ["/app/accounts", "/app/usage", "/app/subbridge-data"]
EXPOSE 8788

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('PORT','8788'), timeout=3)" || exit 1

CMD ["python", "-m", "wb_proxy", "--host", "0.0.0.0", "--lan"]
