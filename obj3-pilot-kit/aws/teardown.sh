#!/usr/bin/env bash
# Delete everything launch.sh created, so billing stops.
# Run fetch_results.sh first: the VMs' disks are deleted with them.
set -euo pipefail
export AWS_REGION="${AWS_REGION:-ap-south-1}"
cd "$(dirname "$0")"
source obj3.env
read -r -p "Terminate $EDGE_ID and $LOAD_ID and delete their disks? [y/N] " ok
[ "$ok" = "y" ] || { echo "nothing deleted"; exit 0; }
aws ec2 terminate-instances --instance-ids "$EDGE_ID" "$LOAD_ID" >/dev/null
aws ec2 wait instance-terminated --instance-ids "$EDGE_ID" "$LOAD_ID"
aws ec2 delete-security-group --group-id "$SG"
aws ec2 delete-placement-group --group-name obj3-pg
aws ec2 delete-key-pair --key-name obj3-key
rm -f obj3-key.pem
echo "all pilot resources deleted"
