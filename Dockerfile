# Cloud scan server (server/scan_server.py). The page itself needs none of this.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir numpy
WORKDIR /app
COPY cameras.js refs.js ./
COPY server/ server/
ENV PORT=8080
EXPOSE 8080
CMD ["python3", "-u", "server/scan_server.py"]
