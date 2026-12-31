# syntax=docker/dockerfile:1
FROM python:3.12-slim AS builder

# 実機ビルド・稼働確認済みコミット (2026-12-27 / speech.cpp 0.20.3) に既定固定。更新時は --build-arg SPEECH_CPP_REF=... で上書き可
ARG SPEECH_CPP_REF=94dd8f5fa0d622f88068a090306c3a88553d2dce
ARG GGML_NATIVE=ON

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    ca-certificates \
    cmake \
    git \
    libcurl4-openssl-dev \
    libssl-dev \
    pkg-config \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src

# speech.cpp を対象アーキテクチャ (aarch64 / amd64) 向けにネイティブビルド
RUN git clone --depth 1 --recurse-submodules https://github.com/nyosegawa/speech.cpp.git /src/speech.cpp \
    && if [ "${SPEECH_CPP_REF}" != "main" ]; then \
         cd /src/speech.cpp \
         && git fetch --depth 1 origin "${SPEECH_CPP_REF}" \
         && git checkout FETCH_HEAD \
         && git submodule update --init --recursive; \
       fi \
    && echo "Building speech.cpp on $(uname -m) with GGML_NATIVE=${GGML_NATIVE}" \
    && cmake -S /src/speech.cpp -B /src/build -DCMAKE_BUILD_TYPE=Release -DGGML_NATIVE=${GGML_NATIVE} \
    && cmake --build /src/build --config Release -j "$(nproc)" \
    && mkdir -p /opt/speech/bin /opt/speech/lib \
    && SPEECH_BIN="$(find /src/build -maxdepth 4 -type f -name speech -perm -111 | head -n 1)" \
    && test -n "${SPEECH_BIN}" \
    && cp -a "${SPEECH_BIN}" /opt/speech/bin/speech \
    && find /src/build -maxdepth 4 \( -type f -o -type l \) -name "*.so*" -exec cp -a {} /opt/speech/lib/ \;

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    OMP_WAIT_POLICY=PASSIVE \
    SPEECH_NO_UPDATE_CHECK=1 \
    HF_HOME=/data/.cache/huggingface

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    libatomic1 \
    libcurl4 \
    libgomp1 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /opt/speech/bin/speech /usr/local/bin/speech
COPY --from=builder /opt/speech/lib/ /usr/local/lib/

RUN ldconfig && speech --version

WORKDIR /app

# Wyoming / HuggingFace / NumPy に加え、Kanaria と共通の SudachiPy (品詞フィラー除去・読み補正) を導入
# ※ SudachiPy 0.7.x は辞書形式 V1 のため sudachidict-small>=20260723.1 と組み合わせてバージョン固定
RUN pip install \
      "wyoming>=1.6.0,<2" \
      "huggingface_hub>=0.25.0,<2" \
      "numpy>=1.26.0,<3" \
      "sudachipy==0.7.0" \
      "sudachidict-small==20261015" \
      "rapidfuzz>=3.9.0,<5" \
      "websockets>=12.0,<16" \
    && python -c "from sudachipy import Dictionary; tok = Dictionary(dict='small').tokenizer(); assert len(tok.tokenize('えーと、明日の天気は？')) > 0"

COPY wyoming_ja_common /app/wyoming_ja_common
COPY server.py /app/server.py

EXPOSE 10300

HEALTHCHECK --start-period=10m --interval=30s --timeout=5s --retries=3 \
    CMD ["python", "/app/server.py", "--healthcheck"]

CMD ["python", "/app/server.py"]
