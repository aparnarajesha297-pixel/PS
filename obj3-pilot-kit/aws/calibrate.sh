#!/usr/bin/env bash
# Run calibration on the edge VM (about 45 minutes) and show the result.
set -euo pipefail
cd "$(dirname "$0")"
source obj3.env
ssh -i obj3-key.pem "ubuntu@$EDGE_PUBLIC" sudo bash -c "'
  cd /root/obj3-pilot-kit/scripts &&
  LOAD_HOST=ubuntu@$LOAD_PRIVATE EDGE_IP=$EDGE_PRIVATE ./calibrate.sh'"
ssh -i obj3-key.pem "ubuntu@$EDGE_PUBLIC" sudo cat /root/obj3-pilot-kit/scripts/calibration.json
echo "next: ./start_sweep.sh"
