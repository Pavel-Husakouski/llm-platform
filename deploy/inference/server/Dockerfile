# Serving-образ инференса на NVIDIA CUDA. Один образ, шесть ролей (INFERENCE_ROLE):
#   embeddings     -> e5-base (torch CUDA)
#   qwen3          -> Qwen3-Embedding-0.6B (torch CUDA)
#   transcription  -> Whisper-large-v3 (faster-whisper/CTranslate2 CUDA)
#   parakeet       -> Parakeet-TDT-0.6B-v3 (NeMo CUDA, bf16)
#   lid            -> VoxLingua107 ECAPA-TDNN (onnxruntime CPU — вспомогательный, GPU не нужен)
#   streaming      -> Nemotron-3.5-ASR-Streaming (transformers CUDA) + Silero VAD (CPU)
# База nvidia/cuda несёт CUDA runtime + cuBLAS/cuDNN; torch ставим CUDA-сборкой (cu128).
FROM nvidia/cuda:12.8.1-cudnn-runtime-ubuntu24.04

ENV DEBIAN_FRONTEND=noninteractive \
    PIP_NO_CACHE_DIR=1 \
    PIP_BREAK_SYSTEM_PACKAGES=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-pip ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Поды бегут под runAsUser: 1001 (securityContext): UID 1001 обязан быть в /etc/passwd,
# иначе torch/transformers падают на getpass.getuser() (getpwuid: uid not found 1001).
RUN useradd -u 1001 -m -s /bin/bash app

# torch/torchaudio строго CUDA-сборки: ставим первыми, чтобы nemo_toolkit/transformers
# не перетянули CPU-колёса torch. pip НЕ апгрейдим — в образе он Debian-ский (24.0),
# и `pip install --upgrade pip` падает на RECORD-файле; 24.0 хватает.
RUN python3 -m pip install torch torchaudio --index-url https://download.pytorch.org/whl/cu128

COPY requirements.txt /opt/requirements.txt
RUN python3 -m pip install -r /opt/requirements.txt

COPY main.py embeddings.py transcription.py audio.py qwen3_embeddings.py parakeet.py lid_model.py lid.py asr.py vad.py streaming.py jsonlog.py /app/

WORKDIR /app
EXPOSE 8000

# runAsUser/runAsGroup задают манифесты (securityContext: 1001); в образе остаёмся root.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
