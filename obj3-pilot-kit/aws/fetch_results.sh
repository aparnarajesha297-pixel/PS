#!/usr/bin/env bash
# Run the analysis on the edge VM and copy results and report to ./pilot_output.
set -euo pipefail
cd "$(dirname "$0")"
source obj3.env
ssh -i obj3-key.pem "ubuntu@$EDGE_PUBLIC" sudo bash -s <<'EOF'
set -e
cd /root/obj3-pilot-kit
SLA=$(python3 -c "import json; print(json.load(open('scripts/calibration.json'))['sla_ms'])")
python3 analysis/analyze.py --results results --sla-ms "$SLA" --out report
cp scripts/calibration.json report/
tar czf /tmp/pilot_output.tgz results report sweep.log
chmod 644 /tmp/pilot_output.tgz
EOF
scp -i obj3-key.pem "ubuntu@$EDGE_PUBLIC:/tmp/pilot_output.tgz" .
mkdir -p pilot_output && tar xzf pilot_output.tgz -C pilot_output
cat pilot_output/report/decision.txt
echo "results in aws/pilot_output; now run ./teardown.sh"
