# shellcheck shell=bash
# Shared helpers for run_sweep.sh and calibrate.sh. Source, do not run.
KIT="${KIT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
HK_FILE="${HK_FILE:-/etc/rancher/k3s/config.yaml.d/obj3-housekeeping.yaml}"
REMOTE_DIR="${REMOTE_DIR:-obj3-load}"
LOCUST_BIN="${LOCUST_BIN:-locust-venv/bin/locust}"   # relative to the load VM home

set_housekeeping() {  # cAdvisor refresh period; must not be slower than the scrape
  local hk="$1"
  mkdir -p "$(dirname "$HK_FILE")"
  local want="kubelet-arg:
  - \"housekeeping-interval=${hk}s\""
  if [ "$(cat "$HK_FILE" 2>/dev/null || true)" != "$want" ]; then
    echo "  restarting k3s with housekeeping-interval=${hk}s"
    echo "$want" > "$HK_FILE"
    systemctl restart k3s
    sleep 15
    kubectl wait --for=condition=Ready node --all --timeout=300s
  fi
}

reset_stack() {  # clean Online Boutique, no monitoring, no controller
  kubectl delete ns boutique monitoring control --ignore-not-found --wait=true --timeout=300s
  kubectl create ns boutique
  kubectl apply -n boutique -f "$KIT/k8s/boutique.yaml" >/dev/null
  kubectl delete deploy loadgenerator -n boutique --ignore-not-found
  kubectl rollout status -n boutique deploy --timeout=600s >/dev/null
}

scale_all() {  # $1 = replicas for every stateless service
  for d in $(kubectl get deploy -n boutique -o name); do
    [ "$d" = "deployment.apps/redis-cart" ] && continue
    kubectl scale -n boutique "$d" --replicas="$1" >/dev/null
  done
  kubectl rollout status -n boutique deploy --timeout=600s >/dev/null
}

run_load() {  # $1 = log name on load VM, rest = extra env assignments; blocks until done
  local log="$1"; shift
  local bin="$LOCUST_BIN"
  case "$bin" in /*) ;; *) bin="../$bin" ;; esac   # relative paths are from the load user's home
  ssh -n "$LOAD_HOST" "cd $REMOTE_DIR && env $* REQ_LOG=$log \
      $bin -f locustfile.py --headless -H http://$EDGE_IP --only-summary"
}

start_replica_watch() {  # $1 = output file; prints the watcher PID
  # Event-driven API watch (no polling, no Prometheus): one line per deployment
  # change, "<epoch> <name> <readyReplicas> <spec.replicas>". Ground truth for
  # the scaling reaction lag. Runs in every mode so its cost is the same everywhere.
  local out="$1"
  ( kubectl get deploy -n boutique -w \
      -o jsonpath='{.metadata.name} {.status.readyReplicas} {.spec.replicas}{"\n"}' </dev/null \
    | while IFS= read -r line; do printf '%s %s\n' "$EPOCHREALTIME" "$line"; done ) > "$out" 2>&1 &
  echo $!
}

clock_offsets() {  # prints JSON with chrony "System time" offset (s) on edge and load VM
  local e l
  e=$(chronyc -c tracking 2>/dev/null | awk -F, '{print $5}' || true)
  l=$(ssh -n "$LOAD_HOST" "chronyc -c tracking 2>/dev/null" | awk -F, '{print $5}' || true)
  echo "{\"edge_offset_s\": ${e:-null}, \"load_offset_s\": ${l:-null}}"
}

check_housekeeping() {  # prints the observed cAdvisor refresh period (s) of boutique containers
  # Reads kubelet /metrics/cadvisor 7 times, 1 s apart, and counts how often the
  # sample timestamps of busy boutique containers change. Run under load: cAdvisor
  # backs off on idle containers (dynamic housekeeping, max 15 s).
  local node
  node=$(kubectl get nodes -o jsonpath='{.items[0].metadata.name}')
  python3 - "$node" <<'PY'
import re, statistics, subprocess, sys, time
node = sys.argv[1]
seen = {}
for _ in range(7):
    raw = subprocess.run(["kubectl", "get", "--raw",
                          f"/api/v1/nodes/{node}/proxy/metrics/cadvisor"],
                         capture_output=True, text=True, check=True).stdout
    for ln in raw.splitlines():
        if ln.startswith("container_cpu_usage_seconds_total{") and 'namespace="boutique"' in ln:
            key, _, rest = ln.partition("} ")
            parts = rest.split()
            if len(parts) == 2:
                seen.setdefault(key, set()).add(int(parts[1]))
    time.sleep(1)
periods = [(max(ts) - min(ts)) / 1000 / (len(ts) - 1) for ts in seen.values() if len(ts) > 1]
stuck = sum(1 for ts in seen.values() if len(ts) <= 1)
med = statistics.median(periods) if periods else float("nan")
print(f'{{"observed_refresh_s": {med if periods else "null"}, "series": {len(seen)}, "unchanged_series": {stuck}}}')
PY
}
