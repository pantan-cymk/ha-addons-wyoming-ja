FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    OMP_WAIT_POLICY=PASSIVE

RUN apt-get update && apt-get install -y --no-install-recommends \
    libsndfile1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# sherpa-onnx (C++高速推論) と公式 Python 推論サンプル (フォールバック用) の両方を導入
RUN pip install "wyoming>=1.6.0" huggingface_hub numpy sherpa-onnx \
    && python -c "from huggingface_hub import snapshot_download; snapshot_download(repo_id='Parakeet-Inc/kanaria', revision='main', allow_patterns=['examples/v1_0/python/*'], local_dir='/app/kanaria')" \
    && pip install -r /app/kanaria/examples/v1_0/python/requirements.txt

COPY server.py /app/server.py

EXPOSE 10300

CMD ["python", "/app/server.py"]
