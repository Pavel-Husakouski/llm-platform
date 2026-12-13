#!/usr/bin/env bash
# Скопировать токен streaming ASR в namespace потребителя как Secret platform-asr.
# Значение токена не печатается. Потребитель читает ASR_TOKEN/ASR_URL через secretKeyRef
# или envFrom.
#
#   scripts/tenant-asr.sh <name> [namespace]
set -euo pipefail

# shellcheck source=scripts/lib.sh
source "$(dirname "$0")/lib.sh"

NAME=${1:?usage: tenant-asr.sh <name> [namespace]}
NS=${2:-$NAME}

if ! exists inference platform-asr; then
  die "нет Secret inference/platform-asr: сначала make secret"
fi
namespace "$NS"
apply "$NS" platform-asr \
  "ASR_TOKEN=$(get inference platform-asr token)" \
  "ASR_URL=wss://asr-stream.llm.internal/v1/stream"
echo "tenant $NAME: Secret $NS/platform-asr (ASR_TOKEN, ASR_URL)"
