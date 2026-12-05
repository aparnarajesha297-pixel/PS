# shellcheck shell=bash
# Shared helpers for run_sweep.sh and calibrate.sh. Source, do not run.
KIT="${KIT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
HK_FILE=/etc/rancher/k3s/config.yaml.d/obj3-housekeeping.yaml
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
