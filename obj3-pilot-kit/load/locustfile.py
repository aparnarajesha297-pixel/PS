"""Load and ground-truth latency for the pilot.

Each simulated user sends about one request per second, so the user count
equals the offered request rate. The shape runs a repeating burst cycle:

  base load (BASE_FRAC x SATURATION_RPS)
  -> linear rise over RISE_S seconds
  -> hold at PEAK_FRAC x SATURATION_RPS
  -> linear fall over RISE_S seconds
  every PERIOD_S seconds, for DURATION_S in total.

Every request is appended to REQ_LOG (CSV: end_ts, latency_ms, ok, name),
which is the only source of SLA numbers in the analysis.

Two side files are written next to REQ_LOG (same name, different suffix):
  <name>_shape.json  wall-clock start of the load shape and its parameters,
                     so the analysis knows exactly when each burst began
  <name>_cpu.csv     this Locust process's CPU use, one row per 10 s, for the
                     "load generator above 70% CPU" discard rule
                     (applied to the mean over the measured window)

Run headless from the load VM, for example:
  SATURATION_RPS=120 REQ_LOG=req.csv locust -f locustfile.py --headless \
      -H http://<edge-node-ip> --only-summary
"""
import csv
import json
import os
import random
import threading
import time

import gevent
from locust import FastHttpUser, LoadTestShape, constant_throughput, events, task

PRODUCTS = ["0PUK6V6EV0", "1YMWWN1N4O", "2ZYFJ3GM2N", "66VCHSJNUP", "6E92ZMYYFZ",
            "9SIQT8TOJO", "L9ECAV7KIM", "LS4PSXUNUM", "OLJCESPC7Z"]
CURRENCIES = ["EUR", "USD", "JPY", "CAD", "GBP", "TRY"]

SAT = float(os.environ.get("SATURATION_RPS", "100"))
BASE = float(os.environ.get("BASE_FRAC", "0.6"))
PEAK = float(os.environ.get("PEAK_FRAC", "0.9"))
PERIOD = float(os.environ.get("PERIOD_S", "300"))
BURST_START = float(os.environ.get("BURST_START_S", "120"))
RISE = float(os.environ.get("RISE_S", "10"))
HOLD = float(os.environ.get("HOLD_S", "60"))
DURATION = float(os.environ.get("DURATION_S", "1020"))  # 2 min warm-up + 15 min measured

CPU_SAMPLE_S = 10.0

_req_path = os.environ.get("REQ_LOG", "requests.csv")
_base = _req_path[:-4] if _req_path.endswith(".csv") else _req_path
_log_lock = threading.Lock()
_log_file = open(_req_path, "w", newline="")
_log = csv.writer(_log_file)
_log.writerow(["end_ts", "latency_ms", "ok", "name"])


@events.request.add_listener
def _record(request_type, name, response_time, response_length, exception, **kw):
    with _log_lock:
        _log.writerow([f"{time.time():.3f}", f"{response_time:.2f}",
                       0 if exception else 1, name])


def _cpu_sampler():
    """Log this process's CPU share every CPU_SAMPLE_S seconds (1.0 = one full core)."""
    with open(_base + "_cpu.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["ts", "cpu_frac"])
        wall0, cpu0 = time.time(), time.process_time()
        while True:
            gevent.sleep(CPU_SAMPLE_S)
            wall1, cpu1 = time.time(), time.process_time()
            w.writerow([f"{wall1:.3f}", f"{(cpu1 - cpu0) / (wall1 - wall0):.4f}"])
            f.flush()
            wall0, cpu0 = wall1, cpu1


@events.test_start.add_listener
def _on_start(**kw):
    with open(_base + "_shape.json", "w") as f:
        json.dump({"t0": time.time(), "saturation_rps": SAT, "base_frac": BASE,
                   "peak_frac": PEAK, "period_s": PERIOD, "burst_start_s": BURST_START,
                   "rise_s": RISE, "hold_s": HOLD, "duration_s": DURATION}, f)
    gevent.spawn(_cpu_sampler)


@events.quitting.add_listener
def _close(**kw):
    _log_file.flush()
    _log_file.close()


def offered_rps(t):
    """Target request rate at time t (seconds since start)."""
    base, peak = BASE * SAT, PEAK * SAT
    x = t % PERIOD - BURST_START
    if x < 0 or x > RISE + HOLD + RISE:
        return base
    if x < RISE:
        return base + (peak - base) * x / RISE
    if x <= RISE + HOLD:
        return peak
    return peak - (peak - base) * (x - RISE - HOLD) / RISE


class BurstShape(LoadTestShape):
    def tick(self):
        t = self.get_run_time()
        if t > DURATION:
            return None
        return max(1, round(offered_rps(t))), 200


class Shopper(FastHttpUser):
    wait_time = constant_throughput(1)

    @task(1)
    def index(self):
        self.client.get("/", name="/")

    @task(10)
    def product(self):
        self.client.get(f"/product/{random.choice(PRODUCTS)}", name="/product")

    @task(2)
    def currency(self):
        self.client.post("/setCurrency", {"currency_code": random.choice(CURRENCIES)},
                         name="/setCurrency")

    @task(3)
    def cart(self):
        self.client.get("/cart", name="/cart")

    @task(2)
    def add_to_cart(self):
        self.client.post("/cart", {"product_id": random.choice(PRODUCTS), "quantity": 1},
                         name="/cart [add]")
