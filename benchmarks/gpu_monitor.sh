#!/bin/bash
# Task 5.2 only: explicit owner-authorized bounded system-wide collection.
# Never escalates privileges, prompts for passwords or attributes GPU to a PID.
set -euo pipefail
if [[ ${SCARECROW_GPU_COLLECTION_AUTHORIZED:-0} != 1 ]]; then
  echo 'Device metrics unavailable: Task 5.2 owner authorization required.' >&2
  exit 2
fi
if [[ ${1:-} == --triggered ]]; then
  shift
  PROJECT_ROOT=$(cd "$(dirname "$0")/.." && pwd)
  cd "$PROJECT_ROOT"
  exec "$PROJECT_ROOT/.venv/bin/python" -m benchmarks._pipeline_qualification.device_probe --triggered "$@"
fi
INTERVAL=${1:-2000}
SAMPLES=${2:-30}
if [[ ! $INTERVAL =~ ^[0-9]+$ || ! $SAMPLES =~ ^[0-9]+$ ]] ||
   (( INTERVAL < 100 || INTERVAL > 60000 || SAMPLES < 1 || SAMPLES > 10000 )); then
  echo 'Expected interval 100..60000 ms and sample count 1..10000.' >&2
  exit 2
fi
if [[ $EUID != 0 ]]; then
  echo 'Device metrics unavailable: owner must arrange privileged setup.' >&2
  exit 2
fi
echo 'Collecting bounded system-wide GPU samples; no PID GPU attribution.' >&2
exec /usr/bin/powermetrics --samplers gpu_power -i "$INTERVAL" -n "$SAMPLES" --format plist --buffer-size 0
