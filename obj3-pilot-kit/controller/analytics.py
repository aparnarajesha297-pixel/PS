"""Analytics consumer: a stand-in for the big data analytics layer.

Every INTERVAL seconds it pulls the last HISTORY_SECONDS of per-pod CPU and
network series at step = INTERVAL, then fits a Holt (double exponential
smoothing) forecast per series with a small grid search. Work therefore grows
as the interval shrinks: more points per series and more cycles per minute,
which is exactly the cost the pilot is trying to expose.

Pure numpy, so the cost is predictable and the image stays small.

The cost knobs (HISTORY_SECONDS, GRID_POINTS, HORIZON_STEPS) are env vars and
are echoed in every log line, so the paper can state exactly what was run.
Measured on one core: about 0.2 to 0.5 cores at a 1 s interval (12 to 30 pods),
about 0.01 cores at 5 s, near zero at 10 s and above. Cost scales roughly with
1/interval^2 (more points per series AND more cycles per second).
"""
import json
import os
import sys
import time

import numpy as np

from promclient import Prom

INTERVAL = float(os.environ.get("INTERVAL", "10"))
HISTORY = float(os.environ.get("HISTORY_SECONDS", "600"))
HORIZON = int(os.environ.get("HORIZON_STEPS", "6"))
NS = os.environ.get("NAMESPACE", "boutique")
GRID_POINTS = int(os.environ.get("GRID_POINTS", "5"))
GRID = np.linspace(0.1, 0.9, GRID_POINTS)
WINDOW = int(max(4 * INTERVAL, 4.0))

QUERIES = [
    f'sum by (pod) (rate(container_cpu_usage_seconds_total{{namespace="{NS}",container!=""}}[{WINDOW}s]))',
    f'sum by (pod) (rate(container_network_receive_bytes_total{{namespace="{NS}"}}[{WINDOW}s]))',
    f'sum by (pod) (container_memory_working_set_bytes{{namespace="{NS}",container!=""}})',
]


def holt_sse(y, alpha, beta):
    level, trend = y[0], y[1] - y[0]
    sse = 0.0
    for v in y[1:]:
        pred = level + trend
        sse += (v - pred) ** 2
        new_level = alpha * v + (1 - alpha) * pred
        trend = beta * (new_level - level) + (1 - beta) * trend
        level = new_level
    return sse, level, trend


def forecast(y):
    best = None
    for a in GRID:
        for b in GRID:
            sse, level, trend = holt_sse(y, a, b)
            if best is None or sse < best[0]:
                best = (sse, level, trend)
    _, level, trend = best
    return [level + (h + 1) * trend for h in range(HORIZON)]


def main():
    prom = Prom(os.environ.get("PROM_URL", "http://prometheus.monitoring:9090"), timeout=30)
    while True:
        t0 = time.time()
        n_series = n_points = 0
        try:
            for q in QUERIES:
                for series in prom.query_range(q, HISTORY, INTERVAL):
                    y = np.array([float(v[1]) for v in series["values"]])
                    if len(y) < 3 or not np.isfinite(y).all():
                        continue
                    forecast(y)
                    n_series += 1
                    n_points += len(y)
            print(json.dumps({"t": t0, "series": n_series, "points": n_points,
                              "cycle_s": round(time.time() - t0, 4),
                              "history_s": HISTORY, "grid_points": GRID_POINTS,
                              "horizon_steps": HORIZON}), flush=True)
        except Exception as e:
            print(json.dumps({"t": t0, "error": repr(e)}), file=sys.stderr, flush=True)
        time.sleep(max(0.0, INTERVAL - (time.time() - t0)))


if __name__ == "__main__":
    main()
