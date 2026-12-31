FROM python:3.12-slim-bookworm
ARG VISION=0
RUN if [ "$VISION" = 1 ]; then set -- libgl1 libglib2.0-0 tesseract-ocr tesseract-ocr-eng tesseract-ocr-chi-sim; fi; \
    apt-get update && apt-get install -y --no-install-recommends ffmpeg "$@" && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt requirements-vision.txt ./
RUN if [ "$VISION" = 1 ]; then pip install --no-cache-dir -r requirements-vision.txt; \
    else pip install --no-cache-dir -r requirements.txt; fi
COPY analysis.py cache.py media.py transfer.py worker.py ./
RUN useradd --system --uid 10001 worker && mkdir /cache && chown worker /cache
USER worker
ENV NAS_COMPUTE_CACHE=/cache PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "worker.py"]
