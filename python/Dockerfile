FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Ho_Chi_Minh \
    SERVICE_NAME=identity \
    SERVICE_PORT=8001

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY python ./python
COPY scripts ./scripts
COPY giao_dien/admin.html giao_dien/user.html ./giao_dien/
COPY config.example.json ./config.example.json

EXPOSE 8001 8002

CMD ["sh", "-c", "uvicorn python.${SERVICE_NAME}.main:app --host 0.0.0.0 --port ${SERVICE_PORT}"]
