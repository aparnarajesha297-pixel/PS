#!/usr/bin/env bash
# Show sweep progress: finished runs out of 45, and the last log lines.
set -euo pipefail
cd "$(dirname "$0")"
source obj3.env
ssh -i obj3-key.pem "ubuntu@$EDGE_PUBLIC" sudo bash -c "'
  n=\$(ls /root/obj3-pilot-kit/results/*/done 2>/dev/null | wc -l)
  echo \"finished runs: \$n / 45\"
  tail -n 5 /root/obj3-pilot-kit/sweep.log 2>/dev/null'"
