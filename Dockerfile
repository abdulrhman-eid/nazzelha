FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py index.html ./

ENV PORT=7860 \
    DOWNLOAD_DIR=/tmp/dl \
    PYTHONUNBUFFERED=1

EXPOSE 7860
CMD ["python3", "app.py"]
