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
#
# A run that fails (timeout, ssh drop, ...) is marked "failed" and the sweep
# goes on to the next one, so one bad run at 2 a.m. does not cost the night.
# Rerunning the script retries every run without a "done" file.
set -euo pipefail
source "$(dirname "$0")/lib.sh"

PLAN="${PLAN:-plan.csv}"
OUT="${OUT:-results}"
FIXED_REPLICAS="${FIXED_REPLICAS:-2}"
WARMUP="${WARMUP:-120}"   # override only for smoke tests; recorded in meta.json
HK_CHECK_LEAD=20   # housekeeping check starts this many seconds before warm-up ends
: "${LOAD_HOST:?set LOAD_HOST}" "${EDGE_IP:?set EDGE_IP}" "${SATURATION_RPS:?set SATURATION_RPS}"
mkdir -p "$OUT"

run_one() {  # one plan row; runs in a subshell with set -e
  local run_id="$1" interval="$2" mode="$3" rep="$4" analytics="$5"
  local dir="$OUT/$run_id"
  local load_pid="" watch_pid=""
  cleanup() {  # runs at subshell exit, after run_one's locals are gone: hence ${x:-}
    [ -n "${watch_pid:-}" ] && kill "${watch_pid:-}" 2>/dev/null
    [ -n "${load_pid:-}" ] && kill "${load_pid:-}" 2>/dev/null
    pkill -f "kubectl get deploy -n boutique -w" 2>/dev/null
    return 0
  }
  trap cleanup EXIT

  if [ "$mode" = "baseline" ]; then set_housekeeping 10
  else set_housekeeping $(( interval < 10 ? interval : 10 )); fi
  reset_stack

  case "$mode" in
    baseline)
      scale_all "$FIXED_REPLICAS" ;;
    fixed|auto)
      INTERVAL="$interval" TIMEOUT=$(( interval < 10 ? interval : 10 )) ANALYTICS_REPLICAS="$analytics" \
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

  clock_offsets > "$dir/clock.json"
  watch_pid=$(start_replica_watch "$dir/replicas.log")
  start_ts=$(date +%s.%N)
  # Load runs for DURATION_S (default 1020 s: 120 s warm-up + 900 s measured).
  run_load "req_$run_id.csv" "SATURATION_RPS=$SATURATION_RPS" > "$dir/locust_stdout.txt" 2>&1 &
  load_pid=$!
  # cAdvisor refresh check, under load, inside the warm-up (not the measured window)
  sleep $(( WARMUP > HK_CHECK_LEAD ? WARMUP - HK_CHECK_LEAD : 0 ))
  if [ "$mode" != "baseline" ]; then
    check_housekeeping > "$dir/housekeeping.json" 2>&1 || echo '{"observed_refresh_s": null}' > "$dir/housekeeping.json"
  fi
  sleep $(( WARMUP - ($(date +%s) - ${start_ts%.*}) )) 2>/dev/null || true
  "$KIT/scripts/cgroup_snapshot.sh" monitoring control boutique > "$dir/cg_start.json"
  wait "$load_pid" || echo "  locust exited non-zero; check locust_stdout.txt"
  load_pid=""
  "$KIT/scripts/cgroup_snapshot.sh" monitoring control boutique > "$dir/cg_end.json"

  scp -q "$LOAD_HOST:$REMOTE_DIR/req_$run_id.csv" "$dir/requests.csv" </dev/null
  scp -q "$LOAD_HOST:$REMOTE_DIR/req_${run_id}_shape.json" "$dir/shape.json" </dev/null
  scp -q "$LOAD_HOST:$REMOTE_DIR/req_${run_id}_cpu.csv" "$dir/load_cpu.csv" </dev/null
  kubectl logs -n control deploy/autoscaler > "$dir/autoscaler.jsonl" 2>/dev/null || true
  kubectl logs -n monitoring deploy/analytics > "$dir/analytics.jsonl" 2>/dev/null || true
  cat > "$dir/meta.json" <<EOF
{"run_id": "$run_id", "interval_s": $interval, "mode": "$mode", "rep": $rep,
 "analytics": $analytics, "start_ts": $start_ts, "warmup_s": $WARMUP,
 "saturation_rps": $SATURATION_RPS, "fixed_replicas": $FIXED_REPLICAS,
 "node_cpus": $(nproc)}
EOF
  touch "$dir/done"
}

n_ok=0; n_fail=0
while IFS=, read -r run_id interval mode rep analytics <&3; do
  analytics="${analytics:-1}"   # 4-column plans from older kits: analytics on
  [ "$mode" = "baseline" ] && analytics=0
  dir="$OUT/$run_id"
  if [ -f "$dir/done" ]; then echo "$run_id already done, skipping"; continue; fi
  rm -rf "$dir"; mkdir -p "$dir"
  echo "== $(date -u +%H:%M) $run_id interval=${interval}s mode=$mode analytics=$analytics rep=$rep"
  set +e
  ( set -e; run_one "$run_id" "$interval" "$mode" "$rep" "$analytics" ) </dev/null
  rc=$?
  set -e
  if [ "$rc" -eq 0 ] || [ -f "$dir/done" ]; then
    n_ok=$((n_ok + 1))
  else
    n_fail=$((n_fail + 1))
    echo "  $run_id FAILED (exit $rc); marked failed, continuing. Rerun the script to retry."
    touch "$dir/failed"
  fi
done 3< <(tail -n +2 "$PLAN")
echo "sweep complete: $n_ok ok, $n_fail failed this pass"
[ "$n_fail" -eq 0 ]
