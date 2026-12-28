#!/usr/bin/env bash
# Runs the CBP AI API and the Kafka pipeline worker(s) in one container (or locally: ./start_combined.sh).
#
#   RUN_PIPELINES=false             API only
#   PIPELINES="content_pipeline"    pipelines to start (space-separated); see pipelines/README.md
#   API_PORT=8000                   port uvicorn listens on
#
# If any process exits, the others are stopped and the script exits non-zero, so Kubernetes
# restarts the container. On SIGTERM (deploy, scale-down) every process is stopped gracefully: the
# pipeline finishes its current batch and commits before exiting.
#
# Works with bash 3.2 (macOS) as well as the container's bash 5 (no `wait -n`).
set -uo pipefail

# Run from the folder holding this script, using its .venv: /app in the image, the repo root locally.
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${APP_DIR}"
BIN="${APP_DIR}/.venv/bin"

PIDS=()

stop_all() {
  for pid in ${PIDS[@]+"${PIDS[@]}"}; do
    kill -TERM "${pid}" 2>/dev/null || true
  done
  wait
}

# Kubernetes sends SIGTERM to PID 1 (this script) only; bash doesn't pass it on by itself.
trap 'echo "[INFO] SIGTERM received, stopping..."; stop_all; exit 0' TERM INT

echo "[INFO] Starting CBP AI API..."
"${BIN}/uvicorn" src.main:app --port "${API_PORT:-8000}" --host 0.0.0.0 --timeout-keep-alive 500 &
PIDS+=($!)

if [ "${RUN_PIPELINES:-true}" = "true" ]; then
  for name in ${PIPELINES:-content_pipeline}; do
    echo "[INFO] Starting pipeline ${name}..."
    "${BIN}/python" -m pipelines.runner "${name}" &
    PIDS+=($!)
  done
else
  echo "[INFO] RUN_PIPELINES=${RUN_PIPELINES}: pipelines not started"
fi

# Wait until any process exits (polling, since bash 3.2 has no `wait -n`).
while true; do
  for pid in "${PIDS[@]}"; do
    if ! kill -0 "${pid}" 2>/dev/null; then
      wait "${pid}"
      code=$?
      echo "[ERROR] Process ${pid} exited with code ${code}. Stopping the others..."
      stop_all
      exit $(( code == 0 ? 1 : code ))
    fi
  done
  sleep 1
done
