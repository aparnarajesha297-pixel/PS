#!/usr/bin/env bash
# Calibration, run once before the sweep, as root on the edge VM.
#
# Step 1 (saturation): monitoring off, 6 replicas per service, flat load raised
#   in steps. Saturation = the last rate whose P95 stays within 3x the P95 at
#   the first step and whose failures stay under 1%.
# Step 2 (SLA target): monitoring off, FIXED_REPLICAS per service, flat load at
#   50% of saturation. SLA target = 2 x that P95.
# Both numbers are written to calibration.json. Do not change them afterwards.
#
# Required: LOAD_HOST, EDGE_IP. Optional: RPS_STEPS, FIXED_REPLICAS.
set -euo pipefail
source "$(dirname "$0")/lib.sh"
: "${LOAD_HOST:?set LOAD_HOST}" "${EDGE_IP:?set EDGE_IP}"
RPS_STEPS="${RPS_STEPS:-20 40 60 80 100 120 140 160 180 200 240 280 320}"
FIXED_REPLICAS="${FIXED_REPLICAS:-2}"
OUT="${OUT:-calibration}"
mkdir -p "$OUT"
STEP_S=180     # each step: 60 s settle + 120 s measured

p95_and_fail() {  # $1 = local request log; prints "p95_ms fail_frac" for the last 120 s
  python3 - "$1" <<'PY'
import sys, pandas as pd
r = pd.read_csv(sys.argv[1])
r = r[r.end_ts >= r.end_ts.max() - 120]
ok = r[r.ok == 1].latency_ms
print(f"{ok.quantile(0.95):.1f} {1 - r.ok.mean():.4f}")
PY
}

flat() {  # $1 = rps, $2 = tag; flat load for STEP_S seconds, returns "p95 fail"
  run_load "cal_$2.csv" "SATURATION_RPS=$1" BASE_FRAC=1 PEAK_FRAC=1 DURATION_S=$STEP_S \
    > "$OUT/locust_$2.txt" 2>&1 || true
  scp -q "$LOAD_HOST:$REMOTE_DIR/cal_$2.csv" "$OUT/cal_$2.csv"
  p95_and_fail "$OUT/cal_$2.csv"
}

set_housekeeping 10
reset_stack
scale_all 6
echo "step 1: saturation search (6 replicas, monitoring off)"
first=""; sat=""
for rps in $RPS_STEPS; do
  read -r p95 fail < <(flat "$rps" "sat_$rps")
  echo "  $rps rps -> P95 ${p95} ms, failures ${fail}"
  [ -z "$first" ] && first="$p95"
  if python3 -c "import sys; sys.exit(0 if ($p95 <= 3*$first and $fail < 0.01) else 1)"; then
    sat="$rps"
  else
    break
  fi
done
: "${sat:?no stable step found; lower RPS_STEPS}"
echo "  saturation = $sat rps"

echo "step 2: SLA target ($FIXED_REPLICAS replicas, monitoring off, 50% load)"
reset_stack
scale_all "$FIXED_REPLICAS"
half=$(( sat / 2 ))
read -r p95 fail < <(flat "$half" "sla")
sla=$(python3 -c "print(round(2*$p95))")
echo "  P95 at $half rps = ${p95} ms -> SLA target = ${sla} ms"

cat > calibration.json <<EOF
{"saturation_rps": $sat, "sla_ms": $sla, "p95_at_half_ms": $p95,
 "fixed_replicas": $FIXED_REPLICAS, "date_utc": "$(date -u +%FT%TZ)"}
EOF
echo "wrote calibration.json"
