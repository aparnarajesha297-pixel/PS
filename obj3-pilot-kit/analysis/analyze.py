"""Analyse a pilot sweep and apply the pre-registered decision rule.

Usage:
  python analyze.py --results results --sla-ms 250 [--out report]

Writes to --out:
  runs.csv        one row per run (violation rate, P95, P99, overhead, lag, ...)
  conditions.csv  one row per mode x interval x analytics (means over runs)
  decision.txt    the decision-rule verdict with the bootstrap CI
  fig_violation.pdf / .png   SLA violation rate vs interval (grayscale)
  fig_overhead.pdf / .png    monitoring CPU share vs interval

Runs are dropped (and listed in decision.txt) when CPU steal exceeds
--max-steal (default 2%) or when the load generator's own CPU, averaged over
the measured window, exceeds --max-load-cpu (default 70% of one core). The
peak 10 s sample is reported as load_cpu_peak but does not drop runs.

The decision rule and both figures use analytics-on runs only (plus the
baseline). The analytics-off runs are reported in a separate section.

Scaling reaction lag (per burst and deployment that had to scale): time from
burst onset to the moment ready replicas first reach the highest replica count
the controller set during that burst cycle. Onsets come from the load
generator's own start time (shape.json), replica changes from a Kubernetes API
watch (replicas.log), never from Prometheus. The two clocks differ by
clock_skew_ms (logged per run).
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
MIB = 1024 * 1024


def _json(path):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _jsonl(path):
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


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


def mem_peak_mb(end, prefix):
    """Sum of memory.peak (MiB) over pods whose key starts with prefix."""
    vals = [v["mem_peak"] for k, v in end["pods"].items()
            if k.startswith(prefix) and v.get("mem_peak") is not None]
    return sum(vals) / MIB if vals else np.nan


def node_busy(start, end):
    s, e = start["node_jiffies"], end["node_jiffies"]
    total = sum(e.values()) - sum(s.values())
    return (e["busy"] - s["busy"]) / total if total > 0 else np.nan


def k3s_share(start, end, node_cpus):
    if not start.get("k3s") or not end.get("k3s"):
        return np.nan
    dt = end["ts"] - start["ts"]
    return (end["k3s"]["cpu_usec"] - start["k3s"]["cpu_usec"]) / 1e6 / (dt * node_cpus)


def steal_frac(start, end):
    s, e = start["node_jiffies"], end["node_jiffies"]
    total = sum(e.values()) - sum(s.values())
    return (e["steal"] - s["steal"]) / total if total > 0 else np.nan


def controller_stats(path, t0, t1):
    """From the autoscaler log: median staleness (s), median effective staleness
    (staleness + half the rate() window, i.e. the mean age of the data a decision
    averages over), and the number of scaling actions in the measured window."""
    recs = _jsonl(path)
    stale = [d["t"] - d["newest_sample_ts"] for d in recs if d.get("newest_sample_ts")]
    eff = [d["t"] - d["newest_sample_ts"] + d["window_s"] / 2 for d in recs
           if d.get("newest_sample_ts") and d.get("window_s") is not None]
    changes = sum(1 for d in recs if "desired" in d and t0 <= d["t"] < t1
                  and d["desired"] != d["replicas"])
    med = lambda v: float(np.median(v)) if v else np.nan
    return med(stale), med(eff), (changes if recs else np.nan)


def reaction_lag(d, t0, t1):
    """Median reaction lag (s) and the number of burst x deployment cases where
    ready replicas never reached the target within the burst cycle."""
    shape, log = _json(d / "shape.json"), d / "replicas.log"
    if not shape or not log.exists():
        return np.nan, np.nan
    events = {}
    for line in log.read_text().splitlines():
        parts = line.split(" ")
        if len(parts) != 4 or not parts[1]:
            continue
        try:
            ts, name = float(parts[0]), parts[1]
            ready, spec = int(parts[2] or 0), int(parts[3])
        except ValueError:
            continue
        events.setdefault(name, []).append((ts, ready, spec))
    period = shape["period_s"]
    onsets = [shape["t0"] + shape["burst_start_s"] + k * period
              for k in range(int(shape["duration_s"] // period) + 1)]
    onsets = [o for o in onsets if t0 - 5 <= o < t1]
    lags, unreached = [], 0
    for ev in events.values():
        ev.sort()
        for on in onsets:
            before = [e for e in ev if e[0] <= on]
            if not before:
                continue
            pre_ready = before[-1][1]
            win = [e for e in ev if on < e[0] <= on + period]
            if not win:
                continue
            target = max(e[2] for e in win)
            if target <= pre_ready:
                continue
            hit = next((e[0] for e in win if e[1] >= target), None)
            if hit is None:
                unreached += 1
            else:
                lags.append(hit - on)
    return (float(np.median(lags)) if lags else np.nan), unreached


def load_cpu(path, t0, t1):
    """Mean and peak Locust CPU (1.0 = one core) over the measured window.
    Each row covers the 10 s before its timestamp, so rows ending in (t0+10, t1]
    lie inside the window."""
    if not path.exists():
        return np.nan, np.nan
    c = pd.read_csv(path)
    c = c[(c.ts > t0 + 10) & (c.ts <= t1)]
    if not len(c):
        return np.nan, np.nan
    return float(c.cpu_frac.mean()), float(c.cpu_frac.max())


def clock_skew_ms(d):
    c = _json(d / "clock.json")
    e, l = c.get("edge_offset_s"), c.get("load_offset_s")
    return abs(e - l) * 1000 if e is not None and l is not None else np.nan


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
    stale, eff_stale, changes = controller_stats(d / "autoscaler.jsonl", t0, t1)
    lag, unreached = reaction_lag(d, t0, t1)
    hk = _json(d / "housekeeping.json").get("observed_refresh_s")
    lc_mean, lc_peak = load_cpu(d / "load_cpu.csv", t0, t1)
    return {
        **{k: meta[k] for k in ("run_id", "interval_s", "mode", "rep")},
        "analytics": int(meta.get("analytics", 0 if meta["mode"] == "baseline" else 1)),
        "violation_rate": flags.mean(),
        "block_rates": per_block.tolist(),
        "p95_ms": ok_lat.quantile(0.95),
        "p99_ms": ok_lat.quantile(0.99),
        "fail_frac": 1 - measured.ok.mean() if len(measured) else np.nan,
        "monitoring_cpu_share": cpu_share(cg0, cg1, "monitoring/", meta["node_cpus"]),
        "control_cpu_share": cpu_share(cg0, cg1, "control/", meta["node_cpus"]),
        "k3s_cpu_share": k3s_share(cg0, cg1, meta["node_cpus"]),
        "node_busy_frac": node_busy(cg0, cg1),
        "monitoring_mem_peak_mb": mem_peak_mb(cg1, "monitoring/"),
        "control_mem_peak_mb": mem_peak_mb(cg1, "control/"),
        "steal_frac": steal_frac(cg0, cg1),
        "load_cpu_mean": lc_mean,
        "load_cpu_peak": lc_peak,
        "clock_skew_ms": clock_skew_ms(d),
        "hk_observed_s": hk if hk is not None else np.nan,
        "staleness_s": stale,
        "effective_staleness_s": eff_stale,
        "replica_changes": changes,
        "reaction_lag_s": lag,
        "lag_unreached": unreached,
    }


def boot_diff(blocks_a, blocks_b, rng):
    """Bootstrap CI of mean(a) - mean(b), resampling whole burst cycles."""
    a, b = np.asarray(blocks_a), np.asarray(blocks_b)
    ia = rng.integers(0, len(a), (N_BOOT, len(a)))
    ib = rng.integers(0, len(b), (N_BOOT, len(b)))
    d = a[ia].mean(1) - b[ib].mean(1)
    return a.mean() - b.mean(), np.percentile(d, 2.5), np.percentile(d, 97.5)


def diagnostics(runs):
    """Extra lines for decision.txt. None of these change the verdict."""
    lines = []
    auto = runs[(runs["mode"] == "auto") & (runs.analytics == 1)]
    if not auto.empty:
        g = auto.groupby("interval_s")
        lines.append("Autoscaler diagnostics by interval (medians over runs):")
        for i, r in g:
            lines.append(f"  {i:>2} s: staleness {r.staleness_s.median():.1f} s, "
                         f"effective {r.effective_staleness_s.median():.1f} s, "
                         f"reaction lag {r.reaction_lag_s.median():.1f} s "
                         f"(unreached {int(np.nansum(r.lag_unreached))}), "
                         f"scaling actions {r.replica_changes.median():.0f}")
    hk = runs[(runs["mode"] != "baseline") & runs.hk_observed_s.notna()]
    for i, r in hk.groupby("interval_s"):
        want = min(i, 10)
        obs = r.hk_observed_s.median()
        if obs > max(2 * want, want + 1.5):
            lines.append(f"WARNING: at {i} s the cAdvisor refresh was {obs:.1f} s, not {want} s. "
                         "The kubelet housekeeping setting did not take effect, so this "
                         "level did not get fresher data.")
    off = runs[(runs["mode"] == "fixed") & (runs.analytics == 0)]
    on = runs[(runs["mode"] == "fixed") & (runs.analytics == 1)]
    if not off.empty:
        lines.append("Analytics split (fixed replicas, means; on vs off):")
        for i in sorted(off.interval_s.unique()):
            a, b = on[on.interval_s == i], off[off.interval_s == i]
            if a.empty:
                continue
            lines.append(f"  {i:>2} s: monitoring CPU {a.monitoring_cpu_share.mean():.1%} vs "
                         f"{b.monitoring_cpu_share.mean():.1%}, P95 {a.p95_ms.mean():.0f} vs "
                         f"{b.p95_ms.mean():.0f} ms, violations {a.violation_rate.mean():.3f} vs "
                         f"{b.violation_rate.mean():.3f}")
    skew = runs.clock_skew_ms.dropna()
    if len(skew):
        lines.append(f"Clock skew edge vs load: median {skew.median():.2f} ms, max {skew.max():.2f} ms.")
    return lines


def decide(runs):
    """Pre-registered rule. Receives analytics-on runs (and the baseline) only."""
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
    ap.add_argument("--max-load-cpu", type=float, default=0.70,
                    help="drop runs where Locust CPU, averaged over the measured window, exceeds this")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(exist_ok=True)

    rows = [load_run(d, a.sla_ms) for d in sorted(Path(a.results).iterdir())
            if (d / "done").exists()]
    runs = pd.DataFrame(rows)
    failed = sorted(d.name for d in Path(a.results).iterdir()
                    if (d / "failed").exists() and not (d / "done").exists())
    steal_bad = runs.steal_frac > a.max_steal
    load_bad = runs.load_cpu_mean > a.max_load_cpu
    dropped_steal, dropped_load = runs[steal_bad], runs[load_bad & ~steal_bad]
    all_runs = runs.drop(columns="block_rates")
    runs = runs[~(steal_bad | load_bad)]

    all_runs.assign(dropped=(steal_bad | load_bad).values).to_csv(out / "runs.csv", index=False)
    (runs.drop(columns="block_rates")
         .groupby(["mode", "interval_s", "analytics"]).mean(numeric_only=True)
         .drop(columns="rep").to_csv(out / "conditions.csv"))
    main_runs = runs[(runs.analytics == 1) | (runs["mode"] == "baseline")]
    verdict = decide(main_runs)
    extra = diagnostics(runs)
    if len(dropped_steal):
        extra.append(f"Dropped {len(dropped_steal)} run(s) for CPU steal > {a.max_steal:.0%}: "
                     + ", ".join(dropped_steal.run_id))
    if len(dropped_load):
        extra.append(f"Dropped {len(dropped_load)} run(s) for mean load generator CPU > "
                     f"{a.max_load_cpu:.0%}: " + ", ".join(dropped_load.run_id))
    if failed:
        extra.append(f"Not analysed, marked failed by the sweep: {', '.join(failed)}")
    text = verdict + ("\n\n" + "\n".join(extra) if extra else "")
    (out / "decision.txt").write_text(text + "\n")
    plots(main_runs, out)
    print(text)


if __name__ == "__main__":
    main()
