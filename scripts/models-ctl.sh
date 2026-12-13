#!/usr/bin/env bash
# Поднимает/гасит модели платформы (namespace inference) без Git-коммитов:
#   models-ctl.sh down — выключает auto-sync Application inference и гасит все ворклоады
#                        namespace в 0, освобождая GPU под внешний процесс (Strata в Docker).
#   models-ctl.sh up   — возвращает auto-sync; Argo CD поднимает реплики из Git.
# PVC (кэш моделей) и namespace не трогаются.
#
# Application inference — дочерний у root app-of-apps llm-platform, и его selfHeal вернул бы
# syncPolicy. Поэтому down (идемпотентно) добавляет root'у ignoreDifferences на
# /spec/syncPolicy дочерних Application и syncOption RespectIgnoreDifferences: пауза переживает
# selfHeal, а selfHeal остальной платформы продолжает работать.
#
# WAIT_DOWN (сек, по умолчанию 180) — сколько ждать завершения подов; UP_WAIT (сек, по
# умолчанию 600) — сколько ждать Synced/Healthy после старта (холодный parakeet — до ~20 мин).
set -euo pipefail

mode=${1:?usage: models-ctl.sh <up|down>}

# shellcheck source=scripts/lib.sh
source "$(dirname "$0")/lib.sh"

NS=inference
APP=inference
ROOT=llm-platform
WAIT_DOWN=${WAIT_DOWN:-180}
UP_WAIT=${UP_WAIT:-600}

[[ $mode == up || $mode == down ]] || die "режим должен быть up или down, а не $mode"

# Раз на кластер: root не должен откатывать паузу auto-sync у дочерних Application.
ensure_root_ignores_app_syncpolicy() {
  local cur patch
  cur=$($KUBECTL -n argocd get application "$ROOT" -o json) \
    || die "нет Application $ROOT в Argo CD"
  patch=$(jq -c '
    .spec as $s
    | {spec: {
        ignoreDifferences:
          (($s.ignoreDifferences // [])
           | map(select(.group != "argoproj.io" or .kind != "Application"))
           + [{group: "argoproj.io", kind: "Application", jsonPointers: ["/spec/syncPolicy"]}]),
        syncPolicy: {
          syncOptions:
            (($s.syncPolicy.syncOptions // []) | map(select(. != "RespectIgnoreDifferences=true"))
             + ["RespectIgnoreDifferences=true"])
        }
      }}' <<< "$cur")
  $KUBECTL -n argocd patch application "$ROOT" --type=merge -p "$patch" >/dev/null
  echo "root $ROOT: ignoreDifferences на syncPolicy дочерних Application включён"
}

models_down() {
  ensure_root_ignores_app_syncpolicy

  # Сначала auto-sync, потом scale — иначе selfHeal вернёт реплики.
  $KUBECTL -n argocd patch application "$APP" --type=merge \
    -p '{"spec":{"syncPolicy":{"automated":null}}}' >/dev/null
  echo "auto-sync выключен: $APP"

  local kind r
  for kind in rollout deployment statefulset; do
    for r in $($KUBECTL -n "$NS" get "$kind" -o name 2>/dev/null || true); do
      $KUBECTL -n "$NS" patch "$r" --type=merge -p '{"spec":{"replicas":0}}' >/dev/null
      echo "replicas=0: $r"
    done
  done

  local end left
  end=$(( $(date +%s) + WAIT_DOWN ))
  while :; do
    # Терминальные (Failed/Unknown) не считаем: их не удаляет ReplicaSet-контроллер.
    left=$($KUBECTL -n "$NS" get pods --no-headers 2>/dev/null \
      | awk '$3 == "Running" || $3 == "Pending" || $3 == "Terminating" { n++ } END { print n + 0 }')
    [ "$left" -eq 0 ] && break
    if [ "$(date +%s)" -ge "$end" ]; then
      echo "за ${WAIT_DOWN}s не завершились поды: $left" >&2
      $KUBECTL -n "$NS" get pods >&2
      break
    fi
    sleep 2
  done

  # Под'ы на потерявшейся ноде остаются Failed/Unknown и не удаляются сами — чистим: всё
  # в namespace уже в 0 реплик, удалять безопасно.
  $KUBECTL -n "$NS" delete pod --all --ignore-not-found >/dev/null 2>&1 || true
  for _ in $(seq 1 30); do
    [ -z "$($KUBECTL -n "$NS" get pods -o name 2>/dev/null)" ] && break
    sleep 1
  done

  local gpu
  gpu=$($KUBECTL get pods -A -o json | jq '[.items[]
    | select(.spec.containers[]?.resources.limits["nvidia.com/gpu"] != null)
    | select(.status.phase == "Running")] | length')
  echo "модели остановлены; GPU занято подами: $gpu (PVC и кэш моделей на месте)"
}

models_up() {
  $KUBECTL -n argocd patch application "$APP" --type=merge \
    -p '{"spec":{"syncPolicy":{"automated":{"prune":true,"selfHeal":true}}}}' >/dev/null
  $KUBECTL -n argocd annotate application "$APP" argocd.argoproj.io/refresh=hard --overwrite >/dev/null
  echo "auto-sync включён: $APP; Argo CD поднимает реплики из Git"

  local end state
  end=$(( $(date +%s) + UP_WAIT ))
  while :; do
    state=$($KUBECTL -n argocd get application "$APP" \
      -o jsonpath='{.status.sync.status}/{.status.health.status}' 2>/dev/null || true)
    [ "$state" = "Synced/Healthy" ] && break
    if [ "$(date +%s)" -ge "$end" ]; then
      echo "модели ещё стартуют ($state) — смотрите Argo CD / kubectl -n $NS get pods" >&2
      $KUBECTL -n "$NS" get pods >&2
      return 0
    fi
    sleep 5
  done
  echo "модели подняты: $state"
}

if [[ $mode == down ]]; then models_down; else models_up; fi
