"""Generate synthetic results with a built-in U-shape, to dry-run analyze.py
before any real runs exist. Never mix these with real results.

Usage: python fake_results.py --plan ../scripts/plan.csv --out fake_results
"""
import argparse
import csv
import json
from pathlib import Path

import numpy as np


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", required=True)
    ap.add_argument("--out", default="fake_results")
    a = ap.parse_args()
    rng = np.random.default_rng(1)
    out = Path(a.out)

    for row in csv.DictReader(open(a.plan)):
        i, mode = int(row["interval_s"]), row["mode"]
        d = out / row["run_id"]
        d.mkdir(parents=True, exist_ok=True)
        start, warm, cpus = 1_000_000.0, 120, 4
        # Overhead grows as the interval shrinks; staleness only matters with the autoscaler.
        mon_share = 0.0 if mode == "baseline" else 0.25 / max(i, 1) ** 0.8 + 0.01
        stale = (0.004 * i) if mode == "auto" else 0.0
        base_ms = 120 * (1 + 3 * mon_share) * (1.6 if mode == "fixed" else 1.0)
        t = np.sort(rng.uniform(start, start + warm + 900, 60_000))
        burst = ((t - start) % 300 > 120) & ((t - start) % 300 < 200)
        lat = rng.lognormal(np.log(base_ms), 0.35, t.size) * (1 + burst * (0.8 + 60 * stale))
        ok = rng.random(t.size) > 0.001
        with open(d / "requests.csv", "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["end_ts", "latency_ms", "ok", "name"])
            w.writerows(zip(np.round(t, 3), np.round(lat, 2), ok.astype(int), ["/"] * t.size))

        def snap(ts, scale):
            mon = {} if mode == "baseline" else {
                "monitoring/prometheus-x": {"cpu_usec": int(scale * mon_share * cpus * 1e6), "mem_peak": 1}}
            return {"ts": ts, "node_jiffies": {"busy": int(scale * 300), "idle": int(scale * 100), "steal": 0},
                    "k3s": {"cpu_usec": int(scale * 0.03 * cpus * 1e6), "mem_peak": 1}, "pods": mon}
        t0, t1 = start + warm, start + warm + 900
        (d / "cg_start.json").write_text(json.dumps(snap(t0, t0)))
        (d / "cg_end.json").write_text(json.dumps(snap(t1, t1)))
        (d / "meta.json").write_text(json.dumps({
            "run_id": row["run_id"], "interval_s": i, "mode": mode, "rep": int(row["rep"]),
            "start_ts": start, "warmup_s": warm, "saturation_rps": 100,
            "fixed_replicas": 2, "node_cpus": cpus}))
        if mode == "auto":
            (d / "autoscaler.jsonl").write_text("\n".join(
                json.dumps({"t": start + k * i, "newest_sample_ts": start + k * i - i / 2})
                for k in range(10)))
        (d / "done").touch()
    print(f"fake results in {out}")


if __name__ == "__main__":
    main()
