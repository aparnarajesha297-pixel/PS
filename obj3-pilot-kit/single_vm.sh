#!/usr/bin/env bash
# One-machine version of the pilot: k3s, monitoring, controller AND the load
# generator all run on this Ubuntu VM. Run as your normal user (not root):
#
#   bash single_vm.sh check      # 1 min: is this VM big enough?
#   bash single_vm.sh install    # ~15 min: k3s, controller image, Locust
#   bash single_vm.sh calibrate  # ~45 min: saturation + SLA target
#   bash single_vm.sh sweep      # starts the 54 runs in tmux (~18 h)
#   bash single_vm.sh status     # any time: finished runs / plan total
#   bash single_vm.sh analyse    # after all runs: verdict + figures in report/
#
# Limitation: the load generator shares this VM's CPU. If the VM has 6+ cores,
# Locust is pinned to the last 2 cores to reduce the effect.
set -euo pipefail
KIT="$(cd "$(dirname "$0")" && pwd)"
ME="$(whoami)"
NODE_IP="$(hostname -I | awk '{print $1}')"
CORES="$(nproc)"
ENVV="LOAD_HOST=$ME@localhost EDGE_IP=$NODE_IP KIT=$KIT REMOTE_DIR=$HOME/obj3-load LOCUST_BIN=$HOME/locust-run"

check() {
  echo "cores: $CORES   RAM: $(free -g | awk '/Mem/ {print $2}') GB   disk free: $(df -h ~ | awk 'NR==2 {print $4}')"
  . /etc/os-release; echo "OS: $PRETTY_NAME"
  [ "$(stat -fc %T /sys/fs/cgroup)" = "cgroup2fs" ] && echo "cgroup v2: ok" || echo "cgroup v2: MISSING (use Ubuntu 22.04 or newer)"
  [ "$CORES" -ge 4 ] && echo "cores: ok" || echo "cores: TOO FEW (need at least 4)"
  [ "$(free -g | awk '/Mem/ {print $2}')" -ge 7 ] && echo "RAM: ok" || echo "RAM: TOO LITTLE (need about 8 GB)"
  sudo -n true 2>/dev/null && echo "sudo: ok" || echo "sudo: you will be asked for your password"
}

install() {
  sudo apt-get update -qq
  sudo apt-get install -y -qq curl unzip gettext-base docker.io python3-venv python3-pandas \
       python3-matplotlib tmux openssh-server chrony >/dev/null
  # No Traefik (it takes port 80 from frontend-external), no metrics-server (background scraping)
  curl -sfL https://get.k3s.io | sudo INSTALL_K3S_EXEC="--disable traefik --disable metrics-server" sh -
  (cd "$KIT/controller" && sudo docker build -q -t obj3-controller:latest . \
     && sudo docker save obj3-controller:latest | sudo k3s ctr images import -)
  python3 -m venv ~/locust-venv && ~/locust-venv/bin/pip install -q locust==2.32.4
  mkdir -p ~/obj3-load && cp "$KIT/load/locustfile.py" ~/obj3-load/
  # Locust wrapper: pin to the last 2 cores when there are 6 or more
  if [ "$CORES" -ge 6 ]; then pin="taskset -c $((CORES-2))-$((CORES-1))"; else pin=""; fi
  printf '#!/bin/sh\nexec %s %s/locust-venv/bin/locust "$@"\n' "$pin" "$HOME" > ~/locust-run
  chmod +x ~/locust-run
  # let root (which runs the sweep) ssh to this user on localhost
  sudo systemctl enable --now ssh >/dev/null 2>&1 || true
  sudo test -f /root/.ssh/id_ed25519 || sudo ssh-keygen -q -t ed25519 -N "" -f /root/.ssh/id_ed25519
  mkdir -p ~/.ssh && sudo cat /root/.ssh/id_ed25519.pub >> ~/.ssh/authorized_keys
  chmod 600 ~/.ssh/authorized_keys
  sudo ssh -o StrictHostKeyChecking=accept-new "$ME@localhost" true && echo "ssh to self: ok"
  echo "install done. next: bash single_vm.sh calibrate"
}

calibrate() {
  sudo env $ENVV bash -c "cd '$KIT/scripts' && ./calibrate.sh"
  cat "$KIT/scripts/calibration.json"
  echo "next: bash single_vm.sh sweep"
}

sweep() {
  sat=$(python3 -c "import json; print(json.load(open('$KIT/scripts/calibration.json'))['saturation_rps'])")
  sudo tmux new-session -d -s sweep \
    "cd '$KIT/scripts' && env $ENVV SATURATION_RPS=$sat PLAN=plan.csv OUT=../results ./run_sweep.sh 2>&1 | tee ../sweep.log"
  echo "sweep started (SATURATION_RPS=$sat). Keep the VM running; the laptop must not sleep."
  echo "check with: bash single_vm.sh status"
}

status() {
  total=$(( $(wc -l < "$KIT/scripts/plan.csv") - 1 ))
  echo "finished runs: $(sudo sh -c "ls $KIT/results/*/done 2>/dev/null | wc -l") / $total" \
       "  (failed, retried on rerun: $(sudo sh -c "ls $KIT/results/*/failed 2>/dev/null | wc -l"))"
  sudo tail -n 3 "$KIT/sweep.log" 2>/dev/null || true
}

analyse() {
  sla=$(python3 -c "import json; print(json.load(open('$KIT/scripts/calibration.json'))['sla_ms'])")
  sudo python3 "$KIT/analysis/analyze.py" --results "$KIT/results" --sla-ms "$sla" --out "$KIT/report"
  echo "figures and decision.txt are in $KIT/report"
}

"${1:-check}"
