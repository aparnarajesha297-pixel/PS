# Objective 3 pilot kit: does more monitoring hurt the SLA on an edge node?

This kit runs the pilot described in the protocol doc. It sweeps the
monitoring interval (1 to 60 s) on a single k3s edge node, with and without an
autoscaler in the loop, and applies the pre-registered decision rule.

The default plan has 54 runs: the protocol's 45, plus 9 fixed-replica runs with
the analytics consumer off (1, 5 and 60 s, 3 reps each). See "Changes after
review" at the end. `python scripts/make_plan.py --analytics-off ""` restores
the original 45-run plan.

## Layout

| Path | What it is |
| --- | --- |
| `k8s/boutique.yaml` | Online Boutique v0.10.2 manifests (pinned upstream release) |
| `k8s/monitoring.yaml.tmpl` | Prometheus, node-exporter and the analytics consumer; `${INTERVAL}` filled per run |
| `k8s/autoscaler.yaml.tmpl` | The SLA controller and its RBAC |
| `controller/` | `autoscaler.py`, `analytics.py`, shared `promclient.py`, `Dockerfile` |
| `load/locustfile.py` | Burst load shape and per-request latency log (ground truth) |
| `scripts/make_plan.py` | Randomised run plan (`plan.csv` for seed 2026 is included) |
| `aws/` | Launch, setup, calibrate, sweep, status, fetch and teardown scripts for AWS |
| `scripts/calibrate.sh` | Finds saturation and the SLA target; writes `calibration.json` |
| `scripts/lib.sh` | Shared helpers (stack reset, scaling, kubelet refresh, load start) |
| `scripts/run_sweep.sh` | Runs the plan end to end on the edge node |
| `scripts/cgroup_snapshot.sh` | Zero-overhead CPU and memory accounting from cgroup v2 |
| `analysis/analyze.py` | Per-run metrics, decision rule, grayscale figures |
| `analysis/fake_results.py` | Synthetic results for a dry run of the analysis only |

## Quick path on AWS (recommended)

Needs the AWS CLI v2 on your laptop, logged in to your account. Everything runs
in Mumbai (ap-south-1) on two c7i.xlarge VMs.

```bash
cd obj3-pilot-kit/aws
./launch.sh          # ~5 min: key pair, security group, two VMs, writes obj3.env
./setup.sh           # ~10 min: k3s, controller image, Locust, edge->load ssh
./calibrate.sh       # ~45 min: saturation and SLA target -> calibration.json
./start_sweep.sh     # starts the 54 runs in tmux (~18 h); laptop can disconnect
./status.sh          # any time: finished runs / plan total, failed runs
./fetch_results.sh   # when all are done: analysis + results copied to aws/pilot_output
./teardown.sh        # deletes VMs, disks, key, security group: billing stops
```

SSH is open only to the IP you launch from. If your IP changes (home vs
campus), add the new one in the AWS console under EC2 > Security Groups >
obj3-sg > Inbound rules (SSH, port 22, "My IP"). Do not rerun `launch.sh`:
it would start two more VMs.

The manual steps below are the same thing by hand, for other machines.

## 1. Machines

- **Edge VM:** 4 vCPU, 8 GB, Ubuntu 22.04 or newer (cgroup v2, kernel 5.19+ for
  `memory.peak`). Local or sole-tenant if possible.
- **Load VM:** 4 vCPU, same network. Python 3.10+, `pip install locust==2.32.4`.
- Run `chrony` on both. Passwordless ssh from the edge VM to the load VM.

## 2. Edge VM setup (as root)

```bash
# Traefik must go: it takes host port 80, which frontend-external needs.
# metrics-server must go: it scrapes the kubelet in every condition, baseline included.
curl -sfL https://get.k3s.io | INSTALL_K3S_EXEC="--disable traefik --disable metrics-server" sh -
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
apt-get install -y gettext-base docker.io      # envsubst; docker only to build the image
cd controller && docker build -t obj3-controller:latest . \
  && docker save obj3-controller:latest | k3s ctr images import - && cd ..
```

Copy `load/locustfile.py` to `~/obj3-load/` on the load VM.

## 3. Calibrate (once)

1. Find saturation: run baseline mode (no monitoring, 6 replicas per service)
   with a flat load and step it up (`BASE_FRAC=PEAK_FRAC=1`, raise
   `SATURATION_RPS` by 10 each try) until P95 stops being stable. That rate is
   `SATURATION_RPS`.
2. Fix the SLA target: a flat run at 50% of saturation, fixed replicas,
   monitoring off. SLA target = 2 x that P95 (in ms). Write both numbers down
   before the sweep starts and do not change them afterwards.

## 4. Run the sweep

