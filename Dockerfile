FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8090 \
    HOST=0.0.0.0 \
    AEC_CONFIG=/data/config.json

WORKDIR /app
COPY server.py index.html ./

RUN useradd -u 10001 -m app && mkdir -p /data && chown -R app:app /data /app
USER app

VOLUME ["/data"]
EXPOSE 8090

CMD ["python3", "server.py"]
