# Objective 3 pilot kit: does more monitoring hurt the SLA on an edge node?

This kit runs the 45-run pilot described in the protocol doc. It sweeps the
monitoring interval (1 to 60 s) on a single k3s edge node, with and without an
autoscaler in the loop, and applies the pre-registered decision rule.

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
./start_sweep.sh     # starts the 45 runs in tmux (~15 h); laptop can disconnect
./status.sh          # any time: finished runs / 45
./fetch_results.sh   # after 45/45: analysis + results copied to aws/pilot_output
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
curl -sfL https://get.k3s.io | sh -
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

About 45 runs x 20 min = 15 h. The script skips finished runs, so it can be
restarted after an interruption.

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
