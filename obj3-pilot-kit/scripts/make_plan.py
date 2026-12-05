"""Write the randomised run plan for the pilot (45 runs by default).

Usage: python make_plan.py [--reps 3] [--seed 2026] [--out plan.csv]
"""
import argparse
import csv
import random

INTERVALS = [1, 2, 5, 10, 15, 30, 60]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--seed", type=int, default=2026)
    ap.add_argument("--out", default="plan.csv")
    a = ap.parse_args()

    conditions = [(i, mode) for i in INTERVALS for mode in ("auto", "fixed")]
    conditions.append((0, "baseline"))  # monitoring off, fixed replicas
    runs = [(i, m, r) for (i, m) in conditions for r in range(1, a.reps + 1)]
    random.Random(a.seed).shuffle(runs)

    with open(a.out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["run_id", "interval_s", "mode", "rep"])
        for k, (i, m, r) in enumerate(runs, 1):
            w.writerow([f"r{k:03d}", i, m, r])
    print(f"wrote {len(runs)} runs to {a.out}")


if __name__ == "__main__":
    main()
