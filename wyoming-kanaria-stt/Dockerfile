FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    OMP_WAIT_POLICY=PASSIVE \
    ORT_DISABLE_TELEMETRY=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    libsndfile1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# sherpa-onnx (C++高速推論) と公式 Python 推論サンプル (フォールバック用) の両方を導入
RUN pip install \
      "wyoming>=1.6.0,<2" \
      "huggingface_hub>=0.25.0,<2" \
      "numpy>=1.26.0,<3" \
      "sherpa-onnx>=1.12.0,<3" \
    && python -c "from huggingface_hub import snapshot_download; snapshot_download(repo_id='Parakeet-Inc/kanaria', revision='v1.0', allow_patterns=['examples/v1_0/python/*'], local_dir='/app/kanaria')" \
    && pip install -r /app/kanaria/examples/v1_0/python/requirements.txt

COPY server.py /app/server.py

EXPOSE 10300

HEALTHCHECK --start-period=10m --interval=30s --timeout=5s --retries=3 \
    CMD ["python", "/app/server.py", "--healthcheck"]

CMD ["python", "/app/server.py"]
