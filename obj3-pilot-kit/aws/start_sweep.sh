#!/usr/bin/env bash
# Start the 45-run sweep inside tmux on the edge VM (about 15 hours).
# Your laptop can disconnect. Check progress with ./status.sh.
set -euo pipefail
cd "$(dirname "$0")"
source obj3.env
ssh -i obj3-key.pem "ubuntu@$EDGE_PUBLIC" sudo bash -s <<EOF
set -e
cd /root/obj3-pilot-kit/scripts
SAT=\$(python3 -c "import json; print(json.load(open('calibration.json'))['saturation_rps'])")
tmux new-session -d -s sweep "LOAD_HOST=ubuntu@$LOAD_PRIVATE EDGE_IP=$EDGE_PRIVATE \
  SATURATION_RPS=\$SAT PLAN=plan.csv OUT=../results ./run_sweep.sh 2>&1 | tee ../sweep.log"
echo "sweep started with SATURATION_RPS=\$SAT"
EOF
