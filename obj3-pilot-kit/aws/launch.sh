#!/usr/bin/env bash
# Launch the two pilot VMs in AWS Mumbai (ap-south-1). Run on your own laptop
# with the AWS CLI v2 installed and logged in (aws configure, or aws sso login).
#
# Creates: key pair obj3-key (saved as obj3-key.pem), security group obj3-sg
# (SSH only from your current IP; all traffic between the two VMs),
# cluster placement group obj3-pg, and two c7i.xlarge Ubuntu 24.04 VMs.
# Writes obj3.env with the addresses for the other scripts.
#
# Cost (on-demand, Mumbai, check the AWS pricing page): about USD 0.18/h per VM.
# Optional: TENANCY=dedicated for single-tenant hardware (adds AWS's USD 2/h
# per-region fee). The pilot's steal filter makes shared tenancy acceptable.
# Always finish with teardown.sh.
set -euo pipefail
export AWS_REGION="${AWS_REGION:-ap-south-1}"
TYPE="${INSTANCE_TYPE:-c7i.xlarge}"
TENANCY="${TENANCY:-default}"
cd "$(dirname "$0")"

MY_IP=$(curl -fsS https://checkip.amazonaws.com | tr -d '\n')
echo "your IP: $MY_IP"

if [ ! -f obj3-key.pem ]; then
  aws ec2 create-key-pair --key-name obj3-key --key-type ed25519 \
      --query KeyMaterial --output text > obj3-key.pem
  chmod 400 obj3-key.pem
fi

VPC=$(aws ec2 describe-vpcs --filters Name=is-default,Values=true \
      --query 'Vpcs[0].VpcId' --output text)
SG=$(aws ec2 describe-security-groups --filters Name=group-name,Values=obj3-sg \
      Name=vpc-id,Values="$VPC" --query 'SecurityGroups[0].GroupId' --output text)
if [ "$SG" = "None" ]; then
  SG=$(aws ec2 create-security-group --group-name obj3-sg --vpc-id "$VPC" \
        --description "Objective 3 pilot" --query GroupId --output text)
  aws ec2 authorize-security-group-ingress --group-id "$SG" \
      --ip-permissions "IpProtocol=-1,UserIdGroupPairs=[{GroupId=$SG}]" >/dev/null
fi
aws ec2 authorize-security-group-ingress --group-id "$SG" --protocol tcp --port 22 \
    --cidr "$MY_IP/32" >/dev/null 2>&1 || true   # already present is fine

aws ec2 create-placement-group --group-name obj3-pg --strategy cluster >/dev/null 2>&1 || true

AMI=$(aws ssm get-parameter \
      --name /aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id \
      --query Parameter.Value --output text)

launch() {  # $1 = Name tag
  aws ec2 run-instances --image-id "$AMI" --instance-type "$TYPE" --key-name obj3-key \
    --security-group-ids "$SG" --placement "GroupName=obj3-pg,Tenancy=$TENANCY" \
    --block-device-mappings 'DeviceName=/dev/sda1,Ebs={VolumeSize=30,VolumeType=gp3}' \
    --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=$1},{Key=project,Value=obj3}]" \
    --query 'Instances[0].InstanceId' --output text
}
EDGE_ID=$(launch obj3-edge)
LOAD_ID=$(launch obj3-load)
echo "launched $EDGE_ID (edge) and $LOAD_ID (load); waiting..."
aws ec2 wait instance-status-ok --instance-ids "$EDGE_ID" "$LOAD_ID"

ip() { aws ec2 describe-instances --instance-ids "$1" \
         --query "Reservations[0].Instances[0].$2" --output text; }
cat > obj3.env <<EOF
EDGE_ID=$EDGE_ID
LOAD_ID=$LOAD_ID
SG=$SG
EDGE_PUBLIC=$(ip "$EDGE_ID" PublicIpAddress)
LOAD_PUBLIC=$(ip "$LOAD_ID" PublicIpAddress)
EDGE_PRIVATE=$(ip "$EDGE_ID" PrivateIpAddress)
LOAD_PRIVATE=$(ip "$LOAD_ID" PrivateIpAddress)
EOF
cat obj3.env
echo "next: ./setup.sh"
