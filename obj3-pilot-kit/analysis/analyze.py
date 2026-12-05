"""Analyse a pilot sweep and apply the pre-registered decision rule.

Usage:
  python analyze.py --results results --sla-ms 250 [--out report]

Writes to --out:
  runs.csv        one row per run (violation rate, P95, P99, overhead, lag)
  conditions.csv  one row per interval x mode (means over runs)
  decision.txt    the decision-rule verdict with the bootstrap CI
  fig_violation.pdf / .png   SLA violation rate vs interval (grayscale)
  fig_overhead.pdf / .png    monitoring CPU share vs interval
"""
import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

WINDOW_S = 10          # SLA evaluation window
CYCLE_S = 300          # burst period = bootstrap block length
N_BOOT = 10_000
INTERIOR = {2, 5, 10, 15, 30}
MIN_REL_GAP = 0.20     # 1 s level must be at least 20% worse than the minimum


def window_violations(req, t0, t1, sla_ms):
    """Per-window flag: P95 over the window exceeds the SLA (failed requests count as infinite)."""
    req = req[(req.end_ts >= t0) & (req.end_ts < t1)].copy()
    lat = np.where(req.ok == 1, req.latency_ms, np.inf)
    req = req.assign(lat=lat, w=((req.end_ts - t0) // WINDOW_S).astype(int))
    n_win = int((t1 - t0) // WINDOW_S)
    p95 = req.groupby("w").lat.quantile(0.95).reindex(range(n_win))
    # A window with no completed requests at all is a violation (service unavailable).
    return (p95.isna() | (p95 > sla_ms)).astype(float).to_numpy(), req


def cpu_share(start, end, prefix, node_cpus):
    """Share of node CPU used by pods whose key starts with prefix, over the measured window."""
    dt = end["ts"] - start["ts"]
    used = 0.0
    for k, v in end["pods"].items():
        if k.startswith(prefix) and k in start["pods"]:
            a, b = start["pods"][k]["cpu_usec"], v["cpu_usec"]
            if a is not None and b is not None:
                used += (b - a) / 1e6
    return used / (dt * node_cpus)


def k3s_share(start, end, node_cpus):
    if not start.get("k3s") or not end.get("k3s"):
        return np.nan
    dt = end["ts"] - start["ts"]
    return (end["k3s"]["cpu_usec"] - start["k3s"]["cpu_usec"]) / 1e6 / (dt * node_cpus)


def steal_frac(start, end):
    s, e = start["node_jiffies"], end["node_jiffies"]
    total = sum(e.values()) - sum(s.values())
    return (e["steal"] - s["steal"]) / total if total > 0 else np.nan


def staleness(path):
    """Median decision staleness (s) from the autoscaler log, if present."""
    if not path.exists():
        return np.nan
    vals = []
    for line in path.read_text().splitlines():
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if d.get("newest_sample_ts"):
            vals.append(d["t"] - d["newest_sample_ts"])
    return float(np.median(vals)) if vals else np.nan


def load_run(d, sla_ms):
    meta = json.loads((d / "meta.json").read_text())
    req = pd.read_csv(d / "requests.csv")
    cg0 = json.loads((d / "cg_start.json").read_text())
    cg1 = json.loads((d / "cg_end.json").read_text())
    t0 = meta["start_ts"] + meta["warmup_s"]
    t1 = t0 + 3 * CYCLE_S
    flags, measured = window_violations(req, t0, t1, sla_ms)
    ok_lat = measured.loc[measured.ok == 1, "latency_ms"]
    per_block = flags.reshape(-1, CYCLE_S // WINDOW_S).mean(axis=1)
    return {
        **{k: meta[k] for k in ("run_id", "interval_s", "mode", "rep")},
        "violation_rate": flags.mean(),
        "block_rates": per_block.tolist(),
        "p95_ms": ok_lat.quantile(0.95),
        "p99_ms": ok_lat.quantile(0.99),
        "fail_frac": 1 - measured.ok.mean() if len(measured) else np.nan,
        "monitoring_cpu_share": cpu_share(cg0, cg1, "monitoring/", meta["node_cpus"]),
        "control_cpu_share": cpu_share(cg0, cg1, "control/", meta["node_cpus"]),
        "k3s_cpu_share": k3s_share(cg0, cg1, meta["node_cpus"]),
        "steal_frac": steal_frac(cg0, cg1),
        "staleness_s": staleness(d / "autoscaler.jsonl"),
    }


def boot_diff(blocks_a, blocks_b, rng):
    """Bootstrap CI of mean(a) - mean(b), resampling whole burst cycles."""
    a, b = np.asarray(blocks_a), np.asarray(blocks_b)
    ia = rng.integers(0, len(a), (N_BOOT, len(a)))
    ib = rng.integers(0, len(b), (N_BOOT, len(b)))
    d = a[ia].mean(1) - b[ib].mean(1)
    return a.mean() - b.mean(), np.percentile(d, 2.5), np.percentile(d, 97.5)


def decide(runs):
    auto = runs[runs["mode"] == "auto"]
    fixed = runs[runs["mode"] == "fixed"]
    if auto.empty:
        return "No autoscaler runs found; decision rule not applicable."
    by_i = auto.groupby("interval_s").violation_rate.mean()
    i_star = int(by_i.idxmin())
    blocks = auto.groupby("interval_s").block_rates.sum()  # concatenated lists
    rng = np.random.default_rng(7)
    lines = [f"Autoscaler mode: mean violation rate by interval: "
             + ", ".join(f"{i}s={v:.3f}" for i, v in by_i.items()),
             f"Minimum at {i_star} s."]
    fixed_trend = None
    if not fixed.empty:
        fp = fixed.groupby("interval_s").p95_ms.mean()
        fixed_trend = fp.get(1, np.nan) - fp.get(60, np.nan)
        lines.append(f"Fixed-replica P95: 1 s = {fp.get(1, np.nan):.1f} ms, "
                     f"60 s = {fp.get(60, np.nan):.1f} ms (difference {fixed_trend:+.1f} ms).")
    if i_star == 60:
        lines.append("VERDICT: minimum at 60 s -> the autoscaler is hurting; debug the controller.")
    elif i_star in INTERIOR and 1 in blocks.index:
        diff, lo, hi = boot_diff(blocks[1], blocks[i_star], rng)
        rel = diff / by_i[i_star] if by_i[i_star] > 0 else np.inf
        lines.append(f"1 s minus {i_star} s: {diff:+.4f} (95% CI {lo:+.4f} to {hi:+.4f}), "
                     f"relative gap {rel:.0%}.")
        if lo > 0 and rel >= MIN_REL_GAP:
            lines.append("VERDICT: bend confirmed -> run the full study.")
        else:
            lines.append("VERDICT: interior minimum but below the pre-set threshold -> repeat at 2 vCPU.")
    else:
        if fixed_trend is not None and fixed_trend > 0:
            lines.append("VERDICT: overhead visible but no interior minimum -> repeat at 2 vCPU.")
        else:
            lines.append("VERDICT: no overhead effect at 4 vCPU -> repeat once at 2 vCPU, then drop if flat.")
    return "\n".join(lines)


def plots(runs, out):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({"font.family": "serif", "font.size": 9})
    styles = {"auto": ("k", "o", "-", "Autoscaler on"),
              "fixed": ("0.45", "s", "--", "Fixed replicas")}

    for metric, fname, ylabel in [
            ("violation_rate", "fig_violation", "SLA violation rate"),
            ("monitoring_cpu_share", "fig_overhead", "Monitoring CPU share of node")]:
        fig, ax = plt.subplots(figsize=(3.5, 2.4))
        for mode, (c, m, ls, label) in styles.items():
            g = runs[runs["mode"] == mode].groupby("interval_s")[metric]
            if g.ngroups == 0:
                continue
            mean, lo, hi = g.mean(), g.min(), g.max()
            ax.errorbar(mean.index, mean.values,
                        yerr=[mean - lo, hi - mean], color=c, marker=m, ls=ls,
                        capsize=2, lw=1, ms=4, label=label)
        base = runs[runs["mode"] == "baseline"][metric]
        if metric == "violation_rate" and not base.empty:
            ax.axhline(base.mean(), color="0.6", lw=0.8, ls=":", label="No monitoring")
        ax.set_xscale("log")
        ax.set_xticks([1, 2, 5, 10, 15, 30, 60])
        ax.set_xticklabels(["1", "2", "5", "10", "15", "30", "60"])
        ax.set_xlabel("Monitoring and decision interval (s)")
        ax.set_ylabel(ylabel)
        ax.legend(frameon=False, fontsize=7)
        fig.tight_layout()
        fig.savefig(out / f"{fname}.pdf")
        fig.savefig(out / f"{fname}.png", dpi=200)
        plt.close(fig)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", default="results")
    ap.add_argument("--sla-ms", type=float, required=True)
    ap.add_argument("--out", default="report")
    ap.add_argument("--max-steal", type=float, default=0.02)
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(exist_ok=True)

    rows = [load_run(d, a.sla_ms) for d in sorted(Path(a.results).iterdir())
            if (d / "done").exists()]
    runs = pd.DataFrame(rows)
    dropped = runs[runs.steal_frac > a.max_steal]
    runs = runs[~(runs.steal_frac > a.max_steal)]

    runs.drop(columns="block_rates").to_csv(out / "runs.csv", index=False)
    (runs.drop(columns="block_rates")
         .groupby(["mode", "interval_s"]).mean(numeric_only=True)
         .drop(columns="rep").to_csv(out / "conditions.csv"))
    verdict = decide(runs)
    if len(dropped):
        verdict += f"\nDropped {len(dropped)} run(s) for CPU steal > {a.max_steal:.0%}: " \
                   + ", ".join(dropped.run_id)
    (out / "decision.txt").write_text(verdict + "\n")
    plots(runs, out)
    print(verdict)


if __name__ == "__main__":
    main()
