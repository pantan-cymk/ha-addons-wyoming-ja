FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    OMP_WAIT_POLICY=PASSIVE

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    libsndfile1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# x86_64 では CUDA なしの CPU 版 PyTorch を明示取得し、ARM64 (aarch64) にも対応させる
RUN if [ "$(uname -m)" = "x86_64" ]; then \
      pip install --index-url https://download.pytorch.org/whl/cpu torch; \
    else \
      pip install --extra-index-url https://download.pytorch.org/whl/cpu torch; \
    fi \
    && pip install \
      git+https://github.com/simulacra-inc/chibi-yomi \
      git+https://github.com/simulacra-inc/chibi-tts \
      "wyoming>=1.6.0" \
      huggingface_hub

COPY server.py /app/server.py

EXPOSE 10200

CMD ["python", "/app/server.py"]
