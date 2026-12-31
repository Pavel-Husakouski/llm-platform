#!/usr/bin/env bash
# Собрать versioned llm-inference:<TAG> на хосте k3s, сохранить предыдущий latest как prev
# и импортировать оба образа в containerd. Запускать вручную: docker build — на хосте,
# импорт — через sudo (нужен TTY).
#
#   TAG=<tag> scripts/inference-image.sh
#
# TAG попадает в Deployment (deploy/inference/streaming-asr.yaml); latest остаётся алиасом
# на новый образ, prev — на предыдущий для отката.
set -euo pipefail

TAG=${TAG:?TAG required, например short git sha}
SSH=${SSH:-192.168.50.195}
case "$TAG" in
  ''|*[!A-Za-z0-9_.-]*) echo "invalid TAG: $TAG" >&2; exit 1 ;;
esac

ROOT=$(cd "$(dirname "$0")/.." && pwd)

# Сохранить текущий latest как prev (если latest ещё нет — не ошибка).
ssh "$SSH" 'docker tag llm-inference:latest llm-inference:prev 2>/dev/null || true'

# Собрать из deploy/inference/server; теги: <TAG> и latest.
# shellcheck disable=SC2029 # TAG раскрывается локально намеренно (провалидирован выше)
tar -C "$ROOT/deploy/inference/server" -czf - . | ssh "$SSH" "
  set -e
  d=\$(mktemp -d)
  trap 'rm -rf \$d' EXIT
  tar -C \$d -xzf -
  docker build -t llm-inference:$TAG -t llm-inference:latest \$d
"

# Импорт в k3s (sudo требует TTY): versioned tag и latest как алиас.
ssh -t "$SSH" "docker save llm-inference:$TAG llm-inference:latest | sudo k3s ctr images import -"
ssh -t "$SSH" "docker image inspect llm-inference:prev >/dev/null 2>&1 && docker save llm-inference:prev | sudo k3s ctr images import - || true"
ssh -t "$SSH" "sudo k3s ctr images ls | grep llm-inference"
