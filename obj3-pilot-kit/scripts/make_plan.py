"""Write the randomised run plan for the pilot.

Default: 7 intervals x {auto, fixed} x 3 reps = 42, plus 3 no-monitoring
baseline runs, plus fixed-replica runs with the analytics consumer OFF at
1, 5 and 60 s (3 reps each = 9). Total 54.

The analytics-off arm splits collection cost (Prometheus, node-exporter,
kubelet) from analytics cost. Without it, a bend at 1 to 2 s could be blamed on
the size of the stand-in analytics workload, which is a free parameter.
Pass --analytics-off "" to get the original 45-run plan.

Usage: python make_plan.py [--reps 3] [--seed 2026] [--analytics-off 1,5,60] [--out plan.csv]
"""
import argparse
import csv
import random

INTERVALS = [1, 2, 5, 10, 15, 30, 60]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--seed", type=int, default=2026)
    ap.add_argument("--analytics-off", default="1,5,60",
                    help="intervals that get a fixed-mode, analytics-off condition")
    ap.add_argument("--out", default="plan.csv")
    a = ap.parse_args()

    # (interval, mode, analytics consumer on?)
    conditions = [(i, mode, 1) for i in INTERVALS for mode in ("auto", "fixed")]
    conditions.append((0, "baseline", 0))  # monitoring off, fixed replicas
    off = [int(x) for x in a.analytics_off.split(",") if x.strip()]
    conditions += [(i, "fixed", 0) for i in off]
    runs = [(i, m, an, r) for (i, m, an) in conditions for r in range(1, a.reps + 1)]
    random.Random(a.seed).shuffle(runs)

    with open(a.out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["run_id", "interval_s", "mode", "rep", "analytics"])
        for k, (i, m, an, r) in enumerate(runs, 1):
            w.writerow([f"r{k:03d}", i, m, r, an])
    print(f"wrote {len(runs)} runs to {a.out}")


if __name__ == "__main__":
    main()
