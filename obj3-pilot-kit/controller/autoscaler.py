"""Threshold autoscaler whose decision period equals the monitoring interval.

Every INTERVAL seconds it reads per-deployment CPU usage from Prometheus,
computes utilisation against the pods' CPU limits, and scales toward TARGET_UTIL.
Each decision is logged as one JSON line to stdout (collected by run_sweep.sh)
with the decision time and the timestamp of the newest sample it used, so
decision staleness can be computed afterwards.

Utilisation is computed over READY replicas, not spec.replicas: a replica that
is still starting (or Pending) uses no CPU, and counting it would make
utilisation look low and trigger a scale-down in the middle of a scale-up.

Scale-up is immediate. Scale-down follows the stock HPA rule: the controller
uses the highest recommendation of the last DOWNSCALE_STABILIZE_S seconds, and
never scales down while ready < spec (a rollout is still in progress). The
window is fixed in SECONDS, identical at every interval, so short intervals
cannot win or lose violations through replica churn alone. At intervals at or
above the window it holds only the current recommendation.
"""
from collections import defaultdict, deque
import json
import math
import os
import sys
import time

from kubernetes import client, config

from promclient import Prom

INTERVAL = float(os.environ.get("INTERVAL", "10"))
TARGET = float(os.environ.get("TARGET_UTIL", "0.6"))
MIN_R = int(os.environ.get("MIN_REPLICAS", "1"))
MAX_R = int(os.environ.get("MAX_REPLICAS", "6"))
STABILIZE_S = float(os.environ.get("DOWNSCALE_STABILIZE_S", "60"))
NS = os.environ.get("NAMESPACE", "boutique")
# rate() needs at least two samples inside its window.
WINDOW = max(4 * INTERVAL, 4.0)

# Services excluded from scaling: stateful or not on the request path.
SKIP = {"redis-cart", "loadgenerator"}


def cpu_limit_cores(dep):
    """Sum of CPU limits (cores) across containers of one pod of the deployment."""
    total = 0.0
    for c in dep.spec.template.spec.containers:
        lim = (c.resources.limits or {}).get("cpu") if c.resources else None
        if not lim:
            return None
        total += float(lim[:-1]) / 1000 if lim.endswith("m") else float(lim)
    return total


def main():
    config.load_incluster_config()
    apps = client.AppsV1Api()
    prom = Prom(os.environ.get("PROM_URL", "http://prometheus.monitoring:9090"))
    history = defaultdict(deque)  # deployment -> (decision time, recommendation)

    while True:
        t0 = time.time()
        try:
            newest = prom.query(
                f'max(timestamp(container_cpu_usage_seconds_total{{namespace="{NS}",container!=""}}))')
            newest_ts = float(newest[0]["value"][1]) if newest else None

            usage = prom.query(
                f'sum by (pod) (rate(container_cpu_usage_seconds_total'
                f'{{namespace="{NS}",container!="",container!="POD"}}[{int(WINDOW)}s]))')
            by_pod = {r["metric"]["pod"]: float(r["value"][1]) for r in usage}

            for dep in apps.list_namespaced_deployment(NS).items:
                name = dep.metadata.name
                if name in SKIP:
                    continue
                limit = cpu_limit_cores(dep)
                replicas = dep.spec.replicas or 1
                if not limit:
                    continue
                ready = (dep.status.ready_replicas or 0) if dep.status else 0
                base = max(ready, 1)
                used = sum(v for p, v in by_pod.items() if p.startswith(name + "-"))
                util = used / (base * limit)
                rec = min(MAX_R, max(MIN_R, math.ceil(base * util / TARGET)))

                h = history[name]
                h.append((t0, rec))
                while h and t0 - h[0][0] >= STABILIZE_S:
                    h.popleft()
                if rec >= replicas:
                    desired = rec                                  # scale up at once
                elif ready < replicas:
                    desired = replicas                             # rollout in progress: hold
                else:
                    desired = min(replicas, max(r for _, r in h))  # stabilised scale-down

                if desired != replicas:
                    apps.patch_namespaced_deployment_scale(
                        name, NS, {"spec": {"replicas": desired}})
                print(json.dumps({
                    "t": t0, "newest_sample_ts": newest_ts, "window_s": int(WINDOW),
                    "deployment": name, "util": round(util, 4), "ready": ready,
                    "replicas": replicas, "rec": rec, "desired": desired,
                }), flush=True)
        except Exception as e:  # keep the loop alive; log the failure
            print(json.dumps({"t": t0, "error": repr(e)}), file=sys.stderr, flush=True)

        time.sleep(max(0.0, INTERVAL - (time.time() - t0)))


if __name__ == "__main__":
    main()
