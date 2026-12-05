#!/usr/bin/env bash
# Show sweep progress: finished and failed runs out of the plan total, and the last log lines.
set -euo pipefail
cd "$(dirname "$0")"
source obj3.env
ssh -i obj3-key.pem "ubuntu@$EDGE_PUBLIC" sudo bash -c "'
  K=/root/obj3-pilot-kit
  n=\$(ls \$K/results/*/done 2>/dev/null | wc -l)
  f=\$(ls \$K/results/*/failed 2>/dev/null | wc -l)
  t=\$(( \$(wc -l < \$K/scripts/plan.csv) - 1 ))
  echo \"finished runs: \$n / \$t   (failed, will be retried on rerun: \$f)\"
  tail -n 5 /root/obj3-pilot-kit/sweep.log 2>/dev/null'"
