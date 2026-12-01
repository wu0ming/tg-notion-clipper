# 极简生产镜像：预装 ffmpeg 与 yt-dlp，支持视频关键帧、PDF 与加密多用户配置（.env 等本地密钥绝不进镜像）
FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PORT=8080
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg tesseract-ocr tesseract-ocr-chi-sim && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py rules.yaml defuddle_extract.mjs ./
CMD exec uvicorn app:app --host 0.0.0.0 --port ${PORT} --proxy-headers
