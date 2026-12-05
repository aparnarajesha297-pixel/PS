"""Minimal Prometheus HTTP API client shared by the autoscaler and the analytics consumer."""
import time

import requests


class Prom:
    def __init__(self, url, timeout=5.0):
        self.url = url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()

    def query(self, promql):
        r = self.session.get(f"{self.url}/api/v1/query",
                             params={"query": promql}, timeout=self.timeout)
        r.raise_for_status()
        return r.json()["data"]["result"]

    def query_range(self, promql, seconds, step):
        end = time.time()
        r = self.session.get(f"{self.url}/api/v1/query_range",
                             params={"query": promql, "start": end - seconds,
                                     "end": end, "step": step},
                             timeout=self.timeout)
        r.raise_for_status()
        return r.json()["data"]["result"]
