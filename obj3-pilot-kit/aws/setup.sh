#!/usr/bin/env bash
# Install everything on both VMs. Run on your laptop after launch.sh.
# Takes about 10 minutes.
set -euo pipefail
cd "$(dirname "$0")"
source obj3.env
SSH="ssh -i obj3-key.pem -o StrictHostKeyChecking=accept-new"
SCP="scp -i obj3-key.pem -o StrictHostKeyChecking=accept-new"

( cd ../.. && zip -qr /tmp/obj3-pilot-kit.zip obj3-pilot-kit -x '*/aws/obj3-key.pem' '*/results/*' )

echo "== load VM"
$SCP ../load/locustfile.py "ubuntu@$LOAD_PUBLIC:/tmp/locustfile.py"
$SSH "ubuntu@$LOAD_PUBLIC" bash -s <<'EOF'
set -e
sudo apt-get update -qq && sudo apt-get install -y -qq python3-venv chrony >/dev/null
python3 -m venv ~/locust-venv
~/locust-venv/bin/pip install -q locust==2.32.4
mkdir -p ~/obj3-load && mv /tmp/locustfile.py ~/obj3-load/
echo "load VM ready"
EOF

echo "== edge VM"
$SCP /tmp/obj3-pilot-kit.zip "ubuntu@$EDGE_PUBLIC:/tmp/"
$SSH "ubuntu@$EDGE_PUBLIC" sudo bash -s <<'EOF'
set -e
apt-get update -qq
apt-get install -y -qq unzip gettext-base chrony docker.io python3-pandas python3-matplotlib tmux >/dev/null
rm -rf /root/obj3-pilot-kit && unzip -q /tmp/obj3-pilot-kit.zip -d /root
# Traefik would take host port 80 from frontend-external; metrics-server would scrape
# the kubelet every 15 s in every condition, including the no-monitoring baseline.
curl -sfL https://get.k3s.io | INSTALL_K3S_EXEC="--disable traefik --disable metrics-server" sh -
cd /root/obj3-pilot-kit/controller
docker build -q -t obj3-controller:latest .
docker save obj3-controller:latest | k3s ctr images import -
[ -f /root/.ssh/id_ed25519 ] || ssh-keygen -q -t ed25519 -N "" -f /root/.ssh/id_ed25519
grep -q cgroup2 /proc/mounts && echo "cgroup v2 ok"
echo "edge VM ready"
EOF

echo "== let the edge VM (root) reach the load VM"
PUB=$($SSH "ubuntu@$EDGE_PUBLIC" sudo cat /root/.ssh/id_ed25519.pub)
$SSH "ubuntu@$LOAD_PUBLIC" "echo '$PUB' >> ~/.ssh/authorized_keys"
$SSH "ubuntu@$EDGE_PUBLIC" sudo ssh -o StrictHostKeyChecking=accept-new \
    "ubuntu@$LOAD_PRIVATE" true && echo "edge -> load ssh ok"
echo "next: ./calibrate.sh"
