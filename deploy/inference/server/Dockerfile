# Serving-образ транскрибации (iGPU) и эмбеддингов (NPU) на OpenVINO.
# База openvino/ubuntu24_runtime уже несёт Level Zero (GPU+NPU), прошивку NPU и плагины
# OpenVINO — добавляем только инференс-стек и serving-обвязку (FastAPI).
FROM openvino/ubuntu24_runtime:latest

USER root

# ffmpeg — декодирование загруженного аудио (mp3/m4a/webm) в 16 kHz mono float32.
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# torch/torchvision строго одной CPU-сборки: иначе pip дотянет CUDA-колёса (~GB) и
# torchvision'ы C++ ops не зарегистрируются против CPU-torch (RuntimeError: torchvision::nms).
RUN python3 -m pip install --no-cache-dir \
    torch torchvision --index-url https://download.pytorch.org/whl/cpu

COPY requirements.txt /opt/requirements.txt
RUN python3 -m pip install --no-cache-dir -r /opt/requirements.txt

COPY main.py embeddings.py transcription.py audio.py qwen3_embeddings.py parakeet.py lid_model.py lid.py /app/

USER openvino
WORKDIR /app
EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
