#!/usr/bin/env bash
# Keep one output directory running until every case is done or the rounds run out.
# Usage: overnight_batch.sh CONFIG PIPELINE OUTPUT MODEL [ROUNDS] [WORKERS] [SEGMENT] [EXTRA_ARGS...]
set -uo pipefail
CONFIG=$1; PIPELINE=$2; OUTPUT=$3; MODEL=$4; ROUNDS=${5:-12}; WORKERS=${6:-12}; SEGMENT=${7:-environment}
shift $(( $# < 7 ? $# : 7 ))
for ((round=1; round<=ROUNDS; round++)); do
  echo "round=$round segment=$SEGMENT start=$(date -Is) workers=$WORKERS"
  .venv/bin/python -m workfactory batch --config "$CONFIG" --pipeline-config "$PIPELINE" \
      --output "$OUTPUT" --model "$MODEL" --segment "$SEGMENT" --workers "$WORKERS" "$@"
  status=$?
  echo "round=$round exit=$status end=$(date -Is)"
  [ "$status" -eq 0 ] && break
  sleep 120
done
echo "finished at $(date -Is)"
