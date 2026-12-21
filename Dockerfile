# Cloud scan server (server/scan_server.py). The page itself needs none of this.
FROM python:3.12-slim
WORKDIR /app
COPY server/requirements.txt server/
RUN pip install --no-cache-dir -r server/requirements.txt
COPY cameras.js refs.js ./
COPY server/ server/
ENV PORT=8080
EXPOSE 8080
CMD ["python3", "-u", "server/scan_server.py"]
