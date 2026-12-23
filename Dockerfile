# 根目录 Dockerfile：让 Altare / GitHub 可以直接构建
# 等价于 deploy/docker/Dockerfile，只是把路径前缀去掉。
FROM python:3.12-alpine

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    RELAY_STATE=/data/state.json \
    RELAY_STREAMS=/data/streams.json

WORKDIR /app/relay

COPY relay/server.py relay/admin_core.py relay/pool.py relay/qr.py relay/resolver.py relay/ckey.py relay/session_refresh.py ./
COPY relay/web ./web
COPY relay/panel ./panel
COPY relay/config.example.json ./config.default.json
COPY deploy/docker/entrypoint.sh /entrypoint.sh

RUN mkdir -p /data && chmod 700 /data && chmod +x /entrypoint.sh

EXPOSE 8080
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health',timeout=4).status==200 else 1)"

ENTRYPOINT ["/entrypoint.sh"]
