#!/usr/bin/env bash
# Run every row of plan.csv on the edge node. Run as root on the edge VM.
#
# Required environment:
#   LOAD_HOST        ssh target of the load VM (user@host), key-based login
#   EDGE_IP          address the load VM uses to reach the frontend (port 80)
#   SATURATION_RPS   from calibrate.sh
# Optional:
#   FIXED_REPLICAS   replicas per service in fixed/baseline mode (default 2)
#   PLAN             plan file (default plan.csv)
#   OUT              results folder (default results)
set -euo pipefail
source "$(dirname "$0")/lib.sh"

PLAN="${PLAN:-plan.csv}"
OUT="${OUT:-results}"
FIXED_REPLICAS="${FIXED_REPLICAS:-2}"
WARMUP=120
: "${LOAD_HOST:?set LOAD_HOST}" "${EDGE_IP:?set EDGE_IP}" "${SATURATION_RPS:?set SATURATION_RPS}"
mkdir -p "$OUT"

tail -n +2 "$PLAN" | while IFS=, read -r run_id interval mode rep; do
  dir="$OUT/$run_id"
  if [ -f "$dir/done" ]; then echo "$run_id already done, skipping"; continue; fi
  mkdir -p "$dir"
  echo "== $(date -u +%H:%M) $run_id interval=${interval}s mode=$mode rep=$rep"

  if [ "$mode" = "baseline" ]; then set_housekeeping 10
  else set_housekeeping $(( interval < 10 ? interval : 10 )); fi
  reset_stack

  case "$mode" in
    baseline)
      scale_all "$FIXED_REPLICAS" ;;
    fixed|auto)
      INTERVAL="$interval" TIMEOUT=$(( interval < 10 ? interval : 10 )) ANALYTICS_REPLICAS=1 \
        envsubst < "$KIT/k8s/monitoring.yaml.tmpl" | kubectl apply -f - >/dev/null
      kubectl rollout status -n monitoring deploy --timeout=300s >/dev/null
      if [ "$mode" = fixed ]; then
        scale_all "$FIXED_REPLICAS"
      else
        scale_all 1
        INTERVAL="$interval" envsubst < "$KIT/k8s/autoscaler.yaml.tmpl" | kubectl apply -f - >/dev/null
        kubectl rollout status -n control deploy --timeout=300s >/dev/null
      fi ;;
  esac

  start_ts=$(date +%s.%N)
  # Load runs for DURATION_S (default 1020 s: 120 s warm-up + 900 s measured).
  run_load "req_$run_id.csv" "SATURATION_RPS=$SATURATION_RPS" > "$dir/locust_stdout.txt" 2>&1 &
  load_pid=$!
  sleep "$WARMUP"
  "$KIT/scripts/cgroup_snapshot.sh" monitoring control boutique > "$dir/cg_start.json"
  wait "$load_pid" || echo "  locust exited non-zero; check locust_stdout.txt"
  "$KIT/scripts/cgroup_snapshot.sh" monitoring control boutique > "$dir/cg_end.json"

  scp -q "$LOAD_HOST:$REMOTE_DIR/req_$run_id.csv" "$dir/requests.csv"
  kubectl logs -n control deploy/autoscaler > "$dir/autoscaler.jsonl" 2>/dev/null || true
  kubectl logs -n monitoring deploy/analytics > "$dir/analytics.jsonl" 2>/dev/null || true
  cat > "$dir/meta.json" <<EOF
{"run_id": "$run_id", "interval_s": $interval, "mode": "$mode", "rep": $rep,
 "start_ts": $start_ts, "warmup_s": $WARMUP, "saturation_rps": $SATURATION_RPS,
 "fixed_replicas": $FIXED_REPLICAS, "node_cpus": $(nproc)}
EOF
  touch "$dir/done"
done
echo "sweep complete"
