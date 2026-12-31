FROM python:3.12-slim

# 実機ビルド・稼働確認済みコミットに既定固定。更新時は --build-arg CHIBI_*_REF=... で上書き可
ARG CHIBI_YOMI_REF=14a55e047fb4457ca527c20e04637280786b8268
ARG CHIBI_TTS_REF=3434ee5d6ce0ce844a524ae7e73387c321b34867

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    OMP_WAIT_POLICY=PASSIVE \
    ORT_DISABLE_TELEMETRY=1 \
    HF_HOME=/data/.cache/huggingface

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    libsndfile1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# x86_64 では CUDA なしの CPU 版 PyTorch を明示取得し、ARM64 (aarch64) にも対応させる
RUN if [ "$(uname -m)" = "x86_64" ]; then \
      pip install --index-url https://download.pytorch.org/whl/cpu "torch>=2.4.0,<3"; \
    else \
      pip install --extra-index-url https://download.pytorch.org/whl/cpu "torch>=2.4.0,<3"; \
    fi \
    && pip install \
      "git+https://github.com/simulacra-inc/chibi-yomi@${CHIBI_YOMI_REF}" \
      "git+https://github.com/simulacra-inc/chibi-tts@${CHIBI_TTS_REF}" \
      "wyoming>=1.6.0,<2" \
      "huggingface_hub>=0.25.0,<2"

COPY wyoming_ja_common /app/wyoming_ja_common
COPY tts_text.py /app/tts_text.py
COPY server.py /app/server.py

EXPOSE 10200

HEALTHCHECK --start-period=10m --interval=30s --timeout=5s --retries=3 \
    CMD ["python", "/app/server.py", "--healthcheck"]

CMD ["python", "/app/server.py"]
