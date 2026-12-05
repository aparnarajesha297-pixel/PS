"""Generate synthetic results with a built-in U-shape, to dry-run analyze.py
before any real runs exist. Never mix these with real results.

Run-to-run and cycle-to-cycle noise is included so the block bootstrap has
real variance to resample. Every file the sweep writes is faked, so the dry
run exercises all of analyze.py, including the drop rules (one run gets a hot
load generator) and the analytics-off section.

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

    for k_run, row in enumerate(csv.DictReader(open(a.plan))):
        i, mode = int(row["interval_s"]), row["mode"]
        analytics = int(row.get("analytics") or (0 if mode == "baseline" else 1))
        d = out / row["run_id"]
        d.mkdir(parents=True, exist_ok=True)
        start, warm, cpus = 1_000_000.0, 120, 4
        # Overhead grows as the interval shrinks; staleness only matters with the autoscaler.
        mon_share = 0.0 if mode == "baseline" else \
            (0.25 if analytics else 0.10) / max(i, 1) ** 0.8 + 0.01
        stale = (0.004 * i) if mode == "auto" else 0.0
        base_ms = 100 * (1 + 1.5 * mon_share) * (1.15 if mode == "fixed" else 1.0)
        base_ms *= rng.lognormal(0, 0.08)                       # run-to-run noise
        t = np.sort(rng.uniform(start, start + warm + 900, 60_000))
        cycle = ((t - start) // 300).astype(int)
        burst_gain = rng.lognormal(0, 0.25, cycle.max() + 1)[cycle]  # cycle-to-cycle noise
        burst = ((t - start) % 300 > 120) & ((t - start) % 300 < 200)
        win = ((t - start) // 10).astype(int)
        win_gain = rng.lognormal(0, 0.18, win.max() + 1)[win]      # window-to-window noise
        lat = rng.lognormal(np.log(base_ms), 0.35, t.size) * win_gain \
            * (1 + burst * burst_gain * (0.5 + 30 * stale))
        ok = rng.random(t.size) > 0.001
        with open(d / "requests.csv", "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["end_ts", "latency_ms", "ok", "name"])
            w.writerows(zip(np.round(t, 3), np.round(lat, 2), ok.astype(int), ["/"] * t.size))

        def snap(ts, scale):
            mon = {} if mode == "baseline" else {
                "monitoring/prometheus-x": {"cpu_usec": int(scale * mon_share * cpus * 1e6),
                                            "mem_peak": int((300 + 200 / max(i, 1)) * 2**20)}}
            return {"ts": ts, "node_jiffies": {"busy": int(scale * 300), "idle": int(scale * 100), "steal": 0},
                    "k3s": {"cpu_usec": int(scale * 0.03 * cpus * 1e6), "mem_peak": 1}, "pods": mon}
        t0, t1 = start + warm, start + warm + 900
        (d / "cg_start.json").write_text(json.dumps(snap(t0, t0)))
        (d / "cg_end.json").write_text(json.dumps(snap(t1, t1)))
        (d / "meta.json").write_text(json.dumps({
            "run_id": row["run_id"], "interval_s": i, "mode": mode, "rep": int(row["rep"]),
            "analytics": analytics, "start_ts": start, "warmup_s": warm, "saturation_rps": 100,
            "fixed_replicas": 2, "node_cpus": cpus}))
        t_load = start + 0.8                                      # Locust starts a bit after
        (d / "shape.json").write_text(json.dumps({
            "t0": t_load, "saturation_rps": 100, "base_frac": 0.6, "peak_frac": 0.9,
            "period_s": 300, "burst_start_s": 120, "rise_s": 10, "hold_s": 60,
            "duration_s": 1020}))
        # Run 1: sustained 85% CPU -> dropped (mean rule).
        # Run 2: one 95% spike, otherwise ~30% -> kept (the peak does not drop runs).
        with open(d / "load_cpu.csv", "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["ts", "cpu_frac"])
            for k in range(1, 103):
                v = 0.3 + 0.05 * rng.random()
                if k_run == 0:
                    v = 0.85
                elif k_run == 1 and k == 50:
                    v = 0.95
                w.writerow([t_load + 10 * k, round(v, 4)])
        (d / "clock.json").write_text(json.dumps(
            {"edge_offset_s": rng.normal(0, 2e-4), "load_offset_s": rng.normal(0, 2e-4)}))
        if mode != "baseline":
            (d / "housekeeping.json").write_text(json.dumps(
                {"observed_refresh_s": min(i, 10) * rng.uniform(0.95, 1.1),
                 "series": 30, "unchanged_series": 0}))
        rep_lines = [f"{start + 1:.3f} frontend 1 1"]
        if mode == "auto":
            lines = []
            for k in range(int((warm + 900) // i)):
                tk = start + k * i
                in_burst = 120 < (tk - start) % 300 < 260
                want = 3 if in_burst else 1
                lines.append(json.dumps({"t": tk, "newest_sample_ts": tk - min(i, 10) / 2,
                                         "window_s": int(max(4 * i, 4)), "deployment": "frontend",
                                         "util": 0.5, "ready": 1, "replicas": 1, "rec": want,
                                         "desired": want}))
            (d / "autoscaler.jsonl").write_text("\n".join(lines))
            for c in range(4):
                on = t_load + 120 + 300 * c
                up = on + i + 15 + rng.uniform(0, 5)               # lag grows with interval
                rep_lines += [f"{up - 10:.3f} frontend 1 3", f"{up:.3f} frontend 3 3",
                              f"{on + 200:.3f} frontend 3 1", f"{on + 205:.3f} frontend 1 1"]
        (d / "replicas.log").write_text("\n".join(rep_lines) + "\n")
        (d / "done").touch()
    print(f"fake results in {out}")


if __name__ == "__main__":
    main()
