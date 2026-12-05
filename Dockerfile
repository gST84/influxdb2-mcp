FROM python:3.13-alpine

RUN adduser -D -H -u 10001 app && mkdir -p /app /data && chown app:app /data
COPY server.py /app/server.py

ENV PORT=8787 \
    CONFIG_PATH=/data/config.json \
    PYTHONUNBUFFERED=1

USER app
EXPOSE 8787
VOLUME ["/data"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s \
  CMD wget -qO- http://127.0.0.1:${PORT}/healthz >/dev/null || exit 1

CMD ["python", "/app/server.py"]