```bash
export LOAD_HOST=user@load-vm EDGE_IP=<edge ip> SATURATION_RPS=<from step 3>
cd scripts && PLAN=plan.csv OUT=../results ./run_sweep.sh
```

About 54 runs x 20 min = 18 h. A run that fails is marked `failed` and the
sweep moves on. Rerun the script afterwards: it skips finished runs and
retries failed ones.

## 5. Analyse

```bash
cd analysis && python analyze.py --results ../results --sla-ms <target> --out ../report
```

`report/decision.txt` holds the verdict. `fig_violation` and `fig_overhead`
are grayscale, IEEE single-column size.

Dry run of the analysis before real data exists:

```bash
python fake_results.py --plan ../scripts/plan.csv --out /tmp/fake
python analyze.py --results /tmp/fake --sla-ms 300 --out /tmp/fake_report
```

## Notes that matter for the results

- **cAdvisor refresh.** The kubelet refreshes container stats every 10 s by
  default, so scraping faster than that only re-reads old numbers.
  `run_sweep.sh` sets `housekeeping-interval = min(interval, 10 s)` through a
  k3s config drop-in and restarts k3s when it changes. The kubelet's extra
  cost at short intervals is part of the monitoring overhead; it is reported as
  `k3s_cpu_share`, separate from the monitoring pods.
- **Stock HPA is not used.** Its 15 s sync period would mask the interval.
- **Boutique CPU is approximate.** Pods removed by scale-down lose their
  cgroup before the end snapshot. Monitoring and control pods are stable, so
  their numbers are exact.
- Runs with CPU steal above 2% are dropped automatically and listed in
  `decision.txt`.
- The code was syntax-checked and the analysis was dry-run on synthetic data.
  The cluster scripts have not yet been run on a real k3s node, so expect
  small fixes on the first run.

## Changes after review (before any data)

All made before the first real run, so the pre-registered thresholds are
untouched. Each one is in the git history as its own diff against the kit as
received.

- **k3s without Traefik and metrics-server.** Traefik held host port 80, so
  `frontend-external` could not bind and every Locust request would have hit a
  404; calibration would have stopped at "no stable step found".
  metrics-server scraped the kubelet every 15 s in every condition, the
  no-monitoring baseline included.
- **All CPU requests divided by 5** (Online Boutique, Prometheus, analytics,
  autoscaler). At upstream requests only about 2.9 replicas per service fit on
  4 vCPU, so calibration at 6 replicas would have left half the pods Pending.
  Dividing every request by the same factor keeps each pod's relative
  cpu.weight as before. Limits are unchanged. Memory requests at 6 replicas
  per service come to about 6.0 GiB, which fits in 8 GB but not by much.
- **Autoscaler: ready replicas and scale-down stabilisation.** Utilisation is
  now computed over ready replicas (Pending or starting pods no longer count).
  Scale-up is immediate; scale-down uses the highest recommendation of the last
  60 s (`DOWNSCALE_STABILIZE_S`, the stock HPA rule) and never happens during a
  rollout. The window is in seconds, so it is the same at every interval;
  without it, replica churn at 1 to 2 s could produce a U-shape on its own.
  At intervals of 60 s the window holds only the current decision.
- **Analytics-off arm** (see top). The analytics consumer costs about 0.2 to 0.5
  cores at 1 s and almost nothing at 5 s and above, and its size is set by
  `HISTORY_SECONDS`, `GRID_POINTS` and `HORIZON_STEPS`, now env vars logged in
  every analytics line. The 9 extra runs split collection cost from analytics
  cost where it matters. Report the knob values in the paper.
- **Measurements the protocol lists, now produced:**
  - scaling reaction lag (Locust logs its own start and burst schedule in
    `shape.json`; a Kubernetes API watch logs replica changes in
    `replicas.log`; neither touches Prometheus)
  - Locust CPU per 10 s (`load_cpu.csv`); runs whose mean over the measured
    window is above 70% of one core are dropped (`--max-load-cpu`). The peak
    10 s value is reported as `load_cpu_peak` but drops nothing.
  - chrony offset on both machines per run (`clock.json`)
  - memory.peak of monitoring and control pods (now in `runs.csv`)
  - effective staleness (sample age + half the rate() window) and the number
    of scaling actions, alongside the old staleness
- **cAdvisor refresh check.** In the last 20 s of every warm-up the sweep reads
  kubelet `/metrics/cadvisor` 7 times and records how often boutique container
  timestamps change (`housekeeping.json`). `decision.txt` warns if any level
  did not get the refresh period it asked for.
- **The sweep no longer stops at the first error.** See section 4.
- **`fake_results.py` has run-, cycle- and window-level noise**, so the block
  bootstrap has variance to resample. Before, its CI was a single point.

