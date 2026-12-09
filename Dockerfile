FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates tar \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN bash scripts/fetch_funpayapi.sh \
    && mkdir -p configs storage goods logs plugins \
    && chmod +x docker-entrypoint.sh

VOLUME ["/app/configs", "/app/storage", "/app/goods", "/app/logs", "/app/plugins"]
ENTRYPOINT ["./docker-entrypoint.sh"]
CMD ["python", "main.py", "--base-dir", "/app"]
