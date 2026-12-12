#!/usr/bin/env bash
# Sequential-бенчмарк всех поднятых моделей инференса через bombardier (-c 1).
# Тела запросов готовит make-bodies.py, порты поднимаются вручную (18080-18084).
set -euo pipefail
cd "$(dirname "$0")"

OUT="results-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$OUT"
BODIES="bodies"

CT_JSON='Content-Type: application/json'
CT_MP="Content-Type: multipart/form-data; boundary=BENCHBOUNDARY42"

run() {  # $1=имя  $2=порт  $3=путь  $4=content-type  $5=body-файл  $6=N
  local name="$1" url="http://localhost:$2$3" ct="$4" body="$5" n="$6"
  echo "############################################################"
  echo "# $name  (c=1, n=$n)"
  echo "# $url"
  echo "############################################################"
  bombardier -c 1 -n "$n" -l -t 60s -m POST -H "$ct" -f "$BODIES/$body" "$url" \
    | tee "$OUT/$name.txt"
  echo
}

# --- Эмбеддинги ---
run "embed-e5-200"      18080 /v1/embeddings "$CT_JSON" embed_e5_200.json   30
run "embed-e5-512"      18080 /v1/embeddings "$CT_JSON" embed_e5_512.json   20
run "embed-qwen3-200"   18081 /v1/embeddings "$CT_JSON" embed_qwen3_200.json 30
run "embed-qwen3-512"   18081 /v1/embeddings "$CT_JSON" embed_qwen3_512.json 15
run "embed-qwen3-2048"  18081 /v1/embeddings "$CT_JSON" embed_qwen3_2048.json 8

# --- Аудио (jfk.wav ~11s) ---
run "transcribe-whisper"    18082 /v1/audio/transcriptions "$CT_MP" audio-multipart.bin 10
run "transcribe-parakeet"   18083 /v1/audio/transcriptions "$CT_MP" audio-multipart.bin 10
run "lid"                   18084 /v1/audio/language        "$CT_MP" audio-multipart.bin 40

echo "Готово. Отчёты: $OUT/"
